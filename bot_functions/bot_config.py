import discord
from discord import app_commands

from shared_functions.database import get_db
from bot_functions.ui import (
    ACCENT_MUTED,
    ACCENT_PRIMARY,
    OwnedLayoutView,
    v2_card,
    v2_error,
    v2_result,
    v2_warning,
)

COLLECTION = "bot_config"

# In-memory cache: {guild_id: [allowed_channel_id, ...]}
_allowed_channels_cache: dict[int, list[int]] = {}

# In-memory cache: {guild_id: {qualified_command_name_lower, ...}}
_disabled_commands_cache: dict[int, set[str]] = {}

# Qualified slash command names whose replies cannot be sent ephemerally and
# should immediately redirect non-admin users to the configured bot channels.
NON_EPHEMERAL_COMMANDS: set[str] = set()


class EphemeralRedirected(app_commands.AppCommandError):
    """Raised when a forced-ephemeral reply fails and the user was redirected ephemerally."""


async def ensure_bot_config_sections() -> bool:
    """Ensure the 'bot_config' collection and default settings document exist in MongoDB."""
    db = get_db()
    if db is None:
        print("[BOT_CONFIG] Database not connected — skipping bot config check.")
        return False

    col = db[COLLECTION]
    doc = await col.find_one({"_id": "settings"})
    if doc is None:
        doc = {
            "_id": "settings",
            "allowed_command_channels": {},
            "disabled_commands": {},
        }
        await col.insert_one(doc)
        print("[BOT_CONFIG] Created default bot_config.settings document in MongoDB.")
    else:
        updates = {}
        if "allowed_command_channels" not in doc or not isinstance(doc["allowed_command_channels"], dict):
            updates["allowed_command_channels"] = {}
            doc["allowed_command_channels"] = {}
        if "disabled_commands" not in doc or not isinstance(doc["disabled_commands"], dict):
            updates["disabled_commands"] = {}
            doc["disabled_commands"] = {}
        if updates:
            await col.update_one({"_id": "settings"}, {"$set": updates})
        print("[BOT_CONFIG] Verified bot_config.settings in MongoDB.")

    _allowed_channels_cache.clear()
    raw_map = doc.get("allowed_command_channels", {})
    if isinstance(raw_map, dict):
        for gid_str, ch_list in raw_map.items():
            if not str(gid_str).isdigit() or not isinstance(ch_list, list):
                continue
            clean_ids = [int(cid) for cid in ch_list if str(cid).isdigit()]
            if clean_ids:
                _allowed_channels_cache[int(gid_str)] = clean_ids

    _disabled_commands_cache.clear()
    raw_disabled = doc.get("disabled_commands", {})
    if isinstance(raw_disabled, dict):
        for gid_str, cmd_list in raw_disabled.items():
            if not str(gid_str).isdigit() or not isinstance(cmd_list, list):
                continue
            clean_cmds = {
                str(name).strip().lower()
                for name in cmd_list
                if isinstance(name, str) and name.strip()
            }
            if clean_cmds:
                _disabled_commands_cache[int(gid_str)] = clean_cmds

    return True


def get_allowed_command_channels(guild_id: int) -> list[int]:
    """Return the cached list of allowed text channel IDs for normal user commands (empty = all channels)."""
    return list(_allowed_channels_cache.get(guild_id, []))


def get_disabled_commands(guild_id: int) -> set[str]:
    """Return the cached set of disabled qualified slash command names for a guild."""
    return set(_disabled_commands_cache.get(guild_id, set()))


def is_command_disabled(guild_id: int, command_name: str) -> bool:
    """Return True if the given qualified slash command is disabled in this guild."""
    cmd = (command_name or "").strip().lower()
    if not cmd:
        return False
    return cmd in _disabled_commands_cache.get(guild_id, set())


async def set_allowed_command_channels(
    guild: discord.Guild,
    channel_ids: list[int],
) -> tuple[bool, str]:
    """Persist the allowed command channels for a guild in MongoDB and update the in-memory cache."""
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected. Cannot save bot configuration."

    # Deduplicate while preserving order
    clean_ids: list[int] = []
    seen: set[int] = set()
    for cid in channel_ids:
        cid_int = int(cid)
        if cid_int not in seen:
            seen.add(cid_int)
            clean_ids.append(cid_int)

    await db[COLLECTION].update_one(
        {"_id": "settings"},
        {"$set": {f"allowed_command_channels.{guild.id}": clean_ids}},
        upsert=True,
    )

    if clean_ids:
        _allowed_channels_cache[guild.id] = clean_ids
        mentions = []
        for cid in clean_ids:
            ch = guild.get_channel(cid)
            mentions.append(ch.mention if ch is not None else f"<#{cid}>")
        return True, (
            "Updated allowed command channels for normal users.\n"
            f"- **Public Command Channels:** {', '.join(mentions)}\n"
            "- **Other Channels:** Normal users can still run slash commands in any channel they can see, "
            "and replies will be sent privately (ephemeral) or redirect them to the allowed channel(s) if an ephemeral reply isn't possible.\n"
            "- **Note:** Administrators bypass this restriction everywhere."
        )

    _allowed_channels_cache.pop(guild.id, None)
    return True, "Command channel restrictions cleared — normal users can now receive normal public replies in **all channels**."


def should_force_ephemeral(interaction: discord.Interaction) -> bool:
    """Return True when this interaction must reply with ephemeral=True."""
    return bool(interaction.extras.get("force_ephemeral"))


def _resolve_allowed_mentions(interaction: discord.Interaction) -> str:
    mentions = interaction.extras.get("allowed_channel_mentions")
    if isinstance(mentions, str) and mentions:
        return mentions
    if interaction.guild is None:
        return ""
    allowed_ids = _allowed_channels_cache.get(interaction.guild.id, [])
    live_channels = [
        ch for cid in allowed_ids
        if (ch := interaction.guild.get_channel(cid)) is not None
    ]
    return ", ".join(ch.mention for ch in live_channels)


async def redirect_to_allowed_channels(
    interaction: discord.Interaction,
    *,
    reason: str | None = None,
) -> bool:
    """Send an ephemeral redirect card pointing the user to the configured command channel(s)."""
    mentions = _resolve_allowed_mentions(interaction)
    if not mentions:
        return False

    body = reason or (
        "This command's reply can't be sent privately in this channel.\n\n"
        f"Please use bot commands in: {mentions}"
    )
    warning_view = v2_warning(body, title="Use Bot Commands Channel")
    try:
        if not interaction.response.is_done():
            await interaction.response.send_message(view=warning_view, ephemeral=True)
        else:
            await interaction.followup.send(view=warning_view, ephemeral=True)
        return True
    except discord.HTTPException:
        return False


async def send_command_response(interaction: discord.Interaction, *args, **kwargs):
    """Send an interaction response, forcing ephemeral=True outside allowed channels with redirect fallback."""
    if should_force_ephemeral(interaction):
        kwargs["ephemeral"] = True
        kwargs.pop("delete_after", None)
        try:
            return await interaction.response.send_message(*args, **kwargs)
        except discord.HTTPException:
            if await redirect_to_allowed_channels(interaction):
                raise EphemeralRedirected()
            raise
    return await interaction.response.send_message(*args, **kwargs)


async def defer_command_response(
    interaction: discord.Interaction,
    *,
    ephemeral: bool = False,
    thinking: bool = False,
):
    """Defer an interaction response, forcing ephemeral=True outside allowed channels with redirect fallback."""
    if should_force_ephemeral(interaction):
        try:
            return await interaction.response.defer(ephemeral=True, thinking=thinking)
        except discord.HTTPException:
            if await redirect_to_allowed_channels(interaction):
                raise EphemeralRedirected()
            raise
    return await interaction.response.defer(ephemeral=ephemeral, thinking=thinking)


async def send_command_followup(interaction: discord.Interaction, *args, **kwargs):
    """Send an interaction followup, forcing ephemeral=True outside allowed channels with redirect fallback."""
    if should_force_ephemeral(interaction):
        kwargs["ephemeral"] = True
        kwargs.pop("delete_after", None)
        try:
            return await interaction.followup.send(*args, **kwargs)
        except discord.HTTPException:
            if await redirect_to_allowed_channels(interaction):
                raise EphemeralRedirected()
            raise
    return await interaction.followup.send(*args, **kwargs)


async def check_command_channel_allowed(interaction: discord.Interaction) -> bool:
    """Global slash-command check.

    Normal users may invoke slash commands in any channel they can view:
    - Inside configured allowed command channels (or when none are set, or for Administrators): normal visibility.
    - Outside configured allowed command channels: replies are forced to ephemeral=True,
      or redirected ephemerally to the allowed channel(s) if an ephemeral reply isn't possible.
    """
    if interaction.guild is None:
        return True

    cmd = interaction.command
    cmd_name = getattr(cmd, "qualified_name", "").strip().lower() if cmd is not None else ""
    if cmd_name and is_command_disabled(interaction.guild.id, cmd_name):
        warning_view = v2_warning(
            f"`/{cmd_name}` has been turned off by a server administrator.",
            title="Command Disabled",
        )
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(view=warning_view, ephemeral=True)
            else:
                await interaction.followup.send(view=warning_view, ephemeral=True)
        except discord.HTTPException:
            pass
        return False

    if isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator:
        return True

    if (
        isinstance(interaction.user, discord.Member)
        and interaction.channel is not None
        and hasattr(interaction.channel, "permissions_for")
        and not interaction.channel.permissions_for(interaction.user).view_channel
    ):
        warning_view = v2_warning(
            "You don't have permission to view this channel.",
            title="Command Not Allowed Here",
        )
        try:
            if not interaction.response.is_done():
                await interaction.response.send_message(view=warning_view, ephemeral=True)
            else:
                await interaction.followup.send(view=warning_view, ephemeral=True)
        except discord.HTTPException:
            pass
        return False

    allowed_ids = _allowed_channels_cache.get(interaction.guild.id)
    if not allowed_ids:
        return True

    live_channels = [
        ch for cid in allowed_ids
        if (ch := interaction.guild.get_channel(cid)) is not None
    ]
    if not live_channels:
        return True

    live_ids = {ch.id for ch in live_channels}
    if interaction.channel_id in live_ids:
        return True

    mentions = ", ".join(ch.mention for ch in live_channels)
    interaction.extras["allowed_channel_mentions"] = mentions

    cmd = interaction.command
    cmd_name = getattr(cmd, "qualified_name", "") if cmd is not None else ""
    if cmd_name in NON_EPHEMERAL_COMMANDS or getattr(cmd, "_requires_public_channel", False):
        await redirect_to_allowed_channels(interaction)
        return False

    interaction.extras["force_ephemeral"] = True
    return True


def build_bot_config_view(guild: discord.Guild, admin_user_id: int) -> discord.ui.LayoutView:
    """Build the ephemeral Components V2 /bot config panel with multi-channel command restriction dropdown."""
    current_ids = get_allowed_command_channels(guild.id)
    live_channels = [ch for cid in current_ids if (ch := guild.get_channel(cid)) is not None]
    live_ids = [ch.id for ch in live_channels]

    current_summary = (
        ", ".join(ch.mention for ch in live_channels)
        if live_channels
        else "*All channels (no restriction)*"
    )

    view = OwnedLayoutView(owner_id=admin_user_id, timeout=180)
    container = discord.ui.Container(accent_color=ACCENT_PRIMARY)
    container.add_item(
        discord.ui.TextDisplay(
            "## ⚙️ Bot Configuration\n"
            "Select the text channel(s) where normal users receive public command replies. "
            "Outside these channels, normal users can still run slash commands in any channel they can view, "
            "but replies are always sent privately (ephemeral) — or redirected here if an ephemeral reply isn't possible. "
            "Leave empty (clear all) to allow public replies in every channel.\n\n"
            f"**Public Command Channels:** {current_summary}"
        )
    )
    container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

    default_vals = [
        discord.SelectDefaultValue(id=cid, type=discord.SelectDefaultValueType.channel)
        for cid in live_ids[:25]
    ]
    ch_select = discord.ui.ChannelSelect(
        placeholder="Select allowed channels for user commands (clear for all)...",
        channel_types=[discord.ChannelType.text],
        min_values=0,
        max_values=25,
        default_values=default_vals,
    )
    exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger)

    async def on_channel_select(interaction: discord.Interaction):
        if view._locked:
            return
        if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message(
                view=v2_error("You need the **Administrator** permission to change bot configuration."),
                ephemeral=True,
            )

        view._locked = True
        await interaction.response.defer(ephemeral=True)
        selected_ids = [ch.id for ch in ch_select.values]
        ok, reply = await set_allowed_command_channels(interaction.guild, selected_ids)
        view.disable_all()
        view.stop()
        result_view = v2_result(ok, reply, title="Bot Configuration" if ok else "Bot Config Error")
        try:
            await interaction.edit_original_response(view=result_view)
        except discord.HTTPException:
            await interaction.followup.send(view=result_view, ephemeral=True)

    async def on_exit(interaction: discord.Interaction):
        view.disable_all()
        view.stop()
        await interaction.response.edit_message(
            view=v2_card(
                "Exited without changing bot configuration.",
                title="## ⚙️ Bot Configuration",
                accent=ACCENT_MUTED,
            ),
        )

    ch_select.callback = on_channel_select
    exit_btn.callback = on_exit
    container.add_item(discord.ui.ActionRow(ch_select))
    container.add_item(discord.ui.ActionRow(exit_btn))
    view.add_item(container)
    return view

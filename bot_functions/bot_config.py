import discord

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
        }
        await col.insert_one(doc)
        print("[BOT_CONFIG] Created default bot_config.settings document in MongoDB.")
    else:
        if "allowed_command_channels" not in doc or not isinstance(doc["allowed_command_channels"], dict):
            await col.update_one({"_id": "settings"}, {"$set": {"allowed_command_channels": {}}})
            doc["allowed_command_channels"] = {}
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

    return True


def get_allowed_command_channels(guild_id: int) -> list[int]:
    """Return the cached list of allowed text channel IDs for normal user commands (empty = all channels)."""
    return list(_allowed_channels_cache.get(guild_id, []))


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
            f"- **Allowed Channels:** {', '.join(mentions)}\n"
            "- **Note:** Administrators can still use commands in any channel."
        )

    _allowed_channels_cache.pop(guild.id, None)
    return True, "Command channel restrictions cleared — normal users can now use bot commands in **all channels**."


async def check_command_channel_allowed(interaction: discord.Interaction) -> bool:
    """Global slash-command check enforcing allowed command channels for non-administrators."""
    if interaction.guild is None:
        return True

    if isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator:
        return True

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
    warning_view = v2_warning(
        f"This channel isn't allowed for bot commands.\n\nPlease use bot commands in: {mentions}",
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
            "Select the text channel(s) where normal users are allowed to use bot commands. "
            "Leave empty (clear all) to allow commands in every channel.\n\n"
            f"**Currently Allowed:** {current_summary}"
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

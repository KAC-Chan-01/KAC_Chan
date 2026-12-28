import os
import random
import re

import discord

from functions.birthdays import get_ist_now
from functions.database import get_db
from functions.ui import (
    ACCENT_DANGER,
    ACCENT_MUTED,
    ACCENT_PRIMARY,
    ACCENT_SUCCESS,
    ACCENT_WARNING,
    EMOJI_HONEYPOT,
    OwnedLayoutView,
    v2_card,
    v2_error,
    v2_result,
)

COLLECTION = "honeypot"
KICK_REASON = "Honeypot channel interaction"
CATEGORY_CHANNEL_LIMIT = 50

DEFAULT_NAME_POOL = [
    "general-archive",
    "community-resources",
    "server-updates-2",
    "member-discussion",
    "resources-archive",
    "community-notes",
    "server-archive",
    "member-notes",
    "club-resources",
    "general-notes",
]

FORBIDDEN_NAME_TERMS = (
    "honeypot",
    "trap",
    "anti-bot",
    "antibot",
    "bot-detection",
    "botdetection",
    "security-check",
    "securitycheck",
)

USER_MESSAGE_TYPES = {
    discord.MessageType.default,
    discord.MessageType.reply,
    discord.MessageType.thread_starter_message,
}

# In-memory cache of registered honeypot channel IDs (loaded on startup)
_honeypot_ids: set[int] = set()
# In-memory guard preventing duplicate concurrent kicks for the same (guild_id, user_id)
_kicking_users: set[tuple[int, int]] = set()
# Cached optional admin-only log channel ID
_log_channel_id: int | None = None


def _sanitize_channel_name(raw_name: str) -> str:
    """Normalize a candidate name to Discord's text-channel naming rules."""
    cleaned = raw_name.strip().lower()
    cleaned = re.sub(r"[\s_]+", "-", cleaned)
    cleaned = re.sub(r"[^a-z0-9-]", "", cleaned)
    cleaned = re.sub(r"-{2,}", "-", cleaned).strip("-")
    return cleaned[:100]


def _is_safe_inconspicuous_name(name: str) -> bool:
    """Reject empty names or names containing obvious honeypot/trap keywords."""
    if not name:
        return False
    lowered = name.lower()
    return not any(term in lowered for term in FORBIDDEN_NAME_TERMS)


def _get_env_name_pool() -> list[str]:
    """Optional comma-separated HONEYPOT_CHANNEL_NAMES override from .env."""
    raw = os.getenv("HONEYPOT_CHANNEL_NAMES", "").strip()
    if not raw:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def pick_inconspicuous_name(guild: discord.Guild, configured_pool: list[str] | None = None) -> str:
    """Pick a random, inconspicuous, non-duplicate text channel name for the guild."""
    source_pool = configured_pool or _get_env_name_pool() or DEFAULT_NAME_POOL

    valid_names: list[str] = []
    for raw in source_pool:
        sanitized = _sanitize_channel_name(str(raw))
        if _is_safe_inconspicuous_name(sanitized) and sanitized not in valid_names:
            valid_names.append(sanitized)

    if not valid_names:
        valid_names = list(DEFAULT_NAME_POOL)

    existing_names = {ch.name.lower() for ch in guild.channels}
    available = [name for name in valid_names if name not in existing_names]
    if available:
        return random.choice(available)

    # All base names exist in this guild: append a small random suffix until unique
    base = random.choice(valid_names)
    for _ in range(50):
        suffix = str(random.randint(2, 999))
        candidate = f"{base[: 100 - len(suffix) - 1]}-{suffix}"
        if candidate not in existing_names:
            return candidate

    # Final deterministic fallback
    fallback_suffix = f"{random.randint(1000, 9999)}"
    return f"{base[: 100 - len(fallback_suffix) - 1]}-{fallback_suffix}"


async def ensure_honeypot_sections(client: discord.Client | None = None) -> int:
    """Initialize MongoDB honeypot documents and load active channel IDs into memory."""
    global _log_channel_id
    db = get_db()
    if db is None:
        return 0

    col = db[COLLECTION]
    cfg = await col.find_one({"_id": "config"})
    if not cfg:
        initial_pool = _get_env_name_pool() or list(DEFAULT_NAME_POOL)
        cfg = {
            "_id": "config",
            "name_pool": initial_pool,
            "log_channel_id": None,
        }
        await col.insert_one(cfg)

    _log_channel_id = cfg.get("log_channel_id")

    channels_doc = await col.find_one({"_id": "channels"})
    if not channels_doc:
        channels_doc = {"_id": "channels", "entries": {}}
        await col.insert_one(channels_doc)

    entries = dict(channels_doc.get("entries", {}))
    loaded_ids: set[int] = set()
    stale_keys: list[str] = []

    for key, meta in entries.items():
        if not str(key).isdigit():
            stale_keys.append(key)
            continue
        cid = int(key)
        # If the bot is connected and the guild is cached, prune channels deleted while offline
        if client is not None and isinstance(meta, dict) and meta.get("guild_id"):
            guild = client.get_guild(int(meta["guild_id"]))
            if guild is not None and guild.get_channel(cid) is None:
                stale_keys.append(key)
                continue
        loaded_ids.add(cid)

    if stale_keys:
        await col.update_one(
            {"_id": "channels"},
            {"$unset": {f"entries.{k}": "" for k in stale_keys}},
        )
        print(f"[HONEYPOT] Pruned {len(stale_keys)} deleted honeypot channel(s) on startup.")

    _honeypot_ids.clear()
    _honeypot_ids.update(loaded_ids)
    print(f"[HONEYPOT] Loaded {len(_honeypot_ids)} active honeypot channel(s).")
    return len(_honeypot_ids)


def get_honeypot_count() -> int:
    return len(_honeypot_ids)


async def _get_name_pool() -> list[str]:
    env_pool = _get_env_name_pool()
    if env_pool:
        return env_pool
    db = get_db()
    if db is None:
        return list(DEFAULT_NAME_POOL)
    cfg = await db[COLLECTION].find_one({"_id": "config"}) or {}
    pool = cfg.get("name_pool")
    return list(pool) if isinstance(pool, list) and pool else list(DEFAULT_NAME_POOL)


async def register_honeypot_channel(
    channel: discord.TextChannel,
    created_by: int,
) -> tuple[bool, str]:
    """Persist a newly created honeypot channel ID in MongoDB and memory."""
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected. Cannot persist honeypot channel."

    now_ist = await get_ist_now()
    entry = {
        "guild_id": channel.guild.id,
        "name": channel.name,
        "category_id": channel.category.id if channel.category else None,
        "category_name": channel.category.name if channel.category else "None",
        "created_at": now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
        "created_by": created_by,
    }
    await db[COLLECTION].update_one(
        {"_id": "channels"},
        {"$set": {f"entries.{channel.id}": entry}},
        upsert=True,
    )
    _honeypot_ids.add(channel.id)
    return True, "Registered"


async def unregister_honeypot_channel(channel_id: int) -> bool:
    """Remove a honeypot channel ID from memory and MongoDB."""
    was_tracked = channel_id in _honeypot_ids
    _honeypot_ids.discard(channel_id)

    db = get_db()
    if db is not None:
        result = await db[COLLECTION].update_one(
            {"_id": "channels"},
            {"$unset": {f"entries.{channel_id}": ""}},
        )
        return was_tracked or (result.modified_count > 0)
    return was_tracked


async def handle_honeypot_channel_delete(channel: discord.abc.GuildChannel) -> None:
    """Clean up registration gracefully if a honeypot channel is manually deleted."""
    if channel.id not in _honeypot_ids:
        return
    try:
        await unregister_honeypot_channel(channel.id)
        print(
            f"[HONEYPOT] Channel #{channel.name} ({channel.id}) was deleted; "
            "unregistered cleanly from active monitoring."
        )
    except Exception as e:
        print(f"[HONEYPOT] Error unregistering deleted channel {channel.id}: {e}")


async def set_honeypot_log_channel(channel: discord.TextChannel | None) -> tuple[bool, str]:
    """Set or clear the optional admin-only log channel for honeypot kick events."""
    global _log_channel_id
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."

    cid = channel.id if channel is not None else None
    await db[COLLECTION].update_one(
        {"_id": "config"},
        {"$set": {"log_channel_id": cid}},
        upsert=True,
    )
    _log_channel_id = cid
    if channel is None:
        return True, "Honeypot log channel cleared. Kick events will still be logged to console."
    return True, f"Honeypot kick logs will be sent to {channel.mention} (make sure it is admin-only)."


async def list_honeypot_channels(guild: discord.Guild) -> discord.ui.LayoutView:
    """Build an admin-only Components V2 panel listing all registered honeypot channels in this guild."""
    db = get_db()
    entries = {}
    if db is not None:
        doc = await db[COLLECTION].find_one({"_id": "channels"}) or {}
        entries = doc.get("entries", {})

    lines: list[str] = []
    for key, meta in entries.items():
        if not str(key).isdigit():
            continue
        cid = int(key)
        if isinstance(meta, dict) and meta.get("guild_id") and int(meta["guild_id"]) != guild.id:
            continue
        ch = guild.get_channel(cid)
        if ch is not None:
            cat_name = ch.category.name if ch.category else "No Category"
            lines.append(f"- {ch.mention} (`#{ch.name}`, ID: `{cid}`) • Category: **{cat_name}**")
        else:
            stored_name = meta.get("name", "unknown") if isinstance(meta, dict) else "unknown"
            lines.append(f"- `#{stored_name}` (ID: `{cid}`) • *Channel missing / deleted*")

    body = "\n".join(lines) if lines else "No honeypot channels are currently registered."
    if _log_channel_id:
        log_ch = guild.get_channel(_log_channel_id)
        log_label = log_ch.mention if log_ch else f"ID `{_log_channel_id}` (missing)"
        body += f"\n\n**Admin Log Channel:** {log_label}"

    return v2_card(
        body,
        title=f"## {EMOJI_HONEYPOT} Active Honeypot Channels",
        footer=f"{len(lines)} registered channel(s)",
        accent=ACCENT_WARNING,
    )


async def _log_kick_event(
    guild: discord.Guild,
    member: discord.abc.User,
    channel: discord.abc.GuildChannel,
    succeeded: bool,
    detail: str,
) -> None:
    """Log kick attempts to console and optional admin-only log channel using Components V2."""
    now_ist = await get_ist_now()
    timestamp = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
    status = "SUCCESS" if succeeded else f"FAILED ({detail})"

    print(
        f"[HONEYPOT] [{timestamp}] Action: KICK | Status: {status} | "
        f"User: {member} ({member.id}) | Channel: #{channel.name} ({channel.id})"
    )

    if not _log_channel_id:
        return
    log_channel = guild.get_channel(_log_channel_id)
    if not isinstance(log_channel, discord.TextChannel):
        return

    title = f"## {EMOJI_HONEYPOT} Honeypot Triggered — Kick Succeeded" if succeeded else f"## {EMOJI_HONEYPOT} Honeypot Triggered — Kick Failed"
    body = (
        f"**User:** {member} (`{member.id}`)\n"
        f"**Channel:** `#{channel.name}` (`{channel.id}`)\n"
        f"**Action:** Kick\n"
        f"**Result:** {status}"
    )
    avatar_url = member.display_avatar.url if hasattr(member, "display_avatar") and member.display_avatar else None
    view = v2_card(
        body,
        title=title,
        footer=timestamp,
        accent=ACCENT_DANGER if succeeded else ACCENT_WARNING,
        thumbnail_url=avatar_url,
    )

    try:
        await log_channel.send(view=view)
    except Exception as e:
        print(f"[HONEYPOT] Failed to send admin log message to {_log_channel_id}: {e}")


def is_exempt_from_honeypot(guild: discord.Guild, member: discord.Member) -> bool:
    """Check Discord-native exemptions (owner, Administrator permission, bot itself, other bots)."""
    if member.bot:
        return True
    if guild.me is not None and member.id == guild.me.id:
        return True
    if guild.owner_id is not None and member.id == guild.owner_id:
        return True
    if member.guild_permissions.administrator:
        return True
    return False


async def handle_honeypot_message(message: discord.Message) -> bool:
    """Monitor registered honeypot channels and kick non-admin members who send a message.

    Returns True if the message was in a registered honeypot channel (so callers can skip XP).
    """
    if message.guild is None:
        return False
    if message.channel.id not in _honeypot_ids:
        return False

    # Ignore bots, webhooks, and non-user system messages
    if message.author.bot or message.webhook_id is not None:
        return True
    if message.type not in USER_MESSAGE_TYPES:
        return True

    guild = message.guild
    member = message.author if isinstance(message.author, discord.Member) else guild.get_member(message.author.id)
    if member is None:
        return True

    if is_exempt_from_honeypot(guild, member):
        return True

    lock_key = (guild.id, member.id)
    if lock_key in _kicking_users:
        return True

    _kicking_users.add(lock_key)
    try:
        bot_member = guild.me
        if bot_member is None or not bot_member.guild_permissions.kick_members:
            await _log_kick_event(
                guild,
                member,
                message.channel,
                succeeded=False,
                detail="Bot lacks Kick Members permission",
            )
            return True

        if member.top_role >= bot_member.top_role:
            await _log_kick_event(
                guild,
                member,
                message.channel,
                succeeded=False,
                detail="Member has an equal or higher role than the bot",
            )
            return True

        await member.kick(reason=KICK_REASON)
        await _log_kick_event(
            guild,
            member,
            message.channel,
            succeeded=True,
            detail=KICK_REASON,
        )
    except discord.NotFound:
        await _log_kick_event(
            guild,
            member,
            message.channel,
            succeeded=False,
            detail="Member left the server before kick completed",
        )
    except discord.Forbidden:
        await _log_kick_event(
            guild,
            member,
            message.channel,
            succeeded=False,
            detail="Discord denied kick (missing permission or role hierarchy)",
        )
    except discord.HTTPException as e:
        detail = f"Discord API error (HTTP {e.status}): {e.text}"
        await _log_kick_event(
            guild,
            member,
            message.channel,
            succeeded=False,
            detail=detail,
        )
    except Exception as e:
        await _log_kick_event(
            guild,
            member,
            message.channel,
            succeeded=False,
            detail=f"Unexpected error: {e}",
        )
    finally:
        _kicking_users.discard(lock_key)

    return True


async def create_honeypot_channel(
    guild: discord.Guild,
    category: discord.CategoryChannel,
    admin_user_id: int,
) -> tuple[bool, str]:
    """Validate permissions/limits, create an inconspicuous channel under category, and register it."""
    bot_member = guild.me
    if bot_member is None:
        return False, "Could not resolve bot member in this server."

    # Verify Manage Channels & Kick Members permissions
    cat_perms = category.permissions_for(bot_member)
    if not bot_member.guild_permissions.manage_channels and not cat_perms.manage_channels:
        return False, "I need the **Manage Channels** permission to create a honeypot channel."

    if not bot_member.guild_permissions.kick_members:
        return False, "I need the **Kick Members** permission before creating a honeypot channel."

    # Verify category still exists and is not full
    live_category = guild.get_channel(category.id)
    if not isinstance(live_category, discord.CategoryChannel):
        return False, "The selected category no longer exists."

    if len(live_category.channels) >= CATEGORY_CHANNEL_LIMIT:
        return False, f"Category **{live_category.name}** is full ({CATEGORY_CHANNEL_LIMIT} channels max)."

    name_pool = await _get_name_pool()
    channel_name = pick_inconspicuous_name(guild, name_pool)

    try:
        # Inherit category permissions directly (no custom overwrites that expose it to regular members)
        channel = await guild.create_text_channel(
            name=channel_name,
            category=live_category,
            reason=f"Created channel under {live_category.name}",
        )
    except discord.Forbidden:
        return False, f"I don't have permission to create a text channel in **{live_category.name}**."
    except discord.HTTPException as e:
        return False, f"Failed to create channel due to a Discord API error (HTTP {e.status}): {e.text}"
    except Exception as e:
        return False, f"Unexpected error creating channel: {e}"

    ok, msg = await register_honeypot_channel(channel, created_by=admin_user_id)
    if not ok:
        # Clean up the created channel if persistence failed so we don't leave an untracked channel
        try:
            await channel.delete(reason="Rollback: failed to register honeypot channel in database")
        except Exception:
            pass
        return False, f"Channel creation rolled back: {msg}"

    # Verify bot can actually see messages in the inherited category permissions
    ch_perms = channel.permissions_for(bot_member)
    warning = ""
    if not ch_perms.view_channel:
        warning = (
            "\n\n⚠️ **Heads-up:** The bot currently lacks **View Channel** in this category, "
            "so it won't receive messages there until it can view the category."
        )

    return True, (
        f"Honeypot channel created and **monitoring is active**.\n"
        f"- **Channel:** {channel.mention} (`#{channel.name}`)\n"
        f"- **Category:** {live_category.name}\n"
        f"- **Action:** Non-administrators who send a message here will be automatically kicked."
        f"{warning}"
    )


def build_honeypot_create_view(admin_user_id: int) -> discord.ui.LayoutView:
    """Build the ephemeral Components V2 category-selection panel for /honeypot_create."""
    view = OwnedLayoutView(owner_id=admin_user_id, timeout=180)
    container = discord.ui.Container(accent_color=ACCENT_PRIMARY)
    container.add_item(
        discord.ui.TextDisplay(
            f"## {EMOJI_HONEYPOT} Create Honeypot Channel\n"
            "Select a category below to create an inconspicuous honeypot channel. "
            "It will inherit that category's permissions."
        )
    )
    container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

    cat_select = discord.ui.ChannelSelect(
        placeholder="Select a category for the honeypot channel...",
        channel_types=[discord.ChannelType.category],
        min_values=1,
        max_values=1,
    )
    exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger)

    async def on_category_select(interaction: discord.Interaction):
        if view._locked:
            return
        if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message(
                view=v2_error("You need the **Administrator** permission to create a honeypot channel."),
                ephemeral=True,
            )

        selected = cat_select.values[0]
        live_category = interaction.guild.get_channel(selected.id) if interaction.guild else None
        if not isinstance(live_category, discord.CategoryChannel):
            view.disable_all()
            view.stop()
            return await interaction.response.edit_message(
                view=v2_error("The selected category no longer exists. Please run `/honeypot_create` again."),
            )

        view._locked = True
        await interaction.response.defer(ephemeral=True)
        ok, reply = await create_honeypot_channel(interaction.guild, live_category, interaction.user.id)
        view.disable_all()
        view.stop()
        result_view = v2_result(ok, reply, title="Honeypot Channel" if ok else "Honeypot Error")
        try:
            await interaction.edit_original_response(view=result_view)
        except discord.HTTPException:
            await interaction.followup.send(view=result_view, ephemeral=True)

    async def on_exit(interaction: discord.Interaction):
        view.disable_all()
        view.stop()
        await interaction.response.edit_message(
            view=v2_card("Exited without creating a honeypot channel.", title=f"## {EMOJI_HONEYPOT} Create Honeypot Channel", accent=ACCENT_MUTED),
        )

    cat_select.callback = on_category_select
    exit_btn.callback = on_exit
    container.add_item(discord.ui.ActionRow(cat_select))
    container.add_item(discord.ui.ActionRow(exit_btn))
    view.add_item(container)
    return view

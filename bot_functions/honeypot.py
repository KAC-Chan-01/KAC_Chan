import math
import os
import random
import re
import time
from datetime import datetime, timedelta, timezone

import discord
from discord.ext import tasks
from pymongo.errors import PyMongoError

from bot_functions.birthdays import get_ist_now
from shared_functions.database import get_db
from bot_functions.ui import (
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
LOGS_COLLECTION = "honeypot_logs"
LOGS_PER_PAGE = 8
SOFTBAN_REASON = "Honeypot channel interaction"
DELETE_MESSAGE_SECONDS = 604800  # 7 days (Discord API maximum for message purge on ban)
CATEGORY_CHANNEL_LIMIT = 50

# 15 ambiguous, everyday Discord channel names for creation & daily rotation
DEFAULT_NAME_POOL = [
    "general-lounge",
    "chill-chat",
    "off-topic-chat",
    "random-thoughts",
    "media-share",
    "daily-chat",
    "community-hub",
    "hangout-spot",
    "casual-talk",
    "server-lounge",
    "late-night-chat",
    "open-chat",
    "free-talk",
    "quick-chat",
    "lobby-chat",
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

DEFAULT_BAN_DM_MESSAGE = (
    "You have been banned from **{server}** for sending a message in **#{channel}**, "
    "a honeypot channel meant to catch spammers and bots."
)

DEFAULT_INFO_BUTTON_MESSAGE = (
    "This is a **Honeypot anti-spam trap channel** designed to catch compromised accounts "
    "and automated scam/spam bots before they can flood the rest of the server.\n\n"
    "**Why it exists:**\n"
    "- Spam bots blindly post scam links across every visible channel. "
    "Posting here instantly flags and removes them while purging their messages from the last 7 days.\n"
    "- **1st offence:** Instant softban (banned, messages purged, then immediately unbanned).\n"
    "- **Repeat offences:** Escalating timed bans (`offence - 1` days) with automatic unban.\n\n"
    "**Don't worry:** Pressing this button is completely safe — just **do not type or send any messages** in this channel."
)

# In-memory cache of registered honeypot channel IDs (loaded on startup)
_honeypot_ids: set[int] = set()
# In-memory guard preventing duplicate concurrent bans for the same (guild_id, user_id)
_banning_users: set[tuple[int, int]] = set()
# In-memory guard preventing duplicate manual-unban logs when the bot itself unbans a user
_bot_unbanning: set[tuple[int, int]] = set()
# In-memory guard preventing duplicate delete logs when /honeypot config removes a channel
_deleting_ids: set[int] = set()
# Cached optional admin-only log channel ID
_log_channel_id: int | None = None
# Cached punishment mode: 'ban' (softban + escalating timed ban) or 'kick'
_punishment_mode: str = "ban"
# Cached editable message templates (reloaded via ensure_honeypot_sections & live DB read)
_ban_dm_message: str = DEFAULT_BAN_DM_MESSAGE
_info_button_message: str = DEFAULT_INFO_BUTTON_MESSAGE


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


def pick_inconspicuous_name(
    guild: discord.Guild,
    configured_pool: list[str] | None = None,
    exclude_name: str | None = None,
) -> str:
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
    if exclude_name:
        existing_names.add(exclude_name.lower())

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

    fallback_suffix = f"{random.randint(1000, 9999)}"
    return f"{base[: 100 - len(fallback_suffix) - 1]}-{fallback_suffix}"


async def ensure_honeypot_sections(client: discord.Client | None = None) -> int:
    """Initialize MongoDB honeypot documents and load active channel IDs into memory."""
    global _log_channel_id, _punishment_mode, _ban_dm_message, _info_button_message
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
            "punishment_mode": "ban",
            "ban_dm_message": DEFAULT_BAN_DM_MESSAGE,
            "info_button_message": DEFAULT_INFO_BUTTON_MESSAGE,
        }
        await col.insert_one(cfg)
    else:
        # Refresh default pool if DB still has legacy empty pool
        if not cfg.get("name_pool"):
            await col.update_one({"_id": "config"}, {"$set": {"name_pool": list(DEFAULT_NAME_POOL)}})

    _log_channel_id = cfg.get("log_channel_id")
    raw_mode = str(cfg.get("punishment_mode") or "ban").strip().lower()
    _punishment_mode = "kick" if raw_mode == "kick" else "ban"
    _ban_dm_message = (cfg.get("ban_dm_message") or "").strip() or DEFAULT_BAN_DM_MESSAGE
    _info_button_message = (cfg.get("info_button_message") or "").strip() or DEFAULT_INFO_BUTTON_MESSAGE

    for doc_id in ("channels", "offences", "pending_unbans"):
        existing = await col.find_one({"_id": doc_id})
        if not existing:
            await col.insert_one({"_id": doc_id, "entries": {}})

    try:
        await db[LOGS_COLLECTION].create_index([("guild_id", 1), ("timestamp", -1)])
    except Exception:
        pass

    channels_doc = await col.find_one({"_id": "channels"}) or {}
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


async def get_honeypot_punishment_mode() -> str:
    """Return active honeypot punishment mode ('ban' or 'kick')."""
    global _punishment_mode
    db = get_db()
    if db is not None:
        try:
            cfg = await db[COLLECTION].find_one({"_id": "config"}, projection={"punishment_mode": 1}) or {}
            raw = str(cfg.get("punishment_mode") or "").strip().lower()
            if raw in ("ban", "kick"):
                _punishment_mode = raw
        except Exception:
            pass
    return _punishment_mode


async def set_honeypot_punishment_mode(mode: str) -> tuple[bool, str]:
    """Set honeypot punishment mode to 'ban' or 'kick' in MongoDB and memory."""
    global _punishment_mode
    clean = str(mode or "").strip().lower()
    if clean not in ("ban", "kick"):
        return False, "Invalid punishment mode. Choose **ban** or **kick**."
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    await db[COLLECTION].update_one(
        {"_id": "config"},
        {"$set": {"punishment_mode": clean}},
        upsert=True,
    )
    _punishment_mode = clean
    if clean == "kick":
        return True, "Honeypot punishment mode set to **Kick** (offenders are kicked and their trigger message is deleted)."
    return True, "Honeypot punishment mode set to **Ban** (1st offence = instant softban; repeat offences = escalating timed ban)."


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
        "last_rotated_date": now_ist.strftime("%Y-%m-%d"),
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
    if channel.id in _deleting_ids:
        return
    if channel.id not in _honeypot_ids:
        return
    try:
        await unregister_honeypot_channel(channel.id)
        await _log_honeypot_event(
            guild=channel.guild,
            user_label=None,
            user_id=None,
            channel_label=f"`#{channel.name}` (`{channel.id}`)",
            action_label="Channel Deleted",
            succeeded=True,
            detail="Honeypot channel was deleted and unregistered from monitoring.",
        )
        print(
            f"[HONEYPOT] Channel #{channel.name} ({channel.id}) was deleted; "
            "unregistered cleanly from active monitoring."
        )
    except Exception as e:
        print(f"[HONEYPOT] Error unregistering deleted channel {channel.id}: {e}")


async def set_honeypot_log_channel(channel: discord.TextChannel | None) -> tuple[bool, str]:
    """Set or clear the optional admin-only log channel for honeypot moderation events."""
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
        return True, "Honeypot log channel cleared. Events will still be logged to console."
    return True, f"Honeypot logs will be sent to {channel.mention} (make sure it is admin-only)."


async def list_honeypot_channels(guild: discord.Guild) -> discord.ui.LayoutView:
    """Build an admin-only Components V2 panel grouped by assigned category and its honeypot channels."""
    db = get_db()
    entries = {}
    if db is not None:
        doc = await db[COLLECTION].find_one({"_id": "channels"}) or {}
        entries = doc.get("entries", {})

    # Group honeypot channels by their assigned category
    # Key: (sort_tier, position, lower_name, category_id) -> {"name": str, "channels": list[str]}
    grouped: dict[tuple[int, int, str, int], dict] = {}
    total_channels = 0

    for key, meta in entries.items():
        if not str(key).isdigit():
            continue
        cid = int(key)
        meta_dict = meta if isinstance(meta, dict) else {}
        if meta_dict.get("guild_id") and int(meta_dict["guild_id"]) != guild.id:
            continue

        total_channels += 1
        ch = guild.get_channel(cid)
        cat: discord.CategoryChannel | None = None
        if ch is not None and isinstance(ch.category, discord.CategoryChannel):
            cat = ch.category
        elif meta_dict.get("category_id"):
            maybe_cat = guild.get_channel(int(meta_dict["category_id"]))
            if isinstance(maybe_cat, discord.CategoryChannel):
                cat = maybe_cat

        if cat is not None:
            group_key = (0, cat.position, cat.name.lower(), cat.id)
            cat_label = cat.name
        else:
            stored_cat = str(meta_dict.get("category_name") or "").strip()
            if stored_cat and stored_cat.lower() != "none":
                group_key = (1, 0, stored_cat.lower(), int(meta_dict.get("category_id") or 0))
                cat_label = f"{stored_cat} (category deleted)"
            else:
                group_key = (2, 0, "no category", 0)
                cat_label = "No Category"

        bucket = grouped.setdefault(group_key, {"name": cat_label, "channels": []})
        if ch is not None:
            bucket["channels"].append(f"- {ch.mention} (`#{ch.name}`)")
        else:
            stored_name = str(meta_dict.get("name") or "unknown")
            bucket["channels"].append(f"- `#{stored_name}` *(channel missing / deleted)*")

    sections: list[str] = []
    for group_key in sorted(grouped.keys()):
        bucket = grouped[group_key]
        ch_lines = "\n".join(bucket["channels"])
        sections.append(f"**📁 {bucket['name']}**\n{ch_lines}")

    body = "\n\n".join(sections) if sections else "No honeypot categories or channels are currently assigned."
    active_mode = await get_honeypot_punishment_mode()
    mode_label = "Kick" if active_mode == "kick" else "Ban (Softban + Escalating Timed Ban)"
    body += f"\n\n**Punishment Mode:** {mode_label}"
    if _log_channel_id:
        log_ch = guild.get_channel(_log_channel_id)
        log_label = log_ch.mention if log_ch else f"ID `{_log_channel_id}` (missing)"
        body += f"\n**Admin Log Channel:** {log_label}"

    cat_count = len(grouped)
    cat_word = "category" if cat_count == 1 else "categories"
    ch_word = "channel" if total_channels == 1 else "channels"

    return v2_card(
        body,
        title=f"## {EMOJI_HONEYPOT} Honeypot Categories & Channels",
        footer=f"{cat_count} assigned {cat_word} • {total_channels} honeypot {ch_word} • Names rotate daily",
        accent=ACCENT_WARNING,
    )


def _snapshot_member_roles(member: discord.Member) -> list[dict]:
    """Capture all non-@everyone roles held by a member (highest to lowest)."""
    return [
        {"id": r.id, "name": r.name}
        for r in reversed(member.roles)
        if not r.is_default()
    ]


def _format_roles_discord(roles: list[dict] | None) -> str:
    if not roles:
        return "None"
    parts = []
    for r in roles[:25]:
        rid = r.get("id")
        name = r.get("name") or str(rid)
        parts.append(f"<@&{rid}>" if rid else f"`@{name}`")
    if len(roles) > 25:
        parts.append(f"+{len(roles) - 25} more")
    return ", ".join(parts)


def _format_roles_plain(roles: list[dict] | None) -> list[str]:
    if not roles:
        return []
    return [str(r.get("name") or r.get("id") or "") for r in roles if r.get("name") or r.get("id")]


def _summarize_trigger_message(message: discord.Message) -> str:
    """Capture what the user sent in the honeypot channel (text, attachments, stickers, embeds)."""
    parts: list[str] = []
    text = (message.content or "").strip()
    if text:
        parts.append(text[:800] + ("…" if len(text) > 800 else ""))
    if message.attachments:
        att_list = ", ".join(f"{a.filename} ({a.url})" for a in message.attachments[:5])
        parts.append(f"[Attachments: {att_list}]")
    if message.stickers:
        stk_list = ", ".join(s.name for s in message.stickers[:5])
        parts.append(f"[Stickers: {stk_list}]")
    if message.embeds:
        emb_titles = [e.title or e.description[:60] for e in message.embeds[:3] if e.title or e.description]
        if emb_titles:
            parts.append(f"[Embeds: {'; '.join(emb_titles)}]")
        else:
            parts.append(f"[{len(message.embeds)} embed(s)]")
    return "\n".join(parts) if parts else "(empty message)"


async def _resolve_log_channel(guild: discord.Guild):
    """Resolve the configured admin log channel from memory or MongoDB."""
    global _log_channel_id
    cid = _log_channel_id
    if not cid:
        db = get_db()
        if db is not None:
            cfg = await db[COLLECTION].find_one({"_id": "config"}, {"log_channel_id": 1}) or {}
            cid = cfg.get("log_channel_id")
            _log_channel_id = int(cid) if cid and str(cid).isdigit() else None
            cid = _log_channel_id
    if not cid:
        return None
    ch = guild.get_channel(int(cid))
    if ch is None:
        try:
            ch = await guild.fetch_channel(int(cid))
        except Exception:
            return None
    if isinstance(ch, (discord.TextChannel, discord.Thread)):
        return ch
    return None


async def _record_honeypot_log(
    guild_id: int,
    action_label: str,
    channel_label: str,
    detail: str,
    succeeded: bool = True,
    user_label: str | None = None,
    user_id: int | None = None,
    offence_num: int | None = None,
    timestamp_ist: str | None = None,
    message_content: str | None = None,
    roles: list[dict] | None = None,
) -> None:
    """Persist a honeypot event record in MongoDB for paginated /honeypot logs and the Web UI."""
    db = get_db()
    if db is None:
        return
    if not timestamp_ist:
        now_ist = await get_ist_now()
        timestamp_ist = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
    doc = {
        "guild_id": int(guild_id),
        "timestamp": time.time(),
        "timestamp_ist": timestamp_ist,
        "action": str(action_label),
        "succeeded": bool(succeeded),
        "user_label": str(user_label) if user_label else None,
        "user_id": int(user_id) if user_id is not None else None,
        "channel": str(channel_label),
        "offence_num": int(offence_num) if offence_num is not None else None,
        "detail": str(detail),
        "message_content": str(message_content) if message_content is not None else None,
        "roles": list(roles) if roles is not None else None,
    }
    try:
        await db[LOGS_COLLECTION].insert_one(doc)
    except Exception as e:
        print(f"[HONEYPOT] Failed to persist event log: {e}")


async def _fetch_honeypot_logs_page(
    guild: discord.Guild,
    page: int,
    per_page: int = LOGS_PER_PAGE,
) -> tuple[bool, dict | str]:
    """Fetch one page of honeypot event logs for the guild (newest first)."""
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."

    col = db[LOGS_COLLECTION]
    query = {"guild_id": guild.id}
    total_events = await col.count_documents(query)
    if total_events == 0:
        return True, {
            "page": 1,
            "max_page": 1,
            "total_events": 0,
            "body": "No honeypot events have been logged yet.",
        }

    max_page = max(1, math.ceil(total_events / per_page))
    page = max(1, min(page, max_page))
    skip = (page - 1) * per_page

    docs = []
    cursor = col.find(query).sort("timestamp", -1).skip(skip).limit(per_page)
    async for doc in cursor:
        docs.append(doc)

    blocks: list[str] = []
    for item in docs:
        icon = "✅" if item.get("succeeded", True) else "❌"
        action = str(item.get("action") or "Event")
        offence = item.get("offence_num")
        offence_part = f" • Offence #{offence}" if offence is not None else ""

        ts = item.get("timestamp")
        if isinstance(ts, (int, float)) and ts > 0:
            time_part = f"<t:{int(ts)}:f> (<t:{int(ts)}:R>)"
        else:
            time_part = str(item.get("timestamp_ist") or "Unknown time")

        header = f"{icon} **{action}**{offence_part} — {time_part}"

        meta_parts: list[str] = []
        user_label = item.get("user_label")
        user_id = item.get("user_id")
        if user_label and user_id is not None:
            meta_parts.append(f"User: `{user_label}` (`{user_id}`)")
        elif user_label:
            meta_parts.append(f"User: `{user_label}`")
        elif user_id is not None:
            meta_parts.append(f"User: <@{user_id}> (`{user_id}`)")

        channel_str = str(item.get("channel") or "").strip()
        if channel_str:
            meta_parts.append(f"Channel: {channel_str}")

        detail = str(item.get("detail") or "").strip()
        if len(detail) > 220:
            detail = detail[:217] + "..."

        entry_lines = [header]
        if meta_parts:
            entry_lines.append(" • ".join(meta_parts))
        msg_content = str(item.get("message_content") or "").strip()
        if msg_content:
            clipped = msg_content[:180] + ("…" if len(msg_content) > 180 else "")
            entry_lines.append(f"Sent: `{clipped.replace('`', "'")}`")
        saved_roles = item.get("roles")
        if isinstance(saved_roles, list):
            role_names = _format_roles_plain(saved_roles)
            entry_lines.append(f"Roles before ban: {', '.join('@' + n for n in role_names[:12]) if role_names else 'None'}")
        if detail:
            entry_lines.append(f"-# {detail}")
        blocks.append("\n".join(entry_lines))

    return True, {
        "page": page,
        "max_page": max_page,
        "total_events": total_events,
        "body": "\n\n".join(blocks),
    }


class HoneypotLogsView(OwnedLayoutView):
    """Interactive text-only Components V2 paginated viewer for honeypot event logs."""

    def __init__(
        self,
        guild: discord.Guild,
        per_page: int,
        page_data: dict,
        owner_id: int | None = None,
    ):
        super().__init__(owner_id=owner_id, timeout=180)
        self.guild = guild
        self.per_page = per_page
        self.page_data = page_data
        self._render_seq = 0
        self._render()

    def _render(self) -> None:
        self.clear_items()
        data = self.page_data
        page = data["page"]
        max_page = data["max_page"]
        total_events = data["total_events"]
        event_word = "event" if total_events == 1 else "events"

        container = discord.ui.Container(accent_color=ACCENT_WARNING)
        container.add_item(discord.ui.TextDisplay(f"### {EMOJI_HONEYPOT} Honeypot Event Logs"))
        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        container.add_item(discord.ui.TextDisplay(data["body"]))
        container.add_item(
            discord.ui.TextDisplay(f"-# Page {page} of {max_page} • {total_events} total {event_word}")
        )

        if max_page > 1:
            prev_btn = discord.ui.Button(
                label="◀ Previous",
                style=discord.ButtonStyle.secondary,
                disabled=(page <= 1),
            )
            next_btn = discord.ui.Button(
                label="Next ▶",
                style=discord.ButtonStyle.secondary,
                disabled=(page >= max_page),
            )

            async def on_prev(interaction: discord.Interaction) -> None:
                await interaction.response.defer()
                await self._update_view(interaction, self.page_data["page"] - 1)

            async def on_next(interaction: discord.Interaction) -> None:
                await interaction.response.defer()
                await self._update_view(interaction, self.page_data["page"] + 1)

            prev_btn.callback = on_prev
            next_btn.callback = on_next
            container.add_item(discord.ui.ActionRow(prev_btn, next_btn))

        self.add_item(container)

    async def _update_view(self, interaction: discord.Interaction, target_page: int) -> None:
        self._render_seq += 1
        my_seq = self._render_seq

        ok, result = await _fetch_honeypot_logs_page(self.guild, target_page, self.per_page)
        if my_seq != self._render_seq:
            return
        if not ok:
            await interaction.followup.send(view=v2_error(str(result)), ephemeral=True)
            return

        self.page_data = result
        self._render()
        await interaction.edit_original_response(
            view=self,
            allowed_mentions=discord.AllowedMentions.none(),
        )


async def build_honeypot_logs_view(
    guild: discord.Guild,
    page: int | None = 1,
    per_page: int = LOGS_PER_PAGE,
    owner_id: int | None = None,
) -> tuple[bool, discord.ui.LayoutView | str]:
    """Build the paginated text-only Components V2 /honeypot logs view."""
    target_page = 1 if page is None else page
    ok, result = await _fetch_honeypot_logs_page(guild, target_page, per_page)
    if not ok:
        return False, str(result)
    return True, HoneypotLogsView(guild=guild, per_page=per_page, page_data=result, owner_id=owner_id)


async def _log_honeypot_event(
    guild: discord.Guild,
    user_label: str | None,
    user_id: int | None,
    channel_label: str,
    action_label: str,
    succeeded: bool,
    detail: str,
    avatar_url: str | None = None,
    offence_num: int | None = None,
    message_content: str | None = None,
    roles: list[dict] | None = None,
    accent: int | None = None,
) -> None:
    """Log honeypot actions to MongoDB, console, and configured admin log channel using Components V2."""
    now_ist = await get_ist_now()
    timestamp = now_ist.strftime("%Y-%m-%d %H:%M:%S IST")
    status = f"SUCCESS ({detail})" if succeeded else f"FAILED ({detail})"

    await _record_honeypot_log(
        guild_id=guild.id,
        action_label=action_label,
        channel_label=channel_label,
        detail=detail,
        succeeded=succeeded,
        user_label=user_label,
        user_id=user_id,
        offence_num=offence_num,
        timestamp_ist=timestamp,
        message_content=message_content,
        roles=roles,
    )

    offence_str = f" | Offence: #{offence_num}" if offence_num is not None else ""
    user_console = f"{user_label} ({user_id})" if user_label or user_id else "System"
    print(
        f"[HONEYPOT] [{timestamp}] Action: {action_label}{offence_str} | Status: {status} | "
        f"User: {user_console} | Channel: {channel_label}"
    )

    log_channel = await _resolve_log_channel(guild)
    if log_channel is None:
        return

    title = (
        f"## {EMOJI_HONEYPOT} Honeypot — {action_label}"
        if succeeded
        else f"## {EMOJI_HONEYPOT} Honeypot — {action_label} Failed"
    )
    body_lines: list[str] = []
    if user_label and user_id is not None:
        body_lines.append(f"**User:** {user_label} (`{user_id}`) <@{user_id}>")
    elif user_label:
        body_lines.append(f"**User:** {user_label}")
    elif user_id is not None:
        body_lines.append(f"**User:** <@{user_id}> (`{user_id}`)")
    body_lines.append(f"**Channel:** {channel_label}")
    body_lines.append(f"**Action:** {action_label}")
    if offence_num is not None:
        body_lines.append(f"**Offence:** #{offence_num}")
    body_lines.append(f"**Result:** {status}")
    if message_content is not None:
        safe_msg = message_content.replace("```", "'''")
        if len(safe_msg) > 900:
            safe_msg = safe_msg[:897] + "…"
        body_lines.append(f"**Message Sent:**\n```\n{safe_msg}\n```")
    if roles is not None:
        body_lines.append(f"**Roles Before Ban:** {_format_roles_discord(roles)}")

    if accent is None:
        if not succeeded:
            accent = ACCENT_WARNING
        elif "unban" in action_label.lower():
            accent = ACCENT_SUCCESS
        elif "channel" in action_label.lower():
            accent = ACCENT_PRIMARY
        else:
            accent = ACCENT_DANGER

    view = v2_card(
        "\n".join(body_lines),
        title=title,
        footer=timestamp,
        accent=accent,
        thumbnail_url=avatar_url,
    )

    try:
        await log_channel.send(view=view, allowed_mentions=discord.AllowedMentions.none())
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


async def _record_offence(guild_id: int, member: discord.Member, roles: list[dict] | None = None) -> int:
    """Atomically increment and return the user's honeypot offence count for this guild."""
    db = get_db()
    if db is None:
        return 1

    key = f"{guild_id}:{member.id}"
    now_ist = await get_ist_now()
    col = db[COLLECTION]
    await col.update_one(
        {"_id": "offences"},
        {
            "$inc": {f"entries.{key}.count": 1},
            "$set": {
                f"entries.{key}.guild_id": guild_id,
                f"entries.{key}.user_id": member.id,
                f"entries.{key}.username": str(member),
                f"entries.{key}.last_offence_at": now_ist.strftime("%Y-%m-%d %H:%M:%S IST"),
                f"entries.{key}.last_roles": list(roles or []),
            },
        },
        upsert=True,
    )
    doc = await col.find_one({"_id": "offences"}, projection={f"entries.{key}.count": 1}) or {}
    return int(doc.get("entries", {}).get(key, {}).get("count", 1))


async def _schedule_unban(
    guild_id: int,
    member: discord.Member,
    offence_count: int,
    ban_days: int,
    roles: list[dict] | None = None,
    unban_at: float | None = None,
) -> None:
    """Persist a scheduled unban (with pre-ban roles) in MongoDB so it survives bot restarts."""
    db = get_db()
    if db is None:
        raise RuntimeError("Database is not connected; refusing to ban without durable unban record.")

    if unban_at is None:
        unban_at = time.time() + (ban_days * 86400)
    unban_dt_utc = datetime.fromtimestamp(unban_at, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    key = f"{guild_id}:{member.id}"
    await db[COLLECTION].update_one(
        {"_id": "pending_unbans"},
        {
            "$set": {
                f"entries.{key}": {
                    "guild_id": guild_id,
                    "user_id": member.id,
                    "username": str(member),
                    "offence_count": offence_count,
                    "ban_days": ban_days,
                    "unban_at": unban_at,
                    "unban_at_utc": unban_dt_utc,
                    "roles": list(roles or []),
                }
            }
        },
        upsert=True,
    )


async def _cancel_scheduled_unban(guild_id: int, user_id: int) -> None:
    """Remove a pending unban record (used when a ban did not happen or instant softban unban succeeded)."""
    db = get_db()
    if db is None:
        return
    try:
        await db[COLLECTION].update_one(
            {"_id": "pending_unbans"},
            {"$unset": {f"entries.{guild_id}:{user_id}": ""}},
        )
    except Exception as e:
        print(f"[HONEYPOT] Failed clearing pending_unbans for {guild_id}:{user_id}: {e}")


async def _get_honeypot_message(field: str, fallback: str) -> str:
    """Read an editable honeypot message template from MongoDB with cached fallback."""
    db = get_db()
    if db is not None:
        try:
            cfg = await db[COLLECTION].find_one({"_id": "config"}, projection={field: 1}) or {}
            raw = (cfg.get(field) or "").strip()
            if raw:
                return raw
        except Exception:
            pass
    return fallback


async def _send_honeypot_ban_dm(
    guild: discord.Guild,
    member: discord.Member,
    channel_name: str,
    offence_count: int,
    ban_days: int,
    unban_at: float | None = None,
    mode: str = "ban",
) -> bool:
    """Send a pre-action DM explaining the honeypot kick or ban and unban status."""
    if mode == "kick":
        status_line = (
            "**Action Taken:** Kicked from the server (no ban applied).\n"
            "You can rejoin with an invite link — please do not post in honeypot channels."
        )
        notice_title = f"{EMOJI_HONEYPOT} Honeypot Kick Notice"
    elif ban_days <= 0:
        status_line = (
            "**Unban Status:** Unbanned instantly (1st offence softban).\n"
            "Your recent messages were purged, and you can rejoin the server immediately with an invite link."
        )
        notice_title = f"{EMOJI_HONEYPOT} Honeypot Ban Notice"
    else:
        unban_ts = int(unban_at if unban_at is not None else time.time() + (ban_days * 86400))
        day_label = "1 day" if ban_days == 1 else f"{ban_days} days"
        status_line = (
            f"**Unban Status:** Timed ban (**{day_label}**) — you will be automatically unbanned "
            f"**<t:{unban_ts}:R>** (<t:{unban_ts}:f>)."
        )
        notice_title = f"{EMOJI_HONEYPOT} Honeypot Ban Notice"

    custom_intro = await _get_honeypot_message("ban_dm_message", _ban_dm_message or DEFAULT_BAN_DM_MESSAGE)
    rendered_intro = (
        custom_intro
        .replace("{server}", guild.name)
        .replace("{channel}", channel_name)
    )
    body = f"{rendered_intro}\n\n{status_line}"
    card = v2_card(
        body,
        title=notice_title,
        footer=f"{guild.name} • Offence #{offence_count}",
        accent=ACCENT_DANGER,
    )
    try:
        await member.send(view=card)
        return True
    except (discord.Forbidden, discord.HTTPException):
        return False
    except Exception:
        return False


async def handle_honeypot_message(message: discord.Message) -> bool:
    """Monitor registered honeypot channels and softban / timed-ban non-admin offenders.

    Escalation formula:
    - 1st offence: Softban (ban + purge all messages up to 7d + instant unban).
    - Nth offence (N >= 2): Ban + purge all messages up to 7d for (N - 1) days, then auto-unban.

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
    if lock_key in _banning_users:
        return True

    _banning_users.add(lock_key)
    avatar_url = member.display_avatar.url if member.display_avatar else None
    ch_label = f"`#{message.channel.name}` (`{message.channel.id}`)"
    trigger_msg = _summarize_trigger_message(message)
    pre_ban_roles = _snapshot_member_roles(member)
    mode = await get_honeypot_punishment_mode()
    action_word = "Kick" if mode == "kick" else "Softban"
    try:
        bot_member = guild.me
        if mode == "kick":
            if bot_member is None or not bot_member.guild_permissions.kick_members:
                await _log_honeypot_event(
                    guild,
                    str(member),
                    member.id,
                    ch_label,
                    "Kick",
                    succeeded=False,
                    detail="Bot lacks Kick Members permission",
                    avatar_url=avatar_url,
                    message_content=trigger_msg,
                )
                return True
        else:
            if bot_member is None or not bot_member.guild_permissions.ban_members:
                await _log_honeypot_event(
                    guild,
                    str(member),
                    member.id,
                    ch_label,
                    "Softban",
                    succeeded=False,
                    detail="Bot lacks Ban Members permission",
                    avatar_url=avatar_url,
                    message_content=trigger_msg,
                )
                return True

        if member.top_role >= bot_member.top_role:
            await _log_honeypot_event(
                guild,
                str(member),
                member.id,
                ch_label,
                action_word,
                succeeded=False,
                detail="Member has an equal or higher role than the bot",
                avatar_url=avatar_url,
                message_content=trigger_msg,
            )
            return True

        offence_count = await _record_offence(guild.id, member, roles=pre_ban_roles)

        if mode == "kick":
            await _send_honeypot_ban_dm(
                guild,
                member,
                message.channel.name,
                offence_count,
                ban_days=0,
                mode="kick",
            )
            try:
                await message.delete()
            except Exception:
                pass
            await guild.kick(
                member,
                reason=f"{SOFTBAN_REASON} (Offence #{offence_count} — kick)",
            )
            await _log_honeypot_event(
                guild,
                str(member),
                member.id,
                ch_label,
                "Kicked",
                succeeded=True,
                detail="Kicked from server and deleted trigger message",
                avatar_url=avatar_url,
                offence_num=offence_count,
                message_content=trigger_msg,
                roles=pre_ban_roles,
            )
            return True

        ban_days = max(0, offence_count - 1)

        if ban_days == 0:
            # 1st offence: persist immediate unban record BEFORE banning so a crash never leaves a permanent ban
            await _schedule_unban(
                guild.id,
                member,
                offence_count,
                ban_days=0,
                roles=pre_ban_roles,
                unban_at=time.time(),
            )
            await _send_honeypot_ban_dm(
                guild,
                member,
                message.channel.name,
                offence_count,
                ban_days=0,
                mode="ban",
            )
            try:
                await guild.ban(
                    member,
                    reason=f"{SOFTBAN_REASON} (Offence #1 — softban)",
                    delete_message_seconds=DELETE_MESSAGE_SECONDS,
                )
            except Exception:
                await _cancel_scheduled_unban(guild.id, member.id)
                raise
            await _log_honeypot_event(
                guild,
                str(member),
                member.id,
                ch_label,
                "Softban (Banned)",
                succeeded=True,
                detail="Banned and purged last 7 days of server messages (instant unban follows)",
                avatar_url=avatar_url,
                offence_num=offence_count,
                message_content=trigger_msg,
                roles=pre_ban_roles,
            )
            _bot_unbanning.add(lock_key)
            try:
                await guild.unban(
                    member,
                    reason=f"{SOFTBAN_REASON} (Offence #1 — instant unban)",
                )
                await _cancel_scheduled_unban(guild.id, member.id)
                await _log_honeypot_event(
                    guild,
                    str(member),
                    member.id,
                    ch_label,
                    "Unban (Softban Complete)",
                    succeeded=True,
                    detail="Unbanned immediately after softban message purge",
                    avatar_url=avatar_url,
                    offence_num=offence_count,
                    roles=pre_ban_roles,
                    accent=ACCENT_SUCCESS,
                )
            except Exception as unban_err:
                await _log_honeypot_event(
                    guild,
                    str(member),
                    member.id,
                    ch_label,
                    "Unban (Softban)",
                    succeeded=False,
                    detail=f"Instant unban failed (scheduled for automatic retry): {unban_err}",
                    avatar_url=avatar_url,
                    offence_num=offence_count,
                    roles=pre_ban_roles,
                )
            finally:
                _bot_unbanning.discard(lock_key)
        else:
            # 2nd+ offence: persist unban record BEFORE banning so a DB failure never creates a permanent ban
            day_label = "1 day" if ban_days == 1 else f"{ban_days} days"
            unban_at = time.time() + (ban_days * 86400)
            await _schedule_unban(
                guild.id,
                member,
                offence_count,
                ban_days,
                roles=pre_ban_roles,
                unban_at=unban_at,
            )
            await _send_honeypot_ban_dm(
                guild,
                member,
                message.channel.name,
                offence_count,
                ban_days=ban_days,
                unban_at=unban_at,
            )
            try:
                await guild.ban(
                    member,
                    reason=f"{SOFTBAN_REASON} (Offence #{offence_count} — {day_label} ban)",
                    delete_message_seconds=DELETE_MESSAGE_SECONDS,
                )
            except Exception:
                await _cancel_scheduled_unban(guild.id, member.id)
                raise
            await _log_honeypot_event(
                guild,
                str(member),
                member.id,
                ch_label,
                f"Timed Ban ({day_label})",
                succeeded=True,
                detail=f"Banned for {day_label} with server message purge; auto-unban scheduled",
                avatar_url=avatar_url,
                offence_num=offence_count,
                message_content=trigger_msg,
                roles=pre_ban_roles,
            )
    except discord.NotFound:
        await _log_honeypot_event(
            guild,
            str(member),
            member.id,
            ch_label,
            "Softban",
            succeeded=False,
            detail="Member left the server before ban completed",
            avatar_url=avatar_url,
        )
    except discord.Forbidden:
        await _log_honeypot_event(
            guild,
            str(member),
            member.id,
            ch_label,
            "Softban",
            succeeded=False,
            detail="Discord denied ban (missing permission or role hierarchy)",
            avatar_url=avatar_url,
        )
    except discord.HTTPException as e:
        await _log_honeypot_event(
            guild,
            str(member),
            member.id,
            ch_label,
            "Softban",
            succeeded=False,
            detail=f"Discord API error (HTTP {e.status}): {e.text}",
            avatar_url=avatar_url,
        )
    except Exception as e:
        await _log_honeypot_event(
            guild,
            str(member),
            member.id,
            ch_label,
            "Softban",
            succeeded=False,
            detail=f"Unexpected error: {e}",
            avatar_url=avatar_url,
        )
    finally:
        _banning_users.discard(lock_key)

    return True


async def _get_honeypot_ban_stats(guild_id: int) -> tuple[int, int]:
    """Return (total_bans_triggered, unique_accounts_caught) for a guild from MongoDB."""
    db = get_db()
    if db is None:
        return 0, 0
    doc = await db[COLLECTION].find_one({"_id": "offences"}) or {}
    entries = doc.get("entries") or {}
    total_bans = 0
    unique_users = 0
    for item in entries.values():
        if not isinstance(item, dict):
            continue
        if int(item.get("guild_id") or 0) != guild_id:
            continue
        cnt = int(item.get("count") or 0)
        if cnt > 0:
            total_bans += cnt
            unique_users += 1
    return total_bans, unique_users


class HoneypotInfoView(discord.ui.View):
    """Persistent button shown below the Honeypot Warning Card explaining the trap & live ban count."""

    def __init__(self) -> None:
        super().__init__(timeout=None)

    @discord.ui.button(
        label="What is this channel?",
        emoji=EMOJI_HONEYPOT,
        style=discord.ButtonStyle.secondary,
        custom_id="kac:honeypot:info",
    )
    async def show_info(self, interaction: discord.Interaction, _button: discord.ui.Button) -> None:
        guild = interaction.guild
        total_bans, unique_users = await _get_honeypot_ban_stats(guild.id) if guild else (0, 0)
        ban_word = "ban" if total_bans == 1 else "bans"
        acct_word = "account" if unique_users == 1 else "accounts"

        info_intro = await _get_honeypot_message(
            "info_button_message",
            _info_button_message or DEFAULT_INFO_BUTTON_MESSAGE,
        )
        body = (
            f"{info_intro}\n\n"
            f"**Caught on this server so far:** **{total_bans:,}** {ban_word} triggered across **{unique_users:,}** unique {acct_word}."
        )
        view = v2_card(
            body,
            title=f"## {EMOJI_HONEYPOT} What is a Honeypot Channel?",
            footer="Only you can see this message • Stay safe and don't post here",
            accent=ACCENT_WARNING,
        )
        await interaction.response.send_message(view=view, ephemeral=True)


def register_honeypot_views(client: discord.Client) -> None:
    """Register persistent Honeypot button views on bot startup."""
    client.add_view(HoneypotInfoView())


async def _post_honeypot_warning(channel: discord.TextChannel) -> tuple[bool, str]:
    """Post the Honeypot Warning Card PNG with persistent info button inside the channel."""
    from bot_functions.honeypot_card import FALLBACK_WARNING_TEXT, get_honeypot_warning_card_file

    info_view = HoneypotInfoView()
    try:
        card_file = await get_honeypot_warning_card_file()
        await channel.send(file=card_file, view=info_view)
        return True, "image"
    except Exception as e:
        print(f"[HONEYPOT] Failed to render/send warning card in #{channel.name} ({channel.id}): {e}")
        try:
            await channel.send(FALLBACK_WARNING_TEXT, view=info_view)
            return True, "text_fallback"
        except Exception as text_err:
            print(f"[HONEYPOT] Failed to send fallback warning text in #{channel.name} ({channel.id}): {text_err}")
            return False, str(text_err)


async def create_honeypot_channel(
    guild: discord.Guild,
    category: discord.CategoryChannel,
    admin_user_id: int,
) -> tuple[bool, str]:
    """Validate permissions/limits, create an inconspicuous channel under category, post warning card, and register it."""
    bot_member = guild.me
    if bot_member is None:
        return False, "Could not resolve bot member in this server."

    cat_perms = category.permissions_for(bot_member)
    if not bot_member.guild_permissions.manage_channels and not cat_perms.manage_channels:
        return False, "I need the **Manage Channels** permission to create a honeypot channel."

    if not (bot_member.guild_permissions.ban_members or bot_member.guild_permissions.kick_members):
        return False, "I need the **Ban Members** or **Kick Members** permission before creating a honeypot channel."

    live_category = guild.get_channel(category.id)
    if not isinstance(live_category, discord.CategoryChannel):
        return False, "The selected category no longer exists."

    if len(live_category.channels) >= CATEGORY_CHANNEL_LIMIT:
        return False, f"Category **{live_category.name}** is full ({CATEGORY_CHANNEL_LIMIT} channels max)."

    name_pool = await _get_name_pool()
    channel_name = pick_inconspicuous_name(guild, name_pool)

    try:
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
        try:
            await channel.delete(reason="Rollback: failed to register honeypot channel in database")
        except Exception:
            pass
        return False, f"Channel creation rolled back: {msg}"

    # Post the Honeypot Warning Card inside the newly created channel
    warn_ok, warn_mode = await _post_honeypot_warning(channel)

    admin_member = guild.get_member(admin_user_id)
    admin_label = str(admin_member) if admin_member else f"Admin {admin_user_id}"
    await _log_honeypot_event(
        guild=guild,
        user_label=admin_label,
        user_id=admin_user_id,
        channel_label=f"`#{channel.name}` (`{channel.id}`)",
        action_label="Channel Created",
        succeeded=True,
        detail=f"Created in category '{live_category.name}' (warning: {warn_mode if warn_ok else 'failed'}).",
    )

    ch_perms = channel.permissions_for(bot_member)
    notes: list[str] = []
    if not ch_perms.view_channel:
        notes.append(
            "⚠️ **Heads-up:** The bot lacks **View Channel** in this category, "
            "so it won't receive messages there until it can view the category."
        )
    if not warn_ok:
        notes.append(f"⚠️ Could not post the warning message in {channel.mention}: `{warn_mode}`")
    elif warn_mode == "text_fallback":
        notes.append("ℹ️ Warning card image failed to send; posted the fallback text warning instead.")

    extra = ("\n\n" + "\n".join(notes)) if notes else ""
    return True, (
        f"Honeypot channel created and **monitoring is active**.\n"
        f"- **Channel:** {channel.mention} (`#{channel.name}`)\n"
        f"- **Category:** {live_category.name}\n"
        f"- **Moderation:** 1st offence = instant softban (message purge); 2nd+ offence = `(offence - 1)` day ban.\n"
        f"- **Rotation:** Channel name refreshes automatically every day."
        f"{extra}"
    )


async def _get_active_honeypot_by_category(guild: discord.Guild) -> dict[int, list[discord.TextChannel]]:
    """Return a mapping of category_id -> list of live honeypot TextChannels in this guild."""
    db = get_db()
    entries = {}
    if db is not None:
        doc = await db[COLLECTION].find_one({"_id": "channels"}) or {}
        entries = doc.get("entries", {})

    active_map: dict[int, list[discord.TextChannel]] = {}
    for key, meta in entries.items():
        if not str(key).isdigit():
            continue
        cid = int(key)
        meta_dict = meta if isinstance(meta, dict) else {}
        if meta_dict.get("guild_id") and int(meta_dict["guild_id"]) != guild.id:
            continue
        ch = guild.get_channel(cid)
        if isinstance(ch, discord.TextChannel) and isinstance(ch.category, discord.CategoryChannel):
            active_map.setdefault(ch.category.id, []).append(ch)
    return active_map


async def reconcile_honeypot_categories(
    guild: discord.Guild,
    selected_category_ids: set[int],
    admin_user_id: int,
) -> tuple[bool, str]:
    """Create honeypots for newly selected categories and delete honeypots for unselected ones."""
    active_map = await _get_active_honeypot_by_category(guild)
    current_cat_ids = set(active_map.keys())

    to_add = selected_category_ids - current_cat_ids
    to_remove = current_cat_ids - selected_category_ids

    if not to_add and not to_remove:
        return True, "No changes made — your honeypot categories are already up to date."

    added_lines: list[str] = []
    removed_lines: list[str] = []
    error_lines: list[str] = []

    admin_member = guild.get_member(admin_user_id)
    admin_label = str(admin_member) if admin_member else f"Admin {admin_user_id}"

    # 1. Create honeypot channels for newly selected categories (ordered by category position)
    add_cats: list[discord.CategoryChannel] = []
    for cat_id in to_add:
        cat = guild.get_channel(cat_id)
        if isinstance(cat, discord.CategoryChannel):
            add_cats.append(cat)
        else:
            error_lines.append(f"- Category ID `{cat_id}` no longer exists.")
    add_cats.sort(key=lambda c: (c.position, c.name.lower()))

    for cat in add_cats:
        ok, msg = await create_honeypot_channel(guild, cat, admin_user_id)
        if ok:
            new_ch = next((c for c in cat.text_channels if c.id in _honeypot_ids), None)
            if new_ch is not None:
                added_lines.append(f"- **{cat.name}** → {new_ch.mention} (`#{new_ch.name}`)")
            else:
                added_lines.append(f"- **{cat.name}** → created")
        else:
            error_lines.append(f"- **{cat.name}:** {msg}")

    # 2. Delete honeypot channels for unselected categories
    rem_cats = sorted(
        to_remove,
        key=lambda cid: (
            guild.get_channel(cid).position if isinstance(guild.get_channel(cid), discord.CategoryChannel) else 9999,
            cid,
        ),
    )
    for cat_id in rem_cats:
        cat_obj = guild.get_channel(cat_id)
        cat_name = cat_obj.name if isinstance(cat_obj, discord.CategoryChannel) else f"ID {cat_id}"
        for ch in active_map.get(cat_id, []):
            ch_name = ch.name
            ch_id = ch.id
            _deleting_ids.add(ch_id)
            try:
                try:
                    await ch.delete(reason=f"Honeypot disabled for category '{cat_name}' by {admin_label}")
                except discord.NotFound:
                    pass
                await unregister_honeypot_channel(ch_id)
                await _log_honeypot_event(
                    guild=guild,
                    user_label=admin_label,
                    user_id=admin_user_id,
                    channel_label=f"`#{ch_name}` (`{ch_id}`)",
                    action_label="Channel Removed",
                    succeeded=True,
                    detail=f"Removed from category '{cat_name}' via /honeypot config.",
                )
                removed_lines.append(f"- **{cat_name}** → `#{ch_name}` deleted")
            except discord.Forbidden:
                error_lines.append(f"- **{cat_name}:** Missing permission to delete `#{ch_name}`.")
            except discord.HTTPException as e:
                error_lines.append(f"- **{cat_name}:** Failed to delete `#{ch_name}` (HTTP {e.status}).")
            except Exception as e:
                error_lines.append(f"- **{cat_name}:** Error deleting `#{ch_name}`: {e}")
            finally:
                _deleting_ids.discard(ch_id)

    sections: list[str] = []
    if added_lines:
        sections.append("**✅ Added Honeypots:**\n" + "\n".join(added_lines))
    if removed_lines:
        sections.append("**🗑️ Removed Honeypots:**\n" + "\n".join(removed_lines))
    if error_lines:
        sections.append("**⚠️ Issues:**\n" + "\n".join(error_lines))

    summary = "\n\n".join(sections) if sections else "No changes applied."
    overall_ok = (len(added_lines) + len(removed_lines) > 0) or (len(error_lines) == 0)
    return overall_ok, summary


async def build_honeypot_config_view(guild: discord.Guild, admin_user_id: int) -> discord.ui.LayoutView:
    """Build the ephemeral Components V2 multi-category config panel for /honeypot config."""
    active_map = await _get_active_honeypot_by_category(guild)
    active_cat_ids = sorted(
        active_map.keys(),
        key=lambda cid: (
            guild.get_channel(cid).position if isinstance(guild.get_channel(cid), discord.CategoryChannel) else 9999,
            cid,
        ),
    )

    active_mode = await get_honeypot_punishment_mode()
    mode_label = "Kick" if active_mode == "kick" else "Ban (Softban + Escalating Timed Ban)"
    view = OwnedLayoutView(owner_id=admin_user_id, timeout=180)
    container = discord.ui.Container(accent_color=ACCENT_PRIMARY)
    container.add_item(
        discord.ui.TextDisplay(
            f"## {EMOJI_HONEYPOT} Honeypot Configuration\n"
            f"**Current Punishment Mode:** {mode_label} *(change via `/honeypot action` or the button below)*\n\n"
            "Select the categories that should have an active honeypot channel. "
            "Categories with an existing honeypot are already ticked — **select** new categories to create honeypots, "
            "or **unselect** existing ones to delete their honeypot channel."
        )
    )
    container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

    max_selectable = min(25, max(1, len(guild.categories)))
    default_vals = [
        discord.SelectDefaultValue(id=cid, type=discord.SelectDefaultValueType.channel)
        for cid in active_cat_ids[:25]
    ]
    cat_select = discord.ui.ChannelSelect(
        placeholder="Select categories for honeypot channels (clear to remove all)...",
        channel_types=[discord.ChannelType.category],
        min_values=0,
        max_values=max_selectable,
        default_values=default_vals,
    )
    next_mode = "ban" if active_mode == "kick" else "kick"
    toggle_btn = discord.ui.Button(
        label=f"Switch to {'Ban' if next_mode == 'ban' else 'Kick'}",
        style=discord.ButtonStyle.primary,
    )
    exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger)

    async def on_category_select(interaction: discord.Interaction):
        if view._locked:
            return
        if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message(
                view=v2_error("You need the **Administrator** permission to configure honeypots."),
                ephemeral=True,
            )

        view._locked = True
        await interaction.response.defer(ephemeral=True)
        selected_ids = {ch.id for ch in cat_select.values}
        ok, reply = await reconcile_honeypot_categories(interaction.guild, selected_ids, interaction.user.id)
        view.disable_all()
        view.stop()
        result_view = v2_result(ok, reply, title="Honeypot Configuration" if ok else "Honeypot Error")
        try:
            await interaction.edit_original_response(view=result_view)
        except discord.HTTPException:
            await interaction.followup.send(view=result_view, ephemeral=True)

    async def on_toggle_mode(interaction: discord.Interaction):
        if view._locked:
            return
        if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
            return await interaction.response.send_message(
                view=v2_error("You need the **Administrator** permission to configure honeypots."),
                ephemeral=True,
            )
        ok, reply = await set_honeypot_punishment_mode(next_mode)
        if not ok:
            return await interaction.response.send_message(view=v2_error(reply), ephemeral=True)
        refreshed = await build_honeypot_config_view(interaction.guild, admin_user_id)
        await interaction.response.edit_message(view=refreshed)

    async def on_exit(interaction: discord.Interaction):
        view.disable_all()
        view.stop()
        await interaction.response.edit_message(
            view=v2_card("Exited without changing honeypot configuration.", title=f"## {EMOJI_HONEYPOT} Honeypot Configuration", accent=ACCENT_MUTED),
        )

    cat_select.callback = on_category_select
    toggle_btn.callback = on_toggle_mode
    exit_btn.callback = on_exit
    container.add_item(discord.ui.ActionRow(cat_select))
    container.add_item(discord.ui.ActionRow(toggle_btn, exit_btn))
    view.add_item(container)
    return view


# ==============================================================================
# BACKGROUND LOOP: TIMED AUTO-UNBANS & DAILY CHANNEL NAME ROTATION
# ==============================================================================

async def _process_pending_unbans(client: discord.Client, col) -> None:
    doc = await col.find_one({"_id": "pending_unbans"}) or {}
    entries = dict(doc.get("entries", {}))
    if not entries:
        return

    now_ts = time.time()
    for key, item in entries.items():
        if not isinstance(item, dict):
            continue
        unban_at = float(item.get("unban_at", 0))
        if unban_at > now_ts:
            continue

        guild_id = int(item.get("guild_id", 0))
        user_id = int(item.get("user_id", 0))
        username = str(item.get("username") or f"User {user_id}")
        ban_days = int(item.get("ban_days", 1))
        offence_count = item.get("offence_count")
        saved_roles = item.get("roles") if isinstance(item.get("roles"), list) else []

        guild = client.get_guild(guild_id)
        if guild is None:
            continue

        day_label = "1 day" if ban_days == 1 else f"{ban_days} days"
        lock_key = (guild_id, user_id)
        _bot_unbanning.add(lock_key)
        try:
            await guild.unban(
                discord.Object(id=user_id),
                reason=f"Honeypot {day_label} ban expired",
            )
            await col.update_one({"_id": "pending_unbans"}, {"$unset": {f"entries.{key}": ""}})
            await _log_honeypot_event(
                guild,
                username,
                user_id,
                "Honeypot System",
                "Auto-Unban",
                succeeded=True,
                detail=f"{day_label} ban expired; user unbanned",
                offence_num=offence_count,
                roles=saved_roles,
                accent=ACCENT_SUCCESS,
            )
        except discord.NotFound:
            # Already unbanned manually by an admin — clear pending entry cleanly
            await col.update_one({"_id": "pending_unbans"}, {"$unset": {f"entries.{key}": ""}})
        except Exception as e:
            print(f"[HONEYPOT] Failed to auto-unban {user_id} in guild {guild_id}: {e}")
        finally:
            _bot_unbanning.discard(lock_key)


async def handle_honeypot_member_unban(guild: discord.Guild, user: discord.User) -> None:
    """Log manual unbans of honeypot-banned users to both the dashboard and Discord log channel."""
    lock_key = (guild.id, user.id)
    if lock_key in _bot_unbanning:
        return

    db = get_db()
    if db is None:
        return
    col = db[COLLECTION]
    key = f"{guild.id}:{user.id}"

    pending_doc = await col.find_one({"_id": "pending_unbans"}, {f"entries.{key}": 1}) or {}
    pending = (pending_doc.get("entries") or {}).get(key)
    if not isinstance(pending, dict):
        return

    await col.update_one({"_id": "pending_unbans"}, {"$unset": {f"entries.{key}": ""}})
    saved_roles = pending.get("roles") if isinstance(pending.get("roles"), list) else []
    offence_count = pending.get("offence_count")
    avatar_url = user.display_avatar.url if user.display_avatar else None
    await _log_honeypot_event(
        guild,
        str(user),
        user.id,
        "Honeypot System",
        "Manual Unban",
        succeeded=True,
        detail="User was manually unbanned before timed honeypot ban expired",
        avatar_url=avatar_url,
        offence_num=offence_count,
        roles=saved_roles,
        accent=ACCENT_SUCCESS,
    )


async def _rotate_honeypot_channel_names(client: discord.Client, col) -> None:
    doc = await col.find_one({"_id": "channels"}) or {}
    entries = dict(doc.get("entries", {}))
    if not entries:
        return

    now_ist = await get_ist_now()
    today_str = now_ist.strftime("%Y-%m-%d")
    name_pool = await _get_name_pool()

    for key, meta in entries.items():
        if not str(key).isdigit() or not isinstance(meta, dict):
            continue
        if meta.get("last_rotated_date") == today_str:
            continue

        cid = int(key)
        guild_id = int(meta.get("guild_id", 0))
        guild = client.get_guild(guild_id)
        if guild is None:
            continue

        channel = guild.get_channel(cid)
        if not isinstance(channel, discord.TextChannel):
            continue

        new_name = pick_inconspicuous_name(guild, name_pool, exclude_name=channel.name)
        old_name = channel.name
        try:
            await channel.edit(name=new_name, reason="Daily honeypot channel name rotation")
            await col.update_one(
                {"_id": "channels"},
                {
                    "$set": {
                        f"entries.{key}.name": new_name,
                        f"entries.{key}.last_rotated_date": today_str,
                    }
                },
            )
            await _log_honeypot_event(
                guild=guild,
                user_label=None,
                user_id=None,
                channel_label=f"`#{new_name}` (`{cid}`)",
                action_label="Channel Rotated",
                succeeded=True,
                detail=f"Daily name rotation: #{old_name} → #{new_name}",
            )
            print(f"[HONEYPOT] Rotated channel #{old_name} -> #{new_name} ({cid})")
        except discord.HTTPException as e:
            print(f"[HONEYPOT] Could not rotate channel {cid} (#{old_name}): {e}")
        except Exception as e:
            print(f"[HONEYPOT] Unexpected error rotating channel {cid}: {e}")


@tasks.loop(minutes=5)
async def honeypot_maintenance_loop(client: discord.Client):
    db = get_db()
    if db is None:
        return
    col = db[COLLECTION]
    await _process_pending_unbans(client, col)
    await _rotate_honeypot_channel_names(client, col)


honeypot_maintenance_loop.add_exception_type(PyMongoError)


def start_honeypot_loop(client: discord.Client) -> None:
    if not honeypot_maintenance_loop.is_running():
        honeypot_maintenance_loop.start(client)

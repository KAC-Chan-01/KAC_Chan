"""MongoDB + live bot bridge data layer for the KAC Chan Web Dashboard.

Flat, modular async functions that:
- Read/write the exact MongoDB collections used by kac_chan_bot.py
  (leveling, basic_roles, anniv_roles, birthday, honeypot, honeypot_logs,
   persona, bot_config, and web_activity for dashboard audit logs).
- Merge live Discord data (guild channels, roles, members, latency, uptime,
  voice stats, subsystem status) from shared_functions.bridge when the bot
  service is online, with clean MongoDB-only fallback when offline.
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from shared_functions.bridge import (
    call_bot_action,
    fetch_bot_guild,
    fetch_bot_health,
    invalidate_guild_cache,
    notify_bot_reload,
)
from shared_functions.curves import MAX_ADMIN_XP_ADJUST, validate_curve
from shared_functions.database import get_db
from shared_functions.state import derive_role_menu_state


class InputError(ValueError):
    """Raised when a user-supplied Web UI form value is invalid or out of bounds."""


def num(raw: Any, name: str, lo: int | float, hi: int | float, cast=int):
    """Parse a numeric form input, rejecting blanks, non-numbers, nan/inf, and out-of-range values."""
    if raw is None:
        raise InputError(f"{name} must be a number.")
    text = str(raw).strip()
    if not text:
        raise InputError(f"{name} must be a number.")
    try:
        v = cast(text)
    except (ValueError, OverflowError):
        raise InputError(f"{name} must be a number.")
    if not (lo <= v <= hi):  # also rejects nan and inf
        raise InputError(f"{name} must be between {lo} and {hi}.")
    return v

BASE_DIR = Path(__file__).resolve().parent.parent
BG_STORAGE_DIR = BASE_DIR / "data" / "rank_backgrounds"
IST = timezone(timedelta(hours=5, minutes=30))

DEFAULT_TIMEZONES = [
    ("Europe/London", "(UTC+00:00) London, Lisbon, Dublin, UTC"),
    ("Europe/Berlin", "(UTC+01:00) Berlin, Paris, Rome, Madrid"),
    ("Africa/Cairo", "(UTC+02:00) Cairo, Athens, Johannesburg"),
    ("Europe/Moscow", "(UTC+03:00) Moscow, Istanbul, Riyadh"),
    ("Asia/Tehran", "(UTC+03:30) Tehran"),
    ("Asia/Dubai", "(UTC+04:00) Dubai, Abu Dhabi, Muscat"),
    ("Asia/Kabul", "(UTC+04:30) Kabul"),
    ("Asia/Karachi", "(UTC+05:00) Karachi, Islamabad, Tashkent"),
    ("Asia/Kolkata", "(UTC+05:30) Kolkata, Mumbai, New Delhi (IST)"),
    ("Asia/Kathmandu", "(UTC+05:45) Kathmandu"),
    ("Asia/Dhaka", "(UTC+06:00) Dhaka, Almaty"),
    ("Asia/Yangon", "(UTC+06:30) Yangon"),
    ("Asia/Bangkok", "(UTC+07:00) Bangkok, Jakarta, Hanoi"),
    ("Asia/Singapore", "(UTC+08:00) Singapore, Beijing, Hong Kong, Manila"),
    ("Asia/Tokyo", "(UTC+09:00) Tokyo, Seoul"),
    ("Australia/Adelaide", "(UTC+09:30) Adelaide, Darwin"),
    ("Australia/Sydney", "(UTC+10:00) Sydney, Melbourne, Brisbane"),
    ("Pacific/Noumea", "(UTC+11:00) Noumea, Solomon Islands"),
    ("Pacific/Auckland", "(UTC+12:00) Auckland, Wellington, Fiji"),
    ("America/Sao_Paulo", "(UTC-03:00) Sao Paulo, Buenos Aires"),
    ("America/New_York", "(UTC-05:00) New York, Toronto, Bogota"),
    ("America/Chicago", "(UTC-06:00) Chicago, Mexico City, Dallas"),
    ("America/Denver", "(UTC-07:00) Denver, Phoenix, Calgary"),
    ("America/Los_Angeles", "(UTC-08:00) Los Angeles, Vancouver, Seattle"),
]

DEFAULT_XP_CONFIG = {
    "display_mode": "chat_voice",
    "retention_days": 365,
    "chat": {
        "enabled": True,
        "min_xp": 10,
        "max_xp": 10,
        "cooldown_sec": 60,
        "min_length": 0,
        "duplicate_guard": True,
        "excluded_channels": [],
        "excluded_roles": [],
    },
    "voice": {
        "enabled": True,
        "xp_per_interval": 10,
        "interval_sec": 60,
        "excluded_channels": [],
        "excluded_roles": [],
    },
}

DEFAULT_XP_CURVES = {
    "total": {"type": "polynomial", "a": 5.0, "b": 50.0, "c": 100.0, "max_level": None},
    "chat": {"type": "polynomial", "a": 5.0, "b": 50.0, "c": 100.0, "max_level": None},
    "voice": {"type": "polynomial", "a": 5.0, "b": 50.0, "c": 100.0, "max_level": None},
}

DEFAULT_XP_MULTIPLIERS = {
    "role_stacking": "highest",
    "event_stacking": "highest",
    "roles": {},
    "events": [],
}

DEFAULT_XP_REWARDS = {
    "enabled": True,
    "mode": "stackable",
    "roles": [],
}

DEFAULT_CARD_PREFS = {
    "theme": "auto",
    "bg_blend_mode": "fade",
    "accent_color": None,
    "bg_color": None,
    "panel_icon_color": None,
    "panel_text_color": None,
    "panel_numbers_color": None,
    "panel_bar_color": None,
    "panel_track_color": None,
    "panel_fill_color": None,
    "panel_border_color": None,
    "rank_pill_color": None,
    "show_birthday": True,
    "show_avatar_decoration": True,
    "bg_file": None,
    "bg_size": None,
}

DEFAULT_COMMANDS_CATALOG = {
    "birthday view": "Check your own or a member's birthday",
    "birthday modify": "Add or modify your birthday, timezone, and privacy setting",
    "birthday remove": "Remove your saved birthday",
    "calendar": "View upcoming server birthdays",
    "bday config": "Configure birthday announcement channel, role, and ping time",
    "bday test": "Preview a generated Birthday Wish Card for a member",
    "bday message add": "Add a personalised birthday wish to this server's pool",
    "bday message edit": "Edit an existing birthday wish by its number",
    "bday message list": "View all saved birthday wishes for this server",
    "bday message remove": "Remove a saved birthday wish by its number",
    "rank": "View your (or a member's) custom PNG rank card",
    "rankcard set": "Customize your PNG rank card interactively",
    "rankcard bg": "Upload or remove a custom background image",
    "rankcard reset": "Reset your rank card theme, colors, and background",
    "level": "View your (or a member's) level",
    "leaderboard": "View the server XP leaderboard",
    "xp config": "Open interactive leveling config panel",
    "xp modify": "Add, remove, or reset a member's XP interactively",
    "xp reward set": "Add or replace a level reward",
    "xp reward sync": "Sync configured reward roles across members",
    "basic roles set": "Set channel and panel message for Basic Roles",
    "basic roles modify": "Add, update, or remove roles in the Basic Roles dropdown",
    "basic roles post": "Preview and post Basic Roles panel",
    "anniversary roles set": "Set channel and panel message for Anniversary Roles",
    "anniversary roles modify": "Add, update, or remove roles in the Anniversary Roles menu",
    "anniversary roles post": "Preview and post Anniversary Roles panel",
    "honeypot config": "Configure honeypot channels across categories",
    "honeypot action": "Choose whether honeypot offenders are kicked or banned",
    "honeypot list": "List all active registered honeypot channels",
    "honeypot logs": "View paginated honeypot moderation logs",
    "bot config": "Configure public command channels (private ephemeral replies elsewhere)",
    "status": "View live health and state of all KAC Chan subsystems",
    "say": "Send a message as the bot",
    "ping": "Check latency",
    "toss": "Toss a coin",
    "help": "View available bot commands grouped by feature",
    "hello": "Simple test command",
    "getuser": "Get a user's Discord ID",
    "getuserpic": "Get a member's profile picture",
}

OP_LABELS = {
    "toggle": "XP tracking",
    "levels": "Leveling settings",
    "curve": "Level curve",
    "boost": "Role multiplier",
    "stack": "Stacking policy",
    "event": "XP event",
    "milestone": "Reward role",
    "rewards": "Reward settings",
    "syncRewards": "Reward sync",
    "syncMembers": "Member sync",
    "adjust": "Member XP",
    "menu": "Self-role settings",
    "menuRole": "Self-role item",
    "menuClear": "Self-role reset",
    "menuDelete": "Self-role deleted",
    "publish": "Self-role published",
    "birthdays": "Birthday settings",
    "birthday": "Member birthday",
    "wish": "Birthday wish",
    "card": "Rank card",
    "clearBackground": "Background removed",
    "upload": "Background uploaded",
    "persona": "Presence settings",
    "rotate": "Presence rotated",
    "honey": "Honeypot settings",
    "createHoney": "Honeypot created",
    "untrack": "Monitoring stopped",
    "say": "Message sent",
    "botConfig": "Public command channels",
    "commandToggle": "Slash command",
    "watcher": "Server watcher",
    "watcherClear": "Watcher logs cleared",
}

HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")


# ==============================================================================
# ACTIVITY LOGGING
# ==============================================================================

_activity_write_count = 0
_ACTIVITY_MAX_DOCS = 500


async def record_activity(op: str, detail: str = "") -> None:
    global _activity_write_count
    db = get_db()
    if db is None:
        return
    try:
        await db["web_activity"].insert_one({
            "op": op,
            "label": OP_LABELS.get(op, op),
            "detail": detail,
            "when": time.time(),
        })
        _activity_write_count += 1
        if _activity_write_count >= 50:
            _activity_write_count = 0
            old_ids = []
            async for doc in db["web_activity"].find({}, {"_id": 1}).sort("when", -1).skip(_ACTIVITY_MAX_DOCS).limit(500):
                old_ids.append(doc["_id"])
            if old_ids:
                await db["web_activity"].delete_many({"_id": {"$in": old_ids}})
    except Exception:
        pass


async def get_recent_activity(limit: int = 40) -> list[dict[str, Any]]:
    db = get_db()
    if db is None:
        return []
    cursor = db["web_activity"].find({}).sort("when", -1).limit(limit)
    rows = []
    async for doc in cursor:
        ts = float(doc.get("when", 0))
        dt_str = datetime.fromtimestamp(ts, tz=IST).strftime("%d %b %Y, %I:%M %p IST") if ts else ""
        rows.append({
            "op": doc.get("op", ""),
            "label": doc.get("label") or OP_LABELS.get(doc.get("op", ""), doc.get("op", "Action")),
            "detail": doc.get("detail", ""),
            "when": ts,
            "formatted_time": dt_str,
        })
    return rows


# ==============================================================================
# CORE SNAPSHOT & GUILD MERGING
# ==============================================================================

def _days_until_birthday(day: int, month: int) -> int:
    today = datetime.now(tz=IST).date()
    try:
        target = today.replace(month=month, day=day)
    except ValueError:
        # Feb 29 on non-leap year -> Feb 28
        target = today.replace(month=2, day=28)
    if target < today:
        try:
            target = target.replace(year=today.year + 1)
        except ValueError:
            target = target.replace(year=today.year + 1, month=2, day=28)
    return (target - today).days


_db_storage_cache: dict[str, Any] | None = None
_db_storage_ts: float = 0.0
_DB_STORAGE_TTL = 15.0


async def get_db_storage_stats() -> dict[str, Any]:
    """Return live MongoDB storage stats with a 15s cache and urgency level."""
    global _db_storage_cache, _db_storage_ts
    now = time.monotonic()
    if _db_storage_cache is not None and (now - _db_storage_ts) < _DB_STORAGE_TTL:
        return _db_storage_cache

    try:
        quota_mb = max(1.0, float(os.getenv("MONGO_QUOTA_MB", "512") or 512))
    except ValueError:
        quota_mb = 512.0

    fallback = {
        "available": False,
        "used_mb": 0.0,
        "data_mb": 0.0,
        "quota_mb": int(quota_mb) if quota_mb.is_integer() else round(quota_mb, 1),
        "pct": 0.0,
        "objects": 0,
        "collections": 0,
        "tone": "muted",
        "label": "Unavailable",
    }
    db = get_db()
    if db is None:
        _db_storage_cache = fallback
        _db_storage_ts = now
        return fallback

    try:
        stats = await db.command("dbStats")
        storage_bytes = int(stats.get("storageSize", 0) or 0)
        index_bytes = int(stats.get("indexSize", 0) or 0)
        total_bytes = int(stats.get("totalSize", 0) or 0) or (storage_bytes + index_bytes)
        data_bytes = int(stats.get("dataSize", 0) or 0)
        used_mb = round(total_bytes / (1024 * 1024), 2)
        data_mb = round(data_bytes / (1024 * 1024), 2)
        pct = round(min(100.0, (used_mb / quota_mb) * 100.0), 1)
        if pct >= 90.0:
            tone, label = "red", "Almost full"
        elif pct >= 70.0:
            tone, label = "gold", "Needs attention"
        else:
            tone, label = "mint", "All good"
        result = {
            "available": True,
            "used_mb": used_mb,
            "data_mb": data_mb,
            "quota_mb": int(quota_mb) if quota_mb.is_integer() else round(quota_mb, 1),
            "pct": pct,
            "objects": int(stats.get("objects", 0) or 0),
            "collections": int(stats.get("collections", 0) or 0),
            "tone": tone,
            "label": label,
        }
    except Exception:
        result = fallback

    _db_storage_cache = result
    _db_storage_ts = now
    return result


async def get_shell_context(operator: str = "Admin") -> dict[str, Any]:
    """Lightweight context needed by the header, nav, and live SSE status."""
    health = await fetch_bot_health()
    db = get_db()
    db_ok = db is not None
    db_storage = await get_db_storage_stats()

    if health:
        status = health.get("status") or {}
        connected = bool(health.get("connected"))
        latency = health.get("latency_ms")
        uptime_sec = int(health.get("uptime_sec", 0))
        guild_name = health.get("guild_name") or "Kolkata Anime Club"
        guild_id = health.get("guild_id") or os.getenv("GUILD_ID", "")
        member_count = int(health.get("member_count", 0))
        voice = health.get("voice") or {"active_sessions": 0, "pending_flushes": 0}
        honeypot_count = int(health.get("honeypot_count", 0))
        commands = health.get("commands") or DEFAULT_COMMANDS_CATALOG
    else:
        connected = False
        latency = None
        uptime_sec = 0
        guild_name = "Kolkata Anime Club"
        guild_id = os.getenv("GUILD_ID", "")
        member_count = 0
        voice = {"active_sessions": 0, "pending_flushes": 0}
        honeypot_count = 0
        commands = DEFAULT_COMMANDS_CATALOG
        status = {
            "bot": {"state": "stopped", "detail": "Bot service offline (MongoDB direct mode)", "updated_at": int(time.time())},
            "db": {"state": "connected" if db_ok else "down", "detail": "kac_chan" if db_ok else "Disconnected", "updated_at": int(time.time())},
            "clock": {"state": "system_fallback", "detail": "Web server IST clock", "updated_at": int(time.time())},
            "voice": {"state": "stopped", "detail": "0 active", "updated_at": int(time.time())},
            "persona": {"state": "stopped", "detail": "Bot service offline", "updated_at": int(time.time())},
        }

    return {
        "operator": operator,
        "connected": connected,
        "latency": latency,
        "uptime_sec": uptime_sec,
        "guild": guild_name,
        "guild_id": guild_id,
        "member_count": member_count,
        "voice": voice,
        "honeypot_count": honeypot_count,
        "status": status,
        "commands": commands,
        "db_connected": db_ok,
        "db_storage": db_storage,
    }


_guild_dir_cache: dict[str, Any] | None = None
_guild_dir_ts: float = 0.0
_GUILD_DIR_TTL = 15.0


def invalidate_guild_directory_cache() -> None:
    """Clear both the directory cache and the underlying bridge guild snapshot."""
    global _guild_dir_cache, _guild_dir_ts
    _guild_dir_cache = None
    _guild_dir_ts = 0.0
    invalidate_guild_cache()


async def get_guild_directory(force: bool = False) -> dict[str, Any]:
    """Return channels, roles, and people (from live bot bridge, enriched with DB records)."""
    global _guild_dir_cache, _guild_dir_ts
    now = time.monotonic()
    if not force and _guild_dir_cache is not None and (now - _guild_dir_ts) < _GUILD_DIR_TTL:
        return _guild_dir_cache

    db = get_db()

    async def _fetch_db_members():
        if db is None:
            return []
        return [
            doc
            async for doc in db["leveling"].find(
                {"type": "member", "left_at": None},
                {"user_id": 1, "username": 1, "display_name": 1},
            )
        ]

    async def _fetch_bday_users():
        if db is None:
            return {}
        return await db["birthday"].find_one({"_id": "users"}) or {}

    live, db_members, bday_users = await asyncio.gather(
        fetch_bot_guild(force=force),
        _fetch_db_members(),
        _fetch_bday_users(),
    )

    channels = list(live.get("channels", [])) if live else []
    roles = list(live.get("roles", [])) if live else []
    people: dict[str, dict[str, str]] = dict(live.get("people", {})) if live else {}
    live_member_ids: set[str] | None = set(people.keys()) if live and people else None

    for doc in db_members:
        uid = str(doc.get("user_id") or "")
        if uid and uid not in people:
            name = doc.get("display_name") or doc.get("username") or f"User {uid[-4:]}"
            people[uid] = {"id": uid, "name": name, "username": doc.get("username") or uid, "avatar": ""}

    for uid, entry in (bday_users.get("entries") or {}).items():
        uid_str = str(uid)
        if uid_str not in people:
            name = (entry.get("username") if isinstance(entry, dict) else None) or f"User {uid_str[-4:]}"
            people[uid_str] = {"id": uid_str, "name": name, "username": name, "avatar": ""}

    result = {
        "channels": channels,
        "text_channels": [c for c in channels if c["type"] in ("text", "news")],
        "voice_channels": [c for c in channels if c["type"] in ("voice", "stage_voice")],
        "categories": [c for c in channels if c["type"] == "category"],
        "roles": roles,
        "assignable_roles": [r for r in roles if r.get("can") and not r.get("privileged")],
        "people": people,
        "member_ids": live_member_ids,
    }
    _guild_dir_cache = result
    _guild_dir_ts = now
    return result


def _person_for(people: dict[str, dict[str, str]], uid: str) -> dict[str, str]:
    uid_str = str(uid)
    if uid_str in people:
        return people[uid_str]
    return {"id": uid_str, "name": f"User {uid_str[-4:]}", "username": uid_str, "avatar": ""}


# ==============================================================================
# LEVELING DATA & MUTATIONS
# ==============================================================================

async def get_xp_bundle() -> dict[str, Any]:
    db = get_db()
    if db is None:
        return {
            "config": copy.deepcopy(DEFAULT_XP_CONFIG),
            "curves": copy.deepcopy(DEFAULT_XP_CURVES),
            "multipliers": copy.deepcopy(DEFAULT_XP_MULTIPLIERS),
            "rewards": copy.deepcopy(DEFAULT_XP_REWARDS),
        }

    col = db["leveling"]
    docs = {
        doc["_id"]: doc
        async for doc in col.find({"_id": {"$in": ["config", "curves", "multipliers", "rewards"]}})
    }
    cfg = docs.get("config") or copy.deepcopy(DEFAULT_XP_CONFIG)
    crv = docs.get("curves") or copy.deepcopy(DEFAULT_XP_CURVES)
    mul = docs.get("multipliers") or copy.deepcopy(DEFAULT_XP_MULTIPLIERS)
    rew = docs.get("rewards") or copy.deepcopy(DEFAULT_XP_REWARDS)

    # Normalize nested defaults
    chat = {**DEFAULT_XP_CONFIG["chat"], **(cfg.get("chat") or {})}
    voice = {**DEFAULT_XP_CONFIG["voice"], **(cfg.get("voice") or {})}
    chat["excluded_channels"] = [str(x) for x in chat.get("excluded_channels") or []]
    chat["excluded_roles"] = [str(x) for x in chat.get("excluded_roles") or []]
    voice["excluded_channels"] = [str(x) for x in voice.get("excluded_channels") or []]
    voice["excluded_roles"] = [str(x) for x in voice.get("excluded_roles") or []]

    norm_cfg = {
        "display_mode": cfg.get("display_mode", "chat_voice"),
        "retention_days": int(cfg.get("retention_days", 365)),
        "chat": chat,
        "voice": voice,
    }
    norm_curves = {
        "total": {**DEFAULT_XP_CURVES["total"], **(crv.get("total") or {})},
        "chat": {**DEFAULT_XP_CURVES["chat"], **(crv.get("chat") or {})},
        "voice": {**DEFAULT_XP_CURVES["voice"], **(crv.get("voice") or {})},
    }
    norm_mul = {
        "role_stacking": mul.get("role_stacking", "highest"),
        "event_stacking": mul.get("event_stacking", "highest"),
        "roles": {str(k): v for k, v in (mul.get("roles") or {}).items()},
        "events": list(mul.get("events") or []),
    }
    norm_rew = {
        "enabled": bool(rew.get("enabled", True)),
        "mode": rew.get("mode", "stackable"),
        "roles": [
            {
                "category": str(r.get("category", "total")),
                "level": int(r.get("level", 1)),
                "role_id": str(r.get("role_id", "")),
            }
            for r in (rew.get("roles") or [])
        ],
    }
    track_order = (
        {"total": 0, "chat": 1, "voice": 2}
        if norm_cfg["display_mode"] == "overall"
        else {"chat": 0, "voice": 1, "total": 2}
    )
    norm_rew["roles"].sort(key=lambda r: (track_order.get(r["category"], 9), r["level"]))

    return {
        "config": norm_cfg,
        "curves": norm_curves,
        "multipliers": norm_mul,
        "rewards": norm_rew,
    }


def ordered_xp_tracks(display_mode: str, include_all: bool = False) -> list[tuple[str, str]]:
    """Return XP tracks ordered dynamically based on server display_mode."""
    if display_mode == "overall":
        tracks = [("total", "Overall"), ("chat", "Chat"), ("voice", "Voice")]
    else:
        tracks = [("chat", "Chat"), ("voice", "Voice"), ("total", "Overall")]
    if include_all:
        tracks.append(("all", "All tracks"))
    return tracks


def _parse_event_ist(raw: Any) -> datetime | None:
    text = str(raw or "").strip().replace("T", " ")
    if not text:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(text, fmt).replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def _next_yearly_occurrence(start_dt: datetime, duration: timedelta, now: datetime) -> tuple[datetime, datetime]:
    year = max(start_dt.year, now.year - 1)
    while True:
        try:
            cand_start = start_dt.replace(year=year)
        except ValueError:
            year += 1
            continue
        cand_end = cand_start + duration
        if cand_end > now:
            return cand_start, cand_end
        year += 1


def get_upcoming_events(events: list[dict[str, Any]], limit: int = 4) -> list[dict[str, Any]]:
    """Return active and upcoming scheduled XP multiplier events in brief for the dashboard."""
    now = datetime.now(IST)
    items: list[tuple[int, float, dict[str, Any]]] = []

    for ev in events or []:
        if not isinstance(ev, dict):
            continue
        start_dt = _parse_event_ist(ev.get("start"))
        end_dt = _parse_event_ist(ev.get("end"))
        if start_dt is None or end_dt is None or end_dt <= start_dt:
            continue

        recurrence = str(ev.get("recurrence") or "none").lower()
        duration = end_dt - start_dt

        if recurrence == "weekly":
            if end_dt <= now:
                delta_days = (now - end_dt).days
                weeks_ahead = (delta_days // 7) + 1
                start_dt = start_dt + timedelta(weeks=weeks_ahead)
                end_dt = start_dt + duration
                while end_dt <= now:
                    start_dt += timedelta(weeks=1)
                    end_dt = start_dt + duration
        elif recurrence == "yearly":
            if end_dt <= now:
                start_dt, end_dt = _next_yearly_occurrence(start_dt, duration, now)
        else:
            if end_dt <= now:
                continue

        is_live = start_dt <= now < end_dt
        if is_live:
            badge = "Live now"
            sort_group = 0
            sort_ts = end_dt.timestamp()
        else:
            days_until = (start_dt.date() - now.date()).days
            if days_until <= 0:
                hours_until = max(1, int((start_dt - now).total_seconds() // 3600))
                badge = f"In {hours_until}h" if (start_dt - now).total_seconds() >= 3600 else "Soon"
            elif days_until == 1:
                badge = "Tomorrow"
            else:
                badge = f"In {days_until:,} days"
            sort_group = 1
            sort_ts = start_dt.timestamp()

        raw_cats = [str(c).lower() for c in (ev.get("categories") or [])]
        if "chat" in raw_cats and "voice" in raw_cats:
            tracks_label = "Chat & Voice"
        elif "chat" in raw_cats:
            tracks_label = "Chat"
        elif "voice" in raw_cats:
            tracks_label = "Voice"
        else:
            tracks_label = "All XP"

        mult_val = float(ev.get("multiplier", 1.0))
        mult_str = f"{mult_val:g}×"

        show_year = start_dt.year > now.year + 1
        date_fmt = "%d %b %Y, %I:%M %p" if show_year else "%d %b, %I:%M %p"
        if start_dt.date() == end_dt.date():
            window = f"{start_dt.strftime(date_fmt)} – {end_dt.strftime('%I:%M %p')} IST"
        else:
            window = f"{start_dt.strftime(date_fmt)} – {end_dt.strftime(date_fmt)} IST"

        items.append((
            sort_group,
            sort_ts,
            {
                "name": str(ev.get("name") or "XP Event"),
                "multiplier": mult_str,
                "tracks": tracks_label,
                "recurrence": recurrence if recurrence != "none" else "",
                "is_live": is_live,
                "badge": badge,
                "window": window,
                "role_override_count": len(ev.get("role_overrides") or {}) if isinstance(ev.get("role_overrides"), dict) else 0,
            },
        ))

    items.sort(key=lambda pair: (pair[0], pair[1]))
    return [item for _, _, item in items[:limit]]


def _format_voice_duration(voice_ms: int) -> str:
    ms = max(0, int(voice_ms))
    if 0 < ms < 60_000:
        return "<1m"
    total_mins = ms // 60_000
    hrs, mins = divmod(total_mins, 60)
    if hrs > 0 and mins > 0:
        return f"{hrs:,}h {mins}m"
    if hrs > 0:
        return f"{hrs:,}h"
    return f"{mins}m"


async def get_leaderboard_stats(
    people: dict[str, dict[str, str]],
    track: str = "total",
    *,
    member_ids: set[str] | None = None,
    min_xp: int = 0,
) -> list[dict[str, Any]]:
    db = get_db()
    if db is None:
        return []
    sort_field = {"total": "total_xp", "chat": "total_messages", "voice": "voice_ms"}.get(track, "total_xp")
    xp_field = {"total": "total_xp", "chat": "chat_xp", "voice": "voice_xp"}.get(track, "total_xp")
    lvl_field = {"total": "total_level", "chat": "chat_level", "voice": "voice_level"}.get(track, "total_level")
    query: dict[str, Any] = {"type": "member", "left_at": None}
    if min_xp > 0:
        query[sort_field] = {"$gte": min_xp}
    rows = []
    prev_score: int | None = None
    prev_rank = 1
    async for doc in db["leveling"].find(query).sort([(sort_field, -1), ("user_id", 1)]):
        uid = str(doc.get("user_id") or "")
        if not uid:
            continue
        if member_ids is not None and uid not in member_ids:
            continue
        score = int(doc.get(sort_field, 0))
        if prev_score is None:
            rank_num = 1
        elif score == prev_score:
            rank_num = prev_rank
        else:
            rank_num = len(rows) + 1
        prev_score = score
        prev_rank = rank_num

        p = _person_for(people, uid)
        voice_ms = int(doc.get("voice_ms", 0))
        rows.append({
            "user_id": uid,
            "rank": rank_num,
            "name": p["name"],
            "username": p["username"],
            "avatar": p["avatar"],
            "tone": int(uid[-2:]) % 5 if uid[-2:].isdigit() else 0,
            "total_xp": int(doc.get("total_xp", 0)),
            "chat_xp": int(doc.get("chat_xp", 0)),
            "voice_xp": int(doc.get("voice_xp", 0)),
            "total_level": int(doc.get("total_level", 0)),
            "chat_level": int(doc.get("chat_level", 0)),
            "voice_level": int(doc.get("voice_level", 0)),
            "total_messages": int(doc.get("total_messages", 0)),
            "voice_ms": voice_ms,
            "voice_display": _format_voice_duration(voice_ms),
            "xp": int(doc.get(xp_field, 0)),
            "level": int(doc.get(lvl_field, 0)),
        })
    return rows


def _with_reload_notice(msg: str, reloaded: bool) -> str:
    if reloaded:
        return msg
    return f"{msg} (Bot is offline — change saved, will apply on restart.)"


async def toggle_xp_track(track: str, enabled: bool) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    if track not in ("chat", "voice"):
        return False, "Invalid XP track."
    await db["leveling"].update_one({"_id": "config"}, {"$set": {f"{track}.enabled": enabled}}, upsert=True)
    reloaded = await notify_bot_reload("leveling")
    state_word = "enabled" if enabled else "paused"
    await record_activity("toggle", f"{track.title()} XP {state_word}")
    return True, _with_reload_notice(f"{track.title()} XP {state_word}.", reloaded)


async def _validate_safe_role(role_id: str) -> tuple[bool, str]:
    """Verify on the server side that a role exists, is assignable by the bot, and is not privileged."""
    if not str(role_id).isdigit():
        return False, "Select a valid role."
    live = await fetch_bot_guild()
    if live is None:
        return False, "Bot service is offline — role permissions cannot be verified right now."
    rid_str = str(role_id)
    role = next((r for r in (live.get("roles") or []) if str(r.get("id")) == rid_str), None)
    if role is None:
        return False, "Selected role was not found in the server."
    if not role.get("can"):
        return False, f"Bot cannot assign @{role.get('name', rid_str)} (check role hierarchy and Manage Roles)."
    if role.get("privileged"):
        return False, f"Cannot use @{role.get('name', rid_str)} because it has privileged or moderation permissions."
    return True, "OK"


async def save_leveling_config(payload: dict[str, Any]) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."

    min_xp = num(payload["min_xp"] if "min_xp" in payload else 10, "Min chat XP", 1, 100000, int)
    max_xp = num(payload["max_xp"] if "max_xp" in payload else min_xp, "Max chat XP", 1, 100000, int)
    if max_xp < min_xp:
        raise InputError("Max chat XP must be greater than or equal to Min chat XP.")
    cooldown_sec = num(payload["cooldown_sec"] if "cooldown_sec" in payload else 60, "Chat cooldown", 0, 86400, int)
    min_length = num(payload["min_length"] if "min_length" in payload else 0, "Minimum message length", 0, 4000, int)
    xp_per_interval = num(payload["xp_per_interval"] if "xp_per_interval" in payload else 10, "Voice XP per interval", 1, 100000, int)
    interval_sec = num(payload["interval_sec"] if "interval_sec" in payload else 60, "Voice interval", 0, 60, int)
    display_mode = payload.get("display_mode", "chat_voice")
    if display_mode not in ("chat_voice", "overall"):
        display_mode = "chat_voice"
    retention_days = num(payload["retention_days"] if "retention_days" in payload else 365, "Retention days", 28, 1825, int)

    def _to_int_list(vals) -> list[int]:
        return [int(v) for v in (vals or []) if str(v).isdigit()]

    update_doc = {
        "display_mode": display_mode,
        "retention_days": retention_days,
        "chat": {
            "enabled": bool(payload.get("chat_enabled")),
            "min_xp": min_xp,
            "max_xp": max_xp,
            "cooldown_sec": cooldown_sec,
            "min_length": min_length,
            "duplicate_guard": bool(payload.get("duplicate_guard")),
            "excluded_channels": _to_int_list(payload.get("chat_excluded_channels")),
            "excluded_roles": _to_int_list(payload.get("chat_excluded_roles")),
        },
        "voice": {
            "enabled": bool(payload.get("voice_enabled")),
            "xp_per_interval": xp_per_interval,
            "interval_sec": interval_sec,
            "excluded_channels": _to_int_list(payload.get("voice_excluded_channels")),
            "excluded_roles": _to_int_list(payload.get("voice_excluded_roles")),
        },
    }
    prev_cfg = await db["leveling"].find_one({"_id": "config"}, {"display_mode": 1}) or {}
    prev_mode = prev_cfg.get("display_mode", "chat_voice")
    await db["leveling"].update_one({"_id": "config"}, {"$set": update_doc}, upsert=True)
    reloaded = await notify_bot_reload("leveling", sync_commands=(prev_mode != display_mode))
    await record_activity("levels", f"Updated leveling settings ({display_mode})")
    return True, _with_reload_notice("Leveling settings saved.", reloaded)


async def save_curve(track: str, payload: dict[str, Any]) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    ctype = str(payload.get("type", "polynomial"))
    if ctype not in ("polynomial", "linear", "exponential", "custom"):
        return False, "Invalid curve type."

    raw_limit = str(payload.get("limit", "")).strip()
    limit_val = num(raw_limit, "Level limit", 0, 100000, int) if raw_limit else 0
    curve_doc: dict[str, Any] = {
        "type": ctype,
        "max_level": limit_val if limit_val > 0 else None,
        "level_limit": limit_val if limit_val > 0 else None,
    }
    if ctype == "polynomial":
        curve_doc["a"] = num(payload["a"] if "a" in payload else 5, "Polynomial a", -1e9, 1e9, float)
        curve_doc["b"] = num(payload["b"] if "b" in payload else 50, "Polynomial b", -1e9, 1e9, float)
        curve_doc["c"] = num(payload["c"] if "c" in payload else 100, "Polynomial c", -1e9, 1e9, float)
    elif ctype == "linear":
        curve_doc["base"] = num(payload["base"] if "base" in payload else 100, "Linear base", -1e9, 1e9, float)
        curve_doc["step"] = num(payload["step"] if "step" in payload else 50, "Linear step", -1e9, 1e9, float)
    elif ctype == "exponential":
        curve_doc["base"] = num(payload["base"] if "base" in payload else 100, "Exponential base", 1.0, 1e9, float)
        curve_doc["rate"] = num(payload["rate"] if "rate" in payload else 1.25, "Exponential rate", 1.01, 5.0, float)
    else:
        curve_doc["formula"] = str(payload.get("formula", "")).strip()[:180]
        if not curve_doc["formula"]:
            return False, "Custom formula cannot be empty."

    ok_curve, err_curve = validate_curve(curve_doc)
    if not ok_curve:
        raise InputError(err_curve)

    tracks = ["total", "chat", "voice"] if track == "all" else [track if track in ("total", "chat", "voice") else "total"]
    await db["leveling"].update_one(
        {"_id": "curves"},
        {"$set": {t: curve_doc for t in tracks}},
        upsert=True,
    )
    ok_recalc, msg_recalc = await call_bot_action("recalculate_curves")
    await record_activity("curve", f"Updated {track} curve ({ctype})")
    if ok_recalc:
        return True, f"Curve saved. {msg_recalc}"
    return True, "Curve saved to MongoDB. (Bot offline — levels will recalculate when bot syncs.)"


async def save_stacking(role_stacking: str, event_stacking: str) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    valid = {"highest", "additive", "multiplicative"}
    if role_stacking not in valid or event_stacking not in valid:
        return False, "Invalid stacking policy."
    await db["leveling"].update_one(
        {"_id": "multipliers"},
        {"$set": {"role_stacking": role_stacking, "event_stacking": event_stacking}},
        upsert=True,
    )
    reloaded = await notify_bot_reload("leveling")
    await record_activity("stack", f"Roles={role_stacking}, Events={event_stacking}")
    return True, _with_reload_notice("Stacking policies saved.", reloaded)


async def save_role_multiplier(role_id: str, chat_mult: Any, voice_mult: Any, remove: bool = False) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    if not str(role_id).isdigit():
        return False, "Valid role is required."
    if remove:
        await db["leveling"].update_one({"_id": "multipliers"}, {"$unset": {f"roles.{role_id}": ""}})
        msg = "Role multiplier removed."
    else:
        chat_val = num(chat_mult, "Chat multiplier", 0.0, 100.0, float)
        voice_val = num(voice_mult, "Voice multiplier", 0.0, 100.0, float)
        await db["leveling"].update_one(
            {"_id": "multipliers"},
            {"$set": {f"roles.{role_id}": {"chat": chat_val, "voice": voice_val}}},
            upsert=True,
        )
        msg = "Role multiplier saved."
    reloaded = await notify_bot_reload("leveling")
    await record_activity("boost", msg)
    return True, _with_reload_notice(msg, reloaded)


async def save_event_multiplier(payload: dict[str, Any], remove: bool = False) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    name = str(payload.get("name", "")).strip()[:100]
    if not name:
        return False, "Event name is required."
    original_name = str(payload.get("original_name", "")).strip()[:100]
    doc = await db["leveling"].find_one({"_id": "multipliers"}) or copy.deepcopy(DEFAULT_XP_MULTIPLIERS)
    existing_events = list(doc.get("events") or [])
    if remove:
        events = [e for e in existing_events if str(e.get("name", "")).lower() != name.lower()]
        msg = f"Removed event '{name}'."
    else:
        track = str(payload.get("track", "both"))
        categories = ["chat", "voice"] if track == "both" else [track]
        raw_overrides = payload.get("role_overrides", "")
        parsed_overrides: dict[str, float] = {}
        if isinstance(raw_overrides, str) and raw_overrides.strip():
            try:
                loaded = json.loads(raw_overrides)
            except ValueError:
                raise InputError("Role overrides must be valid JSON.")
            if isinstance(loaded, list):
                for item in loaded:
                    if not isinstance(item, dict):
                        continue
                    rid = str(item.get("role_id", "")).strip()
                    if not rid.isdigit():
                        continue
                    val = num(item.get("multiplier", 1.0), "Role override multiplier", 0.0, 100.0, float)
                    parsed_overrides[rid] = val
            elif isinstance(loaded, dict):
                for rid, val in loaded.items():
                    rid_s = str(rid).strip()
                    if not rid_s.isdigit():
                        continue
                    parsed_overrides[rid_s] = num(val, "Role override multiplier", 0.0, 100.0, float)

        ev_mult = num(payload["multiplier"] if "multiplier" in payload else 2.0, "Event multiplier", 0.1, 100.0, float)
        new_entry = {
            "name": name,
            "multiplier": ev_mult,
            "categories": categories,
            "start": str(payload.get("start", "")).replace("T", " "),
            "end": str(payload.get("end", "")).replace("T", " "),
            "recurrence": str(payload.get("recurrence", "none")),
            "role_overrides": parsed_overrides,
        }
        match_keys = {name.lower()}
        if original_name:
            match_keys.add(original_name.lower())

        events: list[dict[str, Any]] = []
        replaced = False
        for e in existing_events:
            if str(e.get("name", "")).lower() in match_keys:
                if not replaced:
                    events.append(new_entry)
                    replaced = True
            else:
                events.append(e)
        if not replaced:
            events.append(new_entry)
        msg = f"Updated event '{name}'." if (replaced or original_name) else f"Saved event '{name}'."
    await db["leveling"].update_one({"_id": "multipliers"}, {"$set": {"events": events}}, upsert=True)
    reloaded = await notify_bot_reload("leveling")
    await record_activity("event", msg)
    return True, _with_reload_notice(msg, reloaded)


async def save_rewards_settings(enabled: bool, mode: str) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    if mode not in ("stackable", "progressive"):
        mode = "stackable"
    await db["leveling"].update_one({"_id": "rewards"}, {"$set": {"enabled": enabled, "mode": mode}}, upsert=True)
    reloaded = await notify_bot_reload("leveling")
    await record_activity("rewards", f"enabled={enabled}, mode={mode}")
    return True, _with_reload_notice("Reward settings saved.", reloaded)


async def save_milestone(
    track: str,
    level: Any,
    role_id: str = "",
    remove: bool = False,
    original_track: str = "",
    original_level: int | None = None,
) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    lvl_int = num(level, "Milestone level", 1, 100000, int)
    doc = await db["leveling"].find_one({"_id": "rewards"}) or copy.deepcopy(DEFAULT_XP_REWARDS)
    roles_list = list(doc.get("roles") or [])
    if remove:
        roles_list = [r for r in roles_list if not (str(r.get("category")) == track and int(r.get("level", 0)) == lvl_int)]
        msg = f"Removed {track} Lv {lvl_int} reward."
    else:
        ok_role, err_role = await _validate_safe_role(role_id)
        if not ok_role:
            return False, err_role
        rid_int = int(role_id)
        is_edit = bool(original_track and original_level is not None)
        roles_list = [
            r for r in roles_list
            if not (
                (is_edit and str(r.get("category")) == original_track and int(r.get("level", 0)) == original_level)
                or (
                    str(r.get("category")) == track
                    and (int(r.get("level", 0)) == lvl_int or int(r.get("role_id", 0)) == rid_int)
                )
            )
        ]
        roles_list.append({"category": track, "level": lvl_int, "role_id": rid_int})
        msg = f"Updated {track} Lv {lvl_int} reward." if is_edit else f"Saved {track} Lv {lvl_int} reward."
    await db["leveling"].update_one({"_id": "rewards"}, {"$set": {"roles": roles_list}}, upsert=True)
    reloaded = await notify_bot_reload("leveling")
    await record_activity("milestone", msg)
    return True, _with_reload_notice(msg, reloaded)


# ==============================================================================
# AUTO ROLES DATA & MUTATIONS
# ==============================================================================

async def get_role_menu(kind: str) -> dict[str, Any]:
    col_name = "anniv_roles" if kind == "anniv_roles" else "basic_roles"
    default_color = "#A53435" if col_name == "anniv_roles" else "#BD0028"
    db = get_db()
    if db is None:
        return {"kind": col_name, "channel_id": "", "message_id": None, "message": "", "color": default_color, "items": [], "state": "unconfigured"}

    cfg = await db[col_name].find_one({"_id": "config"}) or {}
    roles_doc = await db[col_name].find_one({"_id": "roles"}) or {}
    items = list(roles_doc.get("list") or [])
    state = derive_role_menu_state(cfg, items).value
    return {
        "kind": col_name,
        "channel_id": str(cfg.get("channel_id") or ""),
        "message_id": str(cfg.get("message_id") or "") if cfg.get("message_id") else None,
        "message": cfg.get("message") or "",
        "color": cfg.get("color") or default_color,
        "items": [
            {
                "role_id": str(i.get("role_id", "")),
                "label": i.get("label") or i.get("name") or str(i.get("role_id", "")),
                "description": i.get("description") or "",
                "emoji": i.get("emoji") or "",
            }
            for i in items
        ],
        "state": state,
    }


async def save_role_menu_config(kind: str, channel_id: str, message: str, color: str) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    col_name = "anniv_roles" if kind == "anniv_roles" else "basic_roles"
    ch_int = int(channel_id) if str(channel_id).isdigit() else None
    await db[col_name].update_one(
        {"_id": "config"},
        {"$set": {"channel_id": ch_int, "message": message.strip()[:4000], "color": color or "#BD0028"}},
        upsert=True,
    )
    await record_activity("menu", f"Saved {col_name} settings")
    return True, "Menu settings saved."


async def save_role_menu_item(
    kind: str,
    role_id: str,
    label: str = "",
    description: str = "",
    emoji: str = "",
    remove: bool = False,
) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    col_name = "anniv_roles" if kind == "anniv_roles" else "basic_roles"
    if not str(role_id).isdigit():
        return False, "Valid role is required."
    rid_int = int(role_id)
    doc = await db[col_name].find_one({"_id": "roles"}) or {"list": []}
    items = list(doc.get("list") or [])

    if remove:
        items = [i for i in items if int(i.get("role_id", 0)) != rid_int]
        msg = "Role removed from menu."
    else:
        ok_role, err_role = await _validate_safe_role(role_id)
        if not ok_role:
            return False, err_role
        updated = False
        new_item = {
            "role_id": rid_int,
            "label": label or str(rid_int),
            "description": description.strip()[:100],
            "emoji": emoji.strip()[:64] or None,
        }
        for idx, item in enumerate(items):
            if int(item.get("role_id", 0)) == rid_int:
                items[idx] = new_item
                updated = True
                break
        if not updated:
            if len(items) >= 25:
                return False, "Menu already has the maximum of 25 roles."
            items.append(new_item)
        msg = "Menu role saved."

    await db[col_name].update_one({"_id": "roles"}, {"$set": {"list": items}}, upsert=True)
    await record_activity("menuRole", f"{col_name}: {msg}")
    return True, msg


async def clear_role_menu_items(kind: str) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    col_name = "anniv_roles" if kind == "anniv_roles" else "basic_roles"
    await db[col_name].update_one({"_id": "roles"}, {"$set": {"list": []}}, upsert=True)
    await record_activity("menuClear", f"Cleared all roles from {col_name}")
    return True, "Cleared all roles from this menu."


# ==============================================================================
# SELF ROLES (DYNAMIC BUILDER) DATA & MUTATIONS
# ==============================================================================

def _format_self_role_doc(doc: dict[str, Any]) -> dict[str, Any]:
    now = time.time()
    items = list(doc.get("items") or [])
    posted_ch_id = str(doc.get("posted_channel_id") or "")
    posted_msg_id = str(doc.get("posted_message_id") or "")
    is_posted = bool(posted_ch_id and posted_msg_id)
    expires_at = doc.get("expires_at")
    is_expired = bool(is_posted and expires_at is not None and now > float(expires_at))

    if is_expired:
        state = "expired"
    elif is_posted:
        state = "live"
    elif doc.get("channel_id") and (doc.get("message") or "").strip() and items:
        state = "ready"
    else:
        state = "draft"

    expires_label = ""
    if is_posted and expires_at is not None:
        remaining = int(float(expires_at) - now)
        if remaining <= 0:
            expires_label = "Expired"
        elif remaining < 3600:
            expires_label = f"Expires in {max(1, remaining // 60)}m"
        else:
            hrs, rem = divmod(remaining, 3600)
            expires_label = f"Expires in {hrs}h {rem // 60}m"

    return {
        "id": str(doc.get("_id", "")),
        "name": str(doc.get("name") or "Untitled menu"),
        "channel_id": str(doc.get("channel_id") or ""),
        "message": str(doc.get("message") or ""),
        "color": str(doc.get("color") or "#BD0028"),
        "method": "button" if doc.get("method") == "button" else "dropdown",
        "selection_mode": "single" if doc.get("selection_mode") == "single" else "multi",
        "placeholder": str(doc.get("placeholder") or ""),
        "include_remove_button": bool(doc.get("include_remove_button", False)),
        "persistence": bool(doc.get("persistence", True)),
        "timer_hours": max(0, int(doc.get("timer_hours") or 0)),
        "posted_channel_id": posted_ch_id,
        "posted_message_id": posted_msg_id,
        "is_posted": is_posted,
        "is_expired": is_expired,
        "expires_label": expires_label,
        "state": state,
        "items": [
            {
                "role_id": str(i.get("role_id", "")),
                "label": str(i.get("label") or i.get("name") or i.get("role_id", "")),
                "description": str(i.get("description") or ""),
                "emoji": str(i.get("emoji") or ""),
            }
            for i in items
        ],
    }


def new_blank_self_role_menu() -> dict[str, Any]:
    return {
        "id": "",
        "name": "",
        "channel_id": "",
        "message": "",
        "color": "#BD0028",
        "method": "dropdown",
        "selection_mode": "multi",
        "placeholder": "",
        "include_remove_button": False,
        "persistence": True,
        "timer_hours": 0,
        "posted_channel_id": "",
        "posted_message_id": "",
        "is_posted": False,
        "is_expired": False,
        "expires_label": "",
        "state": "draft",
        "items": [],
    }


async def list_self_role_menus() -> list[dict[str, Any]]:
    db = get_db()
    if db is None:
        return []
    menus: list[dict[str, Any]] = []
    cursor = db["self_roles"].find({}).sort("created_at", 1).limit(100)
    async for doc in cursor:
        menus.append(_format_self_role_doc(doc))
    return menus


async def get_self_role_menu(menu_id: str) -> dict[str, Any] | None:
    db = get_db()
    if db is None or not menu_id:
        return None
    doc = await db["self_roles"].find_one({"_id": menu_id})
    return _format_self_role_doc(doc) if doc else None


async def save_self_role_menu_config(
    menu_id: str,
    *,
    name: str,
    channel_id: str,
    message: str,
    color: str,
    method: str,
    selection_mode: str,
    placeholder: str,
    include_remove_button: bool,
    persistence: bool,
    timer_hours: int,
) -> tuple[bool, str, str, bool]:
    """Create or update a self-role menu. Returns (ok, msg, menu_id, was_posted)."""
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected.", menu_id, False

    clean_name = name.strip()[:80] or "Self roles"
    ch_int = int(channel_id) if str(channel_id).isdigit() else None
    clean_msg = message.strip()[:4000]
    clean_color = color.strip() if re.fullmatch(r"#[0-9a-fA-F]{6}", color.strip()) else "#BD0028"
    clean_method = "button" if method == "button" else "dropdown"
    clean_mode = "single" if selection_mode == "single" else "multi"
    clean_placeholder = placeholder.strip()[:150]
    clean_timer = max(0, min(8760, int(timer_hours))) if str(timer_hours).lstrip("-").isdigit() else 0
    now = time.time()

    col = db["self_roles"]
    existing = await col.find_one({"_id": menu_id}) if menu_id else None
    if existing is None:
        menu_id = os.urandom(4).hex()
        doc = {
            "_id": menu_id,
            "name": clean_name,
            "channel_id": ch_int,
            "message": clean_msg,
            "color": clean_color,
            "method": clean_method,
            "selection_mode": clean_mode,
            "placeholder": clean_placeholder,
            "include_remove_button": bool(include_remove_button),
            "persistence": bool(persistence),
            "timer_hours": clean_timer,
            "items": [],
            "posted_channel_id": None,
            "posted_message_id": None,
            "posted_at": None,
            "expires_at": None,
            "created_at": now,
            "updated_at": now,
        }
        await col.insert_one(doc)
        await record_activity("menu", f"Created self-role menu '{clean_name}'")
        return True, f"Created self-role menu '{clean_name}'. Now add roles and publish.", menu_id, False

    was_posted = bool(existing.get("posted_channel_id") and existing.get("posted_message_id"))
    await col.update_one(
        {"_id": menu_id},
        {
            "$set": {
                "name": clean_name,
                "channel_id": ch_int,
                "message": clean_msg,
                "color": clean_color,
                "method": clean_method,
                "selection_mode": clean_mode,
                "placeholder": clean_placeholder,
                "include_remove_button": bool(include_remove_button),
                "persistence": bool(persistence),
                "timer_hours": clean_timer,
                "updated_at": now,
            }
        },
    )
    await record_activity("menu", f"Updated self-role menu '{clean_name}'")
    return True, "Self-role settings saved.", menu_id, was_posted


async def save_self_role_menu_item(
    menu_id: str,
    role_id: str,
    label: str = "",
    description: str = "",
    emoji: str = "",
    remove: bool = False,
) -> tuple[bool, str, bool]:
    """Add, update, or remove a role on a self-role menu. Returns (ok, msg, was_posted)."""
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected.", False
    if not menu_id:
        return False, "Save the menu settings first before adding roles.", False
    if not str(role_id).isdigit():
        return False, "Valid role is required.", False

    col = db["self_roles"]
    doc = await col.find_one({"_id": menu_id})
    if not doc:
        return False, "Self-role menu not found.", False

    rid_int = int(role_id)
    items = list(doc.get("items") or [])
    was_posted = bool(doc.get("posted_channel_id") and doc.get("posted_message_id"))

    if remove:
        items = [i for i in items if int(i.get("role_id", 0)) != rid_int]
        msg = "Role removed from self-role menu."
    else:
        ok_role, err_role = await _validate_safe_role(role_id)
        if not ok_role:
            return False, err_role, was_posted
        updated = False
        new_item = {
            "role_id": rid_int,
            "label": (label or str(rid_int))[:100],
            "description": description.strip()[:100],
            "emoji": emoji.strip()[:64] or None,
        }
        for idx, item in enumerate(items):
            if int(item.get("role_id", 0)) == rid_int:
                items[idx] = new_item
                updated = True
                break
        if not updated:
            if len(items) >= 25:
                return False, "Menu already has the maximum of 25 roles.", was_posted
            items.append(new_item)
        msg = "Self-role option saved."

    await col.update_one({"_id": menu_id}, {"$set": {"items": items, "updated_at": time.time()}})
    await record_activity("menuRole", f"{doc.get('name', menu_id)}: {msg}")
    return True, msg, was_posted


async def clear_self_role_menu_items(menu_id: str) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    doc = await db["self_roles"].find_one({"_id": menu_id})
    if not doc:
        return False, "Self-role menu not found."
    await db["self_roles"].update_one({"_id": menu_id}, {"$set": {"items": [], "updated_at": time.time()}})
    await record_activity("menuClear", f"Cleared all roles from '{doc.get('name', menu_id)}'")
    return True, "Cleared all roles from this menu."


async def delete_self_role_menu(menu_id: str) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    doc = await db["self_roles"].find_one({"_id": menu_id})
    if not doc:
        return False, "Self-role menu not found."
    await db["self_roles"].delete_one({"_id": menu_id})
    await record_activity("menuDelete", f"Deleted self-role menu '{doc.get('name', menu_id)}'")
    return True, f"Deleted self-role menu '{doc.get('name', menu_id)}'."


# ==============================================================================
# BIRTHDAYS DATA & MUTATIONS
# ==============================================================================

async def get_birthdays_bundle(
    people: dict[str, dict[str, str]],
    guild_id: str = "",
    *,
    member_ids: set[str] | None = None,
) -> dict[str, Any]:
    db = get_db()
    if db is None:
        return {"channels": [], "role": "", "hour": 0, "calendar": [], "wishes": [], "zones": DEFAULT_TIMEZONES}

    col = db["birthday"]
    ch_doc = await col.find_one({"_id": "channel"}) or {}
    role_doc = await col.find_one({"_id": "role"}) or {}
    timer_doc = await col.find_one({"_id": "timer"}) or {}
    users_doc = await col.find_one({"_id": "users"}) or {}

    channels = [str(c) for c in (ch_doc.get("channel_ids") or []) if str(c).isdigit()]
    if not channels and ch_doc.get("channel_id"):
        channels = [str(ch_doc["channel_id"])]

    wishes_doc = None
    if guild_id and str(guild_id).isdigit():
        wishes_doc = await col.find_one({"_id": f"messages_{guild_id}"})
    if not wishes_doc:
        wishes_doc = await col.find_one({"_id": "messages"}) or {}
    wishes = list(wishes_doc.get("list") or [])

    cal = []
    for uid, entry in (users_doc.get("entries") or {}).items():
        if not isinstance(entry, dict):
            continue
        if member_ids is not None and str(uid) not in member_ids:
            continue
        day = int(entry.get("day") or 0)
        month = int(entry.get("month") or 0)
        if not (1 <= day <= 31 and 1 <= month <= 12):
            continue
        p = _person_for(people, uid)
        days_left = _days_until_birthday(day, month)
        month_short = datetime(2000, month, 1).strftime("%b")
        cal.append({
            "id": str(uid),
            "name": p["name"],
            "avatar": p["avatar"],
            "tone": int(str(uid)[-2:]) % 5 if str(uid)[-2:].isdigit() else 0,
            "day": day,
            "month": month,
            "month_short": month_short,
            "days": days_left,
            "privacy": bool(entry.get("privacy", False)),
        })
    cal.sort(key=lambda x: (x["days"], x["name"].lower()))

    return {
        "channels": channels,
        "role": str(role_doc.get("role_id") or ""),
        "hour": int(timer_doc.get("hour", 0)) % 24,
        "calendar": cal,
        "wishes": wishes,
        "zones": DEFAULT_TIMEZONES,
    }


async def save_birthday_settings(channels: list[str], role_id: str, hour: Any) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    hour_int = num(hour, "Birthday hour", 0, 23, int)
    clean_channels = [int(c) for c in channels if str(c).isdigit()]
    primary = clean_channels[0] if clean_channels else None
    role_int = int(role_id) if str(role_id).isdigit() else None
    col = db["birthday"]
    await col.update_one({"_id": "channel"}, {"$set": {"channel_id": primary, "channel_ids": clean_channels}}, upsert=True)
    await col.update_one({"_id": "role"}, {"$set": {"role_id": role_int}}, upsert=True)
    await col.update_one({"_id": "timer"}, {"$set": {"hour": hour_int, "minute": 0, "timezone": "IST"}}, upsert=True)
    await record_activity("birthdays", f"Saved birthday config (hour={hour_int:02d}:00)")
    return True, "Birthday settings saved."


async def save_birthday_wish(guild_id: str, message: str = "", index: int | None = None, remove: bool = False) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    col = db["birthday"]
    doc_id = f"messages_{guild_id}" if guild_id and str(guild_id).isdigit() else "messages"
    doc = await col.find_one({"_id": doc_id})
    if doc is None and doc_id != "messages":
        legacy = await col.find_one({"_id": "messages"})
        wishes = list((legacy or {}).get("list") or [])
    else:
        wishes = list((doc or {}).get("list") or [])

    if remove:
        if index is None or not (1 <= index <= len(wishes)):
            return False, "Wish not found."
        wishes.pop(index - 1)
        msg = "Birthday wish removed."
    else:
        text = message.strip()[:220]
        if not text:
            return False, "Wish cannot be empty."
        if index is not None and 1 <= index <= len(wishes):
            wishes[index - 1] = text
            msg = "Birthday wish updated."
        else:
            wishes.append(text)
            msg = "Birthday wish added."

    await col.update_one({"_id": doc_id}, {"$set": {"list": wishes}}, upsert=True)
    await record_activity("wish", msg)
    return True, msg


# ==============================================================================
# MEMBERS & RANK CARDS
# ==============================================================================

async def get_member_detail(user_id: str) -> dict[str, Any]:
    db = get_db()
    xp = {"total_xp": 0, "chat_xp": 0, "voice_xp": 0, "total_level": 0, "chat_level": 0, "voice_level": 0}
    prefs = copy.deepcopy(DEFAULT_CARD_PREFS)
    bday = {"day": "", "month": "", "year": "", "timezone": "Asia/Kolkata", "privacy": False}

    if db is not None and str(user_id).isdigit():
        uid_int = int(user_id)
        doc = await db["leveling"].find_one({"_id": f"user:{uid_int}"}) or {}
        for k in xp:
            xp[k] = int(doc.get(k, 0))
        card_doc = await db["leveling"].find_one({"_id": f"card:{uid_int}"}) or {}
        for k in prefs:
            if k in card_doc:
                prefs[k] = card_doc[k]

        users_doc = await db["birthday"].find_one({"_id": "users"}) or {}
        entry = (users_doc.get("entries") or {}).get(str(uid_int))
        if isinstance(entry, dict):
            bday = {
                "day": entry.get("day") or "",
                "month": entry.get("month") or "",
                "year": entry.get("year") or "",
                "timezone": entry.get("timezone") or "Asia/Kolkata",
                "privacy": bool(entry.get("privacy", False)),
            }

    return {"xp": xp, "prefs": prefs, "birthday": bday}


async def save_member_birthday(
    user_id: str,
    day: int | None = None,
    month: int | None = None,
    year: int | None = None,
    tz_name: str = "Asia/Kolkata",
    privacy: bool = False,
    remove: bool = False,
) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    if not str(user_id).isdigit():
        return False, "Invalid member ID."
    if remove:
        await db["birthday"].update_one({"_id": "users"}, {"$unset": {f"entries.{user_id}": ""}})
        await record_activity("birthday", f"Removed birthday for {user_id}")
        return True, "Member birthday removed."

    if not day or not month or not (1 <= day <= 31 and 1 <= month <= 12):
        return False, "Valid day and month are required."
    users_doc = await db["birthday"].find_one({"_id": "users"}) or {}
    prev = (users_doc.get("entries") or {}).get(str(user_id))
    prev = prev if isinstance(prev, dict) else {}
    same_date = prev.get("day") == int(day) and prev.get("month") == int(month)
    entry: dict[str, Any] = {
        "day": int(day),
        "month": int(month),
        "year": int(year) if (year and 1900 <= int(year) <= 9999) else None,
        "timezone": tz_name or "Asia/Kolkata",
        "privacy": bool(privacy),
        "last_celebrated_year": prev.get("last_celebrated_year") if same_date else None,
        "has_role": bool(prev.get("has_role", False)),
    }
    await db["birthday"].update_one({"_id": "users"}, {"$set": {f"entries.{user_id}": entry}}, upsert=True)
    await record_activity("birthday", f"Updated birthday for {user_id}")
    return True, "Member birthday saved."


def _normalize_hex(val: str | None) -> str | None:
    if not val or not val.strip():
        return None
    m = HEX_RE.match(val.strip())
    if not m:
        return None
    digits = m.group(1).lower()
    if len(digits) == 6:
        digits += "ff"
    return f"#{digits}"


async def save_member_card_prefs(user_id: str, payload: dict[str, Any], reset: bool = False) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    if not str(user_id).isdigit():
        return False, "Invalid member ID."
    uid_int = int(user_id)
    doc_id = f"card:{uid_int}"

    if reset:
        existing = await db["leveling"].find_one({"_id": doc_id}) or {}
        bg_file = existing.get("bg_file")
        if bg_file:
            (BG_STORAGE_DIR / bg_file).unlink(missing_ok=True)
        reset_doc = {
            "type": "card",
            "user_id": uid_int,
            **copy.deepcopy(DEFAULT_CARD_PREFS),
            "bg_hash": None,
            "bg_dominant_color": None,
        }
        await db["leveling"].update_one({"_id": doc_id}, {"$set": reset_doc}, upsert=True)
        reloaded = await notify_bot_reload("rank_card", user_id=str(uid_int))
        await record_activity("card", f"Reset rank card for {user_id}")
        return True, _with_reload_notice("Rank card preferences reset to defaults.", reloaded)

    theme = str(payload.get("theme", "auto"))
    if theme not in ("auto", "deep_purple", "midnight", "sakura", "paper", "custom"):
        theme = "auto"
    blend = str(payload.get("bg_blend_mode", "fade"))
    if blend not in ("fade", "overlay"):
        blend = "fade"

    updates: dict[str, Any] = {
        "type": "card",
        "user_id": uid_int,
        "theme": theme,
        "bg_blend_mode": blend,
        "show_birthday": bool(payload.get("show_birthday")),
        "show_avatar_decoration": bool(payload.get("show_avatar_decoration")),
    }
    custom_color_keys = (
        "accent_color",
        "bg_color",
        "panel_icon_color",
        "panel_text_color",
        "panel_numbers_color",
        "panel_bar_color",
        "panel_track_color",
        "panel_fill_color",
        "panel_border_color",
        "rank_pill_color",
    )
    if theme == "custom":
        for key in custom_color_keys:
            updates[key] = _normalize_hex(payload.get(key))
    else:
        for key in custom_color_keys:
            updates[key] = None

    await db["leveling"].update_one({"_id": doc_id}, {"$set": updates}, upsert=True)
    reloaded = await notify_bot_reload("rank_card", user_id=str(uid_int))
    await record_activity("card", f"Updated rank card for {user_id}")
    return True, _with_reload_notice("Rank card preferences saved.", reloaded)


async def upload_member_card_bg(user_id: str, raw_bytes: bytes, content_type: str) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    if not str(user_id).isdigit():
        return False, "Invalid member ID."
    if len(raw_bytes) > 5 * 1024 * 1024:
        return False, "Image exceeds the 5 MB limit."
    if content_type not in ("image/png", "image/jpeg", "image/webp"):
        return False, "Only PNG, JPG, or WebP images are supported."

    uid_int = int(user_id)
    doc_id = f"card:{uid_int}"
    BG_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    existing = await db["leveling"].find_one({"_id": doc_id}) or {}
    old_bg = existing.get("bg_file")
    ext = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}[content_type]
    filename = f"{user_id}.{ext}"
    (BG_STORAGE_DIR / filename).write_bytes(raw_bytes)
    digest = hashlib.sha256(raw_bytes).hexdigest()[:16]

    await db["leveling"].update_one(
        {"_id": doc_id},
        {"$set": {
            "type": "card",
            "user_id": uid_int,
            "bg_file": filename,
            "bg_size": len(raw_bytes),
            "bg_hash": digest,
            "bg_dominant_color": None,
        }},
        upsert=True,
    )
    if old_bg and old_bg != filename:
        (BG_STORAGE_DIR / old_bg).unlink(missing_ok=True)
    reloaded = await notify_bot_reload("rank_card", user_id=str(uid_int))
    await record_activity("upload", f"Uploaded rank card background for {user_id}")
    return True, _with_reload_notice(f"Background uploaded ({round(len(raw_bytes) / 1024)} KB).", reloaded)


async def clear_member_card_bg(user_id: str) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    if not str(user_id).isdigit():
        return False, "Invalid member ID."
    uid_int = int(user_id)
    doc_id = f"card:{uid_int}"
    existing = await db["leveling"].find_one({"_id": doc_id}) or {}
    bg_file = existing.get("bg_file")
    if bg_file:
        (BG_STORAGE_DIR / bg_file).unlink(missing_ok=True)
    await db["leveling"].update_one(
        {"_id": doc_id},
        {"$set": {
            "type": "card",
            "user_id": uid_int,
            "bg_file": None,
            "bg_size": None,
            "bg_hash": None,
            "bg_dominant_color": None,
        }},
        upsert=True,
    )
    reloaded = await notify_bot_reload("rank_card", user_id=str(uid_int))
    await record_activity("clearBackground", f"Removed rank card background for {user_id}")
    return True, _with_reload_notice("Custom background removed.", reloaded)


# ==============================================================================
# HONEYPOT, PERSONA, BOT CONFIG
# ==============================================================================

DEFAULT_HONEYPOT_BAN_DM = (
    "You have been banned from **{server}** for sending a message in **#{channel}**, "
    "a honeypot channel meant to catch spammers and bots."
)

DEFAULT_HONEYPOT_INFO_TEXT = (
    "This is a **Honeypot anti-spam trap channel** designed to catch compromised accounts "
    "and automated scam/spam bots before they can flood the rest of the server.\n\n"
    "**Why it exists:**\n"
    "- Spam bots blindly post scam links across every visible channel. "
    "Posting here instantly flags and removes them while purging their messages from the last 7 days.\n"
    "- **1st offence:** Instant softban (banned, messages purged, then immediately unbanned).\n"
    "- **Repeat offences:** Escalating timed bans (`offence - 1` days) with automatic unban.\n\n"
    "**Don't worry:** Pressing this button is completely safe — just **do not type or send any messages** in this channel."
)


async def get_honeypot_bundle(channels: list[dict[str, Any]]) -> dict[str, Any]:
    db = get_db()
    env_override = bool(os.getenv("HONEYPOT_CHANNEL_NAMES", "").strip())
    if db is None:
        return {
            "entries": [],
            "channel": "",
            "pool": [],
            "override": env_override,
            "logs": [],
            "punishment_mode": "ban",
            "ban_dm_message": DEFAULT_HONEYPOT_BAN_DM,
            "info_button_message": DEFAULT_HONEYPOT_INFO_TEXT,
        }

    col = db["honeypot"]
    cfg = await col.find_one({"_id": "config"}) or {}
    ch_doc = await col.find_one({"_id": "channels"}) or {}
    ch_map = {c["id"]: c for c in channels}

    entries = []
    for cid, meta in (ch_doc.get("entries") or {}).items():
        live_ch = ch_map.get(str(cid))
        entries.append({
            "id": str(cid),
            "name": live_ch["name"] if live_ch else (meta.get("name") if isinstance(meta, dict) else f"channel-{cid}"),
            "category": live_ch["category"] if live_ch else (meta.get("category_name") if isinstance(meta, dict) else ""),
        })

    logs = []
    async for log in db["honeypot_logs"].find({}).sort("timestamp", -1).limit(20):
        ts = float(log.get("timestamp", 0))
        ch_clean = str(log.get("channel") or "").replace("`", "")
        parts = [p for p in (log.get("user_label"), ch_clean, log.get("detail")) if p]
        raw_roles = log.get("roles")
        role_names = (
            [str(r.get("name") or r.get("id") or "") for r in raw_roles if isinstance(r, dict) and (r.get("name") or r.get("id"))]
            if isinstance(raw_roles, list)
            else None
        )
        logs.append({
            "action": log.get("action") or log.get("event") or "event",
            "detail": " · ".join(parts) or log.get("summary") or log.get("reason") or "",
            "time": log.get("timestamp_ist") or (datetime.fromtimestamp(ts, tz=IST).strftime("%d %b, %I:%M %p") if ts else ""),
            "message_content": log.get("message_content") or "",
            "roles": role_names,
            "offence_num": log.get("offence_num"),
        })

    raw_mode = str(cfg.get("punishment_mode") or "ban").strip().lower()
    return {
        "entries": entries,
        "channel": str(cfg.get("log_channel_id") or ""),
        "pool": list(cfg.get("name_pool") or []),
        "override": env_override,
        "logs": logs,
        "punishment_mode": "kick" if raw_mode == "kick" else "ban",
        "ban_dm_message": (cfg.get("ban_dm_message") or "").strip() or DEFAULT_HONEYPOT_BAN_DM,
        "info_button_message": (cfg.get("info_button_message") or "").strip() or DEFAULT_HONEYPOT_INFO_TEXT,
    }


async def save_honeypot_config(log_channel_id: str, pool_text: str) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    log_int = int(log_channel_id) if str(log_channel_id).isdigit() else None
    pool = [line.strip() for line in pool_text.splitlines() if line.strip()]
    update: dict[str, Any] = {"log_channel_id": log_int}
    if pool:
        update["name_pool"] = pool
    await db["honeypot"].update_one({"_id": "config"}, {"$set": update}, upsert=True)
    reloaded = await notify_bot_reload("honeypot")
    await record_activity("honey", "Saved honeypot logging & channel pool")
    return True, _with_reload_notice("Honeypot settings saved.", reloaded)


async def save_honeypot_mode(mode: str) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    clean = "kick" if str(mode or "").strip().lower() == "kick" else "ban"
    await db["honeypot"].update_one(
        {"_id": "config"},
        {"$set": {"punishment_mode": clean}},
        upsert=True,
    )
    reloaded = await notify_bot_reload("honeypot")
    await record_activity("honey", f"Set honeypot punishment mode to {clean.upper()}")
    label = "Kick" if clean == "kick" else "Ban (Softban + Timed Ban)"
    return True, _with_reload_notice(f"Honeypot action set to {label}.", reloaded)


async def save_honeypot_messages(ban_dm_message: str, info_button_message: str) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    cleaned_dm = ban_dm_message.strip() or DEFAULT_HONEYPOT_BAN_DM
    cleaned_info = info_button_message.strip() or DEFAULT_HONEYPOT_INFO_TEXT
    await db["honeypot"].update_one(
        {"_id": "config"},
        {
            "$set": {
                "ban_dm_message": cleaned_dm[:1800],
                "info_button_message": cleaned_info[:2500],
            }
        },
        upsert=True,
    )
    reloaded = await notify_bot_reload("honeypot")
    await record_activity("honey", "Updated honeypot DM & info button messages")
    return True, _with_reload_notice("Honeypot messages saved.", reloaded)


async def get_persona_bundle() -> dict[str, Any]:
    db = get_db()
    result: dict[str, Any] = {
        "minutes": 60,
        "streaming_url": "",
        "online": [],
        "idle": [],
        "dnd": [],
        "streaming": [],
    }
    if db is None:
        return result
    col = db["persona"]
    cfg = await col.find_one({"_id": "config"})
    if cfg:
        if cfg.get("minutes"):
            result["minutes"] = int(cfg["minutes"])
        result["streaming_url"] = str(cfg.get("streaming_url") or "")
    for key in ("online", "idle", "dnd", "streaming"):
        doc = await col.find_one({"_id": key}) or {}
        result[key] = [str(x) for x in (doc.get("list") or []) if str(x).strip()]
    return result


async def save_persona_config(minutes: int, pools: dict[str, str], streaming_url: str = "") -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    cleaned_url = streaming_url.strip()
    if cleaned_url:
        lower_url = cleaned_url.lower()
        if not cleaned_url.startswith(("https://", "http://")) or not any(
            host in lower_url for host in ("twitch.tv/", "youtube.com/", "youtu.be/")
        ):
            return False, "Streaming URL must be a valid Twitch or YouTube URL (e.g. https://www.twitch.tv/yourchannel)."
    col = db["persona"]
    await col.update_one(
        {"_id": "config"},
        {"$set": {"minutes": max(1, min(1440, int(minutes))), "streaming_url": cleaned_url}},
        upsert=True,
    )
    for key in ("online", "idle", "dnd", "streaming"):
        lines = [line.strip()[:128] for line in pools.get(key, "").splitlines() if line.strip()]
        await col.update_one({"_id": key}, {"$set": {"list": lines}}, upsert=True)
    reloaded = await notify_bot_reload("persona")
    await record_activity("persona", "Updated presence pools")
    return True, _with_reload_notice("Bot presence settings saved.", reloaded)


async def get_allowed_channels_config(guild_id: str) -> list[str]:
    db = get_db()
    if db is None or not guild_id:
        return []
    doc = await db["bot_config"].find_one({"_id": "settings"}) or {}
    raw_map = doc.get("allowed_command_channels") or {}
    return [str(cid) for cid in (raw_map.get(str(guild_id)) or [])]


async def save_allowed_channels_config(guild_id: str, channel_ids: list[str]) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    if not guild_id:
        return False, "Guild ID is not configured."
    clean = [int(c) for c in channel_ids if str(c).isdigit()]
    await db["bot_config"].update_one(
        {"_id": "settings"},
        {"$set": {f"allowed_command_channels.{guild_id}": clean}},
        upsert=True,
    )
    reloaded = await notify_bot_reload("bot_config")
    await record_activity("botConfig", f"Updated public command channels ({len(clean)} selected)")
    if clean:
        return True, _with_reload_notice("Public command channels saved — replies outside these channels will be private (ephemeral).", reloaded)
    return True, _with_reload_notice("Public command channel list cleared — public replies are now allowed in all channels.", reloaded)


async def get_disabled_commands_config(guild_id: str) -> set[str]:
    db = get_db()
    if db is None or not guild_id:
        return set()
    doc = await db["bot_config"].find_one({"_id": "settings"}) or {}
    raw_map = doc.get("disabled_commands") or {}
    raw_list = raw_map.get(str(guild_id)) or []
    return {str(name).strip().lower() for name in raw_list if isinstance(name, str) and name.strip()}


async def toggle_slash_command(guild_id: str, command_name: str, enabled: bool) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    if not guild_id:
        return False, "Guild ID is not configured."
    cmd = (command_name or "").strip().lower()
    if not cmd:
        return False, "Command name is required."
    field = f"disabled_commands.{guild_id}"
    if enabled:
        await db["bot_config"].update_one(
            {"_id": "settings"},
            {"$pull": {field: cmd}},
            upsert=True,
        )
    else:
        await db["bot_config"].update_one(
            {"_id": "settings"},
            {"$addToSet": {field: cmd}},
            upsert=True,
        )
    reloaded = await notify_bot_reload("bot_config")
    state_word = "enabled" if enabled else "disabled"
    await record_activity("commandToggle", f"/{cmd} {state_word}")
    if enabled:
        return True, _with_reload_notice(f"/{cmd} enabled.", reloaded)
    return True, _with_reload_notice(f"/{cmd} turned off — users will see a private notice if they run it.", reloaded)


# ==============================================================================
# SERVER WATCHER DATA & MUTATIONS
# ==============================================================================

WATCHER_AVATAR_DIR = BASE_DIR / "data" / "watcher_avatars"

WATCHER_EVENT_OPTIONS: list[tuple[str, str]] = [
    ("vc_join", "VC Join"),
    ("vc_left", "VC Left"),
    ("vc_move", "VC Switch"),
    ("msg_delete", "Message Delete"),
    ("msg_edit", "Message Edit"),
    ("msg_purge", "Message Purge (Bulk Delete)"),
    ("member_join", "Member Join"),
    ("member_leave", "Member Leave"),
    ("member_name_update", "Nickname / Username Change"),
    ("dp_change", "DP / Avatar Change (512×512)"),
    ("role_mod", "Role Modification (Added / Removed)"),
    ("member_ban", "Member Ban"),
    ("member_unban", "Member Unban"),
    ("member_timeout", "Member Timeout"),
    ("member_untimeout", "Timeout Removed"),
    ("channel_create", "Channel Created"),
    ("channel_update", "Channel Updated"),
    ("channel_delete", "Channel Deleted"),
    ("thread_create", "Thread Created"),
    ("thread_update", "Thread Updated"),
    ("thread_delete", "Thread Deleted"),
    ("role_create", "Role Created"),
    ("role_update", "Role Updated"),
    ("role_delete", "Role Deleted"),
    ("guild_update", "Server Settings Updated"),
    ("emoji_update", "Server Emojis Updated"),
]

WATCHER_EVENT_LABELS: dict[str, str] = {
    **dict(WATCHER_EVENT_OPTIONS),
    "role_restore": "Roles Restored on Rejoin",
}


_RE_CHANNEL_MENTION = re.compile(r"<#(\d+)>")
_RE_USER_MENTION = re.compile(r"<@!?(\d+)>")
_RE_ROLE_MENTION = re.compile(r"<@&(\d+)>")
_RE_TIMESTAMP_TAG = re.compile(r"<t:(\d+)(?::[a-zA-Z])?>")
_RE_BOLD_MD = re.compile(r"\*\*(.+?)\*\*")
_RE_UNDERLINE_MD = re.compile(r"__(.+?)__")


def _format_watcher_text(
    text: str,
    channel_map: dict[str, str],
    role_map: dict[str, str],
    people: dict[str, dict[str, str]],
    fallback_uid: str = "",
    fallback_user: str = "",
) -> str:
    """Resolve raw Discord mentions, timestamps, and markdown for Web UI logs."""
    if not text:
        return ""

    def _sub_channel(m: re.Match[str]) -> str:
        cid = m.group(1)
        name = channel_map.get(cid)
        return f"#{name}" if name else f"#deleted-channel ({cid[-4:]})"

    def _sub_user(m: re.Match[str]) -> str:
        uid = m.group(1)
        person = people.get(uid)
        if person and person.get("name"):
            return person["name"]
        if uid == fallback_uid and fallback_user:
            return fallback_user
        return f"@user-{uid[-4:]}"

    def _sub_role(m: re.Match[str]) -> str:
        rid = m.group(1)
        name = role_map.get(rid)
        return f"@{name}" if name else f"@role-{rid[-4:]}"

    def _sub_ts(m: re.Match[str]) -> str:
        try:
            return datetime.fromtimestamp(int(m.group(1)), tz=IST).strftime("%d %b %Y, %I:%M %p IST")
        except (ValueError, OSError, OverflowError):
            return m.group(0)

    out = _RE_CHANNEL_MENTION.sub(_sub_channel, text)
    out = _RE_USER_MENTION.sub(_sub_user, out)
    out = _RE_ROLE_MENTION.sub(_sub_role, out)
    out = _RE_TIMESTAMP_TAG.sub(_sub_ts, out)
    out = _RE_BOLD_MD.sub(r"\1", out)
    out = _RE_UNDERLINE_MD.sub(r"\1", out)
    return out


async def get_watcher_bundle(event_filter: str = "all", limit: int = 200) -> dict[str, Any]:
    default_events = [k for k, _ in WATCHER_EVENT_OPTIONS]
    bundle: dict[str, Any] = {
        "config": {
            "log_channel_id": "",
            "events": default_events,
            "restore_roles_on_rejoin": True,
        },
        "event_options": WATCHER_EVENT_OPTIONS,
        "filter": event_filter,
        "logs": [],
        "saved_roles_count": 0,
    }
    db = get_db()
    if db is None:
        return bundle

    query: dict[str, Any] = {}
    if event_filter == "vc":
        query["event"] = {"$in": ["vc_join", "vc_left", "vc_move"]}
    elif event_filter == "msg":
        query["event"] = {"$in": ["msg_delete", "msg_edit", "msg_purge"]}
    elif event_filter == "members":
        query["event"] = {"$in": ["member_join", "member_leave", "member_name_update"]}
    elif event_filter == "mod":
        query["event"] = {"$in": ["member_ban", "member_unban", "member_timeout", "member_untimeout"]}
    elif event_filter == "dp":
        query["event"] = "dp_change"
    elif event_filter == "roles":
        query["event"] = {"$in": ["role_mod", "role_restore", "role_create", "role_update", "role_delete"]}
    elif event_filter == "server":
        query["event"] = {
            "$in": [
                "channel_create",
                "channel_update",
                "channel_delete",
                "thread_create",
                "thread_update",
                "thread_delete",
                "guild_update",
                "emoji_update",
            ]
        }

    async def _fetch_logs():
        return [doc async for doc in db["watcher_logs"].find(query).sort("timestamp", -1).limit(limit)]

    cfg_raw, raw_logs, saved_roles_count, directory = await asyncio.gather(
        db["watcher_config"].find_one({"_id": "config"}),
        _fetch_logs(),
        db["watcher_saved_roles"].count_documents({}),
        get_guild_directory(),
    )
    cfg = cfg_raw or {}
    saved_events = cfg.get("events") if isinstance(cfg.get("events"), list) else default_events
    bundle["config"] = {
        "log_channel_id": str(cfg.get("log_channel_id") or ""),
        "events": [e for e in saved_events if e in default_events],
        "restore_roles_on_rejoin": bool(cfg.get("restore_roles_on_rejoin", True)),
    }
    bundle["saved_roles_count"] = saved_roles_count

    channel_map = {str(c["id"]): str(c["name"]) for c in directory.get("channels", []) if c.get("id") and c.get("name")}
    role_map = {str(r["id"]): str(r["name"]) for r in directory.get("roles", []) if r.get("id") and r.get("name")}
    people = directory.get("people", {})

    logs: list[dict[str, Any]] = []
    for doc in raw_logs:
        ts = float(doc.get("timestamp", 0))
        dt_str = datetime.fromtimestamp(ts, tz=IST).strftime("%d %b %Y, %I:%M:%S %p IST") if ts else ""
        ev = str(doc.get("event", ""))
        uid_str = str(doc.get("user_id") or "")
        raw_user_name = str(doc.get("user_name") or "")
        fmt = lambda s: _format_watcher_text(s, channel_map, role_map, people, uid_str, raw_user_name)

        subject_name = fmt(
            str(
                doc.get("user_name")
                or doc.get("role_name")
                or doc.get("channel_name")
                or (uid_str if uid_str else "Server")
            )
        )
        before_val = str(doc.get("before") or "")
        after_val = str(doc.get("after") or "")
        before_src = ""
        after_src = ""
        if ev == "dp_change":
            if before_val and (WATCHER_AVATAR_DIR / before_val).is_file():
                before_src = f"/api/watcher/avatar/{before_val}"
            elif before_val.startswith(("http://", "https://")):
                before_src = before_val
            elif doc.get("before_url"):
                before_src = str(doc.get("before_url"))

            if after_val and (WATCHER_AVATAR_DIR / after_val).is_file():
                after_src = f"/api/watcher/avatar/{after_val}"
            elif after_val.startswith(("http://", "https://")):
                after_src = after_val
            elif doc.get("after_url"):
                after_src = str(doc.get("after_url"))
        else:
            before_val = fmt(before_val)
            after_val = fmt(after_val)

        logs.append({
            "event": ev,
            "event_label": WATCHER_EVENT_LABELS.get(ev, ev),
            "action": str(doc.get("action", "")),
            "user_name": subject_name,
            "actor_name": fmt(str(doc.get("actor_name") or "")),
            "channel_name": fmt(str(doc.get("channel_name") or "")),
            "summary": fmt(str(doc.get("summary") or "")),
            "before": before_val,
            "after": after_val,
            "before_src": before_src,
            "after_src": after_src,
            "roles": [fmt(str(r)) for r in (doc.get("roles") or [])],
            "formatted_time": dt_str,
        })
    bundle["logs"] = logs
    return bundle


async def save_watcher_config(
    log_channel_id: str,
    events: list[str],
    restore_roles_on_rejoin: bool,
) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    valid_keys = {k for k, _ in WATCHER_EVENT_OPTIONS}
    clean_events = [e for e in events if e in valid_keys]
    ch_int = int(log_channel_id) if str(log_channel_id).isdigit() else None

    await db["watcher_config"].update_one(
        {"_id": "config"},
        {
            "$set": {
                "log_channel_id": ch_int,
                "events": clean_events,
                "restore_roles_on_rejoin": bool(restore_roles_on_rejoin),
                "vc_move_migrated": True,
                "watcher_events_v2": True,
            }
        },
        upsert=True,
    )
    reloaded = await notify_bot_reload("watcher")
    await record_activity(
        "watcher",
        f"Updated server watcher ({len(clean_events)} events, role restore {'ON' if restore_roles_on_rejoin else 'OFF'})",
    )
    return True, _with_reload_notice("Server watcher settings saved.", reloaded)


async def clear_watcher_logs() -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    await db["watcher_logs"].delete_many({})
    await record_activity("watcherClear", "Cleared server watcher logs")
    return True, "Server watcher logs cleared."

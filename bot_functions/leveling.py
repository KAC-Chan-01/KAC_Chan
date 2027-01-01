import asyncio
import bisect
import copy
import hashlib
import io
import math
import os
import random
import time
from collections import defaultdict
from datetime import datetime, timedelta

import discord
from discord.ext import tasks
from pymongo import UpdateOne
from pymongo.errors import PyMongoError

from bot_functions.birthdays import IST, get_ist_now
from shared_functions.curves import (
    MAX_ADMIN_XP_ADJUST,
    MAX_TABLE_LEVELS,
    MAX_XP_CAP,
    validate_curve,
    validate_custom_formula,
    xp_needed_for_next_level,
)
from shared_functions.database import get_db
from shared_functions.roles import is_privileged_role
from shared_functions.state import VoiceEngineState, transition
from bot_functions.ui import (
    ACCENT_GOLD,
    ACCENT_PRIMARY,
    ACCENT_TEAL,
    EMOJI_CONFIG,
    EMOJI_LEVELING,
    OwnedLayoutView,
    v2_card,
)

COLLECTION_NAME = "leveling"

VOICE_TICK_SECONDS = 15
VOICE_MAX_GAP_MS = 35_000
VOICE_FLUSH_TICKS = 4  # Flush pending voice XP to MongoDB every ~60s (4 x 15s)
DUPLICATE_WINDOW_SEC = 300  # 5-minute duplicate message guard
MAX_MULTIPLIER = 100.0
DEFAULT_RETENTION_DAYS = 365
MIN_RETENTION_DAYS = 28
MAX_RETENTION_DAYS = 365 * 5  # 1825 days (5 years)

DEFAULT_CONFIG = {
    "_id": "config",
    "display_mode": "chat_voice",
    "retention_days": DEFAULT_RETENTION_DAYS,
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

DEFAULT_CURVES = {
    "_id": "curves",
    "total": {"type": "polynomial", "a": 5.0, "b": 50.0, "c": 100.0, "max_level": None},
    "chat": {"type": "polynomial", "a": 5.0, "b": 50.0, "c": 100.0, "max_level": None},
    "voice": {"type": "polynomial", "a": 5.0, "b": 50.0, "c": 100.0, "max_level": None},
}

DEFAULT_MULTIPLIERS = {
    "_id": "multipliers",
    "role_stacking": "highest",   # highest | additive | multiplicative
    "event_stacking": "highest",  # highest | additive | multiplicative
    "roles": {},                  # str(role_id) -> {"chat": 1.5, "voice": 1.5}
    "events": [],                 # list of scheduled event dicts
}

DEFAULT_REWARDS = {
    "_id": "rewards",
    "enabled": True,
    "mode": "stackable",          # stackable (keep all) | progressive (keep highest per category)
    "roles": [],                  # [{"category": "total"|"chat"|"voice", "level": 5, "role_id": 123}]
}

# In-memory caches & runtime trackers
_config_cache: dict = copy.deepcopy(DEFAULT_CONFIG)
_curves_cache: dict = copy.deepcopy(DEFAULT_CURVES)
_multipliers_cache: dict = copy.deepcopy(DEFAULT_MULTIPLIERS)
_rewards_cache: dict = copy.deepcopy(DEFAULT_REWARDS)
_curve_table_cache: dict[str, list[int]] = {}

_chat_cooldowns: dict[int, float] = {}
_last_messages: dict[int, tuple[bytes, float]] = {}

# Voice tracking: user_id -> {"last_tick_ms": int, "guild_id": int, "channel_id": int}
_voice_sessions: dict[int, dict] = {}
# Pending voice deltas waiting to flush to MongoDB: user_id -> {"ms": int, "role_ids": list[int], "guild_id": int}
_voice_pending: dict[int, dict] = {}
_voice_tick_counter: int = 0
_cache_prune_ticks: int = 0
_voice_client: discord.Client | None = None


# ==============================================================================
# MONGODB INIT & CACHE HELPERS
# ==============================================================================

def _col():
    db = get_db()
    return db[COLLECTION_NAME] if db is not None else None


async def reload_leveling_cache() -> bool:
    """Refresh config, curves, multipliers, and rewards from MongoDB into memory."""
    global _config_cache, _curves_cache, _multipliers_cache, _rewards_cache
    col = _col()
    if col is None:
        return False

    cfg = await col.find_one({"_id": "config"})
    crv = await col.find_one({"_id": "curves"})
    mul = await col.find_one({"_id": "multipliers"})
    rew = await col.find_one({"_id": "rewards"})

    if cfg:
        _config_cache = cfg
    if crv:
        _curves_cache = crv
        _curve_table_cache.clear()
    if mul:
        _multipliers_cache = mul
    if rew:
        _rewards_cache = rew
    return True


async def ensure_leveling_sections() -> bool:
    """Create missing leveling config sections and leaderboard indexes on startup."""
    col = _col()
    if col is None:
        print("[XP] Skipping leveling setup (MongoDB not connected).")
        return False

    created = []
    for doc in (DEFAULT_CONFIG, DEFAULT_CURVES, DEFAULT_MULTIPLIERS, DEFAULT_REWARDS):
        existing = await col.find_one({"_id": doc["_id"]})
        if existing is None:
            await col.insert_one(copy.deepcopy(doc))
            created.append(doc["_id"])
        elif doc["_id"] == "config":
            missing_updates = {}
            if "display_mode" not in existing:
                missing_updates["display_mode"] = "chat_voice"
            if "retention_days" not in existing:
                missing_updates["retention_days"] = DEFAULT_RETENTION_DAYS
            if missing_updates:
                await col.update_one({"_id": "config"}, {"$set": missing_updates})

    # Indexes for fast /leaderboard sorting and /level rank counts
    await col.create_index([("type", 1), ("total_xp", -1)])
    await col.create_index([("type", 1), ("chat_xp", -1)])
    await col.create_index([("type", 1), ("voice_xp", -1)])
    await col.create_index([("type", 1), ("total_messages", -1), ("user_id", 1)])
    await col.create_index([("type", 1), ("voice_ms", -1), ("user_id", 1)])

    await reload_leveling_cache()

    if created:
        print(f"[XP] Created missing leveling sections in MongoDB: {', '.join(created)}")
    else:
        print("[XP] Verified all leveling sections in MongoDB.")
    return True


def _user_doc_id(user_id: int) -> str:
    return f"user:{user_id}"


_on_display_mode_changed = None


def set_display_mode_callback(callback) -> None:
    """Register an async callback(guild) invoked when display_mode changes in /xp config."""
    global _on_display_mode_changed
    _on_display_mode_changed = callback


def get_display_mode() -> str:
    """Return active XP display mode: 'chat_voice' (default) or 'overall'."""
    mode = str(_config_cache.get("display_mode", "chat_voice")).strip().lower()
    return "overall" if mode == "overall" else "chat_voice"


def get_retention_days() -> int:
    """Return configured data retention window (days) for users who left the server."""
    raw = _config_cache.get("retention_days", DEFAULT_RETENTION_DAYS)
    try:
        days = int(raw)
    except (TypeError, ValueError):
        days = DEFAULT_RETENTION_DAYS
    return max(MIN_RETENTION_DAYS, min(MAX_RETENTION_DAYS, days))


# ==============================================================================
# SAFE XP CURVE ENGINE (SHARED WITH WEB UI VIA shared_functions.curves)
# ==============================================================================

def _get_cumulative_table(category: str, target_xp: int = 0) -> list[int]:
    """Return cached cumulative XP thresholds growing dynamically up to MAX_TABLE_LEVELS."""
    curve = _curves_cache.get(category, DEFAULT_CURVES["total"])
    table = _curve_table_cache.get(category)
    if table is None:
        table = [0]
        _curve_table_cache[category] = table

    # Grow table dynamically until it covers target_xp + 1 next level (or caps out)
    needed_xp = min(MAX_XP_CAP, max(0, target_xp))
    while table[-1] <= needed_xp and table[-1] < MAX_XP_CAP and len(table) <= MAX_TABLE_LEVELS:
        lvl = len(table) - 1
        step = xp_needed_for_next_level(curve, lvl)
        table.append(min(MAX_XP_CAP, table[-1] + step))

    # Pre-warm at least 100 levels once for fast lookups on typical servers
    while len(table) <= 100 and table[-1] < MAX_XP_CAP and len(table) <= MAX_TABLE_LEVELS:
        lvl = len(table) - 1
        step = xp_needed_for_next_level(curve, lvl)
        table.append(min(MAX_XP_CAP, table[-1] + step))

    return table


def level_for_xp(category: str, xp: int) -> int:
    if xp <= 0:
        return 0
    table = _get_cumulative_table(category, target_xp=xp)
    idx = bisect.bisect_right(table, xp) - 1
    return max(0, min(idx, len(table) - 1))


def get_progress(category: str, xp: int) -> dict:
    """Compute level, rank-bar progress, and XP needed for next level."""
    xp = max(0, int(xp))
    table = _get_cumulative_table(category, target_xp=xp)
    lvl = level_for_xp(category, xp)

    if lvl >= len(table) - 1:
        return {
            "level": lvl,
            "xp": xp,
            "xp_into_level": 0,
            "xp_for_next": 0,
            "pct": 100.0,
            "at_max": True,
        }

    floor_xp = table[lvl]
    next_xp = table[lvl + 1]
    span = max(1, next_xp - floor_xp)
    into = max(0, xp - floor_xp)
    pct = min(100.0, (into / span) * 100.0)
    return {
        "level": lvl,
        "xp": xp,
        "xp_into_level": into,
        "xp_for_next": span,
        "pct": pct,
        "at_max": False,
    }


# ==============================================================================
# MULTIPLIER ENGINE (ROLES + SCHEDULED IST EVENTS)
# ==============================================================================

def _parse_ist_dt(text: str) -> datetime | None:
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text.strip(), fmt)
            return dt.replace(tzinfo=IST)
        except ValueError:
            continue
    return None


def _is_event_active(ev: dict, now: datetime) -> bool:
    if not ev.get("enabled", True):
        return False
    start = _parse_ist_dt(ev.get("start", ""))
    end = _parse_ist_dt(ev.get("end", ""))
    if not start or not end or end <= start:
        return False

    recurrence = ev.get("recurrence", "none")
    if recurrence == "none":
        return start <= now < end

    if now.date() < start.date():
        return False

    duration = end - start
    span_days = max(0, (end.date() - start.date()).days)

    for offset in range(span_days + 2):
        candidate_date = now.date() - timedelta(days=offset)
        if candidate_date < start.date():
            continue

        matches = False
        if recurrence == "weekly":
            # Python weekday: Mon=0..Sun=6
            days = ev.get("days") or [start.weekday()]
            matches = candidate_date.weekday() in days
        elif recurrence == "yearly":
            matches = candidate_date.month == start.month and candidate_date.day == start.day

        if matches:
            window_start = datetime(
                candidate_date.year, candidate_date.month, candidate_date.day,
                start.hour, start.minute, tzinfo=IST,
            )
            window_end = window_start + duration
            if window_start <= now < window_end:
                return True
    return False


def _combine_multipliers(values: list[float], policy: str) -> float:
    if not values:
        return 1.0
    if policy == "additive":
        return max(0.0, 1.0 + sum(v - 1.0 for v in values))
    if policy == "multiplicative":
        result = 1.0
        for v in values:
            result *= v
        return max(0.0, result)
    return max(values)  # highest


def compute_multiplier(role_ids: list[int], kind: str, now_ist: datetime) -> tuple[float, list[str]]:
    """Return (total_multiplier, list_of_active_labels) for 'chat' or 'voice'."""
    mul_cfg = _multipliers_cache
    roles_map = mul_cfg.get("roles", {})
    event_stacking = mul_cfg.get("event_stacking", "highest")
    role_vals: list[float] = []
    event_vals: list[float] = []
    labels: list[str] = []

    # Collect active events and any per-role multiplier overrides they define
    active_role_overrides: dict[str, list[tuple[float, str]]] = {}
    for ev in mul_cfg.get("events", []):
        if kind in ev.get("categories", ["chat", "voice"]) and _is_event_active(ev, now_ist):
            ev_name = str(ev.get("name", "Event"))
            val = float(ev.get("multiplier", 1.0))
            if val != 1.0:
                event_vals.append(val)
                labels.append(f"{ev_name} ({val:g}x)")
            overrides = ev.get("role_overrides") or {}
            if isinstance(overrides, dict):
                for rid_key, ov_val in overrides.items():
                    try:
                        ov_float = float(ov_val)
                    except (TypeError, ValueError):
                        continue
                    active_role_overrides.setdefault(str(rid_key), []).append((ov_float, ev_name))

    for rid in role_ids:
        rid_str = str(rid)
        if rid_str in active_role_overrides:
            ov_entries = active_role_overrides[rid_str]
            val = _combine_multipliers([v for v, _ in ov_entries], event_stacking)
            if val != 1.0:
                role_vals.append(val)
                ev_names = ", ".join(dict.fromkeys(name for _, name in ov_entries))
                labels.append(f"<@&{rid}> ({val:g}x via {ev_names})")
            continue

        entry = roles_map.get(rid_str)
        if entry and entry.get("enabled", True):
            val = float(entry.get(kind, 1.0))
            if val != 1.0:
                role_vals.append(val)
                labels.append(f"<@&{rid}> ({val:g}x)")

    role_mult = _combine_multipliers(role_vals, mul_cfg.get("role_stacking", "highest"))
    event_mult = _combine_multipliers(event_vals, event_stacking)
    total = min(MAX_MULTIPLIER, max(0.0, role_mult * event_mult))
    return total, labels


# ==============================================================================
# LIVE CHAT XP HANDLER
# ==============================================================================

async def handle_chat_xp(message: discord.Message) -> None:
    """Award chat XP for an eligible guild message."""
    if message.author.bot or not message.guild or not isinstance(message.author, discord.Member):
        return

    col = _col()
    if col is None:
        return

    chat_cfg = _config_cache.get("chat", DEFAULT_CONFIG["chat"])
    if not chat_cfg.get("enabled", True):
        return

    if message.channel.id in chat_cfg.get("excluded_channels", []):
        return

    role_ids = [r.id for r in message.author.roles]
    excluded_roles = set(chat_cfg.get("excluded_roles", []))
    if excluded_roles and any(rid in excluded_roles for rid in role_ids):
        return

    content = (message.content or "").strip()
    min_len = int(chat_cfg.get("min_length", 0))
    if min_len > 0 and len(content) < min_len:
        return

    user_id = message.author.id
    norm_text = content.lower()
    use_dup_guard = bool(chat_cfg.get("duplicate_guard", True) and norm_text)
    msg_hash = hashlib.blake2b(norm_text.encode("utf-8", errors="ignore"), digest_size=16).digest() if use_dup_guard else None
    cooldown = int(chat_cfg.get("cooldown_sec", 60))

    level_changed = False
    async with _xp_locks[user_id]:
        now_ts = time.time()

        # 5-minute duplicate guard (stores compact 16-byte hash instead of full message text)
        if use_dup_guard and msg_hash is not None:
            last = _last_messages.get(user_id)
            if last and last[0] == msg_hash and (now_ts - last[1]) < DUPLICATE_WINDOW_SEC:
                return

        # Cooldown check (recorded only after the DB write succeeds so errors don't burn cooldown)
        last_award = _chat_cooldowns.get(user_id, 0.0)
        if (now_ts - last_award) < cooldown:
            return

        min_xp = max(1, int(chat_cfg.get("min_xp", 15)))
        max_xp = max(min_xp, int(chat_cfg.get("max_xp", 25)))
        base_xp = random.randint(min_xp, max_xp)

        now_ist = await get_ist_now()
        mult, _ = compute_multiplier(role_ids, "chat", now_ist)
        awarded = max(1, int(round(base_xp * mult)))

        _, level_changed = await _apply_xp_delta_unlocked(
            user_id=user_id,
            chat_delta=awarded,
            msg_delta=1,
        )
        _chat_cooldowns[user_id] = now_ts
        if len(_chat_cooldowns) > 500:
            cutoff = now_ts - max(cooldown, 300)
            for k in [uid for uid, ts in _chat_cooldowns.items() if ts < cutoff]:
                _chat_cooldowns.pop(k, None)
        if use_dup_guard and msg_hash is not None:
            _last_messages[user_id] = (msg_hash, now_ts)
            if len(_last_messages) > 1_000:
                cutoff = now_ts - DUPLICATE_WINDOW_SEC
                for k in [uid for uid, (_, ts) in _last_messages.items() if ts < cutoff]:
                    _last_messages.pop(k, None)

    if level_changed:
        await sync_member_rewards(message.author)


# ==============================================================================
# LIVE VOICE XP TRACKER (15s TICK, 35s GAP CAP, 60s ATLAS FLUSH)
# ==============================================================================

def _count_unmuted_humans(channel: discord.abc.GuildChannel | None) -> int:
    """Count non-bot members in a voice channel who are neither muted nor deafened."""
    if channel is None:
        return 0
    members = getattr(channel, "members", None)
    if not members:
        return 0
    count = 0
    for m in members:
        if m.bot:
            continue
        vs = m.voice
        if vs is None or vs.self_mute or vs.self_deaf or vs.mute or vs.deaf:
            continue
        count += 1
    return count


def _is_voice_eligible(member: discord.Member, channel: discord.abc.GuildChannel | None) -> bool:
    if member.bot or channel is None:
        return False
    voice_cfg = _config_cache.get("voice", DEFAULT_CONFIG["voice"])
    if not voice_cfg.get("enabled", True):
        return False

    vs = member.voice
    if vs is None or vs.channel is None:
        return False
    if vs.self_mute or vs.self_deaf or vs.mute or vs.deaf:
        return False
    if member.guild.afk_channel and channel.id == member.guild.afk_channel.id:
        return False
    if channel.id in voice_cfg.get("excluded_channels", []):
        return False
    if _count_unmuted_humans(channel) < 2:
        return False

    excluded_roles = set(voice_cfg.get("excluded_roles", []))
    if excluded_roles and any(r.id in excluded_roles for r in member.roles):
        return False
    return True


def _settle_voice_member(member: discord.Member, now_ms: int) -> None:
    """Add bounded elapsed time since last tick into the pending buffer."""
    session = _voice_sessions.get(member.id)
    if not session:
        return
    elapsed = max(0, now_ms - session["last_tick_ms"])
    elapsed = min(elapsed, VOICE_MAX_GAP_MS)
    session["last_tick_ms"] = now_ms

    if elapsed > 0:
        entry = _voice_pending.setdefault(member.id, {"ms": 0, "role_ids": [], "guild_id": member.guild.id})
        entry["ms"] += elapsed
        entry["role_ids"] = [r.id for r in member.roles]
        entry["guild_id"] = member.guild.id


async def _flush_voice_user(user_id: int) -> None:
    col = _col()
    if col is None:
        return

    voice_cfg = _config_cache.get("voice", DEFAULT_CONFIG["voice"])
    raw_interval_sec = max(0, int(voice_cfg.get("interval_sec", 60)))
    interval_ms = raw_interval_sec * 1000 if raw_interval_sec > 0 else VOICE_TICK_SECONDS * 1000
    xp_per_interval = max(1, int(voice_cfg.get("xp_per_interval", 10)))

    member = None
    level_changed = False
    async with _xp_locks[user_id]:
        pending = _voice_pending.get(user_id)
        if not pending or pending["ms"] <= 0:
            _voice_pending.pop(user_id, None)
            return
        flush_ms = int(pending["ms"])
        role_ids = list(pending.get("role_ids") or [])
        guild_id = pending.get("guild_id")
        guild = _voice_client.get_guild(guild_id) if _voice_client else None
        member = guild.get_member(user_id) if guild else None

        doc_id = _user_doc_id(user_id)
        existing = await col.find_one({"_id": doc_id})
        prev_progress = int(existing.get("voice_progress_ms", 0)) if existing else 0

        total_progress = prev_progress + flush_ms
        intervals = total_progress // interval_ms
        leftover_ms = total_progress % interval_ms

        voice_xp_gain = 0
        if intervals > 0:
            now_ist = await get_ist_now()
            mult, _ = compute_multiplier(role_ids, "voice", now_ist)
            voice_xp_gain = max(1, int(round(intervals * xp_per_interval * mult)))

        _, level_changed = await _apply_xp_delta_unlocked(
            user_id=user_id,
            voice_delta=voice_xp_gain,
            voice_ms_delta=flush_ms,
            voice_progress_ms=leftover_ms,
            existing=existing,
        )
        # Deduct only after the MongoDB write succeeds so transient DB blips preserve earned time
        cur_pending = _voice_pending.get(user_id)
        if cur_pending is not None:
            cur_pending["ms"] -= flush_ms
            if cur_pending["ms"] <= 0:
                _voice_pending.pop(user_id, None)

    if member is not None and level_changed:
        await sync_member_rewards(member)


async def handle_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
) -> None:
    """Start, settle, or stop voice XP tracking whenever a member's voice state changes."""
    if member.bot:
        return

    now_ms = int(time.time() * 1000)

    # Re-evaluate the triggering member and everyone else in the affected channel(s)
    # since crossing the 2-unmuted-humans threshold changes eligibility for all of them.
    affected: dict[int, discord.Member] = {member.id: member}
    for ch in (before.channel, after.channel):
        if ch is not None:
            for m in getattr(ch, "members", ()):
                if not m.bot:
                    affected[m.id] = m

    for m in affected.values():
        if m.id in _voice_sessions:
            _settle_voice_member(m, now_ms)

        ch = m.voice.channel if m.voice else None
        if _is_voice_eligible(m, ch):
            if m.id not in _voice_sessions or _voice_sessions[m.id]["channel_id"] != ch.id:
                _voice_sessions[m.id] = {
                    "last_tick_ms": now_ms,
                    "guild_id": m.guild.id,
                    "channel_id": ch.id,
                }
        else:
            _voice_sessions.pop(m.id, None)
            if m.id in _voice_pending:
                await _flush_voice_user(m.id)

    _sync_voice_engine_state()


def _sync_voice_engine_state() -> None:
    if not voice_xp_loop.is_running():
        return
    count = len(_voice_sessions)
    if count > 0:
        transition("voice", VoiceEngineState.TRACKING, f"{count} active VC member(s)")
    else:
        transition("voice", VoiceEngineState.IDLE, "0 active")


def get_voice_runtime_stats() -> dict:
    return {"active_sessions": len(_voice_sessions), "pending_flushes": len(_voice_pending)}


async def flush_all_voice_sessions() -> int:
    """Settle and flush all active/pending voice sessions to MongoDB (called on graceful shutdown)."""
    now_ms = int(time.time() * 1000)
    if _voice_client is not None:
        for user_id, session in list(_voice_sessions.items()):
            guild = _voice_client.get_guild(session["guild_id"])
            member = guild.get_member(user_id) if guild else None
            if member is not None:
                _settle_voice_member(member, now_ms)

    _voice_sessions.clear()
    flushed = 0
    for uid in list(_voice_pending.keys()):
        await _flush_voice_user(uid)
        flushed += 1
    if voice_xp_loop.is_running():
        voice_xp_loop.cancel()
    if retention_cleanup_loop.is_running():
        retention_cleanup_loop.cancel()
    transition("voice", VoiceEngineState.STOPPED, f"flushed {flushed} session(s)")
    return flushed


def _prune_runtime_caches() -> None:
    """Periodically evict expired chat guards and idle image/nameplate caches."""
    now_ts = time.time()
    chat_cfg = _config_cache.get("chat", DEFAULT_CONFIG["chat"])
    cooldown_cutoff = now_ts - max(int(chat_cfg.get("cooldown_sec", 60)), 300)
    for k in [uid for uid, ts in _chat_cooldowns.items() if ts < cooldown_cutoff]:
        _chat_cooldowns.pop(k, None)

    dup_cutoff = now_ts - DUPLICATE_WINDOW_SEC
    for k in [uid for uid, (_, ts) in _last_messages.items() if ts < dup_cutoff]:
        _last_messages.pop(k, None)

    try:
        from bot_functions.rank_card import purge_rank_caches
        purge_rank_caches()
    except Exception:
        pass
    try:
        from bot_functions.leaderboard_card import purge_leaderboard_caches
        purge_leaderboard_caches()
    except Exception:
        pass


@tasks.loop(seconds=VOICE_TICK_SECONDS)
async def voice_xp_loop():
    global _voice_tick_counter, _cache_prune_ticks
    if _voice_client is None:
        return

    now_ms = int(time.time() * 1000)
    active_ids = list(_voice_sessions.keys())

    for user_id in active_ids:
        session = _voice_sessions.get(user_id)
        if not session:
            continue
        guild = _voice_client.get_guild(session["guild_id"])
        member = guild.get_member(user_id) if guild else None

        if member and _is_voice_eligible(member, member.voice.channel if member.voice else None):
            _settle_voice_member(member, now_ms)
        else:
            _voice_sessions.pop(user_id, None)
            if user_id in _voice_pending:
                try:
                    await _flush_voice_user(user_id)
                except Exception as e:
                    print(f"[XP] Voice flush failed for {user_id} (will retry): {e}")

    _voice_tick_counter += 1
    if _voice_tick_counter >= VOICE_FLUSH_TICKS:
        _voice_tick_counter = 0
        for uid in list(_voice_pending.keys()):
            try:
                await _flush_voice_user(uid)
            except Exception as e:
                print(f"[XP] Scheduled voice flush failed for {uid} (will retry): {e}")

    _cache_prune_ticks += 1
    if _cache_prune_ticks >= 20:  # Every ~5 minutes (20 x 15s)
        _cache_prune_ticks = 0
        _prune_runtime_caches()

    _sync_voice_engine_state()


voice_xp_loop.add_exception_type(PyMongoError)


async def handle_member_leave(member: discord.Member) -> None:
    """Mark a departing member's leveling document with left_at timestamp for retention cleanup."""
    _voice_sessions.pop(member.id, None)
    _voice_pending.pop(member.id, None)
    cached = _live_member_ids_cache.get(member.guild.id)
    if cached is not None:
        cached[1].discard(member.id)
    col = _col()
    if col is None:
        return
    try:
        await col.update_one(
            {"_id": _user_doc_id(member.id), "type": "member"},
            {"$set": {"left_at": time.time()}},
        )
    except Exception as exc:
        print(f"[XP] Failed to mark left_at for user {member.id}: {exc}")


async def handle_member_rejoin(member: discord.Member) -> None:
    """Clear left_at when a member rejoins so their leveling data is retained."""
    if is_active_human_member(member):
        cached = _live_member_ids_cache.get(member.guild.id)
        if cached is not None:
            cached[1].add(member.id)
    col = _col()
    if col is None:
        return
    try:
        await col.update_one(
            {"_id": _user_doc_id(member.id), "type": "member"},
            {"$unset": {"left_at": ""}},
        )
    except Exception as exc:
        print(f"[XP] Failed to clear left_at for user {member.id}: {exc}")


async def purge_expired_left_members() -> int:
    """Delete leveling records for members who left longer than retention_days ago."""
    col = _col()
    if col is None:
        return 0
    days = get_retention_days()
    cutoff = time.time() - (days * 86400)
    try:
        res = await col.delete_many({"type": "member", "left_at": {"$lte": cutoff}})
        if res.deleted_count > 0:
            print(f"[XP] Retention cleanup purged {res.deleted_count} departed member record(s) older than {days} days.")
        return int(res.deleted_count)
    except Exception as exc:
        print(f"[XP] Retention cleanup failed: {exc}")
        return 0


@tasks.loop(hours=24)
async def retention_cleanup_loop() -> None:
    await purge_expired_left_members()


@tasks.loop(minutes=30)
async def member_presence_sync_loop() -> None:
    if _voice_client is None or not _voice_client.is_ready():
        return
    gid_raw = os.getenv("GUILD_ID", "").strip()
    guild = _voice_client.get_guild(int(gid_raw)) if gid_raw.isdigit() else None
    if guild is None:
        guild = _voice_client.guilds[0] if _voice_client.guilds else None
    if guild is None:
        return
    try:
        ok, msg, stats = await sync_member_presence(guild)
        if ok and (member_presence_sync_loop.current_loop == 0 or stats.get("marked_left") or stats.get("restored")):
            print(f"[SYNC] {msg}")
    except Exception as exc:
        print(f"[SYNC] Background member presence sync failed for {guild.id}: {exc}")


def start_voice_xp_loop(client: discord.Client) -> None:
    """Seed anyone already in voice channels and start the 15-second voice XP loop."""
    global _voice_client
    _voice_client = client
    now_ms = int(time.time() * 1000)

    seeded = 0
    for guild in client.guilds:
        for vc in guild.voice_channels:
            for member in vc.members:
                if _is_voice_eligible(member, vc):
                    _voice_sessions[member.id] = {
                        "last_tick_ms": now_ms,
                        "guild_id": guild.id,
                        "channel_id": vc.id,
                    }
                    seeded += 1

    if not voice_xp_loop.is_running():
        voice_xp_loop.start()
        _sync_voice_engine_state()
    if not retention_cleanup_loop.is_running():
        retention_cleanup_loop.start()
    if not member_presence_sync_loop.is_running():
        member_presence_sync_loop.start()
        print(f"[XP] Started voice XP loop (tick={VOICE_TICK_SECONDS}s, seeded={seeded} active VC member(s)) & background member presence sync (30m).")


# ==============================================================================
# SHARED USER XP WRITER & RECALCULATION
# ==============================================================================

_xp_locks: defaultdict[int, asyncio.Lock] = defaultdict(asyncio.Lock)


async def _apply_xp_delta_unlocked(
    user_id: int,
    chat_delta: int = 0,
    voice_delta: int = 0,
    msg_delta: int = 0,
    voice_ms_delta: int = 0,
    voice_progress_ms: int | None = None,
    existing: dict | None = None,
) -> tuple[dict | None, bool]:
    """Unlocked inner XP read-modify-write. Caller MUST hold _xp_locks[user_id]."""
    col = _col()
    if col is None:
        return None, False

    doc_id = _user_doc_id(user_id)
    now_ts = int(time.time())

    if existing is None:
        existing = await col.find_one({"_id": doc_id})
    cur_chat = int(existing.get("chat_xp", 0)) if existing else 0
    cur_voice = int(existing.get("voice_xp", 0)) if existing else 0
    cur_msgs = int(existing.get("total_messages", 0)) if existing else 0
    cur_vms = int(existing.get("voice_ms", 0)) if existing else 0
    cur_vprog = int(existing.get("voice_progress_ms", 0)) if existing else 0

    old_c_lvl = int(existing.get("chat_level", 0)) if existing else 0
    old_v_lvl = int(existing.get("voice_level", 0)) if existing else 0
    old_t_lvl = int(existing.get("total_level", 0)) if existing else 0

    new_chat = max(0, min(MAX_XP_CAP, cur_chat + chat_delta))
    new_voice = max(0, min(MAX_XP_CAP, cur_voice + voice_delta))
    new_total = min(MAX_XP_CAP, new_chat + new_voice)

    new_c_lvl = level_for_xp("chat", new_chat)
    new_v_lvl = level_for_xp("voice", new_voice)
    new_t_lvl = level_for_xp("total", new_total)

    fields = {
        "type": "member",
        "user_id": user_id,
        "chat_xp": new_chat,
        "voice_xp": new_voice,
        "total_xp": new_total,
        "chat_level": new_c_lvl,
        "voice_level": new_v_lvl,
        "total_level": new_t_lvl,
        "total_messages": max(0, cur_msgs + msg_delta),
        "voice_ms": max(0, cur_vms + voice_ms_delta),
        "voice_progress_ms": cur_vprog if voice_progress_ms is None else max(0, voice_progress_ms),
        "updated_at": now_ts,
    }

    await col.update_one({"_id": doc_id}, {"$set": fields}, upsert=True)
    level_changed = new_c_lvl != old_c_lvl or new_v_lvl != old_v_lvl or new_t_lvl != old_t_lvl
    return {"_id": doc_id, **fields}, level_changed


async def _apply_xp_delta(
    user_id: int,
    chat_delta: int = 0,
    voice_delta: int = 0,
    msg_delta: int = 0,
    voice_ms_delta: int = 0,
    voice_progress_ms: int | None = None,
    member: discord.Member | None = None,
) -> dict | None:
    """Apply XP/stat deltas under per-member lock and sync reward roles after releasing lock."""
    async with _xp_locks[user_id]:
        updated, level_changed = await _apply_xp_delta_unlocked(
            user_id=user_id,
            chat_delta=chat_delta,
            voice_delta=voice_delta,
            msg_delta=msg_delta,
            voice_ms_delta=voice_ms_delta,
            voice_progress_ms=voice_progress_ms,
        )

    if member is not None and level_changed:
        await sync_member_rewards(member)

    return updated


async def recalculate_all_levels() -> int:
    """Recalculate stored levels for all members after a curve change without clobbering concurrent XP writes."""
    col = _col()
    if col is None:
        return 0

    count = 0
    batch: list[UpdateOne] = []
    async for doc in col.find({"type": "member"}, {"_id": 1, "chat_xp": 1, "voice_xp": 1}):
        c_xp = int(doc.get("chat_xp", 0))
        v_xp = int(doc.get("voice_xp", 0))
        t_xp = min(MAX_XP_CAP, c_xp + v_xp)
        filt: dict = {"_id": doc["_id"]}
        filt["chat_xp"] = doc["chat_xp"] if "chat_xp" in doc else {"$exists": False}
        filt["voice_xp"] = doc["voice_xp"] if "voice_xp" in doc else {"$exists": False}
        batch.append(
            UpdateOne(
                filt,
                {
                    "$set": {
                        "total_xp": t_xp,
                        "chat_level": level_for_xp("chat", c_xp),
                        "voice_level": level_for_xp("voice", v_xp),
                        "total_level": level_for_xp("total", t_xp),
                    }
                },
            )
        )
        count += 1
        if len(batch) >= 500:
            await col.bulk_write(batch, ordered=False)
            batch.clear()
    if batch:
        await col.bulk_write(batch, ordered=False)
    return count


# ==============================================================================
# DISPLAY FORMATTERS (/level & /leaderboard)
# ==============================================================================

def _progress_bar(pct: float, length: int = 12) -> str:
    filled = max(0, min(length, int(round((pct / 100.0) * length))))
    return "█" * filled + "░" * (length - filled)


def _format_voice_time(ms: int) -> str:
    total_mins = max(0, int(ms // 60_000))
    hours, mins = divmod(total_mins, 60)
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"


_live_member_ids_cache: dict[int, tuple[float, set[int]]] = {}
_LIVE_MEMBERS_TTL = 300.0


def is_active_human_member(member: discord.Member) -> bool:
    """Return True if member is a non-bot, non-deleted Discord account."""
    if member.bot:
        return False
    uname = (member.name or "").strip().lower()
    dname = (member.display_name or "").strip().lower()
    gname = (getattr(member, "global_name", None) or "").strip().lower()
    if (
        uname.startswith("deleted_user_")
        or uname.startswith("deleted user")
        or dname.startswith("deleted user")
        or gname.startswith("deleted user")
    ):
        return False
    return True


async def ensure_guild_members_loaded(guild: discord.Guild | None, *, force_refresh: bool = False) -> set[int]:
    """Return authoritative non-bot, non-deleted member IDs currently in the server via Discord REST (cached 5m)."""
    if guild is None:
        return set()
    now = time.monotonic()
    cached = _live_member_ids_cache.get(guild.id)
    if not force_refresh and cached is not None and (now - cached[0]) < _LIVE_MEMBERS_TTL and cached[1]:
        return set(cached[1])

    present_ids: set[int] = set()
    try:
        async for m in guild.fetch_members(limit=None):
            if is_active_human_member(m):
                present_ids.add(m.id)
    except Exception as exc:
        print(f"[XP] REST fetch_members failed for {guild.id}, falling back to gateway cache: {exc}")
        if not guild.chunked:
            try:
                await guild.chunk(cache=True)
            except Exception as chunk_exc:
                print(f"[XP] Could not chunk guild members for {guild.id}: {chunk_exc}")
        present_ids = {m.id for m in guild.members if is_active_human_member(m)}

    if present_ids:
        _live_member_ids_cache[guild.id] = (now, set(present_ids))
    return present_ids


def _in_server_query(guild: discord.Guild | None, present_ids: set[int] | None = None) -> dict:
    """Return a MongoDB filter matching only active non-bot members currently in the server."""
    query: dict = {"type": "member", "left_at": None}
    if present_ids is not None:
        if present_ids:
            query["user_id"] = {"$in": list(present_ids)}
    elif guild is not None and guild.members:
        query["user_id"] = {"$in": [m.id for m in guild.members if is_active_human_member(m)]}
    return query


async def sync_member_presence(guild: discord.Guild) -> tuple[bool, str, dict]:
    """Reconcile MongoDB leveling member records against live Discord server membership.

    Marks departed members with `left_at` (so leaderboards, rank lookups, and offline Web UI
    views exclude them) and clears `left_at` for any present members who previously left.
    """
    col = _col()
    if col is None:
        return False, "MongoDB is not connected.", {}

    present_ids = await ensure_guild_members_loaded(guild, force_refresh=True)
    if not present_ids:
        return False, "Could not load the server member list from Discord.", {}

    now_ts = time.time()
    ops: list[UpdateOne] = []
    total_records = 0
    in_server = 0
    marked_left = 0
    restored = 0
    already_left = 0

    async for doc in col.find({"type": "member"}, {"_id": 1, "user_id": 1, "left_at": 1}):
        total_records += 1
        uid_raw = doc.get("user_id")
        if uid_raw is None:
            doc_id_str = str(doc.get("_id") or "")
            if doc_id_str.startswith("user:") and doc_id_str[5:].isdigit():
                uid_raw = doc_id_str[5:]
            else:
                continue
        try:
            uid = int(uid_raw)
        except (TypeError, ValueError):
            continue
        needs_uid_fix = not isinstance(doc.get("user_id"), int) or doc.get("user_id") != uid
        has_left = doc.get("left_at") is not None
        if uid in present_ids:
            in_server += 1
            update: dict = {}
            if has_left:
                restored += 1
                update["$unset"] = {"left_at": ""}
            if needs_uid_fix:
                update["$set"] = {"user_id": uid}
            if update:
                ops.append(UpdateOne({"_id": doc["_id"]}, update))
        else:
            if not has_left:
                marked_left += 1
                set_fields: dict = {"left_at": now_ts}
                if needs_uid_fix:
                    set_fields["user_id"] = uid
                ops.append(UpdateOne({"_id": doc["_id"]}, {"$set": set_fields}))
            else:
                already_left += 1
                if needs_uid_fix:
                    ops.append(UpdateOne({"_id": doc["_id"]}, {"$set": {"user_id": uid}}))

        if len(ops) >= 500:
            await col.bulk_write(ops, ordered=False)
            ops.clear()

    if ops:
        await col.bulk_write(ops, ordered=False)

    stats = {
        "total_records": total_records,
        "in_server": in_server,
        "marked_left": marked_left,
        "restored": restored,
        "already_left": already_left,
        "live_members": len(present_ids),
    }
    rec_word = "record" if total_records == 1 else "records"
    mem_word = "member" if in_server == 1 else "members"
    if marked_left == 0 and restored == 0:
        msg = f"Checked {total_records:,} {rec_word} — all {in_server:,} active {mem_word} are already in sync."
    else:
        parts = [f"{in_server:,} in server"]
        if marked_left:
            parts.append(f"{marked_left:,} marked as left")
        if restored:
            parts.append(f"{restored:,} restored")
        msg = f"Synced {total_records:,} {rec_word} — " + ", ".join(parts) + "."
    return True, msg, stats


async def _get_rank(field: str, value: int, guild: discord.Guild | None = None) -> int:
    col = _col()
    if col is None:
        return 1
    present_ids = await ensure_guild_members_loaded(guild)
    higher = await col.count_documents({**_in_server_query(guild, present_ids), field: {"$gt": value}})
    return higher + 1


async def get_leaderboard_rank(
    category: str,
    value: int,
    guild: discord.Guild | None = None,
) -> int | None:
    """Return exact 1-based tie-aware leaderboard rank for a category, or None if unranked (value <= 0).

    Matches `_fetch_leaderboard_page` eligibility (current server member with `rank_field > 0`),
    activity-based sorting for Chat (`total_messages`) and Voice (`voice_ms`), and competition
    tie-breaking without loading the leaderboard into memory.
    """
    if value <= 0:
        return None
    col = _col()
    if col is None:
        return None
    rank_field = _LEADERBOARD_FIELDS.get(category, _LEADERBOARD_FIELDS["total"])[0]
    present_ids = await ensure_guild_members_loaded(guild)
    higher = await col.count_documents({**_in_server_query(guild, present_ids), rank_field: {"$gt": value}})
    return higher + 1


async def build_level_view(member: discord.Member, view: str = "auto") -> tuple[bool, discord.ui.LayoutView | str]:
    """Build /level Components V2 LayoutView respecting the server's XP display_mode."""
    col = _col()
    if col is None:
        return False, "MongoDB is not connected right now."

    # Flush pending VC time for this user so their stats are up to date
    if member.id in _voice_pending:
        await _flush_voice_user(member.id)

    doc = await col.find_one({"_id": _user_doc_id(member.id)})
    chat_xp = int(doc.get("chat_xp", 0)) if doc else 0
    voice_xp = int(doc.get("voice_xp", 0)) if doc else 0
    total_xp = int(doc.get("total_xp", chat_xp + voice_xp)) if doc else 0
    total_msgs = int(doc.get("total_messages", 0)) if doc else 0
    voice_ms = int(doc.get("voice_ms", 0)) if doc else 0

    t_prog = get_progress("total", total_xp)
    c_prog = get_progress("chat", chat_xp)
    v_prog = get_progress("voice", voice_xp)
    display_mode = get_display_mode()

    if view in ("auto", "all"):
        effective_view = "overall" if display_mode == "overall" else "chat_voice"
    elif view == "total" and display_mode != "overall":
        effective_view = "chat_voice"
    else:
        effective_view = view

    def _fmt_block(prog: dict, rank: int, extra: str = "") -> str:
        bar = _progress_bar(prog["pct"])
        if prog["at_max"]:
            line = f"**Level {prog['level']}** (MAX) • Rank **#{rank}**\n`{bar}` 100%\nTotal XP: **{prog['xp']:,}**"
        else:
            line = (
                f"**Level {prog['level']}** • Rank **#{rank}**\n"
                f"`{bar}` {prog['pct']:.0f}%\n"
                f"{prog['xp_into_level']:,} / {prog['xp_for_next']:,} XP (Total: **{prog['xp']:,}**)"
            )
        return f"{line}\n{extra}" if extra else line

    layout = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(accent_color=ACCENT_PRIMARY)

    if effective_view in ("total", "overall"):
        rank = await _get_rank("total_xp", total_xp, guild=member.guild)
        header_text = (
            f"### {EMOJI_LEVELING} {member.display_name}'s Level\n"
            f"**🏆 Overall Level**\n"
            + _fmt_block(
                t_prog,
                rank,
                f"💬 Messages: **{total_msgs:,}** • 🎙️ Active Voice Time: **{_format_voice_time(voice_ms)}**",
            )
        )
        container.add_item(
            discord.ui.Section(
                discord.ui.TextDisplay(header_text),
                accessory=discord.ui.Thumbnail(media=member.display_avatar.url),
            )
        )
    elif effective_view == "chat":
        rank = await _get_rank("total_messages", total_msgs, guild=member.guild)
        header_text = (
            f"### {EMOJI_LEVELING} {member.display_name}'s Level\n"
            f"**💬 Chat Level**\n"
            + _fmt_block(c_prog, rank, f"💬 Counted Messages: **{total_msgs:,}**")
        )
        container.add_item(
            discord.ui.Section(
                discord.ui.TextDisplay(header_text),
                accessory=discord.ui.Thumbnail(media=member.display_avatar.url),
            )
        )
    elif effective_view == "voice":
        rank = await _get_rank("voice_ms", voice_ms, guild=member.guild)
        header_text = (
            f"### {EMOJI_LEVELING} {member.display_name}'s Level\n"
            f"**🎙️ Voice Level**\n"
            + _fmt_block(v_prog, rank, f"🎙️ Active Voice Time: **{_format_voice_time(voice_ms)}**")
        )
        container.add_item(
            discord.ui.Section(
                discord.ui.TextDisplay(header_text),
                accessory=discord.ui.Thumbnail(media=member.display_avatar.url),
            )
        )
    else:
        c_rank = await _get_rank("total_messages", total_msgs, guild=member.guild)
        v_rank = await _get_rank("voice_ms", voice_ms, guild=member.guild)
        container.add_item(
            discord.ui.Section(
                discord.ui.TextDisplay(
                    f"### {EMOJI_LEVELING} {member.display_name}'s Level\n"
                    f"**💬 Chat**\n"
                    + _fmt_block(c_prog, c_rank, f"Messages: **{total_msgs:,}**")
                ),
                accessory=discord.ui.Thumbnail(media=member.display_avatar.url),
            )
        )
        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        container.add_item(
            discord.ui.TextDisplay(
                f"**🎙️ Voice**\n{_fmt_block(v_prog, v_rank, f'Voice Time: **{_format_voice_time(voice_ms)}**')}"
            )
        )

    now_ist = await get_ist_now()
    mult_c, _ = compute_multiplier([r.id for r in member.roles], "chat", now_ist)
    mult_v, _ = compute_multiplier([r.id for r in member.roles], "voice", now_ist)
    if mult_c != 1.0 or mult_v != 1.0:
        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        container.add_item(
            discord.ui.TextDisplay(f"-# Active Multipliers — Chat: {mult_c:g}x | Voice: {mult_v:g}x")
        )

    layout.add_item(container)
    return True, layout


# (rank_field, xp_field, lvl_field, title)
_LEADERBOARD_FIELDS = {
    "total": ("total_xp", "total_xp", "total_level", "🏆 Overall Leaderboard"),
    "chat": ("total_messages", "chat_xp", "chat_level", "💬 Chat Leaderboard"),
    "voice": ("voice_ms", "voice_xp", "voice_level", "🎙️ Voice Leaderboard"),
}


_user_name_cache: dict[int, str] = {}


async def _resolve_leaderboard_name(
    guild: discord.Guild,
    uid: int,
    bot: discord.Client | None = None,
) -> str:
    """Use silent <@uid> for current members; fall back to cached/fetched Discord name if they left."""
    if guild.get_member(uid) is not None:
        return f"<@{uid}>"

    cached = _user_name_cache.get(uid)
    if cached:
        return cached

    if bot is not None:
        user = bot.get_user(uid)
        if user is None:
            try:
                user = await bot.fetch_user(uid)
            except (discord.NotFound, discord.HTTPException):
                user = None
        if user is not None:
            resolved = discord.utils.escape_markdown(user.display_name or user.name)
            if len(_user_name_cache) >= 2_000:
                _user_name_cache.pop(next(iter(_user_name_cache)), None)
            _user_name_cache[uid] = resolved
            return resolved

    return f"User {uid}"


def _resolve_plain_name(guild: discord.Guild, uid: int, bot: discord.Client | None = None) -> str:
    """Resolve plain display name for PNG rendering (nick -> display_name -> username -> fallback)."""
    member = guild.get_member(uid)
    if member is not None:
        return member.nick or member.display_name or member.name
    cached = _user_name_cache.get(uid)
    if cached:
        return cached
    if bot is not None:
        user = bot.get_user(uid)
        if user is not None:
            return user.display_name or user.name
    return f"User {uid}"


def _format_lb_stat_line(category: str, xp_val: int, doc: dict) -> str:
    """Format concise mockup-style activity line for PNG rows."""
    if category == "voice":
        vc_ms = max(0, int(doc.get("voice_ms", 0)))
        if vc_ms > 0 and vc_ms < 60_000:
            vc_str = "<1m"
        else:
            vc_str = _format_voice_time(vc_ms)
        return f"{vc_str} • {xp_val:,} XP"
    if category == "total":
        msgs = int(doc.get("total_messages", 0))
        msg_word = "message" if msgs == 1 else "messages"
        vc_ms = max(0, int(doc.get("voice_ms", 0)))
        vc_str = "<1m" if 0 < vc_ms < 60_000 else _format_voice_time(vc_ms)
        return f"{xp_val:,} XP • {msgs:,} {msg_word} • {vc_str}"
    msgs = int(doc.get("total_messages", 0))
    msg_word = "message" if msgs == 1 else "messages"
    return f"{msgs:,} {msg_word} • {xp_val:,} XP"


async def _fetch_leaderboard_page(
    guild: discord.Guild,
    category: str,
    page: int,
    per_page: int,
    bot: discord.Client | None = None,
) -> tuple[bool, dict | str]:
    col = _col()
    if col is None:
        return False, "MongoDB is not connected right now."

    rank_field, xp_field, lvl_field, title = _LEADERBOARD_FIELDS.get(category, _LEADERBOARD_FIELDS["total"])
    present_ids = await ensure_guild_members_loaded(guild)
    member_filter = _in_server_query(guild, present_ids)
    total_users = await col.count_documents({**member_filter, rank_field: {"$gt": 0}})
    if total_users == 0:
        empty_body = (
            "No one has earned XP in this category yet."
            if category == "total"
            else "No one has recorded activity in this category yet."
        )
        return True, {
            "title": title,
            "total_users": 0,
            "page": 1,
            "max_page": 1,
            "body": empty_body,
            "entries": [],
        }

    max_page = max(1, math.ceil(total_users / per_page))
    page = max(1, min(page, max_page))
    skip = (page - 1) * per_page

    cursor = (
        col.find({**member_filter, rank_field: {"$gt": 0}})
        .sort([(rank_field, -1), ("user_id", 1)])
        .skip(skip)
        .limit(per_page)
    )
    rows = [doc async for doc in cursor]

    # Tie-aware competition ranking anchored to exact count of higher-ranked active members across all pages
    first_score = int(rows[0].get(rank_field, 0)) if rows else 0
    prev_rank = (await col.count_documents({**member_filter, rank_field: {"$gt": first_score}})) + 1 if rows else 1
    prev_score = first_score

    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    lines = []
    entries = []
    for offset, doc in enumerate(rows):
        uid = int(doc["user_id"])
        score_val = int(doc.get(rank_field, 0))
        xp_val = int(doc.get(xp_field, 0))
        if offset == 0:
            rank_num = prev_rank
        elif score_val == prev_score:
            rank_num = prev_rank
        else:
            rank_num = skip + offset + 1
        prev_rank = rank_num
        prev_score = score_val

        name = await _resolve_leaderboard_name(guild, uid, bot=bot)
        plain_name = _resolve_plain_name(guild, uid, bot=bot)
        if plain_name == f"User {uid}" and not name.startswith("<@"):
            plain_name = name.replace("\\", "")
        lvl_val = int(doc.get(lvl_field, level_for_xp(category, xp_val)))
        prefix = medals.get(rank_num, f"**#{rank_num}**")
        header = f"{prefix} {name} • **Level {lvl_val}**"

        if category == "voice":
            raw_vc_ms = max(0, int(doc.get("voice_ms", 0)))
            if 0 < raw_vc_ms < 60_000:
                vc_str = "<1 Minute"
            else:
                total_mins = raw_vc_ms // 60_000
                hrs, mins = divmod(total_mins, 60)
                if hrs > 0 and mins > 0:
                    vc_str = f"{hrs:,} {'Hour' if hrs == 1 else 'Hours'} {mins} {'Minute' if mins == 1 else 'Minutes'}"
                elif hrs > 0:
                    vc_str = f"{hrs:,} {'Hour' if hrs == 1 else 'Hours'}"
                else:
                    vc_str = f"{mins} {'Minute' if mins == 1 else 'Minutes'}"
            detail = f"-# {vc_str} • {xp_val:,} Experience"
        elif category == "total":
            msgs = int(doc.get("total_messages", 0))
            msg_str = f"{msgs:,} {'Message' if msgs == 1 else 'Messages'}"
            total_mins = max(0, int(doc.get("voice_ms", 0)) // 60_000)
            hrs, mins = divmod(total_mins, 60)
            if hrs > 0 and mins > 0:
                vc_str = f"{hrs:,} {'Hour' if hrs == 1 else 'Hours'} {mins} {'Minute' if mins == 1 else 'Minutes'}"
            elif hrs > 0:
                vc_str = f"{hrs:,} {'Hour' if hrs == 1 else 'Hours'}"
            else:
                vc_str = f"{mins} {'Minute' if mins == 1 else 'Minutes'}"
            detail = f"-# {xp_val:,} Experience • {msg_str} • {vc_str}"
        else:
            msgs = int(doc.get("total_messages", 0))
            msg_str = f"{msgs:,} {'Message' if msgs == 1 else 'Messages'}"
            detail = f"-# {msg_str} • {xp_val:,} Experience"

        lines.append(f"{header}\n{detail}")
        entries.append(
            {
                "user_id": uid,
                "rank": rank_num,
                "name": plain_name,
                "level": lvl_val,
                "stat_line": _format_lb_stat_line(category, xp_val, doc),
            }
        )

    return True, {
        "title": title,
        "total_users": total_users,
        "page": page,
        "max_page": max_page,
        "body": "\n".join(lines),
        "entries": entries,
    }


async def _render_lb_attachment(
    guild: discord.Guild,
    category: str,
    page: int,
    entries: list[dict],
    seq: int,
    bot: discord.Client | None = None,
) -> tuple[discord.File | None, str | None]:
    """Render the dark leaderboard PNG and return (discord.File, filename) or (None, None)."""
    if not entries:
        return None, None
    try:
        from bot_functions.leaderboard_card import generate_leaderboard_png

        png_bytes = await generate_leaderboard_png(guild, entries, bot=bot)
        if not png_bytes:
            return None, None
        filename = f"leaderboard_{guild.id}_{category}_p{page}_{seq}.png"
        return discord.File(io.BytesIO(png_bytes), filename=filename), filename
    except Exception:
        return None, None


class LeaderboardView(OwnedLayoutView):
    """Interactive Components V2 leaderboard with dark PNG rendering and accessible text fallback."""

    def __init__(
        self,
        guild: discord.Guild,
        category: str,
        per_page: int,
        page_data: dict,
        owner_id: int | None = None,
        bot: discord.Client | None = None,
        image_filename: str | None = None,
        text_mode: bool = False,
    ):
        super().__init__(owner_id=owner_id, timeout=180)
        self.guild = guild
        self.category = category
        self.per_page = per_page
        self.page_data = page_data
        self.bot = bot
        self.image_filename = image_filename
        self.text_mode = text_mode
        self._render_seq = 0
        self._render()

    def _render(self) -> None:
        self.clear_items()
        data = self.page_data
        page = data["page"]
        max_page = data["max_page"]
        total_users = data["total_users"]

        container = discord.ui.Container(accent_color=ACCENT_GOLD)
        # 1. Native heading
        container.add_item(discord.ui.TextDisplay(f"### {data['title']}"))

        # 2. Native Chat & Voice mode buttons (blurple primary for selected, secondary for other)
        if get_display_mode() == "chat_voice":
            chat_tab = discord.ui.Button(
                label="Chat",
                emoji="💬",
                style=discord.ButtonStyle.primary if self.category == "chat" else discord.ButtonStyle.secondary,
            )
            voice_tab = discord.ui.Button(
                label="Voice",
                emoji="🎙️",
                style=discord.ButtonStyle.primary if self.category == "voice" else discord.ButtonStyle.secondary,
            )

            async def _switch_cat(interaction: discord.Interaction, target_cat: str) -> None:
                if target_cat == self.category:
                    await interaction.response.defer()
                    return
                await interaction.response.defer()
                await self._update_view(interaction, target_cat, 1, self.text_mode)

            async def on_chat_tab(interaction: discord.Interaction) -> None:
                await _switch_cat(interaction, "chat")

            async def on_voice_tab(interaction: discord.Interaction) -> None:
                await _switch_cat(interaction, "voice")

            chat_tab.callback = on_chat_tab
            voice_tab.callback = on_voice_tab
            container.add_item(discord.ui.ActionRow(chat_tab, voice_tab))

        # 3. Single dynamically rendered image (or accessible text fallback / empty state)
        if total_users == 0:
            container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
            container.add_item(discord.ui.TextDisplay(data["body"]))
        elif not self.text_mode and self.image_filename:
            container.add_item(
                discord.ui.MediaGallery(
                    discord.MediaGalleryItem(media=f"attachment://{self.image_filename}")
                )
            )
        else:
            container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
            container.add_item(discord.ui.TextDisplay(data["body"]))

        # 4. Footer page indicator ("Page 1 of 1" etc.)
        container.add_item(discord.ui.TextDisplay(f"-# Page {page} of {max_page}"))

        # 5. Navigation controls (Previous / Next hidden on single page)
        nav_items: list[discord.ui.Button] = []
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
                await self._update_view(interaction, self.category, self.page_data["page"] - 1, self.text_mode)

            async def on_next(interaction: discord.Interaction) -> None:
                await interaction.response.defer()
                await self._update_view(interaction, self.category, self.page_data["page"] + 1, self.text_mode)

            prev_btn.callback = on_prev
            next_btn.callback = on_next
            nav_items.extend([prev_btn, next_btn])

        if nav_items:
            container.add_item(discord.ui.ActionRow(*nav_items))

        self.add_item(container)

    async def _update_view(
        self,
        interaction: discord.Interaction,
        target_cat: str,
        target_page: int,
        target_text_mode: bool,
    ) -> None:
        self._render_seq += 1
        my_seq = self._render_seq

        ok, result = await _fetch_leaderboard_page(
            self.guild, target_cat, target_page, self.per_page, bot=self.bot
        )
        if my_seq != self._render_seq:
            return  # Newer click superseded this request
        if not ok:
            await interaction.followup.send(
                view=v2_card(f"❌ {result}", accent=discord.Color.red()),
                ephemeral=True,
            )
            return

        new_file: discord.File | None = None
        new_filename: str | None = None
        if not target_text_mode and result["total_users"] > 0:
            new_file, new_filename = await _render_lb_attachment(
                self.guild, target_cat, result["page"], result["entries"], my_seq, bot=self.bot
            )
            if my_seq != self._render_seq:
                if new_file is not None:
                    new_file.close()
                return  # Discard stale rendered attachment immediately

        if not target_text_mode and result["total_users"] > 0 and new_filename is None:
            print(f"[XP] Leaderboard image render failed for {target_cat} page {result['page']}, showing text fallback.")

        self.category = target_cat
        self.page_data = result
        self.text_mode = target_text_mode
        self.image_filename = new_filename
        self._render()

        try:
            attachments = [new_file] if new_file is not None else []
            await interaction.edit_original_response(
                view=self,
                attachments=attachments,
                allowed_mentions=discord.AllowedMentions.none(),
            )
        finally:
            if new_file is not None:
                new_file.close()

    async def on_timeout(self) -> None:
        await super().on_timeout()
        if isinstance(self.page_data, dict):
            self.page_data.pop("entries", None)


async def build_leaderboard_view(
    guild: discord.Guild,
    category: str = "auto",
    page: int | None = 1,
    per_page: int = 10,
    owner_id: int | None = None,
    bot: discord.Client | None = None,
    style: str = "image",
) -> tuple[bool, discord.ui.LayoutView | str, discord.File | None]:
    """Build paged Components V2 /leaderboard view and optional PNG attachment."""
    display_mode = get_display_mode()
    if category in ("auto", "total"):
        effective_category = "total" if display_mode == "overall" else "chat"
    else:
        effective_category = category

    want_text = str(style or "image").strip().lower() == "text"
    target_page = 1 if page is None else page
    ok, result = await _fetch_leaderboard_page(guild, effective_category, target_page, per_page, bot=bot)
    if not ok:
        return False, result, None
    if result["total_users"] == 0 and display_mode != "chat_voice":
        return True, v2_card(result["body"], title=f"### {result['title']}", accent=ACCENT_GOLD), None

    lb_file: discord.File | None = None
    lb_filename: str | None = None
    if not want_text and result["total_users"] > 0:
        lb_file, lb_filename = await _render_lb_attachment(
            guild, effective_category, result["page"], result["entries"], 0, bot=bot
        )

    view = LeaderboardView(
        guild,
        effective_category,
        per_page,
        result,
        owner_id=owner_id,
        bot=bot,
        image_filename=lb_filename,
        text_mode=want_text or (result["total_users"] > 0 and lb_filename is None),
    )
    return True, view, lb_file


# ==============================================================================
# ADMIN XP & CONFIG COMMAND HELPERS
# ==============================================================================

async def admin_modify_xp(member: discord.Member, category: str, delta: int) -> tuple[bool, str]:
    """Give or remove Chat or Voice XP for a member and sync their reward roles."""
    col = _col()
    if col is None:
        return False, "MongoDB is not connected."
    if abs(int(delta)) > MAX_ADMIN_XP_ADJUST:
        return False, f"XP adjustment cannot exceed {MAX_ADMIN_XP_ADJUST:,} at once."

    if category == "chat":
        updated = await _apply_xp_delta(member.id, chat_delta=delta, member=member)
    else:
        updated = await _apply_xp_delta(member.id, voice_delta=delta, member=member)

    if not updated:
        return False, "Could not update user XP."

    action = "Added" if delta >= 0 else "Removed"
    return (
        True,
        f"{action} **{abs(delta):,} {category.title()} XP** for {member.mention}.\n"
        f"Now: **Chat** Level {updated['chat_level']} ({updated['chat_xp']:,} XP) | "
        f"**Voice** Level {updated['voice_level']} ({updated['voice_xp']:,} XP) | "
        f"**Total** Level {updated['total_level']} ({updated['total_xp']:,} XP)",
    )


async def admin_reset_xp(member: discord.Member, category: str) -> tuple[bool, str]:
    col = _col()
    if col is None:
        return False, "MongoDB is not connected."

    doc_id = _user_doc_id(member.id)
    if category == "all":
        async with _xp_locks[member.id]:
            await col.delete_one({"_id": doc_id})
            _voice_pending.pop(member.id, None)
        await sync_member_rewards(member)
        return True, f"Reset **all** Chat & Voice XP stats for {member.mention}."

    need_sync = False
    async with _xp_locks[member.id]:
        existing = await col.find_one({"_id": doc_id})
        if not existing:
            return True, f"{member.mention} has no saved XP to reset."

        if category == "chat":
            _, need_sync = await _apply_xp_delta_unlocked(
                member.id,
                chat_delta=-int(existing.get("chat_xp", 0)),
                msg_delta=-int(existing.get("total_messages", 0)),
                existing=existing,
            )
        else:
            _voice_pending.pop(member.id, None)
            _, need_sync = await _apply_xp_delta_unlocked(
                member.id,
                voice_delta=-int(existing.get("voice_xp", 0)),
                voice_ms_delta=-int(existing.get("voice_ms", 0)),
                voice_progress_ms=0,
                existing=existing,
            )

    if need_sync:
        await sync_member_rewards(member)
    return True, f"Reset **{category.title()} XP** for {member.mention}."


async def update_xp_rates(
    chat_enabled: bool | None = None,
    chat_min: int | None = None,
    chat_max: int | None = None,
    chat_cooldown: int | None = None,
    chat_min_length: int | None = None,
    duplicate_guard: bool | None = None,
    voice_enabled: bool | None = None,
    voice_xp: int | None = None,
    voice_interval: int | None = None,
) -> tuple[bool, str]:
    col = _col()
    if col is None:
        return False, "MongoDB is not connected."

    cfg = copy.deepcopy(_config_cache)
    chat = cfg.setdefault("chat", copy.deepcopy(DEFAULT_CONFIG["chat"]))
    voice = cfg.setdefault("voice", copy.deepcopy(DEFAULT_CONFIG["voice"]))

    if chat_enabled is not None:
        chat["enabled"] = chat_enabled
    if chat_min is not None:
        chat["min_xp"] = max(1, chat_min)
    if chat_max is not None:
        chat["max_xp"] = max(chat["min_xp"], chat_max)
    if chat["max_xp"] < chat["min_xp"]:
        chat["max_xp"] = chat["min_xp"]
    if chat_cooldown is not None:
        chat["cooldown_sec"] = max(0, chat_cooldown)
    if chat_min_length is not None:
        chat["min_length"] = max(0, chat_min_length)
    if duplicate_guard is not None:
        chat["duplicate_guard"] = duplicate_guard

    if voice_enabled is not None:
        voice["enabled"] = voice_enabled
    if voice_xp is not None:
        voice["xp_per_interval"] = max(1, voice_xp)
    if voice_interval is not None:
        voice["interval_sec"] = max(0, min(60, voice_interval))

    await col.replace_one({"_id": "config"}, cfg, upsert=True)
    await reload_leveling_cache()
    return True, "Updated leveling rates in MongoDB. Use `/xp config` to review."


async def update_xp_curve(
    category: str,
    curve_type: str,
    param_a: float | None = None,
    param_b: float | None = None,
    param_c: float | None = None,
    formula: str | None = None,
    max_level: int | None = None,
) -> tuple[bool, str]:
    col = _col()
    if col is None:
        return False, "MongoDB is not connected."

    if curve_type == "custom" and not formula:
        return False, "Provide a `formula` when using `custom` (e.g. `5 * level^2 + 50 * level + 100`)."

    curves = copy.deepcopy(_curves_cache)
    targets = ["total", "chat", "voice"] if category == "all" else [category]

    for key in targets:
        old = curves.get(key, {})
        ml = max(1, min(1000, int(max_level if max_level is not None else (old.get("max_level") or 100))))
        if curve_type == "linear":
            candidate = {
                "type": "linear",
                "base": float(param_a if param_a is not None else 100),
                "step": float(param_b if param_b is not None else 50),
                "max_level": ml,
            }
        elif curve_type == "exponential":
            rate = float(param_b if param_b is not None else 1.25)
            candidate = {
                "type": "exponential",
                "base": float(param_a if param_a is not None else 100),
                "rate": rate,
                "max_level": ml,
            }
        elif curve_type == "custom":
            candidate = {"type": "custom", "formula": formula.strip(), "max_level": ml}
        else:  # polynomial
            candidate = {
                "type": "polynomial",
                "a": float(param_a if param_a is not None else 5),
                "b": float(param_b if param_b is not None else 50),
                "c": float(param_c if param_c is not None else 100),
                "max_level": ml,
            }
        ok, err = validate_curve(candidate)
        if not ok:
            return False, err
        curves[key] = candidate

    await col.replace_one({"_id": "curves"}, curves, upsert=True)
    await reload_leveling_cache()
    recalced = await recalculate_all_levels()
    return True, f"Updated **{category}** curve to **{curve_type}** and recalculated levels for **{recalced}** member(s)."


async def update_xp_exclusion(
    target: str,
    action: str,
    channel_id: int | None = None,
    role_id: int | None = None,
) -> tuple[bool, str]:
    col = _col()
    if col is None:
        return False, "MongoDB is not connected."
    if channel_id is None and role_id is None:
        return False, "Pick either a `channel` or a `role` to exclude/unexclude."

    cfg = copy.deepcopy(_config_cache)
    sections = ["chat", "voice"] if target == "both" else [target]

    for sec in sections:
        if channel_id is not None:
            lst = cfg[sec].setdefault("excluded_channels", [])
            if action == "add" and channel_id not in lst:
                lst.append(channel_id)
            elif action == "remove" and channel_id in lst:
                lst.remove(channel_id)
        if role_id is not None:
            lst = cfg[sec].setdefault("excluded_roles", [])
            if action == "add" and role_id not in lst:
                lst.append(role_id)
            elif action == "remove" and role_id in lst:
                lst.remove(role_id)

    await col.replace_one({"_id": "config"}, cfg, upsert=True)
    await reload_leveling_cache()

    what = f"<#{channel_id}>" if channel_id else f"<@&{role_id}>"
    verb = "Added" if action == "add" else "Removed"
    return True, f"{verb} {what} for **{target}** XP exclusions."


async def update_role_multiplier(
    action: str,
    role_id: int | None = None,
    chat_mult: float | None = None,
    voice_mult: float | None = None,
    stacking: str | None = None,
) -> tuple[bool, str]:
    col = _col()
    if col is None:
        return False, "MongoDB is not connected."

    mul = copy.deepcopy(_multipliers_cache)
    if stacking is not None:
        mul["role_stacking"] = stacking

    roles = mul.setdefault("roles", {})
    msg_parts = []

    if role_id is not None:
        key = str(role_id)
        if action == "remove":
            roles.pop(key, None)
            msg_parts.append(f"Removed multiplier for <@&{role_id}>.")
        else:
            c_val = max(0.0, min(MAX_MULTIPLIER, float(chat_mult if chat_mult is not None else 1.0)))
            v_val = max(0.0, min(MAX_MULTIPLIER, float(voice_mult if voice_mult is not None else 1.0)))
            roles[key] = {"chat": c_val, "voice": v_val, "enabled": True}
            msg_parts.append(f"Set <@&{role_id}> multiplier to **Chat {c_val:g}x** / **Voice {v_val:g}x**.")

    if stacking is not None:
        msg_parts.append(f"Role stacking policy set to **{stacking}**.")

    if not msg_parts:
        return False, "Provide a `role` or a `stacking` policy to update."

    await col.replace_one({"_id": "multipliers"}, mul, upsert=True)
    await reload_leveling_cache()
    return True, " ".join(msg_parts)


async def update_event_multiplier(
    action: str,
    name: str | None = None,
    multiplier: float | None = None,
    categories: str = "both",
    start: str | None = None,
    end: str | None = None,
    recurrence: str = "none",
    stacking: str | None = None,
) -> tuple[bool, str]:
    col = _col()
    if col is None:
        return False, "MongoDB is not connected."

    mul = copy.deepcopy(_multipliers_cache)
    events = mul.setdefault("events", [])

    if stacking is not None:
        mul["event_stacking"] = stacking

    if action == "remove":
        if not name:
            return False, "Provide the event `name` to remove."
        before = len(events)
        mul["events"] = [e for e in events if e.get("name", "").lower() != name.strip().lower()]
        if len(mul["events"]) == before:
            return False, f"No event named `{name}` was found."
        await col.replace_one({"_id": "multipliers"}, mul, upsert=True)
        await reload_leveling_cache()
        return True, f"Removed XP event **{name}**."

    if action == "add":
        if not name or multiplier is None or not start or not end:
            return False, "Adding an event requires `name`, `multiplier`, `start`, and `end` (IST: `YYYY-MM-DD HH:MM`)."
        s_dt = _parse_ist_dt(start)
        e_dt = _parse_ist_dt(end)
        if not s_dt or not e_dt or e_dt <= s_dt:
            return False, "Invalid dates. Use `YYYY-MM-DD HH:MM` in IST, and make sure `end` is after `start`."

        cats = ["chat", "voice"] if categories == "both" else [categories]
        new_ev = {
            "name": name.strip(),
            "multiplier": max(0.1, min(MAX_MULTIPLIER, float(multiplier))),
            "categories": cats,
            "start": s_dt.strftime("%Y-%m-%d %H:%M"),
            "end": e_dt.strftime("%Y-%m-%d %H:%M"),
            "recurrence": recurrence,
            "days": [s_dt.weekday()] if recurrence == "weekly" else [],
            "enabled": True,
        }
        # Replace existing event with same name if present
        mul["events"] = [e for e in events if e.get("name", "").lower() != new_ev["name"].lower()]
        mul["events"].append(new_ev)
        await col.replace_one({"_id": "multipliers"}, mul, upsert=True)
        await reload_leveling_cache()
        return True, f"Saved event **{new_ev['name']}** (**{new_ev['multiplier']:g}x** on {', '.join(cats)}, `{new_ev['start']}` → `{new_ev['end']}` IST, recurrence: `{recurrence}`)."

    if stacking is not None:
        await col.replace_one({"_id": "multipliers"}, mul, upsert=True)
        await reload_leveling_cache()
        return True, f"Event stacking policy set to **{stacking}**."

    return False, "Nothing to update."


def _describe_curve(c: dict) -> str:
    t = c.get("type", "polynomial")
    ml = c.get("max_level")
    cap_str = f", max {ml}" if ml else ""
    if t == "linear":
        return f"Linear (`{c.get('base', 100):g} + {c.get('step', 50):g}·L`{cap_str})"
    if t == "exponential":
        return f"Exponential (`{c.get('base', 100):g} × {c.get('rate', 1.25):g}^L`{cap_str})"
    if t == "custom":
        return f"Custom (`{c.get('formula', '')}`{cap_str})"
    return f"Polynomial (`{c.get('a', 5):g}L² + {c.get('b', 50):g}L + {c.get('c', 100):g}`{cap_str})"


# ==============================================================================
# LEVEL ROLE REWARDS ENGINE (STACKABLE / PROGRESSIVE)
# ==============================================================================

def _is_role_manageable(guild: discord.Guild, role: discord.Role | None) -> tuple[bool, str | None]:
    if role is None:
        return False, "Role no longer exists."
    if role.is_default():
        return False, "Cannot assign the @everyone role."
    if role.managed:
        return False, f"{role.mention} is managed by an integration/booster and cannot be assigned."
    me = guild.me
    if not me or not me.guild_permissions.manage_roles:
        return False, "Bot is missing the `Manage Roles` permission."
    if role >= me.top_role:
        return False, f"{role.mention} is higher than or equal to my highest role ({me.top_role.mention})."
    return True, None


def _compute_reward_plan(guild: discord.Guild, member: discord.Member, levels: dict) -> tuple[list[discord.Role], list[discord.Role]]:
    """Return (roles_to_add, roles_to_remove) touching ONLY configured reward roles."""
    rew = _rewards_cache
    if not rew.get("enabled", True):
        return [], []

    entries = rew.get("roles", [])
    if not entries:
        return [], []

    mode = rew.get("mode", "stackable")
    managed_ids: set[int] = set()
    desired_ids: set[int] = set()

    for cat in ("total", "chat", "voice"):
        cat_level = int(levels.get(f"{cat}_level", 0))
        cat_entries = [e for e in entries if e.get("category") == cat]
        for e in cat_entries:
            managed_ids.add(int(e["role_id"]))

        earned = [e for e in cat_entries if cat_level >= int(e["level"])]
        if not earned:
            continue
        if mode == "progressive":
            best_level = max(int(e["level"]) for e in earned)
            for e in earned:
                if int(e["level"]) == best_level:
                    desired_ids.add(int(e["role_id"]))
        else:  # stackable
            for e in earned:
                desired_ids.add(int(e["role_id"]))

    current_ids = {r.id for r in member.roles}
    to_add: list[discord.Role] = []
    to_remove: list[discord.Role] = []

    for rid in desired_ids - current_ids:
        role = guild.get_role(rid)
        ok, _ = _is_role_manageable(guild, role)
        if ok and role is not None and not is_privileged_role(role):
            to_add.append(role)

    for rid in (managed_ids - desired_ids) & current_ids:
        role = guild.get_role(rid)
        ok, _ = _is_role_manageable(guild, role)
        if ok and role is not None:
            to_remove.append(role)

    return to_add, to_remove


async def _sync_member_rewards_detailed(
    member: discord.Member,
    user_doc: dict | None = None,
) -> tuple[list[int], list[int], list[str]]:
    """Sync level reward roles for a single member. Returns (added_ids, removed_ids, errors)."""
    if member.bot or not member.guild:
        return [], [], []

    if user_doc is None:
        col = _col()
        if col is None:
            return [], [], []
        user_doc = await col.find_one({"_id": _user_doc_id(member.id)}) or {}

    to_add, to_remove = _compute_reward_plan(member.guild, member, user_doc)
    added_ids: list[int] = []
    removed_ids: list[int] = []
    errors: list[str] = []

    if to_add:
        try:
            await member.add_roles(*to_add, reason="KAC Chan Level Role Reward")
            added_ids = [r.id for r in to_add]
        except Exception as e:
            print(f"[XP] Failed adding reward roles for {member} ({member.id}): {e}")
            errors.append(f"add {member.id}: {e}")
    if to_remove:
        try:
            await member.remove_roles(*to_remove, reason="KAC Chan Level Role Reward Sync")
            removed_ids = [r.id for r in to_remove]
        except Exception as e:
            print(f"[XP] Failed removing reward roles for {member} ({member.id}): {e}")
            errors.append(f"remove {member.id}: {e}")

    return added_ids, removed_ids, errors


async def sync_member_rewards(member: discord.Member, user_doc: dict | None = None) -> tuple[list[int], list[int]]:
    """Sync level reward roles for a single member. Returns (added_ids, removed_ids)."""
    added_ids, removed_ids, _ = await _sync_member_rewards_detailed(member, user_doc)
    return added_ids, removed_ids


async def update_level_reward(
    guild: discord.Guild,
    action: str,
    category: str | None = None,
    level: int | None = None,
    role: discord.Role | None = None,
    mode: str | None = None,
    enabled: bool | None = None,
) -> tuple[bool, str]:
    """Add/remove a milestone reward role or change reward mode/enabled status."""
    col = _col()
    if col is None:
        return False, "MongoDB is not connected."

    rew = copy.deepcopy(_rewards_cache)
    roles_list = rew.setdefault("roles", [])
    parts = []

    if mode is not None:
        rew["mode"] = mode
        parts.append(f"Reward mode set to **{mode}**.")
    if enabled is not None:
        rew["enabled"] = enabled
        parts.append(f"Level role rewards **{'enabled' if enabled else 'disabled'}**.")

    if action == "add":
        if not category or level is None or role is None:
            return False, "To add a reward, provide `category`, `level`, and `role`."
        if level < 1:
            return False, "Milestone `level` must be at least 1."
        if is_privileged_role(role):
            return False, f"Cannot use {role.mention} as a level reward because it has privileged or moderation permissions."
        ok, err = _is_role_manageable(guild, role)
        if not ok:
            return False, err

        roles_list = [
            e for e in roles_list
            if not (e.get("category") == category and (int(e.get("role_id", 0)) == role.id or int(e.get("level", 0)) == level))
        ]
        roles_list.append({"category": category, "level": int(level), "role_id": role.id})
        roles_list.sort(key=lambda e: (e["category"], int(e["level"])))
        rew["roles"] = roles_list
        parts.append(f"Added {role.mention} for **{category.title()} Level {level}**.")

    elif action == "remove":
        if role is None and (not category or level is None):
            return False, "To remove a reward, provide a `role` (or `category` + `level`)."
        before = len(roles_list)
        if role is not None:
            roles_list = [
                e for e in roles_list
                if not (int(e.get("role_id", 0)) == role.id and (category is None or e.get("category") == category))
            ]
        else:
            roles_list = [
                e for e in roles_list
                if not (e.get("category") == category and int(e.get("level", 0)) == int(level))
            ]
        if len(roles_list) == before:
            return False, "No matching level reward was found."
        rew["roles"] = roles_list
        parts.append("Removed matching level reward(s).")

    if not parts:
        return False, "Nothing to update."

    await col.replace_one({"_id": "rewards"}, rew, upsert=True)
    await reload_leveling_cache()
    return True, " ".join(parts) + "\nRun `/xp reward sync` to apply changes to existing members."


async def sync_all_rewards(guild: discord.Guild) -> tuple[bool, str]:
    """Bulk-sync configured level reward roles across all current server members."""
    col = _col()
    if col is None:
        return False, "MongoDB is not connected."

    await reload_leveling_cache()
    rew = _rewards_cache
    if not rew.get("enabled", True):
        return False, "Level role rewards are currently disabled."
    if not rew.get("roles"):
        return False, "No level reward roles are configured yet."

    warnings = []
    for entry in rew["roles"]:
        r = guild.get_role(int(entry["role_id"]))
        ok, err = _is_role_manageable(guild, r)
        if not ok:
            warnings.append(f"• {entry['category'].title()} Level {entry['level']} (<@&{entry['role_id']}>): {err}")

    await ensure_guild_members_loaded(guild)

    docs_by_uid: dict[int, dict] = {}
    async for doc in col.find({"type": "member"}):
        docs_by_uid[int(doc["user_id"])] = doc

    updated_members = 0
    failed_members = 0
    total_added = 0
    total_removed = 0
    non_bot_count = 0

    for member in guild.members:
        if member.bot:
            continue
        non_bot_count += 1
        user_doc = docs_by_uid.get(member.id, {"total_level": 0, "chat_level": 0, "voice_level": 0})
        added, removed, errs = await _sync_member_rewards_detailed(member, user_doc)
        if errs:
            failed_members += 1
        if added or removed:
            updated_members += 1
            total_added += len(added)
            total_removed += len(removed)

    checked_word = "member" if non_bot_count == 1 else "members"
    if failed_members > 0:
        failed_word = "member" if failed_members == 1 else "members"
        if updated_members == 0:
            summary = (
                f"Checked **{non_bot_count:,}** {checked_word} — "
                f"failed to update reward roles for **{failed_members:,}** {failed_word} "
                f"(check bot permissions and role hierarchy)."
            )
        else:
            updated_word = "member" if updated_members == 1 else "members"
            summary = (
                f"Synced level reward roles across **{non_bot_count:,}** {checked_word} — "
                f"updated **{updated_members:,}** {updated_word} (+{total_added:,} added, -{total_removed:,} removed), "
                f"but failed for **{failed_members:,}** {failed_word}."
            )
    elif updated_members == 0:
        summary = f"Checked **{non_bot_count:,}** {checked_word} — all level reward roles are already up to date."
    else:
        updated_word = "member" if updated_members == 1 else "members"
        summary = (
            f"Synced level reward roles across **{non_bot_count:,}** {checked_word} — "
            f"updated **{updated_members:,}** {updated_word} (+{total_added:,} added, -{total_removed:,} removed)."
        )
    if warnings:
        summary += "\n\n⚠️ **Skipped unmanageable role(s):**\n" + "\n".join(warnings[:10])
    return failed_members == 0, summary


def _display_mode_label(mode: str) -> str:
    return "Overall XP" if mode == "overall" else "Chat & Voice XP"


def _voice_interval_label(sec: int) -> str:
    if sec <= 0:
        return f"0s (every {VOICE_TICK_SECONDS}s tick)"
    return f"{sec}s"


def _xp_rate_options(selected_val: int) -> list[discord.SelectOption]:
    values = list(range(5, 101, 5))
    if selected_val not in values:
        values.append(selected_val)
        values.sort()
    return [
        discord.SelectOption(label=f"{v} XP", value=str(v), default=(v == selected_val))
        for v in values[:25]
    ]


def _cooldown_options(selected_val: int) -> list[discord.SelectOption]:
    values = list(range(10, 61, 5))
    if selected_val not in values:
        values.append(selected_val)
        values.sort()
    return [
        discord.SelectOption(label=f"{v} seconds", value=str(v), default=(v == selected_val))
        for v in values[:25]
    ]


def _min_length_options(selected_val: int) -> list[discord.SelectOption]:
    values = list(range(0, 11))
    if selected_val not in values:
        values.append(selected_val)
        values.sort()
    return [
        discord.SelectOption(
            label="0 characters (no minimum)" if v == 0 else f"{v} character{'s' if v != 1 else ''}",
            value=str(v),
            default=(v == selected_val),
        )
        for v in values[:25]
    ]


def _voice_interval_options(selected_val: int) -> list[discord.SelectOption]:
    values = [0, 10, 15, 20, 25, 30, 35, 40, 45, 50, 55, 60]
    if selected_val not in values:
        values.append(selected_val)
        values.sort()
    return [
        discord.SelectOption(
            label=_voice_interval_label(v),
            value=str(v),
            default=(v == selected_val),
        )
        for v in values[:25]
    ]


class RetentionDaysModal(discord.ui.Modal, title="Set Data Retention (Days)"):
    days_input = discord.ui.TextInput(
        label=f"Days to keep left members ({MIN_RETENTION_DAYS}–{MAX_RETENTION_DAYS})",
        placeholder=f"Default: {DEFAULT_RETENTION_DAYS} (max 5 years = {MAX_RETENTION_DAYS})",
        required=True,
        max_length=5,
    )

    def __init__(self, parent_view: "XpConfigView"):
        super().__init__()
        self.parent_view = parent_view
        cur = parent_view.draft.get("retention_days", DEFAULT_RETENTION_DAYS)
        self.days_input.default = str(int(cur))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = (self.days_input.value or "").strip().replace(",", "")
        if not raw.isdigit():
            await interaction.response.send_message(
                view=v2_card("❌ Please enter a valid whole number of days.", accent=discord.Color.red()),
                ephemeral=True,
            )
            return
        val = int(raw)
        if val < MIN_RETENTION_DAYS or val > MAX_RETENTION_DAYS:
            await interaction.response.send_message(
                view=v2_card(
                    f"❌ Retention must be between **{MIN_RETENTION_DAYS}** and **{MAX_RETENTION_DAYS:,}** days (5 years).",
                    accent=discord.Color.red(),
                ),
                ephemeral=True,
            )
            return
        self.parent_view.draft["retention_days"] = val
        self.parent_view.dirty = True
        self.parent_view._render()
        await interaction.response.edit_message(view=self.parent_view)


class XpConfigView(OwnedLayoutView):
    """Interactive Components V2 /xp config panel with Overview, Chat XP, and Voice XP tabs."""

    def __init__(
        self,
        guild: discord.Guild | None,
        config_doc: dict,
        multipliers_doc: dict,
        rewards_doc: dict,
        now_ist: datetime,
        owner_id: int | None = None,
    ):
        super().__init__(owner_id=owner_id, timeout=300)
        self.guild = guild
        self.draft = copy.deepcopy(config_doc)
        self.draft.setdefault("display_mode", "chat_voice")
        self.draft.setdefault("chat", copy.deepcopy(DEFAULT_CONFIG["chat"]))
        self.draft.setdefault("voice", copy.deepcopy(DEFAULT_CONFIG["voice"]))
        self._initial_draft = copy.deepcopy(self.draft)
        self.mul = multipliers_doc
        self.rew = rewards_doc
        self.now_ist = now_ist
        self.tab = "overview"
        self.dirty = False
        self._render()

    def _add_nav_row(self, container: discord.ui.Container) -> None:
        overview_btn = discord.ui.Button(
            label="Overview",
            style=discord.ButtonStyle.primary if self.tab == "overview" else discord.ButtonStyle.secondary,
        )
        chat_btn = discord.ui.Button(
            label="💬 Chat XP",
            style=discord.ButtonStyle.primary if self.tab == "chat" else discord.ButtonStyle.secondary,
        )
        voice_btn = discord.ui.Button(
            label="🎙️ Voice XP",
            style=discord.ButtonStyle.primary if self.tab == "voice" else discord.ButtonStyle.secondary,
        )

        async def _switch(interaction: discord.Interaction, target: str) -> None:
            if self._locked:
                await interaction.response.defer()
                return
            self.tab = target
            self._render()
            await interaction.response.edit_message(view=self)

        async def on_overview(interaction: discord.Interaction) -> None:
            await _switch(interaction, "overview")

        async def on_chat(interaction: discord.Interaction) -> None:
            await _switch(interaction, "chat")

        async def on_voice(interaction: discord.Interaction) -> None:
            await _switch(interaction, "voice")

        overview_btn.callback = on_overview
        chat_btn.callback = on_chat
        voice_btn.callback = on_voice
        container.add_item(discord.ui.ActionRow(overview_btn, chat_btn, voice_btn))

    def _add_footer_actions(self, container: discord.ui.Container) -> None:
        exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger)
        save_btn = discord.ui.Button(label="Confirm & Save", style=discord.ButtonStyle.success)

        async def on_exit(interaction: discord.Interaction) -> None:
            self.stop()
            await interaction.response.edit_message(
                view=v2_card("✖️ Closed leveling config without saving changes.", accent=discord.Color.light_grey())
            )

        async def on_save(interaction: discord.Interaction) -> None:
            if self._locked:
                await interaction.response.defer()
                return
            self._locked = True
            try:
                col = _col()
                if col is None:
                    await interaction.response.send_message(
                        view=v2_card("❌ MongoDB is not connected.", accent=discord.Color.red()),
                        ephemeral=True,
                    )
                    return
                old_mode = get_display_mode()
                patch: dict[str, object] = {}
                for top_k in ("display_mode", "retention_days"):
                    if self.draft.get(top_k) != self._initial_draft.get(top_k):
                        patch[top_k] = self.draft.get(top_k)
                for section in ("chat", "voice"):
                    cur_sec = self.draft.get(section) or {}
                    init_sec = self._initial_draft.get(section) or {}
                    for sub_k, sub_v in cur_sec.items():
                        if sub_v != init_sec.get(sub_k):
                            patch[f"{section}.{sub_k}"] = sub_v
                if patch:
                    await col.update_one({"_id": "config"}, {"$set": patch}, upsert=True)
                await reload_leveling_cache()
                new_mode = get_display_mode()
                synced_note = ""
                if new_mode != old_mode and _on_display_mode_changed is not None:
                    try:
                        await _on_display_mode_changed(interaction.guild)
                        synced_note = "\n🔄 Synced `/level`, `/leaderboard`, and `/rank` options for this server."
                    except Exception as e:
                        print(f"[LEVELING] Failed to re-sync commands after display_mode change: {e}")
                self.stop()
                chat = self.draft["chat"]
                voice = self.draft["voice"]
                mode_lbl = _display_mode_label(new_mode)
                ret_days = int(self.draft.get("retention_days", DEFAULT_RETENTION_DAYS))
                summary = (
                    f"✅ **Saved leveling configuration!**\n"
                    f"Display Mode: **{mode_lbl}** • Data Retention: **{ret_days:,} days**\n"
                    f"Chat XP: **{chat['min_xp']} XP per message** • Cooldown: **{chat['cooldown_sec']}s** • "
                    f"Minimum Length: **{chat['min_length']}** • Duplicate Guard: **{'ON' if chat.get('duplicate_guard', True) else 'OFF'}**\n"
                    f"Voice XP: **{voice['xp_per_interval']} XP** per **{_voice_interval_label(int(voice.get('interval_sec', 60)))}**"
                    f"{synced_note}"
                )
                await interaction.response.edit_message(
                    view=v2_card(summary, title=f"### {EMOJI_CONFIG} Leveling Configuration Saved", accent=discord.Color.green())
                )
            finally:
                self._locked = False

        exit_btn.callback = on_exit
        save_btn.callback = on_save
        container.add_item(discord.ui.ActionRow(exit_btn, save_btn))

    def _render(self) -> None:
        self.clear_items()
        chat = self.draft["chat"]
        voice = self.draft["voice"]
        mode = self.draft.get("display_mode", "chat_voice")
        ret_days = max(MIN_RETENTION_DAYS, min(MAX_RETENTION_DAYS, int(self.draft.get("retention_days", DEFAULT_RETENTION_DAYS))))

        container = discord.ui.Container(accent_color=ACCENT_TEAL)
        dirty_tag = " • *Unsaved changes*" if self.dirty else ""
        container.add_item(discord.ui.TextDisplay(f"### {EMOJI_CONFIG} Leveling Configuration{dirty_tag}"))
        self._add_nav_row(container)
        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

        if self.tab == "overview":
            chat_excl_ch = ", ".join(f"<#{cid}>" for cid in chat.get("excluded_channels", [])) or "None"
            chat_excl_rl = ", ".join(f"<@&{rid}>" for rid in chat.get("excluded_roles", [])) or "None"
            voice_excl_ch = ", ".join(f"<#{cid}>" for cid in voice.get("excluded_channels", [])) or "None"
            voice_excl_rl = ", ".join(f"<@&{rid}>" for rid in voice.get("excluded_roles", [])) or "None"

            container.add_item(
                discord.ui.TextDisplay(
                    f"**Display Mode:** **{_display_mode_label(mode)}**\n"
                    f"-# Controls what `/level`, `/leaderboard`, and `/rank` show to members.\n"
                    f"**Data Retention:** **{ret_days:,} days** *(min {MIN_RETENTION_DAYS}, max {MAX_RETENTION_DAYS:,})*\n"
                    f"-# How long XP data is kept after a member leaves the server.\n\n"
                    f"**💬 Chat XP ({'ON' if chat.get('enabled', True) else 'OFF'})**\n"
                    f"XP/msg: **{chat['min_xp']}** • Cooldown: **{chat['cooldown_sec']}s** • "
                    f"Minimum length: **{chat['min_length']}** • Duplicate guard: **{'ON' if chat.get('duplicate_guard', True) else 'OFF'}**\n"
                    f"Excluded channels: {chat_excl_ch}\n"
                    f"Excluded roles: {chat_excl_rl}\n\n"
                    f"**🎙️ Voice XP ({'ON' if voice.get('enabled', True) else 'OFF'})**\n"
                    f"Rate: **{voice['xp_per_interval']} XP** per **{_voice_interval_label(int(voice.get('interval_sec', 60)))}** (unmuted & undeafened)\n"
                    f"Excluded channels: {voice_excl_ch}\n"
                    f"Excluded roles: {voice_excl_rl}"
                )
            )

            mode_select = discord.ui.Select(
                placeholder="Select XP display mode for users...",
                options=[
                    discord.SelectOption(
                        label="Chat & Voice XP (Default)",
                        value="chat_voice",
                        description="Show Chat and Voice XP separately; hide Overall XP",
                        default=(mode == "chat_voice"),
                    ),
                    discord.SelectOption(
                        label="Overall XP",
                        value="overall",
                        description="Show combined Overall XP across /level, /leaderboard & /rank",
                        default=(mode == "overall"),
                    ),
                ],
            )

            async def on_mode(interaction: discord.Interaction) -> None:
                self.draft["display_mode"] = mode_select.values[0]
                self.dirty = True
                self._render()
                await interaction.response.edit_message(view=self)

            mode_select.callback = on_mode
            container.add_item(discord.ui.ActionRow(mode_select))

            ret_btn = discord.ui.Button(
                label=f"Set Data Retention ({ret_days:,}d)",
                emoji="🗓️",
                style=discord.ButtonStyle.secondary,
            )

            async def on_ret_modal(interaction: discord.Interaction) -> None:
                await interaction.response.send_modal(RetentionDaysModal(self))

            ret_btn.callback = on_ret_modal
            container.add_item(discord.ui.ActionRow(ret_btn))
            container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

            container.add_item(
                discord.ui.TextDisplay(
                    f"**{EMOJI_LEVELING} XP Curves** *(fixed formula)*\n"
                    f"**Overall:** {_describe_curve(_curves_cache.get('total', DEFAULT_CURVES['total']))}\n"
                    f"**Chat:** {_describe_curve(_curves_cache.get('chat', DEFAULT_CURVES['chat']))}\n"
                    f"**Voice:** {_describe_curve(_curves_cache.get('voice', DEFAULT_CURVES['voice']))}"
                )
            )
            container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

            roles_map = self.mul.get("roles", {})
            role_lines = [
                f"<@&{rid}> — Chat `{v.get('chat', 1):g}x` / Voice `{v.get('voice', 1):g}x`"
                for rid, v in roles_map.items()
            ]
            event_lines = []
            for ev in self.mul.get("events", []):
                active = "🟢 ACTIVE" if _is_event_active(ev, self.now_ist) else "⚪ Scheduled"
                ov = ev.get("role_overrides") or {}
                ov_text = ""
                if isinstance(ov, dict) and ov:
                    ov_parts = [f"<@&{rid}> `{float(v):g}x`" for rid, v in ov.items()]
                    ov_text = f" • Roles: {', '.join(ov_parts)}"
                event_lines.append(
                    f"{active} **{ev['name']}** — `{ev['multiplier']:g}x` ({', '.join(ev.get('categories', []))}) "
                    f"`{ev['start']}` → `{ev['end']}` IST ({ev.get('recurrence', 'none')}){ov_text}"
                )
            reward_lines = []
            for entry in self.rew.get("roles", []):
                rid = int(entry["role_id"])
                warn = ""
                if self.guild is not None:
                    ok, _ = _is_role_manageable(self.guild, self.guild.get_role(rid))
                    if not ok:
                        warn = " ⚠️"
                reward_lines.append(f"**{entry['category'].title()} Level {entry['level']}** → <@&{rid}>{warn}")

            container.add_item(
                discord.ui.TextDisplay(
                    f"**✨ Role Multipliers (stacking: {self.mul.get('role_stacking', 'highest')})**\n"
                    + ("\n".join(role_lines) if role_lines else "None")
                    + f"\n\n**🎉 Event Multipliers (stacking: {self.mul.get('event_stacking', 'highest')})**\n"
                    + ("\n".join(event_lines) if event_lines else "None")
                    + f"\n\n**🎖️ Level Role Rewards ({'ON' if self.rew.get('enabled', True) else 'OFF'} • {self.rew.get('mode', 'stackable')})**\n"
                    + ("\n".join(reward_lines) if reward_lines else "None")
                )
            )

        elif self.tab == "chat":
            cur_xp = int(chat.get("min_xp", 10))
            cur_cd = int(chat.get("cooldown_sec", 60))
            cur_len = int(chat.get("min_length", 0))
            cur_dup = bool(chat.get("duplicate_guard", True))
            cur_ch = [int(c) for c in chat.get("excluded_channels", [])][:25]
            cur_rl = [int(r) for r in chat.get("excluded_roles", [])][:25]

            container.add_item(
                discord.ui.TextDisplay(
                    f"**💬 Chat XP Settings**\n"
                    f"XP/msg: **{cur_xp}** • Cooldown: **{cur_cd}s** • "
                    f"Minimum length: **{cur_len}** • Duplicate guard: **{'ON' if cur_dup else 'OFF'}**\n"
                    f"Excluded channels: {', '.join(f'<#{c}>' for c in cur_ch) or 'None'}\n"
                    f"Excluded roles: {', '.join(f'<@&{r}>' for r in cur_rl) or 'None'}"
                )
            )

            xp_select = discord.ui.Select(
                placeholder="XP per message (default: 10)",
                options=_xp_rate_options(cur_xp),
            )
            cd_select = discord.ui.Select(
                placeholder="Spam cooldown in seconds (default: 60s)",
                options=_cooldown_options(cur_cd),
            )
            len_select = discord.ui.Select(
                placeholder="Minimum chat length (default: 0)",
                options=_min_length_options(cur_len),
            )
            dup_select = discord.ui.Select(
                placeholder="Duplicate guard (default: On)",
                options=[
                    discord.SelectOption(label="Duplicate Guard: ON", value="on", description="Block repeated identical messages for 5 min", default=cur_dup),
                    discord.SelectOption(label="Duplicate Guard: OFF", value="off", description="Allow repeated identical messages", default=not cur_dup),
                ],
            )
            excl_ch_select = discord.ui.ChannelSelect(
                placeholder="Excluded text channels (clear to allow all)",
                channel_types=[discord.ChannelType.text],
                min_values=0,
                max_values=25,
                default_values=[discord.SelectDefaultValue(id=c, type=discord.SelectDefaultValueType.channel) for c in cur_ch],
            )
            excl_rl_select = discord.ui.RoleSelect(
                placeholder="Excluded roles for chat XP (clear to allow all)",
                min_values=0,
                max_values=25,
                default_values=[discord.SelectDefaultValue(id=r, type=discord.SelectDefaultValueType.role) for r in cur_rl],
            )

            async def on_chat_xp(interaction: discord.Interaction) -> None:
                val = int(xp_select.values[0])
                self.draft["chat"]["min_xp"] = val
                self.draft["chat"]["max_xp"] = val
                self.dirty = True
                self._render()
                await interaction.response.edit_message(view=self)

            async def on_chat_cd(interaction: discord.Interaction) -> None:
                self.draft["chat"]["cooldown_sec"] = int(cd_select.values[0])
                self.dirty = True
                self._render()
                await interaction.response.edit_message(view=self)

            async def on_chat_len(interaction: discord.Interaction) -> None:
                self.draft["chat"]["min_length"] = int(len_select.values[0])
                self.dirty = True
                self._render()
                await interaction.response.edit_message(view=self)

            async def on_chat_dup(interaction: discord.Interaction) -> None:
                self.draft["chat"]["duplicate_guard"] = (dup_select.values[0] == "on")
                self.dirty = True
                self._render()
                await interaction.response.edit_message(view=self)

            async def on_chat_ch(interaction: discord.Interaction) -> None:
                self.draft["chat"]["excluded_channels"] = [ch.id for ch in excl_ch_select.values]
                self.dirty = True
                self._render()
                await interaction.response.edit_message(view=self)

            async def on_chat_rl(interaction: discord.Interaction) -> None:
                self.draft["chat"]["excluded_roles"] = [rl.id for rl in excl_rl_select.values]
                self.dirty = True
                self._render()
                await interaction.response.edit_message(view=self)

            xp_select.callback = on_chat_xp
            cd_select.callback = on_chat_cd
            len_select.callback = on_chat_len
            dup_select.callback = on_chat_dup
            excl_ch_select.callback = on_chat_ch
            excl_rl_select.callback = on_chat_rl

            container.add_item(discord.ui.ActionRow(xp_select))
            container.add_item(discord.ui.ActionRow(cd_select))
            container.add_item(discord.ui.ActionRow(len_select))
            container.add_item(discord.ui.ActionRow(dup_select))
            container.add_item(discord.ui.ActionRow(excl_ch_select))
            container.add_item(discord.ui.ActionRow(excl_rl_select))

        else:  # voice
            cur_vxp = int(voice.get("xp_per_interval", 10))
            cur_vint = int(voice.get("interval_sec", 60))
            cur_vch = [int(c) for c in voice.get("excluded_channels", [])][:25]
            cur_vrl = [int(r) for r in voice.get("excluded_roles", [])][:25]

            container.add_item(
                discord.ui.TextDisplay(
                    f"**🎙️ Voice XP Settings**\n"
                    f"-# Users must be unmuted and undeafened to earn Voice XP.\n"
                    f"Rate: **{cur_vxp} XP** per **{_voice_interval_label(cur_vint)}**\n"
                    f"Excluded channels: {', '.join(f'<#{c}>' for c in cur_vch) or 'None'}\n"
                    f"Excluded roles: {', '.join(f'<@&{r}>' for r in cur_vrl) or 'None'}"
                )
            )

            vxp_select = discord.ui.Select(
                placeholder="XP per interval (default: 10)",
                options=_xp_rate_options(cur_vxp),
            )
            vint_select = discord.ui.Select(
                placeholder="Minimum time interval (default: 60s)",
                options=_voice_interval_options(cur_vint),
            )
            vexcl_ch_select = discord.ui.ChannelSelect(
                placeholder="Excluded voice channels (clear to allow all)",
                channel_types=[discord.ChannelType.voice],
                min_values=0,
                max_values=25,
                default_values=[discord.SelectDefaultValue(id=c, type=discord.SelectDefaultValueType.channel) for c in cur_vch],
            )
            vexcl_rl_select = discord.ui.RoleSelect(
                placeholder="Excluded roles for voice XP (clear to allow all)",
                min_values=0,
                max_values=25,
                default_values=[discord.SelectDefaultValue(id=r, type=discord.SelectDefaultValueType.role) for r in cur_vrl],
            )

            async def on_voice_xp(interaction: discord.Interaction) -> None:
                self.draft["voice"]["xp_per_interval"] = int(vxp_select.values[0])
                self.dirty = True
                self._render()
                await interaction.response.edit_message(view=self)

            async def on_voice_int(interaction: discord.Interaction) -> None:
                self.draft["voice"]["interval_sec"] = int(vint_select.values[0])
                self.dirty = True
                self._render()
                await interaction.response.edit_message(view=self)

            async def on_voice_ch(interaction: discord.Interaction) -> None:
                self.draft["voice"]["excluded_channels"] = [ch.id for ch in vexcl_ch_select.values]
                self.dirty = True
                self._render()
                await interaction.response.edit_message(view=self)

            async def on_voice_rl(interaction: discord.Interaction) -> None:
                self.draft["voice"]["excluded_roles"] = [rl.id for rl in vexcl_rl_select.values]
                self.dirty = True
                self._render()
                await interaction.response.edit_message(view=self)

            vxp_select.callback = on_voice_xp
            vint_select.callback = on_voice_int
            vexcl_ch_select.callback = on_voice_ch
            vexcl_rl_select.callback = on_voice_rl

            container.add_item(discord.ui.ActionRow(vxp_select))
            container.add_item(discord.ui.ActionRow(vint_select))
            container.add_item(discord.ui.ActionRow(vexcl_ch_select))
            container.add_item(discord.ui.ActionRow(vexcl_rl_select))

        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        container.add_item(
            discord.ui.TextDisplay("-# To configure XP curves, multipliers, and level role rewards, use the web client.")
        )
        self._add_footer_actions(container)
        self.add_item(container)


async def build_config_view(
    guild: discord.Guild | None = None,
    owner_id: int | None = None,
) -> tuple[bool, discord.ui.LayoutView | str]:
    col = _col()
    if col is None:
        return False, "MongoDB is not connected."

    await reload_leveling_cache()
    now_ist = await get_ist_now()
    panel = XpConfigView(
        guild=guild,
        config_doc=_config_cache,
        multipliers_doc=_multipliers_cache,
        rewards_doc=_rewards_cache,
        now_ist=now_ist,
        owner_id=owner_id,
    )
    return True, panel


# ==============================================================================
# INTERACTIVE /xp modify PANEL (ADD / REMOVE / RESET)
# ==============================================================================

class XpAmountModal(discord.ui.Modal, title="Enter XP Amount"):
    amount_input = discord.ui.TextInput(
        label="XP Amount (1 to 10,000,000)",
        placeholder="e.g. 250",
        required=True,
        max_length=10,
    )

    def __init__(self, parent_view: "XpModifyView"):
        super().__init__()
        self.parent_view = parent_view
        if parent_view.amount is not None:
            self.amount_input.default = str(parent_view.amount)

    async def on_submit(self, interaction: discord.Interaction) -> None:
        raw = (self.amount_input.value or "").strip().replace(",", "")
        if not raw.isdigit():
            await interaction.response.send_message(
                view=v2_card("❌ Please enter a valid positive whole number.", accent=discord.Color.red()),
                ephemeral=True,
            )
            return
        val = int(raw)
        if val < 1 or val > 10_000_000:
            await interaction.response.send_message(
                view=v2_card("❌ Amount must be between **1** and **10,000,000**.", accent=discord.Color.red()),
                ephemeral=True,
            )
            return
        self.parent_view.amount = val
        self.parent_view._render()
        await interaction.response.edit_message(view=self.parent_view)


class XpModifyView(OwnedLayoutView):
    """Interactive Components V2 /xp modify panel (User -> Action -> Category/Amount -> Confirm/Exit)."""

    def __init__(self, guild: discord.Guild, owner_id: int | None = None):
        super().__init__(owner_id=owner_id, timeout=300)
        self.guild = guild
        self.target_member: discord.Member | None = None
        self.action: str | None = None       # "add" | "remove" | "reset"
        self.category: str | None = None     # "chat" | "voice" | "all"
        self.amount: int | None = None
        self._render()

    def _is_ready(self) -> bool:
        if self.target_member is None or self.action is None or self.category is None:
            return False
        if self.action in ("add", "remove") and self.amount is None:
            return False
        return True

    def _render(self) -> None:
        self.clear_items()
        container = discord.ui.Container(accent_color=ACCENT_TEAL)
        container.add_item(discord.ui.TextDisplay(f"### {EMOJI_CONFIG} Modify Member XP"))

        member_txt = self.target_member.mention if self.target_member else "*Not selected*"
        action_labels = {"add": "➕ Add XP", "remove": "➖ Remove XP", "reset": "🔄 Reset XP"}
        action_txt = action_labels.get(self.action, "*Select a user first*" if not self.target_member else "*Not selected*")
        cat_labels = {"chat": "Chat XP", "voice": "Voice XP", "all": "All (Chat + Voice)"}
        cat_txt = cat_labels.get(self.category, "*Not selected*")

        lines = [
            f"**Member:** {member_txt}",
            f"**Action:** {action_txt}",
        ]
        if self.action is not None:
            lines.append(f"**Category:** {cat_txt}")
        if self.action in ("add", "remove"):
            amt_txt = f"**{self.amount:,} XP**" if self.amount is not None else "*Not entered*"
            lines.append(f"**Amount:** {amt_txt}")

        container.add_item(discord.ui.TextDisplay("\n".join(lines)))
        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

        # 1. User Select (always at top)
        user_defaults = (
            [discord.SelectDefaultValue(id=self.target_member.id, type=discord.SelectDefaultValueType.user)]
            if self.target_member is not None
            else []
        )
        user_select = discord.ui.UserSelect(
            placeholder="1. Select member to modify...",
            min_values=1,
            max_values=1,
            default_values=user_defaults,
        )

        async def on_user(interaction: discord.Interaction) -> None:
            picked = user_select.values[0]
            if isinstance(picked, discord.Member):
                self.target_member = picked
            else:
                self.target_member = self.guild.get_member(picked.id)
            if self.target_member is None:
                await interaction.response.send_message(
                    view=v2_card("❌ That user is not in this server.", accent=discord.Color.red()),
                    ephemeral=True,
                )
                return
            self._render()
            await interaction.response.edit_message(view=self)

        user_select.callback = on_user
        container.add_item(discord.ui.ActionRow(user_select))

        # 2. Action Select (disabled until a user is selected)
        action_select = discord.ui.Select(
            placeholder="2. Select action (Add, Remove, or Reset)..." if self.target_member else "2. Select a member above first...",
            disabled=(self.target_member is None),
            options=[
                discord.SelectOption(label="Add XP", value="add", emoji="➕", default=(self.action == "add")),
                discord.SelectOption(label="Remove XP", value="remove", emoji="➖", default=(self.action == "remove")),
                discord.SelectOption(label="Reset XP", value="reset", emoji="🔄", default=(self.action == "reset")),
            ],
        )

        async def on_action(interaction: discord.Interaction) -> None:
            new_action = action_select.values[0]
            if new_action != self.action:
                self.action = new_action
                self.category = "all" if new_action == "reset" else "chat"
                if new_action == "reset":
                    self.amount = None
            self._render()
            await interaction.response.edit_message(view=self)

        action_select.callback = on_action
        container.add_item(discord.ui.ActionRow(action_select))

        # 3. Category Select (only shown once action is chosen)
        if self.action is not None:
            if self.action == "reset":
                cat_options = [
                    discord.SelectOption(label="All (Chat + Voice)", value="all", default=(self.category == "all")),
                    discord.SelectOption(label="Chat Only", value="chat", default=(self.category == "chat")),
                    discord.SelectOption(label="Voice Only", value="voice", default=(self.category == "voice")),
                ]
            else:
                cat_options = [
                    discord.SelectOption(label="Chat XP", value="chat", default=(self.category == "chat")),
                    discord.SelectOption(label="Voice XP", value="voice", default=(self.category == "voice")),
                ]

            cat_select = discord.ui.Select(
                placeholder="3. Select XP category...",
                options=cat_options,
            )

            async def on_cat(interaction: discord.Interaction) -> None:
                self.category = cat_select.values[0]
                self._render()
                await interaction.response.edit_message(view=self)

            cat_select.callback = on_cat
            container.add_item(discord.ui.ActionRow(cat_select))

        # 4. Amount button (only for Add / Remove)
        if self.action in ("add", "remove"):
            amt_label = f"Edit Amount ({self.amount:,} XP)" if self.amount is not None else "Enter Amount"
            amt_btn = discord.ui.Button(label=amt_label, style=discord.ButtonStyle.primary, emoji="✏️")

            async def on_amt(interaction: discord.Interaction) -> None:
                await interaction.response.send_modal(XpAmountModal(self))

            amt_btn.callback = on_amt
            container.add_item(discord.ui.ActionRow(amt_btn))

        # 5. Exit (Red) & Confirm (Green)
        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger)
        confirm_btn = discord.ui.Button(
            label="Confirm",
            style=discord.ButtonStyle.success,
            disabled=not self._is_ready(),
        )

        async def on_exit(interaction: discord.Interaction) -> None:
            self.stop()
            await interaction.response.edit_message(
                view=v2_card("✖️ Closed XP modify panel without making changes.", accent=discord.Color.light_grey())
            )

        async def on_confirm(interaction: discord.Interaction) -> None:
            if self._locked or not self._is_ready():
                await interaction.response.defer()
                return
            self._locked = True
            try:
                await interaction.response.defer()
                assert self.target_member is not None and self.category is not None
                if self.action == "add":
                    assert self.amount is not None
                    ok, reply = await admin_modify_xp(self.target_member, self.category, self.amount)
                elif self.action == "remove":
                    assert self.amount is not None
                    ok, reply = await admin_modify_xp(self.target_member, self.category, -self.amount)
                else:
                    ok, reply = await admin_reset_xp(self.target_member, self.category)

                self.stop()
                accent = discord.Color.green() if ok else discord.Color.red()
                icon = "✅" if ok else "❌"
                await interaction.edit_original_response(
                    view=v2_card(f"{icon} {reply}", title=f"### {EMOJI_CONFIG} XP Updated" if ok else None, accent=accent)
                )
            finally:
                self._locked = False

        exit_btn.callback = on_exit
        confirm_btn.callback = on_confirm
        container.add_item(discord.ui.ActionRow(exit_btn, confirm_btn))

        self.add_item(container)


async def build_xp_modify_panel(
    guild: discord.Guild,
    owner_id: int | None = None,
) -> tuple[bool, discord.ui.LayoutView | str]:
    """Build interactive Components V2 /xp modify panel."""
    if _col() is None:
        return False, "MongoDB is not connected."
    return True, XpModifyView(guild=guild, owner_id=owner_id)

import asyncio
import calendar
import io
import random
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import discord
import ntplib
from discord.ext import tasks
from pymongo.errors import PyMongoError

from shared_functions.database import get_db
from shared_functions.state import ClockState, transition
from bot_functions.ui import (
    ACCENT_BIRTHDAY,
    ACCENT_DANGER,
    ACCENT_MUTED,
    ACCENT_PRIMARY,
    ACCENT_SUCCESS,
    ACCENT_WARNING,
    EMOJI_ADD,
    EMOJI_BIRTHDAY,
    EMOJI_DELETE,
    EMOJI_EDIT,
    EMOJI_PRIVATE,
    EMOJI_PUBLIC,
    OwnedLayoutView,
    v2_card,
    v2_error,
    v2_warning,
)

# India Standard Time (UTC+5:30) — default fallback timezone
IST = timezone(timedelta(hours=5, minutes=30))
DEFAULT_TIMEZONE = "Asia/Kolkata"

# Standard global timezones ordered from UTC+00:00 upward (+page 0) and UTC-01:00 downward (-page 1)
# Tuple format: (iana_key, label, short_name, fallback_offset_minutes)
TIMEZONE_POS_CHOICES: list[tuple[str, str, str, int]] = [
    ("Europe/London", "(UTC+00:00) London, Lisbon, Dublin, UTC", "UTC+00:00", 0),
    ("Europe/Berlin", "(UTC+01:00) Berlin, Paris, Rome, Madrid", "UTC+01:00", 60),
    ("Africa/Cairo", "(UTC+02:00) Cairo, Athens, Johannesburg", "UTC+02:00", 120),
    ("Europe/Moscow", "(UTC+03:00) Moscow, Istanbul, Riyadh", "UTC+03:00", 180),
    ("Asia/Tehran", "(UTC+03:30) Tehran", "UTC+03:30", 210),
    ("Asia/Dubai", "(UTC+04:00) Dubai, Abu Dhabi, Muscat", "UTC+04:00", 240),
    ("Asia/Kabul", "(UTC+04:30) Kabul", "UTC+04:30", 270),
    ("Asia/Karachi", "(UTC+05:00) Karachi, Islamabad, Tashkent", "UTC+05:00", 300),
    ("Asia/Kolkata", "(UTC+05:30) Kolkata, Mumbai, New Delhi (IST)", "UTC+05:30 (IST)", 330),
    ("Asia/Kathmandu", "(UTC+05:45) Kathmandu", "UTC+05:45", 345),
    ("Asia/Dhaka", "(UTC+06:00) Dhaka, Almaty", "UTC+06:00", 360),
    ("Asia/Yangon", "(UTC+06:30) Yangon", "UTC+06:30", 390),
    ("Asia/Bangkok", "(UTC+07:00) Bangkok, Jakarta, Hanoi", "UTC+07:00", 420),
    ("Asia/Singapore", "(UTC+08:00) Singapore, Beijing, Hong Kong, Manila", "UTC+08:00", 480),
    ("Asia/Tokyo", "(UTC+09:00) Tokyo, Seoul", "UTC+09:00", 540),
    ("Australia/Adelaide", "(UTC+09:30) Adelaide, Darwin", "UTC+09:30", 570),
    ("Australia/Sydney", "(UTC+10:00) Sydney, Melbourne, Brisbane", "UTC+10:00", 600),
    ("Pacific/Noumea", "(UTC+11:00) Noumea, Solomon Islands", "UTC+11:00", 660),
    ("Pacific/Auckland", "(UTC+12:00) Auckland, Wellington, Fiji", "UTC+12:00", 720),
    ("Pacific/Tongatapu", "(UTC+13:00) Nuku'alofa, Samoa", "UTC+13:00", 780),
    ("Pacific/Kiritimati", "(UTC+14:00) Kiritimati", "UTC+14:00", 840),
]
TIMEZONE_NEG_CHOICES: list[tuple[str, str, str, int]] = [
    ("Atlantic/Azores", "(UTC-01:00) Azores, Cape Verde", "UTC-01:00", -60),
    ("Atlantic/South_Georgia", "(UTC-02:00) South Georgia", "UTC-02:00", -120),
    ("America/Sao_Paulo", "(UTC-03:00) Sao Paulo, Buenos Aires", "UTC-03:00", -180),
    ("America/St_Johns", "(UTC-03:30) Newfoundland", "UTC-03:30", -210),
    ("America/Halifax", "(UTC-04:00) Halifax, Santiago, Caracas", "UTC-04:00", -240),
    ("America/New_York", "(UTC-05:00) New York, Toronto, Bogota", "UTC-05:00", -300),
    ("America/Chicago", "(UTC-06:00) Chicago, Mexico City, Dallas", "UTC-06:00", -360),
    ("America/Denver", "(UTC-07:00) Denver, Phoenix, Calgary", "UTC-07:00", -420),
    ("America/Los_Angeles", "(UTC-08:00) Los Angeles, Vancouver, Seattle", "UTC-08:00", -480),
    ("America/Anchorage", "(UTC-09:00) Anchorage (Alaska)", "UTC-09:00", -540),
    ("Pacific/Honolulu", "(UTC-10:00) Honolulu (Hawaii)", "UTC-10:00", -600),
    ("Pacific/Pago_Pago", "(UTC-11:00) Pago Pago, Midway", "UTC-11:00", -660),
]
TIMEZONE_CHOICES = TIMEZONE_POS_CHOICES + TIMEZONE_NEG_CHOICES
_TIMEZONE_BY_KEY = {key: (label, short, offset_min) for key, label, short, offset_min in TIMEZONE_CHOICES}
_TIMEZONE_NEG_KEYS = {key for key, _, _, _ in TIMEZONE_NEG_CHOICES}


def _resolve_tz(tz_key: str | None) -> timezone | ZoneInfo:
    """Resolve an IANA timezone key with automatic DST via ZoneInfo, falling back to fixed offset."""
    key = tz_key if tz_key in _TIMEZONE_BY_KEY else DEFAULT_TIMEZONE
    try:
        return ZoneInfo(key)
    except (ZoneInfoNotFoundError, Exception):
        _, _, offset_min = _TIMEZONE_BY_KEY[key]
        return timezone(timedelta(minutes=offset_min))


def _tz_short_label(tz_key: str | None) -> str:
    key = tz_key if tz_key in _TIMEZONE_BY_KEY else DEFAULT_TIMEZONE
    return _TIMEZONE_BY_KEY[key][1]
NTP_SERVERS = [
    "time.google.com",
    "time.cloudflare.com",
    "in.pool.ntp.org",
    "pool.ntp.org",
    "time.windows.com",
]
HTTPS_TIME_URLS = [
    "https://www.google.com",
    "https://www.cloudflare.com",
]
NTP_RESYNC_SECONDS = 3600

COLLECTION_NAME = "birthday"
DEFAULT_MESSAGE = "Happy Birthday {user}! 🎉"
DEFAULT_CARD_WISH = "Wishing you a year full of laughter, good company and new adventures."
MAX_WISH_LENGTH = 220

DEFAULT_SECTIONS = {
    "messages": {"_id": "messages", "list": []},
    "timer": {"_id": "timer", "hour": 0, "minute": 0, "timezone": "IST"},
    "channel": {"_id": "channel", "channel_id": None},
    "role": {"_id": "role", "role_id": None},
    "users": {"_id": "users", "entries": {}},
}

_ntp_offset: float = 0.0
_last_ntp_sync: float = 0.0

MONTH_NAMES = [
    "", "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]

_YEARS_DESC = list(range(2027, 1899, -1))
_YEAR_PAGE_SIZE = 22
_YEAR_TOTAL_PAGES = (len(_YEARS_DESC) + _YEAR_PAGE_SIZE - 1) // _YEAR_PAGE_SIZE


# ==============================================================================
# NTP INTERNET TIME (IST)
# ==============================================================================

def _fetch_internet_timestamp() -> tuple[float, str]:
    ntp_client = ntplib.NTPClient()
    for server in NTP_SERVERS:
        try:
            response = ntp_client.request(server, version=3, timeout=3)
            return response.tx_time, f"NTP ({server})"
        except Exception:
            continue

    for url in HTTPS_TIME_URLS:
        try:
            req = urllib.request.Request(url, method="HEAD")
            with urllib.request.urlopen(req, timeout=5) as resp:
                date_header = resp.headers.get("Date")
                if date_header:
                    dt = parsedate_to_datetime(date_header)
                    return dt.timestamp(), f"HTTPS ({url})"
        except Exception:
            continue

    raise RuntimeError("All NTP and HTTPS time sources failed.")


_ntp_sync_lock: asyncio.Lock | None = None


def _get_ntp_lock() -> asyncio.Lock:
    global _ntp_sync_lock
    if _ntp_sync_lock is None:
        _ntp_sync_lock = asyncio.Lock()
    return _ntp_sync_lock


async def sync_ntp_time() -> bool:
    """Sync time offset against internet NTP (with HTTPS fallback) without blocking the bot."""
    global _ntp_offset, _last_ntp_sync
    async with _get_ntp_lock():
        if _last_ntp_sync != 0.0 and (time.time() - _last_ntp_sync) < NTP_RESYNC_SECONDS:
            return True
        try:
            net_time, source = await asyncio.to_thread(_fetch_internet_timestamp)
            _ntp_offset = net_time - time.time()
            _last_ntp_sync = time.time()
            now_ist = datetime.fromtimestamp(time.time() + _ntp_offset, tz=IST)
            clk_state = ClockState.SYNCED_NTP if source.startswith("NTP") else ClockState.SYNCED_HTTPS
            transition("clock", clk_state, source)
            print(f"[BDAY] Synced IST time via {source}: {now_ist.strftime('%Y-%m-%d %H:%M:%S IST')}")
            return True
        except Exception as e:
            transition("clock", ClockState.SYSTEM_FALLBACK, "local system clock")
            print(f"[BDAY] Internet time sync failed (using system clock in IST): {e}")
            _last_ntp_sync = time.time()
            return False


async def get_utc_now() -> datetime:
    """Return current UTC datetime using the cached NTP offset."""
    if _last_ntp_sync == 0.0 or (time.time() - _last_ntp_sync) >= NTP_RESYNC_SECONDS:
        await sync_ntp_time()
    return datetime.fromtimestamp(time.time() + _ntp_offset, tz=timezone.utc)


async def get_ist_now() -> datetime:
    """Return current IST datetime using the cached NTP offset."""
    return (await get_utc_now()).astimezone(IST)


# ==============================================================================
# DATABASE SECTION INITIALIZATION & DATE HELPERS
# ==============================================================================

def _get_collection():
    db = get_db()
    if db is None:
        return None
    return db[COLLECTION_NAME]


async def ensure_birthday_sections() -> bool:
    """Check that all sub-sections exist inside the 'birthday' collection; create any missing ones."""
    col = _get_collection()
    if col is None:
        print("[BDAY] Database not connected — skipping birthday section check.")
        return False

    created = []
    for section_id, default_doc in DEFAULT_SECTIONS.items():
        existing = await col.find_one({"_id": section_id})
        if existing is None:
            await col.insert_one(default_doc.copy())
            created.append(section_id)

    users_doc = await col.find_one({"_id": "users"}) or {}
    entries = users_doc.get("entries", {})
    backfill = {}
    for uid, data in entries.items():
        if not isinstance(data, dict):
            continue
        if "privacy" not in data:
            backfill[f"entries.{uid}.privacy"] = False
        if "timezone" not in data:
            backfill[f"entries.{uid}.timezone"] = DEFAULT_TIMEZONE
    if backfill:
        await col.update_one({"_id": "users"}, {"$set": backfill})
        print(f"[BDAY] Backfilled missing privacy/timezone defaults ({len(backfill)} field(s)).")

    if created:
        print(f"[BDAY] Created missing birthday DB sub-sections: {', '.join(created)}")
    else:
        print("[BDAY] All birthday DB sub-sections verified.")
    return True


def validate_birthday_date(day: int, month: int, year: int | None, today_ist: datetime) -> str | None:
    """Return an error string if the date is invalid, or None if valid."""
    if not (1 <= month <= 12):
        return "Month must be between 1 and 12."
    max_year = max(today_ist.year, 2027)
    if year is not None and not (1900 <= year <= max_year):
        return f"Birth year must be between 1900 and {max_year}."

    check_year = year if year is not None else 2000
    try:
        datetime(check_year, month, day)
    except ValueError:
        return f"`{day:02d}/{month:02d}` is not a valid calendar date."

    return None


def _effective_date(day: int, month: int, year: int, tz=IST) -> datetime:
    """Return the date a birthday falls on in `year` in `tz` (Feb 29 -> Feb 28 in non-leap years)."""
    if month == 2 and day == 29 and not calendar.isleap(year):
        return datetime(year, 2, 28, tzinfo=tz)
    return datetime(year, month, day, tzinfo=tz)


def days_until_birthday(day: int, month: int, today_local: datetime) -> int:
    """Return days until next occurrence (0 if today) in the user's local timezone."""
    tz = today_local.tzinfo or IST
    today_floor = datetime(today_local.year, today_local.month, today_local.day, tzinfo=tz)
    candidate = _effective_date(day, month, today_local.year, tz=tz)
    if candidate < today_floor:
        candidate = _effective_date(day, month, today_local.year + 1, tz=tz)
    return (candidate - today_floor).days


def is_birthday_today(day: int, month: int, today_local: datetime) -> bool:
    """Check if (day, month) matches today in the user's local timezone (Feb 29 -> Feb 28 in non-leap years)."""
    if month == 2 and day == 29 and not calendar.isleap(today_local.year):
        return today_local.month == 2 and today_local.day == 28
    return today_local.month == month and today_local.day == day


def _format_ordinal_date(day: int, month: int) -> str:
    """Format day + month as '<Ordinal Day> <Full Month>' (e.g. '4th September')."""
    if 11 <= (day % 100) <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    month_name = MONTH_NAMES[month] if 1 <= month <= 12 else ""
    return f"{day}{suffix} {month_name}".strip()


def _normalize_wish_input(raw: str) -> str:
    """Normalize user-submitted wish text, supporting literal \n for intentional line breaks."""
    text = raw.replace("\r\n", "\n").replace("\r", "\n").replace("\\n", "\n")
    lines = [" ".join(line.split()) for line in text.split("\n")]
    return "\n".join(lines).strip()


def _truncate_wish(text: str, max_len: int = MAX_WISH_LENGTH) -> str:
    """Trim rendered wish cleanly on a word boundary if placeholder expansion exceeds max_len."""
    if len(text) <= max_len:
        return text
    cut = text[: max_len - 3].rstrip()
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:")
    return f"{cut}..."


def _pick_birthday_template(messages: list[str], has_year: bool, default: str = DEFAULT_CARD_WISH) -> str:
    """Pick an eligible birthday wish with equal probability, skipping {age}/{birthyear} when year is unset."""
    if not messages:
        return default
    if not has_year:
        safe = [m for m in messages if "{age}" not in m and "{birthyear}" not in m]
        return random.choice(safe) if safe else default
    return random.choice(messages)


def render_birthday_wish(
    template: str,
    nickname: str,
    username: str,
    server_name: str = "",
    birth_year: int | None = None,
    current_year: int | None = None,
    day: int | None = None,
    month: int | None = None,
) -> str:
    """Render a personalised birthday wish for the Birthday Wish Card (no raw Discord mentions)."""
    age_str = str(current_year - birth_year) if (birth_year is not None and current_year is not None) else ""
    birthyear_str = str(birth_year) if birth_year is not None else ""
    date_str = _format_ordinal_date(day, month) if (day and month and 1 <= month <= 12) else ""
    nick = nickname or username or "friend"
    uname = username or nick
    srv = server_name or "the server"
    normalized = _normalize_wish_input(template)
    rendered = (
        normalized.replace("{nickname}", nick)
        .replace("{username}", uname)
        .replace("{server}", srv)
        .replace("{user}", nick)
        .replace("{date}", date_str)
        .replace("{age}", age_str)
        .replace("{birthyear}", birthyear_str)
    )
    return _truncate_wish(rendered, MAX_WISH_LENGTH)


def format_birthday_message(
    template: str,
    user_mention: str,
    birth_year: int | None,
    current_year: int,
    username: str = "",
    server_name: str = "",
    day: int | None = None,
    month: int | None = None,
    nickname: str = "",
) -> str:
    age_str = str(current_year - birth_year) if birth_year is not None else ""
    birthyear_str = str(birth_year) if birth_year is not None else ""
    date_str = _format_ordinal_date(day, month) if (day and month and 1 <= month <= 12) else ""
    nick = nickname or username or user_mention
    normalized = _normalize_wish_input(template)
    text = (
        normalized.replace("{user}", user_mention)
        .replace("{nickname}", nick)
        .replace("{username}", username or user_mention)
        .replace("{server}", server_name or "the server")
        .replace("{date}", date_str)
        .replace("{age}", age_str)
        .replace("{birthyear}", birthyear_str)
    )
    if user_mention not in text:
        text = f"{user_mention} {text}"
    return text


def _format_hour_12h(hour: int) -> str:
    if hour == 0:
        return "00:00 AM (Midnight)"
    if hour < 12:
        return f"{hour:02d}:00 AM"
    if hour == 12:
        return "12:00 PM (Noon)"
    return f"{hour - 12:02d}:00 PM"


# ==============================================================================
# CRUD FUNCTIONS & COMPONENTS V2 VIEWS
# ==============================================================================

async def add_user_birthday(
    user_id: int,
    day: int,
    month: int,
    year: int | None = None,
    privacy: bool | None = None,
    tz_key: str | None = None,
) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    now_ist = await get_ist_now()
    error = validate_birthday_date(day, month, year, now_ist)
    if error:
        return False, error

    await ensure_birthday_sections()
    users_doc = await col.find_one({"_id": "users"}) or {}
    prev = users_doc.get("entries", {}).get(str(user_id), {})
    resolved_privacy = bool(prev.get("privacy", False)) if privacy is None else bool(privacy)
    if tz_key is not None and tz_key in _TIMEZONE_BY_KEY:
        resolved_tz = tz_key
    else:
        prev_tz = prev.get("timezone")
        resolved_tz = prev_tz if prev_tz in _TIMEZONE_BY_KEY else DEFAULT_TIMEZONE

    entry = {
        "day": day,
        "month": month,
        "year": year,
        "timezone": resolved_tz,
        "privacy": resolved_privacy,
        "last_celebrated_year": prev.get("last_celebrated_year") if (prev.get("day") == day and prev.get("month") == month) else None,
        "has_role": bool(prev.get("has_role", False)),
    }
    await col.update_one({"_id": "users"}, {"$set": {f"entries.{user_id}": entry}})

    date_text = f"{day:02d}/{month:02d}/{year}" if year else f"{day:02d}/{month:02d}"
    tz_note = f" • Time Zone: **{_tz_short_label(resolved_tz)}**"
    privacy_note = f" ({EMOJI_PRIVATE} private — hidden from public user commands)" if resolved_privacy else ""
    return True, f"Saved birthday `{date_text}` for <@{user_id}>{tz_note}.{privacy_note}"


async def remove_user_birthday(user_id: int) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    users_doc = await col.find_one({"_id": "users"})
    entries = users_doc.get("entries", {}) if users_doc else {}

    if str(user_id) not in entries:
        return False, f"No birthday found for <@{user_id}>."

    await col.update_one({"_id": "users"}, {"$unset": {f"entries.{user_id}": ""}})
    return True, f"Removed birthday for <@{user_id}>."


async def get_user_birthday_view(
    target_user_id: int,
    requester_id: int,
    is_admin: bool = False,
) -> discord.ui.LayoutView:
    """Return a minimal Components V2 container wrapping the compact /birthday timestamp output."""
    col = _get_collection()
    if col is None:
        return v2_error("Database is not connected.")

    await ensure_birthday_sections()
    users_doc = await col.find_one({"_id": "users"}) or {}
    entry = users_doc.get("entries", {}).get(str(target_user_id))

    if not entry:
        return v2_warning(f"No birthday saved for <@{target_user_id}>.")

    is_private = bool(entry.get("privacy", False))
    if is_private and not is_admin and target_user_id != requester_id:
        return v2_warning(f"<@{target_user_id}>'s birthday is set to private.")

    day, month, year = int(entry["day"]), int(entry["month"]), entry.get("year")
    tz_key = entry.get("timezone", DEFAULT_TIMEZONE)
    user_tz = _resolve_tz(tz_key)
    now_local = (await get_utc_now()).astimezone(user_tz)
    today_floor = datetime(now_local.year, now_local.month, now_local.day, tzinfo=user_tz)
    next_bday = _effective_date(day, month, now_local.year, tz=user_tz)
    if next_bday < today_floor:
        next_bday = _effective_date(day, month, now_local.year + 1, tz=user_tz)

    next_ts = int(next_bday.timestamp())
    msg = f"{EMOJI_BIRTHDAY} <@{target_user_id}>'s birthday is on <t:{next_ts}:D> <t:{next_ts}:R>."

    if is_admin or target_user_id == requester_id:
        priv_str = f"Private {EMOJI_PRIVATE}" if is_private else "Public"
        sub = f"-# Privacy: **{priv_str}** • TZ: **{_tz_short_label(tz_key)}**"
        if year is not None:
            sub += f" • Born: **{int(year)}**"
        msg += f"\n{sub}"

    return v2_card(msg, accent=ACCENT_BIRTHDAY)


async def build_birthday_calendar(guild: discord.Guild, within_days: int = 30) -> tuple[bool, discord.ui.LayoutView | str]:
    """Public upcoming birthdays Components V2 card (never exposes birth years or private entries)."""
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    users_doc = await col.find_one({"_id": "users"}) or {}
    entries = users_doc.get("entries", {})

    within_days = max(1, min(365, int(within_days)))
    now_utc = await get_utc_now()

    if guild is not None and not guild.chunked:
        try:
            await guild.chunk(cache=True)
        except Exception:
            pass

    upcoming = []
    for uid_str, data in entries.items():
        if data.get("privacy", False):
            continue
        if not str(uid_str).isdigit():
            continue
        uid_int = int(uid_str)
        if guild is not None:
            member = guild.get_member(uid_int)
            if member is None or member.bot:
                continue
        day, month = int(data["day"]), int(data["month"])
        user_tz = _resolve_tz(data.get("timezone"))
        now_local = now_utc.astimezone(user_tz)
        away = days_until_birthday(day, month, now_local)
        if away <= within_days:
            today_floor = datetime(now_local.year, now_local.month, now_local.day, tzinfo=user_tz)
            next_bday = _effective_date(day, month, now_local.year, tz=user_tz)
            if next_bday < today_floor:
                next_bday = _effective_date(day, month, now_local.year + 1, tz=user_tz)
            upcoming.append((away, int(next_bday.timestamp()), uid_int))

    upcoming.sort()
    title = f"## {EMOJI_BIRTHDAY} Upcoming Birthdays (Next {within_days} Days)"

    if not upcoming:
        return True, v2_card(
            f"No birthdays in the next **{within_days}** days.",
            title=title,
            accent=ACCENT_BIRTHDAY,
        )

    lines = []
    for _, next_ts, uid in upcoming[:25]:
        member = guild.get_member(uid)
        who = member.mention if member else f"<@{uid}>"
        lines.append(f"• {who}: <t:{next_ts}:D> <t:{next_ts}:R>")

    footer = (
        f"Showing first 25 of {len(upcoming)} upcoming birthdays"
        if len(upcoming) > 25
        else f"{len(upcoming)} upcoming birthday(s)"
    )
    return True, v2_card("\n".join(lines), title=title, footer=footer, accent=ACCENT_BIRTHDAY)


async def save_birthday_config(channel_ids: list[int], role_id: int | None, hour: int) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    if not (0 <= hour <= 23):
        return False, "Invalid hour selected."

    await ensure_birthday_sections()
    primary_channel = channel_ids[0] if channel_ids else None
    await col.update_one(
        {"_id": "channel"},
        {"$set": {"channel_id": primary_channel, "channel_ids": channel_ids}},
    )
    await col.update_one({"_id": "role"}, {"$set": {"role_id": role_id}})
    await col.update_one({"_id": "timer"}, {"$set": {"hour": hour, "minute": 0, "timezone": "IST"}})
    return True, "Birthday settings saved."


async def build_birthday_config_panel(owner_id: int) -> tuple[bool, discord.ui.LayoutView | str]:
    """Build an ephemeral Components V2 setup panel for birthday channel, role, and ping time."""
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    channel_doc = await col.find_one({"_id": "channel"}) or {}
    role_doc = await col.find_one({"_id": "role"}) or {}
    timer_doc = await col.find_one({"_id": "timer"}) or {}

    saved_channels: list[int] = list(channel_doc.get("channel_ids") or [])
    if not saved_channels and channel_doc.get("channel_id"):
        saved_channels = [int(channel_doc["channel_id"])]
    saved_channels = saved_channels[:1]
    saved_role: int | None = role_doc.get("role_id")
    saved_hour: int = int(timer_doc.get("hour", 0)) % 24

    state = {
        "channel_ids": saved_channels,
        "role_id": saved_role,
        "hour": saved_hour,
    }

    view = OwnedLayoutView(owner_id=owner_id, timeout=300)

    def _build_layout(
        status_note: str | None = None,
        accent: discord.Color = ACCENT_PRIMARY,
        done: bool = False,
    ) -> None:
        view.clear_items()
        ch_text = f"<#{state['channel_ids'][0]}>" if state["channel_ids"] else "*Not set*"
        role_text = f"<@&{state['role_id']}>" if state["role_id"] else "*None*"
        time_text = f"`{_format_hour_12h(state['hour'])}` (`{state['hour']:02d}:00 IST`)"

        container = discord.ui.Container(accent_color=accent)
        container.add_item(
            discord.ui.TextDisplay(
                f"## {EMOJI_BIRTHDAY} Birthday Settings\n"
                "Choose the announcement channel, birthday role, and ping time below, then click **Confirm** to save.\n\n"
                f"**Announcement Channel:** {ch_text}\n"
                f"**Birthday Role (1 max):** {role_text}\n"
                f"**Ping Time (IST):** {time_text}"
            )
        )
        if status_note:
            container.add_item(discord.ui.TextDisplay(f"-# {status_note}"))

        if done:
            view.add_item(container)
            return

        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

        ch_select = discord.ui.ChannelSelect(
            placeholder="Select announcement channel...",
            channel_types=[discord.ChannelType.text, discord.ChannelType.news],
            min_values=0,
            max_values=1,
            default_values=[discord.Object(id=state["channel_ids"][0])] if state["channel_ids"] else [],
        )

        async def on_channel_select(interaction: discord.Interaction):
            state["channel_ids"] = [ch_select.values[0].id] if ch_select.values else []
            _build_layout("Unsaved changes — click Confirm to save.")
            await interaction.response.edit_message(view=view)

        ch_select.callback = on_channel_select
        container.add_item(discord.ui.ActionRow(ch_select))

        role_select = discord.ui.RoleSelect(
            placeholder="Select 1 birthday role (optional)...",
            min_values=0,
            max_values=1,
            default_values=[discord.Object(id=state["role_id"])] if state["role_id"] else [],
        )

        async def on_role_select(interaction: discord.Interaction):
            state["role_id"] = role_select.values[0].id if role_select.values else None
            _build_layout("Unsaved changes — click Confirm to save.")
            await interaction.response.edit_message(view=view)

        role_select.callback = on_role_select
        container.add_item(discord.ui.ActionRow(role_select))

        time_options = [
            discord.SelectOption(
                label=_format_hour_12h(h),
                value=str(h),
                description=f"{h:02d}:00 IST",
                default=(h == state["hour"]),
            )
            for h in range(24)
        ]
        time_select = discord.ui.Select(
            placeholder="Select birthday ping time (IST)...",
            min_values=1,
            max_values=1,
            options=time_options,
        )

        async def on_time_select(interaction: discord.Interaction):
            state["hour"] = int(time_select.values[0])
            _build_layout("Unsaved changes — click Confirm to save.")
            await interaction.response.edit_message(view=view)

        time_select.callback = on_time_select
        container.add_item(discord.ui.ActionRow(time_select))

        # Standard order: Red left (Exit) -> Green right (Confirm)
        exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger)
        confirm_btn = discord.ui.Button(label="Confirm", style=discord.ButtonStyle.success)

        async def on_exit(interaction: discord.Interaction):
            view.stop()
            _build_layout("Exited without saving changes.", accent=ACCENT_MUTED, done=True)
            await interaction.response.edit_message(view=view)

        async def on_confirm(interaction: discord.Interaction):
            if view._locked:
                return
            view._locked = True
            ok, msg = await save_birthday_config(state["channel_ids"], state["role_id"], state["hour"])
            view.stop()
            _build_layout(msg, accent=ACCENT_SUCCESS if ok else ACCENT_DANGER, done=True)
            await interaction.response.edit_message(view=view)

        exit_btn.callback = on_exit
        confirm_btn.callback = on_confirm
        container.add_item(discord.ui.ActionRow(exit_btn, confirm_btn))
        view.add_item(container)

    _build_layout()
    return True, view


async def build_birthday_modify_panel(
    invoker_id: int,
    is_admin: bool = False,
) -> tuple[bool, discord.ui.LayoutView | str]:
    """Build an ephemeral Components V2 dynamic Add/Modify birthday panel."""
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    users_doc = await col.find_one({"_id": "users"}) or {}
    entries = users_doc.get("entries", {})

    state: dict = {
        "step": "choose",
        "mode": None,
        "target_id": invoker_id,
        "day": None,
        "month": None,
        "year": None,
        "timezone": DEFAULT_TIMEZONE,
        "privacy": False,
        "day_page": 0,
        "year_page": 0,
        "tz_page": 0,
    }

    def _load_target_into_state(uid: int) -> bool:
        entry = entries.get(str(uid))
        if entry:
            state["day"] = int(entry["day"])
            state["month"] = int(entry["month"])
            state["year"] = int(entry["year"]) if entry.get("year") is not None else None
            saved_tz = entry.get("timezone")
            state["timezone"] = saved_tz if saved_tz in _TIMEZONE_BY_KEY else DEFAULT_TIMEZONE
            state["tz_page"] = 1 if state["timezone"] in _TIMEZONE_NEG_KEYS else 0
            state["privacy"] = bool(entry.get("privacy", False))
            state["day_page"] = 0 if state["day"] <= 20 else 1
            if state["year"] is not None and 1900 <= state["year"] <= 2027:
                state["year_page"] = (2027 - state["year"]) // _YEAR_PAGE_SIZE
            else:
                state["year_page"] = 0
            return True
        state["day"] = None
        state["month"] = None
        state["year"] = None
        state["timezone"] = DEFAULT_TIMEZONE
        state["tz_page"] = 0
        state["privacy"] = False
        state["day_page"] = 0
        state["year_page"] = 0
        return False

    view = OwnedLayoutView(owner_id=invoker_id, timeout=300)

    def _build_layout(
        status_note: str | None = None,
        accent: discord.Color = ACCENT_PRIMARY,
        done: bool = False,
    ) -> None:
        view.clear_items()
        container = discord.ui.Container(accent_color=accent)
        target_mention = f"<@{state['target_id']}>"

        if state["step"] == "choose":
            has_existing = str(state["target_id"]) in entries
            status_txt = "Saved ✅" if has_existing else "Not set yet"
            admin_hint = "\n*(Admins can also pick another member from the user dropdown.)*" if is_admin else ""
            header_text = (
                f"## {EMOJI_BIRTHDAY} Birthday Modify\n"
                f"Choose **Add Birthday** or **Modify Birthday** below.{admin_hint}\n\n"
                f"**Target User:** {target_mention} ({status_txt})"
            )
        else:
            mode_label = "Add Birthday" if state["mode"] == "add" else "Modify Birthday"
            day_str = f"`{state['day']:02d}`" if state["day"] is not None else "*Not selected*"
            month_str = f"`{MONTH_NAMES[state['month']]}`" if state["month"] is not None else "*Not selected*"
            year_str = f"`{state['year']}`" if state["year"] is not None else "*None (Optional)*"
            tz_str = f"`{_tz_short_label(state['timezone'])}`"
            priv_str = f"Hide from other users {EMOJI_PRIVATE}" if state["privacy"] else f"Show to other users {EMOJI_PUBLIC}"
            header_text = (
                f"## {EMOJI_BIRTHDAY} {mode_label}\n"
                f"Setting birthday for {target_mention}. Select **Day**, **Month**, optional **Year**, **Time Zone**, and **Privacy**, then click **Confirm**.\n\n"
                f"**Day:** {day_str}  •  **Month:** {month_str}  •  **Year:** {year_str}\n"
                f"**Time Zone:** {tz_str}  •  **Privacy:** {priv_str}"
            )

        container.add_item(discord.ui.TextDisplay(header_text))
        if status_note:
            container.add_item(discord.ui.TextDisplay(f"-# {status_note}"))

        if done:
            view.add_item(container)
            return

        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

        async def on_exit(interaction: discord.Interaction):
            view.stop()
            _build_layout("Exited without saving changes.", accent=ACCENT_MUTED, done=True)
            await interaction.response.edit_message(view=view)

        if state["step"] == "choose":
            mode_select = discord.ui.Select(
                placeholder="Choose Add or Modify...",
                min_values=1,
                max_values=1,
                options=[
                    discord.SelectOption(
                        label="Add Birthday",
                        value="add",
                        description="Set a new birthday",
                        emoji=EMOJI_ADD,
                    ),
                    discord.SelectOption(
                        label="Modify Birthday",
                        value="modify",
                        description="Update an existing birthday or privacy setting",
                        emoji=EMOJI_EDIT,
                    ),
                ],
            )

            async def on_mode_select(interaction: discord.Interaction):
                chosen_mode = mode_select.values[0]
                has_existing = _load_target_into_state(state["target_id"])
                state["step"] = "form"
                note = None
                if chosen_mode == "modify" and not has_existing:
                    state["mode"] = "add"
                    note = "No birthday saved yet — switched to Add Birthday."
                else:
                    state["mode"] = chosen_mode
                _build_layout(note)
                await interaction.response.edit_message(view=view)

            mode_select.callback = on_mode_select
            container.add_item(discord.ui.ActionRow(mode_select))

            if is_admin:
                user_select = discord.ui.UserSelect(
                    placeholder="Admin: select another member (optional, defaults to you)...",
                    min_values=0,
                    max_values=1,
                )

                async def on_user_select(interaction: discord.Interaction):
                    state["target_id"] = user_select.values[0].id if user_select.values else invoker_id
                    _build_layout()
                    await interaction.response.edit_message(view=view)

                user_select.callback = on_user_select
                container.add_item(discord.ui.ActionRow(user_select))

            exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger)
            exit_btn.callback = on_exit
            container.add_item(discord.ui.ActionRow(exit_btn))
            view.add_item(container)
            return

        # --- FORM STEP ---
        if state["day_page"] == 0:
            day_options = [
                discord.SelectOption(label=f"{d:02d}", value=str(d), default=(state["day"] == d))
                for d in range(1, 21)
            ]
            day_options.append(discord.SelectOption(label="➡️ Days 21–31...", value="__next__"))
            day_placeholder = "Select Day (1–20)..."
        else:
            day_options = [discord.SelectOption(label="⬅️ Days 1–20...", value="__prev__")]
            day_options.extend(
                discord.SelectOption(label=f"{d:02d}", value=str(d), default=(state["day"] == d))
                for d in range(21, 32)
            )
            day_placeholder = "Select Day (21–31)..."

        day_select = discord.ui.Select(
            placeholder=day_placeholder,
            min_values=1,
            max_values=1,
            options=day_options,
        )

        async def on_day_select(interaction: discord.Interaction):
            val = day_select.values[0]
            if val == "__next__":
                state["day_page"] = 1
                _build_layout("Showing days 21–31.")
                return await interaction.response.edit_message(view=view)
            if val == "__prev__":
                state["day_page"] = 0
                _build_layout("Showing days 1–20.")
                return await interaction.response.edit_message(view=view)
            state["day"] = int(val)
            _build_layout("Unsaved changes — click Confirm to save.")
            await interaction.response.edit_message(view=view)

        day_select.callback = on_day_select
        container.add_item(discord.ui.ActionRow(day_select))

        month_options = [
            discord.SelectOption(label=MONTH_NAMES[m], value=str(m), default=(state["month"] == m))
            for m in range(1, 13)
        ]
        month_select = discord.ui.Select(
            placeholder="Select Month...",
            min_values=1,
            max_values=1,
            options=month_options,
        )

        async def on_month_select(interaction: discord.Interaction):
            state["month"] = int(month_select.values[0])
            _build_layout("Unsaved changes — click Confirm to save.")
            await interaction.response.edit_message(view=view)

        month_select.callback = on_month_select
        container.add_item(discord.ui.ActionRow(month_select))

        yp = max(0, min(_YEAR_TOTAL_PAGES - 1, state["year_page"]))
        start_idx = yp * _YEAR_PAGE_SIZE
        page_years = _YEARS_DESC[start_idx : start_idx + _YEAR_PAGE_SIZE]
        year_options = [
            discord.SelectOption(
                label="None (Optional — no birth year)",
                value="__none__",
                default=(state["year"] is None),
            )
        ]
        if yp > 0:
            prev_hi = _YEARS_DESC[(yp - 1) * _YEAR_PAGE_SIZE]
            prev_lo = _YEARS_DESC[yp * _YEAR_PAGE_SIZE - 1]
            year_options.append(discord.SelectOption(label=f"⬅️ Newer years ({prev_hi}–{prev_lo})", value="__prev__"))
        for y in page_years:
            year_options.append(discord.SelectOption(label=str(y), value=str(y), default=(state["year"] == y)))
        if yp < _YEAR_TOTAL_PAGES - 1:
            next_start = (yp + 1) * _YEAR_PAGE_SIZE
            next_hi = _YEARS_DESC[next_start]
            next_lo = _YEARS_DESC[min(len(_YEARS_DESC) - 1, next_start + _YEAR_PAGE_SIZE - 1)]
            year_options.append(discord.SelectOption(label=f"➡️ Older years ({next_hi}–{next_lo})", value="__next__"))

        year_select = discord.ui.Select(
            placeholder=f"Select Year ({page_years[0]}–{page_years[-1]}, optional)...",
            min_values=1,
            max_values=1,
            options=year_options,
        )

        async def on_year_select(interaction: discord.Interaction):
            val = year_select.values[0]
            if val == "__next__":
                state["year_page"] = min(_YEAR_TOTAL_PAGES - 1, state["year_page"] + 1)
                _build_layout("Loaded older years.")
                return await interaction.response.edit_message(view=view)
            if val == "__prev__":
                state["year_page"] = max(0, state["year_page"] - 1)
                _build_layout("Loaded newer years.")
                return await interaction.response.edit_message(view=view)
            state["year"] = None if val == "__none__" else int(val)
            _build_layout("Unsaved changes — click Confirm to save.")
            await interaction.response.edit_message(view=view)

        year_select.callback = on_year_select
        container.add_item(discord.ui.ActionRow(year_select))

        if state["tz_page"] == 0:
            tz_options = [
                discord.SelectOption(label=label, value=key, default=(state["timezone"] == key))
                for key, label, _, _ in TIMEZONE_POS_CHOICES
            ]
            tz_options.append(
                discord.SelectOption(label="➡️ UTC-01:00 to UTC-11:00 (Americas / Pacific)...", value="__neg__")
            )
            tz_placeholder = "Select Time Zone (UTC+00:00 to UTC+14:00)..."
        else:
            tz_options = [
                discord.SelectOption(label="⬅️ UTC+00:00 to UTC+14:00 (Europe / Asia / Oceania)...", value="__pos__")
            ]
            tz_options.extend(
                discord.SelectOption(label=label, value=key, default=(state["timezone"] == key))
                for key, label, _, _ in TIMEZONE_NEG_CHOICES
            )
            tz_placeholder = "Select Time Zone (UTC-01:00 to UTC-11:00)..."

        tz_select = discord.ui.Select(
            placeholder=tz_placeholder,
            min_values=1,
            max_values=1,
            options=tz_options,
        )

        async def on_tz_select(interaction: discord.Interaction):
            val = tz_select.values[0]
            if val == "__neg__":
                state["tz_page"] = 1
                _build_layout("Showing UTC-01:00 to UTC-11:00 time zones.")
                return await interaction.response.edit_message(view=view)
            if val == "__pos__":
                state["tz_page"] = 0
                _build_layout("Showing UTC+00:00 to UTC+14:00 time zones.")
                return await interaction.response.edit_message(view=view)
            state["timezone"] = val
            _build_layout("Unsaved changes — click Confirm to save.")
            await interaction.response.edit_message(view=view)

        tz_select.callback = on_tz_select
        container.add_item(discord.ui.ActionRow(tz_select))

        privacy_select = discord.ui.Select(
            placeholder="Select Privacy Setting...",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label="Show to other users",
                    value="show",
                    description="Visible on public commands like /calendar",
                    emoji=EMOJI_PUBLIC,
                    default=(not state["privacy"]),
                ),
                discord.SelectOption(
                    label="Hide from other users",
                    value="hide",
                    description="Hidden from other users (admins can still view)",
                    emoji=EMOJI_PRIVATE,
                    default=state["privacy"],
                ),
            ],
        )

        async def on_privacy_select(interaction: discord.Interaction):
            state["privacy"] = (privacy_select.values[0] == "hide")
            _build_layout("Unsaved changes — click Confirm to save.")
            await interaction.response.edit_message(view=view)

        privacy_select.callback = on_privacy_select
        container.add_item(discord.ui.ActionRow(privacy_select))

        # Standard order: Back (secondary), Exit (Red left) -> Confirm (Green right)
        back_btn = discord.ui.Button(label="← Back", style=discord.ButtonStyle.secondary)
        exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger)
        confirm_btn = discord.ui.Button(label="Confirm", style=discord.ButtonStyle.success)

        async def on_back(interaction: discord.Interaction):
            state["step"] = "choose"
            _build_layout()
            await interaction.response.edit_message(view=view)

        async def on_confirm(interaction: discord.Interaction):
            if view._locked:
                return
            if state["day"] is None or state["month"] is None:
                _build_layout("Please select both a Day and a Month first.", accent=ACCENT_WARNING)
                return await interaction.response.edit_message(view=view)
            view._locked = True
            ok, msg = await add_user_birthday(
                state["target_id"],
                state["day"],
                state["month"],
                state["year"],
                state["privacy"],
                state["timezone"],
            )
            if not ok:
                view._locked = False
                _build_layout(msg, accent=ACCENT_WARNING)
                return await interaction.response.edit_message(view=view)
            view.stop()
            _build_layout(msg, accent=ACCENT_SUCCESS, done=True)
            await interaction.response.edit_message(view=view)

        back_btn.callback = on_back
        exit_btn.callback = on_exit
        confirm_btn.callback = on_confirm
        container.add_item(discord.ui.ActionRow(back_btn, exit_btn, confirm_btn))
        view.add_item(container)

    _build_layout()
    return True, view


async def build_birthday_remove_panel(
    target_user_id: int,
    owner_id: int,
    footer_note: str | None = None,
) -> tuple[bool, discord.ui.LayoutView | str]:
    """Build an ephemeral Components V2 confirmation card with Exit (red) and Confirm (green) buttons."""
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    users_doc = await col.find_one({"_id": "users"}) or {}
    entry = users_doc.get("entries", {}).get(str(target_user_id))
    if not entry:
        return False, f"No birthday found for <@{target_user_id}>."

    day, month, year = int(entry["day"]), int(entry["month"]), entry.get("year")
    date_str = f"{day:02d}/{month:02d}/{year}" if year else f"{day:02d}/{month:02d}"

    view = OwnedLayoutView(owner_id=owner_id, timeout=180)
    container = discord.ui.Container(accent_color=ACCENT_PRIMARY)
    container.add_item(
        discord.ui.TextDisplay(
            f"## {EMOJI_DELETE} Remove Birthday\n"
            f"Are you sure you want to remove the saved birthday (`{date_str}`) for <@{target_user_id}>?\n"
            "Click **Confirm** to delete it or **Exit** to cancel."
        )
    )
    if footer_note:
        container.add_item(discord.ui.TextDisplay(f"-# {footer_note}"))
    container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

    # Standard order: Red left (Exit) -> Green right (Confirm)
    exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger)
    confirm_btn = discord.ui.Button(label="Confirm", style=discord.ButtonStyle.success)

    async def on_exit(interaction: discord.Interaction):
        view.stop()
        await interaction.response.edit_message(
            view=v2_card(
                f"Cancelled — birthday for <@{target_user_id}> was not removed.",
                title=f"## {EMOJI_DELETE} Remove Birthday",
                accent=ACCENT_MUTED,
            ),
        )

    async def on_confirm(interaction: discord.Interaction):
        if view._locked:
            return
        view._locked = True
        ok, msg = await remove_user_birthday(target_user_id)
        view.stop()
        await interaction.response.edit_message(
            view=v2_card(
                msg,
                title=f"## {EMOJI_DELETE} Remove Birthday",
                accent=ACCENT_SUCCESS if ok else ACCENT_DANGER,
            ),
        )

    exit_btn.callback = on_exit
    confirm_btn.callback = on_confirm
    container.add_item(discord.ui.ActionRow(exit_btn, confirm_btn))
    view.add_item(container)

    return True, view


def _messages_doc_id(guild_id: int | None) -> str:
    return f"messages:{guild_id}" if guild_id is not None else "messages"


async def _get_guild_messages(col, guild_id: int | None) -> list[str]:
    """Load a server's independent birthday wish list, falling back to legacy global messages if unmigrated."""
    if guild_id is not None:
        guild_doc = await col.find_one({"_id": _messages_doc_id(guild_id)})
        if guild_doc is not None:
            return list(guild_doc.get("list", []))
    legacy_doc = await col.find_one({"_id": "messages"})
    return list(legacy_doc.get("list", [])) if legacy_doc else []


async def _save_guild_messages(col, guild_id: int | None, messages: list[str]) -> None:
    doc_id = _messages_doc_id(guild_id)
    payload = {"list": messages}
    if guild_id is not None:
        payload["guild_id"] = guild_id
    await col.update_one({"_id": doc_id}, {"$set": payload}, upsert=True)


async def add_birthday_message(message: str, guild_id: int | None = None) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    cleaned = _normalize_wish_input(message)
    if not cleaned:
        return False, "Birthday wish cannot be empty."
    if len(cleaned) > MAX_WISH_LENGTH:
        return False, f"Birthday wish is too long (`{len(cleaned)}` chars). Maximum allowed is **{MAX_WISH_LENGTH}** characters."

    await ensure_birthday_sections()
    messages = await _get_guild_messages(col, guild_id)
    messages.append(cleaned)
    await _save_guild_messages(col, guild_id, messages)
    return True, f"Added birthday wish `#{len(messages)}` (`{len(cleaned)}/{MAX_WISH_LENGTH}` chars):\n> {cleaned}"


async def edit_birthday_message(index: int, message: str, guild_id: int | None = None) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    cleaned = _normalize_wish_input(message)
    if not cleaned:
        return False, "Birthday wish cannot be empty."
    if len(cleaned) > MAX_WISH_LENGTH:
        return False, f"Birthday wish is too long (`{len(cleaned)}` chars). Maximum allowed is **{MAX_WISH_LENGTH}** characters."

    await ensure_birthday_sections()
    messages = await _get_guild_messages(col, guild_id)
    if not messages:
        return False, "No custom birthday wishes are saved for this server yet."
    if index < 1 or index > len(messages):
        return False, f"Invalid wish number. Choose between `1` and `{len(messages)}`."

    old = messages[index - 1]
    messages[index - 1] = cleaned
    await _save_guild_messages(col, guild_id, messages)
    return True, f"Updated birthday wish `#{index}`:\n- **Before:** {old}\n- **After:** {cleaned}"


async def list_birthday_messages(guild_id: int | None = None) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    messages = await _get_guild_messages(col, guild_id)
    placeholders = "Placeholders: `{nickname}`, `{username}`, `{server}` • Use `\\n` for line breaks • Max " + f"`{MAX_WISH_LENGTH}` chars."

    if not messages:
        return True, (
            f"No custom birthday wishes saved for this server yet.\n"
            f"Default fallback:\n> {DEFAULT_CARD_WISH}\n\n-# {placeholders}"
        )

    lines = [f"`{idx}.` {msg}" for idx, msg in enumerate(messages, start=1)]
    lines.append(f"\n-# {placeholders}")
    return True, "\n".join(lines)


async def remove_birthday_message(index: int, guild_id: int | None = None) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    messages = await _get_guild_messages(col, guild_id)
    if not messages:
        return False, "No custom birthday wishes are saved for this server yet."
    if index < 1 or index > len(messages):
        return False, f"Invalid wish number. Choose between `1` and `{len(messages)}`."

    removed = messages.pop(index - 1)
    await _save_guild_messages(col, guild_id, messages)
    return True, f"Removed birthday wish `{index}`:\n> {removed}"


async def _select_or_reuse_wish(
    col,
    uid_str: str,
    user_entry: dict,
    year: int,
    messages: list[str],
    has_year: bool,
) -> str:
    """Select a random wish with equal probability and persist it so retries reuse the same wish."""
    if user_entry.get("last_wish_year") == year and user_entry.get("last_wish"):
        return str(user_entry["last_wish"])

    template = _pick_birthday_template(messages, has_year=has_year, default=DEFAULT_CARD_WISH)
    await col.update_one(
        {"_id": "users"},
        {
            "$set": {
                f"entries.{uid_str}.last_wish": template,
                f"entries.{uid_str}.last_wish_year": year,
            }
        },
    )
    return template


async def build_test_birthday_message(user: discord.User | discord.Member) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    guild_id = user.guild.id if isinstance(user, discord.Member) and user.guild else None
    messages = await _get_guild_messages(col, guild_id)
    users_doc = await col.find_one({"_id": "users"})

    user_entry = (users_doc.get("entries", {}) if users_doc else {}).get(str(user.id), {})
    birth_year = user_entry.get("year")
    template = _pick_birthday_template(messages, has_year=birth_year is not None, default=DEFAULT_CARD_WISH)
    now_ist = await get_ist_now()

    server_name = user.guild.name if isinstance(user, discord.Member) and user.guild else "the server"
    nickname = getattr(user, "nick", None) or user.display_name or user.name
    preview = format_birthday_message(
        template,
        user.mention,
        birth_year,
        now_ist.year,
        username=user.name,
        server_name=server_name,
        day=user_entry.get("day", now_ist.day),
        month=user_entry.get("month", now_ist.month),
        nickname=nickname,
    )
    return True, preview


async def build_test_birthday_card(
    user: discord.Member | discord.User,
    bot: discord.Client | None = None,
) -> tuple[bool, discord.File | None, str]:
    """Render a Birthday Wish Card PNG preview for /bday test, plus matching fallback text."""
    col = _get_collection()
    if col is None:
        return False, None, "Database is not connected."

    await ensure_birthday_sections()
    guild_id = user.guild.id if isinstance(user, discord.Member) and user.guild else None
    messages = await _get_guild_messages(col, guild_id)
    users_doc = await col.find_one({"_id": "users"})

    user_entry = (users_doc.get("entries", {}) if users_doc else {}).get(str(user.id), {})
    birth_year = user_entry.get("year")
    template = _pick_birthday_template(messages, has_year=birth_year is not None, default=DEFAULT_CARD_WISH)
    now_ist = await get_ist_now()

    day = int(user_entry.get("day", now_ist.day))
    month = int(user_entry.get("month", now_ist.month))
    server_name = user.guild.name if isinstance(user, discord.Member) and user.guild else "the server"
    nickname = getattr(user, "nick", None) or user.display_name or user.name

    wish_text = render_birthday_wish(
        template,
        nickname=nickname,
        username=user.name,
        server_name=server_name,
        birth_year=birth_year,
        current_year=now_ist.year,
        day=day,
        month=month,
    )
    fallback_text = format_birthday_message(
        template,
        user.mention,
        birth_year,
        now_ist.year,
        username=user.name,
        server_name=server_name,
        day=day,
        month=month,
        nickname=nickname,
    )

    try:
        from bot_functions.birthday_card import generate_birthday_card_bytes

        png_bytes = await generate_birthday_card_bytes(
            user,
            day=day,
            month=month,
            wish_text=wish_text,
            guild_id=guild_id,
            bot=bot,
        )
        card_file = discord.File(io.BytesIO(png_bytes), filename=f"birthday_{user.id}.png")
        return True, card_file, fallback_text
    except Exception as e:
        print(f"[BDAY] Birthday Wish Card test render failed for {user.id}: {e}")
        return True, None, fallback_text


# ==============================================================================
# SCHEDULER LOOP (CHECKS EVERY MINUTE PER USER TIME ZONE)
# ==============================================================================

@tasks.loop(minutes=1)
async def birthday_check_loop(client: discord.Client):
    col = _get_collection()
    if col is None:
        return

    now_utc = await get_utc_now()

    timer_doc = await col.find_one({"_id": "timer"}) or {}
    channel_doc = await col.find_one({"_id": "channel"}) or {}
    role_doc = await col.find_one({"_id": "role"}) or {}
    users_doc = await col.find_one({"_id": "users"}) or {}

    target_hour = timer_doc.get("hour", 0)
    target_minute = timer_doc.get("minute", 0)
    channel_ids = list(channel_doc.get("channel_ids") or [])
    if not channel_ids and channel_doc.get("channel_id"):
        channel_ids = [channel_doc["channel_id"]]
    role_id = role_doc.get("role_id")
    entries = users_doc.get("entries", {})

    if not entries:
        return

    channels = []
    guild = None
    for cid in channel_ids:
        try:
            ch = client.get_channel(cid) or await client.fetch_channel(cid)
            if ch is not None:
                channels.append(ch)
                if guild is None:
                    guild = getattr(ch, "guild", None)
        except Exception as e:
            print(f"[BDAY] Could not access birthday channel {cid}: {e}")

    if guild is None and client.guilds:
        guild = client.guilds[0]

    guild_id = guild.id if guild else None
    messages = await _get_guild_messages(col, guild_id)
    bday_role = guild.get_role(role_id) if (guild and role_id) else None

    # 1. Remove birthday role from anyone whose birthday is no longer today (in their timezone)
    for uid_str, data in entries.items():
        user_now = now_utc.astimezone(_resolve_tz(data.get("timezone")))
        if data.get("has_role") and not is_birthday_today(data["day"], data["month"], user_now):
            should_clear = True
            if guild and bday_role:
                try:
                    member = guild.get_member(int(uid_str)) or await guild.fetch_member(int(uid_str))
                    if bday_role in member.roles:
                        await member.remove_roles(bday_role, reason="Birthday ended")
                except discord.NotFound:
                    should_clear = True  # Member left server; clear stale flag
                except Exception as e:
                    should_clear = False
                    print(f"[BDAY] Could not remove birthday role from {uid_str} (will retry): {e}")
            if should_clear:
                await col.update_one({"_id": "users"}, {"$set": {f"entries.{uid_str}.has_role": False}})

    # 2. Celebrate each member's birthday once the configured ping time is reached in their timezone
    if not channels:
        return

    for uid_str, data in entries.items():
        user_now = now_utc.astimezone(_resolve_tz(data.get("timezone")))
        if (user_now.hour, user_now.minute) < (target_hour, target_minute):
            continue
        if not is_birthday_today(data["day"], data["month"], user_now):
            continue
        if data.get("last_celebrated_year") == user_now.year:
            continue

        member = None
        if guild is not None:
            try:
                member = guild.get_member(int(uid_str)) or await guild.fetch_member(int(uid_str))
            except Exception:
                member = None
            if member is None or member.bot:
                continue

        sent_channels: set[int] = (
            {int(cid) for cid in (data.get("celebrated_channels") or [])}
            if data.get("celebrated_channels_year") == user_now.year
            else set()
        )
        pending_channels = [ch for ch in channels if ch.id not in sent_channels]
        if not pending_channels:
            await col.update_one({"_id": "users"}, {"$set": {f"entries.{uid_str}.last_celebrated_year": user_now.year}})
            continue

        birth_year = data.get("year")
        template = await _select_or_reuse_wish(
            col,
            uid_str,
            data,
            user_now.year,
            messages,
            has_year=birth_year is not None,
        )
        mention = f"<@{uid_str}>"
        safe_mentions = discord.AllowedMentions(
            users=[member] if member is not None else False,
            roles=False,
            everyone=False,
        )

        nickname = (getattr(member, "nick", None) or member.display_name or member.name) if member else mention
        username = member.name if member else mention
        server_name = guild.name if guild else "the server"

        fallback_text = format_birthday_message(
            template,
            mention,
            birth_year,
            user_now.year,
            username=username,
            server_name=server_name,
            day=data["day"],
            month=data["month"],
            nickname=nickname,
        )

        # Attempt to render the Birthday Wish Card PNG; fall back cleanly to text if rendering fails
        png_bytes: bytes | None = None
        if member is not None:
            try:
                card_wish = render_birthday_wish(
                    template,
                    nickname=nickname,
                    username=username,
                    server_name=server_name,
                    birth_year=birth_year,
                    current_year=user_now.year,
                    day=int(data["day"]),
                    month=int(data["month"]),
                )
                from bot_functions.birthday_card import generate_birthday_card_bytes

                png_bytes = await generate_birthday_card_bytes(
                    member,
                    day=int(data["day"]),
                    month=int(data["month"]),
                    wish_text=card_wish,
                    guild_id=guild_id,
                    bot=client,
                )
            except Exception as e:
                print(f"[BDAY] Birthday Wish Card render failed for {uid_str}, falling back to text: {e}")
                png_bytes = None

        all_sent = True
        any_sent = bool(sent_channels)
        if png_bytes:
            for ch in pending_channels:
                card_file = discord.File(io.BytesIO(png_bytes), filename=f"birthday_{uid_str}.png")
                try:
                    await ch.send(
                        content=f"{EMOJI_BIRTHDAY} Happy Birthday {mention}!",
                        file=card_file,
                        allowed_mentions=safe_mentions,
                    )
                    sent_channels.add(ch.id)
                    any_sent = True
                except Exception as e:
                    all_sent = False
                    print(f"[BDAY] Failed to send birthday card for {uid_str} in {ch.id}: {e}")
                finally:
                    card_file.close()
        else:
            avatar_url = member.display_avatar.url if member and member.display_avatar else None
            announce_view = v2_card(
                fallback_text,
                title=f"## {EMOJI_BIRTHDAY} Happy Birthday!",
                accent=ACCENT_BIRTHDAY,
                thumbnail_url=avatar_url,
            )
            for ch in pending_channels:
                try:
                    await ch.send(view=announce_view, allowed_mentions=safe_mentions)
                    sent_channels.add(ch.id)
                    any_sent = True
                except Exception as e:
                    all_sent = False
                    print(f"[BDAY] Failed to send birthday message for {uid_str} in {ch.id}: {e}")

        if sent_channels:
            update_fields: dict[str, object] = {
                f"entries.{uid_str}.celebrated_channels": sorted(sent_channels),
                f"entries.{uid_str}.celebrated_channels_year": user_now.year,
            }
            if all_sent:
                update_fields[f"entries.{uid_str}.last_celebrated_year"] = user_now.year
            await col.update_one({"_id": "users"}, {"$set": update_fields})

        if any_sent and member and bday_role and not data.get("has_role"):
            try:
                if bday_role not in member.roles:
                    await member.add_roles(bday_role, reason="Happy Birthday!")
                await col.update_one({"_id": "users"}, {"$set": {f"entries.{uid_str}.has_role": True}})
            except Exception as e:
                print(f"[BDAY] Could not assign birthday role to {uid_str}: {e}")


birthday_check_loop.add_exception_type(PyMongoError)


def start_birthday_loop(client: discord.Client):
    if not birthday_check_loop.is_running():
        birthday_check_loop.start(client)

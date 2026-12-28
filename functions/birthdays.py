import asyncio
import calendar
import random
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import discord
import ntplib
from discord.ext import tasks

from functions.database import get_db
from functions.state import ClockState, transition

# India Standard Time (UTC+5:30)
IST = timezone(timedelta(hours=5, minutes=30))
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
NTP_RESYNC_SECONDS = 3600  # Re-sync internet clock once per hour

COLLECTION_NAME = "birthday"
DEFAULT_MESSAGE = "Happy Birthday {user}! 🎉"

# Sub-sections inside the "birthday" collection in MongoDB
DEFAULT_SECTIONS = {
    "messages": {"_id": "messages", "list": []},
    "timer": {"_id": "timer", "hour": 0, "minute": 0, "timezone": "IST"},
    "channel": {"_id": "channel", "channel_id": None},
    "role": {"_id": "role", "role_id": None},
    "users": {"_id": "users", "entries": {}},
}

_ntp_offset: float = 0.0
_last_ntp_sync: float = 0.0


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

    # Fallback if UDP port 123 (NTP) is blocked by ISP/firewall: read HTTPS Date header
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


async def sync_ntp_time() -> bool:
    """Sync time offset against internet NTP (with HTTPS fallback) without blocking the bot."""
    global _ntp_offset, _last_ntp_sync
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


async def get_ist_now() -> datetime:
    """Return current IST datetime using the cached NTP offset."""
    if _last_ntp_sync == 0.0 or (time.time() - _last_ntp_sync) >= NTP_RESYNC_SECONDS:
        await sync_ntp_time()
    return datetime.fromtimestamp(time.time() + _ntp_offset, tz=IST)


# ==============================================================================
# DATABASE SECTION INITIALIZATION & HELPERS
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

    # Backfill 'privacy': False on any existing user entries that don't have it yet
    users_doc = await col.find_one({"_id": "users"}) or {}
    entries = users_doc.get("entries", {})
    backfill = {
        f"entries.{uid}.privacy": False
        for uid, data in entries.items()
        if isinstance(data, dict) and "privacy" not in data
    }
    if backfill:
        await col.update_one({"_id": "users"}, {"$set": backfill})
        print(f"[BDAY] Backfilled 'privacy: False' on {len(backfill)} existing user(s).")

    if created:
        print(f"[BDAY] Created missing birthday DB sub-sections: {', '.join(created)}")
    else:
        print("[BDAY] All birthday DB sub-sections verified.")
    return True


MONTH_NAMES = [
    "", "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


def validate_birthday_date(day: int, month: int, year: int | None, today_ist: datetime) -> str | None:
    """Return an error string if the date is invalid or in the future, or None if valid."""
    if not (1 <= month <= 12):
        return "Month must be between 1 and 12."
    if year is not None and not (1900 <= year <= today_ist.year):
        return f"Birth year must be between 1900 and {today_ist.year}."

    # Use year 2000 (a leap year) when birth year is omitted so Feb 29 is allowed
    check_year = year if year is not None else 2000
    try:
        datetime(check_year, month, day)
    except ValueError:
        return f"`{day:02d}/{month:02d}` is not a valid calendar date."

    if year == today_ist.year and (month, day) > (today_ist.month, today_ist.day):
        return "That birthday date is in the future."

    return None


def _effective_date(day: int, month: int, year: int) -> datetime:
    """Return the date a birthday falls on in `year` (Feb 29 -> Feb 28 in non-leap years)."""
    if month == 2 and day == 29 and not calendar.isleap(year):
        return datetime(year, 2, 28, tzinfo=IST)
    return datetime(year, month, day, tzinfo=IST)


def days_until_birthday(day: int, month: int, today_ist: datetime) -> int:
    """Return days until next occurrence (0 if today), year-rollover safe."""
    today_floor = datetime(today_ist.year, today_ist.month, today_ist.day, tzinfo=IST)
    candidate = _effective_date(day, month, today_ist.year)
    if candidate < today_floor:
        candidate = _effective_date(day, month, today_ist.year + 1)
    return (candidate - today_floor).days


def is_birthday_today(day: int, month: int, today_ist: datetime) -> bool:
    """Check if (day, month) matches today in IST, celebrating Feb 29 on Feb 28 in non-leap years."""
    if month == 2 and day == 29 and not calendar.isleap(today_ist.year):
        return today_ist.month == 2 and today_ist.day == 28
    return today_ist.month == month and today_ist.day == day


def _pick_birthday_template(messages: list[str], has_year: bool) -> str:
    """Avoid picking {age}/{birthyear} templates for members who didn't save a birth year."""
    if not messages:
        return DEFAULT_MESSAGE
    if not has_year:
        safe = [m for m in messages if "{age}" not in m and "{birthyear}" not in m]
        return random.choice(safe) if safe else DEFAULT_MESSAGE
    return random.choice(messages)


def format_birthday_message(
    template: str,
    user_mention: str,
    birth_year: int | None,
    current_year: int,
    username: str = "",
    server_name: str = "",
    day: int | None = None,
    month: int | None = None,
) -> str:
    age_str = str(current_year - birth_year) if birth_year is not None else ""
    birthyear_str = str(birth_year) if birth_year is not None else ""
    date_str = f"{MONTH_NAMES[month]} {day}" if (day and month and 1 <= month <= 12) else ""
    text = (
        template.replace("{user}", user_mention)
        .replace("{username}", username or user_mention)
        .replace("{server}", server_name or "the server")
        .replace("{date}", date_str)
        .replace("{age}", age_str)
        .replace("{birthyear}", birthyear_str)
    )
    if user_mention not in text:
        text = f"{user_mention} {text}"
    return text


# ==============================================================================
# ADMIN & MEMBER CRUD FUNCTIONS
# ==============================================================================

async def add_user_birthday(
    user_id: int,
    day: int,
    month: int,
    year: int | None = None,
    privacy: bool | None = None,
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

    entry = {
        "day": day,
        "month": month,
        "year": year,
        "privacy": resolved_privacy,
        "last_celebrated_year": prev.get("last_celebrated_year") if (prev.get("day") == day and prev.get("month") == month) else None,
        "has_role": bool(prev.get("has_role", False)),
    }
    await col.update_one({"_id": "users"}, {"$set": {f"entries.{user_id}": entry}})

    date_text = f"{day:02d}/{month:02d}/{year}" if year else f"{day:02d}/{month:02d}"
    privacy_note = " (🔒 private — hidden from public user commands)" if resolved_privacy else ""
    return True, f"Saved birthday `{date_text}` for <@{user_id}>.{privacy_note}"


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


async def set_user_birthday_privacy(user_id: int, privacy: bool) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    users_doc = await col.find_one({"_id": "users"}) or {}
    entries = users_doc.get("entries", {})

    if str(user_id) not in entries:
        return False, "You don't have a saved birthday yet. Provide `day` and `month` to save it first."

    resolved_privacy = bool(privacy)
    await col.update_one({"_id": "users"}, {"$set": {f"entries.{user_id}.privacy": resolved_privacy}})
    status = "Private 🔒 (hidden from public user commands)" if resolved_privacy else "Public (visible to members)"
    return True, f"Updated your birthday privacy to **{status}**."


async def get_user_birthday(target_user_id: int, requester_id: int, is_admin: bool = False) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    users_doc = await col.find_one({"_id": "users"}) or {}
    entry = users_doc.get("entries", {}).get(str(target_user_id))

    if not entry:
        return False, f"No birthday saved for <@{target_user_id}>."

    is_private = bool(entry.get("privacy", False))
    if is_private and not is_admin and target_user_id != requester_id:
        return False, f"<@{target_user_id}>'s birthday is set to private."

    day, month, year = int(entry["day"]), int(entry["month"]), entry.get("year")
    now_ist = await get_ist_now()
    away = days_until_birthday(day, month, now_ist)
    away_text = "Today! 🎉" if away == 0 else ("Tomorrow!" if away == 1 else f"in {away} days")

    if is_admin or target_user_id == requester_id:
        date_str = f"{day:02d}/{month:02d}/{year}" if year else f"{day:02d}/{month:02d}"
        priv_str = "Private 🔒" if is_private else "Public"
        return True, f"🎂 <@{target_user_id}>'s birthday: `{date_str}` ({away_text}) • Privacy: **{priv_str}**"

    date_str = f"{calendar.month_name[month]} {day}"
    return True, f"🎂 <@{target_user_id}>'s birthday: **{date_str}** ({away_text})"


async def list_birthdays(is_admin: bool = False) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    users_doc = await col.find_one({"_id": "users"})
    entries = users_doc.get("entries", {}) if users_doc else {}

    if not entries:
        return True, "No birthdays saved yet."

    if not is_admin:
        entries = {uid: data for uid, data in entries.items() if not data.get("privacy", False)}
        if not entries:
            return True, "No public birthdays saved yet."

    now_ist = await get_ist_now()
    today_ord = (now_ist.month, now_ist.day)

    def sort_key(item):
        data = item[1]
        md = (data["month"], data["day"])
        # Upcoming dates this year first, then wrap around to next year
        return (0 if md >= today_ord else 1, md[0], md[1])

    sorted_items = sorted(entries.items(), key=sort_key)
    lines = []
    for uid, data in sorted_items:
        day, month, year = data["day"], data["month"], data.get("year")
        if is_admin:
            date_str = f"{day:02d}/{month:02d}/{year}" if year else f"{day:02d}/{month:02d}"
            priv_tag = " 🔒" if data.get("privacy", False) else ""
            lines.append(f"• <@{uid}> — `{date_str}`{priv_tag}")
        else:
            date_str = f"{day:02d}/{month:02d}"
            lines.append(f"• <@{uid}> — `{date_str}`")

    return True, "**Saved Birthdays (upcoming first):**\n" + "\n".join(lines)


async def build_birthday_calendar(guild: discord.Guild, within_days: int = 30) -> tuple[bool, discord.Embed | str]:
    """Public upcoming birthdays embed (never exposes birth years)."""
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    users_doc = await col.find_one({"_id": "users"}) or {}
    entries = users_doc.get("entries", {})

    within_days = max(1, min(365, int(within_days)))
    now_ist = await get_ist_now()

    upcoming = []
    for uid_str, data in entries.items():
        if data.get("privacy", False):
            continue
        day, month = int(data["day"]), int(data["month"])
        away = days_until_birthday(day, month, now_ist)
        if away <= within_days:
            upcoming.append((away, month, day, int(uid_str)))

    upcoming.sort()
    embed = discord.Embed(
        title=f"🎂 Upcoming Birthdays (Next {within_days} Days)",
        color=discord.Color.magenta(),
    )

    if not upcoming:
        embed.description = f"No birthdays in the next **{within_days}** days."
        return True, embed

    lines = []
    for away, month, day, uid in upcoming[:25]:
        member = guild.get_member(uid)
        who = member.mention if member else f"<@{uid}>"
        date_label = f"{MONTH_NAMES[month]} {day}"
        if away == 0:
            when = "🎉 **Today!**"
        elif away == 1:
            when = "Tomorrow"
        else:
            when = f"in {away} days"
        lines.append(f"• {who} — **{date_label}** ({when})")

    embed.description = "\n".join(lines)
    if len(upcoming) > 25:
        embed.set_footer(text=f"Showing first 25 of {len(upcoming)} upcoming birthdays")
    else:
        embed.set_footer(text=f"{len(upcoming)} upcoming birthday(s)")
    return True, embed


async def set_birthday_channel(channel_id: int) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    await col.update_one({"_id": "channel"}, {"$set": {"channel_id": channel_id}})
    return True, f"Birthday announcement channel set to <#{channel_id}>."


async def set_birthday_time(hour: int, minute: int) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return False, "Enter a valid 24-hour time (hour `0–23`, minute `0–59`)."

    await ensure_birthday_sections()
    await col.update_one({"_id": "timer"}, {"$set": {"hour": hour, "minute": minute, "timezone": "IST"}})
    return True, f"Birthday ping time set to `{hour:02d}:{minute:02d} IST`."


async def set_birthday_role(role_id: int | None) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    await col.update_one({"_id": "role"}, {"$set": {"role_id": role_id}})
    if role_id is None:
        return True, "Cleared the birthday role."
    return True, f"Birthday role set to <@&{role_id}>."


async def add_birthday_message(message: str) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    await col.update_one({"_id": "messages"}, {"$push": {"list": message}})
    return True, f"Added birthday message:\n> {message}"


async def list_birthday_messages() -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    doc = await col.find_one({"_id": "messages"})
    messages = doc.get("list", []) if doc else []

    if not messages:
        return True, f"No custom messages saved yet. Default fallback:\n> {DEFAULT_MESSAGE}"

    lines = [f"`{idx}.` {msg}" for idx, msg in enumerate(messages, start=1)]
    return True, "**Saved Birthday Messages:**\n" + "\n".join(lines)


async def remove_birthday_message(index: int) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    doc = await col.find_one({"_id": "messages"})
    messages = doc.get("list", []) if doc else []

    if index < 1 or index > len(messages):
        return False, f"Invalid message number. Choose between `1` and `{len(messages)}`."

    removed = messages.pop(index - 1)
    await col.update_one({"_id": "messages"}, {"$set": {"list": messages}})
    return True, f"Removed message `{index}`:\n> {removed}"


async def build_test_birthday_message(user: discord.User | discord.Member) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    msg_doc = await col.find_one({"_id": "messages"})
    users_doc = await col.find_one({"_id": "users"})

    messages = msg_doc.get("list", []) if msg_doc else []
    user_entry = (users_doc.get("entries", {}) if users_doc else {}).get(str(user.id), {})
    birth_year = user_entry.get("year")
    template = _pick_birthday_template(messages, has_year=birth_year is not None)
    now_ist = await get_ist_now()

    server_name = user.guild.name if isinstance(user, discord.Member) and user.guild else "the server"
    preview = format_birthday_message(
        template,
        user.mention,
        birth_year,
        now_ist.year,
        username=user.display_name,
        server_name=server_name,
        day=user_entry.get("day", now_ist.day),
        month=user_entry.get("month", now_ist.month),
    )
    return True, f"**Birthday Preview:**\n{preview}"


# ==============================================================================
# DAILY SCHEDULER LOOP (CHECKS EVERY MINUTE IN IST)
# ==============================================================================

@tasks.loop(minutes=1)
async def birthday_check_loop(client: discord.Client):
    col = _get_collection()
    if col is None:
        return

    now_ist = await get_ist_now()

    timer_doc = await col.find_one({"_id": "timer"}) or {}
    channel_doc = await col.find_one({"_id": "channel"}) or {}
    role_doc = await col.find_one({"_id": "role"}) or {}
    messages_doc = await col.find_one({"_id": "messages"}) or {}
    users_doc = await col.find_one({"_id": "users"}) or {}

    target_hour = timer_doc.get("hour", 0)
    target_minute = timer_doc.get("minute", 0)
    channel_id = channel_doc.get("channel_id")
    role_id = role_doc.get("role_id")
    messages = messages_doc.get("list", [])
    entries = users_doc.get("entries", {})

    if not entries:
        return

    channel = None
    guild = None
    if channel_id:
        try:
            channel = client.get_channel(channel_id) or await client.fetch_channel(channel_id)
            guild = getattr(channel, "guild", None)
        except Exception as e:
            print(f"[BDAY] Could not access birthday channel {channel_id}: {e}")

    if guild is None and client.guilds:
        guild = client.guilds[0]

    bday_role = guild.get_role(role_id) if (guild and role_id) else None

    # 1. Remove birthday role from anyone whose birthday is no longer today
    for uid_str, data in entries.items():
        if data.get("has_role") and not is_birthday_today(data["day"], data["month"], now_ist):
            if guild and bday_role:
                try:
                    member = guild.get_member(int(uid_str)) or await guild.fetch_member(int(uid_str))
                    if bday_role in member.roles:
                        await member.remove_roles(bday_role, reason="Birthday ended")
                except Exception as e:
                    print(f"[BDAY] Could not remove birthday role from {uid_str}: {e}")
            await col.update_one({"_id": "users"}, {"$set": {f"entries.{uid_str}.has_role": False}})

    # 2. Celebrate today's birthdays once the configured IST time is reached
    if (now_ist.hour, now_ist.minute) < (target_hour, target_minute):
        return

    for uid_str, data in entries.items():
        if not is_birthday_today(data["day"], data["month"], now_ist):
            continue
        if data.get("last_celebrated_year") == now_ist.year:
            continue

        # Atomic claim BEFORE sending so restarts can never double-post
        claim_res = await col.update_one(
            {"_id": "users", f"entries.{uid_str}.last_celebrated_year": {"$ne": now_ist.year}},
            {"$set": {f"entries.{uid_str}.last_celebrated_year": now_ist.year}},
        )
        if claim_res.modified_count == 0:
            continue

        birth_year = data.get("year")
        template = _pick_birthday_template(messages, has_year=birth_year is not None)
        mention = f"<@{uid_str}>"
        member = None
        if guild:
            try:
                member = guild.get_member(int(uid_str)) or await guild.fetch_member(int(uid_str))
            except Exception:
                member = None

        text = format_birthday_message(
            template,
            mention,
            birth_year,
            now_ist.year,
            username=member.display_name if member else mention,
            server_name=guild.name if guild else "the server",
            day=data["day"],
            month=data["month"],
        )

        if channel is not None:
            try:
                await channel.send(text)
            except Exception as e:
                print(f"[BDAY] Failed to send birthday message for {uid_str}: {e}")

        has_role = False
        if member and bday_role:
            try:
                if bday_role not in member.roles:
                    await member.add_roles(bday_role, reason="Happy Birthday!")
                has_role = True
            except Exception as e:
                print(f"[BDAY] Could not assign birthday role to {uid_str}: {e}")

        if has_role:
            await col.update_one({"_id": "users"}, {"$set": {f"entries.{uid_str}.has_role": True}})


def start_birthday_loop(client: discord.Client):
    if not birthday_check_loop.is_running():
        birthday_check_loop.start(client)

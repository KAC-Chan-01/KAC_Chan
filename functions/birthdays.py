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
    """Return an error string if the date is invalid, or None if valid."""
    if not (1 <= month <= 12):
        return "Month must be between 1 and 12."
    max_year = max(today_ist.year, 2027)
    if year is not None and not (1900 <= year <= max_year):
        return f"Birth year must be between 1900 and {max_year}."

    # Use year 2000 (a leap year) when birth year is omitted so Feb 29 is allowed
    check_year = year if year is not None else 2000
    try:
        datetime(check_year, month, day)
    except ValueError:
        return f"`{day:02d}/{month:02d}` is not a valid calendar date."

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
    today_floor = datetime(now_ist.year, now_ist.month, now_ist.day, tzinfo=IST)
    next_bday = _effective_date(day, month, now_ist.year)
    if next_bday < today_floor:
        next_bday = _effective_date(day, month, now_ist.year + 1)

    next_ts = int(next_bday.timestamp())
    msg = f"🎂 <@{target_user_id}>'s birthday is on <t:{next_ts}:D> <t:{next_ts}:R>."

    if is_admin or target_user_id == requester_id:
        priv_str = "Private 🔒" if is_private else "Public"
        sub = f"-# Privacy: **{priv_str}**"
        if year is not None:
            sub += f" • Born: **{int(year)}**"
        msg += f"\n{sub}"

    return True, msg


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

    today_floor = datetime(now_ist.year, now_ist.month, now_ist.day, tzinfo=IST)
    lines = []
    for away, month, day, uid in upcoming[:25]:
        member = guild.get_member(uid)
        who = member.mention if member else f"<@{uid}>"
        next_bday = _effective_date(day, month, now_ist.year)
        if next_bday < today_floor:
            next_bday = _effective_date(day, month, now_ist.year + 1)
        next_ts = int(next_bday.timestamp())
        lines.append(f"• {who} — <t:{next_ts}:D> <t:{next_ts}:R>")

    embed.description = "\n".join(lines)
    if len(upcoming) > 25:
        embed.set_footer(text=f"Showing first 25 of {len(upcoming)} upcoming birthdays")
    else:
        embed.set_footer(text=f"{len(upcoming)} upcoming birthday(s)")
    return True, embed


def _format_hour_12h(hour: int) -> str:
    if hour == 0:
        return "00:00 AM (Midnight)"
    if hour < 12:
        return f"{hour:02d}:00 AM"
    if hour == 12:
        return "12:00 PM (Noon)"
    return f"{hour - 12:02d}:00 PM"


async def set_birthday_channel(channel_id: int) -> tuple[bool, str]:
    col = _get_collection()
    if col is None:
        return False, "Database is not connected."

    await ensure_birthday_sections()
    await col.update_one({"_id": "channel"}, {"$set": {"channel_id": channel_id, "channel_ids": [channel_id]}})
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


async def build_birthday_config_panel() -> tuple[bool, tuple[discord.Embed, discord.ui.View] | str]:
    """Build an ephemeral interactive setup panel for birthday channels, role, and ping time."""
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

    def _make_embed(status_note: str | None = None, color: discord.Color = discord.Color.blurple()) -> discord.Embed:
        ch_text = f"<#{state['channel_ids'][0]}>" if state["channel_ids"] else "*Not set*"
        role_text = f"<@&{state['role_id']}>" if state["role_id"] else "*None*"
        time_text = f"`{_format_hour_12h(state['hour'])}` (`{state['hour']:02d}:00 IST`)"
        embed = discord.Embed(
            title="🎂 Birthday Settings",
            description="Choose the announcement channel, birthday role, and ping time below, then click **Confirm** to save.",
            color=color,
        )
        embed.add_field(name="Announcement Channel", value=ch_text, inline=False)
        embed.add_field(name="Birthday Role (1 max)", value=role_text, inline=True)
        embed.add_field(name="Ping Time (IST)", value=time_text, inline=True)
        if status_note:
            embed.set_footer(text=status_note)
        return embed

    view = discord.ui.View(timeout=300)

    # Row 0: Channel single-select
    ch_kwargs = {
        "placeholder": "Select announcement channel...",
        "channel_types": [discord.ChannelType.text, discord.ChannelType.news],
        "min_values": 0,
        "max_values": 1,
        "row": 0,
    }
    try:
        ch_select = discord.ui.ChannelSelect(
            **ch_kwargs,
            default_values=[discord.Object(id=saved_channels[0])] if saved_channels else [],
        )
    except TypeError:
        ch_select = discord.ui.ChannelSelect(**ch_kwargs)

    async def on_channel_select(interaction: discord.Interaction):
        state["channel_ids"] = [ch_select.values[0].id] if ch_select.values else []
        await interaction.response.edit_message(embed=_make_embed("Unsaved changes — click Confirm to save."), view=view)

    ch_select.callback = on_channel_select
    view.add_item(ch_select)

    # Row 1: Role single-select
    role_kwargs = {
        "placeholder": "Select 1 birthday role (optional)...",
        "min_values": 0,
        "max_values": 1,
        "row": 1,
    }
    try:
        role_select = discord.ui.RoleSelect(
            **role_kwargs,
            default_values=[discord.Object(id=saved_role)] if saved_role else [],
        )
    except TypeError:
        role_select = discord.ui.RoleSelect(**role_kwargs)

    async def on_role_select(interaction: discord.Interaction):
        state["role_id"] = role_select.values[0].id if role_select.values else None
        await interaction.response.edit_message(embed=_make_embed("Unsaved changes — click Confirm to save."), view=view)

    role_select.callback = on_role_select
    view.add_item(role_select)

    # Row 2: Time select (00:00 AM to 11:00 PM in 1-hour intervals, 24 options)
    time_options = [
        discord.SelectOption(
            label=_format_hour_12h(h),
            value=str(h),
            description=f"{h:02d}:00 IST",
            default=(h == saved_hour),
        )
        for h in range(24)
    ]
    time_select = discord.ui.Select(
        placeholder="Select birthday ping time (IST)...",
        min_values=1,
        max_values=1,
        options=time_options,
        row=2,
    )

    async def on_time_select(interaction: discord.Interaction):
        chosen = int(time_select.values[0])
        state["hour"] = chosen
        for opt in time_select.options:
            opt.default = (int(opt.value) == chosen)
        await interaction.response.edit_message(embed=_make_embed("Unsaved changes — click Confirm to save."), view=view)

    time_select.callback = on_time_select
    view.add_item(time_select)

    # Row 3: Confirm (green) and Exit (red) buttons
    confirm_btn = discord.ui.Button(label="Confirm", style=discord.ButtonStyle.success, row=3)
    exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger, row=3)

    async def on_confirm(interaction: discord.Interaction):
        ok, msg = await save_birthday_config(state["channel_ids"], state["role_id"], state["hour"])
        for item in view.children:
            item.disabled = True
        view.stop()
        color = discord.Color.green() if ok else discord.Color.red()
        await interaction.response.edit_message(embed=_make_embed(msg, color=color), view=view)

    async def on_exit(interaction: discord.Interaction):
        for item in view.children:
            item.disabled = True
        view.stop()
        await interaction.response.edit_message(
            embed=_make_embed("Exited without saving changes.", color=discord.Color.light_grey()),
            view=view,
        )

    confirm_btn.callback = on_confirm
    exit_btn.callback = on_exit
    view.add_item(confirm_btn)
    view.add_item(exit_btn)

    return True, (_make_embed(), view)


_YEARS_DESC = list(range(2027, 1899, -1))
_YEAR_PAGE_SIZE = 22
_YEAR_TOTAL_PAGES = (len(_YEARS_DESC) + _YEAR_PAGE_SIZE - 1) // _YEAR_PAGE_SIZE


async def build_birthday_modify_panel(
    invoker_id: int,
    is_admin: bool = False,
) -> tuple[bool, tuple[discord.Embed, discord.ui.View] | str]:
    """Build an ephemeral dynamic Add/Modify birthday panel with Day/Month/Year/Privacy dropdowns."""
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
        "privacy": False,
        "day_page": 0,
        "year_page": 0,
    }

    def _load_target_into_state(uid: int) -> bool:
        entry = entries.get(str(uid))
        if entry:
            state["day"] = int(entry["day"])
            state["month"] = int(entry["month"])
            state["year"] = int(entry["year"]) if entry.get("year") is not None else None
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
        state["privacy"] = False
        state["day_page"] = 0
        state["year_page"] = 0
        return False

    def _make_embed(status_note: str | None = None, color: discord.Color = discord.Color.blurple()) -> discord.Embed:
        target_mention = f"<@{state['target_id']}>"
        if state["step"] == "choose":
            has_existing = str(state["target_id"]) in entries
            status_txt = "Saved ✅" if has_existing else "Not set yet"
            embed = discord.Embed(
                title="🎂 Birthday Modify",
                description=(
                    "Choose **Add Birthday** or **Modify Birthday** below."
                    + ("\n*(Admins can also pick another member from the user dropdown.)*" if is_admin else "")
                ),
                color=color,
            )
            embed.add_field(name="Target User", value=f"{target_mention} ({status_txt})", inline=False)
        else:
            mode_label = "Add Birthday" if state["mode"] == "add" else "Modify Birthday"
            day_str = f"`{state['day']:02d}`" if state["day"] is not None else "*Not selected*"
            month_str = f"`{MONTH_NAMES[state['month']]}`" if state["month"] is not None else "*Not selected*"
            year_str = f"`{state['year']}`" if state["year"] is not None else "*None (Optional)*"
            priv_str = "Hide from other users 🔒" if state["privacy"] else "Show to other users 👁️"
            embed = discord.Embed(
                title=f"🎂 {mode_label}",
                description=f"Setting birthday for {target_mention}. Select **Day**, **Month**, optional **Year**, and **Privacy**, then click **Confirm**.",
                color=color,
            )
            embed.add_field(name="Day", value=day_str, inline=True)
            embed.add_field(name="Month", value=month_str, inline=True)
            embed.add_field(name="Year (Optional)", value=year_str, inline=True)
            embed.add_field(name="Privacy", value=priv_str, inline=False)

        if status_note:
            embed.set_footer(text=status_note)
        return embed

    view = discord.ui.View(timeout=300)

    async def on_exit(interaction: discord.Interaction):
        for item in view.children:
            item.disabled = True
        view.stop()
        await interaction.response.edit_message(
            embed=_make_embed("Exited without saving changes.", color=discord.Color.light_grey()),
            view=view,
        )

    def _rebuild_view():
        view.clear_items()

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
                        emoji="➕",
                    ),
                    discord.SelectOption(
                        label="Modify Birthday",
                        value="modify",
                        description="Update an existing birthday or privacy setting",
                        emoji="✏️",
                    ),
                ],
                row=0,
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
                _rebuild_view()
                await interaction.response.edit_message(embed=_make_embed(note), view=view)

            mode_select.callback = on_mode_select
            view.add_item(mode_select)

            if is_admin:
                user_select = discord.ui.UserSelect(
                    placeholder="Admin: select another member (optional, defaults to you)...",
                    min_values=0,
                    max_values=1,
                    row=1,
                )

                async def on_user_select(interaction: discord.Interaction):
                    state["target_id"] = user_select.values[0].id if user_select.values else invoker_id
                    await interaction.response.edit_message(embed=_make_embed(), view=view)

                user_select.callback = on_user_select
                view.add_item(user_select)
                exit_row = 2
            else:
                exit_row = 1

            exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger, row=exit_row)
            exit_btn.callback = on_exit
            view.add_item(exit_btn)
            return

        # --- FORM STEP (Rows 0–4) ---
        # Row 0: Day dropdown (paginated 1-20 / 21-31 to stay within Discord's 25-option cap)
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
            row=0,
        )

        async def on_day_select(interaction: discord.Interaction):
            val = day_select.values[0]
            if val == "__next__":
                state["day_page"] = 1
                _rebuild_view()
                return await interaction.response.edit_message(embed=_make_embed("Showing days 21–31."), view=view)
            if val == "__prev__":
                state["day_page"] = 0
                _rebuild_view()
                return await interaction.response.edit_message(embed=_make_embed("Showing days 1–20."), view=view)
            state["day"] = int(val)
            _rebuild_view()
            await interaction.response.edit_message(embed=_make_embed("Unsaved changes — click Confirm to save."), view=view)

        day_select.callback = on_day_select
        view.add_item(day_select)

        # Row 1: Month dropdown (January–December)
        month_options = [
            discord.SelectOption(label=MONTH_NAMES[m], value=str(m), default=(state["month"] == m))
            for m in range(1, 13)
        ]
        month_select = discord.ui.Select(
            placeholder="Select Month...",
            min_values=1,
            max_values=1,
            options=month_options,
            row=1,
        )

        async def on_month_select(interaction: discord.Interaction):
            state["month"] = int(month_select.values[0])
            _rebuild_view()
            await interaction.response.edit_message(embed=_make_embed("Unsaved changes — click Confirm to save."), view=view)

        month_select.callback = on_month_select
        view.add_item(month_select)

        # Row 2: Year dropdown (optional, 2027 down to 1900 in descending order, 22 per page)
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
            row=2,
        )

        async def on_year_select(interaction: discord.Interaction):
            val = year_select.values[0]
            if val == "__next__":
                state["year_page"] = min(_YEAR_TOTAL_PAGES - 1, state["year_page"] + 1)
                _rebuild_view()
                return await interaction.response.edit_message(embed=_make_embed("Loaded older years."), view=view)
            if val == "__prev__":
                state["year_page"] = max(0, state["year_page"] - 1)
                _rebuild_view()
                return await interaction.response.edit_message(embed=_make_embed("Loaded newer years."), view=view)
            state["year"] = None if val == "__none__" else int(val)
            _rebuild_view()
            await interaction.response.edit_message(embed=_make_embed("Unsaved changes — click Confirm to save."), view=view)

        year_select.callback = on_year_select
        view.add_item(year_select)

        # Row 3: Privacy dropdown (Show / Hide)
        privacy_select = discord.ui.Select(
            placeholder="Select Privacy Setting...",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label="Show to other users",
                    value="show",
                    description="Visible on public commands like /birthday_calendar",
                    emoji="👁️",
                    default=(not state["privacy"]),
                ),
                discord.SelectOption(
                    label="Hide from other users",
                    value="hide",
                    description="Hidden from other users (admins can still view)",
                    emoji="🔒",
                    default=state["privacy"],
                ),
            ],
            row=3,
        )

        async def on_privacy_select(interaction: discord.Interaction):
            state["privacy"] = (privacy_select.values[0] == "hide")
            _rebuild_view()
            await interaction.response.edit_message(embed=_make_embed("Unsaved changes — click Confirm to save."), view=view)

        privacy_select.callback = on_privacy_select
        view.add_item(privacy_select)

        # Row 4: Confirm (green), Exit (red), Back (grey)
        confirm_btn = discord.ui.Button(label="Confirm", style=discord.ButtonStyle.success, row=4)
        exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger, row=4)
        back_btn = discord.ui.Button(label="← Back", style=discord.ButtonStyle.secondary, row=4)

        async def on_confirm(interaction: discord.Interaction):
            if state["day"] is None or state["month"] is None:
                return await interaction.response.edit_message(
                    embed=_make_embed("Please select both a Day and a Month first.", color=discord.Color.orange()),
                    view=view,
                )
            ok, msg = await add_user_birthday(
                state["target_id"],
                state["day"],
                state["month"],
                state["year"],
                state["privacy"],
            )
            if not ok:
                return await interaction.response.edit_message(
                    embed=_make_embed(msg, color=discord.Color.orange()),
                    view=view,
                )
            for item in view.children:
                item.disabled = True
            view.stop()
            await interaction.response.edit_message(
                embed=_make_embed(msg, color=discord.Color.green()),
                view=view,
            )

        async def on_back(interaction: discord.Interaction):
            state["step"] = "choose"
            _rebuild_view()
            await interaction.response.edit_message(embed=_make_embed(), view=view)

        confirm_btn.callback = on_confirm
        exit_btn.callback = on_exit
        back_btn.callback = on_back
        view.add_item(confirm_btn)
        view.add_item(exit_btn)
        view.add_item(back_btn)

    _rebuild_view()
    return True, (_make_embed(), view)


async def build_birthday_remove_panel(
    target_user_id: int,
    footer_note: str | None = None,
) -> tuple[bool, tuple[discord.Embed, discord.ui.View] | str]:
    """Build an ephemeral confirmation embed with Exit (red) and Confirm (green) buttons to remove a birthday."""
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

    def _make_embed(description: str, color: discord.Color, note: str | None = None) -> discord.Embed:
        embed = discord.Embed(
            title="🗑️ Remove Birthday",
            description=description,
            color=color,
        )
        if note:
            embed.set_footer(text=note)
        return embed

    prompt_desc = (
        f"Are you sure you want to remove the saved birthday (`{date_str}`) for <@{target_user_id}>?\n"
        "Click **Confirm** to delete it or **Exit** to cancel."
    )

    view = discord.ui.View(timeout=180)
    exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger, row=0)
    confirm_btn = discord.ui.Button(label="Confirm", style=discord.ButtonStyle.success, row=0)

    async def on_exit(interaction: discord.Interaction):
        for item in view.children:
            item.disabled = True
        view.stop()
        await interaction.response.edit_message(
            embed=_make_embed(
                f"Cancelled — birthday for <@{target_user_id}> was not removed.",
                color=discord.Color.light_grey(),
            ),
            view=view,
        )

    async def on_confirm(interaction: discord.Interaction):
        ok, msg = await remove_user_birthday(target_user_id)
        for item in view.children:
            item.disabled = True
        view.stop()
        color = discord.Color.green() if ok else discord.Color.red()
        await interaction.response.edit_message(
            embed=_make_embed(msg, color=color),
            view=view,
        )

    exit_btn.callback = on_exit
    confirm_btn.callback = on_confirm
    view.add_item(exit_btn)
    view.add_item(confirm_btn)

    return True, (_make_embed(prompt_desc, color=discord.Color.blurple(), note=footer_note), view)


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
    channel_ids = list(channel_doc.get("channel_ids") or [])
    if not channel_ids and channel_doc.get("channel_id"):
        channel_ids = [channel_doc["channel_id"]]
    role_id = role_doc.get("role_id")
    messages = messages_doc.get("list", [])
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

        for ch in channels:
            try:
                await ch.send(text)
            except Exception as e:
                print(f"[BDAY] Failed to send birthday message for {uid_str} in {ch.id}: {e}")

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

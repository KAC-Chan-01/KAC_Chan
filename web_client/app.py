"""FastAPI + HTMX + Alpine.js + Tailwind CSS + SSE Web Dashboard for KAC Chan.

Serves directly on 127.0.0.1:8080 behind Cloudflare Tunnel (cloudflared).
In-app MFA is intentionally omitted for now; Cloudflare Zero Trust handles Layer 1 access.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from shared_functions.bridge import call_bot_action, close_bridge_client, fetch_card_preview
from shared_functions.curves import MAX_ADMIN_XP_ADJUST
from shared_functions.database import close_db, connect_db
from web_client import data

BASE_DIR = Path(__file__).resolve().parent.parent
WEB_DIR = Path(__file__).resolve().parent
env_file = BASE_DIR / ".env" if (BASE_DIR / ".env").exists() else BASE_DIR / "token.env"
load_dotenv(env_file)

MONGO_URI = os.getenv("MONGO_URI", "").strip()
MONGO_DB = os.getenv("MONGO_DB", "kac_chan").strip() or "kac_chan"
DEFAULT_OPERATOR = os.getenv("WEB_OPERATOR", "Admin").strip() or "Admin"

PAGE_META = {
    "dashboard": ("Dashboard", "layout-dashboard"),
    "levels": ("Leveling", "chart-no-axes-combined"),
    "curves": ("Level curves", "chart-spline"),
    "boosts": ("Multipliers", "zap"),
    "rewards": ("Role rewards", "gift"),
    "leaderboard": ("Leaderboard", "trophy"),
    "roles": ("Self roles", "tags"),
    "birthdays": ("Birthdays", "cake"),
    "members": ("Members", "users"),
    "cards": ("Rank cards", "id-card"),
    "honey": ("Honeypot", "shield-check"),
    "persona": ("Bot presence", "radio"),
    "watcher": ("Server watcher", "eye"),
    "say": ("Send message", "send"),
    "commands": ("Slash commands", "command"),
    "status": ("System status", "activity"),
    "history": ("Activity log", "history"),
    "changelog": ("Changelog", "file-text"),
}

NAV_GROUPS = [
    ("Leveling", "chart-no-axes-combined", ["levels", "curves", "boosts", "rewards", "leaderboard"]),
    ("Community", "users", ["members", "roles", "birthdays", "cards", "honey"]),
    ("System", "settings", ["watcher", "persona", "commands", "say", "status", "history"]),
]


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await connect_db(MONGO_URI, MONGO_DB)
    yield
    await close_bridge_client()
    await close_db()


class _SelectiveGZipMiddleware:
    """Compress HTML/JSON/static responses while leaving SSE (/events) unbuffered."""

    def __init__(self, app_asgi, minimum_size: int = 512) -> None:
        self.app = app_asgi
        self.gzip = GZipMiddleware(app_asgi, minimum_size=minimum_size)

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("path") == "/events":
            await self.app(scope, receive, send)
            return
        await self.gzip(scope, receive, send)


ALLOWED_ORIGINS = {o.strip().rstrip("/") for o in os.getenv("WEB_ORIGINS", "").split(",") if o.strip()}

app = FastAPI(title="KAC Chan Dashboard", lifespan=lifespan)
app.add_middleware(_SelectiveGZipMiddleware, minimum_size=512)


@app.middleware("http")
async def _origin_check(request: Request, call_next):
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("origin", "").strip().rstrip("/")
        if ALLOWED_ORIGINS:
            ok = origin in ALLOWED_ORIGINS
        else:
            ok = bool(origin) and urlsplit(origin).netloc == request.headers.get("host")
        if not ok:
            return Response(
                "Blocked: unexpected origin",
                status_code=403,
                headers=_toast_headers("Request blocked: unexpected origin.", True),
            )
    return await call_next(request)


@app.middleware("http")
async def _static_cache_headers(request: Request, call_next):
    response = await call_next(request)
    if request.url.path.startswith("/static/") and response.status_code == 200:
        response.headers.setdefault("Cache-Control", "public, max-age=604800")
    return response


@app.exception_handler(data.InputError)
async def _handle_input_error(_request: Request, exc: data.InputError):
    msg = str(exc) or "Invalid input."
    return Response(msg, status_code=400, headers=_toast_headers(msg, True))


@app.exception_handler(RequestValidationError)
async def _handle_validation_error(_request: Request, exc: RequestValidationError):
    errs = exc.errors()
    if errs:
        loc = " ".join(str(p) for p in errs[0].get("loc", ()) if p not in ("body", "query", "path"))
        detail = errs[0].get("msg", "Invalid input")
        msg = f"{loc}: {detail}" if loc else detail
    else:
        msg = "Invalid form input."
    return Response(msg, status_code=422, headers=_toast_headers(msg, True))


app.mount("/static", StaticFiles(directory=str(WEB_DIR / "static")), name="static")
templates = Jinja2Templates(directory=str(WEB_DIR / "templates"))


def _fmt_num(val: Any) -> str:
    try:
        return f"{int(val):,}"
    except Exception:
        return "0"


def _fmt_state(val: str) -> str:
    return str(val or "").replace("_", " ").capitalize()


templates.env.filters["num"] = _fmt_num
templates.env.filters["state_label"] = _fmt_state


def _operator_from_request(request: Request) -> str:
    cf_email = request.headers.get("Cf-Access-Authenticated-User-Email", "").strip()
    if cf_email and "@" in cf_email:
        return cf_email.split("@", 1)[0]
    return DEFAULT_OPERATOR


def _is_htmx(request: Request) -> bool:
    return request.headers.get("HX-Request", "").lower() == "true"


def _toast_headers(message: str, error: bool = False) -> dict[str, str]:
    payload = {"showToast": {"message": message, "error": error}}
    return {"HX-Trigger": json.dumps(payload)}


async def _render_page(
    request: Request,
    page: str,
    partial_template: str,
    ctx: dict[str, Any],
    toast: tuple[str, bool] | None = None,
) -> HTMLResponse:
    shell = ctx.pop("_shell", None) or await data.get_shell_context(operator=_operator_from_request(request))
    title, icon = PAGE_META.get(page, ("Dashboard", "layout-dashboard"))
    full_ctx = {
        "request": request,
        "page": page,
        "page_title": title,
        "page_icon": icon,
        "page_meta": PAGE_META,
        "nav_groups": NAV_GROUPS,
        "shell": shell,
        "partial_template": partial_template,
        **ctx,
    }
    headers = _toast_headers(toast[0], toast[1]) if toast else {}
    if _is_htmx(request):
        return templates.TemplateResponse(request, "partials/htmx_wrapper.html", full_ctx, headers=headers)
    return templates.TemplateResponse(request, "base.html", full_ctx, headers=headers)


# ==============================================================================
# SERVER-SENT EVENTS (LIVE STATUS STREAM)
# ==============================================================================

@app.get("/events")
async def sse_events(request: Request):
    async def event_stream():
        try:
            while True:
                if await request.is_disconnected():
                    break
                shell = await data.get_shell_context(operator=_operator_from_request(request))
                payload = {
                    "connected": shell["connected"],
                    "latency": shell["latency"],
                    "uptime_sec": shell["uptime_sec"],
                    "voice_active": shell["voice"].get("active_sessions", 0),
                    "voice_pending": shell["voice"].get("pending_flushes", 0),
                    "status": shell["status"],
                    "db_storage": shell["db_storage"],
                }
                yield f"event: status\ndata: {json.dumps(payload)}\n\n"
                await asyncio.sleep(8)
        except asyncio.CancelledError:
            return

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


# ==============================================================================
# 1. DASHBOARD
# ==============================================================================

async def _dashboard_context() -> dict[str, Any]:
    directory, xp, history = await asyncio.gather(
        data.get_guild_directory(),
        data.get_xp_bundle(),
        data.get_recent_activity(40),
    )
    stats, bdays = await asyncio.gather(
        data.get_leaderboard_stats(directory["people"], "total", member_ids=directory["member_ids"]),
        data.get_birthdays_bundle(
            directory["people"],
            os.getenv("GUILD_ID", ""),
            member_ids=directory["member_ids"],
        ),
    )

    total_messages = sum(r["total_messages"] for r in stats)
    total_voice_ms = sum(r["voice_ms"] for r in stats)
    total_voice_hours = total_voice_ms // 3_600_000
    if total_voice_hours >= 1:
        total_voice_display = f"{total_voice_hours:,}h"
    elif total_voice_ms >= 60_000:
        total_voice_display = f"{total_voice_ms // 60_000:,}m"
    else:
        total_voice_display = "0h"
    total_xp = sum(r["total_xp"] for r in stats)

    display_mode = xp["config"]["display_mode"]

    def _top_ranked(items: list[dict[str, Any]], key: str, limit: int = 5) -> list[dict[str, Any]]:
        ordered = sorted(
            (r for r in items if r[key] > 0),
            key=lambda r: (-r[key], int(r["user_id"]) if r["user_id"].isdigit() else 0),
        )[:limit]
        ranked: list[dict[str, Any]] = []
        prev_score: int | None = None
        prev_rank = 1
        for idx, r in enumerate(ordered):
            score = r[key]
            rank_num = prev_rank if (prev_score is not None and score == prev_score) else idx + 1
            prev_score = score
            prev_rank = rank_num
            ranked.append({**r, "rank": rank_num})
        return ranked

    top_chat_leaderboard = _top_ranked(stats, "total_messages")
    top_voice_leaderboard = _top_ranked(stats, "voice_ms")
    top_overall_leaderboard = _top_ranked(stats, "total_xp")
    upcoming_events = data.get_upcoming_events(xp["multipliers"]["events"], limit=4)

    return {
        "xp": xp,
        "display_mode": display_mode,
        "stats_count": len(stats),
        "top_leaderboard": top_overall_leaderboard,
        "top_chat_leaderboard": top_chat_leaderboard,
        "top_voice_leaderboard": top_voice_leaderboard,
        "total_messages": total_messages,
        "total_voice_hours": total_voice_hours,
        "total_voice_display": total_voice_display,
        "total_xp": total_xp,
        "upcoming_birthdays": bdays["calendar"][:2],
        "upcoming_events": upcoming_events,
        "history": history,
    }


@app.get("/", response_class=HTMLResponse)
async def page_dashboard(request: Request):
    return await _render_page(request, "dashboard", "partials/dashboard.html", await _dashboard_context())


@app.post("/actions/xp/toggle", response_class=HTMLResponse)
async def action_toggle_xp(request: Request, track: str = Form(...), enabled: str = Form(default="")):
    ok, msg = await data.toggle_xp_track(track, bool(enabled))
    return await _render_page(request, "dashboard", "partials/dashboard.html", await _dashboard_context(), toast=(msg, not ok))


# ==============================================================================
# 2. LEVELING RATES & SERVER DEFAULTS
# ==============================================================================

async def _levels_context() -> dict[str, Any]:
    xp, directory = await asyncio.gather(
        data.get_xp_bundle(),
        data.get_guild_directory(),
    )
    return {
        "xp": xp,
        "dir": directory,
    }


@app.get("/levels", response_class=HTMLResponse)
async def page_levels(request: Request):
    return await _render_page(request, "levels", "partials/levels.html", await _levels_context())


@app.post("/actions/levels/save", response_class=HTMLResponse)
async def action_save_levels(request: Request):
    form = await request.form()
    payload = {
        "chat_enabled": form.get("chat_enabled") is not None,
        "min_xp": form.get("min_xp", 10),
        "max_xp": form["max_xp"] if "max_xp" in form else form.get("min_xp", 10),
        "cooldown_sec": form.get("cooldown_sec", 60),
        "min_length": form.get("min_length", 0),
        "duplicate_guard": form.get("duplicate_guard") is not None,
        "chat_excluded_channels": form.getlist("chat_excluded_channels"),
        "chat_excluded_roles": form.getlist("chat_excluded_roles"),
        "voice_enabled": form.get("voice_enabled") is not None,
        "xp_per_interval": form.get("xp_per_interval", 10),
        "interval_sec": form.get("interval_sec", 60),
        "voice_excluded_channels": form.getlist("voice_excluded_channels"),
        "voice_excluded_roles": form.getlist("voice_excluded_roles"),
        "display_mode": form.get("display_mode", "chat_voice"),
        "retention_days": form.get("retention_days", 365),
    }
    ok, msg = await data.save_leveling_config(payload)
    return await _render_page(request, "levels", "partials/levels.html", await _levels_context(), toast=(msg, not ok))


# ==============================================================================
# 3. LEVEL CURVES
# ==============================================================================

async def _curves_context(track: str = "") -> dict[str, Any]:
    xp = await data.get_xp_bundle()
    display_mode = xp["config"]["display_mode"]
    track_options = data.ordered_xp_tracks(display_mode, include_all=True)
    if track not in ("total", "chat", "voice", "all"):
        track = track_options[0][0]
    active_curve = xp["curves"].get(track) or xp["curves"][track_options[0][0]]
    return {"xp": xp, "track": track, "curve": active_curve, "track_options": track_options}


@app.get("/curves", response_class=HTMLResponse)
async def page_curves(request: Request, track: str = ""):
    return await _render_page(request, "curves", "partials/curves.html", await _curves_context(track))


@app.post("/actions/curves/save", response_class=HTMLResponse)
async def action_save_curve(request: Request):
    form = await request.form()
    track = str(form.get("track", ""))
    ok, msg = await data.save_curve(track or "total", dict(form))
    return await _render_page(request, "curves", "partials/curves.html", await _curves_context(track), toast=(msg, not ok))


# ==============================================================================
# 4. MULTIPLIERS & EVENTS
# ==============================================================================

async def _boosts_context() -> dict[str, Any]:
    directory = await data.get_guild_directory()
    role_map = {r["id"]: r["name"] for r in directory["roles"]}
    xp = await data.get_xp_bundle()
    display_mode = xp["config"]["display_mode"]
    event_track_options = (
        [("both", "Both"), ("chat", "Chat"), ("voice", "Voice")]
        if display_mode == "overall"
        else [("chat", "Chat"), ("voice", "Voice"), ("both", "Both")]
    )
    return {
        "xp": xp,
        "dir": directory,
        "role_map": role_map,
        "event_track_options": event_track_options,
    }


@app.get("/boosts", response_class=HTMLResponse)
async def page_boosts(request: Request):
    return await _render_page(request, "boosts", "partials/boosts.html", await _boosts_context())


@app.post("/actions/boosts/stack", response_class=HTMLResponse)
async def action_save_stack(request: Request, role_stacking: str = Form(...), event_stacking: str = Form(...)):
    ok, msg = await data.save_stacking(role_stacking, event_stacking)
    return await _render_page(request, "boosts", "partials/boosts.html", await _boosts_context(), toast=(msg, not ok))


@app.post("/actions/boosts/role", response_class=HTMLResponse)
async def action_save_boost_role(
    request: Request,
    role: str = Form(...),
    chat: str = Form("1.0"),
    voice: str = Form("1.0"),
    remove: str = Form(default=""),
):
    ok, msg = await data.save_role_multiplier(role, chat, voice, remove=bool(remove))
    return await _render_page(request, "boosts", "partials/boosts.html", await _boosts_context(), toast=(msg, not ok))


@app.post("/actions/boosts/event", response_class=HTMLResponse)
async def action_save_boost_event(request: Request):
    form = await request.form()
    ok, msg = await data.save_event_multiplier(dict(form), remove=bool(form.get("remove")))
    return await _render_page(request, "boosts", "partials/boosts.html", await _boosts_context(), toast=(msg, not ok))


# ==============================================================================
# 5. ROLE REWARDS
# ==============================================================================

async def _rewards_context() -> dict[str, Any]:
    directory = await data.get_guild_directory()
    role_map = {r["id"]: r["name"] for r in directory["roles"]}
    xp = await data.get_xp_bundle()
    track_options = data.ordered_xp_tracks(xp["config"]["display_mode"], include_all=False)
    return {"xp": xp, "dir": directory, "role_map": role_map, "track_options": track_options}


@app.get("/rewards", response_class=HTMLResponse)
async def page_rewards(request: Request):
    return await _render_page(request, "rewards", "partials/rewards.html", await _rewards_context())


@app.post("/actions/rewards/settings", response_class=HTMLResponse)
async def action_save_rewards(request: Request):
    form = await request.form()
    ok, msg = await data.save_rewards_settings(form.get("enabled") is not None, str(form.get("mode", "stackable")))
    return await _render_page(request, "rewards", "partials/rewards.html", await _rewards_context(), toast=(msg, not ok))


@app.post("/actions/rewards/milestone", response_class=HTMLResponse)
async def action_save_milestone(
    request: Request,
    track: str = Form(...),
    level: str = Form(...),
    role: str = Form(default=""),
    remove: str = Form(default=""),
    original_track: str = Form(default=""),
    original_level: str = Form(default=""),
):
    orig_lvl = int(original_level) if str(original_level).isdigit() else None
    ok, msg = await data.save_milestone(
        track,
        level,
        role,
        remove=bool(remove),
        original_track=original_track.strip(),
        original_level=orig_lvl,
    )
    return await _render_page(request, "rewards", "partials/rewards.html", await _rewards_context(), toast=(msg, not ok))


@app.post("/actions/rewards/sync", response_class=HTMLResponse)
async def action_sync_rewards(request: Request):
    ok, msg = await call_bot_action("sync_rewards")
    if ok:
        await data.record_activity("syncRewards", msg)
    return await _render_page(request, "rewards", "partials/rewards.html", await _rewards_context(), toast=(msg, not ok))


# ==============================================================================
# 6. LEADERBOARD
# ==============================================================================

async def _leaderboard_context(track: str = "", p: int = 1) -> dict[str, Any]:
    xp = await data.get_xp_bundle()
    track_options = data.ordered_xp_tracks(xp["config"]["display_mode"], include_all=False)
    if track not in ("total", "chat", "voice"):
        track = track_options[0][0]
    directory = await data.get_guild_directory()
    rows = await data.get_leaderboard_stats(
        directory["people"],
        track,
        member_ids=directory["member_ids"],
        min_xp=1,
    )
    per_page = 15
    total_pages = max(1, math.ceil(len(rows) / per_page))
    page_num = max(1, min(total_pages, p))
    start = (page_num - 1) * per_page
    return {
        "track": track,
        "track_options": track_options,
        "rows": rows[start : start + per_page],
        "offset": start,
        "page_num": page_num,
        "total_pages": total_pages,
    }


@app.get("/leaderboard", response_class=HTMLResponse)
async def page_leaderboard(request: Request, track: str = "", p: int = 1):
    return await _render_page(
        request,
        "leaderboard",
        "partials/leaderboard.html",
        await _leaderboard_context(track, p),
    )


@app.post("/actions/members/sync", response_class=HTMLResponse)
async def action_sync_members(
    request: Request,
    source: str = Form(default="leaderboard"),
    track: str = Form(default=""),
    p: int = Form(default=1),
):
    ok, msg = await call_bot_action("sync_members")
    if ok:
        data.invalidate_guild_directory_cache()
        await data.record_activity("syncMembers", msg)
    if source == "status":
        return await _render_page(request, "status", "partials/status.html", {}, toast=(msg, not ok))
    return await _render_page(
        request,
        "leaderboard",
        "partials/leaderboard.html",
        await _leaderboard_context(track, p),
        toast=(msg, not ok),
    )


# ==============================================================================
# 7. SELF ROLES
# ==============================================================================

async def _roles_context(menu_id: str = "", create_new: bool = False) -> dict[str, Any]:
    menus = await data.list_self_role_menus()
    if create_new:
        active = data.new_blank_self_role_menu()
    elif menu_id:
        active = next((m for m in menus if m["id"] == menu_id), None) or (menus[0] if menus else data.new_blank_self_role_menu())
    else:
        active = menus[0] if menus else data.new_blank_self_role_menu()
    return {
        "menus": menus,
        "menu": active,
        "is_new": not bool(active["id"]),
        "dir": await data.get_guild_directory(),
    }


@app.get("/roles", response_class=HTMLResponse)
async def page_roles(request: Request, menu: str = "", new: str = ""):
    return await _render_page(request, "roles", "partials/roles.html", await _roles_context(menu, create_new=bool(new)))


@app.post("/actions/roles/config", response_class=HTMLResponse)
async def action_save_role_menu(
    request: Request,
    menu_id: str = Form(""),
    name: str = Form(""),
    channel: str = Form(""),
    message: str = Form(""),
    color: str = Form("#BD0028"),
    method: str = Form("dropdown"),
    selection_mode: str = Form("multi"),
    placeholder: str = Form(""),
    include_remove_button: str = Form(""),
    persistence: str = Form(""),
    timer_hours: int = Form(0),
):
    ok, msg, saved_id, was_posted = await data.save_self_role_menu_config(
        menu_id,
        name=name,
        channel_id=channel,
        message=message,
        color=color,
        method=method,
        selection_mode=selection_mode,
        placeholder=placeholder,
        include_remove_button=bool(include_remove_button),
        persistence=bool(persistence),
        timer_hours=timer_hours,
    )
    if ok and was_posted:
        sync_ok, sync_msg = await call_bot_action("sync_self_role", {"menu_id": saved_id, "force_publish": False})
        if sync_ok:
            msg = sync_msg
        else:
            msg = f"Settings saved, but live Discord sync failed: {sync_msg}"
            ok = False
    return await _render_page(request, "roles", "partials/roles.html", await _roles_context(saved_id), toast=(msg, not ok))


@app.post("/actions/roles/item", response_class=HTMLResponse)
async def action_save_role_item(
    request: Request,
    menu_id: str = Form(""),
    role: str = Form(""),
    description: str = Form(""),
    emoji: str = Form(""),
    remove: str = Form(""),
):
    directory = await data.get_guild_directory()
    role_name = next((r["name"] for r in directory["roles"] if r["id"] == role), role)
    ok, msg, was_posted = await data.save_self_role_menu_item(menu_id, role, role_name, description, emoji, remove=bool(remove))
    if ok and was_posted:
        current = await data.get_self_role_menu(menu_id)
        if current and current["items"]:
            sync_ok, sync_msg = await call_bot_action("sync_self_role", {"menu_id": menu_id, "force_publish": False})
            msg = sync_msg if sync_ok else f"{msg} Live Discord sync failed: {sync_msg}"
            ok = sync_ok
    return await _render_page(request, "roles", "partials/roles.html", await _roles_context(menu_id), toast=(msg, not ok))


@app.post("/actions/roles/clear", response_class=HTMLResponse)
async def action_clear_role_menu(request: Request, menu_id: str = Form("")):
    ok, msg = await data.clear_self_role_menu_items(menu_id)
    return await _render_page(request, "roles", "partials/roles.html", await _roles_context(menu_id), toast=(msg, not ok))


@app.post("/actions/roles/publish", response_class=HTMLResponse)
async def action_publish_role_menu(request: Request, menu_id: str = Form("")):
    ok, msg = await call_bot_action("sync_self_role", {"menu_id": menu_id, "force_publish": True})
    if ok:
        await data.record_activity("publish", f"Published self-role menu {menu_id} to Discord")
    return await _render_page(request, "roles", "partials/roles.html", await _roles_context(menu_id), toast=(msg, not ok))


@app.post("/actions/roles/delete", response_class=HTMLResponse)
async def action_delete_role_menu(request: Request, menu_id: str = Form("")):
    if menu_id:
        await call_bot_action("delete_self_role_msg", {"menu_id": menu_id})
    ok, msg = await data.delete_self_role_menu(menu_id)
    return await _render_page(request, "roles", "partials/roles.html", await _roles_context(), toast=(msg, not ok))


# ==============================================================================
# 8. BIRTHDAYS
# ==============================================================================

async def _birthdays_context() -> dict[str, Any]:
    directory = await data.get_guild_directory()
    bdays = await data.get_birthdays_bundle(
        directory["people"],
        os.getenv("GUILD_ID", ""),
        member_ids=directory["member_ids"],
    )
    return {"bdays": bdays, "dir": directory}


@app.get("/birthdays", response_class=HTMLResponse)
async def page_birthdays(request: Request):
    return await _render_page(request, "birthdays", "partials/birthdays.html", await _birthdays_context())


@app.post("/actions/birthdays/config", response_class=HTMLResponse)
async def action_save_birthdays(request: Request):
    form = await request.form()
    hour_raw = form["hour"] if "hour" in form else 0
    ok, msg = await data.save_birthday_settings(
        form.getlist("channels"),
        str(form.get("role", "")),
        hour_raw,
    )
    return await _render_page(request, "birthdays", "partials/birthdays.html", await _birthdays_context(), toast=(msg, not ok))


@app.post("/actions/birthdays/wish", response_class=HTMLResponse)
async def action_save_wish(
    request: Request,
    message: str = Form(""),
    index: str = Form(""),
    remove: str = Form(""),
):
    idx_int = int(index) if str(index).isdigit() else None
    ok, msg = await data.save_birthday_wish(os.getenv("GUILD_ID", ""), message, idx_int, remove=bool(remove))
    return await _render_page(request, "birthdays", "partials/birthdays.html", await _birthdays_context(), toast=(msg, not ok))


# ==============================================================================
# 9 & 10. MEMBERS & RANK CARDS
# ==============================================================================

async def _member_page_context(member_id: str = "", query: str = "") -> dict[str, Any]:
    directory = await data.get_guild_directory()
    live_ids = directory["member_ids"]
    people_source = (
        [p for uid, p in directory["people"].items() if uid in live_ids]
        if live_ids is not None
        else list(directory["people"].values())
    )
    people_list = sorted(people_source, key=lambda p: p["name"].lower())
    selected_id = member_id if member_id in directory["people"] else (people_list[0]["id"] if people_list else "")
    selected_person = directory["people"].get(selected_id) if selected_id else None
    if selected_id:
        detail, xp = await asyncio.gather(data.get_member_detail(selected_id), data.get_xp_bundle())
    else:
        detail, xp = None, await data.get_xp_bundle()
    return {
        "people_list": people_list,
        "selected_id": selected_id,
        "member_query": query,
        "person": selected_person,
        "detail": detail,
        "zones": data.DEFAULT_TIMEZONES,
        "display_mode": xp["config"]["display_mode"],
    }


@app.get("/members", response_class=HTMLResponse)
async def page_members(request: Request, id: str = "", q: str = ""):
    return await _render_page(request, "members", "partials/members.html", await _member_page_context(id, q))


@app.post("/actions/members/xp", response_class=HTMLResponse)
async def action_adjust_member_xp(
    request: Request,
    member: str = Form(...),
    mode: str = Form("add"),
    track: str = Form("chat"),
    amount: str = Form("100"),
    q: str = Form(default=""),
):
    amount_int = 0 if mode == "reset" else data.num(amount, "XP amount", 1, MAX_ADMIN_XP_ADJUST, int)
    ok, msg = await call_bot_action("adjust_xp", {"user_id": member, "mode": mode, "track": track, "amount": amount_int})
    if ok:
        await data.record_activity("adjust", msg)
    return await _render_page(request, "members", "partials/members.html", await _member_page_context(member, q), toast=(msg, not ok))


@app.post("/actions/members/birthday", response_class=HTMLResponse)
async def action_save_member_birthday(request: Request):
    form = await request.form()
    member = str(form.get("member", ""))
    q = str(form.get("q", ""))
    remove = bool(form.get("remove"))
    day = int(form.get("day")) if str(form.get("day", "")).isdigit() else None
    month = int(form.get("month")) if str(form.get("month", "")).isdigit() else None
    year = int(form.get("year")) if str(form.get("year", "")).isdigit() else None
    ok, msg = await data.save_member_birthday(
        member,
        day=day,
        month=month,
        year=year,
        tz_name=str(form.get("timezone", "Asia/Kolkata")),
        privacy=form.get("privacy") is not None,
        remove=remove,
    )
    return await _render_page(request, "members", "partials/members.html", await _member_page_context(member, q), toast=(msg, not ok))


@app.get("/cards", response_class=HTMLResponse)
async def page_cards(request: Request, id: str = "", q: str = ""):
    return await _render_page(request, "cards", "partials/cards.html", await _member_page_context(id, q))


@app.post("/actions/cards/save", response_class=HTMLResponse)
async def action_save_card(request: Request):
    form = await request.form()
    member = str(form.get("member", ""))
    q = str(form.get("q", ""))
    reset = bool(form.get("reset"))
    payload = {
        "theme": form.get("theme", "auto"),
        "bg_blend_mode": form.get("bg_blend_mode", "fade"),
        "accent_color": form.get("accent_color", ""),
        "bg_color": form.get("bg_color", ""),
        "panel_icon_color": form.get("panel_icon_color", ""),
        "panel_text_color": form.get("panel_text_color", ""),
        "panel_numbers_color": form.get("panel_numbers_color", ""),
        "panel_bar_color": form.get("panel_bar_color", ""),
        "panel_track_color": form.get("panel_track_color", ""),
        "panel_fill_color": form.get("panel_fill_color", ""),
        "panel_border_color": form.get("panel_border_color", ""),
        "rank_pill_color": form.get("rank_pill_color", ""),
        "show_birthday": form.get("show_birthday") is not None,
        "show_avatar_decoration": form.get("show_avatar_decoration") is not None,
    }
    ok, msg = await data.save_member_card_prefs(member, payload, reset=reset)
    return await _render_page(request, "cards", "partials/cards.html", await _member_page_context(member, q), toast=(msg, not ok))


@app.post("/actions/cards/upload", response_class=HTMLResponse)
async def action_upload_card_bg(request: Request, member: str = Form(...), image: UploadFile = File(...), q: str = Form(default="")):
    raw = await image.read()
    ok, msg = await data.upload_member_card_bg(member, raw, image.content_type or "")
    return await _render_page(request, "cards", "partials/cards.html", await _member_page_context(member, q), toast=(msg, not ok))


@app.post("/actions/cards/clear-bg", response_class=HTMLResponse)
async def action_clear_card_bg(request: Request, member: str = Form(...), q: str = Form(default="")):
    ok, msg = await data.clear_member_card_bg(member)
    return await _render_page(request, "cards", "partials/cards.html", await _member_page_context(member, q), toast=(msg, not ok))


@app.get("/api/preview/{kind}/{user_id}")
async def api_preview_card(kind: str, user_id: str, view: str = "all"):
    if kind not in ("rank", "birthday"):
        return Response(status_code=400, content="Invalid preview kind")
    raw, err = await fetch_card_preview(kind, user_id, view)
    if err or raw is None:
        return Response(status_code=503, content=err or "Preview unavailable")
    return Response(content=raw, media_type="image/png", headers={"Cache-Control": "no-store"})


# ==============================================================================
# 11. HONEYPOT
# ==============================================================================

async def _honey_context() -> dict[str, Any]:
    directory = await data.get_guild_directory()
    honey = await data.get_honeypot_bundle(directory["channels"])
    return {"honey": honey, "dir": directory}


@app.get("/honey", response_class=HTMLResponse)
async def page_honey(request: Request):
    return await _render_page(request, "honey", "partials/honey.html", await _honey_context())


@app.post("/actions/honey/create", response_class=HTMLResponse)
async def action_create_honey(request: Request, category: str = Form(...)):
    ok, msg = await call_bot_action("create_honeypot", {"category_id": category})
    if ok:
        data.invalidate_guild_directory_cache()
        await data.record_activity("createHoney", msg)
    return await _render_page(request, "honey", "partials/honey.html", await _honey_context(), toast=(msg, not ok))


@app.post("/actions/honey/untrack", response_class=HTMLResponse)
async def action_untrack_honey(request: Request, channel: str = Form(...)):
    ok, msg = await call_bot_action("untrack_honeypot", {"channel_id": channel})
    if ok:
        data.invalidate_guild_directory_cache()
        await data.record_activity("untrack", f"Stopped monitoring {channel}")
    return await _render_page(request, "honey", "partials/honey.html", await _honey_context(), toast=(msg, not ok))


@app.post("/actions/honey/config", response_class=HTMLResponse)
async def action_save_honey(request: Request, channel: str = Form(""), pool: str = Form("")):
    ok, msg = await data.save_honeypot_config(channel, pool)
    return await _render_page(request, "honey", "partials/honey.html", await _honey_context(), toast=(msg, not ok))


@app.post("/actions/honey/mode", response_class=HTMLResponse)
async def action_save_honey_mode(request: Request, mode: str = Form("kick")):
    ok, msg = await data.save_honeypot_mode(mode)
    return await _render_page(request, "honey", "partials/honey.html", await _honey_context(), toast=(msg, not ok))


@app.post("/actions/honey/messages", response_class=HTMLResponse)
async def action_save_honey_messages(
    request: Request,
    ban_dm_message: str = Form(""),
    info_button_message: str = Form(""),
):
    ok, msg = await data.save_honeypot_messages(ban_dm_message, info_button_message)
    return await _render_page(request, "honey", "partials/honey.html", await _honey_context(), toast=(msg, not ok))


# ==============================================================================
# 12. BOT PRESENCE (PERSONA)
# ==============================================================================

@app.get("/persona", response_class=HTMLResponse)
async def page_persona(request: Request):
    return await _render_page(request, "persona", "partials/persona.html", {"persona": await data.get_persona_bundle()})


@app.post("/actions/persona/save", response_class=HTMLResponse)
async def action_save_persona(
    request: Request,
    minutes: int = Form(60),
    online: str = Form(""),
    idle: str = Form(""),
    dnd: str = Form(""),
    streaming: str = Form(""),
    streaming_url: str = Form(""),
):
    ok, msg = await data.save_persona_config(
        minutes,
        {"online": online, "idle": idle, "dnd": dnd, "streaming": streaming},
        streaming_url=streaming_url,
    )
    return await _render_page(request, "persona", "partials/persona.html", {"persona": await data.get_persona_bundle()}, toast=(msg, not ok))


@app.post("/actions/persona/rotate", response_class=HTMLResponse)
async def action_rotate_persona(request: Request):
    ok, msg = await call_bot_action("rotate_presence")
    if ok:
        await data.record_activity("rotate", "Rotated presence immediately")
    return await _render_page(request, "persona", "partials/persona.html", {"persona": await data.get_persona_bundle()}, toast=(msg, not ok))


# ==============================================================================
# 13. SEND MESSAGE (/say)
# ==============================================================================

@app.get("/say", response_class=HTMLResponse)
async def page_say(request: Request):
    return await _render_page(request, "say", "partials/say.html", {"dir": await data.get_guild_directory()})


@app.post("/actions/say/send", response_class=HTMLResponse)
async def action_send_say(request: Request, channel: str = Form(...), message: str = Form(...)):
    ok, msg = await call_bot_action("say", {"channel_id": channel, "message": message})
    if ok:
        await data.record_activity("say", msg)
    return await _render_page(request, "say", "partials/say.html", {"dir": await data.get_guild_directory()}, toast=(msg, not ok))


# ==============================================================================
# 14. SLASH COMMANDS & ALLOWED CHANNELS
# ==============================================================================

async def _commands_context() -> dict[str, Any]:
    shell, directory = await asyncio.gather(
        data.get_shell_context(),
        data.get_guild_directory(),
    )
    allowed, disabled = await asyncio.gather(
        data.get_allowed_channels_config(shell["guild_id"]),
        data.get_disabled_commands_config(shell["guild_id"]),
    )
    groups: dict[str, list[tuple[str, str]]] = {}
    group_map = {
        "xp": "Leveling",
        "level": "Leveling",
        "leaderboard": "Leveling",
        "rank": "Cards",
        "rankcard": "Cards",
        "bday": "Birthdays",
        "birthday": "Birthdays",
        "calendar": "Birthdays",
        "basic": "Auto roles",
        "anniversary": "Auto roles",
        "honeypot": "Honeypot",
    }
    for cmd_name, desc in sorted(shell["commands"].items()):
        root = cmd_name.split(" ", 1)[0]
        grp = group_map.get(root, "Utilities")
        groups.setdefault(grp, []).append((cmd_name, desc))
    return {
        "_shell": shell,
        "cmd_groups": groups,
        "allowed_channels": allowed,
        "disabled_commands": disabled,
        "dir": directory,
    }


@app.get("/commands", response_class=HTMLResponse)
async def page_commands(request: Request):
    return await _render_page(request, "commands", "partials/commands.html", await _commands_context())


@app.post("/actions/commands/channels", response_class=HTMLResponse)
async def action_save_command_channels(request: Request):
    form = await request.form()
    shell = await data.get_shell_context()
    ok, msg = await data.save_allowed_channels_config(shell["guild_id"], form.getlist("allowed_channels"))
    return await _render_page(request, "commands", "partials/commands.html", await _commands_context(), toast=(msg, not ok))


@app.post("/actions/commands/toggle", response_class=HTMLResponse)
async def action_toggle_command(
    request: Request,
    command: str = Form(...),
    enabled: str = Form(default=""),
):
    shell = await data.get_shell_context()
    ok, msg = await data.toggle_slash_command(shell["guild_id"], command, bool(enabled))
    return await _render_page(request, "commands", "partials/commands.html", await _commands_context(), toast=(msg, not ok))


# ==============================================================================
# 14b. SERVER WATCHER
# ==============================================================================

async def _watcher_context(event_filter: str = "all") -> dict[str, Any]:
    watcher, directory = await asyncio.gather(
        data.get_watcher_bundle(event_filter=event_filter),
        data.get_guild_directory(),
    )
    return {
        "watcher": watcher,
        "dir": directory,
    }


@app.get("/watcher", response_class=HTMLResponse)
async def page_watcher(request: Request, f: str = "all"):
    return await _render_page(request, "watcher", "partials/watcher.html", await _watcher_context(f))


@app.post("/actions/watcher/save", response_class=HTMLResponse)
async def action_save_watcher(request: Request):
    form = await request.form()
    log_channel = str(form.get("log_channel", ""))
    events = [str(v) for v in form.getlist("events")]
    restore_roles = form.get("restore_roles_on_rejoin") is not None
    ok, msg = await data.save_watcher_config(log_channel, events, restore_roles)
    return await _render_page(request, "watcher", "partials/watcher.html", await _watcher_context(), toast=(msg, not ok))


@app.post("/actions/watcher/clear-logs", response_class=HTMLResponse)
async def action_clear_watcher_logs(request: Request):
    ok, msg = await data.clear_watcher_logs()
    return await _render_page(request, "watcher", "partials/watcher.html", await _watcher_context(), toast=(msg, not ok))


@app.get("/api/watcher/avatar/{filename}")
async def api_watcher_avatar(filename: str):
    if not re.fullmatch(r"[0-9_]+_(before|after)\.png", filename):
        return Response(status_code=400, content="Invalid avatar filename")
    target = data.WATCHER_AVATAR_DIR / filename
    if not target.is_file():
        return Response(status_code=404, content="Not found")
    return Response(content=target.read_bytes(), media_type="image/png", headers={"Cache-Control": "public, max-age=86400"})


# ==============================================================================
# 15, 16, 17. STATUS, ACTIVITY LOG, CHANGELOG
# ==============================================================================

@app.get("/status", response_class=HTMLResponse)
async def page_status(request: Request):
    return await _render_page(request, "status", "partials/status.html", {})


@app.get("/history", response_class=HTMLResponse)
async def page_history(request: Request):
    return await _render_page(request, "history", "partials/history.html", {"history": await data.get_recent_activity(40)})


@app.get("/changelog", response_class=HTMLResponse)
async def page_changelog(request: Request):
    return await _render_page(request, "changelog", "partials/changelog.html", {})

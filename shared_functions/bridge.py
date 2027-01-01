"""Localhost HTTP bridge between kac-chan-bot.service and kac-chan-web.service.

Runs a lightweight aiohttp server bound strictly to 127.0.0.1:<BRIDGE_PORT> inside
the Discord bot's asyncio event loop so the FastAPI Web UI can:
- Read live Discord state (latency, uptime, guild info, channels, roles, members, voice stats)
- Trigger in-memory cache reloads immediately after saving changes to MongoDB
- Execute live Discord actions (say, rotate presence, publish role menu, sync rewards,
  create honeypot, recalculate XP curves, adjust member XP, preview PNG cards)

When the bot service is offline, web_client helpers gracefully return None / error
dicts so the dashboard continues working against MongoDB directly.
"""

from __future__ import annotations

import hmac
import os
import time
from typing import Any

import httpx

BRIDGE_HOST = os.getenv("BRIDGE_HOST", "127.0.0.1").strip() or "127.0.0.1"
BRIDGE_PORT = int(os.getenv("BRIDGE_PORT", "8765"))
BRIDGE_SECRET = os.getenv("BRIDGE_SECRET", "").strip()
BRIDGE_BASE_URL = f"http://{BRIDGE_HOST}:{BRIDGE_PORT}"
_LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}

_runner = None
_started_at: float = time.time()


def _pick_primary_guild(client):
    gid_raw = os.getenv("GUILD_ID", "").strip()
    if gid_raw.isdigit():
        g = client.get_guild(int(gid_raw))
        if g is not None:
            return g
    return client.guilds[0] if client.guilds else None


def _collect_commands(client) -> dict[str, str]:
    result: dict[str, str] = {}
    for cmd in client.tree.get_commands():
        if hasattr(cmd, "commands"):
            for sub in cmd.commands:
                if hasattr(sub, "commands"):
                    for leaf in sub.commands:
                        result[f"{cmd.name} {sub.name} {leaf.name}"] = leaf.description or ""
                else:
                    result[f"{cmd.name} {sub.name}"] = sub.description or ""
        else:
            result[cmd.name] = cmd.description or ""
    return result


async def start_bot_bridge(client) -> None:
    """Start the internal localhost aiohttp bridge server inside the Discord bot process."""
    global _runner, _started_at
    if _runner is not None:
        return
    if BRIDGE_HOST not in _LOCAL_HOSTS and not BRIDGE_SECRET:
        raise RuntimeError("Refusing to bind bot bridge to a non-local address without BRIDGE_SECRET.")

    from aiohttp import web
    from bot_functions.auto_roles import (
        delete_self_role_message,
        post_role_menu,
        publish_or_sync_self_role_menu,
    )
    from bot_functions.birthdays import build_test_birthday_card
    from bot_functions.bot_config import ensure_bot_config_sections
    from bot_functions.honeypot import (
        create_honeypot_channel,
        ensure_honeypot_sections,
        get_honeypot_count,
        unregister_honeypot_channel,
    )
    import bot_functions.leveling as leveling_mod
    from bot_functions.leveling import (
        admin_modify_xp,
        admin_reset_xp,
        ensure_guild_members_loaded,
        get_voice_runtime_stats,
        is_active_human_member,
        recalculate_all_levels,
        reload_leveling_cache,
        sync_all_rewards,
        sync_member_presence,
    )
    from bot_functions.persona import reload_persona_interval, rotate_presence
    from bot_functions.rank_card import _bg_cache, generate_rank_card_file
    from bot_functions.server_watcher import reload_watcher_config
    from shared_functions.curves import MAX_ADMIN_XP_ADJUST
    from shared_functions.roles import is_privileged_role
    from shared_functions.state import get_system_snapshot

    _started_at = time.time()

    async def handle_health(_request: web.Request) -> web.Response:
        guild = _pick_primary_guild(client)
        latency_ms = round(client.latency * 1000) if client.latency and client.latency == client.latency else None
        payload = {
            "connected": bool(client.is_ready() and not client.is_closed()),
            "latency_ms": latency_ms,
            "uptime_sec": int(time.time() - _started_at),
            "guild_name": guild.name if guild else "KAC Server",
            "guild_id": str(guild.id) if guild else "",
            "member_count": guild.member_count if guild else 0,
            "bot_name": client.user.display_name if client.user else "KAC Chan",
            "bot_avatar": str(client.user.display_avatar.url) if client.user else "",
            "voice": get_voice_runtime_stats(),
            "honeypot_count": get_honeypot_count(),
            "status": get_system_snapshot(),
            "commands": _collect_commands(client),
        }
        return web.json_response(payload)

    async def handle_guild(_request: web.Request) -> web.Response:
        guild = _pick_primary_guild(client)
        if guild is None:
            return web.json_response({"channels": [], "roles": [], "people": {}})

        me = guild.me
        top_pos = me.top_role.position if me else 0
        can_manage = bool(me and me.guild_permissions.manage_roles)

        channels = []
        for ch in guild.channels:
            ch_type = str(ch.type).replace("ChannelType.", "")
            if ch_type in ("text", "news", "voice", "stage_voice", "category"):
                channels.append({
                    "id": str(ch.id),
                    "name": ch.name,
                    "type": ch_type,
                    "position": getattr(ch, "position", 0),
                    "category": ch.category.name if getattr(ch, "category", None) else "",
                })
        channels.sort(key=lambda c: (c["type"], c["position"], c["name"].lower()))

        roles = []
        for r in reversed(guild.roles):
            if r.is_default():
                continue
            assignable = bool(can_manage and not r.managed and r.position < top_pos)
            roles.append({
                "id": str(r.id),
                "name": r.name,
                "can": assignable,
                "privileged": is_privileged_role(r),
                "color": f"#{r.color.value:06x}" if r.color.value else "",
            })

        present_ids = await ensure_guild_members_loaded(guild)

        people: dict[str, dict[str, str]] = {}
        for m in guild.members:
            if not is_active_human_member(m):
                continue
            if present_ids and m.id not in present_ids:
                continue
            people[str(m.id)] = {
                "id": str(m.id),
                "name": m.display_name,
                "username": m.name,
                "avatar": str(m.display_avatar.with_size(64).url),
            }

        return web.json_response({"channels": channels, "roles": roles, "people": people})

    async def handle_reload(request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        section = str(body.get("section", "all"))
        user_id = str(body.get("user_id", "")).strip()
        sync_commands = bool(body.get("sync_commands", False))
        reloaded: list[str] = []
        if section in ("all", "leveling"):
            await reload_leveling_cache()
            if sync_commands and leveling_mod._on_display_mode_changed is not None:
                guild = _pick_primary_guild(client)
                if guild is not None:
                    try:
                        await leveling_mod._on_display_mode_changed(guild)
                    except Exception as e:
                        print(f"[BRIDGE] Display mode command sync failed: {e}")
            reloaded.append("leveling")
        if section in ("all", "bot_config"):
            await ensure_bot_config_sections()
            reloaded.append("bot_config")
        if section in ("all", "honeypot"):
            await ensure_honeypot_sections(client)
            reloaded.append("honeypot")
        if section in ("all", "persona"):
            await reload_persona_interval()
            reloaded.append("persona")
        if section in ("all", "watcher"):
            await reload_watcher_config()
            reloaded.append("watcher")
        if section in ("all", "rank_card") and user_id:
            _bg_cache.delete_prefix(f"{user_id}:")
            reloaded.append("rank_card")
        return web.json_response({"ok": True, "reloaded": reloaded})

    async def handle_action(request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        action = str(body.get("action", "")).strip()
        payload = body.get("payload") or {}
        guild = _pick_primary_guild(client)

        try:
            if action == "say":
                ch_id = int(payload.get("channel_id", 0))
                text = str(payload.get("message", "")).strip()
                if not ch_id or not text:
                    return web.json_response({"ok": False, "message": "Channel and message are required."})
                ch = client.get_channel(ch_id) or await client.fetch_channel(ch_id)
                import discord
                await ch.send(text[:2000], allowed_mentions=discord.AllowedMentions.none())
                return web.json_response({"ok": True, "message": f"Sent message to #{getattr(ch, 'name', ch_id)}."})

            if action == "rotate_presence":
                await rotate_presence.coro(client)
                return web.json_response({"ok": True, "message": "Bot presence rotated immediately."})

            if action == "publish_menu":
                kind = str(payload.get("kind", "basic_roles"))
                if kind not in ("basic_roles", "anniv_roles"):
                    return web.json_response({"ok": False, "message": "Invalid menu kind."})
                if guild is None:
                    return web.json_response({"ok": False, "message": "Guild not available."})
                ok, msg = await post_role_menu(client, guild, kind)
                return web.json_response({"ok": ok, "message": msg})

            if action == "sync_self_role":
                menu_id = str(payload.get("menu_id", "")).strip()
                if not menu_id:
                    return web.json_response({"ok": False, "message": "Menu ID is required."})
                if guild is None:
                    return web.json_response({"ok": False, "message": "Guild not available."})
                ok, msg = await publish_or_sync_self_role_menu(
                    client,
                    guild,
                    menu_id,
                    force_publish=bool(payload.get("force_publish", False)),
                )
                return web.json_response({"ok": ok, "message": msg})

            if action == "delete_self_role_msg":
                menu_id = str(payload.get("menu_id", "")).strip()
                if not menu_id:
                    return web.json_response({"ok": False, "message": "Menu ID is required."})
                ok, msg = await delete_self_role_message(client, menu_id)
                return web.json_response({"ok": ok, "message": msg})

            if action == "sync_rewards":
                if guild is None:
                    return web.json_response({"ok": False, "message": "Guild not available."})
                await reload_leveling_cache()
                ok, msg = await sync_all_rewards(guild)
                clean_msg = " ".join(line.strip() for line in msg.replace("**", "").splitlines() if line.strip())
                return web.json_response({"ok": ok, "message": clean_msg})

            if action == "sync_members":
                if guild is None:
                    return web.json_response({"ok": False, "message": "Guild not available."})
                ok, msg, stats = await sync_member_presence(guild)
                return web.json_response({"ok": ok, "message": msg, "stats": stats})

            if action == "recalculate_curves":
                await reload_leveling_cache()
                updated = await recalculate_all_levels()
                return web.json_response({"ok": True, "message": f"Recalculated levels for {updated} member record(s)."})

            if action == "adjust_xp":
                if guild is None:
                    return web.json_response({"ok": False, "message": "Guild not available."})
                uid = int(payload.get("user_id", 0))
                mode = str(payload.get("mode", "add"))
                track = str(payload.get("track", "chat"))
                amount = int(payload.get("amount", 0))
                if mode != "reset" and not (1 <= abs(amount) <= MAX_ADMIN_XP_ADJUST):
                    return web.json_response({
                        "ok": False,
                        "message": f"XP adjustment must be between 1 and {MAX_ADMIN_XP_ADJUST:,}.",
                    })
                member = guild.get_member(uid) or await guild.fetch_member(uid)
                if mode == "reset":
                    ok, msg = await admin_reset_xp(member, track)
                    if ok:
                        if "no saved XP" in msg:
                            msg = f"{member.display_name} has no saved XP to reset."
                        elif track == "all":
                            msg = f"Reset all XP for {member.display_name}."
                        else:
                            msg = f"Reset {track.title()} XP for {member.display_name}."
                elif track not in ("chat", "voice"):
                    return web.json_response({
                        "ok": False,
                        "message": "Select Chat or Voice when adding or removing XP (Both is reset-only).",
                    })
                elif mode == "remove":
                    ok, msg = await admin_modify_xp(member, track, -abs(amount))
                    if ok:
                        msg = f"Removed {abs(amount):,} {track.title()} XP for {member.display_name}."
                else:
                    ok, msg = await admin_modify_xp(member, track, abs(amount))
                    if ok:
                        msg = f"Added {abs(amount):,} {track.title()} XP for {member.display_name}."
                return web.json_response({"ok": ok, "message": msg})

            if action == "create_honeypot":
                if guild is None:
                    return web.json_response({"ok": False, "message": "Guild not available."})
                cat_id = int(payload.get("category_id", 0))
                cat = guild.get_channel(cat_id)
                if cat is None:
                    return web.json_response({"ok": False, "message": "Category not found in Discord."})
                admin_id = int(payload.get("admin_user_id") or (client.user.id if client.user else 0))
                ok, msg = await create_honeypot_channel(guild, cat, admin_id)
                return web.json_response({"ok": ok, "message": msg})

            if action == "untrack_honeypot":
                ch_id = int(payload.get("channel_id", 0))
                removed = await unregister_honeypot_channel(ch_id)
                return web.json_response({
                    "ok": True,
                    "message": "Stopped monitoring channel." if removed else "Channel was not tracked.",
                })

            return web.json_response({"ok": False, "message": f"Unknown action: {action}"}, status=400)
        except Exception as e:
            return web.json_response({"ok": False, "message": f"Bot action failed: {e}"}, status=500)

    async def handle_preview_rank(request: web.Request) -> web.Response:
        guild = _pick_primary_guild(client)
        if guild is None:
            return web.Response(status=503, text="Guild unavailable")
        uid = int(request.match_info["user_id"])
        view_mode = request.query.get("view", "all")
        result = None
        try:
            member = guild.get_member(uid) or await guild.fetch_member(uid)
            ok, result = await generate_rank_card_file(member, view=view_mode, bot=client)
            if not ok:
                return web.Response(status=400, text=str(result))
            raw = result.fp.read()
            return web.Response(body=raw, content_type="image/png")
        except Exception as e:
            return web.Response(status=500, text=f"Rank preview failed: {e}")
        finally:
            if hasattr(result, "close"):
                result.close()

    async def handle_preview_birthday(request: web.Request) -> web.Response:
        guild = _pick_primary_guild(client)
        if guild is None:
            return web.Response(status=503, text="Guild unavailable")
        uid = int(request.match_info["user_id"])
        card_file = None
        try:
            member = guild.get_member(uid) or await guild.fetch_member(uid)
            ok, card_file, msg = await build_test_birthday_card(member, bot=client)
            if not ok or card_file is None:
                return web.Response(status=400, text=str(msg))
            raw = card_file.fp.read()
            return web.Response(body=raw, content_type="image/png")
        except Exception as e:
            return web.Response(status=500, text=f"Birthday preview failed: {e}")
        finally:
            if hasattr(card_file, "close"):
                card_file.close()

    @web.middleware
    async def _bridge_auth_middleware(request, handler):
        if BRIDGE_SECRET:
            supplied = request.headers.get("X-Bridge-Secret", "")
            if not hmac.compare_digest(supplied, BRIDGE_SECRET):
                return web.json_response({"ok": False, "message": "Unauthorized"}, status=401)
        return await handler(request)

    app = web.Application(middlewares=[_bridge_auth_middleware])
    app.router.add_get("/internal/health", handle_health)
    app.router.add_get("/internal/guild", handle_guild)
    app.router.add_post("/internal/reload", handle_reload)
    app.router.add_post("/internal/action", handle_action)
    app.router.add_get("/internal/preview/rank/{user_id}", handle_preview_rank)
    app.router.add_get("/internal/preview/birthday/{user_id}", handle_preview_birthday)

    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, BRIDGE_HOST, BRIDGE_PORT)
    await site.start()
    _runner = runner
    print(f"[BRIDGE] Localhost bot bridge listening on http://{BRIDGE_HOST}:{BRIDGE_PORT}")


async def stop_bot_bridge() -> None:
    """Shut down the internal localhost aiohttp bridge server cleanly."""
    global _runner
    if _runner is not None:
        await _runner.cleanup()
        _runner = None
        print("[BRIDGE] Stopped localhost bot bridge.")


# ==============================================================================
# WEB-SIDE ASYNC CLIENT HELPERS (SHARED PERSISTENT POOL)
# ==============================================================================

_http_client: httpx.AsyncClient | None = None
_health_cache: tuple[float, dict[str, Any] | None] = (0.0, None)
_HEALTH_CACHE_TTL = 3.0
_guild_cache: tuple[float, dict[str, Any] | None] = (0.0, None)
_GUILD_CACHE_TTL = 10.0


def _get_http_client() -> httpx.AsyncClient:
    global _http_client
    if _http_client is None or _http_client.is_closed:
        headers = {"X-Bridge-Secret": BRIDGE_SECRET} if BRIDGE_SECRET else {}
        _http_client = httpx.AsyncClient(
            base_url=BRIDGE_BASE_URL,
            headers=headers,
            limits=httpx.Limits(max_connections=10, max_keepalive_connections=4),
        )
    return _http_client


async def close_bridge_client() -> None:
    """Close the shared web-side httpx AsyncClient on FastAPI shutdown."""
    global _http_client
    if _http_client is not None and not _http_client.is_closed:
        await _http_client.aclose()
    _http_client = None


def invalidate_guild_cache() -> None:
    """Clear the cached /internal/guild snapshot so the next request fetches fresh data."""
    global _guild_cache
    _guild_cache = (0.0, None)


async def fetch_bot_health() -> dict[str, Any] | None:
    global _health_cache
    now = time.monotonic()
    if (now - _health_cache[0]) < _HEALTH_CACHE_TTL:
        return _health_cache[1]
    try:
        resp = await _get_http_client().get("/internal/health", timeout=2.0)
        data = resp.json() if resp.status_code == 200 else None
    except Exception:
        data = None
    _health_cache = (now, data)
    return data


async def fetch_bot_guild(force: bool = False) -> dict[str, Any] | None:
    global _guild_cache
    now = time.monotonic()
    if not force and _guild_cache[1] is not None and (now - _guild_cache[0]) < _GUILD_CACHE_TTL:
        return _guild_cache[1]
    try:
        resp = await _get_http_client().get("/internal/guild", timeout=10.0)
        if resp.status_code == 200:
            data = resp.json()
            _guild_cache = (now, data)
            return data
    except Exception:
        return _guild_cache[1]
    return None


async def notify_bot_reload(section: str = "all", user_id: str = "", sync_commands: bool = False) -> bool:
    try:
        resp = await _get_http_client().post(
            "/internal/reload",
            json={"section": section, "user_id": user_id, "sync_commands": sync_commands},
            timeout=5.0,
        )
        return resp.status_code == 200
    except Exception:
        return False


async def call_bot_action(action: str, payload: dict[str, Any] | None = None) -> tuple[bool, str]:
    try:
        resp = await _get_http_client().post(
            "/internal/action",
            json={"action": action, "payload": payload or {}},
            timeout=25.0,
        )
        data = resp.json()
        return bool(data.get("ok")), str(data.get("message", "Done."))
    except httpx.ConnectError:
        return False, "Bot service is offline — cannot run live Discord action right now."
    except Exception as e:
        return False, f"Bridge request failed: {e}"


async def fetch_card_preview(kind: str, user_id: str, view_mode: str = "all") -> tuple[bytes | None, str | None]:
    endpoint = f"/internal/preview/{kind}/{user_id}"
    params = {"view": view_mode} if kind == "rank" else {}
    try:
        resp = await _get_http_client().get(endpoint, params=params, timeout=25.0)
        if resp.status_code == 200:
            return resp.content, None
        return None, resp.text or f"Preview failed ({resp.status_code})"
    except httpx.ConnectError:
        return None, "Bot service is offline — start kac_chan_bot.py to render live PNG card previews."
    except Exception as e:
        return None, f"Preview error: {e}"

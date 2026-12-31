"""Server Watcher — Discord event logging, DP change snapshots, role audit logs, and leave/rejoin role restore."""

from __future__ import annotations

import asyncio
import io
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import aiohttp
import discord
from PIL import Image, ImageDraw

from shared_functions.database import get_db

BASE_DIR = Path(__file__).resolve().parent.parent
AVATAR_DIR = BASE_DIR / "data" / "watcher_avatars"
IST = timezone(timedelta(hours=5, minutes=30))

WATCHER_CONFIG_COL = "watcher_config"
WATCHER_LOGS_COL = "watcher_logs"
WATCHER_ROLES_COL = "watcher_saved_roles"

ALL_WATCHER_EVENTS = (
    "vc_join",
    "vc_left",
    "vc_move",
    "msg_delete",
    "msg_edit",
    "dp_change",
    "role_mod",
)

DEFAULT_WATCHER_CONFIG: dict[str, Any] = {
    "log_channel_id": None,
    "events": list(ALL_WATCHER_EVENTS),
    "restore_roles_on_rejoin": True,
}

_MAX_LOG_DOCS = 500
_MAX_AVATAR_FILES = 100
_MAX_AVATAR_BYTES = 8 * 1024 * 1024

_config_cache: dict[str, Any] = dict(DEFAULT_WATCHER_CONFIG)
_log_write_count = 0
_http_session: aiohttp.ClientSession | None = None


def _ist_footer_time(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts or time.time(), tz=IST)
    return dt.strftime("%d %b %Y, %I:%M:%S %p IST")


async def _get_http_session() -> aiohttp.ClientSession:
    global _http_session
    if _http_session is None or _http_session.closed:
        timeout = aiohttp.ClientTimeout(total=12)
        connector = aiohttp.TCPConnector(limit=8)
        _http_session = aiohttp.ClientSession(timeout=timeout, connector=connector)
    return _http_session


async def close_watcher_session() -> None:
    global _http_session
    if _http_session is not None and not _http_session.closed:
        await _http_session.close()
    _http_session = None


async def ensure_watcher_sections() -> bool:
    """Ensure watcher_config has a default config doc and hydrate cache."""
    db = get_db()
    if db is None:
        print("[WATCHER] Database not connected — using defaults.")
        return False

    col = db[WATCHER_CONFIG_COL]
    doc = await col.find_one({"_id": "config"})
    if doc is None:
        await col.insert_one({"_id": "config", **DEFAULT_WATCHER_CONFIG, "vc_move_migrated": True})
        print("[WATCHER] Created default server watcher config.")
    elif not doc.get("vc_move_migrated"):
        existing_events = list(doc.get("events") or []) if isinstance(doc.get("events"), list) else list(ALL_WATCHER_EVENTS)
        if "vc_move" not in existing_events and ("vc_join" in existing_events or "vc_left" in existing_events):
            existing_events.append("vc_move")
        await col.update_one(
            {"_id": "config"},
            {"$set": {"events": existing_events, "vc_move_migrated": True}},
        )
    await reload_watcher_config()
    return True


async def reload_watcher_config() -> dict[str, Any]:
    global _config_cache
    db = get_db()
    if db is None:
        return dict(_config_cache)

    doc = await db[WATCHER_CONFIG_COL].find_one({"_id": "config"}) or {}
    events = [e for e in (doc.get("events") if isinstance(doc.get("events"), list) else ALL_WATCHER_EVENTS) if e in ALL_WATCHER_EVENTS]
    ch_id = doc.get("log_channel_id")
    _config_cache = {
        "log_channel_id": int(ch_id) if str(ch_id or "").isdigit() else None,
        "events": events,
        "restore_roles_on_rejoin": bool(doc.get("restore_roles_on_rejoin", True)),
    }
    return dict(_config_cache)


def _event_enabled(event_key: str) -> bool:
    return event_key in _config_cache.get("events", ALL_WATCHER_EVENTS)


async def _record_watcher_log(entry: dict[str, Any]) -> None:
    global _log_write_count
    db = get_db()
    if db is None:
        return
    try:
        entry.setdefault("timestamp", time.time())
        await db[WATCHER_LOGS_COL].insert_one(entry)
        _log_write_count += 1
        if _log_write_count >= 50:
            _log_write_count = 0
            old_ids = []
            async for doc in (
                db[WATCHER_LOGS_COL]
                .find({}, {"_id": 1})
                .sort("timestamp", -1)
                .skip(_MAX_LOG_DOCS)
                .limit(500)
            ):
                old_ids.append(doc["_id"])
            if old_ids:
                await db[WATCHER_LOGS_COL].delete_many({"_id": {"$in": old_ids}})
    except Exception as e:
        print(f"[WATCHER] Failed to record log: {e}")


async def _send_log_embed(
    client: discord.Client,
    embed: discord.Embed,
    *,
    file: discord.File | None = None,
) -> None:
    ch_id = _config_cache.get("log_channel_id")
    if not ch_id:
        return
    try:
        ch = client.get_channel(ch_id) or await client.fetch_channel(ch_id)
        if file is not None:
            await ch.send(embed=embed, file=file, allowed_mentions=discord.AllowedMentions.none())
        else:
            await ch.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
    except Exception as e:
        print(f"[WATCHER] Failed to send log embed to {ch_id}: {e}")


def _user_label(user: discord.abc.User) -> str:
    return f"{user.display_name} (@{user.name})"


# ==============================================================================
# 1. VOICE CHANNEL JOIN / LEAVE / SWITCH
# ==============================================================================

async def handle_watcher_voice_state(
    client: discord.Client,
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
) -> None:
    if member.bot or before.channel == after.channel:
        return

    now = time.time()
    footer = _ist_footer_time(now)

    # Switched from one VC to another -> log as a single event tracking From -> To
    if before.channel is not None and after.channel is not None:
        if _event_enabled("vc_move"):
            from_ch = f"#{before.channel.name}"
            to_ch = f"#{after.channel.name}"
            embed = discord.Embed(
                title="Voice Channel Switched",
                description=f"{member.mention} moved from **{from_ch}** → **{to_ch}**",
                color=discord.Color.from_str("#F5C479"),
                timestamp=datetime.now(timezone.utc),
            )
            embed.set_author(name=_user_label(member), icon_url=member.display_avatar.url)
            embed.set_footer(text=f"User ID: {member.id} • {footer}")
            await _record_watcher_log({
                "event": "vc_move",
                "user_id": member.id,
                "user_name": _user_label(member),
                "channel_name": f"{from_ch} → {to_ch}",
                "from_channel": from_ch,
                "to_channel": to_ch,
                "summary": f"Switched from {from_ch} to {to_ch}",
                "timestamp": now,
            })
            await _send_log_embed(client, embed)
        return

    # Left a VC
    if before.channel is not None and _event_enabled("vc_left"):
        ch_name = f"#{before.channel.name}"
        embed = discord.Embed(
            title="Voice Channel Left",
            description=f"{member.mention} left **{ch_name}**",
            color=discord.Color.from_str("#F08A95"),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name=_user_label(member), icon_url=member.display_avatar.url)
        embed.set_footer(text=f"User ID: {member.id} • {footer}")
        await _record_watcher_log({
            "event": "vc_left",
            "user_id": member.id,
            "user_name": _user_label(member),
            "channel_name": ch_name,
            "summary": f"Left {ch_name}",
            "timestamp": now,
        })
        await _send_log_embed(client, embed)

    # Joined a VC
    if after.channel is not None and _event_enabled("vc_join"):
        ch_name = f"#{after.channel.name}"
        embed = discord.Embed(
            title="Voice Channel Joined",
            description=f"{member.mention} joined **{ch_name}**",
            color=discord.Color.from_str("#7AD9C6"),
            timestamp=datetime.now(timezone.utc),
        )
        embed.set_author(name=_user_label(member), icon_url=member.display_avatar.url)
        embed.set_footer(text=f"User ID: {member.id} • {footer}")
        await _record_watcher_log({
            "event": "vc_join",
            "user_id": member.id,
            "user_name": _user_label(member),
            "channel_name": ch_name,
            "summary": f"Joined {ch_name}",
            "timestamp": now,
        })
        await _send_log_embed(client, embed)


# ==============================================================================
# 2. MESSAGE DELETE & MESSAGE EDIT
# ==============================================================================

async def handle_watcher_message_delete(client: discord.Client, message: discord.Message) -> None:
    if not _event_enabled("msg_delete"):
        return
    if message.guild is None or message.author.bot:
        return

    now = time.time()
    footer = _ist_footer_time(now)
    ch_name = f"#{getattr(message.channel, 'name', message.channel.id)}"
    content = (message.content or "").strip()
    attachments = [a.filename for a in message.attachments]
    if attachments:
        att_note = f"[Attachments: {', '.join(attachments)}]"
        content = f"{content}\n{att_note}".strip() if content else att_note
    if not content:
        content = "(No text content)"

    embed = discord.Embed(
        title="Message Deleted",
        description=f"Author: {message.author.mention} in {message.channel.mention}",
        color=discord.Color.from_str("#F07178"),
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_author(name=_user_label(message.author), icon_url=message.author.display_avatar.url)
    embed.add_field(name="Deleted content", value=content[:1024], inline=False)
    embed.set_footer(text=f"User ID: {message.author.id} • {footer}")

    await _record_watcher_log({
        "event": "msg_delete",
        "user_id": message.author.id,
        "user_name": _user_label(message.author),
        "channel_name": ch_name,
        "summary": f"Deleted message in {ch_name}",
        "before": content[:1500],
        "timestamp": now,
    })
    await _send_log_embed(client, embed)


async def handle_watcher_message_edit(
    client: discord.Client,
    before: discord.Message,
    after: discord.Message,
) -> None:
    if not _event_enabled("msg_edit"):
        return
    if after.guild is None or after.author.bot:
        return
    if (before.content or "") == (after.content or ""):
        return

    now = time.time()
    footer = _ist_footer_time(now)
    ch_name = f"#{getattr(after.channel, 'name', after.channel.id)}"
    old_txt = (before.content or "").strip() or "(Empty)"
    new_txt = (after.content or "").strip() or "(Empty)"

    embed = discord.Embed(
        title="Message Edited",
        description=f"Author: {after.author.mention} in {after.channel.mention} ([Jump to message]({after.jump_url}))",
        color=discord.Color.from_str("#F6C177"),
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_author(name=_user_label(after.author), icon_url=after.author.display_avatar.url)
    embed.add_field(name="Before", value=old_txt[:1024], inline=False)
    embed.add_field(name="After", value=new_txt[:1024], inline=False)
    embed.set_footer(text=f"User ID: {after.author.id} • {footer}")

    await _record_watcher_log({
        "event": "msg_edit",
        "user_id": after.author.id,
        "user_name": _user_label(after.author),
        "channel_name": ch_name,
        "summary": f"Edited message in {ch_name}",
        "before": old_txt[:1500],
        "after": new_txt[:1500],
        "timestamp": now,
    })
    await _send_log_embed(client, embed)


# ==============================================================================
# 3. DP / AVATAR CHANGE (512x512 BEFORE & AFTER)
# ==============================================================================

async def _fetch_avatar_bytes(url: str) -> bytes | None:
    try:
        session = await _get_http_session()
        async with session.get(url) as resp:
            if resp.status != 200:
                return None
            if resp.content_length and resp.content_length > _MAX_AVATAR_BYTES:
                return None
            chunks = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                chunks.extend(chunk)
                if len(chunks) > _MAX_AVATAR_BYTES:
                    return None
            return bytes(chunks)
    except Exception:
        return None


def _prune_avatar_dir() -> None:
    try:
        files = sorted(AVATAR_DIR.glob("*.png"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old_file in files[_MAX_AVATAR_FILES:]:
            old_file.unlink(missing_ok=True)
    except Exception:
        pass


def _process_dp_change_images(
    user_id: int,
    before_raw: bytes | None,
    after_raw: bytes | None,
) -> tuple[str | None, str | None, bytes | None]:
    """Create 512x512 PNG copies of before & after avatars and a side-by-side comparison PNG."""
    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    ts_tag = f"{user_id}_{int(time.time() * 1000)}"
    before_img = None
    after_img = None
    canvas = None
    before_file = None
    after_file = None
    combined_bytes = None

    try:
        def _load_512(raw: bytes | None) -> Image.Image:
            if raw:
                with Image.open(io.BytesIO(raw)) as im:
                    converted = im.convert("RGBA")
                    try:
                        return converted.resize((512, 512), Image.Resampling.LANCZOS)
                    finally:
                        converted.close()
            return Image.new("RGBA", (512, 512), (34, 39, 52, 255))

        before_img = _load_512(before_raw)
        after_img = _load_512(after_raw)

        before_file = f"{ts_tag}_before.png"
        after_file = f"{ts_tag}_after.png"
        before_img.save(AVATAR_DIR / before_file, format="PNG", optimize=True)
        after_img.save(AVATAR_DIR / after_file, format="PNG", optimize=True)

        # Side-by-side 512x512 before | after composite for Discord embed
        canvas = Image.new("RGBA", (1064, 544), (24, 28, 38, 255))
        canvas.paste(before_img, (16, 16), before_img)
        canvas.paste(after_img, (536, 16), after_img)
        draw = ImageDraw.Draw(canvas)
        draw.line([(532, 16), (532, 528)], fill=(122, 217, 198, 140), width=2)

        buf = io.BytesIO()
        try:
            canvas.save(buf, format="PNG", optimize=True)
            combined_bytes = buf.getvalue()
        finally:
            buf.close()

        _prune_avatar_dir()
        return before_file, after_file, combined_bytes
    except Exception as e:
        print(f"[WATCHER] DP image processing failed: {e}")
        return None, None, None
    finally:
        for img in (before_img, after_img, canvas):
            if img is not None:
                try:
                    img.close()
                except Exception:
                    pass


async def _log_dp_change(
    client: discord.Client,
    user: discord.abc.User,
    before_url: str,
    after_url: str,
    scope: str = "Global",
) -> None:
    if not _event_enabled("dp_change") or user.bot:
        return

    now = time.time()
    footer = _ist_footer_time(now)
    before_raw, after_raw = await asyncio.gather(
        _fetch_avatar_bytes(before_url),
        _fetch_avatar_bytes(after_url),
    )
    before_file, after_file, combined_bytes = await asyncio.to_thread(
        _process_dp_change_images, user.id, before_raw, after_raw
    )

    embed = discord.Embed(
        title=f"Avatar Changed ({scope})",
        description=f"{user.mention} updated their profile picture.\n**Left:** Before (512×512) • **Right:** After (512×512)",
        color=discord.Color.from_str("#C4A7E7"),
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_author(name=_user_label(user), icon_url=after_url)
    embed.set_footer(text=f"User ID: {user.id} • {footer}")

    await _record_watcher_log({
        "event": "dp_change",
        "user_id": user.id,
        "user_name": _user_label(user),
        "summary": f"Updated {scope.lower()} avatar",
        "before": before_file or "",
        "after": after_file or "",
        "timestamp": now,
    })

    if combined_bytes:
        buf = io.BytesIO(combined_bytes)
        try:
            embed.set_image(url="attachment://dp_change.png")
            await _send_log_embed(client, embed, file=discord.File(buf, filename="dp_change.png"))
        finally:
            buf.close()
    else:
        embed.set_thumbnail(url=after_url)
        await _send_log_embed(client, embed)


async def handle_watcher_user_update(
    client: discord.Client,
    before: discord.User,
    after: discord.User,
) -> None:
    if after.bot or before.display_avatar.url == after.display_avatar.url:
        return
    # Only log if user shares a guild with the bot
    if not any(g.get_member(after.id) is not None for g in client.guilds):
        return
    await _log_dp_change(
        client,
        after,
        before.display_avatar.with_size(512).url,
        after.display_avatar.with_size(512).url,
        scope="Global",
    )


# ==============================================================================
# 4. ROLE MODIFICATION & SERVER AVATAR CHANGE
# ==============================================================================

async def _find_role_audit_actor(guild: discord.Guild, target_id: int) -> discord.abc.User | None:
    """Look up who added/removed a role via Discord Audit Logs."""
    try:
        await asyncio.sleep(0.5)
        cutoff = datetime.now(timezone.utc) - timedelta(seconds=15)
        async for entry in guild.audit_logs(limit=6, action=discord.AuditLogAction.member_role_update):
            if entry.target and getattr(entry.target, "id", None) == target_id:
                if entry.created_at and entry.created_at >= cutoff:
                    return entry.user
    except (discord.Forbidden, discord.HTTPException):
        return None
    except Exception:
        return None
    return None


async def handle_watcher_member_update(
    client: discord.Client,
    before: discord.Member,
    after: discord.Member,
) -> None:
    if after.bot:
        return

    # A. Per-server avatar change
    if before.guild_avatar != after.guild_avatar and _event_enabled("dp_change"):
        await _log_dp_change(
            client,
            after,
            before.display_avatar.with_size(512).url,
            after.display_avatar.with_size(512).url,
            scope="Server",
        )

    # B. Role modification
    if before.roles != after.roles and _event_enabled("role_mod"):
        before_set = {r.id for r in before.roles if not r.is_default()}
        after_set = {r.id for r in after.roles if not r.is_default()}
        added = [r for r in after.roles if r.id in (after_set - before_set)]
        removed = [r for r in before.roles if r.id in (before_set - after_set)]
        if not added and not removed:
            return

        actor = await _find_role_audit_actor(after.guild, after.id)
        actor_mention = actor.mention if actor else "Unknown (check View Audit Log permission)"
        actor_name = _user_label(actor) if actor else "Unknown"
        actor_id = actor.id if actor else None

        now = time.time()
        footer = _ist_footer_time(now)

        if added:
            role_mentions = ", ".join(r.mention for r in added)
            role_names = [r.name for r in added]
            embed = discord.Embed(
                title="Role Added",
                description=(
                    f"**Added by:** {actor_mention}\n"
                    f"**Target:** {after.mention}\n"
                    f"**Role(s) added:** {role_mentions}"
                ),
                color=discord.Color.from_str("#7AD9C6"),
                timestamp=datetime.now(timezone.utc),
            )
            embed.set_author(name=_user_label(after), icon_url=after.display_avatar.url)
            embed.set_footer(text=f"Target ID: {after.id} • {footer}")
            await _record_watcher_log({
                "event": "role_mod",
                "action": "added",
                "user_id": after.id,
                "user_name": _user_label(after),
                "actor_id": actor_id,
                "actor_name": actor_name,
                "roles": role_names,
                "summary": f"{actor_name} added {', '.join(role_names)} to {_user_label(after)}",
                "timestamp": now,
            })
            await _send_log_embed(client, embed)

        if removed:
            role_mentions = ", ".join(r.mention for r in removed)
            role_names = [r.name for r in removed]
            embed = discord.Embed(
                title="Role Removed",
                description=(
                    f"**Removed by:** {actor_mention}\n"
                    f"**Target:** {after.mention}\n"
                    f"**Role(s) removed:** {role_mentions}"
                ),
                color=discord.Color.from_str("#F07178"),
                timestamp=datetime.now(timezone.utc),
            )
            embed.set_author(name=_user_label(after), icon_url=after.display_avatar.url)
            embed.set_footer(text=f"Target ID: {after.id} • {footer}")
            await _record_watcher_log({
                "event": "role_mod",
                "action": "removed",
                "user_id": after.id,
                "user_name": _user_label(after),
                "actor_id": actor_id,
                "actor_name": actor_name,
                "roles": role_names,
                "summary": f"{actor_name} removed {', '.join(role_names)} from {_user_label(after)}",
                "timestamp": now,
            })
            await _send_log_embed(client, embed)


# ==============================================================================
# 5. SAVE ROLES ON LEAVE / KICK / BAN & RESTORE ON REJOIN
# ==============================================================================

async def handle_watcher_member_remove(member: discord.Member) -> None:
    """Always snapshot a departing member's non-managed roles (leave, kick, or ban)."""
    if member.bot:
        return
    db = get_db()
    if db is None:
        return

    roles = [r for r in member.roles if not r.is_default() and not r.managed]
    await db[WATCHER_ROLES_COL].update_one(
        {"_id": str(member.id)},
        {
            "$set": {
                "guild_id": member.guild.id,
                "user_id": member.id,
                "user_name": _user_label(member),
                "role_ids": [r.id for r in roles],
                "role_names": [r.name for r in roles],
                "left_at": time.time(),
            }
        },
        upsert=True,
    )


async def handle_watcher_member_join(client: discord.Client, member: discord.Member) -> None:
    """Restore saved roles on rejoin if restore_roles_on_rejoin is enabled."""
    if member.bot:
        return
    if not _config_cache.get("restore_roles_on_rejoin", True):
        return
    db = get_db()
    if db is None:
        return

    doc = await db[WATCHER_ROLES_COL].find_one({"_id": str(member.id)})
    if not doc or not doc.get("role_ids"):
        return

    me = member.guild.me
    valid_roles = []
    for rid in doc["role_ids"]:
        role = member.guild.get_role(int(rid))
        if role is None or role.is_default() or role.managed:
            continue
        if me is not None and role >= me.top_role:
            continue
        if role not in member.roles:
            valid_roles.append(role)

    if not valid_roles:
        return

    try:
        await member.add_roles(*valid_roles, reason="Server Watcher: restored previous roles on rejoin")
    except (discord.Forbidden, discord.HTTPException) as e:
        print(f"[WATCHER] Could not restore roles for {member.id}: {e}")
        return

    now = time.time()
    footer = _ist_footer_time(now)
    role_names = [r.name for r in valid_roles]
    role_mentions = ", ".join(r.mention for r in valid_roles)

    embed = discord.Embed(
        title="Roles Restored on Rejoin",
        description=f"Restored **{len(valid_roles)}** saved role(s) for {member.mention}:\n{role_mentions}",
        color=discord.Color.from_str("#7AD9C6"),
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_author(name=_user_label(member), icon_url=member.display_avatar.url)
    embed.set_footer(text=f"User ID: {member.id} • {footer}")

    await _record_watcher_log({
        "event": "role_restore",
        "user_id": member.id,
        "user_name": _user_label(member),
        "roles": role_names,
        "summary": f"Restored {len(valid_roles)} role(s) on rejoin: {', '.join(role_names)}",
        "timestamp": now,
    })
    await _send_log_embed(client, embed)

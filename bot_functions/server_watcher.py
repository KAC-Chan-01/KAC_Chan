"""Server Watcher for discord.py 2.5+ (one configured logging server).

Installation in the existing project:
    from shared_functions import server_watcher  # adjust to your package
    await server_watcher.setup(bot)  # once after DB connection, e.g. in setup_hook

Alternatively load this module as a commands.Bot extension. Replace old watcher
forwarding calls when using setup so the same event isn't handled twice. Keep
other bot handlers. Manual integrations can still call the original functions.
Use guilds, members, guild_messages, message_content, voice_states, moderation
and expressions intents. Enable privileged intents in the Developer Portal too.
Keep member caching on. Configure watcher_config.log_channel_id as before.
The bot needs View Channel, Send Messages and Embed Links there, Attach Files
for snapshots, View Audit Log for role attribution and Manage Roles to restore.
Discord cannot supply missing pre-edit/deleted text for uncached messages.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import aiohttp
import discord
from PIL import Image, ImageDraw
from shared_functions.database import get_db
from shared_functions.roles import is_privileged_role

logger = logging.getLogger(__name__)
BASE_DIR = Path(__file__).resolve().parent.parent
AVATAR_DIR = BASE_DIR / "data" / "watcher_avatars"
WATCHER_CONFIG_COL = "watcher_config"
WATCHER_LOGS_COL = "watcher_logs"
WATCHER_ROLES_COL = "watcher_saved_roles"

_ORIGINAL = ("vc_join", "vc_left", "vc_move", "msg_delete", "msg_edit", "dp_change", "role_mod")
_ADDITIONS = (
    "msg_purge",
    "member_join",
    "member_leave",
    "channel_create",
    "channel_update",
    "channel_delete",
    "thread_create",
    "thread_update",
    "thread_delete",
    "role_create",
    "role_update",
    "role_delete",
    "guild_update",
    "emoji_update",
    "member_name_update",
    "member_ban",
    "member_unban",
    "member_timeout",
    "member_untimeout",
)
ALL_WATCHER_EVENTS = _ORIGINAL + _ADDITIONS
DEFAULT_WATCHER_CONFIG: dict[str, Any] = {
    "log_channel_id": None,
    "events": list(ALL_WATCHER_EVENTS),
    "restore_roles_on_rejoin": True,
}
_config_cache = {**DEFAULT_WATCHER_CONFIG, "events": list(ALL_WATCHER_EVENTS)}
_MAX_LOG_DOCS = 500
_MAX_AVATAR_FILES = 100
_log_write_count = 0
GREEN, RED, GOLD, PURPLE = 0x7AD9C6, 0xF07178, 0xF5C479, 0xC4A7E7


async def ensure_watcher_sections() -> bool:
    """Initialize atomically and upgrade old allowlists once, preserving existing choices."""
    db = get_db()
    if db is None:
        logger.warning("Watcher database not connected. Call setup again after connecting.")
        return False
    col = db[WATCHER_CONFIG_COL]
    key = {"_id": "config"}
    await col.update_one(
        key,
        {
            "$setOnInsert": {
                **DEFAULT_WATCHER_CONFIG,
                "vc_move_migrated": True,
                "watcher_events_v2": True,
            }
        },
        upsert=True,
    )
    doc = await col.find_one(key) or {}
    if not doc.get("watcher_events_v2"):
        stored = doc.get("events")
        events = list(stored) if isinstance(stored, list) else list(ALL_WATCHER_EVENTS)
        if (
            not doc.get("vc_move_migrated")
            and "vc_move" not in events
            and ("vc_join" in events or "vc_left" in events)
        ):
            events.append("vc_move")
        # A partially configured updated draft already knows the new keys.
        if events and not any(key in events for key in _ADDITIONS):
            events.extend(_ADDITIONS)
        await col.update_one(
            {"_id": "config", "events": stored, "watcher_events_v2": {"$ne": True}},
            {"$set": {"events": events, "vc_move_migrated": True, "watcher_events_v2": True}},
        )
    await reload_watcher_config()
    return True


async def reload_watcher_config() -> dict[str, Any]:
    global _config_cache
    db = get_db()
    if db is not None:
        doc = await db[WATCHER_CONFIG_COL].find_one({"_id": "config"}) or {}
        events = doc.get("events")
        channel_id = str(doc.get("log_channel_id") or "").strip()
        _config_cache = {
            "log_channel_id": int(channel_id) if channel_id.isdecimal() and len(channel_id) <= 20 else None,
            "events": [key for key in ALL_WATCHER_EVENTS if not isinstance(events, list) or key in events],
            "restore_roles_on_rejoin": bool(doc.get("restore_roles_on_rejoin", True)),
        }
    return {**_config_cache, "events": list(_config_cache["events"])}


def _event_enabled(key: str) -> bool:
    return key in _config_cache["events"]


async def _record_watcher_log(entry: dict[str, Any]) -> None:
    global _log_write_count
    try:
        db = get_db()
        if db is None:
            return
        col = db[WATCHER_LOGS_COL]
        await col.insert_one(entry)
        _log_write_count += 1
        if _log_write_count >= 50:
            _log_write_count = 0
            cursor = (
                col.find({}, {"_id": 1}).sort([("timestamp", -1), ("_id", -1)]).skip(_MAX_LOG_DOCS).limit(500)
            )
            old = [doc["_id"] async for doc in cursor]
            if old:
                await col.delete_many({"_id": {"$in": old}})
    except Exception:
        logger.exception("Watcher database write failed for %s", entry["event"])


def _clip(text: str, size: int) -> str:
    # Discord counts some characters (e.g. emoji) as two UTF-16 units.
    data = text.encode("utf-16-le", "replace")
    if len(data) <= 2 * size:
        return text
    return data[: 2 * (size - 1)].decode("utf-16-le", "ignore") + "…"


def _user_label(user) -> str:
    return f"{user.display_name} (@{user.name})"


def _channel(channel_or_id) -> str:
    return f"<#{getattr(channel_or_id, 'id', channel_or_id)}>"


def _quote(value) -> str:
    if value is None:
        return "None"
    # A topic or server description can itself refer to a channel. Keep these
    # tokens outside inline code so Discord can turn them into links.
    parts = re.split(r"(<#\d+>)", _clip(str(value).replace("`", "ˋ"), 450))
    return "".join(part if i % 2 else f"`{part}`" for i, part in enumerate(parts) if part) or "(Empty)"


async def _emit(
    client,
    guild,
    key,
    title,
    description,
    *,
    user=None,
    color=PURPLE,
    fields=(),
    extra=None,
    image=None,
    timestamp=None,
):
    """One rendering path for Discord and the existing database log."""
    if key != "role_restore" and not _event_enabled(key):
        return
    guild_id = getattr(guild, "id", guild)
    if not guild_id:
        return
    channel_id = _config_cache.get("log_channel_id")
    channel = client.get_channel(channel_id) if client and channel_id else None
    if channel is not None and getattr(getattr(channel, "guild", None), "id", None) != guild_id:
        return
    now = time.time() if timestamp is None else timestamp
    entry = {
        "event": key,
        "guild_id": guild_id,
        "timestamp": now,
        "summary": _clip(f"{title}: {description}", 1500),
        **(extra or {}),
    }
    embed = discord.Embed(title=title, color=color)
    if user is not None:
        label = _user_label(user)
        entry.update(user_id=user.id, user_name=label)
        embed.set_author(name=_clip(label, 256), icon_url=user.display_avatar.url)
        identity = f"User ID: {user.id}"
    else:
        identity = f"Server ID: {guild_id}"

    # Native footer text is plain. A final line/field renders Discord's localized
    # short date/time. Omit Embed.timestamp so there is no second "Today at …".
    line = f"**{identity} • <t:{int(now)}:f>**"
    if fields:
        embed.description = _clip(description, 2800)
        for name, value in fields:
            embed.add_field(name=name, value=_clip(value, 1024) or "(Empty)", inline=False)
        embed.add_field(name="\u200b", value=line, inline=False)
    else:
        embed.description = _clip(description, 3950) + "\n\n" + line
    await _record_watcher_log(entry)
    if not client or not channel_id:
        return
    try:
        if channel is None:
            channel = await client.fetch_channel(channel_id)
        if getattr(getattr(channel, "guild", None), "id", None) != guild_id:
            return
        if not isinstance(channel, discord.abc.Messageable):
            logger.error("Watcher channel %s cannot receive messages", channel_id)
            return
        options = {"embed": embed, "allowed_mentions": discord.AllowedMentions.none()}
        if image:
            embed.set_image(url="attachment://dp_change.png")
            try:
                with io.BytesIO(image) as buf:
                    await channel.send(file=discord.File(buf, filename="dp_change.png"), **options)
                return
            except discord.HTTPException:
                embed.set_image(url=None)
                embed.set_thumbnail(url=user.display_avatar.url)
                logger.warning("Avatar attachment failed, sending text log instead")
        elif key == "dp_change":
            embed.set_thumbnail(url=user.display_avatar.url)
        await channel.send(**options)
    except (discord.DiscordException, aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError):
        logger.exception("Cannot send watcher event %s to channel %s", key, channel_id)


# Voice state changes
async def handle_watcher_voice_state(client, member, before, after):
    old, new = before.channel, after.channel
    if member.bot or getattr(old, "id", None) == getattr(new, "id", None):
        return
    if old and new:
        key, title, color = "vc_move", "Voice Channel Switched", GOLD
        source, target = _channel(old), _channel(new)
        action = f"moved from **{source}** to **{target}**"
        details = {
            "channel_name": f"{source} to {target}",
            "from_channel": source,
            "to_channel": target,
            "from_channel_id": old.id,
            "to_channel_id": new.id,
        }
    else:
        channel = new or old
        if new:
            key, title, color, verb = "vc_join", "Voice Channel Joined", GREEN, "joined"
        else:
            key, title, color, verb = "vc_left", "Voice Channel Left", RED, "left"
        action = f"{verb} **{_channel(channel)}**"
        details = {"channel_name": _channel(channel), "channel_id": channel.id}
    await _emit(
        client,
        member.guild,
        key,
        title,
        f"**{member.mention}** {action}",
        user=member,
        color=color,
        extra=details,
    )


# Message changes
def _message_text(message):
    text = message.content or ""
    names = ", ".join(
        f"{a.filename} ({a.description})" if getattr(a, "description", None) else a.filename
        for a in message.attachments
    )
    if names:
        text += f"\n[Attachments: {names}]"
    return text if text.strip() else "(No text available)"


def _message_data(message):
    return {
        "channel_id": message.channel.id,
        "channel_name": _channel(message.channel),
        "message_id": message.id,
    }


async def handle_watcher_message_delete(client, message):
    if not message.guild or message.author.bot or not _event_enabled("msg_delete"):
        return
    content = _message_text(message)
    await _emit(
        client,
        message.guild,
        "msg_delete",
        "Message Deleted",
        f"Author: {message.author.mention} in {_channel(message.channel)}",
        user=message.author,
        color=RED,
        fields=[("Deleted content", discord.utils.escape_markdown(content))],
        extra={**_message_data(message), "before": content[:1500]},
    )


async def handle_watcher_message_edit(client, before, after):
    if not after.guild or after.author.bot or not _event_enabled("msg_edit"):
        return
    if before is not None:

        def signature(message):
            return message.content, [
                (a.id, a.filename, getattr(a, "description", None)) for a in message.attachments
            ]

        if signature(before) == signature(after):
            return  # e.g. automatic link preview
    old = _message_text(before) if before is not None else "(Original message was not cached)"
    new = _message_text(after)
    await _emit(
        client,
        after.guild,
        "msg_edit",
        "Message Edited",
        f"Author: {after.author.mention} in {_channel(after.channel)} ([Jump to message]({after.jump_url}))",
        user=after.author,
        color=GOLD,
        fields=[
            ("Before", discord.utils.escape_markdown(old)),
            ("After", discord.utils.escape_markdown(new)),
        ],
        extra={**_message_data(after), "before": old[:1500], "after": new[:1500]},
    )


async def handle_watcher_raw_message_delete(client, payload):
    if not payload.guild_id or payload.cached_message is not None:
        return  # on_message_delete handles cached messages
    await _emit(
        client,
        payload.guild_id,
        "msg_delete",
        "Message Deleted",
        f"Message `{payload.message_id}` deleted in {_channel(payload.channel_id)}. "
        "Author and text unavailable (message not cached).",
        color=RED,
        extra={
            "message_id": payload.message_id,
            "channel_id": payload.channel_id,
            "channel_name": _channel(payload.channel_id),
        },
    )


async def handle_watcher_raw_message_edit(client, payload):
    if not payload.guild_id or payload.cached_message is not None:
        return
    data = payload.data
    if not data.get("edited_timestamp") or not ("content" in data or "attachments" in data):
        return
    await handle_watcher_message_edit(client, None, payload.message)


async def _purge(client, guild, channel_id, messages, ids):
    if not guild or not ids or not _event_enabled("msg_purge"):
        return
    authors = sorted({_user_label(m.author) for m in messages if m.author})
    mentions = sorted({m.author.mention for m in messages if m.author})
    await _emit(
        client,
        guild,
        "msg_purge",
        "Messages Purged",
        f"**Messages removed:** {len(ids)} in {_channel(channel_id)}\n"
        f"**Cached messages:** {len(messages)}\n**Known authors:** {', '.join(mentions) or 'Unknown'}",
        color=RED,
        extra={
            "channel_id": channel_id,
            "channel_name": _channel(channel_id),
            "count": len(ids),
            "message_ids": sorted(ids),
            "authors": authors,
        },
    )


async def handle_watcher_raw_bulk_message_delete(client, payload):
    # Only register the raw event. The normal event omits uncached IDs.
    await _purge(client, payload.guild_id, payload.channel_id, payload.cached_messages, payload.message_ids)


async def handle_watcher_bulk_message_delete(client, messages):
    """Compatibility for callers that already forward the cached bulk event."""
    if messages:
        await _purge(client, messages[0].guild, messages[0].channel.id, messages, {m.id for m in messages})


# Member profiles, timeouts and roles
async def close_watcher_session():
    """Legacy shutdown hook. discord.py now owns the avatar HTTP session."""


async def _read_avatar(asset):
    try:
        try:
            target = asset.replace(size=512, format="png")
        except ValueError:
            target = asset
        data = await asyncio.wait_for(target.read(), timeout=12)
        if len(data) <= 8 * 1024 * 1024:
            return data
    except (discord.DiscordException, aiohttp.ClientError, OSError, asyncio.TimeoutError, ValueError):
        logger.debug("Could not read avatar", exc_info=True)
    return None


def _process_dp_change_images(user_id, before_raw, after_raw):
    """Save available snapshots and generate a labelled comparison off the event loop."""
    names = ["", ""]
    tag = f"{user_id}_{time.time_ns()}"
    with Image.new("RGBA", (1064, 566), (24, 28, 38, 255)) as canvas:
        draw = ImageDraw.Draw(canvas)
        for index, (raw, label) in enumerate(((before_raw, "Before"), (after_raw, "After"))):
            x = 16 + index * 520
            draw.text((x, 10), label, fill="white")
            try:
                if not raw:
                    raise ValueError("Missing asset")
                with Image.open(io.BytesIO(raw)) as source:
                    if source.width * source.height > 4096 * 4096:
                        raise ValueError("Avatar dimensions too large")
                    with source.convert("RGBA") as converted:
                        avatar = converted.resize((512, 512), Image.Resampling.LANCZOS)
            except (OSError, ValueError, Image.DecompressionBombError):
                draw.text((x + 215, 280), "Unavailable", fill="white")
                continue
            with avatar:
                canvas.alpha_composite(avatar, (x, 38))
                try:
                    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
                    name = f"{tag}_{label.lower()}.png"
                    avatar.save(AVATAR_DIR / name)
                    names[index] = name
                except OSError:
                    logger.warning("Unable to save watcher avatar", exc_info=True)
        try:
            files = sorted(AVATAR_DIR.glob("*_*_*.png"), key=lambda p: p.stat().st_mtime_ns, reverse=True)
            for path in files[_MAX_AVATAR_FILES:]:
                if path.stem.endswith(("_before", "_after")):
                    path.unlink(missing_ok=True)
        except OSError:
            logger.debug("Could not prune snapshots", exc_info=True)
        with io.BytesIO() as out:
            canvas.save(out, format="PNG")
            return names[0], names[1], out.getvalue()


async def _log_dp_change(client, guild, before, after, scope):
    if not _event_enabled("dp_change") or after.bot:
        return
    now = time.time()
    left, right = await asyncio.gather(
        _read_avatar(before.display_avatar), _read_avatar(after.display_avatar)
    )
    old = new = ""
    image = None
    if left or right:
        try:
            old, new, image = await asyncio.to_thread(_process_dp_change_images, after.id, left, right)
        except Exception:
            logger.exception("Avatar comparison failed")
    await _emit(
        client,
        guild,
        "dp_change",
        f"Avatar Changed ({scope})",
        f"{after.mention} updated their {scope.lower()} profile picture.",
        user=after,
        image=image,
        timestamp=now,
        extra={
            "before": old,
            "after": new,
            "before_url": str(before.display_avatar.url),
            "after_url": str(after.display_avatar.url),
            "scope": scope,
        },
    )


async def _name_changes(client, guild, before, after, attributes):
    changes, details = [], {}
    for attr, label in attributes:
        old, new = getattr(before, attr, None), getattr(after, attr, None)
        if old != new:
            changes.append(f"**{label}:** {_quote(old)} → {_quote(new)}")
            details[f"before_{attr}"] = old
            details[f"after_{attr}"] = new
    if changes:
        await _emit(
            client,
            guild,
            "member_name_update",
            "Member Name Changed",
            after.mention + "\n" + "\n".join(changes),
            user=after,
            extra=details,
        )


async def handle_watcher_user_update(client, before, after):
    if after.bot:
        return
    # A global change is dispatched once, even if the user shares several guilds.
    channel_id = _config_cache.get("log_channel_id")
    destination = client.get_channel(channel_id) if channel_id else None
    guilds = [destination.guild] if destination and hasattr(destination, "guild") else client.guilds
    guild = next((g for g in guilds if g.get_member(after.id) is not None), None)
    if guild is None:
        return
    await _name_changes(client, guild, before, after, (("name", "Username"), ("global_name", "Display name")))
    if before.display_avatar.url != after.display_avatar.url:
        await _log_dp_change(client, guild, before, after, "Global")


async def handle_watcher_member_name_update(client, before, after):
    if not after.bot:
        await _name_changes(client, after.guild, before, after, (("nick", "Nickname"),))


async def handle_watcher_member_timeout_update(client, before, after):
    old, new = before.timed_out_until, after.timed_out_until
    if after.bot or old == new:
        return
    now = discord.utils.utcnow()
    if new and new > now:
        title = "Member Timeout Updated" if old and old > now else "Member Timed Out"
        await _emit(
            client,
            after.guild,
            "member_timeout",
            title,
            f"{after.mention} is timed out until <t:{int(new.timestamp())}:F>.",
            user=after,
            color=GOLD,
            extra={"timeout_until": new.timestamp()},
        )
    elif old is not None:
        expired = old <= now
        title = "Member Timeout Expired" if expired else "Member Timeout Removed"
        await _emit(
            client,
            after.guild,
            "member_untimeout",
            title,
            f"The timeout for {after.mention} " + ("expired." if expired else "was removed."),
            user=after,
            color=GREEN,
            extra={"previous_timeout_until": old.timestamp()},
        )


async def _role_actors(guild, target_id, added, removed):
    """Require a recent matching target, direction and role set before attributing."""
    found = {}
    if not guild.me or not guild.me.guild_permissions.view_audit_log:
        return found
    try:
        await asyncio.sleep(0.6)
        cutoff = discord.utils.utcnow() - timedelta(seconds=15)
        async for entry in guild.audit_logs(
            limit=12, action=discord.AuditLogAction.member_role_update, after=cutoff, oldest_first=False
        ):
            if getattr(entry.target, "id", None) != target_id or entry.created_at < cutoff:
                continue
            for action, roles, diff in (("added", added, entry.after), ("removed", removed, entry.before)):
                if roles and {r.id for r in roles} == {r.id for r in getattr(diff, "roles", [])}:
                    found.setdefault(action, entry.user)
    except (discord.DiscordException, aiohttp.ClientError, OSError, asyncio.TimeoutError):
        logger.debug("Role audit lookup failed", exc_info=True)
    return found


async def _member_roles(client, before, after):
    if not _event_enabled("role_mod"):
        return
    old = {r.id: r for r in before.roles if not r.is_default()}
    new = {r.id: r for r in after.roles if not r.is_default()}
    added = [role for rid, role in new.items() if rid not in old]
    removed = [role for rid, role in old.items() if rid not in new]
    if not (added or removed):
        return
    actors = await _role_actors(after.guild, after.id, added, removed)
    for action, roles, color in (("added", added, GREEN), ("removed", removed, RED)):
        if not roles:
            continue
        actor = actors.get(action)
        actor_name = _user_label(actor) if actor else "Unknown"
        await _emit(
            client,
            after.guild,
            "role_mod",
            f"Role {action.title()}",
            f"**{action.title()} by:** {actor.mention if actor else 'Unknown'}\n"
            f"**Target:** {after.mention}\n**Roles {action}:** " + ", ".join(r.mention for r in roles),
            user=after,
            color=color,
            extra={
                "action": action,
                "roles": [r.name for r in roles],
                "actor_name": actor_name,
                "actor_id": getattr(actor, "id", None),
            },
        )


async def handle_watcher_member_update(client, before, after):
    if after.bot:
        return
    # Global name and avatar changes are handled by on_user_update.
    jobs = [
        handle_watcher_member_name_update(client, before, after),
        handle_watcher_member_timeout_update(client, before, after),
        _member_roles(client, before, after),
    ]
    if before.guild_avatar != after.guild_avatar:
        jobs.append(_log_dp_change(client, after.guild, before, after, "Server"))
    await asyncio.gather(*jobs)


async def _save_roles(member, guild_id):
    db = get_db()
    if db is None:
        return
    # An uncached leave carries only a User. Write an empty snapshot in that
    # case so a future join cannot reuse roles from an older membership.
    roles = [r for r in getattr(member, "roles", ()) if not r.is_default() and not r.managed]
    await db[WATCHER_ROLES_COL].update_one(
        {"_id": f"{guild_id}:{member.id}"},
        {
            "$set": {
                "guild_id": guild_id,
                "user_id": member.id,
                "user_name": _user_label(member),
                "role_ids": [r.id for r in roles],
                "role_names": [r.name for r in roles],
                "left_at": time.time(),
            }
        },
        upsert=True,
    )


async def _restore_roles(client, member):
    db = get_db()
    guild, me = member.guild, member.guild.me
    if db is None or not me or not me.guild_permissions.manage_roles:
        return
    col = db[WATCHER_ROLES_COL]
    doc = await col.find_one({"_id": f"{guild.id}:{member.id}"})
    if doc is None:
        # Older snapshots were keyed only by user ID. Never reuse another guild's roles.
        doc = await col.find_one({"_id": str(member.id), "guild_id": guild.id})
    if not doc or doc.get("guild_id") != guild.id:
        return
    restored = []
    skipped_privileged = []
    for rid in doc.get("role_ids") or []:
        if not str(rid).isdecimal():
            continue
        role = guild.get_role(int(rid))
        if not role or role.is_default() or role.managed or role >= me.top_role:
            continue
        if is_privileged_role(role):
            if role not in skipped_privileged:
                skipped_privileged.append(role)
            continue
        if role in member.roles or role in restored:
            continue
        try:
            await member.add_roles(role, reason="Server Watcher: restored previous roles on rejoin")
            restored.append(role)
        except discord.HTTPException:
            logger.warning("Failed to restore role %s for %s", role.id, member.id, exc_info=True)
    if restored or skipped_privileged:
        lines = []
        if restored:
            lines.append(
                f"Restored **{len(restored)}** saved role(s) for {member.mention}:\n"
                + ", ".join(r.mention for r in restored)
            )
        if skipped_privileged:
            lines.append(
                f"Skipped **{len(skipped_privileged)}** privileged role(s) (manual review required):\n"
                + ", ".join(r.mention for r in skipped_privileged)
            )
        await _emit(
            client,
            guild,
            "role_restore",
            "Roles Restored on Rejoin" if restored else "Privileged Roles Skipped on Rejoin",
            "\n\n".join(lines),
            user=member,
            color=GREEN if restored else GOLD,
            extra={
                "roles": [r.name for r in restored],
                "skipped_privileged_roles": [r.name for r in skipped_privileged],
            },
        )


async def handle_watcher_member_join(client, member):
    if member.bot:
        return
    await _emit(
        client,
        member.guild,
        "member_join",
        "Member Joined",
        f"{member.mention} joined the server.",
        user=member,
        color=GREEN,
        extra={"account_created_at": member.created_at.timestamp()},
    )
    if _config_cache.get("restore_roles_on_rejoin", True):
        try:
            await _restore_roles(client, member)
        except Exception:
            logger.exception("Could not restore roles for %s", member.id)


async def _leave(client, guild, user):
    if not user.bot:
        try:
            await _save_roles(user, getattr(guild, "id", guild))
        except Exception:
            logger.exception("Could not save roles for %s", user.id)
        await _emit(
            client,
            guild,
            "member_leave",
            "Member Left",
            f"{user.mention} left the server.",
            user=user,
            color=RED,
        )


async def handle_watcher_member_remove(member, *, client=None):
    """Keep the original single-argument callback usable."""
    if member.bot:
        return
    if client is None:
        get_client = getattr(getattr(member, "_state", None), "_get_client", None)
        client = get_client() if get_client else None
    await _leave(client, member.guild, member)


handle_watcher_member_join_event = handle_watcher_member_join


async def handle_watcher_member_leave_event(client, member):
    await handle_watcher_member_remove(member, client=client)


async def handle_watcher_raw_member_remove(client, payload):
    if not isinstance(payload.user, discord.Member):
        await _leave(client, payload.guild_id, payload.user)


async def handle_watcher_member_ban(client, guild, user):
    await _emit(
        client, guild, "member_ban", "Member Banned", f"{user.mention} was banned.", user=user, color=RED
    )


async def handle_watcher_member_unban(client, guild, user):
    await _emit(
        client,
        guild,
        "member_unban",
        "Member Unbanned",
        f"{user.mention} was unbanned.",
        user=user,
        color=GREEN,
    )


# Server, channel, thread and role settings
_CHANNEL_FIELDS = (
    "name",
    "type",
    "category_id",
    "position",
    "topic",
    "slowmode_delay",
    "nsfw",
    "bitrate",
    "user_limit",
    "rtc_region",
    "video_quality_mode",
    "overwrites",
    "default_auto_archive_duration",
    "default_thread_slowmode_delay",
    "available_tags",
    "default_reaction_emoji",
    "default_sort_order",
    "default_layout",
    "flags",
)
_THREAD_FIELDS = (
    "name",
    "archived",
    "locked",
    "invitable",
    "slowmode_delay",
    "auto_archive_duration",
    "applied_tags",
    "flags",
    "parent_id",
)
_ROLE_FIELDS = (
    "name",
    "permissions",
    "colour",
    "secondary_colour",
    "tertiary_colour",
    "hoist",
    "mentionable",
    "position",
    "icon",
    "unicode_emoji",
    "flags",
)
_GUILD_FIELDS = (
    "name",
    "description",
    "owner_id",
    "icon",
    "banner",
    "splash",
    "discovery_splash",
    "verification_level",
    "explicit_content_filter",
    "default_notifications",
    "mfa_level",
    "nsfw_level",
    "afk_timeout",
    "preferred_locale",
    "features",
    "vanity_url_code",
    "premium_tier",
    "premium_subscription_count",
    "premium_progress_bar_enabled",
    "system_channel",
    "system_channel_flags",
    "rules_channel",
    "public_updates_channel",
    "safety_alerts_channel",
    "afk_channel",
    "widget_channel",
    "widget_enabled",
)


def _format_value(attr, value):
    if value is None:
        return "None"
    if attr in ("category_id", "parent_id") or attr.endswith("_channel"):
        return _channel(value)
    if attr == "owner_id":
        return f"<@{value}>"
    if isinstance(value, (list, tuple)):
        return _quote(", ".join(str(item) for item in value) or "None")
    if attr.endswith("flags"):
        return _quote(getattr(value, "value", value))
    return _quote(value)


def _changes(before, after, attributes):
    lines = []
    for attr in attributes:
        old, new = getattr(before, attr, None), getattr(after, attr, None)
        if old == new:
            continue
        label = attr.replace("_id", "").replace("_", " ").capitalize()
        if attr == "overwrites":
            changed = [target for target in (old.keys() | new.keys()) if old.get(target) != new.get(target)]
            targets = ", ".join(getattr(t, "mention", f"`{t.id}`") for t in changed)
            lines.append("**Permission overrides changed:** " + _clip(targets, 650))
        elif attr == "permissions":
            was = dict(old)
            deltas = [("+" if enabled else "−") + name for name, enabled in new if was.get(name) != enabled]
            lines.append("**Permissions:** " + _quote(", ".join(deltas) or f"{old.value} → {new.value}"))
        elif attr in ("icon", "banner", "splash", "discovery_splash"):
            lines.append(f"**{label}:** " + ("Removed" if not new else "Changed"))
        else:
            lines.append(f"**{label}:** {_format_value(attr, old)} → {_format_value(attr, new)}")
    # The gateway can signal settings not exposed by the installed discord.py version.
    return lines or ["Discord reported an update without a visible settings difference."]


async def handle_watcher_channel_create(client, channel):
    await _emit(
        client,
        channel.guild,
        "channel_create",
        "Channel Created",
        f"{_channel(channel)} was created.",
        color=GREEN,
        extra={"channel_id": channel.id, "channel_name": channel.name},
    )


async def handle_watcher_channel_update(client, before, after):
    changes = _changes(before, after, _CHANNEL_FIELDS)
    await _emit(
        client,
        after.guild,
        "channel_update",
        "Channel Updated",
        _channel(after) + "\n" + "\n".join(changes),
        extra={"channel_id": after.id, "channel_name": after.name, "changes": changes},
    )


async def handle_watcher_channel_delete(client, channel):
    await _emit(
        client,
        channel.guild,
        "channel_delete",
        "Channel Deleted",
        f"{_channel(channel)} ({_quote('#' + channel.name)}, ID `{channel.id}`) was deleted.",
        color=RED,
        extra={"channel_id": channel.id, "channel_name": channel.name},
    )


def _thread_label(thread_id, parent_id):
    return _channel(thread_id) + (f" in {_channel(parent_id)}" if parent_id else "")


async def handle_watcher_thread_create(client, thread):
    await _emit(
        client,
        thread.guild,
        "thread_create",
        "Thread Created",
        f"{_thread_label(thread.id, thread.parent_id)} was created.",
        color=GREEN,
        extra={"thread_id": thread.id, "thread_name": thread.name, "parent_id": thread.parent_id},
    )


async def handle_watcher_thread_update(client, before, after):
    changes = _changes(before, after, _THREAD_FIELDS)
    await _emit(
        client,
        after.guild,
        "thread_update",
        "Thread Updated",
        _thread_label(after.id, after.parent_id) + "\n" + "\n".join(changes),
        extra={
            "thread_id": after.id,
            "thread_name": after.name,
            "parent_id": after.parent_id,
            "changes": changes,
        },
    )


async def handle_watcher_raw_thread_update(client, payload):
    if payload.thread is None:
        name = payload.data.get("name")
        await _emit(
            client,
            payload.guild_id,
            "thread_update",
            "Thread Updated",
            f"{_thread_label(payload.thread_id, payload.parent_id)} ({_quote(name)}) was updated. "
            "Previous settings were not cached.",
            extra={"thread_id": payload.thread_id, "thread_name": name, "parent_id": payload.parent_id},
        )


async def _thread_deleted(client, guild, thread_id, parent_id, name):
    label = f"{_quote(name)}, " if name else ""
    await _emit(
        client,
        guild,
        "thread_delete",
        "Thread Deleted",
        f"{_thread_label(thread_id, parent_id)} ({label}ID `{thread_id}`) was deleted.",
        color=RED,
        extra={"thread_id": thread_id, "thread_name": name, "parent_id": parent_id},
    )


async def handle_watcher_thread_delete(client, thread):
    await _thread_deleted(client, thread.guild, thread.id, thread.parent_id, thread.name)


async def handle_watcher_raw_thread_delete(client, payload):
    if payload.thread is None:
        await _thread_deleted(client, payload.guild_id, payload.thread_id, payload.parent_id, None)


async def handle_watcher_role_create(client, role):
    await _emit(
        client,
        role.guild,
        "role_create",
        "Role Created",
        f"{role.mention} was created.",
        color=GREEN,
        extra={"role_id": role.id, "role_name": role.name},
    )


async def handle_watcher_role_update(client, before, after):
    changes = _changes(before, after, _ROLE_FIELDS)
    await _emit(
        client,
        after.guild,
        "role_update",
        "Role Updated",
        after.mention + "\n" + "\n".join(changes),
        extra={"role_id": after.id, "role_name": after.name, "changes": changes},
    )


async def handle_watcher_role_delete(client, role):
    await _emit(
        client,
        role.guild,
        "role_delete",
        "Role Deleted",
        f"{_quote(role.name)} (ID `{role.id}`) was deleted.",
        color=RED,
        extra={"role_id": role.id, "role_name": role.name},
    )


async def handle_watcher_guild_update(client, before, after):
    changes = _changes(before, after, _GUILD_FIELDS)
    await _emit(
        client, after, "guild_update", "Server Updated", "\n".join(changes), extra={"changes": changes}
    )


async def handle_watcher_guild_emojis_update(client, guild, before, after):
    old = {e.id: e for e in before}
    new = {e.id: e for e in after}
    added = [e for e in after if e.id not in old]
    removed = [e for e in before if e.id not in new]
    renamed, updated, lines = [], [], []
    if added:
        lines.append("**Added:** " + ", ".join(str(e) for e in added))
    if removed:
        lines.append("**Removed:** " + ", ".join(_quote(f":{e.name}:") for e in removed))
    for eid in old.keys() & new.keys():
        a, b = old[eid], new[eid]
        if a.name != b.name:
            renamed.append({"before": a.name, "after": b.name})
            lines.append(f"**Renamed:** {_quote(a.name)} → {_quote(b.name)}")
        if a.available != b.available or {r.id for r in a.roles} != {r.id for r in b.roles}:
            updated.append(b.name)
            lines.append(f"**Availability or role access changed:** {b}")
    if lines:
        await _emit(
            client,
            guild,
            "emoji_update",
            "Server Emojis Updated",
            "\n".join(lines),
            extra={
                "added": [e.name for e in added],
                "removed": [e.name for e in removed],
                "renamed": renamed,
                "updated": updated,
            },
        )


# Registration. Raw listeners supplement missing cache entries only, except for
# bulk deletion where the raw event alone includes the complete set of IDs.
_LISTENERS = {
    "on_voice_state_update": handle_watcher_voice_state,
    "on_message_edit": handle_watcher_message_edit,
    "on_raw_message_edit": handle_watcher_raw_message_edit,
    "on_message_delete": handle_watcher_message_delete,
    "on_raw_message_delete": handle_watcher_raw_message_delete,
    "on_raw_bulk_message_delete": handle_watcher_raw_bulk_message_delete,
    "on_member_join": handle_watcher_member_join,
    "on_member_remove": handle_watcher_member_leave_event,
    "on_raw_member_remove": handle_watcher_raw_member_remove,
    "on_member_update": handle_watcher_member_update,
    "on_user_update": handle_watcher_user_update,
    "on_member_ban": handle_watcher_member_ban,
    "on_member_unban": handle_watcher_member_unban,
    "on_guild_channel_create": handle_watcher_channel_create,
    "on_guild_channel_update": handle_watcher_channel_update,
    "on_guild_channel_delete": handle_watcher_channel_delete,
    "on_thread_create": handle_watcher_thread_create,
    "on_thread_update": handle_watcher_thread_update,
    "on_raw_thread_update": handle_watcher_raw_thread_update,
    "on_thread_delete": handle_watcher_thread_delete,
    "on_raw_thread_delete": handle_watcher_raw_thread_delete,
    "on_guild_role_create": handle_watcher_role_create,
    "on_guild_role_update": handle_watcher_role_update,
    "on_guild_role_delete": handle_watcher_role_delete,
    "on_guild_update": handle_watcher_guild_update,
    "on_guild_emojis_update": handle_watcher_guild_emojis_update,
}


def _listener(client, handler, previous=None):
    async def callback(*args):
        if previous is None:
            await handler(client, *args)
        else:
            await asyncio.gather(previous(*args), handler(client, *args))

    return callback


def register_watcher_events(client: discord.Client) -> None:
    """Idempotent. For a plain Client call after declaring other @client.event callbacks."""
    if getattr(client, "_server_watcher_listeners", None):
        return
    intents = client.intents
    required = (
        "guilds",
        "members",
        "guild_messages",
        "message_content",
        "voice_states",
        "moderation",
        "expressions",
    )
    missing = [key for key in required if not getattr(intents, key, False)]
    if missing:
        logger.warning("Missing Discord intents for full watcher coverage: %s", ", ".join(missing))
    installed = {}
    use_listeners = callable(getattr(client, "add_listener", None))
    for event, handler in _LISTENERS.items():
        previous = None if use_listeners else getattr(client, event, None)
        callback = _listener(client, handler, previous)
        if use_listeners:
            client.add_listener(callback, event)
        else:
            setattr(client, event, callback)
        installed[event] = (callback, previous)
    client._server_watcher_listeners = installed


async def setup(bot: discord.Client) -> None:
    """Call once after connecting the database, or use Bot.load_extension."""
    await ensure_watcher_sections()
    register_watcher_events(bot)


async def teardown(bot: discord.Client) -> None:
    for event, (callback, previous) in getattr(bot, "_server_watcher_listeners", {}).items():
        if callable(getattr(bot, "remove_listener", None)):
            bot.remove_listener(callback, event)
        elif getattr(bot, event, None) is callback:
            if previous is None:
                delattr(bot, event)
            else:
                setattr(bot, event, previous)
    bot._server_watcher_listeners = {}
    await close_watcher_session()

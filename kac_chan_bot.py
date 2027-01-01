import asyncio
import os
import random
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from bot_functions.auto_roles import (
    build_role_modify_panel,
    build_role_setup_modal,
    ensure_role_sections,
    register_role_views,
    send_role_post_preview,
)
from bot_functions.birthdays import (
    add_birthday_message,
    build_birthday_calendar,
    build_birthday_config_panel,
    build_birthday_modify_panel,
    build_birthday_remove_panel,
    build_test_birthday_card,
    edit_birthday_message,
    ensure_birthday_sections,
    get_ist_now,
    get_user_birthday_view,
    list_birthday_messages,
    remove_birthday_message,
    start_birthday_loop,
    sync_ntp_time,
)
from bot_functions.bot_config import (
    EphemeralRedirected,
    build_bot_config_view,
    check_command_channel_allowed,
    defer_command_response,
    ensure_bot_config_sections,
    send_command_followup,
    send_command_response,
)
from shared_functions.database import check_db_on_startup, close_db, get_db
from bot_functions.honeypot import (
    build_honeypot_config_view,
    build_honeypot_logs_view,
    ensure_honeypot_sections,
    get_honeypot_count,
    handle_honeypot_channel_delete,
    handle_honeypot_member_unban,
    handle_honeypot_message,
    list_honeypot_channels,
    register_honeypot_views,
    set_honeypot_punishment_mode,
    start_honeypot_loop,
)
from bot_functions.leveling import (
    build_config_view,
    build_leaderboard_view,
    build_level_view,
    build_xp_modify_panel,
    ensure_leveling_sections,
    flush_all_voice_sessions,
    get_display_mode,
    get_voice_runtime_stats,
    handle_chat_xp,
    handle_member_leave,
    handle_member_rejoin,
    handle_voice_state_update,
    set_display_mode_callback,
    start_voice_xp_loop,
)
from bot_functions.persona import ensure_persona_sections, reload_persona_interval, start_persona_loop
from bot_functions.rank_card import (
    build_rankcard_set_panel,
    generate_rank_card_file,
    reset_card_prefs,
    save_card_background,
    save_card_prefs,
)
from bot_functions import server_watcher
from shared_functions.bridge import start_bot_bridge, stop_bot_bridge
from shared_functions.state import BotState, derive_role_menu_state, get_system_snapshot, transition
from bot_functions.ui import (
    ACCENT_BIRTHDAY,
    ACCENT_PRIMARY,
    ACCENT_TEAL,
    EMOJI_BIRTHDAY,
    EMOJI_STATUS,
    OwnedLayoutView,
    v2_card,
    v2_error,
    v2_info,
    v2_result,
    v2_success,
)

# 1. Load token from .env (or token.env) next to this file
BASE_DIR = Path(__file__).resolve().parent
env_file = BASE_DIR / ".env" if (BASE_DIR / ".env").exists() else BASE_DIR / "token.env"
load_dotenv(env_file)

TOKEN = os.getenv("BOT_TOKEN", "").strip()
GUILD_ID = os.getenv("GUILD_ID", "").strip()
MONGO_URI = os.getenv("MONGO_URI", "").strip()
MONGO_DB = os.getenv("MONGO_DB", "kac_chan").strip() or "kac_chan"

if not TOKEN or TOKEN == "paste_your_discord_bot_token_here":
    raise SystemExit(f"BOT_TOKEN is missing. Add it to {env_file}")

# 2. Bot setup
intents = discord.Intents.default()
intents.guilds = True
intents.members = True
intents.guild_messages = True
intents.message_content = True
intents.voice_states = True
intents.moderation = True
intents.expressions = True

class KacCommandTree(app_commands.CommandTree):
    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        return await check_command_channel_allowed(interaction)

    async def on_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError) -> None:
        if isinstance(error, app_commands.CheckFailure) and interaction.response.is_done():
            return
        if isinstance(error, EphemeralRedirected) or (
            isinstance(error, app_commands.CommandInvokeError)
            and isinstance(error.original, EphemeralRedirected)
        ):
            return
        import uuid
        err_ref = uuid.uuid4().hex[:8]
        await super().on_error(interaction, error)
        try:
            card = v2_error(
                f"Something went wrong while running this command. Please try again later. (`ref: {err_ref}`)",
                title="Command Failed",
            )
            if interaction.response.is_done():
                await interaction.followup.send(view=card, ephemeral=True)
            else:
                await interaction.response.send_message(view=card, ephemeral=True)
        except Exception:
            pass


client = commands.Bot(
    command_prefix="+",
    intents=intents,
    tree_cls=KacCommandTree,
    status=discord.Status.idle,
    activity=discord.CustomActivity(name="I wasn't waiting... ♥"),
)

synced_once = False

# Graceful shutdown hook: flush pending Voice XP & close MongoDB cleanly on SIGINT/SIGTERM
_orig_close = client.close


async def _graceful_close():
    transition("bot", BotState.SHUTTING_DOWN, "Flushing voice XP & closing DB")
    try:
        await stop_bot_bridge()
    except Exception as e:
        print(f"[SHUTDOWN] Bridge stop error: {e}")
    try:
        flushed = await flush_all_voice_sessions()
        if flushed:
            print(f"[SHUTDOWN] Flushed {flushed} pending voice XP session(s) to MongoDB.")
    except Exception as e:
        print(f"[SHUTDOWN] Voice XP flush error: {e}")
    try:
        from bot_functions.leaderboard_card import close_nameplate_session
        await close_nameplate_session()
    except Exception:
        pass
    try:
        await server_watcher.teardown(client)
    except Exception:
        pass
    try:
        from bot_functions.rank_card import shutdown_render_executor
        shutdown_render_executor()
    except Exception:
        pass
    await close_db()
    await _orig_close()


client.close = _graceful_close


_db_retry_task: asyncio.Task | None = None


async def _init_db_subsystems() -> None:
    await ensure_bot_config_sections()
    await ensure_birthday_sections()
    await ensure_persona_sections()
    await ensure_role_sections()
    await ensure_leveling_sections()
    await ensure_honeypot_sections(client)
    await server_watcher.setup(client)
    await register_role_views(client)
    await reload_persona_interval()


async def _retry_db_startup_loop() -> None:
    delay = 15
    while not client.is_closed():
        await asyncio.sleep(delay)
        try:
            db_ok = await check_db_on_startup(client, MONGO_URI, MONGO_DB)
            if db_ok:
                await _init_db_subsystems()
                transition("bot", BotState.READY, "MongoDB reconnected & subsystems initialized")
                print("[DB] Reconnected to MongoDB and finished deferred startup initialization.")
                return
        except Exception as e:
            print(f"[DB] Startup retry failed: {e}")
        delay = min(delay * 2, 120)


# 3. Startup event
@client.event
async def on_ready():
    global synced_once, _db_retry_task
    if not synced_once:
        db_ok = await check_db_on_startup(client, MONGO_URI, MONGO_DB)
        if db_ok:
            await _init_db_subsystems()
        elif _db_retry_task is None or _db_retry_task.done():
            _db_retry_task = asyncio.create_task(_retry_db_startup_loop())
        await sync_ntp_time()
        start_birthday_loop(client)
        start_honeypot_loop(client)
        register_honeypot_views(client)
        if not db_ok:
            await register_role_views(client)
            await reload_persona_interval()
        start_persona_loop(client)
        start_voice_xp_loop(client)
        set_display_mode_callback(_sync_display_mode_commands)
        register_display_mode_commands()
        synced_count = 0
        try:
            if GUILD_ID.isdigit():
                guild = discord.Object(id=int(GUILD_ID))
                client.tree.copy_global_to(guild=guild)
                synced = await client.tree.sync(guild=guild)
            else:
                synced = await client.tree.sync()
            synced_count = len(synced)
            print(f"Synced {synced_count} command(s)")
        except Exception as e:
            print(f"[SYNC] Command tree sync failed (continuing startup): {e}")
        transition("bot", BotState.READY if db_ok else BotState.DEGRADED, f"{synced_count} commands synced")
        try:
            await start_bot_bridge(client)
        except Exception as e:
            print(f"[BRIDGE] Could not start localhost bridge: {e}")
        synced_once = True

    print(f"Logged in as {client.user} (ID: {client.user.id})")


@client.event
async def on_message(message: discord.Message):
    if await handle_honeypot_message(message):
        return
    await handle_chat_xp(message)
    await client.process_commands(message)


@client.event
async def on_guild_channel_delete(channel: discord.abc.GuildChannel):
    await handle_honeypot_channel_delete(channel)


@client.event
async def on_member_unban(guild: discord.Guild, user: discord.User):
    await handle_honeypot_member_unban(guild, user)


@client.event
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    await handle_voice_state_update(member, before, after)


@client.event
async def on_member_remove(member: discord.Member):
    await handle_member_leave(member)


@client.event
async def on_member_join(member: discord.Member):
    await handle_member_rejoin(member)


async def _deny_admin(interaction: discord.Interaction) -> None:
    await interaction.response.send_message(
        view=v2_error("You don't have permission for this command."),
        ephemeral=True,
    )


# 4. Auto Roles (Admin-Only & Ephemeral, MongoDB-backed)
basic_group = app_commands.Group(
    name="basic",
    description="Manage Basic Roles dropdown",
    guild_only=True,
    default_permissions=discord.Permissions(administrator=True),
)
basic_roles_group = app_commands.Group(name="roles", description="Configure Basic Roles dropdown")

anniversary_group = app_commands.Group(
    name="anniversary",
    description="Manage Anniversary Roles menu",
    guild_only=True,
    default_permissions=discord.Permissions(administrator=True),
)
anniversary_roles_group = app_commands.Group(name="roles", description="Configure Anniversary Roles menu")


# --- Basic Roles (multi-select dropdown) ---
@basic_roles_group.command(name="set", description="Set channel and panel message for Basic Roles")
@app_commands.describe(channel="Channel to post Basic Roles in", reset_roles="Clear existing Basic Roles list too?")
async def basic_role_set(interaction: discord.Interaction, channel: discord.TextChannel, reset_roles: bool = False):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    await interaction.response.send_modal(build_role_setup_modal("basic_roles", channel, reset_roles))


@basic_roles_group.command(name="modify", description="Add, update, or remove roles in the Basic Roles dropdown")
async def basic_role_modify(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, result = await build_role_modify_panel("basic_roles", interaction.user.id)
    if ok:
        await interaction.response.send_message(view=result, ephemeral=True)
        if isinstance(result, OwnedLayoutView):
            result.message = await interaction.original_response()
    else:
        await interaction.response.send_message(view=v2_error(result), ephemeral=True)


@basic_roles_group.command(name="post", description="Preview Basic Roles panel ephemerally, then confirm to post")
async def basic_role_post(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    await interaction.response.defer(ephemeral=True)
    await send_role_post_preview(client, interaction, "basic_roles")


# --- Anniversary Roles (single-select buttons) ---
@anniversary_roles_group.command(name="set", description="Set channel and panel message for Anniversary Roles")
@app_commands.describe(channel="Channel to post Anniversary Roles in", reset_roles="Clear existing Anniversary Roles list too?")
async def anniversary_role_set(interaction: discord.Interaction, channel: discord.TextChannel, reset_roles: bool = False):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    await interaction.response.send_modal(build_role_setup_modal("anniv_roles", channel, reset_roles))


@anniversary_roles_group.command(name="modify", description="Add, update, or remove roles in the Anniversary Roles menu")
async def anniversary_role_modify(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, result = await build_role_modify_panel("anniv_roles", interaction.user.id)
    if ok:
        await interaction.response.send_message(view=result, ephemeral=True)
        if isinstance(result, OwnedLayoutView):
            result.message = await interaction.original_response()
    else:
        await interaction.response.send_message(view=v2_error(result), ephemeral=True)


@anniversary_roles_group.command(name="post", description="Preview Anniversary Roles panel ephemerally, then confirm to post")
async def anniversary_role_post(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    await interaction.response.defer(ephemeral=True)
    await send_role_post_preview(client, interaction, "anniv_roles")


basic_group.add_command(basic_roles_group)
anniversary_group.add_command(anniversary_roles_group)
client.tree.add_command(basic_group)
client.tree.add_command(anniversary_group)


# 5. Birthdays (Member Self-Service + Admin)
birthday_group = app_commands.Group(
    name="birthday",
    description="View, modify, or remove your birthday",
    guild_only=True,
)
bday_admin_group = app_commands.Group(
    name="bday",
    description="Configure server birthday announcements and messages",
    guild_only=True,
    default_permissions=discord.Permissions(administrator=True),
)
bday_admin_message_group = app_commands.Group(name="message", description="Manage random birthday messages")


@birthday_group.command(name="view", description="Check your own or a member's birthday")
@app_commands.describe(user="Member to check (leave empty for yourself; admins see private birthdays too)")
async def birthday_self(interaction: discord.Interaction, user: discord.Member | None = None):
    is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
    target = user or interaction.user
    view = await get_user_birthday_view(target.id, interaction.user.id, is_admin=is_admin)
    await interaction.response.send_message(view=view, ephemeral=True)


@birthday_group.command(name="modify", description="Add or modify your birthday, timezone, and privacy setting")
async def birthday_modify(interaction: discord.Interaction):
    is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
    ok, result = await build_birthday_modify_panel(interaction.user.id, is_admin=is_admin)
    if ok:
        await interaction.response.send_message(view=result, ephemeral=True)
        if isinstance(result, OwnedLayoutView):
            result.message = await interaction.original_response()
    else:
        await interaction.response.send_message(view=v2_error(result), ephemeral=True)


@birthday_group.command(name="remove", description="Remove your saved birthday (admins can also remove another member's)")
@app_commands.describe(users="Optional member to remove (admins only; non-admins always remove their own)")
async def birthday_remove(interaction: discord.Interaction, users: discord.Member | None = None):
    is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
    footer_note = None
    if is_admin and users is not None:
        target_id = users.id
    else:
        target_id = interaction.user.id
        if not is_admin and users is not None and users.id != interaction.user.id:
            footer_note = "Only admins can remove other members' birthdays — targeting your own instead."

    ok, result = await build_birthday_remove_panel(target_id, interaction.user.id, footer_note=footer_note)
    if ok:
        await interaction.response.send_message(view=result, ephemeral=True)
        if isinstance(result, OwnedLayoutView):
            result.message = await interaction.original_response()
    else:
        await interaction.response.send_message(view=v2_error(result), ephemeral=True)


client.tree.add_command(birthday_group)


@client.tree.command(name="calendar", description="View upcoming server birthdays (birth years stay hidden)")
@app_commands.guild_only()
@app_commands.describe(days="How many days ahead to show (1-365, default 30)")
async def birthday_calendar(interaction: discord.Interaction, days: app_commands.Range[int, 1, 365] = 30):
    ok, result = await build_birthday_calendar(interaction.guild, days)
    if ok:
        await send_command_response(interaction, view=result)
    else:
        await interaction.response.send_message(view=v2_error(result), ephemeral=True)


@bday_admin_group.command(name="config", description="Configure birthday announcement channel, role, and ping time")
async def birthday_config(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, result = await build_birthday_config_panel(interaction.user.id)
    if ok:
        await interaction.response.send_message(view=result, ephemeral=True)
        if isinstance(result, OwnedLayoutView):
            result.message = await interaction.original_response()
    else:
        await interaction.response.send_message(view=v2_error(result), ephemeral=True)



@bday_admin_message_group.command(name="add", description="Add a personalised birthday wish to this server's pool")
@app_commands.describe(message="Wish text (supports {nickname}, {username}, {server}, and \\n line breaks; max 220 chars)")
async def birthday_add_message(interaction: discord.Interaction, message: str):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await add_birthday_message(message, guild_id=interaction.guild_id)
    await interaction.response.send_message(view=v2_result(ok, reply), ephemeral=True)


@bday_admin_message_group.command(name="edit", description="Edit an existing birthday wish by its number")
@app_commands.describe(
    number="Wish number from /bday message list",
    message="Updated wish text (supports {nickname}, {username}, {server}, and \\n line breaks; max 220 chars)",
)
async def birthday_edit_message(interaction: discord.Interaction, number: int, message: str):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await edit_birthday_message(number, message, guild_id=interaction.guild_id)
    await interaction.response.send_message(view=v2_result(ok, reply), ephemeral=True)


@bday_admin_message_group.command(name="list", description="View all saved birthday wishes for this server")
async def birthday_messages(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await list_birthday_messages(guild_id=interaction.guild_id)
    view = v2_card(reply, title=f"### {EMOJI_BIRTHDAY} Saved Birthday Wishes", accent=ACCENT_BIRTHDAY) if ok else v2_error(reply)
    await interaction.response.send_message(view=view, ephemeral=True)


@bday_admin_message_group.command(name="remove", description="Remove a saved birthday wish by its number")
@app_commands.describe(number="Wish number from /bday message list")
async def birthday_remove_message(interaction: discord.Interaction, number: int):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await remove_birthday_message(number, guild_id=interaction.guild_id)
    await interaction.response.send_message(view=v2_result(ok, reply), ephemeral=True)


@bday_admin_group.command(name="test", description="Preview a generated Birthday Wish Card for a member")
@app_commands.describe(user="Member to preview the Birthday Wish Card for")
async def birthday_test(interaction: discord.Interaction, user: discord.Member):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    await interaction.response.defer(ephemeral=True)
    ok, card_file, fallback_text = await build_test_birthday_card(user, bot=client)
    if not ok:
        return await interaction.followup.send(view=v2_error(fallback_text), ephemeral=True)
    if card_file is not None:
        try:
            await interaction.followup.send(
                content=f"{EMOJI_BIRTHDAY} Birthday Wish Card preview for {user.mention}:",
                file=card_file,
                ephemeral=True,
            )
        finally:
            card_file.close()
    else:
        view = v2_card(fallback_text, title=f"### {EMOJI_BIRTHDAY} Birthday Message Preview", accent=ACCENT_BIRTHDAY)
        await interaction.followup.send(view=view, ephemeral=True)


bday_admin_group.add_command(bday_admin_message_group)
client.tree.add_command(bday_admin_group)


# 6. Leveling (Chat & Voice XP, Curves & Multipliers)
def register_display_mode_commands(guild: discord.abc.Snowflake | None = None) -> None:
    """Register /level, /leaderboard, and /rank with parameters matching server display_mode."""
    for name in ("level", "leaderboard", "rank"):
        client.tree.remove_command(name)
        if guild is not None:
            client.tree.remove_command(name, guild=guild)

    mode = get_display_mode()

    if mode == "overall":
        @client.tree.command(name="level", description="View your (or a member's) level")
        @app_commands.guild_only()
        @app_commands.describe(user="Member to check (defaults to yourself)")
        async def level_cmd(interaction: discord.Interaction, user: discord.Member | None = None):
            target = user or interaction.user
            ok, result = await build_level_view(target, "overall")
            if ok:
                await send_command_response(interaction, view=result)
            else:
                await interaction.response.send_message(view=v2_error(result), ephemeral=True)

        _lb_style_choices = [
            app_commands.Choice(name="Image", value="image"),
            app_commands.Choice(name="Text", value="text"),
        ]

        @client.tree.command(name="leaderboard", description="View the server XP leaderboard")
        @app_commands.guild_only()
        @app_commands.describe(
            page="Optional page number (10 members/page; > max goes to last page)",
            style="Display style: Image (default) or Text",
        )
        @app_commands.choices(style=_lb_style_choices)
        async def leaderboard_cmd(interaction: discord.Interaction, page: int | None = None, style: str = "image"):
            await defer_command_response(interaction)
            ok, result, lb_file = await build_leaderboard_view(
                interaction.guild,
                "total",
                page=1 if page is None else page,
                per_page=10,
                owner_id=interaction.user.id,
                bot=interaction.client,
                style=style,
            )
            if ok:
                try:
                    kwargs = {"view": result, "allowed_mentions": discord.AllowedMentions.none()}
                    if lb_file is not None:
                        kwargs["file"] = lb_file
                    await send_command_followup(interaction, **kwargs)
                    if isinstance(result, OwnedLayoutView):
                        result.message = await interaction.original_response()
                finally:
                    if lb_file is not None:
                        lb_file.close()
            else:
                await interaction.followup.send(view=v2_error(result), ephemeral=True)

        @client.tree.command(name="rank", description="View your (or a member's) custom PNG rank card")
        @app_commands.guild_only()
        @app_commands.describe(user="Member to check (defaults to yourself)")
        async def rank_cmd(interaction: discord.Interaction, user: discord.Member | None = None):
            await defer_command_response(interaction)
            target = user or interaction.user
            ok, result = await generate_rank_card_file(target, "total", bot=interaction.client)
            if ok:
                try:
                    await send_command_followup(interaction, file=result)
                finally:
                    result.close()
            else:
                await interaction.followup.send(result, ephemeral=True)
    else:
        _cv_choices = [
            app_commands.Choice(name="Both", value="auto"),
            app_commands.Choice(name="Chat XP", value="chat"),
            app_commands.Choice(name="Voice XP", value="voice"),
        ]
        _lb_style_choices = [
            app_commands.Choice(name="Image", value="image"),
            app_commands.Choice(name="Text", value="text"),
        ]

        @client.tree.command(name="level", description="View your (or a member's) level")
        @app_commands.guild_only()
        @app_commands.describe(user="Member to check (defaults to yourself)", view="Choose Both, Chat XP, or Voice XP")
        @app_commands.choices(view=_cv_choices)
        async def level_cmd(interaction: discord.Interaction, user: discord.Member | None = None, view: str = "auto"):
            target = user or interaction.user
            ok, result = await build_level_view(target, view)
            if ok:
                await send_command_response(interaction, view=result)
            else:
                await interaction.response.send_message(view=v2_error(result), ephemeral=True)

        @client.tree.command(name="leaderboard", description="View the server XP leaderboard")
        @app_commands.guild_only()
        @app_commands.describe(
            category="Choose Both, Chat XP, or Voice XP",
            page="Optional page number (10 members/page; > max goes to last page)",
            style="Display style: Image (default) or Text",
        )
        @app_commands.choices(category=_cv_choices, style=_lb_style_choices)
        async def leaderboard_cmd(
            interaction: discord.Interaction,
            category: str = "auto",
            page: int | None = None,
            style: str = "image",
        ):
            await defer_command_response(interaction)
            ok, result, lb_file = await build_leaderboard_view(
                interaction.guild,
                category,
                page=1 if page is None else page,
                per_page=10,
                owner_id=interaction.user.id,
                bot=interaction.client,
                style=style,
            )
            if ok:
                try:
                    kwargs = {"view": result, "allowed_mentions": discord.AllowedMentions.none()}
                    if lb_file is not None:
                        kwargs["file"] = lb_file
                    await send_command_followup(interaction, **kwargs)
                    if isinstance(result, OwnedLayoutView):
                        result.message = await interaction.original_response()
                finally:
                    if lb_file is not None:
                        lb_file.close()
            else:
                await interaction.followup.send(view=v2_error(result), ephemeral=True)

        @client.tree.command(name="rank", description="View your (or a member's) custom PNG rank card")
        @app_commands.guild_only()
        @app_commands.describe(user="Member to check (defaults to yourself)", view="Choose Both, Chat XP, or Voice XP")
        @app_commands.choices(view=_cv_choices)
        async def rank_cmd(interaction: discord.Interaction, user: discord.Member | None = None, view: str = "auto"):
            await defer_command_response(interaction)
            target = user or interaction.user
            ok, result = await generate_rank_card_file(target, view, bot=interaction.client)
            if ok:
                try:
                    await send_command_followup(interaction, file=result)
                finally:
                    result.close()
            else:
                await interaction.followup.send(result, ephemeral=True)


async def _sync_display_mode_commands(guild: discord.Guild | None = None) -> None:
    """Re-register and sync /level, /leaderboard, and /rank after display_mode changes."""
    target = discord.Object(id=int(GUILD_ID)) if GUILD_ID.isdigit() else guild
    register_display_mode_commands(guild=target)
    if target is not None:
        client.tree.copy_global_to(guild=target)
        await client.tree.sync(guild=target)
    else:
        await client.tree.sync()




xp_group = app_commands.Group(
    name="xp",
    description="Manage server XP, leveling, and rewards",
    guild_only=True,
    default_permissions=discord.Permissions(administrator=True),
)
xp_reward_group = app_commands.Group(name="reward", description="Configure level reward roles (under work)")


@xp_group.command(name="modify", description="Add, remove, or reset a member's XP interactively")
async def xp_modify(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, result = await build_xp_modify_panel(interaction.guild, owner_id=interaction.user.id)
    if ok:
        await interaction.response.send_message(view=result, ephemeral=True)
        if isinstance(result, OwnedLayoutView):
            result.message = await interaction.original_response()
    else:
        await interaction.response.send_message(view=v2_error(result), ephemeral=True)


@xp_group.command(name="config", description="Open interactive leveling config panel (Display Mode, Chat XP, Voice XP)")
async def xp_config(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, result = await build_config_view(interaction.guild, owner_id=interaction.user.id)
    if ok:
        await interaction.response.send_message(view=result, ephemeral=True)
        if isinstance(result, OwnedLayoutView):
            result.message = await interaction.original_response()
    else:
        await interaction.response.send_message(view=v2_error(result), ephemeral=True)


@xp_reward_group.command(name="set", description="Configure level reward roles (under work)")
async def xp_reward_set(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    await interaction.response.send_message(view=v2_info("🚧 This command is currently **under work**."), ephemeral=True)


@xp_reward_group.command(name="sync", description="Bulk-sync level reward roles (under work)")
async def xp_reward_sync(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    await interaction.response.send_message(view=v2_info("🚧 This command is currently **under work**."), ephemeral=True)


xp_group.add_command(xp_reward_group)
client.tree.add_command(xp_group)


# --- Rank Cards (Pillow PNG) ---
rankcard_group = app_commands.Group(
    name="rankcard",
    description="Customize your PNG rank card",
    guild_only=True,
)


@rankcard_group.command(name="set", description="Customize your PNG rank card interactively")
async def rankcard_set(interaction: discord.Interaction):
    ok, result = await build_rankcard_set_panel(interaction.user.id)
    if ok:
        await interaction.response.send_message(view=result, ephemeral=True)
        if isinstance(result, OwnedLayoutView):
            result.message = await interaction.original_response()
    else:
        await interaction.response.send_message(view=v2_error(result), ephemeral=True)


@rankcard_group.command(name="bg", description="Upload or remove a custom background image for your rank card")
@app_commands.describe(
    image="PNG, JPG, or WebP image (under 5 MB)",
    remove="Set to True to remove your custom background image",
)
async def rankcard_bg(
    interaction: discord.Interaction,
    image: discord.Attachment | None = None,
    remove: bool = False,
):
    if remove:
        await interaction.response.defer(ephemeral=True)
        _, reply = await save_card_background(interaction.user.id, None)
        await interaction.followup.send(reply, ephemeral=True)
        return
    if image is None:
        await interaction.response.send_message(
            "No background image was changed. Attach an `image` to upload one, or set `remove: True` to clear your current background.",
            ephemeral=True,
        )
        return
    await interaction.response.defer(ephemeral=True)
    _, reply = await save_card_background(interaction.user.id, image)
    await interaction.followup.send(reply, ephemeral=True)


@rankcard_group.command(name="reset", description="Reset your rank card theme, colors, and background to defaults")
async def rankcard_reset(interaction: discord.Interaction):
    _, reply = await reset_card_prefs(interaction.user.id)
    await interaction.response.send_message(reply, ephemeral=True)


client.tree.add_command(rankcard_group)


# 7. Honeypot (Admin-Only & Ephemeral, MongoDB-backed)
honeypot_group = app_commands.Group(
    name="honeypot",
    description="Manage anti-spam honeypot channels",
    guild_only=True,
    default_permissions=discord.Permissions(administrator=True),
)


@honeypot_group.command(name="config", description="Configure which categories have active honeypot channels")
async def honeypot_config(interaction: discord.Interaction):
    if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)

    bot_member = interaction.guild.me if interaction.guild else None
    if bot_member is None:
        return await interaction.response.send_message(
            view=v2_error("Could not verify bot permissions in this server."),
            ephemeral=True,
        )
    if not bot_member.guild_permissions.manage_channels:
        return await interaction.response.send_message(
            view=v2_error("I need the **Manage Channels** permission to configure honeypot channels."),
            ephemeral=True,
        )
    if not (bot_member.guild_permissions.ban_members or bot_member.guild_permissions.kick_members):
        return await interaction.response.send_message(
            view=v2_error("I need the **Ban Members** or **Kick Members** permission before configuring honeypot channels."),
            ephemeral=True,
        )
    if not interaction.guild.categories:
        return await interaction.response.send_message(
            view=v2_error("This server has no channel categories. Create a category first, then run `/honeypot config`."),
            ephemeral=True,
        )

    view = await build_honeypot_config_view(interaction.guild, interaction.user.id)
    await interaction.response.send_message(view=view, ephemeral=True)
    if isinstance(view, OwnedLayoutView):
        view.message = await interaction.original_response()


@honeypot_group.command(name="list", description="List assigned honeypot categories and their honeypot channels")
async def honeypot_list(interaction: discord.Interaction):
    if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    view = await list_honeypot_channels(interaction.guild)
    await interaction.response.send_message(view=view, ephemeral=True)


@honeypot_group.command(name="logs", description="View paginated text logs of all honeypot events")
@app_commands.describe(page="Page number to start on (default: 1)")
async def honeypot_logs(
    interaction: discord.Interaction,
    page: app_commands.Range[int, 1, 999] | None = 1,
):
    if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, result = await build_honeypot_logs_view(
        interaction.guild,
        page=page,
        owner_id=interaction.user.id,
    )
    if not ok:
        return await interaction.response.send_message(view=v2_error(str(result)), ephemeral=True)
    await interaction.response.send_message(
        view=result,
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )
    if isinstance(result, OwnedLayoutView):
        result.message = await interaction.original_response()


@honeypot_group.command(name="action", description="Choose whether honeypot offenders are kicked or banned")
@app_commands.describe(mode="Punishment applied when a non-exempt user posts in a honeypot channel")
@app_commands.choices(
    mode=[
        app_commands.Choice(name="Ban (Softban + Escalating Timed Ban)", value="ban"),
        app_commands.Choice(name="Kick", value="kick"),
    ]
)
async def honeypot_action(
    interaction: discord.Interaction,
    mode: app_commands.Choice[str],
):
    if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, msg = await set_honeypot_punishment_mode(mode.value)
    await interaction.response.send_message(
        view=v2_result(ok, msg, title="Honeypot Action"),
        ephemeral=True,
    )


client.tree.add_command(honeypot_group)


# 8. Utility & Admin Commands
bot_group = app_commands.Group(
    name="bot",
    description="Configure bot-wide settings",
    guild_only=True,
    default_permissions=discord.Permissions(administrator=True),
)


@bot_group.command(name="config", description="Configure allowed channels for user commands and bot settings")
async def bot_config(interaction: discord.Interaction):
    if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    view = build_bot_config_view(interaction.guild, interaction.user.id)
    await interaction.response.send_message(view=view, ephemeral=True)
    if isinstance(view, OwnedLayoutView):
        view.message = await interaction.original_response()


client.tree.add_command(bot_group)


@client.tree.command(name="ping", description="Check latency")
async def ping(interaction: discord.Interaction):
    latency_ms = round(client.latency * 1000)
    await interaction.response.send_message(view=v2_info(f"🏓 Pong! Latency: **{latency_ms}ms**"), ephemeral=True)


@client.tree.command(name="toss", description="Toss a coin")
async def toss(interaction: discord.Interaction):
    result = random.choice(["Heads", "Tails"])
    await send_command_response(interaction, view=v2_info(f"🪙 **{result}**"), delete_after=180)


@client.tree.command(name="help", description="View available bot commands grouped by feature")
async def help_cmd(interaction: discord.Interaction):
    is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator

    layout = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(accent_color=ACCENT_PRIMARY)
    container.add_item(discord.ui.TextDisplay("### 📖 KAC Chan Help"))
    container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

    def _row(*cmds: str) -> str:
        return " ".join(f"`{cmd.replace(' ', '\u00a0')}`" for cmd in cmds)

    if is_admin:
        sections = [
            (
                "**🎭 Auto Roles**\n"
                "User: *Use the posted role dropdown/buttons & remove button*\n"
                "Admin:\n"
                f"{_row('/basic roles set', '/basic roles modify')}\n"
                f"{_row('/basic roles post')}\n"
                f"{_row('/anniversary roles set', '/anniversary roles modify')}\n"
                f"{_row('/anniversary roles post')}"
            ),
            (
                "**🎂 Birthdays**\n"
                "User:\n"
                f"{_row('/birthday view', '/calendar')}\n"
                f"{_row('/birthday modify', '/birthday remove')}\n"
                "Admin:\n"
                f"{_row('/bday config', '/bday test')}\n"
                f"{_row('/bday message add', '/bday message edit')}\n"
                f"{_row('/bday message list', '/bday message remove')}"
            ),
            (
                "**📈 Leveling, XP & Role Rewards**\n"
                f"User: {_row('/level', '/leaderboard')}\n"
                "Admin:\n"
                f"{_row('/xp config', '/xp modify')}\n"
                f"{_row('/xp reward set', '/xp reward sync')}"
            ),
            (
                "**🖼️ Rank Cards (PNG)**\n"
                "User:\n"
                f"{_row('/rank', '/rankcard set', '/rankcard bg', '/rankcard reset')}"
            ),
            (
                "**🛠️ Utility & Admin Tools**\n"
                f"User: {_row('/ping', '/toss', '/help')}\n"
                f"Admin: {_row('/bot config', '/status', '/hello', '/getuser', '/getuserpic', '/say')}"
            ),
            (
                "**🛡️ Honeypot**\n"
                "Admin:\n"
                f"{_row('/honeypot config', '/honeypot action', '/honeypot list', '/honeypot logs')}"
            ),
        ]
        footer = "39 total commands • 13 User | 26 Admin"
    else:
        sections = [
            "**🎭 Auto Roles**\n*Use the posted role dropdown/buttons & remove button*",
            f"**🎂 Birthdays**\n{_row('/birthday view', '/calendar')}\n{_row('/birthday modify', '/birthday remove')}",
            f"**📈 Leveling & XP**\n{_row('/level', '/leaderboard')}",
            f"**🖼️ Rank Cards (PNG)**\n{_row('/rank', '/rankcard set', '/rankcard bg', '/rankcard reset')}",
            f"**🛠️ Utility**\n{_row('/ping', '/toss', '/help')}",
        ]
        footer = "13 user commands"

    for idx, block in enumerate(sections):
        container.add_item(discord.ui.TextDisplay(block))
        if idx < len(sections) - 1:
            container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

    container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
    container.add_item(discord.ui.TextDisplay(f"-# {footer}"))
    layout.add_item(container)
    await interaction.response.send_message(view=layout, ephemeral=True)


@client.tree.command(name="status", description="View live health and state of all KAC Chan subsystems")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def status_cmd(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)

    snap = get_system_snapshot()
    vstats = get_voice_runtime_stats()
    now_ist = await get_ist_now()
    latency_ms = round(client.latency * 1000)

    db = get_db()
    role_lines = []
    for col_name, label in (("basic_roles", "Basic Roles"), ("anniv_roles", "Anniversary Roles")):
        if db is not None:
            cfg = await db[col_name].find_one({"_id": "config"}) or {}
            roles_doc = await db[col_name].find_one({"_id": "roles"}) or {}
            st = derive_role_menu_state(cfg, roles_doc.get("list", []))
            role_lines.append(f"**{label}:** `{st.value}` ({len(roles_doc.get('list', []))} roles)")
        else:
            role_lines.append(f"**{label}:** `unavailable`")

    bot_s = snap["bot"]
    db_s = snap["db"]
    clk_s = snap["clock"]
    vc_s = snap["voice"]
    per_s = snap["persona"]

    layout = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(accent_color=ACCENT_TEAL)
    container.add_item(discord.ui.TextDisplay(f"### {EMOJI_STATUS} KAC Chan System Status"))
    container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
    container.add_item(
        discord.ui.TextDisplay(
            f"**Bot:** `{bot_s['state']}` • {latency_ms}ms — {bot_s['detail']}\n"
            f"**MongoDB:** `{db_s['state']}` — {db_s['detail']}\n"
            f"**IST Clock:** `{clk_s['state']}` — {now_ist.strftime('%Y-%m-%d %H:%M:%S IST')}"
        )
    )
    container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
    container.add_item(
        discord.ui.TextDisplay(
            f"**Voice XP Engine:** `{vc_s['state']}` • Active: **{vstats['active_sessions']}** | "
            f"Pending flush: **{vstats['pending_flushes']}**\n"
            f"**Persona Loop:** `{per_s['state']}` • {per_s['detail']}\n"
            f"**Honeypot:** Active channels: **{get_honeypot_count()}**"
        )
    )
    container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
    container.add_item(discord.ui.TextDisplay("**Auto-Role Menus**\n" + "\n".join(role_lines)))
    layout.add_item(container)
    await interaction.response.send_message(view=layout, ephemeral=True)


@client.tree.command(name="hello", description="Simple test command")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(your_name="Enter your name")
async def hello(interaction: discord.Interaction, your_name: str):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    await interaction.response.send_message(view=v2_info(f"👋 Hello, **{your_name}**!"), ephemeral=True)


@client.tree.command(name="getuser", description="Get a user's Discord ID")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(user="Select user")
async def getuser(interaction: discord.Interaction, user: discord.User):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    view = v2_card(
        f"Discord ID: `{user.id}`",
        title=f"### 🪪 {user.display_name}",
        thumbnail_url=user.display_avatar.url,
        accent=ACCENT_PRIMARY,
    )
    await interaction.response.send_message(view=view, ephemeral=False)


@client.tree.command(name="getuserpic", description="Get a member's profile picture")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(user="Select user")
async def getuserpic(interaction: discord.Interaction, user: discord.User):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    view = v2_card(
        f"Avatar for {user.mention}",
        title=f"### 🖼️ {user.display_name}",
        media_urls=[user.display_avatar.url],
        accent=ACCENT_PRIMARY,
    )
    await interaction.response.send_message(view=view, ephemeral=False)


@client.tree.command(name="say", description="Send a message as the bot")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(say="What you want to say", where="Where you want to send it")
async def say(interaction: discord.Interaction, say: str, where: discord.TextChannel):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    await where.send(say, allowed_mentions=discord.AllowedMentions.none())
    await interaction.response.send_message(view=v2_success(f"Message sent to {where.mention}."), ephemeral=True)


# 6. Start the bot
client.run(TOKEN)
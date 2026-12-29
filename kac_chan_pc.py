import os
import random
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from functions.auto_roles import (
    build_role_modify_panel,
    build_role_setup_modal,
    ensure_role_sections,
    register_role_views,
    send_role_post_preview,
)
from functions.birthdays import (
    add_birthday_message,
    build_birthday_calendar,
    build_birthday_config_panel,
    build_birthday_modify_panel,
    build_birthday_remove_panel,
    build_test_birthday_message,
    ensure_birthday_sections,
    get_ist_now,
    get_user_birthday_view,
    list_birthday_messages,
    remove_birthday_message,
    start_birthday_loop,
    sync_ntp_time,
)
from functions.database import check_db_on_startup, close_db, get_db
from functions.honeypot import (
    build_honeypot_create_view,
    ensure_honeypot_sections,
    get_honeypot_count,
    handle_honeypot_channel_delete,
    handle_honeypot_message,
    list_honeypot_channels,
    set_honeypot_log_channel,
)
from functions.leveling import (
    admin_modify_xp,
    admin_reset_xp,
    build_config_view,
    build_leaderboard_view,
    build_level_view,
    ensure_leveling_sections,
    flush_all_voice_sessions,
    get_voice_runtime_stats,
    handle_chat_xp,
    handle_voice_state_update,
    start_voice_xp_loop,
    sync_all_rewards,
    update_event_multiplier,
    update_level_reward,
    update_role_multiplier,
    update_xp_curve,
    update_xp_exclusion,
    update_xp_rates,
)
from functions.persona import ensure_persona_sections, start_persona_loop
from functions.rank_card import (
    generate_rank_card_file,
    reset_card_prefs,
    save_card_background,
    save_card_prefs,
)
from functions.state import BotState, derive_role_menu_state, get_system_snapshot, transition
from functions.ui import (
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
intents.voice_states = True
intents.message_content = True
intents.members = True

client = commands.Bot(
    command_prefix="+",
    intents=intents,
    status=discord.Status.idle,
    activity=discord.CustomActivity(name="I wasn't waiting... ♥"),
)

synced_once = False

# Graceful shutdown hook: flush pending Voice XP & close MongoDB cleanly on SIGINT/SIGTERM
_orig_close = client.close


async def _graceful_close():
    transition("bot", BotState.SHUTTING_DOWN, "Flushing voice XP & closing DB")
    try:
        flushed = await flush_all_voice_sessions()
        if flushed:
            print(f"[SHUTDOWN] Flushed {flushed} pending voice XP session(s) to MongoDB.")
    except Exception as e:
        print(f"[SHUTDOWN] Voice XP flush error: {e}")
    await close_db()
    await _orig_close()


client.close = _graceful_close


# 3. Startup event
@client.event
async def on_ready():
    global synced_once
    if not synced_once:
        db_ok = await check_db_on_startup(client, MONGO_URI, MONGO_DB)
        if db_ok:
            await ensure_birthday_sections()
            await ensure_persona_sections()
            await ensure_role_sections()
            await ensure_leveling_sections()
            await ensure_honeypot_sections(client)
        await sync_ntp_time()
        start_birthday_loop(client)
        await register_role_views(client)
        start_persona_loop(client)
        start_voice_xp_loop(client)
        if GUILD_ID.isdigit():
            guild = discord.Object(id=int(GUILD_ID))
            client.tree.copy_global_to(guild=guild)
            synced = await client.tree.sync(guild=guild)
        else:
            synced = await client.tree.sync()
        print(f"Synced {len(synced)} command(s)")
        transition("bot", BotState.READY if db_ok else BotState.DEGRADED, f"{len(synced)} commands synced")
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
async def on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    await handle_voice_state_update(member, before, after)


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
        await interaction.response.send_message(view=result)
    else:
        await interaction.response.send_message(view=v2_error(result), ephemeral=True)


@bday_admin_group.command(name="set", description="Configure birthday announcement channel, role, and ping time")
async def birthday_set(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, result = await build_birthday_config_panel(interaction.user.id)
    if ok:
        await interaction.response.send_message(view=result, ephemeral=True)
        if isinstance(result, OwnedLayoutView):
            result.message = await interaction.original_response()
    else:
        await interaction.response.send_message(view=v2_error(result), ephemeral=True)


@bday_admin_message_group.command(name="add", description="Add a birthday message to the random pool")
@app_commands.describe(message="Message text (supports {user} and optional {age} placeholders)")
async def birthday_add_message(interaction: discord.Interaction, message: str):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await add_birthday_message(message)
    await interaction.response.send_message(view=v2_result(ok, reply), ephemeral=True)


@bday_admin_message_group.command(name="list", description="View all saved birthday messages")
async def birthday_messages(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await list_birthday_messages()
    view = v2_card(reply, title=f"### {EMOJI_BIRTHDAY} Saved Birthday Messages", accent=ACCENT_BIRTHDAY) if ok else v2_error(reply)
    await interaction.response.send_message(view=view, ephemeral=True)


@bday_admin_message_group.command(name="remove", description="Remove a saved birthday message by its number")
@app_commands.describe(number="Message number from /bday message list")
async def birthday_remove_message(interaction: discord.Interaction, number: int):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await remove_birthday_message(number)
    await interaction.response.send_message(view=v2_result(ok, reply), ephemeral=True)


@bday_admin_group.command(name="test", description="Preview a random birthday message for a user")
@app_commands.describe(user="Member to preview the birthday message for")
async def birthday_test(interaction: discord.Interaction, user: discord.Member):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await build_test_birthday_message(user)
    view = v2_card(reply, title=f"### {EMOJI_BIRTHDAY} Birthday Message Preview", accent=ACCENT_BIRTHDAY) if ok else v2_error(reply)
    await interaction.response.send_message(view=view, ephemeral=True)


bday_admin_group.add_command(bday_admin_message_group)
client.tree.add_command(bday_admin_group)


# 6. Leveling (Chat & Voice XP, Curves & Multipliers)
@client.tree.command(name="level", description="View your (or a member's) Chat, Voice, and Total level")
@app_commands.guild_only()
@app_commands.describe(user="Member to check (defaults to yourself)", view="Show all together or filter to one category")
@app_commands.choices(
    view=[
        app_commands.Choice(name="All (Total + Chat + Voice)", value="all"),
        app_commands.Choice(name="Total (Overall)", value="total"),
        app_commands.Choice(name="Chat Only", value="chat"),
        app_commands.Choice(name="Voice Only", value="voice"),
    ]
)
async def level_cmd(interaction: discord.Interaction, user: discord.Member | None = None, view: str = "all"):
    target = user or interaction.user
    ok, result = await build_level_view(target, view)
    if ok:
        await interaction.response.send_message(view=result)
    else:
        await interaction.response.send_message(view=v2_error(result), ephemeral=True)


@client.tree.command(name="leaderboard", description="View the server XP leaderboard")
@app_commands.guild_only()
@app_commands.describe(category="Rank by Total, Chat, or Voice XP", page="Page number (10 members per page)")
@app_commands.choices(
    category=[
        app_commands.Choice(name="Total (Chat + Voice)", value="total"),
        app_commands.Choice(name="Chat XP", value="chat"),
        app_commands.Choice(name="Voice XP", value="voice"),
    ]
)
async def leaderboard_cmd(interaction: discord.Interaction, category: str = "total", page: int = 1):
    ok, result = await build_leaderboard_view(interaction.guild, category, page, owner_id=interaction.user.id)
    if ok:
        await interaction.response.send_message(view=result)
        if isinstance(result, OwnedLayoutView):
            result.message = await interaction.original_response()
    else:
        await interaction.response.send_message(view=v2_error(result), ephemeral=True)


xp_group = app_commands.Group(
    name="xp",
    description="Manage server XP, leveling, and rewards",
    guild_only=True,
    default_permissions=discord.Permissions(administrator=True),
)
xp_set_group = app_commands.Group(name="set", description="Configure XP rates and curves")
xp_mult_group = app_commands.Group(name="mult", description="Configure XP multipliers")
xp_reward_group = app_commands.Group(name="reward", description="Configure level reward roles")


@xp_group.command(name="give", description="Give Chat or Voice XP to a member")
@app_commands.describe(user="Target member", category="XP category", amount="Amount of XP to add")
@app_commands.choices(
    category=[
        app_commands.Choice(name="Chat", value="chat"),
        app_commands.Choice(name="Voice", value="voice"),
    ]
)
async def xp_give(interaction: discord.Interaction, user: discord.Member, category: str, amount: app_commands.Range[int, 1, 10000000]):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await admin_modify_xp(user, category, amount)
    await interaction.response.send_message(view=v2_result(ok, reply), ephemeral=True)


@xp_group.command(name="remove", description="Remove Chat or Voice XP from a member")
@app_commands.describe(user="Target member", category="XP category", amount="Amount of XP to remove")
@app_commands.choices(
    category=[
        app_commands.Choice(name="Chat", value="chat"),
        app_commands.Choice(name="Voice", value="voice"),
    ]
)
async def xp_remove(interaction: discord.Interaction, user: discord.Member, category: str, amount: app_commands.Range[int, 1, 10000000]):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await admin_modify_xp(user, category, -amount)
    await interaction.response.send_message(view=v2_result(ok, reply), ephemeral=True)


@xp_group.command(name="reset", description="Reset a member's Chat, Voice, or all XP")
@app_commands.describe(user="Target member", category="Which XP stats to reset")
@app_commands.choices(
    category=[
        app_commands.Choice(name="All (Chat + Voice)", value="all"),
        app_commands.Choice(name="Chat Only", value="chat"),
        app_commands.Choice(name="Voice Only", value="voice"),
    ]
)
async def xp_reset(interaction: discord.Interaction, user: discord.Member, category: str = "all"):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await admin_reset_xp(user, category)
    await interaction.response.send_message(view=v2_result(ok, reply), ephemeral=True)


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


@xp_set_group.command(name="rates", description="Configure Chat and Voice XP rates and anti-spam rules")
@app_commands.describe(
    chat_enabled="Enable/disable Chat XP",
    chat_min="Minimum XP per eligible message",
    chat_max="Maximum XP per eligible message",
    chat_cooldown="Seconds between XP-earning messages",
    chat_min_length="Minimum message length (0 to disable)",
    duplicate_guard="Block repeated identical messages for 5 min",
    voice_enabled="Enable/disable Voice XP",
    voice_xp="XP awarded per voice interval",
    voice_interval="Voice interval in seconds (0-60)",
)
async def xp_set_rates(
    interaction: discord.Interaction,
    chat_enabled: bool | None = None,
    chat_min: int | None = None,
    chat_max: int | None = None,
    chat_cooldown: int | None = None,
    chat_min_length: int | None = None,
    duplicate_guard: bool | None = None,
    voice_enabled: bool | None = None,
    voice_xp: int | None = None,
    voice_interval: int | None = None,
):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await update_xp_rates(
        chat_enabled=chat_enabled,
        chat_min=chat_min,
        chat_max=chat_max,
        chat_cooldown=chat_cooldown,
        chat_min_length=chat_min_length,
        duplicate_guard=duplicate_guard,
        voice_enabled=voice_enabled,
        voice_xp=voice_xp,
        voice_interval=voice_interval,
    )
    await interaction.response.send_message(view=v2_result(ok, reply), ephemeral=True)


@xp_set_group.command(name="curve", description="Set XP curve (polynomial, linear, exponential, or custom formula)")
@app_commands.describe(
    category="Which curve to update",
    curve_type="Curve formula type",
    param_a="Polynomial 'a' OR Linear/Exponential 'base'",
    param_b="Polynomial 'b' OR Linear 'step' OR Exponential 'rate'",
    param_c="Polynomial 'c' (flat offset)",
    formula="Custom formula using 'level' (e.g. 5 * level^2 + 50 * level + 100)",
    max_level="Maximum level cap (1-1000)",
)
@app_commands.choices(
    category=[
        app_commands.Choice(name="All (Total + Chat + Voice)", value="all"),
        app_commands.Choice(name="Total", value="total"),
        app_commands.Choice(name="Chat", value="chat"),
        app_commands.Choice(name="Voice", value="voice"),
    ],
    curve_type=[
        app_commands.Choice(name="Polynomial (a*L^2 + b*L + c)", value="polynomial"),
        app_commands.Choice(name="Linear (base + step*L)", value="linear"),
        app_commands.Choice(name="Exponential (base * rate^L)", value="exponential"),
        app_commands.Choice(name="Custom Formula", value="custom"),
    ],
)
async def xp_set_curve(
    interaction: discord.Interaction,
    category: str,
    curve_type: str,
    param_a: float | None = None,
    param_b: float | None = None,
    param_c: float | None = None,
    formula: str | None = None,
    max_level: int | None = None,
):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    await interaction.response.defer(ephemeral=True)
    ok, reply = await update_xp_curve(category, curve_type, param_a, param_b, param_c, formula, max_level)
    await interaction.followup.send(view=v2_result(ok, reply), ephemeral=True)


@xp_group.command(name="exclude", description="Add or remove excluded channels/roles from earning XP")
@app_commands.describe(target="Chat, Voice, or Both", action="Add or Remove", channel="Channel to exclude", role="Role to exclude")
@app_commands.choices(
    target=[
        app_commands.Choice(name="Both", value="both"),
        app_commands.Choice(name="Chat", value="chat"),
        app_commands.Choice(name="Voice", value="voice"),
    ],
    action=[
        app_commands.Choice(name="Add", value="add"),
        app_commands.Choice(name="Remove", value="remove"),
    ],
)
async def xp_exclude(
    interaction: discord.Interaction,
    target: str,
    action: str,
    channel: discord.abc.GuildChannel | None = None,
    role: discord.Role | None = None,
):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await update_xp_exclusion(
        target,
        action,
        channel_id=channel.id if channel else None,
        role_id=role.id if role else None,
    )
    await interaction.response.send_message(view=v2_result(ok, reply), ephemeral=True)


@xp_mult_group.command(name="role", description="Set or remove a role XP multiplier (or change stacking policy)")
@app_commands.describe(
    action="Set or Remove role multiplier",
    role="Role to boost",
    chat_mult="Chat XP multiplier (e.g. 1.5)",
    voice_mult="Voice XP multiplier (e.g. 1.5)",
    stacking="How multiple role multipliers combine",
)
@app_commands.choices(
    action=[
        app_commands.Choice(name="Set", value="set"),
        app_commands.Choice(name="Remove", value="remove"),
    ],
    stacking=[
        app_commands.Choice(name="Highest", value="highest"),
        app_commands.Choice(name="Additive", value="additive"),
        app_commands.Choice(name="Multiplicative", value="multiplicative"),
    ],
)
async def xp_mult_role(
    interaction: discord.Interaction,
    action: str,
    role: discord.Role | None = None,
    chat_mult: float | None = None,
    voice_mult: float | None = None,
    stacking: str | None = None,
):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await update_role_multiplier(
        action,
        role_id=role.id if role else None,
        chat_mult=chat_mult,
        voice_mult=voice_mult,
        stacking=stacking,
    )
    await interaction.response.send_message(view=v2_result(ok, reply), ephemeral=True)


@xp_mult_group.command(name="event", description="Add or remove a scheduled IST XP multiplier event")
@app_commands.describe(
    action="Add or Remove an event",
    name="Event name (e.g. Weekend 2x)",
    multiplier="XP multiplier (e.g. 2.0)",
    categories="Which XP tracks it boosts",
    start="Start time in IST (YYYY-MM-DD HH:MM)",
    end="End time in IST (YYYY-MM-DD HH:MM)",
    recurrence="One-time, weekly, or yearly",
    stacking="How multiple active events combine",
)
@app_commands.choices(
    action=[
        app_commands.Choice(name="Add", value="add"),
        app_commands.Choice(name="Remove", value="remove"),
    ],
    categories=[
        app_commands.Choice(name="Both (Chat + Voice)", value="both"),
        app_commands.Choice(name="Chat Only", value="chat"),
        app_commands.Choice(name="Voice Only", value="voice"),
    ],
    recurrence=[
        app_commands.Choice(name="One-time", value="none"),
        app_commands.Choice(name="Weekly", value="weekly"),
        app_commands.Choice(name="Yearly", value="yearly"),
    ],
    stacking=[
        app_commands.Choice(name="Highest", value="highest"),
        app_commands.Choice(name="Additive", value="additive"),
        app_commands.Choice(name="Multiplicative", value="multiplicative"),
    ],
)
async def xp_mult_event(
    interaction: discord.Interaction,
    action: str,
    name: str | None = None,
    multiplier: float | None = None,
    categories: str = "both",
    start: str | None = None,
    end: str | None = None,
    recurrence: str = "none",
    stacking: str | None = None,
):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await update_event_multiplier(action, name, multiplier, categories, start, end, recurrence, stacking)
    await interaction.response.send_message(view=v2_result(ok, reply), ephemeral=True)


@xp_reward_group.command(name="set", description="Add/remove a level reward role or switch Stackable vs Progressive mode")
@app_commands.describe(
    action="Add/Remove a milestone role, or only update Settings",
    category="Which level track unlocks this role",
    level="Required level (1+)",
    role="Role to award",
    mode="Stackable (keep all earned) or Progressive (keep highest per category)",
    enabled="Enable or disable automatic level role rewards",
)
@app_commands.choices(
    action=[
        app_commands.Choice(name="Add", value="add"),
        app_commands.Choice(name="Remove", value="remove"),
        app_commands.Choice(name="Settings Only", value="settings"),
    ],
    category=[
        app_commands.Choice(name="Total (Overall)", value="total"),
        app_commands.Choice(name="Chat", value="chat"),
        app_commands.Choice(name="Voice", value="voice"),
    ],
    mode=[
        app_commands.Choice(name="Stackable (keep all earned roles)", value="stackable"),
        app_commands.Choice(name="Progressive (keep only highest per category)", value="progressive"),
    ],
)
async def xp_reward_set(
    interaction: discord.Interaction,
    action: str,
    category: str | None = None,
    level: int | None = None,
    role: discord.Role | None = None,
    mode: str | None = None,
    enabled: bool | None = None,
):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await update_level_reward(interaction.guild, action, category, level, role, mode, enabled)
    await interaction.response.send_message(view=v2_result(ok, reply), ephemeral=True)


@xp_reward_group.command(name="sync", description="Bulk-sync level reward roles across all server members")
async def xp_reward_sync(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    await interaction.response.defer(ephemeral=True)
    ok, reply = await sync_all_rewards(interaction.guild)
    await interaction.followup.send(view=v2_result(ok, reply), ephemeral=True)


xp_group.add_command(xp_set_group)
xp_group.add_command(xp_mult_group)
xp_group.add_command(xp_reward_group)
client.tree.add_command(xp_group)


# --- Rank Cards (Pillow PNG) ---
@client.tree.command(name="rank", description="View your (or a member's) custom PNG rank card")
@app_commands.guild_only()
@app_commands.describe(user="Member to check (defaults to yourself)", view="Show all tracks or focus on one")
@app_commands.choices(
    view=[
        app_commands.Choice(name="All (Total + Chat + Voice)", value="all"),
        app_commands.Choice(name="Total (Overall)", value="total"),
        app_commands.Choice(name="Chat Only", value="chat"),
        app_commands.Choice(name="Voice Only", value="voice"),
    ]
)
async def rank_cmd(interaction: discord.Interaction, user: discord.Member | None = None, view: str = "all"):
    await interaction.response.defer()
    target = user or interaction.user
    ok, result = await generate_rank_card_file(target, view)
    if ok:
        await interaction.followup.send(file=result)
    else:
        await interaction.followup.send(result, ephemeral=True)


rankcard_group = app_commands.Group(
    name="rankcard",
    description="Customize your PNG rank card",
    guild_only=True,
)


@rankcard_group.command(name="set", description="Customize your PNG rank card theme, colors, bar style, and stats")
@app_commands.describe(
    theme="Preset theme (or Custom to use your own hex colors)",
    bar_style="Progress bar appearance",
    accent_color="Custom hex accent color (e.g. #f472b6)",
    bg_color="Custom hex background color (e.g. #141824)",
    show_messages="Show message count pill",
    show_voice="Show voice time pill",
    show_joined="Show server join date pill",
    show_birthday="Show saved birthday pill",
)
@app_commands.choices(
    theme=[
        app_commands.Choice(name="Midnight (Dark Navy)", value="midnight"),
        app_commands.Choice(name="Sakura (Anime Pink/Plum)", value="sakura"),
        app_commands.Choice(name="Paper (Clean Light)", value="paper"),
        app_commands.Choice(name="Custom Colors", value="custom"),
    ],
    bar_style=[
        app_commands.Choice(name="Rounded", value="rounded"),
        app_commands.Choice(name="Square", value="square"),
        app_commands.Choice(name="Striped", value="striped"),
    ],
)
async def rankcard_set(
    interaction: discord.Interaction,
    theme: str | None = None,
    bar_style: str | None = None,
    accent_color: str | None = None,
    bg_color: str | None = None,
    show_messages: bool | None = None,
    show_voice: bool | None = None,
    show_joined: bool | None = None,
    show_birthday: bool | None = None,
):
    _, reply = await save_card_prefs(
        interaction.user.id,
        theme=theme,
        accent_color=accent_color,
        bg_color=bg_color,
        bar_style=bar_style,
        show_messages=show_messages,
        show_voice=show_voice,
        show_joined=show_joined,
        show_birthday=show_birthday,
    )
    await interaction.response.send_message(reply, ephemeral=True)


@rankcard_group.command(name="bg", description="Upload a custom background image for your rank card (or leave empty to remove)")
@app_commands.describe(image="PNG, JPG, or WebP image (under 5 MB; leave empty to clear)")
async def rankcard_bg(interaction: discord.Interaction, image: discord.Attachment | None = None):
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


@honeypot_group.command(name="create", description="Create an inconspicuous honeypot channel under a chosen category")
async def honeypot_create(interaction: discord.Interaction):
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
            view=v2_error("I need the **Manage Channels** permission to create a honeypot channel."),
            ephemeral=True,
        )
    if not bot_member.guild_permissions.kick_members:
        return await interaction.response.send_message(
            view=v2_error("I need the **Kick Members** permission before creating a honeypot channel."),
            ephemeral=True,
        )
    if not interaction.guild.categories:
        return await interaction.response.send_message(
            view=v2_error("This server has no channel categories. Create a category first, then run `/honeypot create`."),
            ephemeral=True,
        )

    view = build_honeypot_create_view(interaction.user.id)
    await interaction.response.send_message(view=view, ephemeral=True)
    if isinstance(view, OwnedLayoutView):
        view.message = await interaction.original_response()


@honeypot_group.command(name="list", description="List all active registered honeypot channels")
async def honeypot_list(interaction: discord.Interaction):
    if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    view = await list_honeypot_channels(interaction.guild)
    await interaction.response.send_message(view=view, ephemeral=True)


@honeypot_group.command(name="log", description="Set or clear the private admin log channel for honeypot kicks")
@app_commands.describe(channel="Admin-only channel for honeypot kick logs (leave empty to clear)")
async def honeypot_log(interaction: discord.Interaction, channel: discord.TextChannel | None = None):
    if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
        return await _deny_admin(interaction)
    ok, reply = await set_honeypot_log_channel(channel)
    await interaction.response.send_message(view=v2_result(ok, reply), ephemeral=True)


client.tree.add_command(honeypot_group)


# 8. Utility & Admin Commands
@client.tree.command(name="ping", description="Check latency")
async def ping(interaction: discord.Interaction):
    latency_ms = round(client.latency * 1000)
    await interaction.response.send_message(view=v2_info(f"🏓 Pong! Latency: **{latency_ms}ms**"), ephemeral=True)


@client.tree.command(name="toss", description="Toss a coin")
async def toss(interaction: discord.Interaction):
    result = random.choice(["Heads", "Tails"])
    await interaction.response.send_message(view=v2_info(f"🪙 **{result}**"), delete_after=180)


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
                f"{_row('/bday set', '/bday test')}\n"
                f"{_row('/bday message add', '/bday message list')}\n"
                f"{_row('/bday message remove')}"
            ),
            (
                "**📈 Leveling, XP & Role Rewards**\n"
                f"User: {_row('/level', '/leaderboard')}\n"
                "Admin:\n"
                f"{_row('/xp give', '/xp remove', '/xp reset', '/xp config')}\n"
                f"{_row('/xp set rates', '/xp set curve', '/xp exclude')}\n"
                f"{_row('/xp mult role', '/xp mult event')}\n"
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
                f"Admin: {_row('/status', '/hello', '/getuser', '/getuserpic', '/say')}"
            ),
            (
                "**🛡️ Honeypot**\n"
                "Admin:\n"
                f"{_row('/honeypot create', '/honeypot list', '/honeypot log')}"
            ),
        ]
        footer = "43 total commands • 13 User | 30 Admin"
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
    await where.send(say)
    await interaction.response.send_message(view=v2_success(f"Message sent to {where.mention}."), ephemeral=True)


# 6. Start the bot
client.run(TOKEN)
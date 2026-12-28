import os
import random
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from functions.auto_roles import (
    add_menu_role,
    build_role_setup_modal,
    ensure_role_sections,
    handle_anniv_remove_reaction,
    post_role_menu,
    register_role_views,
    remove_menu_role,
    view_role_menu,
)
from functions.birthdays import (
    add_birthday_message,
    add_user_birthday,
    build_birthday_calendar,
    build_test_birthday_message,
    ensure_birthday_sections,
    get_ist_now,
    list_birthday_messages,
    list_birthdays,
    remove_birthday_message,
    remove_user_birthday,
    set_birthday_channel,
    set_birthday_role,
    set_birthday_time,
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
    build_config_embed,
    build_leaderboard_embed,
    build_level_embed,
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
async def on_raw_reaction_add(payload: discord.RawReactionActionEvent):
    await handle_anniv_remove_reaction(client, payload)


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


# 4. Auto Roles (Admin-Only & Ephemeral, MongoDB-backed)
# --- Basic Roles (multi-select dropdown) ---
@client.tree.command(name="basic_role_set", description="Set channel and embed message for Basic Roles")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(channel="Channel to post Basic Roles in", reset_roles="Clear existing Basic Roles list too?")
async def basic_role_set(interaction: discord.Interaction, channel: discord.TextChannel, reset_roles: bool = False):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    await interaction.response.send_modal(build_role_setup_modal("basic_roles", channel, reset_roles))


@client.tree.command(name="basic_role_add", description="Add or update a role in the Basic Roles dropdown")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(role="Role to add", description="Short description shown in the dropdown", emoji="Optional emoji (e.g. 🙂 or <:name:id>)")
async def basic_role_add(interaction: discord.Interaction, role: discord.Role, description: str, emoji: str | None = None):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await add_menu_role("basic_roles", role, description, emoji)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="basic_role_remove", description="Remove a role from the Basic Roles dropdown")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(role="Role to remove")
async def basic_role_remove(interaction: discord.Interaction, role: discord.Role):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await remove_menu_role("basic_roles", role)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="basic_role_view", description="Preview saved Basic Roles embed and roles before posting")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def basic_role_view(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    ok, result = await view_role_menu("basic_roles", interaction.guild)
    if ok:
        await interaction.response.send_message(embeds=result)
    else:
        await interaction.response.send_message(result, ephemeral=True)


@client.tree.command(name="basic_role_post", description="Post the Basic Roles embed and multi-select dropdown")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def basic_role_post(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    _, reply = await post_role_menu(client, interaction.guild, "basic_roles")
    await interaction.followup.send(reply, ephemeral=True)


# --- Anniversary Roles (single-select dropdown) ---
@client.tree.command(name="anniv_role_set", description="Set channel and embed message for Anniversary Roles")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(channel="Channel to post Anniversary Roles in", reset_roles="Clear existing Anniversary Roles list too?")
async def anniv_role_set(interaction: discord.Interaction, channel: discord.TextChannel, reset_roles: bool = False):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    await interaction.response.send_modal(build_role_setup_modal("anniv_roles", channel, reset_roles))


@client.tree.command(name="anniv_role_add", description="Add or update a role in the Anniversary Roles dropdown")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(role="Role to add", description="Short description shown in the dropdown", emoji="Optional emoji (e.g. ✨ or <:name:id>)")
async def anniv_role_add(interaction: discord.Interaction, role: discord.Role, description: str, emoji: str | None = None):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await add_menu_role("anniv_roles", role, description, emoji)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="anniv_role_remove", description="Remove a role from the Anniversary Roles dropdown")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(role="Role to remove")
async def anniv_role_remove(interaction: discord.Interaction, role: discord.Role):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await remove_menu_role("anniv_roles", role)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="anniv_role_view", description="Preview saved Anniversary Roles embed and roles before posting")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def anniv_role_view(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    ok, result = await view_role_menu("anniv_roles", interaction.guild)
    if ok:
        await interaction.response.send_message(embeds=result)
    else:
        await interaction.response.send_message(result, ephemeral=True)


@client.tree.command(name="anniv_role_post", description="Post the Anniversary Roles embed and single-select dropdown")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def anniv_role_post(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    _, reply = await post_role_menu(client, interaction.guild, "anniv_roles")
    await interaction.followup.send(reply, ephemeral=True)


# 5. Birthdays (Member Self-Service + Admin)
@client.tree.command(name="birthday", description="Set or update your own birthday")
@app_commands.guild_only()
@app_commands.describe(day="Day (1-31)", month="Month (1-12)", year="Optional birth year (e.g. 2002)")
async def birthday_self(interaction: discord.Interaction, day: int, month: int, year: int | None = None):
    _, reply = await add_user_birthday(interaction.user.id, day, month, year)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="remove_birthday", description="Remove your own saved birthday")
@app_commands.guild_only()
async def remove_birthday_self(interaction: discord.Interaction):
    _, reply = await remove_user_birthday(interaction.user.id)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="bday_calendar", description="View upcoming server birthdays (birth years stay hidden)")
@app_commands.guild_only()
@app_commands.describe(days="How many days ahead to show (1-365, default 30)")
async def bday_calendar(interaction: discord.Interaction, days: app_commands.Range[int, 1, 365] = 30):
    ok, result = await build_birthday_calendar(interaction.guild, days)
    if ok:
        await interaction.response.send_message(embed=result)
    else:
        await interaction.response.send_message(result, ephemeral=True)


@client.tree.command(name="bday_add", description="Add or update a member's birthday")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(user="Select member", day="Day (1-31)", month="Month (1-12)", year="Optional birth year (e.g. 2002)")
async def bday_add(interaction: discord.Interaction, user: discord.Member, day: int, month: int, year: int | None = None):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await add_user_birthday(user.id, day, month, year)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="bday_remove", description="Remove a member's saved birthday")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(user="Select member to remove")
async def bday_remove(interaction: discord.Interaction, user: discord.Member):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await remove_user_birthday(user.id)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="bday_list", description="List all saved birthdays (upcoming first)")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def bday_list(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await list_birthdays()
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="bday_set_channel", description="Set the channel for birthday announcements")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(channel="Channel where birthday messages will be sent")
async def bday_set_channel(interaction: discord.Interaction, channel: discord.TextChannel):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await set_birthday_channel(channel.id)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="bday_set_time", description="Set the daily birthday ping time (24-hour IST)")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(hour="Hour in 24-hour format (0-23)", minute="Minute (0-59)")
async def bday_set_time(interaction: discord.Interaction, hour: int, minute: int):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await set_birthday_time(hour, minute)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="bday_set_role", description="Set (or clear) the birthday role assigned for the day")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(role="Role to assign on birthdays (leave empty to clear)")
async def bday_set_role(interaction: discord.Interaction, role: discord.Role | None = None):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await set_birthday_role(role.id if role else None)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="bday_add_message", description="Add a birthday message to the random pool")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(message="Message text (supports {user} and optional {age} placeholders)")
async def bday_add_message(interaction: discord.Interaction, message: str):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await add_birthday_message(message)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="bday_messages", description="View all saved birthday messages")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def bday_messages(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await list_birthday_messages()
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="bday_remove_message", description="Remove a saved birthday message by its number")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(number="Message number from /bday_messages")
async def bday_remove_message(interaction: discord.Interaction, number: int):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await remove_birthday_message(number)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="bday_test", description="Preview a random birthday message for a user")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(user="Member to preview the birthday message for")
async def bday_test(interaction: discord.Interaction, user: discord.Member):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await build_test_birthday_message(user)
    await interaction.response.send_message(reply, ephemeral=True)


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
    ok, result = await build_level_embed(target, view)
    if ok:
        await interaction.response.send_message(embed=result)
    else:
        await interaction.response.send_message(result, ephemeral=True)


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
    ok, result = await build_leaderboard_embed(interaction.guild, category, page)
    if ok:
        await interaction.response.send_message(embed=result)
    else:
        await interaction.response.send_message(result, ephemeral=True)


@client.tree.command(name="xp_give", description="Give Chat or Voice XP to a member")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(user="Target member", category="XP category", amount="Amount of XP to add")
@app_commands.choices(
    category=[
        app_commands.Choice(name="Chat", value="chat"),
        app_commands.Choice(name="Voice", value="voice"),
    ]
)
async def xp_give(interaction: discord.Interaction, user: discord.Member, category: str, amount: app_commands.Range[int, 1, 10000000]):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await admin_modify_xp(user, category, amount)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="xp_remove", description="Remove Chat or Voice XP from a member")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(user="Target member", category="XP category", amount="Amount of XP to remove")
@app_commands.choices(
    category=[
        app_commands.Choice(name="Chat", value="chat"),
        app_commands.Choice(name="Voice", value="voice"),
    ]
)
async def xp_remove(interaction: discord.Interaction, user: discord.Member, category: str, amount: app_commands.Range[int, 1, 10000000]):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await admin_modify_xp(user, category, -amount)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="xp_reset", description="Reset a member's Chat, Voice, or all XP")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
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
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await admin_reset_xp(user, category)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="xp_config", description="View current leveling rates, curves, exclusions, multipliers, and rewards")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def xp_config(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    ok, result = await build_config_embed(interaction.guild)
    if ok:
        await interaction.response.send_message(embed=result, ephemeral=True)
    else:
        await interaction.response.send_message(result, ephemeral=True)


@client.tree.command(name="xp_set_rates", description="Configure Chat and Voice XP rates and anti-spam rules")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(
    chat_enabled="Enable/disable Chat XP",
    chat_min="Minimum XP per eligible message",
    chat_max="Maximum XP per eligible message",
    chat_cooldown="Seconds between XP-earning messages",
    chat_min_length="Minimum message length (0 to disable)",
    duplicate_guard="Block repeated identical messages for 5 min",
    voice_enabled="Enable/disable Voice XP",
    voice_xp="XP awarded per voice interval",
    voice_interval="Voice interval in seconds (min 15)",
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
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await update_xp_rates(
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
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="xp_set_curve", description="Set XP curve (polynomial, linear, exponential, or custom formula)")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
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
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    _, reply = await update_xp_curve(category, curve_type, param_a, param_b, param_c, formula, max_level)
    await interaction.followup.send(reply, ephemeral=True)


@client.tree.command(name="xp_exclude", description="Add or remove excluded channels/roles from earning XP")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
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
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await update_xp_exclusion(
        target,
        action,
        channel_id=channel.id if channel else None,
        role_id=role.id if role else None,
    )
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="xp_mult_role", description="Set or remove a role XP multiplier (or change stacking policy)")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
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
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await update_role_multiplier(
        action,
        role_id=role.id if role else None,
        chat_mult=chat_mult,
        voice_mult=voice_mult,
        stacking=stacking,
    )
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="xp_mult_event", description="Add or remove a scheduled IST XP multiplier event")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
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
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await update_event_multiplier(action, name, multiplier, categories, start, end, recurrence, stacking)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="xp_reward_set", description="Add/remove a level reward role or switch Stackable vs Progressive mode")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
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
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await update_level_reward(interaction.guild, action, category, level, role, mode, enabled)
    await interaction.response.send_message(reply, ephemeral=True)


@client.tree.command(name="xp_reward_sync", description="Bulk-sync level reward roles across all server members")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def xp_reward_sync(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    await interaction.response.defer(ephemeral=True)
    _, reply = await sync_all_rewards(interaction.guild)
    await interaction.followup.send(reply, ephemeral=True)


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


@client.tree.command(name="rankcard_set", description="Customize your PNG rank card theme, colors, bar style, and stats")
@app_commands.guild_only()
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


@client.tree.command(name="rankcard_bg", description="Upload a custom background image for your rank card (or leave empty to remove)")
@app_commands.guild_only()
@app_commands.describe(image="PNG, JPG, or WebP image (under 5 MB; leave empty to clear)")
async def rankcard_bg(interaction: discord.Interaction, image: discord.Attachment | None = None):
    await interaction.response.defer(ephemeral=True)
    _, reply = await save_card_background(interaction.user.id, image)
    await interaction.followup.send(reply, ephemeral=True)


@client.tree.command(name="rankcard_reset", description="Reset your rank card theme, colors, and background to defaults")
@app_commands.guild_only()
async def rankcard_reset(interaction: discord.Interaction):
    _, reply = await reset_card_prefs(interaction.user.id)
    await interaction.response.send_message(reply, ephemeral=True)


# 7. Honeypot (Admin-Only & Ephemeral, MongoDB-backed)
@client.tree.command(name="honeypot_create", description="Create an inconspicuous honeypot channel under a chosen category")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def honeypot_create(interaction: discord.Interaction):
    if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)

    bot_member = interaction.guild.me if interaction.guild else None
    if bot_member is None:
        return await interaction.response.send_message("Could not verify bot permissions in this server.", ephemeral=True)
    if not bot_member.guild_permissions.manage_channels:
        return await interaction.response.send_message(
            "I need the **Manage Channels** permission to create a honeypot channel.",
            ephemeral=True,
        )
    if not bot_member.guild_permissions.kick_members:
        return await interaction.response.send_message(
            "I need the **Kick Members** permission before creating a honeypot channel.",
            ephemeral=True,
        )
    if not interaction.guild.categories:
        return await interaction.response.send_message(
            "This server has no channel categories. Create a category first, then run `/honeypot_create`.",
            ephemeral=True,
        )

    await interaction.response.send_message(
        "Select a category below to create a new honeypot channel:",
        view=build_honeypot_create_view(interaction.user.id),
        ephemeral=True,
    )


@client.tree.command(name="honeypot_list", description="List all active registered honeypot channels")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def honeypot_list(interaction: discord.Interaction):
    if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    embed = await list_honeypot_channels(interaction.guild)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@client.tree.command(name="honeypot_log", description="Set or clear the private admin log channel for honeypot kicks")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(channel="Admin-only channel for honeypot kick logs (leave empty to clear)")
async def honeypot_log(interaction: discord.Interaction, channel: discord.TextChannel | None = None):
    if not isinstance(interaction.user, discord.Member) or not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)
    _, reply = await set_honeypot_log_channel(channel)
    await interaction.response.send_message(reply, ephemeral=True)


# 8. Utility & Admin Commands
@client.tree.command(name="ping", description="Check latency")
async def ping(interaction: discord.Interaction):
    latency_ms = round(client.latency * 1000)
    await interaction.response.send_message(f"Ping: {latency_ms}ms", ephemeral=True)


@client.tree.command(name="toss", description="Toss a coin")
async def toss(interaction: discord.Interaction):
    result = random.choice(["Heads", "Tails"])
    await interaction.response.send_message(result, delete_after=180)


@client.tree.command(name="help", description="View all bot commands grouped by feature (User & Admin)")
async def help_cmd(interaction: discord.Interaction):
    description = (
        "# 🎭 Auto Roles\n"
        "### User Commands\n"
        "*Use the posted role dropdowns & 🚫 reaction*\n"
        "### Admin Commands\n"
        "`/basic_role_set`, `/basic_role_add`, `/basic_role_remove`, `/basic_role_view`, `/basic_role_post`\n"
        "`/anniv_role_set`, `/anniv_role_add`, `/anniv_role_remove`, `/anniv_role_view`, `/anniv_role_post`\n\n"

        "# 🎂 Birthdays\n"
        "### User Commands\n"
        "`/birthday`, `/remove_birthday`, `/bday_calendar`\n"
        "### Admin Commands\n"
        "`/bday_add`, `/bday_remove`, `/bday_list`, `/bday_set_channel`, `/bday_set_time`, `/bday_set_role`, `/bday_add_message`, `/bday_messages`, `/bday_remove_message`, `/bday_test`\n\n"

        "# 📈 Leveling, XP & Role Rewards\n"
        "### User Commands\n"
        "`/level`, `/leaderboard`\n"
        "### Admin Commands\n"
        "`/xp_give`, `/xp_remove`, `/xp_reset`, `/xp_config`, `/xp_set_rates`, `/xp_set_curve`, `/xp_exclude`, `/xp_mult_role`, `/xp_mult_event`, `/xp_reward_set`, `/xp_reward_sync`\n\n"

        "# 🖼️ Rank Cards (PNG)\n"
        "### User Commands\n"
        "`/rank`, `/rankcard_set`, `/rankcard_bg`, `/rankcard_reset`\n"
        "### Admin Commands\n"
        "*None*\n\n"

        "# 🛠️ Utility & Admin Tools\n"
        "### User Commands\n"
        "`/ping`, `/toss`, `/help`\n"
        "### Admin Commands\n"
        "`/status`, `/hello`, `/getuser`, `/getuserpic`, `/say`"
    )

    is_admin = isinstance(interaction.user, discord.Member) and interaction.user.guild_permissions.administrator
    if is_admin:
        description += (
            "\n\n# 🛡️ Honeypot\n"
            "### User Commands\n"
            "*None*\n"
            "### Admin Commands\n"
            "`/honeypot_create`, `/honeypot_list`, `/honeypot_log`"
        )

    embed = discord.Embed(
        title="Help",
        description=description,
        color=discord.Color.blurple(),
    )
    footer = "51 total commands • 12 User | 39 Admin" if is_admin else "48 total commands • 12 User | 36 Admin"
    embed.set_footer(text=footer)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@client.tree.command(name="status", description="View live health and state of all KAC Chan subsystems")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def status_cmd(interaction: discord.Interaction):
    if not interaction.user.guild_permissions.administrator:
        return await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)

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

    embed = discord.Embed(title="🩺 KAC Chan System Status", color=discord.Color.teal())
    embed.add_field(name="Bot", value=f"`{bot_s['state']}` • {latency_ms}ms\n{bot_s['detail']}", inline=True)
    embed.add_field(name="MongoDB", value=f"`{db_s['state']}`\n{db_s['detail']}", inline=True)
    embed.add_field(name="IST Clock", value=f"`{clk_s['state']}`\n{now_ist.strftime('%Y-%m-%d %H:%M:%S IST')}", inline=True)
    embed.add_field(
        name="Voice XP Engine",
        value=f"`{vc_s['state']}` • Active: **{vstats['active_sessions']}** | Pending flush: **{vstats['pending_flushes']}**",
        inline=False,
    )
    embed.add_field(name="Persona Loop", value=f"`{per_s['state']}` • {per_s['detail']}", inline=False)
    embed.add_field(name="Honeypot", value=f"Active channels: **{get_honeypot_count()}**", inline=False)
    embed.add_field(name="Auto-Role Menus", value="\n".join(role_lines), inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@client.tree.command(name="hello", description="Simple test command")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(your_name="Enter your name")
async def hello(interaction: discord.Interaction, your_name: str):
    if interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(f"Hello {your_name}", ephemeral=True)
    else:
        await interaction.response.send_message("You can't use that.", ephemeral=True)


@client.tree.command(name="getuser", description="Get a user's Discord ID")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(user="Select user")
async def getuser(interaction: discord.Interaction, user: discord.User):
    if interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(f"Discord ID: `{user.id}`", ephemeral=False)
    else:
        await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)


@client.tree.command(name="getuserpic", description="Get a member's profile picture")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(user="Select user")
async def getuserpic(interaction: discord.Interaction, user: discord.User):
    if interaction.user.guild_permissions.administrator:
        await interaction.response.send_message(user.display_avatar.url, ephemeral=False)
    else:
        await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)


@client.tree.command(name="say", description="Send a message as the bot")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(say="What you want to say", where="Where you want to send it")
async def say(interaction: discord.Interaction, say: str, where: discord.TextChannel):
    if interaction.user.guild_permissions.administrator:
        await where.send(say)
        await interaction.response.send_message(f"Message sent to {where.mention}.", ephemeral=True)
    else:
        await interaction.response.send_message("Nikal beh", ephemeral=True)


# 6. Start the bot
client.run(TOKEN)
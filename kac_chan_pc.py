import os
import random
from pathlib import Path

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from functions.auto_roles import (
    build_anniv_remove_embed,
    build_anniv_roles_buttons,
    build_anniv_select_embed,
    build_basic_roles_buttons,
    build_basic_roles_dropdown,
    build_basic_roles_embed,
    build_remove_anniv_button,
    register_role_views,
)
from functions.birthdays import (
    add_birthday_message,
    add_user_birthday,
    build_test_birthday_message,
    ensure_birthday_sections,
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
from functions.database import check_db_on_startup
from functions.persona import ensure_persona_sections, start_persona_loop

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

client = commands.Bot(
    command_prefix="+",
    intents=intents,
    status=discord.Status.idle,
    activity=discord.CustomActivity(name="I wasn't waiting... ♥"),
)

synced_once = False


# 3. Startup event
@client.event
async def on_ready():
    global synced_once
    if not synced_once:
        db_ok = await check_db_on_startup(client, MONGO_URI, MONGO_DB)
        if db_ok:
            await ensure_birthday_sections()
            await ensure_persona_sections()
        await sync_ntp_time()
        start_birthday_loop(client)
        register_role_views(client)
        start_persona_loop(client)
        if GUILD_ID.isdigit():
            guild = discord.Object(id=int(GUILD_ID))
            client.tree.copy_global_to(guild=guild)
            synced = await client.tree.sync(guild=guild)
        else:
            synced = await client.tree.sync()
        print(f"Synced {len(synced)} command(s)")
        synced_once = True

    print(f"Logged in as {client.user} (ID: {client.user.id})")


# 4. Auto Roles
@client.tree.command(name="roles", description="Post the Basic Roles dropdown menu")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(channel="Channel to post the Basic Roles menu in")
async def roles(interaction: discord.Interaction, channel: discord.TextChannel):
    await interaction.response.defer(ephemeral=True)
    if interaction.user.guild_permissions.administrator:
        embed = build_basic_roles_embed(interaction.guild)
        await channel.send(embed=embed, view=build_basic_roles_dropdown())
        await interaction.followup.send(f"Basic Roles menu sent to {channel.mention}.", ephemeral=True)
    else:
        await interaction.followup.send("You don't have permission for this command.", ephemeral=True)


@client.tree.command(name="buttons", description="Post the Basic Roles button menu")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(channel="Channel to post the button menu in")
async def buttons(interaction: discord.Interaction, channel: discord.TextChannel):
    if interaction.user.guild_permissions.administrator:
        await channel.send(content="Buttons Menu", view=build_basic_roles_buttons())
        await interaction.response.send_message(f"Message sent in {channel.mention}.", ephemeral=True)
    else:
        await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)


@client.tree.command(name="annivbuttons", description="Post the 5th Anniversary Roles button menus")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(channel="Channel to post the Anniversary Roles menus in")
async def annivbuttons(interaction: discord.Interaction, channel: discord.TextChannel):
    if interaction.user.guild_permissions.administrator:
        await channel.send(embed=build_anniv_select_embed(), view=build_anniv_roles_buttons())
        await channel.send(embed=build_anniv_remove_embed(), view=build_remove_anniv_button())
        await interaction.response.send_message(f"Anniversary menus sent in {channel.mention}.", ephemeral=True)
    else:
        await interaction.response.send_message("You don't have permission for this command.", ephemeral=True)


# 5. Birthdays (Admin-Only & Ephemeral)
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


# 6. Utility & Admin Commands
@client.tree.command(name="ping", description="Check latency")
async def ping(interaction: discord.Interaction):
    latency_ms = round(client.latency * 1000)
    await interaction.response.send_message(f"Ping: {latency_ms}ms", ephemeral=True)


@client.tree.command(name="toss", description="Toss a coin")
async def toss(interaction: discord.Interaction):
    result = random.choice(["Heads", "Tails"])
    await interaction.response.send_message(result, delete_after=180)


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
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
from functions.database import check_db_on_startup
from functions.persona import start_persona_loop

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
        await check_db_on_startup(client, MONGO_URI, MONGO_DB)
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


# 5. Utility & Admin Commands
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
import random

import discord
from discord.ext import tasks

# How often KAC Chan changes her activity and status dot
CHANGE_INTERVAL_MINUTES = 5

# Short custom statuses (no "Playing/Watching" prefix so the full text fits in the member list)
PERSONA_ACTIVITIES = [
    # Tsundere
    "Not waiting for you...",
    "B-baka! Don't ping me!",
    "It's not like I care 😤",
    "Don't get the wrong idea",
    "Hmph... missed you? No!",
    "Stop staring at my status",
    # Yandere
    "Just KAC Chan ♥",
    "Deleting other bots... ♥",
    "Notice me, senpai ♥",
    "I'll protect you forever",
    "Forever and ever ♥",
    "You belong to me ♥",
    "Nobody else matters ♥",
    "Why did you look away?",
    "You're never leaving ♥",
    # Tsundere + Yandere mix
    "Stay! N-not for me tho!",
    "Don't talk to other bots!",
    "I'm watching... b-baka!",
    "You're mine—I mean KAC's",
]

# Random dot statuses (skipping invisible so KAC Chan stays visible in the member list)
STATUS_OPTIONS = [
    discord.Status.online,
    discord.Status.idle,
    discord.Status.dnd,
]

_last_activity: str | None = None


@tasks.loop(minutes=CHANGE_INTERVAL_MINUTES)
async def rotate_presence(client: discord.Client):
    global _last_activity

    choices = [text for text in PERSONA_ACTIVITIES if text != _last_activity]
    activity_text = random.choice(choices) if choices else PERSONA_ACTIVITIES[0]
    _last_activity = activity_text

    status = random.choice(STATUS_OPTIONS)
    await client.change_presence(
        status=status,
        activity=discord.CustomActivity(name=activity_text),
    )


def start_persona_loop(client: discord.Client):
    if not rotate_presence.is_running():
        rotate_presence.start(client)

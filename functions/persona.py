import random

import discord
from discord.ext import tasks

# How often KAC Chan changes her activity and status dot
CHANGE_INTERVAL_MINUTES = 5

# Paired (status_dot, custom_activity) entries grouped by mood
PERSONA_PRESENCES = [
    # Online — outgoing, attentive, ready to interact
    (discord.Status.online, "Just KAC Chan ♥"),
    (discord.Status.online, "Notice me, senpai ♥"),
    (discord.Status.online, "I'll protect you forever"),
    (discord.Status.online, "Stay! N-not for me tho!"),
    (discord.Status.online, "You're mine—I mean KAC's"),
    (discord.Status.online, "I'm watching... b-baka!"),
    # Idle — waiting, pouting, pretending not to care
    (discord.Status.idle, "Not waiting for you..."),
    (discord.Status.idle, "It's not like I care 😤"),
    (discord.Status.idle, "Don't get the wrong idea"),
    (discord.Status.idle, "Hmph... missed you? No!"),
    (discord.Status.idle, "Why did you look away?"),
    (discord.Status.idle, "Forever and ever ♥"),
    # Do Not Disturb — private, intense, "don't bother me / possessive"
    (discord.Status.dnd, "B-baka! Don't ping me!"),
    (discord.Status.dnd, "Stop staring at my status"),
    (discord.Status.dnd, "Deleting other bots... ♥"),
    (discord.Status.dnd, "You belong to me ♥"),
    (discord.Status.dnd, "Nobody else matters ♥"),
    (discord.Status.dnd, "You're never leaving ♥"),
    (discord.Status.dnd, "Don't talk to other bots!"),
]

_last_activity: str | None = None


@tasks.loop(minutes=CHANGE_INTERVAL_MINUTES)
async def rotate_presence(client: discord.Client):
    global _last_activity

    choices = [item for item in PERSONA_PRESENCES if item[1] != _last_activity]
    status, activity_text = random.choice(choices) if choices else PERSONA_PRESENCES[0]
    _last_activity = activity_text

    await client.change_presence(
        status=status,
        activity=discord.CustomActivity(name=activity_text),
    )


def start_persona_loop(client: discord.Client):
    if not rotate_presence.is_running():
        rotate_presence.start(client)

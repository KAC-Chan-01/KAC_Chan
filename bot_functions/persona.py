import random

import discord
from discord.ext import tasks

from shared_functions.database import get_db
from shared_functions.state import PersonaState, transition

# How often KAC Chan changes her activity and status dot
CHANGE_INTERVAL_HOURS = 1
COLLECTION_NAME = "persona"

# Sub-sections inside the "persona" collection in MongoDB
PERSONA_SECTIONS = ("online", "idle", "dnd", "streaming")

STATUS_MAP = {
    "online": discord.Status.online,
    "idle": discord.Status.idle,
    "dnd": discord.Status.dnd,
}

FALLBACK_PRESENCE = (discord.Status.online, "Watching over KAC ♥")

_last_activity: str | None = None


async def ensure_persona_sections() -> bool:
    """Ensure online, idle, dnd, and streaming sub-sections exist inside the 'persona' collection."""
    db = get_db()
    if db is None:
        print("[PERSONA] Database not connected — skipping persona section check.")
        return False

    col = db[COLLECTION_NAME]
    created = []
    for section_id in PERSONA_SECTIONS:
        existing = await col.find_one({"_id": section_id})
        if existing is None:
            await col.insert_one({"_id": section_id, "list": []})
            created.append(section_id)

    if created:
        print(f"[PERSONA] Created missing persona DB sub-sections: {', '.join(created)}")
    else:
        print("[PERSONA] All persona DB sub-sections verified.")
    return True


async def load_persona_presences() -> list[tuple[discord.Status, str]]:
    """Load all (status, activity_text) pairs live from MongoDB (excluding streaming for now)."""
    db = get_db()
    if db is None:
        return []

    col = db[COLLECTION_NAME]
    presences: list[tuple[discord.Status, str]] = []

    for section_id, discord_status in STATUS_MAP.items():
        doc = await col.find_one({"_id": section_id})
        if not doc:
            continue
        for text in doc.get("list", []):
            if isinstance(text, str) and text.strip():
                presences.append((discord_status, text.strip()))

    return presences


@tasks.loop(hours=CHANGE_INTERVAL_HOURS)
async def rotate_presence(client: discord.Client):
    global _last_activity

    presences = await load_persona_presences()
    if not presences:
        status, activity_text = FALLBACK_PRESENCE
        transition("persona", PersonaState.FALLBACK, activity_text)
    else:
        choices = [item for item in presences if item[1] != _last_activity]
        status, activity_text = random.choice(choices) if choices else presences[0]
        transition("persona", PersonaState.LIVE, f"{status.name}: {activity_text}")

    _last_activity = activity_text
    await client.change_presence(
        status=status,
        activity=discord.CustomActivity(name=activity_text),
    )


async def reload_persona_interval() -> int:
    """Sync rotate_presence loop interval with persona.config.minutes in MongoDB."""
    db = get_db()
    minutes = CHANGE_INTERVAL_HOURS * 60
    if db is not None:
        cfg = await db[COLLECTION_NAME].find_one({"_id": "config"})
        if cfg and cfg.get("minutes"):
            minutes = max(1, min(1440, int(cfg["minutes"])))
    rotate_presence.change_interval(minutes=minutes)
    return minutes


def start_persona_loop(client: discord.Client):
    if not rotate_presence.is_running():
        rotate_presence.start(client)

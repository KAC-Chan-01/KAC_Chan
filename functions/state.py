"""Explicit state definitions and runtime state tracker for KAC Chan.

Single source of truth for every subsystem's lifecycle states and valid transitions:
- Elevates UX: graceful voice-XP flush on shutdown + live /status health embed
- Elevates DX: explicit Enums + clean [STATE] transition logs instead of scattered booleans
- Elevates AX: one self-documenting module describing every state machine in the codebase
"""

from enum import Enum
import time


class BotState(str, Enum):
    BOOTING = "booting"
    READY = "ready"
    DEGRADED = "degraded"  # Online on Discord, but MongoDB unavailable
    SHUTTING_DOWN = "shutting_down"


class DbState(str, Enum):
    UNCONFIGURED = "unconfigured"
    CONNECTING = "connecting"
    CONNECTED = "connected"
    DOWN = "down"


class ClockState(str, Enum):
    UNSYNCED = "unsynced"
    SYNCED_NTP = "synced_ntp"
    SYNCED_HTTPS = "synced_https"
    SYSTEM_FALLBACK = "system_fallback"


class VoiceEngineState(str, Enum):
    STOPPED = "stopped"
    IDLE = "idle"          # Loop running, nobody currently eligible in VC
    TRACKING = "tracking"  # Loop running, actively tracking 1+ VC members


class RoleMenuState(str, Enum):
    UNCONFIGURED = "unconfigured"  # Missing channel or embed message
    NEEDS_ROLES = "needs_roles"    # Channel & message set, 0 roles added
    READY = "ready"                # Ready to post (never posted yet)
    PUBLISHED = "published"        # Live in Discord (message_id stored)


class PersonaState(str, Enum):
    STOPPED = "stopped"
    LIVE = "live"          # Rotating presences from MongoDB
    FALLBACK = "fallback"  # Using built-in fallback presence


class BirthdayState(str, Enum):
    WAITING = "waiting"
    CELEBRATED_TODAY = "celebrated_today"
    ROLE_ACTIVE = "role_active"


# Allowed transitions for runtime machines (documented for developers & agents)
VALID_TRANSITIONS: dict[str, dict[Enum, set[Enum]]] = {
    "bot": {
        BotState.BOOTING: {BotState.READY, BotState.DEGRADED, BotState.SHUTTING_DOWN},
        BotState.READY: {BotState.DEGRADED, BotState.SHUTTING_DOWN},
        BotState.DEGRADED: {BotState.READY, BotState.SHUTTING_DOWN},
        BotState.SHUTTING_DOWN: set(),
    },
    "db": {
        DbState.UNCONFIGURED: {DbState.CONNECTING},
        DbState.CONNECTING: {DbState.CONNECTED, DbState.DOWN, DbState.UNCONFIGURED},
        DbState.CONNECTED: {DbState.DOWN, DbState.CONNECTING},
        DbState.DOWN: {DbState.CONNECTING, DbState.CONNECTED},
    },
    "clock": {
        ClockState.UNSYNCED: {ClockState.SYNCED_NTP, ClockState.SYNCED_HTTPS, ClockState.SYSTEM_FALLBACK},
        ClockState.SYNCED_NTP: {ClockState.SYNCED_NTP, ClockState.SYNCED_HTTPS, ClockState.SYSTEM_FALLBACK},
        ClockState.SYNCED_HTTPS: {ClockState.SYNCED_NTP, ClockState.SYNCED_HTTPS, ClockState.SYSTEM_FALLBACK},
        ClockState.SYSTEM_FALLBACK: {ClockState.SYNCED_NTP, ClockState.SYNCED_HTTPS, ClockState.SYSTEM_FALLBACK},
    },
    "voice": {
        VoiceEngineState.STOPPED: {VoiceEngineState.IDLE, VoiceEngineState.TRACKING},
        VoiceEngineState.IDLE: {VoiceEngineState.TRACKING, VoiceEngineState.STOPPED},
        VoiceEngineState.TRACKING: {VoiceEngineState.IDLE, VoiceEngineState.STOPPED},
    },
    "persona": {
        PersonaState.STOPPED: {PersonaState.LIVE, PersonaState.FALLBACK},
        PersonaState.LIVE: {PersonaState.FALLBACK, PersonaState.STOPPED},
        PersonaState.FALLBACK: {PersonaState.LIVE, PersonaState.STOPPED},
    },
}

_runtime_state: dict[str, dict] = {
    "bot": {"state": BotState.BOOTING, "detail": "Starting up", "updated_at": time.time()},
    "db": {"state": DbState.UNCONFIGURED, "detail": "Not connected yet", "updated_at": time.time()},
    "clock": {"state": ClockState.UNSYNCED, "detail": "Not synced yet", "updated_at": time.time()},
    "voice": {"state": VoiceEngineState.STOPPED, "detail": "0 active", "updated_at": time.time()},
    "persona": {"state": PersonaState.STOPPED, "detail": "Not started", "updated_at": time.time()},
}


def transition(machine: str, new_state: Enum, detail: str = "") -> None:
    """Record a state transition with validation and clean console logging."""
    entry = _runtime_state.get(machine)
    old_state = entry["state"] if entry else None

    allowed = VALID_TRANSITIONS.get(machine, {}).get(old_state) if old_state is not None else None
    if old_state is not None and old_state != new_state and allowed is not None and new_state not in allowed:
        print(f"[STATE][WARN] Unexpected transition in {machine}: {old_state.value} -> {new_state.value}")

    _runtime_state[machine] = {
        "state": new_state,
        "detail": detail,
        "updated_at": time.time(),
    }

    if old_state != new_state:
        old_label = old_state.value if old_state else "none"
        suffix = f" ({detail})" if detail else ""
        print(f"[STATE] {machine}: {old_label} -> {new_state.value}{suffix}")


def get_state(machine: str) -> Enum | None:
    entry = _runtime_state.get(machine)
    return entry["state"] if entry else None


def derive_role_menu_state(config_doc: dict, roles_list: list) -> RoleMenuState:
    """Pure state derivation for Basic / Anniversary role menus."""
    has_channel = bool(config_doc.get("channel_id"))
    has_message = bool((config_doc.get("message") or "").strip())
    if not has_channel or not has_message:
        return RoleMenuState.UNCONFIGURED
    if not roles_list:
        return RoleMenuState.NEEDS_ROLES
    if config_doc.get("message_id"):
        return RoleMenuState.PUBLISHED
    return RoleMenuState.READY


def get_system_snapshot() -> dict[str, dict]:
    """Return a clean, serializable snapshot of all runtime state machines (for /status or future Web API)."""
    return {
        name: {
            "state": entry["state"].value,
            "detail": entry["detail"],
            "updated_at": int(entry["updated_at"]),
        }
        for name, entry in _runtime_state.items()
    }

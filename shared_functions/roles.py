"""Shared privileged-role permission checks for self-roles, level rewards, and Web UI."""

from __future__ import annotations

from typing import Any

# Discord permission attributes that must never be granted via self-role menus or level rewards.
PRIVILEGED_PERMISSION_FLAGS: tuple[str, ...] = (
    "administrator",
    "manage_guild",
    "manage_roles",
    "manage_channels",
    "manage_webhooks",
    "manage_messages",
    "manage_threads",
    "manage_nicknames",
    "manage_expressions",
    "manage_emojis_and_stickers",
    "kick_members",
    "ban_members",
    "moderate_members",
    "mute_members",
    "deafen_members",
    "move_members",
    "mention_everyone",
    "view_audit_log",
)


def get_privileged_permissions(role: Any) -> list[str]:
    """Return a list of privileged permission flag names granted by `role`."""
    perms = getattr(role, "permissions", None)
    if perms is None:
        return []
    found: list[str] = []
    seen: set[str] = set()
    for flag in PRIVILEGED_PERMISSION_FLAGS:
        if getattr(perms, flag, False):
            # Normalize legacy alias so user-facing lists don't repeat manage_expressions
            label = "manage_expressions" if flag == "manage_emojis_and_stickers" else flag
            if label not in seen:
                seen.add(label)
                found.append(label)
    return found


def is_privileged_role(role: Any) -> bool:
    """Return True if `role` grants any privileged/moderation permission."""
    return bool(get_privileged_permissions(role))

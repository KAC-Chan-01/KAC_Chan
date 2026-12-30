"""Shared Components V2 design primitives for KAC Chan (see DESIGN.md)."""

from __future__ import annotations

import discord

# ==============================================================================
# COLOR PALETTE
# ==============================================================================

ACCENT_PRIMARY = discord.Color.blurple()
ACCENT_SUCCESS = discord.Color.green()
ACCENT_WARNING = discord.Color.orange()
ACCENT_DANGER = discord.Color.red()
ACCENT_MUTED = discord.Color.light_grey()
ACCENT_GOLD = discord.Color.gold()
ACCENT_TEAL = discord.Color.teal()
ACCENT_BIRTHDAY = discord.Color.magenta()

# ==============================================================================
# STANDARDIZED EMOJIS
# ==============================================================================

EMOJI_SUCCESS = "✅"
EMOJI_ERROR = "❌"
EMOJI_WARNING = "⚠️"
EMOJI_CANCEL = "✖️"
EMOJI_ADD = "➕"
EMOJI_EDIT = "✏️"
EMOJI_DELETE = "🗑️"
EMOJI_CONFIG = "⚙️"
EMOJI_PRIVATE = "🔒"
EMOJI_PUBLIC = "👁️"
EMOJI_BIRTHDAY = "🎂"
EMOJI_ROLES = "🎭"
EMOJI_LEVELING = "📈"
EMOJI_HONEYPOT = "🛡️"
EMOJI_STATUS = "🩺"


# ==============================================================================
# BASE LAYOUT VIEW WITH OWNERSHIP, LOCKING & TIMEOUT HANDLING
# ==============================================================================

class OwnedLayoutView(discord.ui.LayoutView):
    """Components V2 LayoutView with owner validation, double-submit guard, and timeout disabling."""

    def __init__(self, *, owner_id: int | None = None, timeout: float | None = 300):
        super().__init__(timeout=timeout)
        self.owner_id: int | None = owner_id
        self.message: discord.Message | None = None
        self._locked: bool = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if self.owner_id is not None and interaction.user.id != self.owner_id:
            await interaction.response.send_message(
                view=v2_error("Only the user who opened this menu can interact with it."),
                ephemeral=True,
            )
            return False
        return True

    def disable_all(self) -> None:
        for item in self.walk_children():
            if hasattr(item, "disabled"):
                try:
                    item.disabled = True
                except Exception:
                    pass

    async def on_timeout(self) -> None:
        self.disable_all()
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except Exception:
                pass


# ==============================================================================
# REUSABLE COMPONENTS V2 CARD BUILDERS
# ==============================================================================

def v2_card(
    body: str,
    *,
    title: str | None = None,
    footer: str | None = None,
    accent: discord.Color | None = ACCENT_PRIMARY,
    thumbnail_url: str | None = None,
    media_urls: list[str] | None = None,
) -> discord.ui.LayoutView:
    """Build a non-interactive Components V2 card wrapped in a single Container."""
    view = discord.ui.LayoutView(timeout=None)
    container = discord.ui.Container(accent_color=accent)

    header_block = f"{title}\n{body}" if title else body

    if thumbnail_url:
        container.add_item(
            discord.ui.Section(
                discord.ui.TextDisplay(header_block),
                accessory=discord.ui.Thumbnail(media=thumbnail_url),
            )
        )
    else:
        container.add_item(discord.ui.TextDisplay(header_block))

    if media_urls:
        gallery = discord.ui.MediaGallery(
            *[discord.MediaGalleryItem(media=url) for url in media_urls]
        )
        container.add_item(gallery)

    if footer:
        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        container.add_item(discord.ui.TextDisplay(f"-# {footer}"))

    view.add_item(container)
    return view


def v2_success(message: str, *, title: str | None = None, footer: str | None = None) -> discord.ui.LayoutView:
    heading = f"### {EMOJI_SUCCESS} {title}" if title else None
    body = message if heading else f"{EMOJI_SUCCESS} {message}"
    return v2_card(body, title=heading, footer=footer, accent=ACCENT_SUCCESS)


def v2_error(message: str, *, title: str | None = None, footer: str | None = None) -> discord.ui.LayoutView:
    heading = f"### {EMOJI_ERROR} {title}" if title else None
    body = message if heading else f"{EMOJI_ERROR} {message}"
    return v2_card(body, title=heading, footer=footer, accent=ACCENT_DANGER)


def v2_warning(message: str, *, title: str | None = None, footer: str | None = None) -> discord.ui.LayoutView:
    heading = f"### {EMOJI_WARNING} {title}" if title else None
    body = message if heading else f"{EMOJI_WARNING} {message}"
    return v2_card(body, title=heading, footer=footer, accent=ACCENT_WARNING)


def v2_info(message: str, *, title: str | None = None, footer: str | None = None) -> discord.ui.LayoutView:
    return v2_card(message, title=title, footer=footer, accent=ACCENT_PRIMARY)


def v2_result(ok: bool, message: str, *, title: str | None = None) -> discord.ui.LayoutView:
    """Wrap a standard (ok, message) helper return value into a V2 success or error card."""
    return v2_success(message, title=title) if ok else v2_error(message, title=title)

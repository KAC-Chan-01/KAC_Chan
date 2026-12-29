import asyncio
import copy
import io
import os
import re
import unicodedata
from pathlib import Path

import discord
from PIL import Image, ImageDraw, ImageFilter, ImageFont, ImageOps

from functions.database import get_db
from functions.leveling import (
    COLLECTION_NAME,
    _flush_voice_user,
    _format_voice_time,
    _get_rank,
    _user_doc_id,
    _voice_pending,
    get_display_mode,
    get_progress,
)

CARD_WIDTH = 920
CARD_HEIGHT_ALL = 348
CARD_HEIGHT_SINGLE = 276
MAX_BG_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB upload cap before compression

MONTH_SHORT = ["", "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]

THEMES = {
    "midnight": {
        "bg": "#141824",
        "panel": "#1d2336",
        "accent": "#5865f2",
        "text": "#f3f5fa",
        "muted": "#9aa4bf",
        "track": "#2a324d",
        "light": False,
    },
    "sakura": {
        "bg": "#1f1622",
        "panel": "#2b1e30",
        "accent": "#f472b6",
        "text": "#fdf2f8",
        "muted": "#d4a5c2",
        "track": "#3f2b47",
        "light": False,
    },
    "paper": {
        "bg": "#f3f4f8",
        "panel": "#ffffff",
        "accent": "#2563eb",
        "text": "#181c26",
        "muted": "#5e677a",
        "track": "#dde2ec",
        "light": True,
    },
}

DEFAULT_CARD_PREFS = {
    "theme": "midnight",
    "accent_color": None,
    "bg_color": None,
    "bar_style": "rounded",  # rounded | square | striped
    "show_messages": True,
    "show_voice": True,
    "show_joined": True,
    "show_birthday": True,
    "bg_jpeg": None,
}

HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6})$")


# ==============================================================================
# COLOR & FONT HELPERS
# ==============================================================================

def _normalize_hex(val: str | None) -> str | None:
    if not val:
        return None
    m = HEX_RE.match(val.strip())
    return f"#{m.group(1).lower()}" if m else None


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _is_light_color(hex_color: str) -> bool:
    r, g, b = _hex_to_rgb(hex_color)
    luminance = (0.299 * r + 0.587 * g + 0.114 * b) / 255.0
    return luminance > 0.62


def _resolve_palette(prefs: dict) -> dict:
    theme_name = prefs.get("theme", "midnight")
    base = copy.deepcopy(THEMES.get(theme_name, THEMES["midnight"]))

    if theme_name == "custom" and prefs.get("bg_color"):
        bg = prefs["bg_color"]
        is_light = _is_light_color(bg)
        r, g, b = _hex_to_rgb(bg)
        shift = -14 if is_light else 14
        panel_rgb = (max(0, min(255, r + shift)), max(0, min(255, g + shift)), max(0, min(255, b + shift)))
        track_shift = -26 if is_light else 26
        track_rgb = (max(0, min(255, r + track_shift)), max(0, min(255, g + track_shift)), max(0, min(255, b + track_shift)))
        base = {
            "bg": bg,
            "panel": f"#{panel_rgb[0]:02x}{panel_rgb[1]:02x}{panel_rgb[2]:02x}",
            "accent": prefs.get("accent_color") or "#5865f2",
            "text": "#181c26" if is_light else "#f3f5fa",
            "muted": "#5e677a" if is_light else "#a4aec8",
            "track": f"#{track_rgb[0]:02x}{track_rgb[1]:02x}{track_rgb[2]:02x}",
            "light": is_light,
        }
    else:
        if prefs.get("accent_color"):
            base["accent"] = prefs["accent_color"]
        if prefs.get("bg_color"):
            base["bg"] = prefs["bg_color"]

    return base


def _find_font_path(bold: bool = False) -> str | None:
    base_dir = Path(__file__).resolve().parent.parent
    candidates = [
        # Optional bundled fonts in repo
        str(base_dir / "assets" / "fonts" / ("Inter-Bold.ttf" if bold else "Inter-Regular.ttf")),
        str(base_dir / "assets" / "fonts" / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")),
        # Windows
        r"C:\Windows\Fonts\segoeuib.ttf" if bold else r"C:\Windows\Fonts\segoeui.ttf",
        r"C:\Windows\Fonts\arialbd.ttf" if bold else r"C:\Windows\Fonts\arial.ttf",
        # Linux / Proxmox LXC
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


def _load_font(size: int, bold: bool = False) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    path = _find_font_path(bold=bold)
    if path:
        try:
            return ImageFont.truetype(path, size=size)
        except Exception:
            pass
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def _truncate_text(draw: ImageDraw.ImageDraw, text: str, font, max_width: int) -> str:
    if draw.textlength(text, font=font) <= max_width:
        return text
    ellipsis = "..."
    trimmed = text
    while trimmed and draw.textlength(trimmed + ellipsis, font=font) > max_width:
        trimmed = trimmed[:-1]
    return (trimmed + ellipsis) if trimmed else ellipsis


# Script-aware Unicode fallback fonts (zero extra Python dependencies)
_FALLBACK_FONT_CANDIDATES: dict[str, list[str]] = {
    "bengali": [
        "/usr/share/fonts/truetype/noto/NotoSansBengali-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansBengali-Regular.ttf",
        "/usr/share/fonts/truetype/lohit-bengali/Lohit-Bengali.ttf",
        r"C:\Windows\Fonts\NirmalaB.ttf",
        r"C:\Windows\Fonts\Nirmala.ttf",
    ],
    "devanagari": [
        "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansDevanagari-Regular.ttf",
        "/usr/share/fonts/truetype/lohit-devanagari/Lohit-Devanagari.ttf",
        r"C:\Windows\Fonts\NirmalaB.ttf",
        r"C:\Windows\Fonts\Nirmala.ttf",
    ],
    "cjk": [
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
        "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
        r"C:\Windows\Fonts\YuGothB.ttc",
        r"C:\Windows\Fonts\YuGothM.ttc",
        r"C:\Windows\Fonts\meiryob.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\malgunbd.ttf",
    ],
    "arabic": [
        "/usr/share/fonts/truetype/noto/NotoSansArabic-Bold.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansArabic-Regular.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
    ],
    "symbols": [
        "/usr/share/fonts/truetype/noto/NotoSansSymbols2-Regular.ttf",
        "/usr/share/fonts/truetype/noto/NotoSansSymbols-Bold.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        r"C:\Windows\Fonts\seguisym.ttf",
    ],
}

_fallback_cache: dict[tuple[str, int], ImageFont.FreeTypeFont | None] = {}


def _get_fallback_font(script: str, size: int) -> ImageFont.FreeTypeFont | None:
    key = (script, size)
    if key in _fallback_cache:
        return _fallback_cache[key]
    for path in _FALLBACK_FONT_CANDIDATES.get(script, []):
        if os.path.exists(path):
            try:
                loaded = ImageFont.truetype(path, size=size)
                _fallback_cache[key] = loaded
                return loaded
            except Exception:
                continue
    _fallback_cache[key] = None
    return None


def _script_for_char(ch: str) -> str | None:
    cp = ord(ch)
    if 0x0980 <= cp <= 0x09FF:
        return "bengali"
    if 0x0900 <= cp <= 0x097F:
        return "devanagari"
    if (
        0x3000 <= cp <= 0x30FF  # CJK punctuation, Hiragana, Katakana
        or 0x3400 <= cp <= 0x4DBF  # CJK Ext A
        or 0x4E00 <= cp <= 0x9FFF  # CJK Unified Ideographs
        or 0xAC00 <= cp <= 0xD7AF  # Hangul Syllables
        or 0xFF00 <= cp <= 0xFFEF  # Fullwidth forms
    ):
        return "cjk"
    if 0x0600 <= cp <= 0x06FF or 0x0750 <= cp <= 0x077F or 0xFB50 <= cp <= 0xFEFC:
        return "arabic"
    if cp >= 0x2000 and not ch.isspace():
        return "symbols"
    return None


def _normalize_display_text(text: str) -> str:
    """Convert fancy math/styled Unicode letters (e.g. 𝓐𝓵𝓲𝓬𝓮) to readable letters while keeping real scripts."""
    normalized = unicodedata.normalize("NFKC", text)
    return normalized if normalized.strip() else text


def _draw_text_with_fallback(
    draw: ImageDraw.ImageDraw,
    pos: tuple[int, int],
    text: str,
    primary_font,
    size: int,
    fill: tuple[int, int, int],
    max_width: int,
) -> None:
    """Draw text using script-appropriate fallback fonts, truncating cleanly to max_width."""
    text = _normalize_display_text(text)
    char_fonts = []
    for ch in text:
        script = _script_for_char(ch)
        fb = _get_fallback_font(script, size) if script else None
        char_fonts.append((ch, fb or primary_font))

    def _measure(items) -> float:
        return sum(draw.textlength(c, font=f) for c, f in items)

    if _measure(char_fonts) > max_width:
        ellipsis = "..."
        ell_w = draw.textlength(ellipsis, font=primary_font)
        trimmed = char_fonts
        while trimmed and _measure(trimmed) + ell_w > max_width:
            trimmed = trimmed[:-1]
        char_fonts = trimmed + [(c, primary_font) for c in ellipsis]

    # Group contiguous characters sharing the same font for crisp kerning
    x, y = pos
    run_text = []
    run_font = None
    for ch, f in char_fonts:
        if f is run_font:
            run_text.append(ch)
        else:
            if run_text and run_font is not None:
                s = "".join(run_text)
                draw.text((x, y), s, font=run_font, fill=fill)
                x += int(draw.textlength(s, font=run_font))
            run_text = [ch]
            run_font = f
    if run_text and run_font is not None:
        draw.text((x, y), "".join(run_text), font=run_font, fill=fill)



# ==============================================================================
# MONGODB CARD PREFERENCES (_id: "card:<user_id>" inside "leveling")
# ==============================================================================

def _card_doc_id(user_id: int) -> str:
    return f"card:{user_id}"


async def get_card_prefs(user_id: int) -> dict:
    prefs = copy.deepcopy(DEFAULT_CARD_PREFS)
    db = get_db()
    if db is None:
        return prefs
    doc = await db[COLLECTION_NAME].find_one({"_id": _card_doc_id(user_id)})
    if doc:
        for key in DEFAULT_CARD_PREFS:
            if key in doc:
                prefs[key] = doc[key]
    return prefs


async def save_card_prefs(
    user_id: int,
    theme: str | None = None,
    accent_color: str | None = None,
    bg_color: str | None = None,
    bar_style: str | None = None,
    show_messages: bool | None = None,
    show_voice: bool | None = None,
    show_joined: bool | None = None,
    show_birthday: bool | None = None,
) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."

    prefs = await get_card_prefs(user_id)

    if accent_color is not None:
        norm = _normalize_hex(accent_color)
        if not norm:
            return False, "Invalid `accent_color`. Use a 6-digit hex code like `#f472b6`."
        prefs["accent_color"] = norm

    if bg_color is not None:
        norm = _normalize_hex(bg_color)
        if not norm:
            return False, "Invalid `bg_color`. Use a 6-digit hex code like `#181a28`."
        prefs["bg_color"] = norm

    if theme is not None:
        prefs["theme"] = theme
        if theme != "custom" and accent_color is None:
            prefs["accent_color"] = None
        if theme != "custom" and bg_color is None:
            prefs["bg_color"] = None

    if bar_style is not None:
        prefs["bar_style"] = bar_style
    if show_messages is not None:
        prefs["show_messages"] = show_messages
    if show_voice is not None:
        prefs["show_voice"] = show_voice
    if show_joined is not None:
        prefs["show_joined"] = show_joined
    if show_birthday is not None:
        prefs["show_birthday"] = show_birthday

    doc = {"_id": _card_doc_id(user_id), "type": "card", "user_id": user_id, **prefs}
    await db[COLLECTION_NAME].replace_one({"_id": doc["_id"]}, doc, upsert=True)
    return True, "Updated your rank card settings! Run `/rank` to preview."


def _compress_background_sync(raw_bytes: bytes) -> bytes:
    with Image.open(io.BytesIO(raw_bytes)) as img:
        rgb = ImageOps.exif_transpose(img).convert("RGB")
        fitted = ImageOps.fit(rgb, (CARD_WIDTH, CARD_HEIGHT_ALL), method=Image.Resampling.LANCZOS)
        out = io.BytesIO()
        fitted.save(out, format="JPEG", quality=80, optimize=True)
        return out.getvalue()


async def save_card_background(user_id: int, attachment: discord.Attachment | None) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."

    prefs = await get_card_prefs(user_id)

    if attachment is None:
        prefs["bg_jpeg"] = None
        doc = {"_id": _card_doc_id(user_id), "type": "card", "user_id": user_id, **prefs}
        await db[COLLECTION_NAME].replace_one({"_id": doc["_id"]}, doc, upsert=True)
        return True, "Removed your custom rank card background."

    if attachment.size > MAX_BG_UPLOAD_BYTES:
        return False, "Image is too large. Please upload an image under **5 MB**."

    ctype = (attachment.content_type or "").lower()
    fname = attachment.filename.lower()
    if not (ctype.startswith("image/") or fname.endswith((".png", ".jpg", ".jpeg", ".webp"))):
        return False, "Please upload a valid PNG, JPG, or WebP image."

    try:
        raw = await attachment.read()
        compressed = await asyncio.to_thread(_compress_background_sync, raw)
    except Exception as e:
        return False, f"Could not process that image: `{e}`"

    prefs["bg_jpeg"] = compressed
    doc = {"_id": _card_doc_id(user_id), "type": "card", "user_id": user_id, **prefs}
    await db[COLLECTION_NAME].replace_one({"_id": doc["_id"]}, doc, upsert=True)
    kb = len(compressed) / 1024
    return True, f"Saved your custom rank card background (optimized to **{kb:.1f} KB**)! Run `/rank` to preview."


async def reset_card_prefs(user_id: int) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    await db[COLLECTION_NAME].delete_one({"_id": _card_doc_id(user_id)})
    return True, "Reset your rank card back to the default **Midnight** theme."


# ==============================================================================
# PILLOW PNG RENDERER (RUNS IN THREAD)
# ==============================================================================

def _shift_hue_rgb(rgb: tuple[int, int, int], delta_r: int = 38, delta_g: int = -24, delta_b: int = 56) -> tuple[int, int, int]:
    """Produce a soft companion glow color from the primary accent color."""
    return (
        max(0, min(255, rgb[0] + delta_r)),
        max(0, min(255, rgb[1] + delta_g)),
        max(0, min(255, rgb[2] + delta_b)),
    )


def _draw_progress_bar(
    canvas: Image.Image,
    box: tuple[int, int, int, int],
    pct: float,
    track_rgba: tuple[int, int, int, int],
    accent_rgb: tuple[int, int, int],
    style: str = "rounded",
    is_light: bool = False,
) -> None:
    x0, y0, x1, y1 = box
    w = max(1, x1 - x0)
    h = max(1, y1 - y0)
    radius = 0 if style == "square" else h // 2

    track_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    tdraw = ImageDraw.Draw(track_layer)
    border_rgba = (255, 255, 255, 110 if is_light else 36)
    tdraw.rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=track_rgba, outline=border_rgba, width=1)
    canvas.alpha_composite(track_layer, (x0, y0))

    fill_w = int(round(w * max(0.0, min(100.0, pct)) / 100.0))
    if fill_w <= 0:
        return
    if style != "square":
        fill_w = max(min(w, h), fill_w)
    fill_w = min(w, fill_w)

    bar_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    bdraw = ImageDraw.Draw(bar_layer)
    # Soft accent gradient feel along fill width
    fill_end_rgb = _shift_hue_rgb(accent_rgb, 26, 22, 34)
    if fill_w > 4:
        for bx in range(fill_w):
            t = bx / max(1, fill_w - 1)
            r = int(accent_rgb[0] + (fill_end_rgb[0] - accent_rgb[0]) * t)
            g = int(accent_rgb[1] + (fill_end_rgb[1] - accent_rgb[1]) * t)
            b = int(accent_rgb[2] + (fill_end_rgb[2] - accent_rgb[2]) * t)
            bdraw.line([(bx, 0), (bx, h)], fill=(r, g, b, 255))
    else:
        bdraw.rectangle((0, 0, fill_w, h), fill=(*accent_rgb, 255))

    if style == "striped":
        stripe_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        sdraw = ImageDraw.Draw(stripe_layer)
        for sx in range(-h, fill_w + h, 18):
            sdraw.polygon(
                [(sx, h), (sx + 7, h), (sx + 7 + h, 0), (sx + h, 0)],
                fill=(255, 255, 255, 52),
            )
        bar_layer = Image.alpha_composite(bar_layer, stripe_layer)

    # Subtle glossy top highlight inside the filled bar
    gloss_h = max(3, h // 2 - 2)
    bdraw.rectangle((0, 0, fill_w, gloss_h), fill=(255, 255, 255, 48))

    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, fill_w, h), radius=radius, fill=255)
    clipped = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    clipped.paste(bar_layer, (0, 0), mask)
    canvas.alpha_composite(clipped, (x0, y0))


def _fit_left_right_text(
    draw: ImageDraw.ImageDraw,
    left_text: str,
    right_text: str,
    left_font,
    right_font,
    max_width: int,
    min_gap: int = 16,
) -> tuple[str, str]:
    """Ensure left and right header labels never overlap or exceed max_width."""
    rw = int(draw.textlength(right_text, font=right_font))
    lw = int(draw.textlength(left_text, font=left_font))
    if lw + min_gap + rw <= max_width:
        return left_text, right_text
    avail_left = max(80, max_width - min_gap - rw)
    left_clean = _truncate_text(draw, left_text, left_font, avail_left)
    lw = int(draw.textlength(left_clean, font=left_font))
    if lw + min_gap + rw <= max_width:
        return left_clean, right_text
    avail_right = max(60, max_width - min_gap - lw)
    right_clean = _truncate_text(draw, right_text, right_font, avail_right)
    return left_clean, right_clean


def _render_card_sync(
    display_name: str,
    username: str,
    avatar_bytes: bytes | None,
    view: str,
    stats: dict,
    prefs: dict,
) -> bytes:
    is_dual = view in ("all", "chat_voice")
    height = CARD_HEIGHT_ALL if is_dual else CARD_HEIGHT_SINGLE
    palette = _resolve_palette(prefs)
    has_bg = bool(prefs.get("bg_jpeg"))
    is_light = False if has_bg else bool(palette.get("light", False))

    accent_rgb = _hex_to_rgb(palette["accent"])
    accent_alt_rgb = _shift_hue_rgb(accent_rgb, 42, -32, 68)
    bg_rgb = _hex_to_rgb(palette["bg"])

    if has_bg:
        text_rgb = (246, 248, 255)
        muted_rgb = (205, 214, 232)
        track_rgba = (255, 255, 255, 36)
        panel_fill = (16, 20, 34, 152)
        panel_border = (255, 255, 255, 76)
        pill_fill = (255, 255, 255, 28)
        pill_border = (255, 255, 255, 58)
    elif is_light:
        text_rgb = _hex_to_rgb(palette["text"])
        muted_rgb = _hex_to_rgb(palette["muted"])
        track_rgba = (15, 23, 42, 26)
        panel_fill = (255, 255, 255, 168)
        panel_border = (255, 255, 255, 225)
        pill_fill = (255, 255, 255, 138)
        pill_border = (15, 23, 42, 26)
    else:
        text_rgb = _hex_to_rgb(palette["text"])
        muted_rgb = _hex_to_rgb(palette["muted"])
        track_rgba = (255, 255, 255, 28)
        panel_fill = (255, 255, 255, 18)
        panel_border = (255, 255, 255, 54)
        pill_fill = (255, 255, 255, 22)
        pill_border = (255, 255, 255, 42)

    # Base backdrop with soft ambient glassmorphism orbs
    canvas = Image.new("RGBA", (CARD_WIDTH, height), (*bg_rgb, 255))

    if has_bg:
        try:
            with Image.open(io.BytesIO(prefs["bg_jpeg"])) as bg_img:
                fitted_bg = ImageOps.fit(bg_img.convert("RGBA"), (CARD_WIDTH, height), method=Image.Resampling.LANCZOS)
                canvas.paste(fitted_bg, (0, 0))
            scrim = Image.new("RGBA", (CARD_WIDTH, height), (8, 12, 24, 96))
            canvas = Image.alpha_composite(canvas, scrim)
        except Exception:
            pass
    else:
        glow = Image.new("RGBA", (CARD_WIDTH, height), (0, 0, 0, 0))
        gdraw = ImageDraw.Draw(glow)
        orb_alpha = 72 if is_light else 96
        gdraw.ellipse((-110, -120, 360, height + 40), fill=(*accent_rgb, orb_alpha))
        gdraw.ellipse((CARD_WIDTH - 420, -90, CARD_WIDTH + 130, height + 80), fill=(*accent_alt_rgb, orb_alpha - 10))
        gdraw.ellipse((CARD_WIDTH // 2 - 200, height - 120, CARD_WIDTH // 2 + 260, height + 180), fill=(*accent_rgb, 48))
        glow = glow.filter(ImageFilter.GaussianBlur(radius=68))
        canvas = Image.alpha_composite(canvas, glow)

    # Glass panel geometry (generous outer margin so nothing clips)
    px0, py0 = 22, 22
    px1, py1 = CARD_WIDTH - 22, height - 22
    panel_radius = 24

    panel_mask = Image.new("L", (CARD_WIDTH, height), 0)
    ImageDraw.Draw(panel_mask).rounded_rectangle((px0, py0, px1, py1), radius=panel_radius, fill=255)

    # Frosted backdrop blur directly behind the glass panel
    frosted = canvas.filter(ImageFilter.GaussianBlur(radius=22 if has_bg else 14))
    canvas.paste(frosted, (0, 0), panel_mask)

    # Translucent glass surface + subtle diagonal sheen + crisp edge border
    glass_layer = Image.new("RGBA", (CARD_WIDTH, height), (0, 0, 0, 0))
    gpdraw = ImageDraw.Draw(glass_layer)
    gpdraw.rounded_rectangle((px0, py0, px1, py1), radius=panel_radius, fill=panel_fill)

    sheen = Image.new("RGBA", (CARD_WIDTH, height), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(sheen)
    sdraw.polygon([(px0, py0), (px0 + 420, py0), (px0 + 180, py1), (px0, py1)], fill=(255, 255, 255, 20 if is_light else 14))
    glass_layer.paste(sheen, (0, 0), panel_mask)

    # Subtle top specular highlight & crisp 1px glass border
    gpdraw.rounded_rectangle((px0, py0, px1, py1), radius=panel_radius, outline=panel_border, width=1)
    canvas = Image.alpha_composite(canvas, glass_layer)

    draw = ImageDraw.Draw(canvas)

    # Fonts
    f_name = _load_font(30, bold=True)
    f_tag = _load_font(16, bold=False)
    f_badge = _load_font(18, bold=True)
    f_label = _load_font(17, bold=True)
    f_small = _load_font(15, bold=False)
    f_pill = _load_font(14, bold=True)

    # Circular avatar with soft glow halo + frosted double ring
    av_size = 152 if is_dual else 140
    av_x = px0 + 34
    av_y = (height - av_size) // 2

    av_halo = Image.new("RGBA", (CARD_WIDTH, height), (0, 0, 0, 0))
    ImageDraw.Draw(av_halo).ellipse(
        (av_x - 10, av_y - 10, av_x + av_size + 10, av_y + av_size + 10),
        fill=(*accent_rgb, 110),
    )
    av_halo = av_halo.filter(ImageFilter.GaussianBlur(radius=14))
    canvas = Image.alpha_composite(canvas, av_halo)
    draw = ImageDraw.Draw(canvas)

    draw.ellipse(
        (av_x - 6, av_y - 6, av_x + av_size + 6, av_y + av_size + 6),
        fill=(255, 255, 255, 85 if is_light else 48),
    )
    draw.ellipse(
        (av_x - 3, av_y - 3, av_x + av_size + 3, av_y + av_size + 3),
        fill=(*accent_rgb, 255),
    )

    if avatar_bytes:
        try:
            with Image.open(io.BytesIO(avatar_bytes)) as av_img:
                av = ImageOps.fit(av_img.convert("RGBA"), (av_size, av_size), method=Image.Resampling.LANCZOS)
                mask = Image.new("L", (av_size, av_size), 0)
                ImageDraw.Draw(mask).ellipse((0, 0, av_size, av_size), fill=255)
                canvas.paste(av, (av_x, av_y), mask)
        except Exception:
            draw.ellipse((av_x, av_y, av_x + av_size, av_y + av_size), fill=(48, 56, 80, 255))
    else:
        draw.ellipse((av_x, av_y, av_x + av_size, av_y + av_size), fill=(48, 56, 80, 255))

    # Content area strictly bounded inside the glass panel
    cx0 = av_x + av_size + 34
    cx1 = px1 - 36
    cw = max(160, cx1 - cx0)
    bar_style = prefs.get("bar_style", "rounded")

    if is_dual:
        # Dual-track (Chat & Voice) layout safely spaced within 348px height (panel: 22..326)
        _draw_text_with_fallback(draw, (cx0, py0 + 24), display_name, f_name, 30, text_rgb, cw)
        tag_clean = _truncate_text(draw, f"@{username}", f_tag, cw)
        draw.text((cx0, py0 + 62), tag_clean, font=f_tag, fill=muted_rgb)

        # Chat track
        c = stats["chat"]
        c_left = f"CHAT  •  Lv.{c['level']}  (#{c['rank']})"
        c_right = "MAX LEVEL" if c["at_max"] else f"{c['xp_into_level']:,} / {c['xp_for_next']:,} XP ({c['pct']:.0f}%)"
        c_left, c_right = _fit_left_right_text(draw, c_left, c_right, f_label, f_small, cw)
        draw.text((cx0, py0 + 102), c_left, font=f_label, fill=text_rgb)
        draw.text((cx1 - int(draw.textlength(c_right, font=f_small)), py0 + 104), c_right, font=f_small, fill=muted_rgb)
        _draw_progress_bar(canvas, (cx0, py0 + 129, cx1, py0 + 151), c["pct"], track_rgba, accent_rgb, bar_style, is_light=is_light)

        # Voice track
        v = stats["voice"]
        v_left = f"VOICE  •  Lv.{v['level']}  (#{v['rank']})"
        v_right = "MAX LEVEL" if v["at_max"] else f"{v['xp_into_level']:,} / {v['xp_for_next']:,} XP ({v['pct']:.0f}%)"
        v_left, v_right = _fit_left_right_text(draw, v_left, v_right, f_label, f_small, cw)
        draw.text((cx0, py0 + 169), v_left, font=f_label, fill=text_rgb)
        draw.text((cx1 - int(draw.textlength(v_right, font=f_small)), py0 + 171), v_right, font=f_small, fill=muted_rgb)
        _draw_progress_bar(canvas, (cx0, py0 + 196, cx1, py0 + 218), v["pct"], track_rgba, accent_alt_rgb, bar_style, is_light=is_light)

        pills_y = py0 + 242
    else:
        # Single-track layout safely spaced within 276px height (panel: 22..254)
        primary_key = "total" if view in ("all", "total") else view
        primary = stats[primary_key]
        badge_text = f"#{primary['rank']}  •  LV.{primary['level']}"
        bw = int(draw.textlength(badge_text, font=f_badge)) + 28
        bh = 36
        bx0 = cx1 - bw
        by0 = py0 + 24

        # Frosted badge pill for Rank & Level
        badge_layer = Image.new("RGBA", (CARD_WIDTH, height), (0, 0, 0, 0))
        bdraw = ImageDraw.Draw(badge_layer)
        bdraw.rounded_rectangle(
            (bx0, by0, cx1, by0 + bh),
            radius=12,
            fill=(*accent_rgb, 48 if not is_light else 36),
            outline=(*accent_rgb, 175),
            width=1,
        )
        canvas = Image.alpha_composite(canvas, badge_layer)
        draw = ImageDraw.Draw(canvas)
        draw.text((bx0 + 14, by0 + 7), badge_text, font=f_badge, fill=text_rgb if not is_light else accent_rgb)

        avail_name_w = max(110, cw - bw - 18)
        _draw_text_with_fallback(draw, (cx0, py0 + 22), display_name, f_name, 30, text_rgb, avail_name_w)
        tag_clean = _truncate_text(draw, f"@{username}", f_tag, avail_name_w)
        draw.text((cx0, py0 + 60), tag_clean, font=f_tag, fill=muted_rgb)

        label_map = {"total": "OVERALL XP", "chat": "CHAT XP", "voice": "VOICE XP"}
        p_left = label_map.get(primary_key, "OVERALL XP")
        p_right = (
            f"Total: {primary['xp']:,} XP (MAX)"
            if primary["at_max"]
            else f"{primary['xp_into_level']:,} / {primary['xp_for_next']:,} XP  •  Total {primary['xp']:,}"
        )
        p_left, p_right = _fit_left_right_text(draw, p_left, p_right, f_label, f_small, cw)
        draw.text((cx0, py0 + 104), p_left, font=f_label, fill=text_rgb)
        draw.text((cx1 - int(draw.textlength(p_right, font=f_small)), py0 + 106), p_right, font=f_small, fill=muted_rgb)
        _draw_progress_bar(canvas, (cx0, py0 + 132, cx1, py0 + 158), primary["pct"], track_rgba, accent_rgb, bar_style, is_light=is_light)

        pills_y = py0 + 180

    # Bottom frosted stat pills (strictly clipped to cx1 and inside panel bottom)
    pills = []
    if prefs.get("show_messages", True):
        pills.append(f"Msgs  {stats['messages']:,}")
    if prefs.get("show_voice", True):
        pills.append(f"VC  {stats['voice_time']}")
    if prefs.get("show_joined", True) and stats.get("joined"):
        pills.append(f"Joined  {stats['joined']}")
    if prefs.get("show_birthday", True) and stats.get("birthday"):
        pills.append(f"Bday  {stats['birthday']}")

    pill_h = 30
    pill_layer = Image.new("RGBA", (CARD_WIDTH, height), (0, 0, 0, 0))
    pldraw = ImageDraw.Draw(pill_layer)
    px = cx0
    placed = []
    for pill_text in pills:
        tw = int(draw.textlength(pill_text, font=f_pill))
        pw = tw + 24
        if px + pw > cx1:
            break
        pldraw.rounded_rectangle(
            (px, pills_y, px + pw, pills_y + pill_h),
            radius=10,
            fill=pill_fill,
            outline=pill_border,
            width=1,
        )
        placed.append((px + 12, pills_y + 6, pill_text))
        px += pw + 10

    canvas = Image.alpha_composite(canvas, pill_layer)
    draw = ImageDraw.Draw(canvas)
    for tx, ty, txt in placed:
        draw.text((tx, ty), txt, font=f_pill, fill=text_rgb)

    # Clip outer rounded corners cleanly
    outer_mask = Image.new("L", (CARD_WIDTH, height), 0)
    ImageDraw.Draw(outer_mask).rounded_rectangle((0, 0, CARD_WIDTH, height), radius=28, fill=255)
    final_img = Image.new("RGBA", (CARD_WIDTH, height), (0, 0, 0, 0))
    final_img.paste(canvas, (0, 0), outer_mask)

    out = io.BytesIO()
    final_img.save(out, format="PNG")
    return out.getvalue()


# ==============================================================================
# PUBLIC ENTRYPOINT FOR /rank
# ==============================================================================

async def generate_rank_card_file(member: discord.Member, view: str = "all") -> tuple[bool, discord.File | str]:
    """Fetch user stats + birthday + card prefs and render a PNG discord.File."""
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected right now."

    if member.id in _voice_pending:
        await _flush_voice_user(member.id)

    doc = await db[COLLECTION_NAME].find_one({"_id": _user_doc_id(member.id)})
    chat_xp = int(doc.get("chat_xp", 0)) if doc else 0
    voice_xp = int(doc.get("voice_xp", 0)) if doc else 0
    total_xp = int(doc.get("total_xp", chat_xp + voice_xp)) if doc else 0
    total_msgs = int(doc.get("total_messages", 0)) if doc else 0
    voice_ms = int(doc.get("voice_ms", 0)) if doc else 0

    t_prog = get_progress("total", total_xp)
    c_prog = get_progress("chat", chat_xp)
    v_prog = get_progress("voice", voice_xp)

    t_prog["rank"] = await _get_rank("total_xp", total_xp)
    c_prog["rank"] = await _get_rank("chat_xp", chat_xp)
    v_prog["rank"] = await _get_rank("voice_xp", voice_xp)

    # Pull birthday from existing "birthday" collection if saved (month & day only)
    bday_str = None
    bday_doc = await db["birthday"].find_one({"_id": "users"})
    if bday_doc:
        entry = bday_doc.get("entries", {}).get(str(member.id))
        if entry and not entry.get("privacy", False):
            mo = int(entry.get("month", 0))
            dy = int(entry.get("day", 0))
            if 1 <= mo <= 12 and 1 <= dy <= 31:
                bday_str = f"{MONTH_SHORT[mo]} {dy}"

    joined_str = member.joined_at.strftime("%b %Y") if member.joined_at else None

    stats = {
        "total": t_prog,
        "chat": c_prog,
        "voice": v_prog,
        "messages": total_msgs,
        "voice_time": _format_voice_time(voice_ms),
        "joined": joined_str,
        "birthday": bday_str,
    }

    prefs = await get_card_prefs(member.id)

    avatar_bytes = None
    try:
        avatar_bytes = await member.display_avatar.replace(size=256, format="png").read()
    except Exception:
        pass

    display_mode = get_display_mode()
    if display_mode == "overall":
        effective_view = "total"
    elif view in ("auto", "all", "total"):
        effective_view = "chat_voice"
    elif view in ("chat", "voice"):
        effective_view = view
    else:
        effective_view = "chat_voice"

    png_bytes = await asyncio.to_thread(
        _render_card_sync,
        member.display_name,
        member.name,
        avatar_bytes,
        effective_view,
        stats,
        prefs,
    )

    return True, discord.File(io.BytesIO(png_bytes), filename=f"rank_{member.id}.png")

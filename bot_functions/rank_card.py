import asyncio
import colorsys
import copy
import ctypes
import gc
import hashlib
import io
import logging
from datetime import date
import math
import os
import re
import sys
import time
import unicodedata
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import discord
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

from shared_functions.database import get_db
from bot_functions.leveling import (
    COLLECTION_NAME,
    _flush_voice_user,
    _format_voice_time,
    _user_doc_id,
    _voice_pending,
    get_display_mode,
    get_leaderboard_rank,
    get_progress,
)
from bot_functions.ui import ACCENT_PRIMARY, OwnedLayoutView, v2_card

# ==============================================================================
# CANVAS & DESIGN CONSTANTS (1400 x 1120px, 5:4 aspect ratio, 2x supersampled)
# ==============================================================================

_log = logging.getLogger(__name__)

CARD_WIDTH = 1400
CARD_HEIGHT = 1120
SS = 2  # Render internally at 2800x2240 and downsample for crisp anti-aliasing

BODY_X0 = 30
BODY_Y0 = 112
BODY_W = 1340
BODY_H = 960
BODY_X1 = BODY_X0 + BODY_W  # 1370
BODY_Y1 = BODY_Y0 + BODY_H  # 1072
BODY_RADIUS = 65

AVATAR_DIAM = 250
AVATAR_R = AVATAR_DIAM // 2  # 125
AVATAR_CX = CARD_WIDTH // 2  # 700
AVATAR_CY = 160
AVATAR_GAP = 11  # ~4.4% of avatar diameter (true alpha transparency)
CUTOUT_R = AVATAR_R + AVATAR_GAP  # 136
SHOULDER_R = 24  # Smooth fillet radius where cutout meets top edge

NICK_YC = 430
USER_YC = 505
BDAY_YC = 575

PANEL_Y0 = 695
PANEL_W = 605
PANEL_H = 305
PANEL_RADIUS = 32
PANEL_GAP = 36
PANEL_PAD_X = 40
BAR_H = 30

# Total width of dual panels = 605 + 36 + 605 = 1246, centered inside 1400px -> x0 = 77
DUAL_LEFT_X0 = (CARD_WIDTH - (PANEL_W * 2 + PANEL_GAP)) // 2  # 77
DUAL_RIGHT_X0 = DUAL_LEFT_X0 + PANEL_W + PANEL_GAP  # 718

# Background gradient stops for Overlay Mode from card body top (0%) to bottom (100%)
BG_GRADIENT_STOPS = (
    (0.00, 0.00),
    (0.15, 0.05),
    (0.25, 0.20),
    (0.35, 0.45),
    (0.45, 0.70),
    (0.55, 0.95),
    (0.60, 1.00),
    (1.00, 1.00),
)

# Background image opacity stops for Fade Mode from card body top (0%) to bottom (100%)
BG_FADE_STOPS = (
    (0.00, 1.00),
    (0.10, 1.00),
    (0.20, 0.95),
    (0.30, 0.80),
    (0.35, 0.70),
    (0.40, 0.55),
    (0.45, 0.40),
    (0.50, 0.25),
    (0.55, 0.10),
    (0.60, 0.00),
    (1.00, 0.00),
)

BG_BLEND_MODES = ("overlay", "fade")

MAX_BG_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB upload cap before compression
BG_STORAGE_DIR = Path(__file__).resolve().parent.parent / "data" / "rank_backgrounds"
RANK_BG_CACHE_MAX_BYTES = max(1024 * 1024, int(os.getenv("RANK_BG_CACHE_MAX_BYTES", str(16 * 1024 * 1024))))
RANK_ASSET_CACHE_MAX_BYTES = max(1024 * 1024, int(os.getenv("RANK_ASSET_CACHE_MAX_BYTES", str(16 * 1024 * 1024))))
RANK_CACHE_TTL_SECONDS = max(10.0, float(os.getenv("RANK_CACHE_TTL_SECONDS", "300")))
MAX_CONCURRENT_IMAGE_OPS = max(1, int(os.getenv("MAX_CONCURRENT_IMAGE_OPS", "2")))

MONTH_FULL = [
    "",
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
]

THEMES = {
    "deep_purple": {
        "bg": "#351747",
        "bottom_bg": "#19082e",
        "primary_text": "#ffffff",
        "secondary_text": "#d5a5fa",
        "chat_accent": "#bf8af5",
        "voice_accent": "#9af4bc",
        "panel_border": "#dd9bff",
    },
    "midnight": {
        "bg": "#1d2747",
        "bottom_bg": "#0c1124",
        "primary_text": "#ffffff",
        "secondary_text": "#b8c7ff",
        "chat_accent": "#9eb4ff",
        "voice_accent": "#9af4bc",
        "panel_border": "#a6bcff",
    },
    "sakura": {
        "bg": "#451c35",
        "bottom_bg": "#1e0918",
        "primary_text": "#ffffff",
        "secondary_text": "#f9b8dc",
        "chat_accent": "#f6a5d4",
        "voice_accent": "#9af4bc",
        "panel_border": "#ffaee0",
    },
    "paper": {
        "bg": "#eef1f8",
        "bottom_bg": "#cfd7eb",
        "primary_text": "#181c2c",
        "secondary_text": "#4b5575",
        "chat_accent": "#7c6cf0",
        "voice_accent": "#2eb872",
        "panel_border": "#6d78a6",
    },
}

DEFAULT_CARD_PREFS = {
    "theme": "auto",
    "bg_blend_mode": "fade",
    "accent_color": None,
    "bg_color": None,
    "panel_icon_color": None,
    "panel_text_color": None,
    "panel_numbers_color": None,
    "panel_bar_color": None,
    "panel_track_color": None,
    "panel_fill_color": None,
    "panel_border_color": None,
    "rank_pill_color": None,
    "bar_style": "rounded",
    "show_messages": True,
    "show_voice": True,
    "show_joined": True,
    "show_birthday": True,
    "show_avatar_decoration": True,
    "bg_file": None,
    "bg_size": None,
    "bg_hash": None,
    "bg_dominant_color": None,
}

_CARD_COLOR_KEYS = tuple(
    key for key in DEFAULT_CARD_PREFS if key.endswith("_color") and key != "bg_dominant_color"
)

HEX_RE = re.compile(r"^#?([0-9a-fA-F]{6}|[0-9a-fA-F]{8})$")


# ==============================================================================
# COLOR & FONT HELPERS
# ==============================================================================

def _normalize_hex(val: str | None) -> str | None:
    if not isinstance(val, str) or not val:
        return None
    m = HEX_RE.match(val.strip())
    if not m:
        return None
    digits = m.group(1).lower()
    if len(digits) == 6:
        digits += "ff"
    return f"#{digits}"


def _hex_to_rgb(hex_color: str) -> tuple[int, int, int]:
    h = hex_color.lstrip("#")
    return int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)


def _hex_to_rgba(hex_color: str, default_alpha: int = 255) -> tuple[int, int, int, int]:
    h = hex_color.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    a = int(h[6:8], 16) if len(h) >= 8 else default_alpha
    return r, g, b, a


def _is_light_color(hex_color: str) -> bool:
    r, g, b = _hex_to_rgb(hex_color)
    return (0.299 * r + 0.587 * g + 0.114 * b) / 255.0 > 0.62


def _derive_palette_from_bg(bg_hex: str, custom_accent: str | None = None) -> dict:
    r, g, b = _hex_to_rgb(bg_hex)
    h, l, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    is_light = _is_light_color(bg_hex)

    def _hls_hex(hh: float, ll: float, ss: float) -> str:
        rr, gg, bb = colorsys.hls_to_rgb(hh % 1.0, max(0.0, min(1.0, ll)), max(0.0, min(1.0, ss)))
        return f"#{int(rr * 255):02x}{int(gg * 255):02x}{int(bb * 255):02x}"

    if is_light:
        bottom = _hls_hex(h, max(0.72, l - 0.14), min(0.45, s + 0.08))
        primary_text = "#181c2c"
        secondary_text = _hls_hex(h, 0.34, min(0.55, max(0.28, s)))
        chat_accent = custom_accent or _hls_hex(h, 0.52, min(0.75, max(0.45, s + 0.2)))
        voice_accent = "#2eb872"
        panel_border = secondary_text
    else:
        bottom = _hls_hex(h, max(0.04, l - 0.10), min(0.85, s + 0.12))
        primary_text = "#ffffff"
        secondary_text = _hls_hex(h, min(0.84, max(0.76, l + 0.56)), min(0.88, max(0.45, s + 0.18)))
        chat_accent = custom_accent or _hls_hex(h, min(0.78, max(0.72, l + 0.52)), min(0.86, max(0.52, s + 0.16)))
        voice_accent = "#9af4bc"
        panel_border = _hls_hex(h, 0.80, min(0.95, max(0.55, s + 0.2)))

    return {
        "bg": bg_hex,
        "bottom_bg": bottom,
        "primary_text": primary_text,
        "secondary_text": secondary_text,
        "chat_accent": chat_accent,
        "voice_accent": voice_accent,
        "panel_border": panel_border,
        "light": is_light,
    }


def _extract_dominant_color_from_image(img: Image.Image) -> str | None:
    """Extract a representative dark-card-friendly dominant hex colour from an open PIL Image."""
    rgba = None
    try:
        rgba = img.convert("RGBA").resize((64, 64), Image.Resampling.BILINEAR)
        pixels = rgba.get_flattened_data() if hasattr(rgba, 'get_flattened_data') else list(rgba.getdata())
    except Exception:
        return None
    finally:
        if rgba is not None:
            rgba.close()

    opaque = [(r, g, b) for r, g, b, a in pixels if a >= 128]
    if not opaque:
        return None

    # Quantize opaque pixels into coarse RGB buckets to find representative clusters
    buckets: dict[tuple[int, int, int], list[int]] = {}
    for r, g, b in opaque:
        key = (r >> 4, g >> 4, b >> 4)
        entry = buckets.get(key)
        if entry is None:
            buckets[key] = [r, g, b, 1]
        else:
            entry[0] += r
            entry[1] += g
            entry[2] += b
            entry[3] += 1

    best_score = -1.0
    best_hls: tuple[float, float, float] | None = None
    fallback_hls: tuple[float, float, float] | None = None
    max_count = 0

    for sum_r, sum_g, sum_b, count in buckets.values():
        avg_r = sum_r / count / 255.0
        avg_g = sum_g / count / 255.0
        avg_b = sum_b / count / 255.0
        h, l, s = colorsys.rgb_to_hls(avg_r, avg_g, avg_b)
        if count > max_count:
            max_count = count
            fallback_hls = (h, l, s)
        # Prefer colourful, non-extreme pixels over pure black/white/gray noise
        if 0.08 <= l <= 0.90:
            score = count * (0.45 + 1.35 * s)
            if score > best_score:
                best_score = score
                best_hls = (h, l, s)

    chosen = best_hls or fallback_hls
    if chosen is None:
        return None

    h, l, s = chosen
    # Clamp brightness & saturation so the derived card stays dark and highly readable
    target_l = max(0.16, min(0.24, l * 0.65 + 0.07))
    target_s = max(0.38, min(0.68, s if s > 0.12 else 0.42))
    rr, gg, bb = colorsys.hls_to_rgb(h, target_l, target_s)
    return f"#{int(round(rr * 255)):02x}{int(round(gg * 255)):02x}{int(round(bb * 255)):02x}"


def _extract_dominant_color(img_bytes: bytes | None) -> str | None:
    """Extract a representative dark-card-friendly dominant hex colour, ignoring transparent pixels."""
    if not img_bytes:
        return None
    buf = io.BytesIO(img_bytes)
    try:
        with Image.open(buf) as img:
            return _extract_dominant_color_from_image(img)
    except Exception:
        return None
    finally:
        buf.close()


def _resolve_palette(
    prefs: dict,
    active_bg_bytes: bytes | None = None,
    avatar_bytes: bytes | None = None,
    precomputed_bg_color: str | None = None,
    precomputed_avatar_color: str | None = None,
) -> dict:
    """Resolve card colour palette using priority: manual -> active bg -> avatar -> deep purple."""
    theme_name = prefs.get("theme", "auto")
    bg_override = _normalize_hex(prefs.get("bg_color"))
    accent_override = _normalize_hex(prefs.get("accent_color"))

    # 1. Manually selected custom card colour or explicit preset theme
    if bg_override:
        return _derive_palette_from_bg(bg_override, custom_accent=accent_override)

    if theme_name in THEMES:
        base = copy.deepcopy(THEMES[theme_name])
        if accent_override:
            base["chat_accent"] = accent_override
            base["panel_border"] = accent_override
            base["secondary_text"] = accent_override
        base["light"] = _is_light_color(base["bg"])
        return base

    # 2. Precomputed / extracted colour from active background image
    extracted = _normalize_hex(precomputed_bg_color) or _extract_dominant_color(active_bg_bytes)
    # 3. Precomputed / extracted colour from user's avatar
    if not extracted:
        extracted = _normalize_hex(precomputed_avatar_color) or _extract_dominant_color(avatar_bytes)
    # 4. Fallback to default Deep Purple
    if extracted:
        return _derive_palette_from_bg(extracted, custom_accent=accent_override)

    base = copy.deepcopy(THEMES["deep_purple"])
    if accent_override:
        base["chat_accent"] = accent_override
        base["panel_border"] = accent_override
        base["secondary_text"] = accent_override
    base["light"] = False
    return base


def _find_font_path(weight: str = "regular") -> str | None:
    """Resolve rounded geometric sans-serif fonts (Poppins / Nunito Sans / Geist / DejaVu / Segoe)."""
    base_dir = Path(__file__).resolve().parent.parent
    fonts_dir = base_dir / "assets" / "fonts"

    if weight == "bold":
        bundled = [
            "Poppins-Bold.ttf",
            "NunitoSans-Bold.ttf",
            "Geist-Bold.ttf",
            "Inter-Bold.ttf",
            "DejaVuSans-Bold.ttf",
        ]
        system = [
            "/usr/share/fonts/truetype/poppins/Poppins-Bold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            r"C:\Windows\Fonts\segoeuib.ttf",
            r"C:\Windows\Fonts\arialbd.ttf",
        ]
    elif weight == "semibold":
        bundled = [
            "Poppins-SemiBold.ttf",
            "NunitoSans-SemiBold.ttf",
            "Geist-SemiBold.ttf",
            "Poppins-Medium.ttf",
            "Inter-SemiBold.ttf",
            "Inter-Bold.ttf",
            "DejaVuSans-Bold.ttf",
        ]
        system = [
            "/usr/share/fonts/truetype/poppins/Poppins-SemiBold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-SemiBold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Medium.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            r"C:\Windows\Fonts\seguisb.ttf",
            r"C:\Windows\Fonts\segoeuib.ttf",
            r"C:\Windows\Fonts\arialbd.ttf",
        ]
    else:
        bundled = [
            "Poppins-Regular.ttf",
            "NunitoSans-Regular.ttf",
            "Geist-Regular.ttf",
            "Inter-Regular.ttf",
            "DejaVuSans.ttf",
        ]
        system = [
            "/usr/share/fonts/truetype/poppins/Poppins-Regular.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            r"C:\Windows\Fonts\segoeui.ttf",
            r"C:\Windows\Fonts\arial.ttf",
        ]

    for fname in bundled:
        p = str(fonts_dir / fname)
        if os.path.exists(p):
            return p
    for p in system:
        if os.path.exists(p):
            return p
    return None


_font_cache: dict[tuple[int, str], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


def _load_font(size: int, weight: str = "regular") -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    key = (size, weight)
    if key in _font_cache:
        return _font_cache[key]
    path = _find_font_path(weight=weight)
    if path:
        try:
            f = ImageFont.truetype(path, size=size)
            _font_cache[key] = f
            return f
        except Exception:
            pass
    try:
        f = ImageFont.load_default(size=size)
    except TypeError:
        f = ImageFont.load_default()
    _font_cache[key] = f
    return f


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
        0x3000 <= cp <= 0x30FF
        or 0x3400 <= cp <= 0x4DBF
        or 0x4E00 <= cp <= 0x9FFF
        or 0xAC00 <= cp <= 0xD7AF
        or 0xFF00 <= cp <= 0xFFEF
    ):
        return "cjk"
    if 0x0600 <= cp <= 0x06FF or 0x0750 <= cp <= 0x077F or 0xFB50 <= cp <= 0xFEFC:
        return "arabic"
    if cp >= 0x2000 and not ch.isspace():
        return "symbols"
    return None


def _normalize_display_text(text: str) -> str:
    """Convert fancy styled Unicode letters (e.g. 𝓐𝓵𝓲𝓬𝓮) to clean text while preserving real scripts."""
    normalized = unicodedata.normalize("NFKC", text)
    return normalized if normalized.strip() else text


def _build_char_runs(text: str, primary_font, size: int):
    items = []
    for ch in text:
        script = _script_for_char(ch)
        fb = _get_fallback_font(script, size) if script else None
        items.append((ch, fb or primary_font))
    return items


def _font_runs(items):
    run = []
    active = None
    for ch, font in items:
        if run and active is not font:
            yield "".join(run), active
            run = []
        active = font
        run.append(ch)
    if run:
        yield "".join(run), active


def _measure_runs(draw: ImageDraw.ImageDraw, items) -> float:
    return sum(draw.textlength(text, font=font) for text, font in _font_runs(items))


def _draw_centered_text_auto(
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    text: str,
    base_size: int,
    min_size: int,
    weight: str,
    fill: tuple[int, int, int, int],
    max_width: int,
) -> None:
    """Draw horizontally and vertically centered text, auto-shrinking font size for long names."""
    clean = _normalize_display_text(text)
    size = base_size
    while size > min_size:
        primary = _load_font(size, weight=weight)
        items = _build_char_runs(clean, primary, size)
        if _measure_runs(draw, items) <= max_width:
            break
        size -= 2 * SS

    primary = _load_font(size, weight=weight)
    items = _build_char_runs(clean, primary, size)
    total_w = _measure_runs(draw, items)

    if total_w > max_width:
        ellipsis = "..."
        ell_w = draw.textlength(ellipsis, font=primary)
        while items and _measure_runs(draw, items) + ell_w > max_width:
            items.pop()
        items.extend((c, primary) for c in ellipsis)
        total_w = _measure_runs(draw, items)

    bbox = draw.textbbox((0, 0), "Ag", font=primary)
    text_h = bbox[3] - bbox[1]
    x = int(round(cx - total_w / 2))
    y = int(round(cy - text_h / 2 - bbox[1]))

    for segment, font in _font_runs(items):
        draw.text((x, y), segment, font=font, fill=fill)
        x += int(round(draw.textlength(segment, font=font)))


# ==============================================================================
# VECTOR OUTLINE ICONS (DRAWN AT 2x SUPERSAMPLED RESOLUTION)
# ==============================================================================

def _draw_cake_icon(draw: ImageDraw.ImageDraw, x: int, y: int, size: int, color: tuple[int, int, int, int]) -> None:
    """Clean rounded outline birthday cake icon with candles."""
    sw = max(2, int(round(size * 0.08)))
    # Base cake body
    bx0, by0 = x + int(size * 0.14), y + int(size * 0.46)
    bx1, by1 = x + int(size * 0.86), y + int(size * 0.88)
    draw.rounded_rectangle((bx0, by0, bx1, by1), radius=max(2, int(size * 0.10)), outline=color, width=sw)
    # Wavy frosting line across middle
    mid_y = y + int(size * 0.64)
    pts = [
        (bx0 + sw // 2, mid_y),
        (x + int(size * 0.30), mid_y + int(size * 0.06)),
        (x + int(size * 0.50), mid_y - int(size * 0.04)),
        (x + int(size * 0.70), mid_y + int(size * 0.06)),
        (bx1 - sw // 2, mid_y),
    ]
    draw.line(pts, fill=color, width=sw, joint="curve")
    # Candles (left, center, right)
    for cx_frac in (0.34, 0.50, 0.66):
        cx = x + int(size * cx_frac)
        draw.line([(cx, by0), (cx, y + int(size * 0.28))], fill=color, width=sw)
        fr = max(2, int(size * 0.06))
        draw.ellipse((cx - fr, y + int(size * 0.12), cx + fr, y + int(size * 0.12) + fr * 2), outline=color, width=max(1, sw - 1))


def _draw_chat_icon(draw: ImageDraw.ImageDraw, x: int, y: int, size: int, color: tuple[int, int, int, int]) -> None:
    """Clean rounded outline speech bubble icon containing three dots."""
    sw = max(2, int(round(size * 0.085)))
    bx0, by0 = x + int(size * 0.08), y + int(size * 0.14)
    bx1, by1 = x + int(size * 0.92), y + int(size * 0.76)
    rad = int(size * 0.22)
    draw.rounded_rectangle((bx0, by0, bx1, by1), radius=rad, outline=color, width=sw)
    # Bubble tail
    tail = [
        (x + int(size * 0.28), by1 - 1),
        (x + int(size * 0.22), y + int(size * 0.92)),
        (x + int(size * 0.44), by1 - 1),
    ]
    draw.polygon(tail, outline=color, width=sw)
    # Mask seam where tail meets bubble body
    draw.line([(x + int(size * 0.29), by1 - 1), (x + int(size * 0.43), by1 - 1)], fill=(0, 0, 0, 0), width=sw + 2)
    # Three dots inside bubble
    dy = (by0 + by1) // 2
    dr = max(2, int(size * 0.055))
    for dx_frac in (0.34, 0.50, 0.66):
        dx = x + int(size * dx_frac)
        draw.ellipse((dx - dr, dy - dr, dx + dr, dy + dr), fill=color)


def _draw_mic_icon(draw: ImageDraw.ImageDraw, x: int, y: int, size: int, color: tuple[int, int, int, int]) -> None:
    """Clean rounded outline microphone icon."""
    sw = max(2, int(round(size * 0.085)))
    cx = x + size // 2
    # Mic capsule
    cw = int(size * 0.34)
    draw.rounded_rectangle(
        (cx - cw // 2, y + int(size * 0.08), cx + cw // 2, y + int(size * 0.58)),
        radius=cw // 2,
        outline=color,
        width=sw,
    )
    # U-shaped cradle arc
    ar = int(size * 0.28)
    ay = y + int(size * 0.44)
    draw.arc((cx - ar, ay - ar + int(size * 0.04), cx + ar, ay + ar), start=0, end=180, fill=color, width=sw)
    # Stem & base
    stem_top = ay + ar - 1
    stem_bot = y + int(size * 0.88)
    draw.line([(cx, stem_top), (cx, stem_bot)], fill=color, width=sw)
    bw = int(size * 0.20)
    draw.line([(cx - bw, stem_bot), (cx + bw, stem_bot)], fill=color, width=sw)


# ==============================================================================
# BOUNDED LRU + TTL ASSET CACHE, CONCURRENCY LIMITER & DISK STORAGE
# ==============================================================================

class _AssetCache:
    """Bounded in-memory LRU + TTL cache storing only compressed bytes and extracted hex colours."""

    def __init__(self, max_bytes: int, ttl_seconds: float):
        self.max_bytes = max(1, max_bytes)
        self.ttl_seconds = max(1.0, ttl_seconds)
        self._entries: OrderedDict[str, tuple[bytes, str | None, float]] = OrderedDict()
        self._total_bytes = 0

    def _purge_expired(self, now: float) -> int:
        expired = [k for k, (_, _, exp) in self._entries.items() if exp <= now]
        for k in expired:
            data, _, _ = self._entries.pop(k)
            self._total_bytes -= len(data)
        return len(expired)

    def purge_expired(self) -> int:
        return self._purge_expired(time.monotonic())

    def get(self, key: str) -> tuple[bytes, str | None] | None:
        now = time.monotonic()
        entry = self._entries.get(key)
        if entry is None:
            return None
        data, color, exp = entry
        if exp <= now:
            self._entries.pop(key, None)
            self._total_bytes -= len(data)
            return None
        self._entries.move_to_end(key)
        return data, color

    def set(self, key: str, data: bytes, dominant_color: str | None = None) -> None:
        if not data or len(data) > self.max_bytes:
            return
        now = time.monotonic()
        self._purge_expired(now)
        existing = self._entries.pop(key, None)
        if existing is not None:
            self._total_bytes -= len(existing[0])
        self._entries[key] = (data, dominant_color, now + self.ttl_seconds)
        self._total_bytes += len(data)
        while self._total_bytes > self.max_bytes and self._entries:
            _, (old_data, _, _) = self._entries.popitem(last=False)
            self._total_bytes -= len(old_data)

    def delete(self, key: str) -> None:
        existing = self._entries.pop(key, None)
        if existing is not None:
            self._total_bytes -= len(existing[0])

    def delete_prefix(self, prefix: str) -> None:
        matches = [k for k in self._entries if k.startswith(prefix)]
        for k in matches:
            self.delete(k)

    def stats(self) -> dict:
        self._purge_expired(time.monotonic())
        return {
            "items": len(self._entries),
            "bytes": self._total_bytes,
            "max_bytes": self.max_bytes,
        }


_bg_cache = _AssetCache(RANK_BG_CACHE_MAX_BYTES, RANK_CACHE_TTL_SECONDS)
_asset_cache = _AssetCache(RANK_ASSET_CACHE_MAX_BYTES, RANK_CACHE_TTL_SECONDS)
_inflight_downloads: dict[str, asyncio.Task[tuple[bytes | None, str | None]]] = {}
_image_semaphore = asyncio.Semaphore(MAX_CONCURRENT_IMAGE_OPS)
# Single dedicated worker prevents Linux glibc from creating a new malloc arena per thread pool worker
_render_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="rank-render")
_bg_in_use: dict[str, int] = {}
_bg_pending_delete: set[str] = set()


_libc = None
if sys.platform.startswith("linux"):
    try:
        _libc = ctypes.CDLL("libc.so.6")
    except OSError:
        _libc = None


def _trim_memory() -> None:
    """Reclaim freed Pillow buffers and ask glibc on Linux to return unused heap pages to the OS."""
    gc.collect()
    if _libc is not None:
        try:
            _libc.malloc_trim(0)
        except Exception:
            pass


def _run_and_trim(func, *args):
    try:
        return func(*args)
    finally:
        _trim_memory()


async def _run_image_job(func, *args):
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_render_executor, _run_and_trim, func, *args)


def purge_rank_caches() -> int:
    """Actively evict expired background and asset cache entries during idle periods."""
    removed = _bg_cache.purge_expired() + _asset_cache.purge_expired()
    if removed > 0:
        _trim_memory()
    return removed


def shutdown_render_executor() -> None:
    """Shut down the dedicated Pillow worker thread cleanly on bot exit."""
    _render_executor.shutdown(wait=False, cancel_futures=True)


def get_rank_cache_stats() -> dict:
    """Return lightweight cache usage metrics for diagnostics."""
    return {
        "backgrounds": _bg_cache.stats(),
        "assets": _asset_cache.stats(),
        "inflight_downloads": len(_inflight_downloads),
        "backgrounds_in_use": len(_bg_in_use),
        "pending_deletes": len(_bg_pending_delete),
    }


def _bg_full_path(filename: str | None) -> Path | None:
    if not isinstance(filename, str) or filename in ("", ".", "..") or Path(filename).name != filename:
        return None
    return BG_STORAGE_DIR / filename


def _write_bg_file_sync(user_id: int, data: bytes) -> tuple[str, int, str]:
    """Persist processed background JPEG atomically and return (filename, size_bytes, sha256_prefix)."""
    digest = hashlib.sha256(data).hexdigest()[:16]
    filename = f"{user_id}_{digest}.jpg"
    BG_STORAGE_DIR.mkdir(parents=True, exist_ok=True)
    target = BG_STORAGE_DIR / filename
    tmp = BG_STORAGE_DIR / f".{filename}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
    return filename, len(data), digest


def _read_bg_file_sync(filename: str) -> bytes | None:
    path = _bg_full_path(filename)
    if path is None or not path.is_file():
        return None
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def _delete_bg_file_safe(filename: str | None) -> None:
    path = _bg_full_path(filename)
    if path is None:
        return
    if _bg_in_use.get(filename, 0) > 0:
        _bg_pending_delete.add(filename)
        return
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass
    finally:
        _bg_pending_delete.discard(filename)


def _acquire_bg_ref(filename: str | None) -> None:
    if filename:
        _bg_in_use[filename] = _bg_in_use.get(filename, 0) + 1


def _release_bg_ref(filename: str | None) -> None:
    if not filename:
        return
    remaining = _bg_in_use.get(filename, 0) - 1
    if remaining <= 0:
        _bg_in_use.pop(filename, None)
        if filename in _bg_pending_delete:
            _delete_bg_file_safe(filename)
    else:
        _bg_in_use[filename] = remaining


async def _fetch_asset_cached(
    asset,
    cache_key: str,
    *,
    size: int | None = None,
    format_name: str | None = None,
    extract_color: bool = False,
) -> tuple[bytes | None, str | None]:
    """Fetch a Discord asset once with bounded LRU+TTL caching and in-flight deduplication."""
    if asset is None:
        return None, None

    cached = _asset_cache.get(cache_key)
    if cached is not None:
        data, color = cached
        if extract_color and color is None:
            async with _image_semaphore:
                color = await _run_image_job(_extract_dominant_color, data)
            _asset_cache.set(cache_key, data, color)
        return data, color

    existing_task = _inflight_downloads.get(cache_key)
    if existing_task is not None:
        return await asyncio.shield(existing_task)

    async def _download() -> tuple[bytes | None, str | None]:
        data: bytes | None = None
        color: str | None = None
        try:
            target = asset
            if size is not None and format_name is not None:
                try:
                    target = asset.replace(size=size, format=format_name)
                except Exception:
                    target = asset
            elif format_name is not None:
                try:
                    target = asset.with_format(format_name)
                except Exception:
                    target = asset
            try:
                data = await target.read()
            except Exception:
                if target is not asset:
                    data = await asset.read()
                else:
                    return None, None
            if extract_color and data:
                async with _image_semaphore:
                    color = await _run_image_job(_extract_dominant_color, data)
            if data:
                _asset_cache.set(cache_key, data, color)
            return data, color
        except Exception:
            return None, None
        finally:
            _inflight_downloads.pop(cache_key, None)

    task = asyncio.create_task(_download())
    _inflight_downloads[cache_key] = task
    return await asyncio.shield(task)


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
    # Exclude legacy binary bg_jpeg so customization panels never load raw images into RAM
    doc = await db[COLLECTION_NAME].find_one(
        {"_id": _card_doc_id(user_id)},
        projection={"bg_jpeg": 0},
    )
    if doc:
        for key in DEFAULT_CARD_PREFS:
            if key in doc:
                prefs[key] = _normalize_hex(doc[key]) if key.endswith("_color") else doc[key]
        if not isinstance(prefs["theme"], str) or prefs["theme"] not in _THEME_LABELS:
            prefs["theme"] = "auto"
        # Existing users without a saved blend mode keep Overlay to preserve prior appearance
        if doc.get("bg_blend_mode") not in BG_BLEND_MODES:
            prefs["bg_blend_mode"] = "overlay"
    return prefs


async def save_card_prefs(
    user_id: int,
    theme: str | None = None,
    bg_blend_mode: str | None = None,
    accent_color: str | None = None,
    bg_color: str | None = None,
    panel_icon_color: str | None = None,
    panel_text_color: str | None = None,
    panel_numbers_color: str | None = None,
    panel_bar_color: str | None = None,
    panel_track_color: str | None = None,
    panel_fill_color: str | None = None,
    panel_border_color: str | None = None,
    bar_style: str | None = None,
    show_messages: bool | None = None,
    show_voice: bool | None = None,
    show_joined: bool | None = None,
    show_birthday: bool | None = None,
    show_avatar_decoration: bool | None = None,
    rank_pill_color: str | None = None,
) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."

    prefs = {}
    for key, val, label in (
        ("accent_color", accent_color, "#bf8af5"),
        ("bg_color", bg_color, "#351747"),
        ("panel_icon_color", panel_icon_color, "#ffffff"),
        ("panel_text_color", panel_text_color, "#ffffff"),
        ("panel_numbers_color", panel_numbers_color, "#ffffff"),
        ("panel_bar_color", panel_bar_color, "#ffffff"),
        ("panel_track_color", panel_track_color, "#ffffff29"),
        ("panel_fill_color", panel_fill_color, "#00000024"),
        ("panel_border_color", panel_border_color, "#ffffff5a"),
        ("rank_pill_color", rank_pill_color, "#bf8af59b"),
    ):
        # An empty modal field clears the override. Omitted arguments preserve it.
        if val == "":
            prefs[key] = None
        elif val is not None:
            norm = _normalize_hex(val)
            if not norm:
                return False, f"Invalid `{key}`. Use a 6- or 8-digit hex code like `{label[:7]}` or `{label[:7]}80`."
            prefs[key] = norm

    if theme is not None:
        if theme not in _THEME_LABELS:
            return False, "Unknown rank card theme."
        prefs["theme"] = theme
        if theme != "custom":
            for key in _CARD_COLOR_KEYS:
                prefs.setdefault(key, None)

    if bg_blend_mode is not None:
        mode = bg_blend_mode.strip().lower()
        if mode not in BG_BLEND_MODES:
            return False, "Invalid background blend mode. Choose `overlay` or `fade`."
        prefs["bg_blend_mode"] = mode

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
    if show_avatar_decoration is not None:
        prefs["show_avatar_decoration"] = show_avatar_decoration

    update = {"$set": {"type": "card", "user_id": user_id, **prefs}}
    if "bg_blend_mode" not in prefs:
        update["$setOnInsert"] = {"bg_blend_mode": DEFAULT_CARD_PREFS["bg_blend_mode"]}
    await db[COLLECTION_NAME].update_one(
        {"_id": _card_doc_id(user_id)},
        update,
        upsert=True,
    )
    return True, "Updated your rank card settings! Run `/rank` to preview."


def _compress_background_sync(raw_bytes: bytes) -> tuple[bytes, str | None]:
    """Compress uploaded background to JPEG and extract dominant colour in a single decode pass."""
    src_buf = io.BytesIO(raw_bytes)
    out = io.BytesIO()
    rgb = None
    fitted = None
    try:
        with Image.open(src_buf) as img:
            transposed = ImageOps.exif_transpose(img)
            try:
                rgb = transposed.convert("RGB")
            finally:
                if transposed is not img:
                    transposed.close()
        fitted = ImageOps.fit(rgb, (BODY_W, BODY_H), method=Image.Resampling.LANCZOS)
        dominant_color = _extract_dominant_color_from_image(fitted)
        fitted.save(out, format="JPEG", quality=85, optimize=True)
        return out.getvalue(), dominant_color
    finally:
        if fitted is not None:
            fitted.close()
        if rgb is not None:
            rgb.close()
        out.close()
        src_buf.close()


# A bounded set of locks serializes competing background writes without retaining users.
_background_locks = tuple(asyncio.Lock() for _ in range(64))


def _background_lock(user_id: int) -> asyncio.Lock:
    return _background_locks[(user_id ^ (user_id >> 22)) % len(_background_locks)]


async def save_card_background(user_id: int, attachment: discord.Attachment | None) -> tuple[bool, str]:
    async with _background_lock(user_id):
        return await _save_card_background(user_id, attachment)


async def _save_card_background(user_id: int, attachment: discord.Attachment | None) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."

    old_bg_file = (await get_card_prefs(user_id)).get("bg_file")
    prefs = {}

    if attachment is None:
        prefs["bg_file"] = None
        prefs["bg_size"] = None
        prefs["bg_hash"] = None
        prefs["bg_dominant_color"] = None
        await db[COLLECTION_NAME].update_one(
            {"_id": _card_doc_id(user_id)},
            {
                "$set": {"type": "card", "user_id": user_id, **prefs},
                "$setOnInsert": {"bg_blend_mode": DEFAULT_CARD_PREFS["bg_blend_mode"]},
                "$unset": {"bg_jpeg": ""},
            },
            upsert=True,
        )
        _bg_cache.delete_prefix(f"{user_id}:")
        await asyncio.to_thread(_delete_bg_file_safe, old_bg_file)
        return True, "Removed your custom rank card background."

    if attachment.size > MAX_BG_UPLOAD_BYTES:
        return False, "Image is too large. Please upload an image under **5 MB**."

    ctype = (attachment.content_type or "").lower()
    fname = attachment.filename.lower()
    if not (ctype.startswith("image/") or fname.endswith((".png", ".apng", ".jpg", ".jpeg", ".webp"))):
        return False, "Please upload a valid PNG, JPG, or WebP image."

    raw: bytes | None = None
    compressed: bytes | None = None
    new_bg_file: str | None = None
    dominant_color: str | None = None
    kb = 0.0
    db_saved = False
    try:
        raw = await attachment.read()
        if len(raw) > MAX_BG_UPLOAD_BYTES:
            return False, "Image is too large. Please upload an image under **5 MB**."
        async with _image_semaphore:
            compressed, dominant_color = await _run_image_job(_compress_background_sync, raw)
        raw = None  # Release original upload buffer immediately before writing to disk
        new_bg_file, bg_size, bg_hash = await asyncio.to_thread(_write_bg_file_sync, user_id, compressed)
        kb = bg_size / 1024

        prefs["bg_file"] = new_bg_file
        prefs["bg_size"] = bg_size
        prefs["bg_hash"] = bg_hash
        prefs["bg_dominant_color"] = dominant_color
        await db[COLLECTION_NAME].update_one(
            {"_id": _card_doc_id(user_id)},
            {
                "$set": {"type": "card", "user_id": user_id, **prefs},
                "$setOnInsert": {"bg_blend_mode": DEFAULT_CARD_PREFS["bg_blend_mode"]},
                "$unset": {"bg_jpeg": ""},
            },
            upsert=True,
        )
        db_saved = True
        _bg_cache.delete_prefix(f"{user_id}:")
        _bg_pending_delete.discard(new_bg_file)
        _bg_cache.set(f"{user_id}:{new_bg_file}", compressed, dominant_color)
        if old_bg_file and old_bg_file != new_bg_file:
            await asyncio.to_thread(_delete_bg_file_safe, old_bg_file)
        return True, f"Saved your custom rank card background (optimized to **{kb:.1f} KB**)! Run `/rank` to preview."
    except Exception as e:
        if not db_saved and new_bg_file and new_bg_file != old_bg_file:
            await asyncio.to_thread(_delete_bg_file_safe, new_bg_file)
        _log.warning("Rank background upload failed (%s)", type(e).__name__)
        return False, "Could not save that background. Check the image and try again."
    finally:
        raw = None
        compressed = None


async def reset_card_prefs(user_id: int) -> tuple[bool, str]:
    async with _background_lock(user_id):
        return await _reset_card_prefs(user_id)


async def _reset_card_prefs(user_id: int) -> tuple[bool, str]:
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."
    doc = await db[COLLECTION_NAME].find_one(
        {"_id": _card_doc_id(user_id)},
        projection={"bg_file": 1},
    )
    old_bg_file = doc.get("bg_file") if doc else None
    await db[COLLECTION_NAME].delete_one({"_id": _card_doc_id(user_id)})
    _bg_cache.delete_prefix(f"{user_id}:")
    await asyncio.to_thread(_delete_bg_file_safe, old_bg_file)
    return True, "Reset your rank card back to the default **Auto** theme."


# ==============================================================================
# CARD BODY MASK (WITH CONCAVE CIRCULAR AVATAR CUTOUT & ROUNDED SHOULDERS)
# ==============================================================================

def _build_card_body_mask(w: int, h: int, s: int) -> Image.Image:
    """Build anti-aliased alpha mask of the rounded card body with a smoothly filleted avatar cutout."""
    mask = Image.new("L", (w, h), 0)
    mdraw = ImageDraw.Draw(mask)
    mdraw.rounded_rectangle(
        (BODY_X0 * s, BODY_Y0 * s, BODY_X1 * s, BODY_Y1 * s),
        radius=BODY_RADIUS * s,
        fill=255,
    )

    cx = AVATAR_CX * s
    cy = AVATAR_CY * s
    rc = CUTOUT_R * s
    rf = SHOULDER_R * s
    y_top = BODY_Y0 * s

    # Main circular cutout around the floating avatar
    mdraw.ellipse((cx - rc, cy - rc, cx + rc, cy + rc), fill=0)

    # Smooth tangent fillet shoulders where the circular cutout meets the flat top edge
    dy = (y_top + rf) - cy
    dist = rc + rf
    if abs(dy) < dist:
        fx = math.sqrt(dist * dist - dy * dy)
        for sign in (-1, 1):
            fcx = cx + sign * fx
            fcy = y_top + rf
            # Intersection point on the main cutout circle
            ang = math.atan2(fcy - cy, fcx - cx)
            tx = cx + rc * math.cos(ang)
            ty = cy + rc * math.sin(ang)

            # Punch out the small corner wedge between the top edge and the main circle
            wedge = [
                (cx + sign * (rc * 0.6), y_top - 2),
                (fcx, y_top - 2),
                (fcx, fcy),
                (tx, ty),
            ]
            mdraw.polygon(wedge, fill=0)
            # Add back the smooth rounded shoulder arc circle tangent to both top edge and cutout
            mdraw.ellipse((fcx - rf, fcy - rf, fcx + rf, fcy + rf), fill=255)

    return mask


def _interpolate_gradient_alpha(t: float) -> float:
    t = max(0.0, min(1.0, t))
    for i in range(len(BG_GRADIENT_STOPS) - 1):
        t0, a0 = BG_GRADIENT_STOPS[i]
        t1, a1 = BG_GRADIENT_STOPS[i + 1]
        if t0 <= t <= t1:
            local = (t - t0) / max(1e-6, t1 - t0)
            return a0 + (a1 - a0) * local
    return 1.0


def _interpolate_fade_alpha(t: float) -> float:
    """Smoothstep interpolation across BG_FADE_STOPS for progressive background image fade."""
    t = max(0.0, min(1.0, t))
    for i in range(len(BG_FADE_STOPS) - 1):
        t0, a0 = BG_FADE_STOPS[i]
        t1, a1 = BG_FADE_STOPS[i + 1]
        if t0 <= t <= t1:
            local = (t - t0) / max(1e-6, t1 - t0)
            smooth = local * local * (3.0 - 2.0 * local)
            return a0 + (a1 - a0) * smooth
    return 0.0


def _build_fade_mask(width: int, height: int) -> Image.Image:
    """Build a vertical progressive alpha mask for Fade Mode background images."""
    strip_1d = Image.new("L", (1, height))
    try:
        px = strip_1d.load()
        denom = max(1, height - 1)
        for y in range(height):
            px[0, y] = int(round(_interpolate_fade_alpha(y / denom) * 255))
        return strip_1d.resize((width, height), Image.Resampling.NEAREST)
    finally:
        strip_1d.close()


def _composite_vertical_gradient_inplace(
    surface: Image.Image,
    top_rgb: tuple[int, int, int],
    bot_rgb: tuple[int, int, int],
    has_bg_image: bool,
    alpha_scale: float = 1.0,
) -> None:
    """Composite vertical gradient in small horizontal strips to avoid a full-canvas allocation."""
    scale = max(0.0, min(1.0, alpha_scale))
    if scale <= 0.0:
        return
    width, height = surface.size
    strip_h = 128
    for y0 in range(0, height, strip_h):
        bh = min(strip_h, height - y0)
        grad_1d = Image.new("RGBA", (1, bh))
        strip = None
        try:
            px = grad_1d.load()
            for dy in range(bh):
                y = y0 + dy
                t = y / max(1, height - 1)
                ct = max(0.0, min(1.0, (t - 0.35) / 0.65)) if has_bg_image else t
                r = int(round(top_rgb[0] + (bot_rgb[0] - top_rgb[0]) * ct))
                g = int(round(top_rgb[1] + (bot_rgb[1] - top_rgb[1]) * ct))
                b = int(round(top_rgb[2] + (bot_rgb[2] - top_rgb[2]) * ct))
                base_a = _interpolate_gradient_alpha(t) * 255 if has_bg_image else 255.0
                a = int(round(base_a * scale))
                px[0, dy] = (r, g, b, a)
            strip = grad_1d.resize((width, bh), Image.Resampling.NEAREST)
            surface.alpha_composite(strip, (0, y0))
        finally:
            if strip is not None:
                strip.close()
            grad_1d.close()


def _apply_fine_grain_inplace(surface: Image.Image, opacity: float = 0.04) -> None:
    """Apply subtle fine-grained matte noise while strictly preserving surface alpha."""
    if opacity <= 0.0:
        return
    w, h = surface.size
    tile_sz = 512
    noise_raw = None
    noise_l = None
    alpha_mask = None
    orig_alpha = None
    try:
        orig_alpha = surface.getchannel("A")
        if orig_alpha.getbbox() is None:
            return
        noise_raw = Image.effect_noise((tile_sz, tile_sz), 48)
        noise_l = noise_raw.convert("L")
        alpha_mask = Image.new("L", (tile_sz, tile_sz), int(round(255 * opacity)))
        for y in range(0, h, tile_sz):
            y2 = min(h, y + tile_sz)
            th = y2 - y
            for x in range(0, w, tile_sz):
                x2 = min(w, x + tile_sz)
                tw = x2 - x
                surf_a_crop = orig_alpha.crop((x, y, x2, y2))
                noise_crop = None
                base_a_crop = None
                scaled_a = None
                tile = None
                try:
                    if surf_a_crop.getbbox() is None:
                        continue
                    noise_crop = noise_l if (tw == tile_sz and th == tile_sz) else noise_l.crop((0, 0, tw, th))
                    base_a_crop = alpha_mask if (tw == tile_sz and th == tile_sz) else alpha_mask.crop((0, 0, tw, th))
                    scaled_a = ImageChops.multiply(base_a_crop, surf_a_crop)
                    tile = Image.merge("RGBA", (noise_crop, noise_crop, noise_crop, scaled_a))
                    surface.alpha_composite(tile, (x, y))
                finally:
                    if tile is not None:
                        tile.close()
                    if scaled_a is not None:
                        scaled_a.close()
                    if base_a_crop is not None and base_a_crop is not alpha_mask:
                        base_a_crop.close()
                    if noise_crop is not None and noise_crop is not noise_l:
                        noise_crop.close()
                    surf_a_crop.close()
        # Restore exact original alpha so grain never increases opacity of translucent pixels
        surface.putalpha(orig_alpha)
    finally:
        for img in (orig_alpha, alpha_mask, noise_l, noise_raw):
            if img is not None:
                img.close()


def _to_rgba(color: tuple[int, int, int] | tuple[int, int, int, int], default_alpha: int = 255) -> tuple[int, int, int, int]:
    return color if len(color) == 4 else (color[0], color[1], color[2], default_alpha)


def _draw_pill_bar(
    canvas: Image.Image,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    pct: float,
    track_rgba: tuple[int, int, int, int],
    fill_rgb: tuple[int, int, int] | tuple[int, int, int, int],
) -> None:
    """Draw a flat, fully rounded pill-shaped progress bar with zero clutter."""
    w = max(1, x1 - x0)
    h = max(1, y1 - y0)
    rad = h // 2
    fill_rgba = _to_rgba(fill_rgb, 255)

    track = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    try:
        tdraw = ImageDraw.Draw(track)
        tdraw.rounded_rectangle((0, 0, w, h), radius=rad, fill=track_rgba)

        clamped = max(0.0, min(1.0, pct / 100.0))
        fill_w = int(round(w * clamped))
        if fill_w > 0 and fill_rgba[3] > 0:
            fill_w = max(min(w, h), fill_w)
            if fill_rgba[3] >= 255:
                tdraw.rounded_rectangle((0, 0, fill_w, h), radius=rad, fill=fill_rgba)
            else:
                fill_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
                try:
                    ImageDraw.Draw(fill_layer).rounded_rectangle((0, 0, fill_w, h), radius=rad, fill=fill_rgba)
                    track.alpha_composite(fill_layer)
                finally:
                    fill_layer.close()

        canvas.alpha_composite(track, (x0, y0))
    finally:
        track.close()


_RANK_PILL_TOP3: dict[int, tuple[tuple[int, int, int, int], tuple[int, int, int, int]]] = {
    1: ((232, 184, 78, 255), (33, 26, 10, 255)),   # #1 Champagne Gold (#E8B84E / #211A0A)
    2: ((190, 200, 214, 255), (25, 29, 36, 255)),  # #2 Platinum Silver (#BEC8D6 / #191D24)
    3: ((216, 139, 86, 255), (40, 22, 14, 255)),   # #3 Copper Bronze (#D88B56 / #28160E)
}
_RANK_PILL_UNRANKED_BG = (96, 104, 120, 155)
_RANK_PILL_UNRANKED_FG = (228, 232, 240, 255)


def _rank_pill_colors(
    rank: int | None,
    accent_rgb: tuple[int, int, int],
    pill_rgba: tuple[int, int, int, int] | None = None,
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
    """Return matte (bg_rgba, text_rgba) for a Rank pill, independent of card background alpha."""
    if rank is None or rank <= 0:
        return _RANK_PILL_UNRANKED_BG, _RANK_PILL_UNRANKED_FG
    if rank in _RANK_PILL_TOP3:
        return _RANK_PILL_TOP3[rank]
    bg = pill_rgba if pill_rgba is not None else (*accent_rgb, 155)
    ar, ag, ab = bg[:3]
    lum = 0.299 * ar + 0.587 * ag + 0.114 * ab
    fg = (20, 24, 32, 255) if lum >= 170 else (255, 255, 255, 255)
    return bg, fg


def _draw_rank_pill(
    target: Image.Image,
    heading_end_x: int,
    level_start_x: int,
    cy: int,
    s: int,
    rank: int | None,
    accent_rgb: tuple[int, int, int],
    pill_rgba: tuple[int, int, int, int] | None = None,
) -> None:
    """Draw a compact matte rounded Rank pill beside the panel heading without overlapping the level number."""
    label = f"#{rank:,}" if (rank is not None and rank > 0) else "Unranked"
    bg_rgba, fg_rgba = _rank_pill_colors(rank, accent_rgb, pill_rgba)

    probe = ImageDraw.Draw(target)
    gap_left = int(round(14 * s))
    gap_right = int(round(14 * s))
    avail_w = level_start_x - heading_end_x - gap_left - gap_right

    if avail_w < int(round(44 * s)):
        gap_left = int(round(8 * s))
        gap_right = int(round(8 * s))
        avail_w = level_start_x - heading_end_x - gap_left - gap_right
    if avail_w < 12 * s:
        return

    # 70-75% of 30px panel heading -> default 22px (73.3%), semibold (weight 600), adaptive down to 13px
    chosen_font = _load_font(22 * s, weight="semibold")
    chosen_pad_x = int(round(12 * s))
    chosen_h = int(round(34 * s))
    chosen_tw = probe.textlength(label, font=chosen_font)

    if chosen_tw + chosen_pad_x * 2 > avail_w:
        fitted = False
        for pt in (22, 21, 20, 19, 18, 17, 16, 15, 14, 13):
            f_try = _load_font(pt * s, weight="semibold")
            tw_try = probe.textlength(label, font=f_try)
            h_try = max(int(round(24 * s)), int(round(pt * 1.55 * s)))
            for px in (12, 10, 8, 6):
                pad_try = int(round(px * s))
                if tw_try + pad_try * 2 <= avail_w:
                    chosen_font = f_try
                    chosen_pad_x = pad_try
                    chosen_h = h_try
                    chosen_tw = tw_try
                    fitted = True
                    break
            if fitted:
                break
        if not fitted:
            chosen_font = _load_font(13 * s, weight="semibold")
            chosen_pad_x = int(round(6 * s))
            chosen_h = int(round(24 * s))
            chosen_tw = probe.textlength(label, font=chosen_font)

    pill_w = min(avail_w, max(int(round(chosen_tw + chosen_pad_x * 2)), chosen_h))
    pill_h = chosen_h
    pill_r = min(pill_w, pill_h) // 2

    x0 = heading_end_x + gap_left
    max_x0 = level_start_x - gap_right - pill_w
    if x0 > max_x0:
        x0 = max(heading_end_x + int(round(6 * s)), max_x0)
    y0 = int(round(cy - pill_h / 2))

    # Measure text bounding box using actual glyphs + standard cap/descender reference for crisp centering
    tbb = probe.textbbox((0, 0), label, font=chosen_font)
    th = tbb[3] - tbb[1]
    tx = int(round((pill_w - chosen_tw) / 2))
    ty = int(round((pill_h - th) / 2 - tbb[1]))

    overlay = Image.new("RGBA", (pill_w, pill_h), (0, 0, 0, 0))
    try:
        od = ImageDraw.Draw(overlay)
        od.rounded_rectangle((0, 0, pill_w - 1, pill_h - 1), radius=pill_r, fill=bg_rgba)
        if chosen_tw <= pill_w - 2 * chosen_pad_x + 1:
            od.text((tx, ty), label, font=chosen_font, fill=fg_rgba)
        else:
            inner_w = max(1, pill_w - min(2 * chosen_pad_x, pill_w // 3))
            with Image.new("RGBA", (math.ceil(chosen_tw), pill_h)) as line:
                ImageDraw.Draw(line).text((0, ty), label, font=chosen_font, fill=fg_rgba)
                with line.resize((inner_w, pill_h), Image.Resampling.LANCZOS) as fitted_line:
                    overlay.alpha_composite(fitted_line, ((pill_w - inner_w) // 2, 0))
        target.alpha_composite(overlay, (x0, y0))
    finally:
        overlay.close()


def _draw_stat_panel(
    canvas: Image.Image,
    x0: int,
    y0: int,
    pw: int,
    ph: int,
    s: int,
    title: str,
    level: int,
    row2_label: str,
    row2_value: str,
    row3_value: str,
    pct: float,
    icon_type: str,
    accent_rgb: tuple[int, int, int] | tuple[int, int, int, int],
    border_rgb: tuple[int, int, int],
    primary_rgb: tuple[int, int, int] | tuple[int, int, int, int],
    secondary_rgb: tuple[int, int, int] | tuple[int, int, int, int],
    is_light: bool,
    bar_rgb: tuple[int, int, int] | tuple[int, int, int, int] | None = None,
    numbers_rgb: tuple[int, int, int] | tuple[int, int, int, int] | None = None,
    rank: int | None = None,
    show_rank_pill: bool = False,
    panel_fill_rgba: tuple[int, int, int, int] | None = None,
    panel_border_rgba: tuple[int, int, int, int] | None = None,
    panel_track_rgba: tuple[int, int, int, int] | None = None,
    pill_rgba: tuple[int, int, int, int] | None = None,
) -> None:
    rad = PANEL_RADIUS * s
    pad_x = PANEL_PAD_X * s
    border_w = max(2, int(round(1.75 * s)))
    sep_w = max(1, int(round(1.25 * s)))

    # Translucent panel with subtle vertical darkening gradient (or custom solid/translucent fill)
    panel = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    pmask = Image.new("L", (pw, ph), 0)
    pgrad_1d = None
    pgrad = None
    fg = None
    try:
        ImageDraw.Draw(pmask).rounded_rectangle((0, 0, pw - 1, ph - 1), radius=rad, fill=255)

        pdraw = ImageDraw.Draw(panel)
        if panel_fill_rgba is not None:
            if panel_fill_rgba[3] > 0:
                pdraw.rounded_rectangle((0, 0, pw - 1, ph - 1), radius=rad, fill=panel_fill_rgba)
        else:
            pgrad_1d = Image.new("RGBA", (1, ph))
            gpx = pgrad_1d.load()
            for yy in range(ph):
                t = yy / max(1, ph - 1)
                if is_light:
                    a = int(round(170 - 30 * t))
                    gpx[0, yy] = (255, 255, 255, a)
                else:
                    # Top: subtle lighter tint (~5% white); bottom: subtly darker (~2% black)
                    if t < 0.5:
                        a = int(round(16 * (1 - t * 2)))
                        gpx[0, yy] = (255, 255, 255, a)
                    else:
                        a = int(round(28 * ((t - 0.5) * 2)))
                        gpx[0, yy] = (0, 0, 0, a)
            pgrad = pgrad_1d.resize((pw, ph), Image.Resampling.NEAREST)
            panel.paste(pgrad, (0, 0), pmask)

        border_rgba = panel_border_rgba if panel_border_rgba is not None else (*border_rgb, 90 if not is_light else 75)
        if border_rgba[3] > 0:
            pdraw.rounded_rectangle((0, 0, pw - 1, ph - 1), radius=rad, outline=border_rgba, width=border_w)

        sep_rgba = (15, 23, 42, 42) if is_light else (255, 255, 255, 51)
        track_rgba = (
            panel_track_rgba
            if panel_track_rgba is not None
            else ((15, 23, 42, 34) if is_light else (255, 255, 255, 41))
        )

        ix0 = pad_x
        ix1 = pw - pad_x

        f_head = _load_font(30 * s, weight="bold")
        f_lvl = _load_font(36 * s, weight="bold")
        f_label = _load_font(26 * s, weight="semibold")

        numbers_rgba = _to_rgba(numbers_rgb if numbers_rgb is not None else primary_rgb, 255)
        head_rgba = _to_rgba(primary_rgb, 255)
        label_rgba = _to_rgba(secondary_rgb, 240)
        icon_rgba = _to_rgba(accent_rgb, 255)
        fill_bar_rgba = _to_rgba(bar_rgb if bar_rgb is not None else accent_rgb, 255)

        # Vertical row layout inside 305px panel
        r1_yc = int(round(56 * s))
        sep1_y = int(round(92 * s))
        r2_yc = int(round(128 * s))
        sep2_y = int(round(162 * s))
        r3_yc = int(round(198 * s))
        bar_y0 = int(round(236 * s))
        bar_y1 = bar_y0 + BAR_H * s

        # Draw foreground icons, text, and separators on a separate RGBA layer so
        # translucent custom colors alpha-composite cleanly over the panel background.
        fg = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
        fdraw = ImageDraw.Draw(fg)

        def _vy(yc: int, txt: str, font) -> int:
            bb = fdraw.textbbox((0, 0), txt, font=font)
            return int(round(yc - (bb[3] - bb[1]) / 2 - bb[1]))

        # Row 1: Icon + Heading + optional Rank pill (left) | Level Number (right)
        icon_size = 34 * s
        if icon_rgba[3] > 0:
            if icon_type == "chat":
                _draw_chat_icon(fdraw, ix0, r1_yc - icon_size // 2, icon_size, icon_rgba)
            else:
                _draw_mic_icon(fdraw, ix0, r1_yc - icon_size // 2, icon_size, icon_rgba)

        head_x = ix0 + icon_size + 14 * s
        if head_rgba[3] > 0:
            fdraw.text((head_x, _vy(r1_yc, title, f_head)), title, font=f_head, fill=head_rgba)
        lvl_str = f"{level:,}"
        lw = int(round(fdraw.textlength(lvl_str, font=f_lvl)))
        lvl_x = ix1 - lw
        fdraw.text((lvl_x, _vy(r1_yc, lvl_str, f_lvl)), lvl_str, font=f_lvl, fill=numbers_rgba)

        if show_rank_pill:
            heading_w = int(round(fdraw.textlength(title, font=f_head)))
            _draw_rank_pill(
                fg,
                heading_end_x=head_x + heading_w,
                level_start_x=lvl_x,
                cy=r1_yc,
                s=s,
                rank=rank,
                accent_rgb=fill_bar_rgba[:3],
                pill_rgba=pill_rgba,
            )

        fdraw.line([(ix0, sep1_y), (ix1, sep1_y)], fill=sep_rgba, width=sep_w)

        def draw_value_row(yc: int, label: str, value: str) -> None:
            if label_rgba[3] > 0:
                fdraw.text((ix0, _vy(yc, label, f_label)), label, font=f_label, fill=label_rgba)
            if not numbers_rgba[3]:
                return
            available = ix1 - ix0 - math.ceil(fdraw.textlength(label, font=f_label)) - 18 * s
            if available <= 0:
                return
            font = f_label
            for size in range(26, 13, -1):
                font = _load_font(size * s, weight="semibold")
                width = math.ceil(fdraw.textlength(value, font=font))
                if width <= available:
                    fdraw.text((ix1 - width, _vy(yc, value, font)), value, font=font, fill=numbers_rgba)
                    return
            # Keep the full numeric value even with an unusually wide fallback font.
            height = 40 * s
            with Image.new("RGBA", (width, height)) as line:
                ImageDraw.Draw(line).text((0, _vy(height // 2, value, font)), value, font=font, fill=numbers_rgba)
                with line.resize((available, height), Image.Resampling.LANCZOS) as fitted:
                    fg.alpha_composite(fitted, (ix1 - available, yc - height // 2))

        draw_value_row(r2_yc, row2_label, row2_value)
        fdraw.line([(ix0, sep2_y), (ix1, sep2_y)], fill=sep_rgba, width=sep_w)
        draw_value_row(r3_yc, "Experience", row3_value)

        panel.alpha_composite(fg)

        # Row 4: Flat pill progress bar (no % text)
        _draw_pill_bar(panel, ix0, bar_y0, ix1, bar_y1, pct, track_rgba, fill_bar_rgba)

        canvas.alpha_composite(panel, (x0, y0))
    finally:
        for img in (fg, pgrad, pgrad_1d, pmask, panel):
            if img is not None:
                img.close()


# ==============================================================================
# PILLOW PNG RENDERER (RUNS IN THREAD)
# ==============================================================================

def _render_card_sync(
    display_name: str,
    username: str,
    avatar_bytes: bytes | None,
    view: str,
    stats: dict,
    prefs: dict,
    active_bg_bytes: bytes | None = None,
    decoration_bytes: bytes | None = None,
    precomputed_bg_color: str | None = None,
    precomputed_avatar_color: str | None = None,
) -> bytes:
    s = SS
    cw, ch = CARD_WIDTH * s, CARD_HEIGHT * s
    bg_bytes = active_bg_bytes
    palette = _resolve_palette(
        prefs,
        active_bg_bytes=bg_bytes,
        avatar_bytes=avatar_bytes,
        precomputed_bg_color=precomputed_bg_color,
        precomputed_avatar_color=precomputed_avatar_color,
    )
    has_bg = bool(bg_bytes)
    blend_mode = prefs.get("bg_blend_mode", "overlay")
    if blend_mode not in BG_BLEND_MODES:
        blend_mode = "overlay"

    bg_top_rgb = _hex_to_rgb(palette["bg"])
    bg_alpha = _hex_to_rgba(palette["bg"])[3] if (prefs.get("theme") == "custom" and prefs.get("bg_color")) else 255
    bg_bot_rgb = _hex_to_rgb(palette["bottom_bg"])

    # Derive foreground colours independently from background alpha while preserving contrast
    is_light = False if (has_bg or bg_alpha < 128) else bool(palette.get("light", False))
    prim_rgb = (255, 255, 255) if (has_bg or bg_alpha < 128) else _hex_to_rgb(palette["primary_text"])
    sec_rgb = _hex_to_rgb(palette["secondary_text"])
    chat_rgb = _hex_to_rgb(palette["chat_accent"])
    voice_rgb = _hex_to_rgb(palette["voice_accent"])
    border_rgb = _hex_to_rgb(palette["panel_border"])
    if not is_light and not _is_light_color(palette["secondary_text"]):
        sec_rgb = (226, 232, 240)
    if not is_light and not _is_light_color(palette["panel_border"]):
        border_rgb = (226, 232, 240)

    canvas = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    try:
        # 1. Build isolated card background surface (Overlay Mode or Fade Mode)
        bx0, by0 = BODY_X0 * s, BODY_Y0 * s
        bw, bh = BODY_W * s, BODY_H * s

        card_surface = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        fitted_bg = None
        body_mask = None
        mask_crop = None
        try:
            if has_bg:
                bg_buf = io.BytesIO(bg_bytes)
                try:
                    with Image.open(bg_buf) as bg_img:
                        bg_rgba = bg_img.convert("RGBA")
                        try:
                            fitted_bg = ImageOps.fit(bg_rgba, (bw, bh), method=Image.Resampling.LANCZOS)
                        finally:
                            bg_rgba.close()
                except Exception:
                    has_bg = False
                    fitted_bg = None
                finally:
                    bg_buf.close()

            if has_bg and fitted_bg is not None and blend_mode == "fade":
                # Fade Mode: accent colour layer underneath, isolated alpha-masked background image above
                if bg_alpha > 0:
                    _composite_vertical_gradient_inplace(
                        card_surface,
                        bg_top_rgb,
                        bg_bot_rgb,
                        has_bg_image=False,
                        alpha_scale=bg_alpha / 255.0,
                    )
                fade_mask = None
                src_alpha = None
                masked_alpha = None
                try:
                    fade_mask = _build_fade_mask(bw, bh)
                    src_alpha = fitted_bg.getchannel("A")
                    masked_alpha = ImageChops.multiply(src_alpha, fade_mask)
                    fitted_bg.putalpha(masked_alpha)
                    card_surface.alpha_composite(fitted_bg, (0, 0))
                finally:
                    if masked_alpha is not None:
                        masked_alpha.close()
                    if src_alpha is not None:
                        src_alpha.close()
                    if fade_mask is not None:
                        fade_mask.close()
            elif has_bg and fitted_bg is not None:
                # Overlay Mode: preserve exact existing background + accent gradient overlay behaviour
                card_surface.paste(fitted_bg, (0, 0))
                _composite_vertical_gradient_inplace(
                    card_surface,
                    bg_top_rgb,
                    bg_bot_rgb,
                    has_bg_image=True,
                    alpha_scale=bg_alpha / 255.0,
                )
                # Subtle localized darkening behind profile text scaled by accent alpha
                scrim_alpha = int(round(105 * (bg_alpha / 255.0)))
                if scrim_alpha > 0:
                    sw, sh = max(1, bw // 4), max(1, bh // 4)
                    scrim_small = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
                    blurred_small = None
                    text_scrim = None
                    try:
                        scdraw = ImageDraw.Draw(scrim_small)
                        scdraw.ellipse(
                            (sw // 2 - 105 * s, int(round(52.5 * s)), sw // 2 + 105 * s, int(round(132.5 * s))),
                            fill=(bg_bot_rgb[0], bg_bot_rgb[1], bg_bot_rgb[2], scrim_alpha),
                        )
                        blurred_small = scrim_small.filter(ImageFilter.GaussianBlur(radius=15 * s))
                        text_scrim = blurred_small.resize((bw, bh), Image.Resampling.BILINEAR)
                        card_surface.alpha_composite(text_scrim)
                    finally:
                        if text_scrim is not None:
                            text_scrim.close()
                        if blurred_small is not None:
                            blurred_small.close()
                        scrim_small.close()
            else:
                # No background image: both modes render the accent gradient respecting its alpha
                if bg_alpha > 0:
                    _composite_vertical_gradient_inplace(
                        card_surface,
                        bg_top_rgb,
                        bg_bot_rgb,
                        has_bg_image=False,
                        alpha_scale=bg_alpha / 255.0,
                    )

            # Release fitted background image immediately before grain & masking
            if fitted_bg is not None:
                fitted_bg.close()
                fitted_bg = None

            # Alpha-preserving matte grain (never adds pixels to transparent regions or increases alpha)
            if has_bg or bg_alpha > 0:
                _apply_fine_grain_inplace(card_surface, opacity=0.04)

            # 2. Composite card surface cleanly using cropped body mask
            body_mask = _build_card_body_mask(cw, ch, s)
            mask_crop = body_mask.crop((bx0, by0, bx0 + bw, by0 + bh))
            if (has_bg and blend_mode == "overlay") or (not has_bg and bg_alpha >= 255):
                canvas.paste(card_surface, (bx0, by0), mask_crop)
            else:
                surf_alpha = card_surface.getchannel("A")
                clipped_alpha = ImageChops.multiply(surf_alpha, mask_crop)
                try:
                    card_surface.putalpha(clipped_alpha)
                    canvas.alpha_composite(card_surface, (bx0, by0))
                finally:
                    clipped_alpha.close()
                    surf_alpha.close()
        finally:
            if fitted_bg is not None:
                fitted_bg.close()
            if mask_crop is not None:
                mask_crop.close()
            if body_mask is not None:
                body_mask.close()
            card_surface.close()

        # 3. Floating circular avatar (zero border, ring, shadow, or glow; genuine alpha gap)
        av_d = AVATAR_DIAM * s
        av_x = (AVATAR_CX - AVATAR_R) * s
        av_y = (AVATAR_CY - AVATAR_R) * s
        av_mask = Image.new("L", (av_d, av_d), 0)
        try:
            ImageDraw.Draw(av_mask).ellipse((0, 0, av_d - 1, av_d - 1), fill=255)
            pasted_av = False
            if avatar_bytes:
                av_buf = io.BytesIO(avatar_bytes)
                try:
                    with Image.open(av_buf) as av_img:
                        av_rgba = av_img.convert("RGBA")
                        try:
                            av = ImageOps.fit(av_rgba, (av_d, av_d), method=Image.Resampling.LANCZOS)
                            try:
                                canvas.paste(av, (av_x, av_y), av_mask)
                                pasted_av = True
                            finally:
                                av.close()
                        finally:
                            av_rgba.close()
                except Exception:
                    pasted_av = False
                finally:
                    av_buf.close()
            if not pasted_av:
                fallback_av = Image.new("RGBA", (av_d, av_d), (*bg_top_rgb, 255))
                try:
                    canvas.paste(fallback_av, (av_x, av_y), av_mask)
                finally:
                    fallback_av.close()
        finally:
            av_mask.close()

        # 3b. Optional Avatar Decoration as a separate unclipped transparent layer above the avatar
        if decoration_bytes and prefs.get("show_avatar_decoration", True):
            deco_buf = io.BytesIO(decoration_bytes)
            try:
                with Image.open(deco_buf) as deco_img:
                    try:
                        deco_img.seek(0)  # Static first frame for animated APNG decorations
                    except EOFError:
                        pass
                    deco_size = int(round(AVATAR_DIAM * 1.2)) * s  # Discord's standard 1.2x decoration scale
                    deco_rgba = deco_img.convert("RGBA")
                    try:
                        deco = deco_rgba.resize((deco_size, deco_size), Image.Resampling.LANCZOS)
                        try:
                            dx = AVATAR_CX * s - deco_size // 2
                            dy = AVATAR_CY * s - deco_size // 2
                            canvas.alpha_composite(deco, (dx, dy))
                        finally:
                            deco.close()
                    finally:
                        deco_rgba.close()
            except Exception:
                pass
            finally:
                deco_buf.close()

        # Resolve custom icon/text/numbers/XP bar/track/panel overrides for the Custom Colors theme;
        # all predefined/auto themes keep their exact original color scheme.
        panel_fill_rgba = None
        panel_border_rgba = None
        panel_track_rgba = None
        pill_rgba = None
        if prefs.get("theme") == "custom":
            custom_icon_rgba = _hex_to_rgba(_normalize_hex(prefs.get("panel_icon_color")) or "#ffffffff")
            custom_text_rgba = _hex_to_rgba(_normalize_hex(prefs.get("panel_text_color")) or "#ffffffff")
            custom_numbers_rgba = _hex_to_rgba(_normalize_hex(prefs.get("panel_numbers_color")) or "#ffffffff")
            custom_bar_rgba = _hex_to_rgba(_normalize_hex(prefs.get("panel_bar_color")) or "#ffffffff")
            panel_track_rgba = _hex_to_rgba(_normalize_hex(prefs.get("panel_track_color")) or "#ffffff29")
            pill_hex = _normalize_hex(prefs.get("rank_pill_color"))
            if pill_hex:
                pill_rgba = _hex_to_rgba(pill_hex)
            if _normalize_hex(prefs.get("panel_fill_color")):
                panel_fill_rgba = _hex_to_rgba(_normalize_hex(prefs.get("panel_fill_color")))
            if _normalize_hex(prefs.get("panel_border_color")):
                panel_border_rgba = _hex_to_rgba(_normalize_hex(prefs.get("panel_border_color")))
            handle_rgba = custom_text_rgba
            bday_icon_rgba = custom_icon_rgba
            bday_text_rgba = custom_text_rgba
            chat_icon_rgb = voice_icon_rgb = custom_icon_rgba
            chat_bar_rgb = voice_bar_rgb = custom_bar_rgba
            panel_head_rgb = custom_text_rgba
            panel_label_rgb = (
                custom_text_rgba[0],
                custom_text_rgba[1],
                custom_text_rgba[2],
                int(round(custom_text_rgba[3] * 240 / 255)),
            )
            panel_numbers_rgb = custom_numbers_rgba
        else:
            handle_rgba = (*sec_rgb, 255)
            bday_icon_rgba = (*sec_rgb, 255)
            bday_text_rgba = (*sec_rgb, 255)
            chat_icon_rgb = chat_bar_rgb = chat_rgb
            voice_icon_rgb = voice_bar_rgb = voice_rgb
            panel_head_rgb = prim_rgb
            panel_label_rgb = sec_rgb
            panel_numbers_rgb = prim_rgb

        # 4. Centered Profile Information (Nickname -> @username -> optional Birthday)
        show_bday = bool(prefs.get("show_birthday", True) and stats.get("birthday"))
        if show_bday:
            nick_yc = NICK_YC
            user_yc = USER_YC
        else:
            # Vertically recenter Nickname + Username between avatar cutout bottom and stats panels
            area_mid = (AVATAR_CY + CUTOUT_R + PANEL_Y0) / 2  # 495.5px
            line_gap = USER_YC - NICK_YC  # 75px
            nick_yc = int(round(area_mid - line_gap / 2))  # 458px
            user_yc = nick_yc + line_gap  # 533px

        # Draw profile text on an isolated transparent band and alpha-composite for clean edges
        band_y0 = 340 * s
        band_h = 320 * s
        profile_layer = Image.new("RGBA", (cw, band_h), (0, 0, 0, 0))
        try:
            pdraw = ImageDraw.Draw(profile_layer)
            text_max_w = (BODY_W - 120) * s
            _draw_centered_text_auto(pdraw, AVATAR_CX * s, nick_yc * s - band_y0, display_name, 60 * s, 36 * s, "bold", (*prim_rgb, 255), text_max_w)
            _draw_centered_text_auto(pdraw, AVATAR_CX * s, user_yc * s - band_y0, f"@{username}", 32 * s, 22 * s, "semibold", handle_rgba, text_max_w)

            if show_bday:
                bday_font = _load_font(28 * s, weight="semibold")
                bday_text = f"Birthday  •  {stats['birthday']}"
                icon_s = 30 * s
                gap = 12 * s
                tw = pdraw.textlength(bday_text, font=bday_font)
                total_w = icon_s + gap + tw
                rx = int(round(AVATAR_CX * s - total_w / 2))
                _draw_cake_icon(pdraw, rx, BDAY_YC * s - band_y0 - icon_s // 2, icon_s, bday_icon_rgba)
                bb = pdraw.textbbox((0, 0), bday_text, font=bday_font)
                ty = int(round(BDAY_YC * s - band_y0 - (bb[3] - bb[1]) / 2 - bb[1]))
                pdraw.text((rx + icon_s + gap, ty), bday_text, font=bday_font, fill=bday_text_rgba)

            canvas.alpha_composite(profile_layer, (0, band_y0))
        finally:
            profile_layer.close()

        # 5. Statistics Panels (Side-by-side Chat & Voice by default; centered single panel if filtered/overall)

        c = stats["chat"]
        v = stats["voice"]
        t = stats["total"]
        c_xp_str = "MAX LEVEL" if c["at_max"] else f"{c['xp_into_level']:,} / {c['xp_for_next']:,} XP"
        v_xp_str = "MAX LEVEL" if v["at_max"] else f"{v['xp_into_level']:,} / {v['xp_for_next']:,} XP"
        t_xp_str = "MAX LEVEL" if t["at_max"] else f"{t['xp_into_level']:,} / {t['xp_for_next']:,} XP"

        if view == "total":
            single_w = (PANEL_W * 2 + PANEL_GAP) * s
            _draw_stat_panel(
                canvas, DUAL_LEFT_X0 * s, PANEL_Y0 * s, single_w, PANEL_H * s, s,
                title="Overall Level",
                level=t["level"],
                row2_label="Messages & Voice",
                row2_value=f"{stats['messages']:,}  •  {stats['voice_time']}",
                row3_value=t_xp_str,
                pct=100 if t["at_max"] else t["pct"],
                icon_type="chat",
                accent_rgb=chat_icon_rgb,
                border_rgb=border_rgb,
                primary_rgb=panel_head_rgb,
                secondary_rgb=panel_label_rgb,
                is_light=is_light,
                bar_rgb=chat_bar_rgb,
                numbers_rgb=panel_numbers_rgb,
                panel_fill_rgba=panel_fill_rgba,
                panel_border_rgba=panel_border_rgba,
                panel_track_rgba=panel_track_rgba,
            )
        elif view == "chat":
            single_w = (PANEL_W * 2 + PANEL_GAP) * s
            _draw_stat_panel(
                canvas, DUAL_LEFT_X0 * s, PANEL_Y0 * s, single_w, PANEL_H * s, s,
                title="Chat Level",
                level=c["level"],
                row2_label="Messages Sent",
                row2_value=f"{stats['messages']:,}",
                row3_value=c_xp_str,
                pct=100 if c["at_max"] else c["pct"],
                icon_type="chat",
                accent_rgb=chat_icon_rgb,
                border_rgb=border_rgb,
                primary_rgb=panel_head_rgb,
                secondary_rgb=panel_label_rgb,
                is_light=is_light,
                bar_rgb=chat_bar_rgb,
                numbers_rgb=panel_numbers_rgb,
                rank=stats.get("chat_rank"),
                show_rank_pill=True,
                pill_rgba=pill_rgba,
                panel_fill_rgba=panel_fill_rgba,
                panel_border_rgba=panel_border_rgba,
                panel_track_rgba=panel_track_rgba,
            )
        elif view == "voice":
            single_w = (PANEL_W * 2 + PANEL_GAP) * s
            _draw_stat_panel(
                canvas, DUAL_LEFT_X0 * s, PANEL_Y0 * s, single_w, PANEL_H * s, s,
                title="Voice Level",
                level=v["level"],
                row2_label="Time Spent in Voice",
                row2_value=stats["voice_time"],
                row3_value=v_xp_str,
                pct=100 if v["at_max"] else v["pct"],
                icon_type="voice",
                accent_rgb=voice_icon_rgb,
                border_rgb=border_rgb,
                primary_rgb=panel_head_rgb,
                secondary_rgb=panel_label_rgb,
                is_light=is_light,
                bar_rgb=voice_bar_rgb,
                numbers_rgb=panel_numbers_rgb,
                rank=stats.get("voice_rank"),
                show_rank_pill=True,
                pill_rgba=pill_rgba,
                panel_fill_rgba=panel_fill_rgba,
                panel_border_rgba=panel_border_rgba,
                panel_track_rgba=panel_track_rgba,
            )
        else:
            _draw_stat_panel(
                canvas, DUAL_LEFT_X0 * s, PANEL_Y0 * s, PANEL_W * s, PANEL_H * s, s,
                title="Chat Level",
                level=c["level"],
                row2_label="Messages Sent",
                row2_value=f"{stats['messages']:,}",
                row3_value=c_xp_str,
                pct=100 if c["at_max"] else c["pct"],
                icon_type="chat",
                accent_rgb=chat_icon_rgb,
                border_rgb=border_rgb,
                primary_rgb=panel_head_rgb,
                secondary_rgb=panel_label_rgb,
                is_light=is_light,
                bar_rgb=chat_bar_rgb,
                numbers_rgb=panel_numbers_rgb,
                rank=stats.get("chat_rank"),
                show_rank_pill=True,
                pill_rgba=pill_rgba,
                panel_fill_rgba=panel_fill_rgba,
                panel_border_rgba=panel_border_rgba,
                panel_track_rgba=panel_track_rgba,
            )
            _draw_stat_panel(
                canvas, DUAL_RIGHT_X0 * s, PANEL_Y0 * s, PANEL_W * s, PANEL_H * s, s,
                title="Voice Level",
                level=v["level"],
                row2_label="Time Spent in Voice",
                row2_value=stats["voice_time"],
                row3_value=v_xp_str,
                pct=100 if v["at_max"] else v["pct"],
                icon_type="voice",
                accent_rgb=voice_icon_rgb,
                border_rgb=border_rgb,
                primary_rgb=panel_head_rgb,
                secondary_rgb=panel_label_rgb,
                is_light=is_light,
                bar_rgb=voice_bar_rgb,
                numbers_rgb=panel_numbers_rgb,
                rank=stats.get("voice_rank"),
                show_rank_pill=True,
                pill_rgba=pill_rgba,
                panel_fill_rgba=panel_fill_rgba,
                panel_border_rgba=panel_border_rgba,
                panel_track_rgba=panel_track_rgba,
            )

        # 6. Downsample 2x -> 1400x1120 crisp transparent PNG
        final_img = canvas.resize((CARD_WIDTH, CARD_HEIGHT), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        try:
            final_img.save(out, format="PNG")
            return out.getvalue()
        finally:
            out.close()
            final_img.close()
    finally:
        canvas.close()


# ==============================================================================
# PUBLIC ENTRYPOINT FOR /rank
# ==============================================================================

async def _load_custom_background(user_id: int, prefs: dict, db) -> tuple[bytes | None, str | None, str | None]:
    """Load custom background from LRU cache or disk, lazily migrating legacy MongoDB bg_jpeg blobs.

    Returns (bg_bytes, dominant_color_hex, bg_file_ref).
    """
    bg_file = prefs.get("bg_file")
    dominant_color = prefs.get("bg_dominant_color")

    if bg_file:
        cache_key = f"{user_id}:{bg_file}"
        cached = _bg_cache.get(cache_key)
        if cached is not None:
            return cached[0], dominant_color or cached[1], bg_file

        _acquire_bg_ref(bg_file)
        try:
            data = await asyncio.to_thread(_read_bg_file_sync, bg_file)
        except Exception:
            return None, None, None
        finally:
            _release_bg_ref(bg_file)

        if data:
            if not dominant_color:
                async with _image_semaphore:
                    dominant_color = await _run_image_job(_extract_dominant_color, data)
                if dominant_color:
                    await db[COLLECTION_NAME].update_one(
                        {"_id": _card_doc_id(user_id), "bg_file": bg_file},
                        {"$set": {"bg_dominant_color": dominant_color}},
                    )
                    prefs["bg_dominant_color"] = dominant_color
            _bg_cache.set(cache_key, data, dominant_color)
            return data, dominant_color, bg_file
        return None, None, None

    async with _background_lock(user_id):
        return await _migrate_legacy_background(user_id, prefs, db)


async def _migrate_legacy_background(user_id: int, prefs: dict, db) -> tuple[bytes | None, str | None, str | None]:
    # Seamless one-time migration for legacy docs that still store raw bg_jpeg bytes in MongoDB
    legacy = await db[COLLECTION_NAME].find_one(
        {"_id": _card_doc_id(user_id)},
        projection={"bg_jpeg": 1, "bg_file": 1, "bg_dominant_color": 1},
    )
    if legacy and legacy.get("bg_file"):
        prefs.update({key: legacy.get(key) for key in ("bg_file", "bg_dominant_color")})
        return await _load_custom_background(user_id, prefs, db)
    if not legacy or not isinstance(legacy.get("bg_jpeg"), (bytes, bytearray)) or not legacy["bg_jpeg"]:
        return None, None, None

    legacy_bytes: bytes = bytes(legacy["bg_jpeg"])
    legacy = None
    try:
        new_bg_file, bg_size, bg_hash = await asyncio.to_thread(_write_bg_file_sync, user_id, legacy_bytes)
        async with _image_semaphore:
            dominant_color = await _run_image_job(_extract_dominant_color, legacy_bytes)
        await db[COLLECTION_NAME].update_one(
            {"_id": _card_doc_id(user_id), "bg_jpeg": {"$type": "binData"}, "bg_file": None},
            {
                "$set": {
                    "bg_file": new_bg_file,
                    "bg_size": bg_size,
                    "bg_hash": bg_hash,
                    "bg_dominant_color": dominant_color,
                },
                "$unset": {"bg_jpeg": ""},
            },
        )
        prefs["bg_file"] = new_bg_file
        prefs["bg_size"] = bg_size
        prefs["bg_hash"] = bg_hash
        prefs["bg_dominant_color"] = dominant_color
        _bg_cache.set(f"{user_id}:{new_bg_file}", legacy_bytes, dominant_color)
        return legacy_bytes, dominant_color, new_bg_file
    except Exception:
        return legacy_bytes, None, None


def _birthday_label(entry: dict | None) -> str | None:
    if not isinstance(entry, dict) or entry.get("privacy", False):
        return None
    try:
        month, day = int(entry["month"]), int(entry["day"])
        year = int(entry["year"]) if entry.get("year") else None
        date(year if year is not None else 2000, month, day)
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    suffix = "th" if 11 <= day <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix} {MONTH_FULL[month]}" + (f" {year}" if year else "")


async def generate_rank_card_file(
    member: discord.Member,
    view: str = "all",
    bot: discord.Client | None = None,
) -> tuple[bool, discord.File | str]:
    """Fetch user stats + birthday + card prefs and render a 1400x1120 transparent PNG discord.File."""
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

    prefs = await get_card_prefs(member.id)
    bday_str = None
    if prefs.get("show_birthday", True):
        birthday = await db["birthday"].find_one(
            {"_id": "users"}, projection={f"entries.{member.id}": 1, "_id": 0}
        )
        entries = (birthday or {}).get("entries")
        if isinstance(entries, dict):
            bday_str = _birthday_label(entries.get(str(member.id)))

    if get_display_mode() == "overall" or view in ("total", "overall"):
        effective_view = "total"
    elif view in ("chat", "voice"):
        effective_view = view
    else:
        effective_view = "chat_voice"

    chat_rank: int | None = None
    voice_rank: int | None = None
    if effective_view == "chat":
        chat_rank = await get_leaderboard_rank("chat", total_msgs, guild=member.guild)
    elif effective_view == "voice":
        voice_rank = await get_leaderboard_rank("voice", voice_ms, guild=member.guild)
    elif effective_view == "chat_voice":
        chat_rank, voice_rank = await asyncio.gather(
            get_leaderboard_rank("chat", total_msgs, guild=member.guild),
            get_leaderboard_rank("voice", voice_ms, guild=member.guild),
        )

    stats = {
        "total": t_prog,
        "chat": c_prog,
        "voice": v_prog,
        "chat_rank": chat_rank,
        "voice_rank": voice_rank,
        "messages": total_msgs,
        "voice_time": _format_voice_time(voice_ms),
        "birthday": bday_str,
    }

    need_auto_color = (prefs.get("theme", "auto") == "auto") and not prefs.get("bg_color")

    avatar_bytes: bytes | None = None
    avatar_color: str | None = None
    active_bg_bytes: bytes | None = None
    bg_color_auto: str | None = None
    bg_file_ref: str | None = None
    decoration_bytes: bytes | None = None
    png_bytes: bytes | None = None

    try:
        # Avatar (cached & deduplicated)
        av_asset = member.display_avatar
        av_key = f"avatar:{member.id}:{av_asset.key}"
        avatar_bytes, avatar_color = await _fetch_asset_cached(
            av_asset,
            av_key,
            size=512,
            format_name="png",
            extract_color=need_auto_color,
        )

        # Background Image Priority:
        # 1. Custom uploaded background (disk + bounded LRU cache + stored dominant colour)
        # 2. Server-specific Discord profile banner
        # 3. Global Discord profile banner
        # 4. None (card colour gradient with fine grain)
        fetched_user = None
        active_bg_bytes, bg_color_auto, bg_file_ref = await _load_custom_background(member.id, prefs, db)

        if not active_bg_bytes:
            guild_banner = getattr(member, "guild_banner", None)
            if guild_banner is not None:
                gb_key = f"banner:guild:{member.id}:{guild_banner.key}"
                active_bg_bytes, bg_color_auto = await _fetch_asset_cached(
                    guild_banner,
                    gb_key,
                    size=1024,
                    format_name="png",
                    extract_color=need_auto_color,
                )

        fetch_attempted = False
        if not active_bg_bytes and bot is not None:
            fetch_attempted = True
            try:
                fetched_user = await bot.fetch_user(member.id)
                if fetched_user.banner is not None:
                    ub_key = f"banner:user:{member.id}:{fetched_user.banner.key}"
                    active_bg_bytes, bg_color_auto = await _fetch_asset_cached(
                        fetched_user.banner,
                        ub_key,
                        size=1024,
                        format_name="png",
                        extract_color=need_auto_color,
                    )
            except Exception:
                active_bg_bytes = None

        # Avatar Decoration Priority (server-specific over global, static PNG frame, cached)
        if prefs.get("show_avatar_decoration", True):
            deco_asset = getattr(member, "guild_avatar_decoration", None) or getattr(member, "avatar_decoration", None)
            if deco_asset is None and bot is not None:
                if not fetch_attempted:
                    try:
                        fetched_user = await bot.fetch_user(member.id)
                    except Exception:
                        fetched_user = None
                if fetched_user is not None:
                    deco_asset = getattr(fetched_user, "avatar_decoration", None)
            if deco_asset is not None:
                deco_key = f"deco:{member.id}:{deco_asset.key}"
                decoration_bytes, _ = await _fetch_asset_cached(
                    deco_asset,
                    deco_key,
                    format_name="png",
                    extract_color=False,
                )

        display_name = getattr(member, "nick", None) or member.display_name or member.name

        async with _image_semaphore:
            png_bytes = await _run_image_job(
                _render_card_sync,
                display_name,
                member.name,
                avatar_bytes,
                effective_view,
                stats,
                prefs,
                active_bg_bytes,
                decoration_bytes,
                bg_color_auto,
                avatar_color,
            )

        return True, discord.File(io.BytesIO(png_bytes), filename=f"rank_{member.id}.png")
    finally:
        avatar_bytes = None
        active_bg_bytes = None
        decoration_bytes = None
        png_bytes = None
        bg_file_ref = None


# ==============================================================================
# INTERACTIVE /rankcard set PANEL (COMPONENTS V2)
# ==============================================================================

_THEME_LABELS = {
    "auto": "Auto (From Banner / Avatar)",
    "deep_purple": "Deep Purple",
    "midnight": "Midnight (Dark Navy)",
    "sakura": "Sakura (Anime Pink/Plum)",
    "paper": "Paper (Clean Light)",
    "custom": "Custom Colors",
}


class _CardColorModal(discord.ui.Modal):
    """Validate a complete modal before applying any of its inputs to the draft."""

    def __init__(self, parent_view: "RankCardSetView"):
        super().__init__()
        self.parent_view = parent_view
        self.revision = parent_view.revision
        self.fields: dict[str, tuple[str, discord.ui.TextInput]] = {}

    def _color_field(
        self, key: str, label: str, placeholder: str, fallback: str | None = None,
        *, description: str | None = None,
    ) -> discord.ui.TextInput:
        field = discord.ui.TextInput(
            default=_normalize_hex(self.parent_view.draft.get(key)) or fallback,
            placeholder=placeholder, required=False, max_length=9,
        )
        self.fields[key] = (label, field)
        self.add_item(discord.ui.Label(text=label, component=field, description=description))
        return field

    async def on_submit(self, interaction: discord.Interaction) -> None:
        if not await self.parent_view.accepts_edit(interaction, self.revision):
            return
        changes = {}
        for key, (label, field) in self.fields.items():
            raw = field.value.strip()
            normalized = _normalize_hex(raw)
            if raw and normalized is None:
                await interaction.response.send_message(
                    view=v2_card(
                        f"❌ Invalid {label}. Use a 6- or 8-digit hex code like `#B699FF` or `#B699FF99`.",
                        accent=discord.Color.red(),
                    ),
                    ephemeral=True,
                )
                return
            changes[key] = normalized

        self.parent_view.draft.update(changes)
        self.parent_view.draft["theme"] = "custom"
        self.parent_view._render()
        await interaction.response.edit_message(view=self.parent_view)


class RankCardColorsModal(_CardColorModal, title="Custom Rank Card Colors"):
    def __init__(self, parent_view: "RankCardSetView"):
        super().__init__(parent_view)
        self.bg_input = self._color_field("bg_color", "Accent Color", "#351747 or #351747cc")
        self.icon_input = self._color_field("panel_icon_color", "Icon Color", "#ffffffff", "#ffffffff")
        self.text_input = self._color_field("panel_text_color", "Text Color", "#ffffffff", "#ffffffff")
        self.numbers_input = self._color_field("panel_numbers_color", "Numbers Color", "#ffffffff", "#ffffffff")
        self.bar_input = self._color_field("panel_bar_color", "XP Bar Color", "#ffffffff", "#ffffffff")


class RankCardPanelColorsModal(_CardColorModal, title="Panel, XP Track & Rank Pill Colors"):
    def __init__(self, parent_view: "RankCardSetView"):
        super().__init__(parent_view)
        self.track_input = self._color_field("panel_track_color", "XP Track Color", "#ffffff29", "#ffffff29")
        self.fill_input = self._color_field("panel_fill_color", "Panel Fill Color", "Blank for the default gradient")
        self.border_input = self._color_field("panel_border_color", "Panel Border Color", "Blank for the theme border")
        self.pill_input = self._color_field(
            "rank_pill_color", "Rank pill color (#4+)", "#B699FF or #B699FF99", "",
            description="Applies to Chat and Voice. Leave blank to follow the XP bar.",
        )


class RankCardSetView(OwnedLayoutView):
    """Interactive Components V2 customization panel for /rankcard set."""

    def __init__(self, owner_id: int, initial_prefs: dict):
        super().__init__(owner_id=owner_id, timeout=300)
        self.draft = copy.deepcopy(initial_prefs)
        self.revision = 0
        self._saving = False
        self._render()

    async def accepts_edit(self, interaction: discord.Interaction, revision: int) -> bool:
        if self.is_finished() or not self.draft:
            message = "This panel has closed. Run `/rankcard set` again."
        elif self._saving:
            message = "Your rank card is being saved. Please wait."
        elif revision != self.revision:
            message = "These settings changed. Open the current panel and try again."
        else:
            return True
        await interaction.response.send_message(message, ephemeral=True)
        return False

    def _render(self) -> None:
        self.revision += 1
        revision = self.revision
        self.clear_items()
        theme = self.draft.get("theme", "auto")
        blend_mode = self.draft.get("bg_blend_mode", "fade")
        if blend_mode not in BG_BLEND_MODES:
            blend_mode = "overlay"
        blend_label = "Fade" if blend_mode == "fade" else "Overlay"
        bg = _normalize_hex(self.draft.get("bg_color")) or "Theme Default"
        icon_c = _normalize_hex(self.draft.get("panel_icon_color")) or "#ffffffff"
        text_c = _normalize_hex(self.draft.get("panel_text_color")) or "#ffffffff"
        nums_c = _normalize_hex(self.draft.get("panel_numbers_color")) or "#ffffffff"
        bar_c = _normalize_hex(self.draft.get("panel_bar_color")) or "#ffffffff"
        track_c = _normalize_hex(self.draft.get("panel_track_color")) or "#ffffff29"
        fill_c = _normalize_hex(self.draft.get("panel_fill_color")) or "Default"
        border_c = _normalize_hex(self.draft.get("panel_border_color")) or "Default"
        pill_c = _normalize_hex(self.draft.get("rank_pill_color")) or "Follows XP bar"
        show_bday = bool(self.draft.get("show_birthday", True))
        show_deco = bool(self.draft.get("show_avatar_decoration", True))

        summary_lines = [
            f"**Theme:** **{_THEME_LABELS.get(theme, theme)}**",
            f"**Background Blend Mode:** **{blend_label}**",
            f"**Birthday Row:** **{'Visible' if show_bday else 'Hidden'}**",
            f"**Avatar Decoration:** **{'Visible' if show_deco else 'Hidden'}**",
        ]
        if theme == "custom":
            summary_lines.append(
                f"**Custom Colors:** Accent `{bg}` • Icon `{icon_c}` • Text `{text_c}` • Numbers `{nums_c}` • XP Bar `{bar_c}`\n"
                f"**Panel & Track:** XP Track `{track_c}` • Panel Fill `{fill_c}` • Panel Border `{border_c}`\n"
                f"**Rank Pill (#4+):** `{pill_c}`\n"
                "-# Change the pill under **Edit Panel & Track Colors**. The top three and Unranked keep their colors."
            )
        else:
            summary_lines.append("-# Select **Custom Colors** to edit the rank pill, panels and XP bar.")
        summary_lines.append("-# Use `/rankcard bg` to upload or remove a custom background image.")

        container = discord.ui.Container(accent_color=ACCENT_PRIMARY)
        container.add_item(discord.ui.TextDisplay("### 🖼️ Rank Card Customization"))
        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))
        container.add_item(discord.ui.TextDisplay("\n".join(summary_lines)))
        container.add_item(discord.ui.Separator(visible=True, spacing=discord.SeparatorSpacing.small))

        # 1. Theme dropdown
        theme_select = discord.ui.Select(
            placeholder="Select a card theme...",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label=label,
                    value=val,
                    default=(theme == val),
                )
                for val, label in _THEME_LABELS.items()
            ],
        )

        async def on_theme(interaction: discord.Interaction) -> None:
            if not await self.accepts_edit(interaction, revision):
                return
            chosen = theme_select.values[0]
            self.draft["theme"] = chosen
            self._render()
            await interaction.response.edit_message(view=self)

        theme_select.callback = on_theme
        container.add_item(discord.ui.ActionRow(theme_select))

        # 2. Background Blend Mode dropdown
        blend_select = discord.ui.Select(
            placeholder="Select background blend mode...",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label="Fade",
                    value="fade",
                    description="Gradually blend your background image into your accent colour or transparency.",
                    default=(blend_mode == "fade"),
                ),
                discord.SelectOption(
                    label="Overlay",
                    value="overlay",
                    description="Tint your background image using your accent colour.",
                    default=(blend_mode == "overlay"),
                ),
            ],
        )

        async def on_blend(interaction: discord.Interaction) -> None:
            if not await self.accepts_edit(interaction, revision):
                return
            self.draft["bg_blend_mode"] = blend_select.values[0]
            self._render()
            await interaction.response.edit_message(view=self)

        blend_select.callback = on_blend
        container.add_item(discord.ui.ActionRow(blend_select))

        # 3. Birthday visibility dropdown
        bday_select = discord.ui.Select(
            placeholder="Birthday visibility...",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label="Show Birthday", value="show", default=show_bday),
                discord.SelectOption(label="Hide Birthday", value="hide", default=(not show_bday)),
            ],
        )

        async def on_bday(interaction: discord.Interaction) -> None:
            if not await self.accepts_edit(interaction, revision):
                return
            self.draft["show_birthday"] = (bday_select.values[0] == "show")
            self._render()
            await interaction.response.edit_message(view=self)

        bday_select.callback = on_bday
        container.add_item(discord.ui.ActionRow(bday_select))

        # 4. Avatar Decoration visibility dropdown
        deco_select = discord.ui.Select(
            placeholder="Avatar decoration visibility...",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(label="Show Avatar Decoration", value="show", default=show_deco),
                discord.SelectOption(label="Hide Avatar Decoration", value="hide", default=(not show_deco)),
            ],
        )

        async def on_deco(interaction: discord.Interaction) -> None:
            if not await self.accepts_edit(interaction, revision):
                return
            self.draft["show_avatar_decoration"] = (deco_select.values[0] == "show")
            self._render()
            await interaction.response.edit_message(view=self)

        deco_select.callback = on_deco
        container.add_item(discord.ui.ActionRow(deco_select))

        # 5. Custom hex colors buttons (only shown when Custom Colors theme is selected)
        if theme == "custom":
            color_btn = discord.ui.Button(
                label="🎨 Edit Custom Colors",
                style=discord.ButtonStyle.secondary,
            )
            panel_color_btn = discord.ui.Button(
                label="🧩 Edit Panel & Track Colors",
                style=discord.ButtonStyle.secondary,
            )

            async def on_colors(interaction: discord.Interaction) -> None:
                if not await self.accepts_edit(interaction, revision):
                    return
                await interaction.response.send_modal(RankCardColorsModal(self))

            async def on_panel_colors(interaction: discord.Interaction) -> None:
                if not await self.accepts_edit(interaction, revision):
                    return
                await interaction.response.send_modal(RankCardPanelColorsModal(self))

            color_btn.callback = on_colors
            panel_color_btn.callback = on_panel_colors
            container.add_item(discord.ui.ActionRow(color_btn, panel_color_btn))
            container.add_item(
                discord.ui.Section(
                    discord.ui.TextDisplay(
                        "-# Want to design and preview your rank card first? Try **Kagura Studio** before pasting hex values here."
                    ),
                    accessory=discord.ui.Button(
                        label="Preview in Kagura Studio",
                        style=discord.ButtonStyle.link,
                        url="https://antyesti.github.io/Kagura.Studio/",
                    ),
                )
            )

        # 6. Footer actions: Exit (Red left) & Confirm & Save (Green right)
        exit_btn = discord.ui.Button(label="Exit", style=discord.ButtonStyle.danger)
        save_btn = discord.ui.Button(label="Confirm & Save", style=discord.ButtonStyle.success)

        async def on_exit(interaction: discord.Interaction) -> None:
            if not await self.accepts_edit(interaction, revision):
                return
            self.draft.clear()
            self.stop()
            await interaction.response.edit_message(
                view=v2_card("✖️ Closed rank card customization without saving.", accent=discord.Color.light_grey())
            )

        async def on_save(interaction: discord.Interaction) -> None:
            if not await self.accepts_edit(interaction, revision):
                return
            self._saving = True
            draft = self.draft.copy()
            try:
                await interaction.response.defer()
                # A preset must never inherit custom overrides from a previous draft.
                colors = {}
                if draft.get("theme") == "custom":
                    colors = {key: draft.get(key) or "" for key in _CARD_COLOR_KEYS}
                try:
                    ok, msg = await save_card_prefs(
                        self.owner_id,
                        theme=draft.get("theme"),
                        bg_blend_mode=draft.get("bg_blend_mode"),
                        show_birthday=draft.get("show_birthday"),
                        show_avatar_decoration=draft.get("show_avatar_decoration"),
                        **colors,
                    )
                except Exception:
                    _log.exception("Could not save rank card settings")
                    ok, msg = False, "Could not save your settings. Please try again."
                if not ok:
                    await interaction.followup.send(msg, ephemeral=True)
                    return

                saved_theme = _THEME_LABELS.get(draft.get("theme"), "Auto")
                saved_blend = "Fade" if draft.get("bg_blend_mode") == "fade" else "Overlay"
                saved_bday = "Visible" if draft.get("show_birthday", True) else "Hidden"
                saved_deco = "Visible" if draft.get("show_avatar_decoration", True) else "Hidden"
                pill = draft.get("rank_pill_color") or "Follows XP bar"
                pill_line = f"Rank Pill (#4+): `{pill}`\n" if draft.get("theme") == "custom" else ""
                summary = (
                    "✅ **Saved your rank card settings!**\n"
                    f"Theme: **{saved_theme}** • Blend Mode: **{saved_blend}** • Birthday: **{saved_bday}** • Avatar Decoration: **{saved_deco}**\n"
                    f"{pill_line}-# Run `/rank` to preview your updated card."
                )
                await interaction.edit_original_response(
                    view=v2_card(summary, title="### 🖼️ Rank Card Saved", accent=discord.Color.green())
                )
                self.draft.clear()
                self.stop()
            finally:
                self._saving = False

        exit_btn.callback = on_exit
        save_btn.callback = on_save
        container.add_item(discord.ui.ActionRow(exit_btn, save_btn))

        self.add_item(container)

    async def on_timeout(self) -> None:
        self.draft.clear()
        await super().on_timeout()


async def build_rankcard_set_panel(owner_id: int) -> tuple[bool, discord.ui.LayoutView | str]:
    """Build interactive Components V2 customization panel for /rankcard set."""
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected right now."
    prefs = await get_card_prefs(owner_id)
    return True, RankCardSetView(owner_id=owner_id, initial_prefs=prefs)

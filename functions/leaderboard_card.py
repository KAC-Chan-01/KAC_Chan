"""Dark pill-style leaderboard PNG renderer with genuine alpha transparency.

Reuses fonts, Unicode fallback helpers, asset caching, and the single-worker
render executor from ``functions.rank_card`` without altering the Rank Card design.
"""

from __future__ import annotations

import asyncio
import io
import math
import os
import random
import re
import time
from pathlib import Path
from typing import Any

import aiohttp
import discord
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

from functions.rank_card import (
    _AssetCache,
    _build_char_runs,
    _fetch_asset_cached,
    _get_fallback_font,
    _load_font,
    _measure_runs,
    _normalize_display_text,
    _run_image_job,
    get_card_prefs,
)

# ==============================================================================
# LAYOUT CONSTANTS (1024px output width, 2x supersampled -> Lanczos downsample)
# ==============================================================================

LB_WIDTH = 1024
SS = 2

OUTER_PAD_X = 16
OUTER_PAD_Y = 14
ROW_GAP = 12
ROW_W = LB_WIDTH - OUTER_PAD_X * 2  # 992px
ROW_H_MEDAL = 120
ROW_H_STD = 104

RANK_CX = 80
AVATAR_CX = 178
TEXT_X = 248
# Right boundary for nickname + Level pill so right-side Nameplate artwork stays unobstructed
TEXT_MAX_RIGHT_X = 720

AVATAR_D_MEDAL = 88   # ~8% smaller than 96px
AVATAR_D_STD = 79     # ~8% smaller than 86px
DECO_SCALE = 1.18

# Genuine alpha-transparent outer canvas
CANVAS_BG = (0, 0, 0, 0)
ROW_TOP_RGB = (40, 42, 52)           # Subtle depth gradient top
ROW_BOT_RGB = (25, 27, 35)           # Subtle depth gradient bottom

TEXT_PRIMARY = (249, 250, 255, 255)  # Bright white for nicknames
TEXT_MUTED = (200, 204, 218, 255)    # Slightly muted light grey for secondary stats
TEXT_LEVEL = (244, 245, 252, 255)    # High-contrast Level pill text
AVATAR_RIM = (255, 255, 255, 44)

MEDAL_ACCENTS: dict[int, tuple[int, int, int]] = {
    1: (244, 194, 78),   # Gold
    2: (204, 215, 230),  # Silver
    3: (224, 148, 96),   # Bronze
}

# Known Discord NameplatePalette colors -> subtle base tint RGB
NAMEPLATE_PALETTES: dict[str, tuple[int, int, int]] = {
    "crimson": (118, 30, 46),
    "berry": (118, 36, 84),
    "sky": (34, 88, 134),
    "teal": (24, 98, 102),
    "forest": (32, 92, 56),
    "bubble_gum": (138, 60, 110),
    "violet": (72, 40, 126),
    "cobalt": (34, 58, 128),
    "clover": (42, 100, 58),
    "lemon": (122, 102, 34),
    "white": (92, 96, 114),
}

# Nameplate horizontal fade: 0% left of 0.34, smooth transition to 100% by 0.68
NAMEPLATE_FADE_START = 0.34
NAMEPLATE_FADE_END = 0.68

# Subtle monochromatic grain opacity (~2.4%)
GRAIN_ALPHA = 6

DISCORD_CDN_BASE = "https://cdn.discordapp.com"
MAX_ASSET_DOWNLOAD_BYTES = 4 * 1024 * 1024  # 4 MB safety cap
MAX_DECODED_PIXELS = 4096 * 4096            # Decompression bomb guard
DOWNLOAD_TIMEOUT_SECONDS = 6.0
LB_NAMEPLATE_CACHE_BYTES = max(1024 * 1024, int(os.getenv("LB_NAMEPLATE_CACHE_BYTES", str(16 * 1024 * 1024))))
LB_CACHE_TTL_SECONDS = max(10.0, float(os.getenv("LB_CACHE_TTL_SECONDS", "300")))
LB_NAMEPLATE_DEBUG = os.getenv("LB_NAMEPLATE_DEBUG", "1").strip().lower() not in ("0", "false", "no")
MAX_NET_CONCURRENCY = 4

_nameplate_cache = _AssetCache(LB_NAMEPLATE_CACHE_BYTES, LB_CACHE_TTL_SECONDS)
_inflight_nameplates: dict[str, asyncio.Task[tuple[bytes | None, str]]] = {}
_nameplate_meta_cache: dict[int, tuple[float, str, str | None, str]] = {}  # uid -> (expires_at, asset, palette, source)
_net_semaphore = asyncio.Semaphore(MAX_NET_CONCURRENCY)
_medium_font_cache: dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}
_grain_tile_cache: Image.Image | None = None

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def _np_log(msg: str) -> None:
    if LB_NAMEPLATE_DEBUG:
        print(f"[LB Nameplate] {msg}", flush=True)


def clear_nameplate_cache() -> None:
    """Clear cached nameplate image bytes and resolved metadata."""
    _nameplate_cache._entries.clear()
    _nameplate_cache._total_bytes = 0
    _nameplate_meta_cache.clear()
    _np_log("Cleared nameplate image and metadata caches.")


def get_leaderboard_cache_stats() -> dict:
    """Lightweight diagnostic stats for the leaderboard nameplate cache."""
    return {
        "nameplates": _nameplate_cache.stats(),
        "nameplate_meta_entries": len(_nameplate_meta_cache),
        "inflight_nameplates": len(_inflight_nameplates),
    }


def _load_medium_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load a weight-500 Medium font for secondary stats, falling back to regular."""
    cached = _medium_font_cache.get(size)
    if cached is not None:
        return cached
    fonts_dir = Path(__file__).resolve().parent.parent / "assets" / "fonts"
    candidates = [
        str(fonts_dir / "Poppins-Medium.ttf"),
        str(fonts_dir / "Inter-Medium.ttf"),
        str(fonts_dir / "NunitoSans-Medium.ttf"),
        "/usr/share/fonts/truetype/poppins/Poppins-Medium.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Medium.ttf",
        "/usr/share/fonts/truetype/inter/Inter-Medium.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
    ]
    for path in candidates:
        if os.path.exists(path):
            try:
                font = ImageFont.truetype(path, size=size)
                _medium_font_cache[size] = font
                return font
            except Exception:
                continue
    font = _load_font(size, weight="regular")
    _medium_font_cache[size] = font
    return font


def _get_grain_tile() -> Image.Image:
    """Return a tiny deterministic 256x256 monochromatic grain tile (~2.4% alpha)."""
    global _grain_tile_cache
    if _grain_tile_cache is not None:
        return _grain_tile_cache
    rng = random.Random(42071)
    size = 256
    tile = Image.new("RGBA", (size, size))
    px = tile.load()
    for y in range(size):
        for x in range(size):
            v = rng.randint(0, 255)
            px[x, y] = (v, v, v, GRAIN_ALPHA)
    _grain_tile_cache = tile
    return tile


def _apply_subtle_grain(surface: Image.Image) -> None:
    """Composite subtle monochromatic grain across a row surface."""
    tile = _get_grain_tile()
    tw, th = tile.size
    w, h = surface.size
    for y in range(0, h, th):
        for x in range(0, w, tw):
            surface.alpha_composite(tile, (x, y))


def _clean_display_name(name: str) -> str:
    cleaned = _CONTROL_CHAR_RE.sub("", name or "").strip()
    return _normalize_display_text(cleaned) if cleaned else "Unknown User"


def _draw_runs_return_width(
    draw: ImageDraw.ImageDraw,
    x: int,
    cy: int,
    text: str,
    primary_font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    size: int,
    fill: tuple[int, int, int, int],
    max_width: int,
    is_name: bool = False,
) -> float:
    """Draw left-aligned, vertically centered text with ellipsis truncation; return drawn width."""
    clean = _clean_display_name(text) if is_name else _normalize_display_text(text)
    items = _build_char_runs(clean, primary_font, size)
    total_w = _measure_runs(draw, items)

    if total_w > max_width:
        ellipsis = "…"
        ell_w = draw.textlength(ellipsis, font=primary_font)
        while items and _measure_runs(draw, items) + ell_w > max_width:
            items.pop()
        items.append((ellipsis, primary_font))

    bbox = draw.textbbox((0, 0), "Ag", font=primary_font)
    text_h = bbox[3] - bbox[1]
    y = int(round(cy - text_h / 2 - bbox[1]))

    run_chars: list[str] = []
    run_font = None
    cx = float(x)
    for ch, f in items:
        if f is run_font:
            run_chars.append(ch)
        else:
            if run_chars and run_font is not None:
                seg = "".join(run_chars)
                draw.text((int(round(cx)), y), seg, font=run_font, fill=fill)
                cx += draw.textlength(seg, font=run_font)
            run_chars = [ch]
            run_font = f
    if run_chars and run_font is not None:
        seg = "".join(run_chars)
        draw.text((int(round(cx)), y), seg, font=run_font, fill=fill)
        cx += draw.textlength(seg, font=run_font)
    return cx - x


# ==============================================================================
# REFINED VECTOR MEDAL ICONS (RANKS 1, 2, 3) WITH SYMMETRICAL LAUREL WREATHS
# ==============================================================================

def _leaf_polygon(
    bx: float,
    by: float,
    angle: float,
    length: float,
    half_width: float,
) -> list[tuple[float, float]]:
    """Generate a tapered, pointed laurel leaf polygon anchored at (bx, by)."""
    cos_a = math.cos(angle)
    sin_a = math.sin(angle)
    px, py = -sin_a, cos_a
    pts = [
        (0.0, 0.0),
        (length * 0.28, half_width * 0.78),
        (length * 0.62, half_width * 0.62),
        (length, 0.0),
        (length * 0.62, -half_width * 0.62),
        (length * 0.28, -half_width * 0.78),
    ]
    return [(bx + u * cos_a + v * px, by + u * sin_a + v * py) for u, v in pts]


def _draw_medal_badge(
    target: Image.Image,
    cx: int,
    cy: int,
    rank: int,
    s: int,
) -> None:
    """Draw refined gold/silver/bronze symmetrical laurel wreath medal (~12% smaller)."""
    accent = MEDAL_ACCENTS[rank]
    bright = (
        min(255, accent[0] + 38),
        min(255, accent[1] + 35),
        min(255, accent[2] + 30),
        255,
    )
    mid = (*accent, 255)
    dark = (
        max(0, int(accent[0] * 0.56)),
        max(0, int(accent[1] * 0.56)),
        max(0, int(accent[2] * 0.56)),
        255,
    )
    rim_shadow = (
        max(0, int(accent[0] * 0.34)),
        max(0, int(accent[1] * 0.34)),
        max(0, int(accent[2] * 0.34)),
        255,
    )
    num_dark = (34, 28, 26, 255)

    draw = ImageDraw.Draw(target)

    # 1. Symmetrical curved laurel stems + paired tapered leaves
    stem_r = 28.5 * s
    stem_steps = 28
    # Sweep from bottom (near 72°) around side to upper-outer (near -58°)
    deg_start = 112.0
    deg_end = 236.0
    leaf_degs = (128.0, 146.0, 165.0, 185.0, 205.0, 224.0)

    for side in (-1, 1):
        stem_pts: list[tuple[float, float]] = []
        for i in range(stem_steps + 1):
            t = i / stem_steps
            deg = deg_start + (deg_end - deg_start) * t
            rad = math.radians(deg)
            sx = cx + side * (-math.cos(rad) * stem_r)
            sy = cy + math.sin(rad) * stem_r * 0.96
            stem_pts.append((sx, sy))
        draw.line(stem_pts, fill=dark, width=max(2, int(round(2.4 * s))), joint="curve")
        draw.line(stem_pts, fill=mid, width=max(1, int(round(1.4 * s))), joint="curve")

        for idx, deg in enumerate(leaf_degs):
            rad = math.radians(deg)
            bx = cx + side * (-math.cos(rad) * stem_r)
            by = cy + math.sin(rad) * stem_r * 0.96

            # Tangent direction moving up along the arc
            tx = side * (math.sin(rad))
            ty = math.cos(rad) * 0.96
            tang_ang = math.atan2(ty, tx)

            # Scale leaves subtly smaller toward top tip
            size_scale = 1.0 - idx * 0.055
            leaf_len = 11.5 * s * size_scale
            leaf_hw = 3.6 * s * size_scale

            # Outer leaf & inner leaf branching symmetrically off the stem
            outer_ang = tang_ang - side * math.radians(34)
            inner_ang = tang_ang + side * math.radians(28)

            outer_poly = _leaf_polygon(bx, by, outer_ang, leaf_len, leaf_hw)
            inner_poly = _leaf_polygon(bx, by, inner_ang, leaf_len * 0.88, leaf_hw * 0.92)
            draw.polygon(outer_poly, fill=bright)
            draw.polygon(inner_poly, fill=mid)

    # Small bottom tie accent uniting both stems
    tie_y = cy + int(round(stem_r * 0.96 * math.sin(math.radians(deg_start))))
    draw.ellipse(
        (cx - 3.2 * s, tie_y - 2.6 * s, cx + 3.2 * s, tie_y + 2.6 * s),
        fill=bright,
        outline=dark,
        width=max(1, int(s * 0.8)),
    )

    # 2. Central metallic medallion with subtle vertical gradient
    r_outer = int(round(21.5 * s))
    r_inner = int(round(17.5 * s))
    d_outer = r_outer * 2 + 1

    disc_mask = Image.new("L", (d_outer, d_outer), 0)
    disc_grad = Image.new("RGBA", (1, d_outer))
    disc_full = None
    try:
        ImageDraw.Draw(disc_mask).ellipse((0, 0, d_outer - 1, d_outer - 1), fill=255)
        gpx = disc_grad.load()
        for y in range(d_outer):
            t = y / max(1, d_outer - 1)
            # Subtle top highlight -> metallic mid -> warm deep bottom
            if t < 0.5:
                k = t * 2.0
                r = int(round(bright[0] + (mid[0] - bright[0]) * k))
                g = int(round(bright[1] + (mid[1] - bright[1]) * k))
                b = int(round(bright[2] + (mid[2] - bright[2]) * k))
            else:
                k = (t - 0.5) * 2.0
                r = int(round(mid[0] + (dark[0] - mid[0]) * k))
                g = int(round(mid[1] + (dark[1] - mid[1]) * k))
                b = int(round(mid[2] + (dark[2] - mid[2]) * k))
            gpx[0, y] = (r, g, b, 255)
        disc_full = disc_grad.resize((d_outer, d_outer), Image.Resampling.NEAREST)
        target.paste(disc_full, (cx - r_outer, cy - r_outer), disc_mask)
    finally:
        if disc_full is not None:
            disc_full.close()
        disc_grad.close()
        disc_mask.close()

    # Crisp rim highlights and recessed inner ring
    draw.ellipse(
        (cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer),
        outline=bright,
        width=max(1, int(round(1.4 * s))),
    )
    draw.ellipse(
        (cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner),
        outline=rim_shadow,
        width=max(1, int(round(1.2 * s))),
    )

    # 3. Slightly embossed rank numeral (700 bold)
    f_num = _load_font(int(round(26 * s)), weight="bold")
    num_txt = str(rank)
    bb = draw.textbbox((0, 0), num_txt, font=f_num)
    nw = bb[2] - bb[0]
    nh = bb[3] - bb[1]
    nx = int(round(cx - nw / 2 - bb[0]))
    ny = int(round(cy - nh / 2 - bb[1]))
    # Subtle lower bevel highlight composited via overlay so target alpha stays opaque
    emb_layer = Image.new("RGBA", (d_outer, d_outer), (0, 0, 0, 0))
    try:
        ed = ImageDraw.Draw(emb_layer)
        ex = nx - (cx - r_outer)
        ey = ny - (cy - r_outer)
        ed.text((ex, ey + max(1, int(round(0.9 * s)))), num_txt, font=f_num, fill=(*bright[:3], 170))
        target.alpha_composite(emb_layer, (cx - r_outer, cy - r_outer))
    finally:
        emb_layer.close()
    draw.text((nx, ny), num_txt, font=f_num, fill=num_dark)


# ==============================================================================
# PILL GRADIENT, NAMEPLATE FADE & LEFT ACCENT HELPERS
# ==============================================================================

def _fill_row_gradient(
    surface: Image.Image,
    top_rgb: tuple[int, int, int],
    bot_rgb: tuple[int, int, int],
) -> None:
    """Fill a row surface with a gentle vertical gradient using a 1px strip resize."""
    w, h = surface.size
    grad_1d = Image.new("RGBA", (1, h))
    grad_full = None
    try:
        px = grad_1d.load()
        for y in range(h):
            t = y / max(1, h - 1)
            r = int(round(top_rgb[0] + (bot_rgb[0] - top_rgb[0]) * t))
            g = int(round(top_rgb[1] + (bot_rgb[1] - top_rgb[1]) * t))
            b = int(round(top_rgb[2] + (bot_rgb[2] - top_rgb[2]) * t))
            px[0, y] = (r, g, b, 255)
        grad_full = grad_1d.resize((w, h), Image.Resampling.NEAREST)
        surface.paste(grad_full, (0, 0))
    finally:
        if grad_full is not None:
            grad_full.close()
        grad_1d.close()


def _smoothstep(edge0: float, edge1: float, x: float) -> float:
    t = max(0.0, min(1.0, (x - edge0) / max(1e-6, edge1 - edge0)))
    return t * t * (3.0 - 2.0 * t)


def _composite_nameplate_art(row_content: Image.Image, np_rgba: Image.Image) -> None:
    """Right-align Nameplate artwork preserving aspect ratio with a smooth left fade.

    Starts fading smoothly from around 34%–68% of the bar width and leaves the right
    side fully vibrant and free of any dark overlay.
    """
    row_w, row_h = row_content.size
    src_w, src_h = np_rgba.size
    if src_w <= 0 or src_h <= 0:
        raise ValueError(f"Invalid nameplate dimensions: {src_w}x{src_h}")

    # Scale proportionally to fill bar height
    scale = row_h / src_h
    new_w = max(1, int(round(src_w * scale)))
    new_h = row_h
    resized = np_rgba.resize((new_w, new_h), Image.Resampling.LANCZOS)
    try:
        if new_w >= row_w:
            # Crop from left so right-side hero artwork stays flush with right edge
            crop_x = new_w - row_w
            art_layer = resized.crop((crop_x, 0, new_w, row_h))
            paste_x = 0
        else:
            art_layer = resized.copy()
            paste_x = row_w - new_w

        aw, ah = art_layer.size
        alpha = art_layer.getchannel("A")
        fade_1d = Image.new("L", (aw, 1), 255)
        fade_full = None
        blended = None
        try:
            fpx = fade_1d.load()
            for lx in range(aw):
                # Global horizontal position inside the pill bar [0..1]
                gx = (paste_x + lx) / max(1, row_w - 1)
                fade = _smoothstep(NAMEPLATE_FADE_START, NAMEPLATE_FADE_END, gx)
                # Ensure a soft entry fade even when the artwork itself starts right of 0.34
                if paste_x > 0:
                    local_entry = _smoothstep(0.0, 0.28, lx / max(1, aw - 1))
                    fade *= local_entry
                fpx[lx, 0] = int(round(fade * 255))
            fade_full = fade_1d.resize((aw, ah), Image.Resampling.NEAREST)
            blended = ImageChops.multiply(alpha, fade_full)
            art_layer.putalpha(blended)
            row_content.alpha_composite(art_layer, (paste_x, 0))
        finally:
            if blended is not None:
                blended.close()
            if fade_full is not None:
                fade_full.close()
            fade_1d.close()
            alpha.close()
            art_layer.close()
    finally:
        resized.close()


def _composite_curved_left_accent(
    row_content: Image.Image,
    pill_mask: Image.Image,
    accent_rgb: tuple[int, int, int],
    thickness: int,
) -> None:
    """Draw a thin left-edge accent that hugs the exact inner curve of the pill bar."""
    row_w, row_h = row_content.size
    rad = row_h // 2
    inner_mask = Image.new("L", (row_w, row_h), 0)
    ring_mask = None
    accent_layer = Image.new("RGBA", (row_w, row_h), (*accent_rgb, 240))
    try:
        ImageDraw.Draw(inner_mask).rounded_rectangle(
            (thickness, 0, row_w + thickness, row_h - 1),
            radius=rad,
            fill=255,
        )
        ring_mask = ImageChops.subtract(pill_mask, inner_mask)
        row_content.paste(accent_layer, (0, 0), ring_mask)
    finally:
        accent_layer.close()
        if ring_mask is not None:
            ring_mask.close()
        inner_mask.close()


def _draw_level_pill(
    target: Image.Image,
    x: int,
    cy: int,
    level: int,
    s: int,
    palette_name: str | None,
    has_nameplate: bool,
    f_level: ImageFont.FreeTypeFont | ImageFont.ImageFont,
) -> None:
    """Draw a compact, fully rounded translucent Level pill right after the nickname.

    Uses alpha_composite so the pill bar underneath stays 100% opaque.
    """
    probe = ImageDraw.Draw(target)
    txt = f"Level {level:,}"
    tw = probe.textlength(txt, font=f_level)
    tbb = probe.textbbox((0, 0), "Ag", font=f_level)
    th = tbb[3] - tbb[1]

    pad_x = int(round(11 * s))
    pill_h = int(round(28 * s))
    pill_w = int(round(tw + pad_x * 2))
    pill_r = pill_h // 2

    x0 = x
    y0 = cy - pill_h // 2

    if has_nameplate and palette_name in NAMEPLATE_PALETTES:
        pr, pg, pb = NAMEPLATE_PALETTES[palette_name]
        # Brighten slightly so the translucent pill stays legible against dark charcoal
        fill = (
            min(255, pr + 46),
            min(255, pg + 46),
            min(255, pb + 52),
            128,
        )
        outline = (
            min(255, pr + 88),
            min(255, pg + 88),
            min(255, pb + 94),
            76,
        )
    else:
        fill = (255, 255, 255, 30)
        outline = (255, 255, 255, 36)

    overlay = Image.new("RGBA", (pill_w + 2, pill_h + 2), (0, 0, 0, 0))
    try:
        od = ImageDraw.Draw(overlay)
        od.rounded_rectangle(
            (0, 0, pill_w - 1, pill_h - 1),
            radius=pill_r,
            fill=fill,
            outline=outline,
            width=max(1, int(round(1.0 * s))),
        )
        tx = pad_x
        ty = int(round(pill_h / 2 - th / 2 - tbb[1]))
        od.text((tx, ty), txt, font=f_level, fill=TEXT_LEVEL)
        target.alpha_composite(overlay, (x0, y0))
    finally:
        overlay.close()


def _render_row_into_canvas(
    canvas: Image.Image,
    pad_x: int,
    y_cursor: int,
    row_w: int,
    row_h: int,
    s: int,
    entry: dict[str, Any],
) -> None:
    """Render a single pill-shaped bar + unclipped Avatar Decoration onto the transparent canvas."""
    rank = int(entry["rank"])
    uid = entry.get("user_id")
    is_medal = rank in (1, 2, 3)
    rad = row_h // 2  # Exact pill shape: corner radius = half bar height

    row_mask = Image.new("L", (row_w, row_h), 0)
    row_content = Image.new("RGBA", (row_w, row_h), (0, 0, 0, 0))
    row_pill = Image.new("RGBA", (row_w, row_h), (0, 0, 0, 0))
    try:
        ImageDraw.Draw(row_mask).rounded_rectangle((0, 0, row_w - 1, row_h - 1), radius=rad, fill=255)

        palette_name = (entry.get("nameplate_palette") or "").lower().strip() or None
        np_bytes: bytes | None = entry.get("nameplate_bytes")
        np_asset = entry.get("nameplate_asset")
        has_nameplate = False

        if palette_name in NAMEPLATE_PALETTES and np_bytes:
            tint = NAMEPLATE_PALETTES[palette_name]
            top_rgb = (
                int(ROW_TOP_RGB[0] * 0.48 + tint[0] * 0.52),
                int(ROW_TOP_RGB[1] * 0.48 + tint[1] * 0.52),
                int(ROW_TOP_RGB[2] * 0.48 + tint[2] * 0.52),
            )
            bot_rgb = (
                int(ROW_BOT_RGB[0] * 0.58 + tint[0] * 0.42),
                int(ROW_BOT_RGB[1] * 0.58 + tint[1] * 0.42),
                int(ROW_BOT_RGB[2] * 0.58 + tint[2] * 0.42),
            )
        else:
            top_rgb, bot_rgb = ROW_TOP_RGB, ROW_BOT_RGB

        _fill_row_gradient(row_content, top_rgb, bot_rgb)

        # Optional Discord Nameplate artwork (purely aesthetic, right-aligned, faded smoothly left)
        if np_bytes:
            np_buf = io.BytesIO(np_bytes)
            try:
                with Image.open(np_buf) as np_img:
                    fmt = np_img.format
                    iw, ih = np_img.size
                    if iw * ih > MAX_DECODED_PIXELS:
                        raise ValueError(f"Nameplate exceeds pixel limit: {iw}x{ih}")
                    try:
                        np_img.seek(0)
                    except EOFError:
                        pass
                    np_rgba = np_img.convert("RGBA")
                    try:
                        _composite_nameplate_art(row_content, np_rgba)
                    finally:
                        np_rgba.close()
                has_nameplate = True
                _np_log(f"uid={uid} rank=#{rank} render=OK ({iw}x{ih} {fmt}, palette={palette_name}, asset={np_asset})")
            except Exception as exc:
                _np_log(f"uid={uid} rank=#{rank} render=FAILED asset={np_asset} error={type(exc).__name__}: {exc}")
                _fill_row_gradient(row_content, ROW_TOP_RGB, ROW_BOT_RGB)
                has_nameplate = False
            finally:
                np_buf.close()

        # Subtle monochromatic grain (~2.4% opacity) clipped inside pill
        _apply_subtle_grain(row_content)

        # Thin curved left-edge accent stripe for ranks 1, 2, 3 following exact pill curvature
        if is_medal:
            _composite_curved_left_accent(row_content, row_mask, MEDAL_ACCENTS[rank], thickness=int(round(6.5 * s)))

        # Clip bar background, grain, Nameplate, and accent to the exact pill shape
        row_pill.paste(row_content, (0, 0), row_mask)

        # Composite pill onto transparent canvas
        canvas.alpha_composite(row_pill, (pad_x, y_cursor))

        # Foreground drawn directly on canvas so Avatar Decorations are never clipped by the pill edge
        draw = ImageDraw.Draw(canvas)
        cy = y_cursor + row_h // 2

        # A. Rank (identical alignment across all rows)
        rank_cx = RANK_CX * s
        if is_medal:
            _draw_medal_badge(canvas, rank_cx, cy, rank, s)
        else:
            rank_txt = f"#{rank}"
            r_size = 34 * s if len(rank_txt) <= 3 else (28 * s if len(rank_txt) == 4 else 24 * s)
            f_rank = _load_font(r_size, weight="semibold")
            bb = draw.textbbox((0, 0), rank_txt, font=f_rank)
            rx = int(round(rank_cx - (bb[2] - bb[0]) / 2 - bb[0]))
            ry = int(round(cy - (bb[3] - bb[1]) / 2 - bb[1]))
            draw.text((rx, ry), rank_txt, font=f_rank, fill=TEXT_PRIMARY)

        # B. Avatar (circularly clipped) & optional Avatar Decoration (unclipped)
        av_cx = AVATAR_CX * s
        av_d = (AVATAR_D_MEDAL if is_medal else AVATAR_D_STD) * s
        av_x = av_cx - av_d // 2
        av_y = cy - av_d // 2

        av_mask = Image.new("L", (av_d, av_d), 0)
        try:
            ImageDraw.Draw(av_mask).ellipse((0, 0, av_d - 1, av_d - 1), fill=255)
            pasted_av = False
            av_bytes: bytes | None = entry.get("avatar_bytes")
            if av_bytes:
                av_buf = io.BytesIO(av_bytes)
                try:
                    with Image.open(av_buf) as av_img:
                        if av_img.width * av_img.height <= MAX_DECODED_PIXELS:
                            av_rgba = av_img.convert("RGBA")
                            try:
                                av_fit = ImageOps.fit(av_rgba, (av_d, av_d), method=Image.Resampling.LANCZOS)
                                try:
                                    canvas.paste(av_fit, (av_x, av_y), av_mask)
                                    pasted_av = True
                                finally:
                                    av_fit.close()
                            finally:
                                av_rgba.close()
                except Exception:
                    pasted_av = False
                finally:
                    av_buf.close()

            if not pasted_av:
                fb_av = Image.new("RGBA", (av_d, av_d), (58, 62, 78, 255))
                try:
                    canvas.paste(fb_av, (av_x, av_y), av_mask)
                finally:
                    fb_av.close()

            deco_bytes: bytes | None = entry.get("decoration_bytes")
            if not deco_bytes:
                draw.ellipse(
                    (av_x, av_y, av_x + av_d - 1, av_y + av_d - 1),
                    outline=AVATAR_RIM,
                    width=max(2, int(round(1.5 * s))),
                )
        finally:
            av_mask.close()

        if entry.get("decoration_bytes"):
            deco_buf = io.BytesIO(entry["decoration_bytes"])
            try:
                with Image.open(deco_buf) as deco_img:
                    if deco_img.width * deco_img.height <= MAX_DECODED_PIXELS:
                        try:
                            deco_img.seek(0)
                        except EOFError:
                            pass
                        deco_size = int(round(av_d * DECO_SCALE))
                        deco_rgba = deco_img.convert("RGBA")
                        try:
                            deco_fit = deco_rgba.resize((deco_size, deco_size), Image.Resampling.LANCZOS)
                            try:
                                dx = av_cx - deco_size // 2
                                dy = cy - deco_size // 2
                                canvas.alpha_composite(deco_fit, (dx, dy))
                            finally:
                                deco_fit.close()
                        finally:
                            deco_rgba.close()
            except Exception:
                pass
            finally:
                deco_buf.close()

        # C. Nickname (700 bold) + inline Level pill (600 semibold) + Stats (500 medium)
        text_x = TEXT_X * s
        max_right_x = TEXT_MAX_RIGHT_X * s
        name_cy = cy - int(round(16 * s))
        stat_cy = cy + int(round(20 * s))

        level_val = int(entry["level"])
        f_level = _load_font(int(round(19 * s)), weight="semibold")
        level_txt = f"Level {level_val:,}"
        pill_pad_x = int(round(11 * s))
        pill_gap = int(round(12 * s))
        pill_w = int(round(draw.textlength(level_txt, font=f_level) + pill_pad_x * 2))

        max_name_w = max(80 * s, max_right_x - text_x - pill_gap - pill_w)
        f_name = _load_font(int(round(33 * s)), weight="bold")
        drawn_name_w = _draw_runs_return_width(
            draw,
            text_x,
            name_cy,
            str(entry.get("name", "Unknown User")),
            primary_font=f_name,
            size=int(round(33 * s)),
            fill=TEXT_PRIMARY,
            max_width=max_name_w,
            is_name=True,
        )

        # Level pill follows nickname naturally on the same line
        pill_x = int(round(text_x + drawn_name_w + pill_gap))
        _draw_level_pill(
            canvas,
            pill_x,
            name_cy,
            level_val,
            s,
            palette_name,
            has_nameplate=has_nameplate,
            f_level=f_level,
        )

        # Secondary stats (~8% smaller, weight 500 Medium)
        stat_size = int(round(24 * s))
        f_stat = _load_medium_font(stat_size)
        max_stat_w = max(100 * s, max_right_x - text_x)
        _draw_runs_return_width(
            draw,
            text_x,
            stat_cy,
            str(entry.get("stat_line", "")),
            primary_font=f_stat,
            size=stat_size,
            fill=TEXT_MUTED,
            max_width=max_stat_w,
            is_name=False,
        )
    finally:
        row_pill.close()
        row_content.close()
        row_mask.close()


def render_leaderboard_sync(entries: list[dict[str, Any]]) -> bytes:
    """Render the transparent, pill-shaped leaderboard PNG for the provided page entries."""
    s = SS
    row_heights = [ROW_H_MEDAL if int(e["rank"]) in (1, 2, 3) else ROW_H_STD for e in entries]
    total_h = OUTER_PAD_Y * 2 + sum(row_heights) + max(0, len(entries) - 1) * ROW_GAP

    cw = LB_WIDTH * s
    ch = max(140, total_h) * s
    row_w = ROW_W * s
    pad_x = OUTER_PAD_X * s
    y_cursor = OUTER_PAD_Y * s

    # Genuine alpha-transparent canvas
    canvas = Image.new("RGBA", (cw, ch), CANVAS_BG)
    try:
        for entry, rh_1x in zip(entries, row_heights):
            _render_row_into_canvas(canvas, pad_x, y_cursor, row_w, rh_1x * s, s, entry)
            y_cursor += (rh_1x + ROW_GAP) * s

        final_img = canvas.resize((LB_WIDTH, max(140, total_h)), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        try:
            final_img.save(out, format="PNG", optimize=True)
            return out.getvalue()
        finally:
            out.close()
            final_img.close()
    finally:
        canvas.close()


# ==============================================================================
# NAMEPLATE & COSMETIC RESOLUTION (SERVER OVERRIDE -> GLOBAL FALLBACK)
# ==============================================================================

def _normalize_palette_name(palette: Any) -> str | None:
    if palette is None:
        return None
    raw = getattr(palette, "name", None)
    if raw is None:
        raw = getattr(palette, "value", palette)
    name = str(raw).lower().strip()
    return name or None


def _extract_nameplate_from_dict(payload: Any) -> tuple[str | None, str | None]:
    """Extract (asset_path, palette) from a raw Discord API collectibles dict."""
    if not isinstance(payload, dict):
        return None, None
    np_obj = payload.get("nameplate")
    if isinstance(np_obj, dict):
        asset = np_obj.get("asset")
        palette = np_obj.get("palette")
        if asset:
            return str(asset).strip(), _normalize_palette_name(palette)
    # Direct nameplate object shape
    asset = payload.get("asset")
    if asset:
        return str(asset).strip(), _normalize_palette_name(payload.get("palette"))
    return None, None


def _extract_nameplate_info(obj: Any) -> tuple[str | None, str | None]:
    """Safely extract (asset_path, palette_name) from a discord.py Member/User or dict."""
    if obj is None:
        return None, None

    if isinstance(obj, dict):
        for key in ("guild_collectibles", "collectibles"):
            asset, pal = _extract_nameplate_from_dict(obj.get(key))
            if asset:
                return asset, pal
        user_sub = obj.get("user")
        if isinstance(user_sub, dict):
            asset, pal = _extract_nameplate_from_dict(user_sub.get("collectibles"))
            if asset:
                return asset, pal
        return None, None

    # Check guild-scoped override first, then global collectibles (and underlying _user if present)
    sources = [obj]
    inner_user = getattr(obj, "_user", None)
    if inner_user is not None and inner_user is not obj:
        sources.append(inner_user)

    for src in sources:
        for attr in ("guild_collectibles", "collectibles"):
            val = getattr(src, attr, None)
            if val is None:
                continue
            items = val if isinstance(val, (list, tuple)) else [val]
            for item in items:
                if item is None:
                    continue
                if isinstance(item, dict):
                    asset, pal = _extract_nameplate_from_dict(item)
                    if asset:
                        return asset, pal
                    continue
                # discord.py 2.7 Collectibles.nameplate or Collectible.asset
                np_obj = getattr(item, "nameplate", None)
                if np_obj is not None:
                    if isinstance(np_obj, dict):
                        asset = np_obj.get("asset")
                        palette = np_obj.get("palette")
                    else:
                        asset = getattr(np_obj, "asset", None)
                        palette = getattr(np_obj, "palette", None)
                    if asset:
                        return str(asset).strip(), _normalize_palette_name(palette)
                asset = getattr(item, "asset", None)
                if asset:
                    return str(asset).strip(), _normalize_palette_name(getattr(item, "palette", None))

    return None, None


def _build_nameplate_static_url(asset: str) -> str:
    """Resolve a Discord Nameplate directory path into its exact static.png CDN URL.

    Preserves the full directory path verbatim (including repeated segments like
    ``nameplates/nameplates/twilight/``) and always selects ``static.png``.
    """
    raw = str(asset).strip()
    if raw.startswith(("http://", "https://")):
        if raw.endswith("/asset.webm"):
            return raw[: -len("/asset.webm")] + "/static.png"
        return raw

    clean = raw.lstrip("/")
    if clean.endswith("/asset.webm"):
        clean = clean[: -len("/asset.webm")] + "/"
    elif clean == "asset.webm":
        clean = ""

    if clean.startswith("assets/"):
        path = clean
    elif clean.startswith("collectibles/"):
        path = f"assets/{clean}"
    else:
        path = f"assets/collectibles/{clean}"

    if not path.endswith((".png", ".webp", ".jpg", ".jpeg")):
        if not path.endswith("/"):
            path = f"{path}/"
        path = f"{path}static.png"
    return f"{DISCORD_CDN_BASE}/{path}"


def _verify_image_bytes(data: bytes) -> tuple[bool, str]:
    """Verify downloaded bytes actually decode as a supported image within pixel limits."""
    buf = io.BytesIO(data)
    try:
        with Image.open(buf) as im:
            fmt = (im.format or "UNKNOWN").upper()
            w, h = im.size
            if w <= 0 or h <= 0:
                return False, f"invalid_dimensions={w}x{h}"
            if w * h > MAX_DECODED_PIXELS:
                return False, f"exceeds_pixel_limit={w}x{h}"
            im.load()
            return True, f"OK ({w}x{h} {fmt})"
    except Exception as exc:
        return False, f"decode_error={type(exc).__name__}: {exc}"
    finally:
        buf.close()


async def _fetch_nameplate_bytes(asset_path: str, uid: int | None = None) -> bytes | None:
    """Download and verify a static Nameplate PNG with deduplication and bounded LRU cache.

    Never caches failed downloads or undecodable payloads.
    """
    url = _build_nameplate_static_url(asset_path)
    cache_key = f"np:static:{url}"
    cached = _nameplate_cache.get(cache_key)
    if cached is not None:
        _np_log(f"uid={uid} asset={asset_path!r} url={url} cache=HIT ({len(cached[0])}B)")
        return cached[0]

    existing = _inflight_nameplates.get(cache_key)
    if existing is not None:
        data, _status = await existing
        return data

    async def _download() -> tuple[bytes | None, str]:
        try:
            async with _net_semaphore:
                timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT_SECONDS)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(url) as resp:
                        status = resp.status
                        ctype = (resp.headers.get("Content-Type") or "").lower()
                        if status != 200:
                            msg = f"http_status={status} content_type={ctype!r}"
                            _np_log(f"uid={uid} asset={asset_path!r} url={url} download=FAILED ({msg})")
                            return None, msg
                        if not any(t in ctype for t in ("image/png", "image/webp", "image/jpeg")):
                            msg = f"unsupported_content_type={ctype!r} http_status={status}"
                            _np_log(f"uid={uid} asset={asset_path!r} url={url} download=FAILED ({msg})")
                            return None, msg
                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in resp.content.iter_chunked(32768):
                            total += len(chunk)
                            if total > MAX_ASSET_DOWNLOAD_BYTES:
                                msg = f"exceeds_byte_limit>{MAX_ASSET_DOWNLOAD_BYTES}"
                                _np_log(f"uid={uid} asset={asset_path!r} url={url} download=FAILED ({msg})")
                                return None, msg
                            chunks.append(chunk)
                        data = b"".join(chunks)
                        if not data:
                            _np_log(f"uid={uid} asset={asset_path!r} url={url} download=FAILED (empty_body)")
                            return None, "empty_body"
                        ok, decode_info = _verify_image_bytes(data)
                        if not ok:
                            _np_log(
                                f"uid={uid} asset={asset_path!r} url={url} "
                                f"http={status} ctype={ctype!r} bytes={len(data)} decode=FAILED ({decode_info})"
                            )
                            return None, decode_info
                        _nameplate_cache.set(cache_key, data)
                        _np_log(
                            f"uid={uid} asset={asset_path!r} url={url} "
                            f"http={status} ctype={ctype!r} bytes={len(data)} decode={decode_info}"
                        )
                        return data, decode_info
        except Exception as exc:
            msg = f"exception={type(exc).__name__}: {exc}"
            _np_log(f"uid={uid} asset={asset_path!r} url={url} download=ERROR ({msg})")
            return None, msg
        finally:
            _inflight_nameplates.pop(cache_key, None)

    task = asyncio.create_task(_download())
    _inflight_nameplates[cache_key] = task
    data, _ = await task
    return data


async def _fetch_raw_nameplate_rest(
    bot: discord.Client | None,
    guild_id: int,
    uid: int,
) -> tuple[str | None, str | None, str]:
    """Fetch raw Member and User payloads via Discord Bot REST API to read collectibles.nameplate."""
    if bot is None or not hasattr(bot, "http"):
        return None, None, "no_bot_http"

    # 1. Official guild member REST endpoint (includes guild collectibles + nested user.collectibles)
    try:
        async with _net_semaphore:
            member_payload = await bot.http.get_member(guild_id, uid)
        if isinstance(member_payload, dict):
            asset, pal = _extract_nameplate_from_dict(member_payload.get("collectibles"))
            if asset:
                return asset, pal, "rest_member_guild"
            user_sub = member_payload.get("user")
            if isinstance(user_sub, dict):
                asset, pal = _extract_nameplate_from_dict(user_sub.get("collectibles"))
                if asset:
                    return asset, pal, "rest_member_user"
                raw_col = user_sub.get("collectibles")
            else:
                raw_col = member_payload.get("collectibles")
            _np_log(
                f"uid={uid} rest_get_member ok but no nameplate "
                f"(member.collectibles={member_payload.get('collectibles')!r}, user.collectibles={raw_col!r})"
            )
    except Exception as exc:
        _np_log(f"uid={uid} rest_get_member error={type(exc).__name__}: {exc}")

    # 2. Official global user REST endpoint fallback
    try:
        async with _net_semaphore:
            user_payload = await bot.http.get_user(uid)
        if isinstance(user_payload, dict):
            asset, pal = _extract_nameplate_from_dict(user_payload.get("collectibles"))
            if asset:
                return asset, pal, "rest_user"
            _np_log(f"uid={uid} rest_get_user ok but no nameplate (collectibles={user_payload.get('collectibles')!r})")
    except Exception as exc:
        _np_log(f"uid={uid} rest_get_user error={type(exc).__name__}: {exc}")

    return None, None, "missing_after_rest"


async def _resolve_nameplate_metadata(
    guild: discord.Guild,
    uid: int,
    member: discord.Member | None,
    user: discord.abc.User | None,
    bot: discord.Client | None,
) -> tuple[str | None, str | None, str]:
    """Resolve (asset, palette, source) checking cache, member, user, then fresh Discord REST API."""
    # Cached successful metadata lookup only (never cache missing/failed results during debugging)
    now = time.monotonic()
    meta_hit = _nameplate_meta_cache.get(uid)
    if meta_hit is not None:
        exp, m_asset, m_pal, m_src = meta_hit
        if exp > now and m_asset:
            return m_asset, m_pal, f"meta_cache:{m_src}"
        _nameplate_meta_cache.pop(uid, None)

    asset, pal = _extract_nameplate_info(member)
    if asset:
        _nameplate_meta_cache[uid] = (now + LB_CACHE_TTL_SECONDS, asset, pal, "cached_member")
        return asset, pal, "cached_member"

    if user is not None and user is not member:
        asset, pal = _extract_nameplate_info(user)
        if asset:
            _nameplate_meta_cache[uid] = (now + LB_CACHE_TTL_SECONDS, asset, pal, "cached_user")
            return asset, pal, "cached_user"

    # Also check bot.get_user(uid) separately even if cached member exists
    if bot is not None:
        global_user = bot.get_user(uid)
        if global_user is not None and global_user is not member and global_user is not user:
            asset, pal = _extract_nameplate_info(global_user)
            if asset:
                _nameplate_meta_cache[uid] = (now + LB_CACHE_TTL_SECONDS, asset, pal, "cached_bot_user")
                return asset, pal, "cached_bot_user"

    # Fresh official Discord Bot REST API fallback when cached objects lack collectibles
    asset, pal, src = await _fetch_raw_nameplate_rest(bot, guild.id, uid)
    if asset:
        _nameplate_meta_cache[uid] = (now + LB_CACHE_TTL_SECONDS, asset, pal, src)
        if len(_nameplate_meta_cache) > 512:
            # Simple bound eviction of oldest entries
            oldest = sorted(_nameplate_meta_cache.items(), key=lambda kv: kv[1][0])[:128]
            for k, _ in oldest:
                _nameplate_meta_cache.pop(k, None)
        return asset, pal, src

    return None, None, src


async def _resolve_entry_cosmetics(
    guild: discord.Guild,
    uid: int,
    bot: discord.Client | None,
) -> dict[str, Any]:
    """Resolve avatar, optional avatar decoration (respecting prefs), and nameplate bytes."""
    member = guild.get_member(uid)
    user = member or (bot.get_user(uid) if bot is not None else None)

    # Check existing Rank Card preference for hiding avatar decorations
    show_deco = True
    try:
        prefs = await get_card_prefs(uid)
        show_deco = bool(prefs.get("show_avatar_decoration", True))
    except Exception:
        show_deco = True

    avatar_bytes: bytes | None = None
    deco_bytes: bytes | None = None
    np_bytes: bytes | None = None
    np_palette: str | None = None
    np_asset: str | None = None

    # 1. Avatar (server avatar -> global avatar -> default avatar)
    av_asset = getattr(member, "display_avatar", None) or getattr(user, "display_avatar", None)
    if av_asset is not None:
        av_key = f"avatar:{uid}:{av_asset.key}"
        avatar_bytes, _ = await _fetch_asset_cached(
            av_asset, av_key, size=256, format_name="png", extract_color=False
        )

    # 2. Avatar Decoration (server-specific -> global, respecting user toggle)
    if show_deco:
        deco_asset = (
            getattr(member, "guild_avatar_decoration", None)
            or getattr(member, "avatar_decoration", None)
            or getattr(user, "avatar_decoration", None)
        )
        if deco_asset is not None:
            deco_key = f"deco:{uid}:{deco_asset.key}"
            deco_bytes, _ = await _fetch_asset_cached(
                deco_asset, deco_key, format_name="png", extract_color=False
            )

    # 3. Discord Nameplate (server-specific -> global -> fresh Discord Bot REST API)
    np_asset, np_palette, np_src = await _resolve_nameplate_metadata(guild, uid, member, user, bot)
    if np_asset:
        np_url = _build_nameplate_static_url(np_asset)
        _np_log(f"uid={uid} found=YES source={np_src} palette={np_palette} asset={np_asset!r} url={np_url}")
        np_bytes = await _fetch_nameplate_bytes(np_asset, uid=uid)
    else:
        _np_log(f"uid={uid} found=NO source={np_src}")

    return {
        "avatar_bytes": avatar_bytes,
        "decoration_bytes": deco_bytes,
        "nameplate_bytes": np_bytes,
        "nameplate_palette": np_palette,
        "nameplate_asset": np_asset,
    }


async def generate_leaderboard_png(
    guild: discord.Guild,
    raw_entries: list[dict[str, Any]],
    bot: discord.Client | None = None,
) -> bytes | None:
    """Resolve cosmetics for visible page rows concurrently (bounded) and render PNG bytes."""
    if not raw_entries:
        return None

    async def _enrich(item: dict[str, Any]) -> dict[str, Any]:
        cosmetics = await _resolve_entry_cosmetics(guild, int(item["user_id"]), bot)
        return {**item, **cosmetics}

    enriched: list[dict[str, Any]] = []
    try:
        enriched = await asyncio.gather(*(_enrich(e) for e in raw_entries))
        return await _run_image_job(render_leaderboard_sync, enriched)
    except Exception as exc:
        _np_log(f"generate_leaderboard_png FAILED: {type(exc).__name__}: {exc}")
        return None
    finally:
        for e in enriched:
            e["avatar_bytes"] = None
            e["decoration_bytes"] = None
            e["nameplate_bytes"] = None
        enriched.clear()

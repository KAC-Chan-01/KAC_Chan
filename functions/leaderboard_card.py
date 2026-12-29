"""Dark leaderboard PNG renderer matching the supplied Discord leaderboard design.

Reuses fonts, Unicode fallback helpers, asset caching, and the single-worker
render executor from ``functions.rank_card`` without altering the Rank Card design.
"""

from __future__ import annotations

import asyncio
import io
import math
import os
import re
from pathlib import Path
from typing import Any

import aiohttp
import discord
from PIL import Image, ImageDraw, ImageOps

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
ROW_H_MEDAL = 122
ROW_H_STD = 106
ROW_RADIUS = 22

RANK_CX = 74
AVATAR_CX = 180
TEXT_X = 252
LEVEL_RIGHT_X = 990

AVATAR_D_MEDAL = 96
AVATAR_D_STD = 86

CANVAS_BG = (21, 22, 29, 255)       # #15161D
ROW_TOP_RGB = (36, 38, 47)          # #24262F
ROW_BOT_RGB = (27, 29, 37)          # #1B1D25
ROW_OUTLINE = (255, 255, 255, 34)   # Subtle 1.5px translucent white outline

TEXT_PRIMARY = (247, 247, 252, 255)  # #F7F7FC
TEXT_MUTED = (195, 197, 211, 255)    # #C3C5D3
AVATAR_RIM = (255, 255, 255, 48)

MEDAL_ACCENTS: dict[int, tuple[int, int, int]] = {
    1: (247, 198, 83),   # Gold #F7C653
    2: (207, 218, 233),  # Silver #CFDAE9
    3: (228, 152, 100),  # Bronze #E49864
}

# Known Discord NameplatePalette colors -> subtle base tint RGB
NAMEPLATE_PALETTES: dict[str, tuple[int, int, int]] = {
    "crimson": (110, 26, 40),
    "berry": (112, 34, 78),
    "sky": (34, 84, 126),
    "teal": (24, 92, 96),
    "forest": (32, 86, 52),
    "bubble_gum": (132, 58, 104),
    "violet": (68, 38, 118),
    "cobalt": (32, 54, 118),
    "clover": (42, 96, 56),
    "lemon": (118, 100, 32),
    "white": (90, 94, 110),
}

# Horizontal dark scrim stops over Nameplates: (fraction_x, opacity)
NAMEPLATE_SCRIM_STOPS = (
    (0.00, 0.95),
    (0.35, 0.80),
    (0.60, 0.20),
    (0.75, 0.10),
    (1.00, 0.80),
)

DISCORD_CDN_BASE = "https://cdn.discordapp.com"
MAX_ASSET_DOWNLOAD_BYTES = 4 * 1024 * 1024  # 4 MB safety cap
MAX_DECODED_PIXELS = 4096 * 4096            # Decompression bomb guard
DOWNLOAD_TIMEOUT_SECONDS = 6.0
LB_NAMEPLATE_CACHE_BYTES = max(1024 * 1024, int(os.getenv("LB_NAMEPLATE_CACHE_BYTES", str(16 * 1024 * 1024))))
LB_CACHE_TTL_SECONDS = max(10.0, float(os.getenv("LB_CACHE_TTL_SECONDS", "300")))
MAX_NET_CONCURRENCY = 4

_nameplate_cache = _AssetCache(LB_NAMEPLATE_CACHE_BYTES, LB_CACHE_TTL_SECONDS)
_inflight_nameplates: dict[str, asyncio.Task[bytes | None]] = {}
_net_semaphore = asyncio.Semaphore(MAX_NET_CONCURRENCY)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def get_leaderboard_cache_stats() -> dict:
    """Lightweight diagnostic stats for the leaderboard nameplate cache."""
    return {
        "nameplates": _nameplate_cache.stats(),
        "inflight_nameplates": len(_inflight_nameplates),
    }


def _interpolate_scrim_alpha(t: float) -> float:
    t = max(0.0, min(1.0, t))
    for i in range(len(NAMEPLATE_SCRIM_STOPS) - 1):
        t0, a0 = NAMEPLATE_SCRIM_STOPS[i]
        t1, a1 = NAMEPLATE_SCRIM_STOPS[i + 1]
        if t0 <= t <= t1:
            local = (t - t0) / max(1e-6, t1 - t0)
            return a0 + (a1 - a0) * local
    return 0.80


def _clean_display_name(name: str) -> str:
    cleaned = _CONTROL_CHAR_RE.sub("", name or "").strip()
    return _normalize_display_text(cleaned) if cleaned else "Unknown User"


def _draw_runs_left(
    draw: ImageDraw.ImageDraw,
    x: int,
    cy: int,
    text: str,
    base_size: int,
    min_size: int,
    weight: str,
    fill: tuple[int, int, int, int],
    max_width: int,
) -> None:
    """Draw left-aligned, vertically centered text with auto-shrink and ellipsis."""
    clean = _clean_display_name(text) if weight == "bold" else _normalize_display_text(text)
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
        ellipsis = "…"
        ell_w = draw.textlength(ellipsis, font=primary)
        while items and _measure_runs(draw, items) + ell_w > max_width:
            items.pop()
        items.append((ellipsis, primary))

    bbox = draw.textbbox((0, 0), "Ag", font=primary)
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
        draw.text((int(round(cx)), y), "".join(run_chars), font=run_font, fill=fill)


# ==============================================================================
# VECTOR MEDAL ICONS (RANKS 1, 2, 3) WITH LAUREL WREATHS
# ==============================================================================

def _draw_medal_badge(
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    rank: int,
    s: int,
) -> None:
    """Draw crisp gold/silver/bronze laurel wreath medal containing the numeral."""
    accent = MEDAL_ACCENTS[rank]
    bright = (
        min(255, accent[0] + 28),
        min(255, accent[1] + 26),
        min(255, accent[2] + 22),
        255,
    )
    dark = (
        max(0, int(accent[0] * 0.45)),
        max(0, int(accent[1] * 0.45)),
        max(0, int(accent[2] * 0.45)),
        255,
    )
    num_color = (22, 20, 26, 255)

    # Laurel leaves flanking left & right arcs
    wreath_r = 36 * s
    for side in (-1, 1):
        for deg in (130, 152, 174, 196, 218, 240):
            rad_ang = math.radians(deg)
            lx = cx + side * (-math.cos(rad_ang) * wreath_r)
            ly = cy + math.sin(rad_ang) * wreath_r * 0.92
            lr_x = 9 * s
            lr_y = 5.2 * s
            draw.ellipse(
                (lx - lr_x, ly - lr_y, lx + lr_x, ly + lr_y),
                fill=(*accent, 235),
            )
        # Small stem accent connecting bottom leaves
        stem_pts = [
            (cx + side * int(10 * s), cy + int(31 * s)),
            (cx + side * int(24 * s), cy + int(24 * s)),
        ]
        draw.line(stem_pts, fill=bright, width=max(2, int(2.2 * s)))

    # Center medal disc
    r_outer = 25 * s
    r_inner = 20 * s
    draw.ellipse((cx - r_outer, cy - r_outer, cx + r_outer, cy + r_outer), fill=(*accent, 255), outline=bright, width=max(2, int(2 * s)))
    draw.ellipse((cx - r_inner, cy - r_inner, cx + r_inner, cy + r_inner), outline=dark, width=max(1, int(1.6 * s)))

    # Crisp numeral centered in medal
    f_num = _load_font(31 * s, weight="bold")
    num_txt = str(rank)
    bb = draw.textbbox((0, 0), num_txt, font=f_num)
    nw = bb[2] - bb[0]
    nh = bb[3] - bb[1]
    nx = int(round(cx - nw / 2 - bb[0]))
    ny = int(round(cy - nh / 2 - bb[1]))
    draw.text((nx, ny), num_txt, font=f_num, fill=num_color)


# ==============================================================================
# ROW GRADIENT, NAMEPLATE & SCRIM HELPERS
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


def _composite_nameplate_scrim(surface: Image.Image) -> None:
    """Smooth horizontal dark overlay protecting nickname (left) and level (right)."""
    w, h = surface.size
    scrim_1d = Image.new("RGBA", (w, 1))
    scrim_full = None
    try:
        px = scrim_1d.load()
        for x in range(w):
            t = x / max(1, w - 1)
            alpha = int(round(_interpolate_scrim_alpha(t) * 255))
            px[x, 0] = (18, 19, 27, alpha)
        scrim_full = scrim_1d.resize((w, h), Image.Resampling.NEAREST)
        surface.alpha_composite(scrim_full)
    finally:
        if scrim_full is not None:
            scrim_full.close()
        scrim_1d.close()


def _render_row_surface(
    row_w: int,
    row_h: int,
    s: int,
    entry: dict[str, Any],
    reserved_right_w: int,
) -> Image.Image:
    """Render a single leaderboard row surface at 2x supersampled resolution."""
    rank = int(entry["rank"])
    is_medal = rank in (1, 2, 3)
    rad = ROW_RADIUS * s

    row_mask = Image.new("L", (row_w, row_h), 0)
    row_content = Image.new("RGBA", (row_w, row_h), (0, 0, 0, 0))
    row_out = Image.new("RGBA", (row_w, row_h), (0, 0, 0, 0))
    try:
        ImageDraw.Draw(row_mask).rounded_rectangle((0, 0, row_w - 1, row_h - 1), radius=rad, fill=255)

        # Base fill: subtle palette tint if nameplate equipped, else neutral charcoal gradient
        palette_name = entry.get("nameplate_palette")
        np_bytes: bytes | None = entry.get("nameplate_bytes")
        if np_bytes and palette_name in NAMEPLATE_PALETTES:
            tint = NAMEPLATE_PALETTES[palette_name]
            top_rgb = (
                int(ROW_TOP_RGB[0] * 0.55 + tint[0] * 0.45),
                int(ROW_TOP_RGB[1] * 0.55 + tint[1] * 0.45),
                int(ROW_TOP_RGB[2] * 0.55 + tint[2] * 0.45),
            )
            bot_rgb = (
                int(ROW_BOT_RGB[0] * 0.65 + tint[0] * 0.35),
                int(ROW_BOT_RGB[1] * 0.65 + tint[1] * 0.35),
                int(ROW_BOT_RGB[2] * 0.65 + tint[2] * 0.35),
            )
        else:
            top_rgb, bot_rgb = ROW_TOP_RGB, ROW_BOT_RGB

        _fill_row_gradient(row_content, top_rgb, bot_rgb)

        # Optional Discord Nameplate artwork (clipped to row, center-right composition)
        if np_bytes:
            np_buf = io.BytesIO(np_bytes)
            try:
                with Image.open(np_buf) as np_img:
                    if np_img.width * np_img.height <= MAX_DECODED_PIXELS:
                        try:
                            np_img.seek(0)
                        except EOFError:
                            pass
                        np_rgba = np_img.convert("RGBA")
                        try:
                            # Fit preserving aspect ratio, biased slightly right so artwork sits center-right
                            np_fit = ImageOps.fit(
                                np_rgba,
                                (row_w, row_h),
                                method=Image.Resampling.LANCZOS,
                                centering=(0.72, 0.5),
                            )
                            try:
                                row_content.alpha_composite(np_fit)
                            finally:
                                np_fit.close()
                        finally:
                            np_rgba.close()
                _composite_nameplate_scrim(row_content)
            except Exception:
                # Corrupt or unsupported nameplate falls back to clean default row
                _fill_row_gradient(row_content, ROW_TOP_RGB, ROW_BOT_RGB)
            finally:
                np_buf.close()

        # Narrow curved left-edge accent stripe for ranks 1, 2, 3
        if is_medal:
            accent = MEDAL_ACCENTS[rank]
            stripe = Image.new("RGBA", (row_w, row_h), (0, 0, 0, 0))
            try:
                sdraw = ImageDraw.Draw(stripe)
                sdraw.rectangle((0, 0, 12 * s, row_h), fill=(*accent, 255))
                row_content.alpha_composite(stripe)
            finally:
                stripe.close()

        # Clip row content + nameplate + left accent to rounded rectangle
        row_out.paste(row_content, (0, 0), row_mask)

        # Foreground layer (rank, avatar, decoration, text, level) drawn above artwork
        draw = ImageDraw.Draw(row_out)
        cy = row_h // 2

        # A. Rank (offset relative to row_x0 = OUTER_PAD_X)
        local_rank_cx = (RANK_CX - OUTER_PAD_X) * s
        if is_medal:
            _draw_medal_badge(draw, local_rank_cx, cy, rank, s)
        else:
            rank_txt = f"#{rank}"
            r_size = 38 * s if len(rank_txt) <= 3 else (31 * s if len(rank_txt) == 4 else 26 * s)
            f_rank = _load_font(r_size, weight="bold")
            bb = draw.textbbox((0, 0), rank_txt, font=f_rank)
            rx = int(round(local_rank_cx - (bb[2] - bb[0]) / 2 - bb[0]))
            ry = int(round(cy - (bb[3] - bb[1]) / 2 - bb[1]))
            draw.text((rx, ry), rank_txt, font=f_rank, fill=TEXT_PRIMARY)

        # B. Avatar & optional Avatar Decoration
        local_av_cx = (AVATAR_CX - OUTER_PAD_X) * s
        av_d = (AVATAR_D_MEDAL if is_medal else AVATAR_D_STD) * s
        av_x = local_av_cx - av_d // 2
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
                                    row_out.paste(av_fit, (av_x, av_y), av_mask)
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
                    row_out.paste(fb_av, (av_x, av_y), av_mask)
                finally:
                    fb_av.close()

            # Optional thin muted rim on undecorated avatars
            deco_bytes: bytes | None = entry.get("decoration_bytes")
            if not deco_bytes:
                draw.ellipse(
                    (av_x, av_y, av_x + av_d - 1, av_y + av_d - 1),
                    outline=AVATAR_RIM,
                    width=max(2, int(round(1.6 * s))),
                )
        finally:
            av_mask.close()

        # Unclipped transparent Avatar Decoration centered over avatar
        if entry.get("decoration_bytes"):
            deco_buf = io.BytesIO(entry["decoration_bytes"])
            try:
                with Image.open(deco_buf) as deco_img:
                    if deco_img.width * deco_img.height <= MAX_DECODED_PIXELS:
                        try:
                            deco_img.seek(0)
                        except EOFError:
                            pass
                        deco_size = int(round(av_d * 1.18))
                        deco_rgba = deco_img.convert("RGBA")
                        try:
                            deco_fit = deco_rgba.resize((deco_size, deco_size), Image.Resampling.LANCZOS)
                            try:
                                dx = local_av_cx - deco_size // 2
                                dy = cy - deco_size // 2
                                row_out.alpha_composite(deco_fit, (dx, dy))
                            finally:
                                deco_fit.close()
                        finally:
                            deco_rgba.close()
            except Exception:
                pass
            finally:
                deco_buf.close()

        # C. Right-aligned Level (drawn after reserving width so names never collide)
        local_level_right = (LEVEL_RIGHT_X - OUTER_PAD_X) * s
        f_level = _load_font(34 * s, weight="bold")
        level_txt = f"Level {int(entry['level']):,}"
        lw = draw.textlength(level_txt, font=f_level)
        lbb = draw.textbbox((0, 0), "Ag", font=f_level)
        ly = int(round(cy - (lbb[3] - lbb[1]) / 2 - lbb[1]))
        draw.text((int(round(local_level_right - lw)), ly), level_txt, font=f_level, fill=TEXT_PRIMARY)

        # D. Identity & Statistics
        local_text_x = (TEXT_X - OUTER_PAD_X) * s
        max_text_w = max(80 * s, local_level_right - reserved_right_w - 22 * s - local_text_x)
        name_cy = cy - int(round(19 * s))
        stat_cy = cy + int(round(22 * s))

        _draw_runs_left(
            draw,
            local_text_x,
            name_cy,
            str(entry.get("name", "Unknown User")),
            base_size=35 * s,
            min_size=24 * s,
            weight="bold",
            fill=TEXT_PRIMARY,
            max_width=max_text_w,
        )
        _draw_runs_left(
            draw,
            local_text_x,
            stat_cy,
            str(entry.get("stat_line", "")),
            base_size=26 * s,
            min_size=19 * s,
            weight="semibold",
            fill=TEXT_MUTED,
            max_width=max_text_w,
        )

        # Row border drawn LAST on top
        draw.rounded_rectangle(
            (0, 0, row_w - 1, row_h - 1),
            radius=rad,
            outline=ROW_OUTLINE,
            width=max(2, int(round(1.5 * s))),
        )
        return row_out.copy()
    finally:
        row_out.close()
        row_content.close()
        row_mask.close()


def render_leaderboard_sync(entries: list[dict[str, Any]]) -> bytes:
    """Render the vertical dark leaderboard PNG for the provided page entries."""
    s = SS
    row_heights = [ROW_H_MEDAL if int(e["rank"]) in (1, 2, 3) else ROW_H_STD for e in entries]
    total_h = OUTER_PAD_Y * 2 + sum(row_heights) + max(0, len(entries) - 1) * ROW_GAP

    cw = LB_WIDTH * s
    ch = max(140, total_h) * s
    row_w = ROW_W * s
    pad_x = OUTER_PAD_X * s
    y_cursor = OUTER_PAD_Y * s

    canvas = Image.new("RGBA", (cw, ch), CANVAS_BG)
    try:
        # Reserve space for the widest level string on this page before truncating names
        probe = ImageDraw.Draw(canvas)
        f_level = _load_font(34 * s, weight="bold")
        reserved_right_w = max(
            (int(math.ceil(probe.textlength(f"Level {int(e['level']):,}", font=f_level))) for e in entries),
            default=int(120 * s),
        )

        for entry, rh_1x in zip(entries, row_heights):
            row_img = _render_row_surface(row_w, rh_1x * s, s, entry, reserved_right_w)
            try:
                canvas.alpha_composite(row_img, (pad_x, y_cursor))
            finally:
                row_img.close()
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

def _extract_nameplate_info(obj: Any) -> tuple[str | None, str | None]:
    """Safely extract (asset_path_or_url, palette_name) from a discord.py 2.7+ Member/User."""
    if obj is None:
        return None, None

    # Check both direct collectibles list/object and guild-scoped fields
    candidates = []
    for attr in ("guild_collectibles", "collectibles"):
        val = getattr(obj, attr, None)
        if val is not None:
            candidates.append(val)

    for col in candidates:
        items = col if isinstance(col, (list, tuple)) else [col]
        for item in items:
            if item is None:
                continue
            # discord.py 2.7 Collectible with .nameplate or direct asset/palette
            np_obj = getattr(item, "nameplate", item)
            asset = getattr(np_obj, "asset", None)
            palette = getattr(np_obj, "palette", None)
            if asset is None and isinstance(np_obj, dict):
                asset = np_obj.get("asset")
                palette = np_obj.get("palette")
            if asset:
                asset_str = str(asset).strip()
                pal_str = str(getattr(palette, "name", palette) or "").lower().strip() or None
                if asset_str:
                    return asset_str, pal_str

    return None, None


def _build_nameplate_static_url(asset: str) -> str:
    """Resolve a collectible asset path into Discord's verified static PNG CDN URL."""
    if asset.startswith(("http://", "https://")):
        return asset
    clean = asset.lstrip("/")
    if not clean.startswith("assets/"):
        clean = f"assets/collectibles/{clean}"
    if not clean.endswith((".png", ".webp", ".jpg", ".jpeg")):
        if not clean.endswith("/"):
            clean = f"{clean}/"
        clean = f"{clean}static.png"
    return f"{DISCORD_CDN_BASE}/{clean}"


async def _fetch_nameplate_bytes(asset_path: str) -> bytes | None:
    """Download a static Nameplate PNG with byte cap, timeout, deduplication, and LRU cache."""
    url = _build_nameplate_static_url(asset_path)
    cache_key = f"np:static:{url}"
    cached = _nameplate_cache.get(cache_key)
    if cached is not None:
        return cached[0]

    existing = _inflight_nameplates.get(cache_key)
    if existing is not None:
        return await existing

    async def _download() -> bytes | None:
        try:
            async with _net_semaphore:
                timeout = aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT_SECONDS)
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    async with session.get(url) as resp:
                        if resp.status != 200:
                            return None
                        ctype = (resp.headers.get("Content-Type") or "").lower()
                        if not any(t in ctype for t in ("image/png", "image/webp", "image/jpeg")):
                            return None
                        chunks: list[bytes] = []
                        total = 0
                        async for chunk in resp.content.iter_chunked(32768):
                            total += len(chunk)
                            if total > MAX_ASSET_DOWNLOAD_BYTES:
                                return None
                            chunks.append(chunk)
                        data = b"".join(chunks)
                        if data:
                            _nameplate_cache.set(cache_key, data)
                        return data or None
        except Exception:
            return None
        finally:
            _inflight_nameplates.pop(cache_key, None)

    task = asyncio.create_task(_download())
    _inflight_nameplates[cache_key] = task
    return await task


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

    # 3. Discord Nameplate (server-specific -> global)
    np_asset, np_palette = _extract_nameplate_info(member)
    if not np_asset and user is not None and user is not member:
        np_asset, np_palette = _extract_nameplate_info(user)
    if np_asset:
        np_bytes = await _fetch_nameplate_bytes(np_asset)

    return {
        "avatar_bytes": avatar_bytes,
        "decoration_bytes": deco_bytes,
        "nameplate_bytes": np_bytes,
        "nameplate_palette": np_palette,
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
    except Exception:
        return None
    finally:
        for e in enriched:
            e["avatar_bytes"] = None
            e["decoration_bytes"] = None
            e["nameplate_bytes"] = None
        enriched.clear()

import asyncio
import colorsys
import hashlib
import io
import os
import time
from pathlib import Path

import discord
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps

from functions.database import get_db
from functions.rank_card import (
    AVATAR_CX,
    AVATAR_CY,
    AVATAR_DIAM,
    AVATAR_R,
    BG_BLEND_MODES,
    BODY_H,
    BODY_W,
    BODY_X0,
    BODY_Y0,
    CARD_HEIGHT,
    CARD_WIDTH,
    MAX_BG_UPLOAD_BYTES,
    MONTH_FULL,
    RANK_BG_CACHE_MAX_BYTES,
    RANK_CACHE_TTL_SECONDS,
    SS,
    _AssetCache,
    _apply_fine_grain_inplace,
    _build_card_body_mask,
    _build_char_runs,
    _compress_background_sync,
    _draw_centered_text_auto,
    _extract_dominant_color,
    _fetch_asset_cached,
    _hex_to_rgb,
    _hex_to_rgba,
    _image_semaphore,
    _is_light_color,
    _load_custom_background,
    _load_font,
    _measure_runs,
    _normalize_display_text,
    _normalize_hex,
    _resolve_palette,
    _run_image_job,
    get_card_prefs,
)

# ==============================================================================
# BIRTHDAY WISH CARD LAYOUT CONSTANTS (1400 x 1120px, 2x supersampled)
# ==============================================================================

# Centered vertical hierarchy (1x coordinates inside 1400x1120 canvas)
HEADING_YC = 385
NICK_YC = 482
USER_YC = 546
PILL_YC = 626
PILL_H = 56
WISH_AREA_Y0 = 720
WISH_AREA_Y1 = 1044

# Warm ivory / soft white foreground ink
WARM_IVORY = (255, 252, 245)

# Birthday-tuned Overlay Mode gradient stops (body top 0% -> bottom 100%)
# Preserves background detail behind greeting & nickname before blending into accent colour.
BDAY_OVERLAY_STOPS = (
    (0.00, 0.00),
    (0.14, 0.05),
    (0.28, 0.20),
    (0.40, 0.48),
    (0.50, 0.78),
    (0.58, 1.00),
    (1.00, 1.00),
)

# Birthday-tuned Fade Mode image opacity stops (body top 0% -> bottom 100%)
# Keeps image visible behind greeting & nickname, smoothly blending into accent/transparency.
BDAY_IMAGE_FADE_STOPS = (
    (0.00, 1.00),
    (0.16, 1.00),
    (0.28, 0.88),
    (0.38, 0.62),
    (0.48, 0.28),
    (0.56, 0.00),
    (1.00, 0.00),
)

# Overall background fade-to-complete-transparency mask (body top 0% -> bottom 100%)
# Date pill spans y=598..654 (t=0.506..0.565); background fades gently across the lower
# profile region and hits 0% alpha immediately below the pill at y=702 (t=0.615) so the
# entire birthday wish zone (y>=720) is 100% transparent.
BDAY_TRANSPARENCY_STOPS = (
    (0.00, 1.00),
    (0.36, 1.00),
    (0.43, 0.90),
    (0.49, 0.68),
    (0.54, 0.40),
    (0.58, 0.14),
    (0.615, 0.00),
    (1.00, 0.00),
)

BDAY_COLLECTION_NAME = "birthday"
BDAY_TEMPLATE_DIR = Path(__file__).resolve().parent.parent / "data" / "birthday_templates"
_template_cache = _AssetCache(RANK_BG_CACHE_MAX_BYTES, RANK_CACHE_TTL_SECONDS)
_heading_font_cache: dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}
_wish_font_cache: dict[int, ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


# ==============================================================================
# SERVER BIRTHDAY TEMPLATE STORAGE (/bday img)
# ==============================================================================

def _template_doc_id(guild_id: int) -> str:
    return f"template:{guild_id}"


def _template_full_path(filename: str | None) -> Path | None:
    if not filename or Path(filename).name != filename:
        return None
    return BDAY_TEMPLATE_DIR / filename


def _write_template_file_sync(guild_id: int, data: bytes) -> tuple[str, int, str]:
    """Persist processed birthday template JPEG atomically and return (filename, size, sha256_prefix)."""
    digest = hashlib.sha256(data).hexdigest()[:16]
    filename = f"guild_{guild_id}_{digest}.jpg"
    BDAY_TEMPLATE_DIR.mkdir(parents=True, exist_ok=True)
    target = BDAY_TEMPLATE_DIR / filename
    tmp = BDAY_TEMPLATE_DIR / f".{filename}.{os.getpid()}.{time.monotonic_ns()}.tmp"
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


def _read_template_file_sync(filename: str) -> bytes | None:
    path = _template_full_path(filename)
    if path is None or not path.is_file():
        return None
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return None


def _delete_template_file_safe(filename: str | None) -> None:
    path = _template_full_path(filename)
    if path is None:
        return
    try:
        if path.exists():
            path.unlink()
    except OSError:
        pass


async def save_birthday_template(guild_id: int, attachment: discord.Attachment | None) -> tuple[bool, str]:
    """Save or clear the server's custom Birthday Wish Card background image template."""
    db = get_db()
    if db is None:
        return False, "MongoDB is not connected."

    col = db[BDAY_COLLECTION_NAME]
    doc = await col.find_one({"_id": _template_doc_id(guild_id)}) or {}
    old_file = doc.get("template_file")

    if attachment is None:
        await col.delete_one({"_id": _template_doc_id(guild_id)})
        _template_cache.delete_prefix(f"{guild_id}:")
        await asyncio.to_thread(_delete_template_file_safe, old_file)
        return True, (
            "Removed the server's Birthday Wish Card background template. "
            "Birthday cards will now use each member's Rank Card background or Discord profile banner."
        )

    if attachment.size > MAX_BG_UPLOAD_BYTES:
        return False, "Image is too large. Please upload an image under **5 MB**."

    ctype = (attachment.content_type or "").lower()
    fname = attachment.filename.lower()
    if not (ctype.startswith("image/") or fname.endswith((".png", ".jpg", ".jpeg", ".webp"))):
        return False, "Please upload a valid PNG, JPG, or WebP image."

    raw: bytes | None = None
    compressed: bytes | None = None
    new_file: str | None = None
    db_saved = False
    try:
        raw = await attachment.read()
        async with _image_semaphore:
            compressed, dominant_color = await _run_image_job(_compress_background_sync, raw)
        raw = None
        new_file, file_size, file_hash = await asyncio.to_thread(_write_template_file_sync, guild_id, compressed)
        kb = file_size / 1024

        await col.update_one(
            {"_id": _template_doc_id(guild_id)},
            {
                "$set": {
                    "type": "birthday_template",
                    "guild_id": guild_id,
                    "template_file": new_file,
                    "template_size": file_size,
                    "template_hash": file_hash,
                    "template_dominant_color": dominant_color,
                }
            },
            upsert=True,
        )
        db_saved = True
        _template_cache.delete_prefix(f"{guild_id}:")
        _template_cache.set(f"{guild_id}:{new_file}", compressed, dominant_color)
        if old_file and old_file != new_file:
            await asyncio.to_thread(_delete_template_file_safe, old_file)
        return True, (
            f"Saved the server Birthday Wish Card background template (optimized to **{kb:.1f} KB**)! "
            "Run `/bday test` to preview it."
        )
    except Exception as e:
        if not db_saved and new_file and new_file != old_file:
            await asyncio.to_thread(_delete_template_file_safe, new_file)
        return False, f"Could not process that image: `{e}`"
    finally:
        raw = None
        compressed = None


async def load_birthday_template(guild_id: int | None, db) -> tuple[bytes | None, str | None]:
    """Load the server's uploaded Birthday Wish Card template bytes and dominant hex colour."""
    if guild_id is None or db is None:
        return None, None

    col = db[BDAY_COLLECTION_NAME]
    doc = await col.find_one({"_id": _template_doc_id(guild_id)})
    if not doc:
        return None, None

    filename = doc.get("template_file")
    dominant_color = doc.get("template_dominant_color")
    if not filename:
        return None, None

    cache_key = f"{guild_id}:{filename}"
    cached = _template_cache.get(cache_key)
    if cached is not None:
        return cached[0], dominant_color or cached[1]

    data = await asyncio.to_thread(_read_template_file_sync, filename)
    if not data:
        return None, None

    if not dominant_color:
        async with _image_semaphore:
            dominant_color = await _run_image_job(_extract_dominant_color, data)
        if dominant_color:
            await col.update_one(
                {"_id": _template_doc_id(guild_id)},
                {"$set": {"template_dominant_color": dominant_color}},
            )
    _template_cache.set(cache_key, data, dominant_color)
    return data, dominant_color


# ==============================================================================
# FORMATTING, COLOUR & FONT HELPERS
# ==============================================================================

def format_ordinal_birthday(day: int, month: int) -> str:
    """Format day + month as '<Ordinal Day> <Full Month>' (e.g. '4th September') with no year."""
    if 11 <= (day % 100) <= 13:
        suffix = "th"
    else:
        suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    month_name = MONTH_FULL[month] if 1 <= month <= 12 else ""
    return f"{day}{suffix} {month_name}".strip()


def _find_birthday_heading_font_path() -> str | None:
    """Prefer playful rounded bold fonts (Fredoka Bold / Baloo 2 / Nunito ExtraBold) before system fallbacks."""
    base_dir = Path(__file__).resolve().parent.parent
    fonts_dir = base_dir / "assets" / "fonts"
    bundled = [
        "Fredoka-Bold.ttf",
        "Baloo2-ExtraBold.ttf",
        "Baloo2-Bold.ttf",
        "Nunito-ExtraBold.ttf",
        "Nunito-Bold.ttf",
        "Quicksand-Bold.ttf",
        "Poppins-Bold.ttf",
    ]
    system = [
        "/usr/share/fonts/truetype/fredoka/Fredoka-Bold.ttf",
        "/usr/share/fonts/truetype/nunito/Nunito-ExtraBold.ttf",
        "/usr/share/fonts/truetype/nunito/Nunito-Bold.ttf",
        "/usr/share/fonts/truetype/quicksand/Quicksand-Bold.ttf",
        "/usr/share/fonts/truetype/poppins/Poppins-Bold.ttf",
        r"C:\Windows\Fonts\ARLRDBD.TTF",  # Arial Rounded MT Bold
        r"C:\Windows\Fonts\segoeuib.ttf",
    ]
    for fname in bundled:
        p = str(fonts_dir / fname)
        if os.path.exists(p):
            return p
    for p in system:
        if os.path.exists(p):
            return p
    return None


def _load_birthday_heading_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if size in _heading_font_cache:
        return _heading_font_cache[size]
    path = _find_birthday_heading_font_path()
    if path:
        try:
            font = ImageFont.truetype(path, size=size)
            _heading_font_cache[size] = font
            return font
        except Exception:
            pass
    font = _load_font(size, weight="bold")
    _heading_font_cache[size] = font
    return font


def _find_birthday_wish_font_path() -> str | None:
    """Prefer clean rounded medium-weight fonts for the personalised birthday wish."""
    base_dir = Path(__file__).resolve().parent.parent
    fonts_dir = base_dir / "assets" / "fonts"
    bundled = [
        "Nunito-SemiBold.ttf",
        "Nunito-Medium.ttf",
        "Quicksand-SemiBold.ttf",
        "Poppins-Medium.ttf",
        "Poppins-SemiBold.ttf",
        "NunitoSans-SemiBold.ttf",
    ]
    system = [
        "/usr/share/fonts/truetype/nunito/Nunito-SemiBold.ttf",
        "/usr/share/fonts/truetype/nunito/Nunito-Medium.ttf",
        "/usr/share/fonts/truetype/quicksand/Quicksand-SemiBold.ttf",
        "/usr/share/fonts/truetype/poppins/Poppins-Medium.ttf",
        "/usr/share/fonts/truetype/noto/NotoSans-Medium.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        r"C:\Windows\Fonts\seguisb.ttf",
        r"C:\Windows\Fonts\segoeui.ttf",
    ]
    for fname in bundled:
        p = str(fonts_dir / fname)
        if os.path.exists(p):
            return p
    for p in system:
        if os.path.exists(p):
            return p
    return None


def _load_birthday_wish_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if size in _wish_font_cache:
        return _wish_font_cache[size]
    path = _find_birthday_wish_font_path()
    if path:
        try:
            font = ImageFont.truetype(path, size=size)
            _wish_font_cache[size] = font
            return font
        except Exception:
            pass
    font = _load_font(size, weight="semibold")
    _wish_font_cache[size] = font
    return font


def _derive_pastel_accent(hex_color: str) -> tuple[int, int, int]:
    """Derive a readable pastel variation of the user's accent colour for the nickname."""
    r, g, b = _hex_to_rgb(hex_color)
    h, _, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    pastel_s = max(0.45, min(0.76, s if s > 0.12 else 0.52))
    pastel_l = 0.83
    rr, gg, bb = colorsys.hls_to_rgb(h, pastel_l, pastel_s)
    return int(round(rr * 255)), int(round(gg * 255)), int(round(bb * 255))


def _derive_sparkle_accent(hex_color: str) -> tuple[int, int, int]:
    """Derive a soft, warm complementary accent colour for the flat four-pointed sparkles."""
    r, g, b = _hex_to_rgb(hex_color)
    h, _, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    # Slight warm shift (+0.06 hue) with crisp light tone so sparkles read cleanly without glow
    sparkle_h = (h + 0.06) % 1.0
    sparkle_s = max(0.55, min(0.85, s if s > 0.14 else 0.62))
    sparkle_l = 0.78
    rr, gg, bb = colorsys.hls_to_rgb(sparkle_h, sparkle_l, sparkle_s)
    return int(round(rr * 255)), int(round(gg * 255)), int(round(bb * 255))


def _derive_date_pill_colors(accent_hex: str) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]]:
    """Derive translucent pill background + high-contrast text RGBA from the user's accent colour."""
    r, g, b = _hex_to_rgb(accent_hex)
    h, _, s = colorsys.rgb_to_hls(r / 255.0, g / 255.0, b / 255.0)
    pill_s = max(0.32, min(0.70, s if s > 0.10 else 0.40))
    pill_l = 0.30
    pr, pg, pb = colorsys.hls_to_rgb(h, pill_l, pill_s)
    pill_fill = (int(round(pr * 255)), int(round(pg * 255)), int(round(pb * 255)), 165)

    text_l = 0.92
    text_s = max(0.25, min(0.60, pill_s))
    tr, tg, tb = colorsys.hls_to_rgb(h, text_l, text_s)
    pill_text = (int(round(tr * 255)), int(round(tg * 255)), int(round(tb * 255)), 255)
    return pill_fill, pill_text


# ==============================================================================
# INTERPOLATION, MASKS, SPARKLES & BALANCED TEXT WRAPPING
# ==============================================================================

def _interp_stops(t: float, stops: tuple[tuple[float, float], ...], smooth: bool = False) -> float:
    t = max(0.0, min(1.0, t))
    for i in range(len(stops) - 1):
        t0, a0 = stops[i]
        t1, a1 = stops[i + 1]
        if t0 <= t <= t1:
            local = (t - t0) / max(1e-6, t1 - t0)
            if smooth:
                local = local * local * (3.0 - 2.0 * local)
            return a0 + (a1 - a0) * local
    return stops[-1][1]


def _build_vertical_mask(width: int, height: int, stops: tuple[tuple[float, float], ...], smooth: bool = True) -> Image.Image:
    strip_1d = Image.new("L", (1, height))
    try:
        px = strip_1d.load()
        denom = max(1, height - 1)
        for y in range(height):
            px[0, y] = int(round(_interp_stops(y / denom, stops, smooth=smooth) * 255))
        return strip_1d.resize((width, height), Image.Resampling.NEAREST)
    finally:
        strip_1d.close()


def _composite_bday_gradient_inplace(
    surface: Image.Image,
    top_rgb: tuple[int, int, int],
    bot_rgb: tuple[int, int, int],
    has_bg_image: bool,
    alpha_scale: float = 1.0,
) -> None:
    """Composite vertical accent gradient tailored for the Birthday Wish Card."""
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
                ct = max(0.0, min(1.0, (t - 0.25) / 0.55)) if has_bg_image else min(1.0, t / 0.65)
                r = int(round(top_rgb[0] + (bot_rgb[0] - top_rgb[0]) * ct))
                g = int(round(top_rgb[1] + (bot_rgb[1] - top_rgb[1]) * ct))
                b = int(round(top_rgb[2] + (bot_rgb[2] - top_rgb[2]) * ct))
                base_a = _interp_stops(t, BDAY_OVERLAY_STOPS, smooth=True) * 255 if has_bg_image else 255.0
                a = int(round(base_a * scale))
                px[0, dy] = (r, g, b, a)
            strip = grad_1d.resize((width, bh), Image.Resampling.NEAREST)
            surface.alpha_composite(strip, (0, y0))
        finally:
            if strip is not None:
                strip.close()
            grad_1d.close()


def _draw_four_point_sparkle(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    radius: float,
    fill: tuple[int, int, int, int],
) -> None:
    """Draw a clean, flat, understated four-pointed sparkle with smooth concave sides (zero glow/emboss)."""
    # Construct a 16-point polygon with quadratic-curved concave arms between cardinal tips
    inner = radius * 0.28
    tips = [
        (cx, cy - radius),  # North
        (cx + radius, cy),  # East
        (cx, cy + radius),  # South
        (cx - radius, cy),  # West
    ]
    controls = [
        (cx + inner, cy - inner),  # NE control
        (cx + inner, cy + inner),  # SE control
        (cx - inner, cy + inner),  # SW control
        (cx - inner, cy - inner),  # NW control
    ]
    pts: list[tuple[float, float]] = []
    steps = 6
    for i in range(4):
        p0 = tips[i]
        pc = controls[i]
        p2 = tips[(i + 1) % 4]
        for step in range(steps):
            u = step / steps
            inv = 1.0 - u
            x = inv * inv * p0[0] + 2.0 * inv * u * pc[0] + u * u * p2[0]
            y = inv * inv * p0[1] + 2.0 * inv * u * pc[1] + u * u * p2[1]
            pts.append((x, y))
    draw.polygon(pts, fill=fill)


def _draw_runs_centered_line(
    draw: ImageDraw.ImageDraw,
    cx: int,
    y: int,
    text: str,
    primary_font,
    font_size: int,
    fill: tuple[int, int, int, int],
) -> None:
    items = _build_char_runs(text, primary_font, font_size)
    total_w = _measure_runs(draw, items)
    x = int(round(cx - total_w / 2))
    run_chars: list[str] = []
    run_font = None
    for ch, f in items:
        if f is run_font:
            run_chars.append(ch)
        else:
            if run_chars and run_font is not None:
                seg = "".join(run_chars)
                draw.text((x, y), seg, font=run_font, fill=fill)
                x += int(round(draw.textlength(seg, font=run_font)))
            run_chars = [ch]
            run_font = f
    if run_chars and run_font is not None:
        draw.text((x, y), "".join(run_chars), font=run_font, fill=fill)


def _wrap_paragraph_balanced(
    draw: ImageDraw.ImageDraw,
    paragraph: str,
    font,
    font_size: int,
    max_width: int,
) -> list[str]:
    """Wrap a single paragraph into visually balanced lines (minimising raggedness / orphan words)."""
    words = paragraph.split()
    if not words:
        return []

    def _line_width(txt: str) -> float:
        return _measure_runs(draw, _build_char_runs(txt, font, font_size))

    # Break any single oversized token cleanly so it never overflows max_width
    safe_words: list[str] = []
    for word in words:
        if _line_width(word) <= max_width:
            safe_words.append(word)
        else:
            chunk = ""
            for ch in word:
                if chunk and _line_width(chunk + ch) > max_width:
                    safe_words.append(chunk)
                    chunk = ch
                else:
                    chunk += ch
            if chunk:
                safe_words.append(chunk)

    n = len(safe_words)
    if _line_width(" ".join(safe_words)) <= max_width:
        return [" ".join(safe_words)]

    # Dynamic programming to minimize squared slack while using minimum line count
    # dp[i] = (line_count, badness, next_break_idx) for suffix safe_words[i:]
    dp: list[tuple[int, float, int]] = [(0, 0.0, n)] * (n + 1)
    for i in range(n - 1, -1, -1):
        best = (10**9, float("inf"), i + 1)
        cur = ""
        for j in range(i, n):
            cur = safe_words[j] if j == i else f"{cur} {safe_words[j]}"
            w = _line_width(cur)
            if j > i and w > max_width:
                break
            slack = max(0.0, max_width - w)
            next_lines, next_bad, _ = dp[j + 1]
            # Penalize very short final lines softly so lines stay balanced
            line_bad = (slack / max(1.0, max_width)) ** 2
            if j + 1 == n and w < max_width * 0.25 and n - i > 1:
                line_bad += 0.35
            cand = (1 + next_lines, line_bad + next_bad, j + 1)
            if cand < best:
                best = cand
        dp[i] = best

    lines: list[str] = []
    idx = 0
    while idx < n:
        nxt = dp[idx][2]
        lines.append(" ".join(safe_words[idx:nxt]))
        idx = nxt
    return lines


def _layout_wish_text(
    draw: ImageDraw.ImageDraw,
    wish_text: str,
    max_width: int,
    max_height: int,
    base_size: int,
    min_size: int,
) -> tuple[list[str], ImageFont.FreeTypeFont | ImageFont.ImageFont, int, int]:
    """Choose the largest readable font size where balanced wrapped lines fit cleanly in max_height."""
    clean = _normalize_display_text(wish_text).replace("\r\n", "\n").replace("\r", "\n").strip()
    raw_paragraphs = clean.split("\n")

    size = base_size
    chosen_lines: list[str] = []
    chosen_font = _load_birthday_wish_font(min_size)
    chosen_step = int(round(min_size * 1.42))

    while size >= min_size:
        font = _load_birthday_wish_font(size)
        lines: list[str] = []
        for p_idx, para in enumerate(raw_paragraphs):
            stripped = para.strip()
            if not stripped:
                if lines and lines[-1] != "":
                    lines.append("")
                continue
            lines.extend(_wrap_paragraph_balanced(draw, stripped, font, size, max_width))

        # Trim trailing empty lines
        while lines and lines[-1] == "":
            lines.pop()

        bbox = draw.textbbox((0, 0), "Ag", font=font)
        glyph_h = max(1, bbox[3] - bbox[1])
        line_step = int(round(glyph_h * 1.48))
        total_h = glyph_h + max(0, len(lines) - 1) * line_step

        chosen_lines = lines
        chosen_font = font
        chosen_step = line_step
        if total_h <= max_height:
            return chosen_lines, chosen_font, size, chosen_step
        size -= 2 * SS

    # If still taller than max_height at min_size, trim excess lines with ellipsis
    bbox = draw.textbbox((0, 0), "Ag", font=chosen_font)
    glyph_h = max(1, bbox[3] - bbox[1])
    max_lines = max(1, 1 + (max_height - glyph_h) // max(1, chosen_step))
    if len(chosen_lines) > max_lines:
        chosen_lines = chosen_lines[:max_lines]
        last = chosen_lines[-1].rstrip(" .")
        chosen_lines[-1] = f"{last}..." if last else "..."
    return chosen_lines, chosen_font, min_size, chosen_step


# ==============================================================================
# PILLOW PNG RENDERER (RUNS IN WORKER THREAD)
# ==============================================================================

def _render_birthday_card_sync(
    display_name: str,
    username: str,
    birthday_date_label: str,
    wish_text: str,
    avatar_bytes: bytes | None,
    prefs: dict,
    active_bg_bytes: bytes | None = None,
    decoration_bytes: bytes | None = None,
    precomputed_bg_color: str | None = None,
    precomputed_avatar_color: str | None = None,
) -> bytes:
    """Render a 1400x1120 transparent Birthday Wish Card PNG using 2x supersampling."""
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

    # Accent source for nickname pastel, sparkles, and date pill
    accent_source_hex = prefs.get("accent_color") or palette.get("chat_accent") or palette["bg"]
    nick_rgb = _derive_pastel_accent(accent_source_hex)
    sparkle_rgb = _derive_sparkle_accent(accent_source_hex)
    pill_fill_rgba, pill_text_rgba = _derive_date_pill_colors(accent_source_hex)

    # Secondary text colour for @username (always crisp & legible)
    sec_rgb = _hex_to_rgb(palette["secondary_text"])
    if not _is_light_color(palette["secondary_text"]):
        sec_rgb = (224, 229, 240)

    canvas = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    try:
        # 1. Build isolated card background surface (inherits Blend Mode & #RRGGBBAA)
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
                    _composite_bday_gradient_inplace(
                        card_surface,
                        bg_top_rgb,
                        bg_bot_rgb,
                        has_bg_image=False,
                        alpha_scale=bg_alpha / 255.0,
                    )
                img_fade_mask = None
                src_alpha = None
                masked_alpha = None
                try:
                    img_fade_mask = _build_vertical_mask(bw, bh, BDAY_IMAGE_FADE_STOPS, smooth=True)
                    src_alpha = fitted_bg.getchannel("A")
                    masked_alpha = ImageChops.multiply(src_alpha, img_fade_mask)
                    fitted_bg.putalpha(masked_alpha)
                    card_surface.alpha_composite(fitted_bg, (0, 0))
                finally:
                    for tmp in (masked_alpha, src_alpha, img_fade_mask):
                        if tmp is not None:
                            tmp.close()
            elif has_bg and fitted_bg is not None:
                # Overlay Mode: background image tinted by accent gradient respecting accent alpha
                card_surface.paste(fitted_bg, (0, 0))
                _composite_bday_gradient_inplace(
                    card_surface,
                    bg_top_rgb,
                    bg_bot_rgb,
                    has_bg_image=True,
                    alpha_scale=bg_alpha / 255.0,
                )
            else:
                # No background image: accent gradient respecting accent alpha
                if bg_alpha > 0:
                    _composite_bday_gradient_inplace(
                        card_surface,
                        bg_top_rgb,
                        bg_bot_rgb,
                        has_bg_image=False,
                        alpha_scale=bg_alpha / 255.0,
                    )

            if fitted_bg is not None:
                fitted_bg.close()
                fitted_bg = None

            # Progressive fade to COMPLETE transparency immediately below the birthday date pill
            trans_mask = None
            surf_a = None
            faded_a = None
            try:
                trans_mask = _build_vertical_mask(bw, bh, BDAY_TRANSPARENCY_STOPS, smooth=True)
                surf_a = card_surface.getchannel("A")
                faded_a = ImageChops.multiply(surf_a, trans_mask)
                card_surface.putalpha(faded_a)
            finally:
                for tmp in (faded_a, surf_a, trans_mask):
                    if tmp is not None:
                        tmp.close()

            # Alpha-preserving matte grain (zero grain in transparent wish area)
            if has_bg or bg_alpha > 0:
                _apply_fine_grain_inplace(card_surface, opacity=0.035)

            # Clip to rounded Rank Card body mask with concave avatar cutout
            body_mask = _build_card_body_mask(cw, ch, s)
            mask_crop = body_mask.crop((bx0, by0, bx0 + bw, by0 + bh))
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

        # 2. Floating circular avatar (exact Rank Card position & cutout)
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

        # 2b. Optional Avatar Decoration (separate unclipped layer above avatar)
        if decoration_bytes and prefs.get("show_avatar_decoration", True):
            deco_buf = io.BytesIO(decoration_bytes)
            try:
                with Image.open(deco_buf) as deco_img:
                    try:
                        deco_img.seek(0)
                    except EOFError:
                        pass
                    deco_size = int(round(AVATAR_DIAM * 1.2)) * s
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

        # 3. Foreground Content Layer (independent full opacity over faded/transparent background)
        fg_y0 = 310 * s
        fg_h = (CARD_HEIGHT - 310) * s
        fg_layer = Image.new("RGBA", (cw, fg_h), (0, 0, 0, 0))
        try:
            fdraw = ImageDraw.Draw(fg_layer)
            cx = AVATAR_CX * s
            text_max_w = (BODY_W - 140) * s

            # 3a. "Happy Birthday!" heading flanked symmetrically by two small flat 4-point sparkles
            heading_text = "Happy Birthday!"
            heading_font = _load_birthday_heading_font(76 * s)
            head_w = fdraw.textlength(heading_text, font=heading_font)
            head_bb = fdraw.textbbox((0, 0), heading_text, font=heading_font)
            head_h = head_bb[3] - head_bb[1]
            head_x = int(round(cx - head_w / 2))
            head_y = int(round(HEADING_YC * s - fg_y0 - head_h / 2 - head_bb[1]))
            fdraw.text((head_x, head_y), heading_text, font=heading_font, fill=(*WARM_IVORY, 255))

            sparkle_r = 16 * s
            sparkle_gap = 26 * s
            sparkle_cy = HEADING_YC * s - fg_y0
            left_sx = head_x - sparkle_gap - sparkle_r
            right_sx = head_x + head_w + sparkle_gap + sparkle_r
            _draw_four_point_sparkle(fdraw, left_sx, sparkle_cy, sparkle_r, (*sparkle_rgb, 255))
            _draw_four_point_sparkle(fdraw, right_sx, sparkle_cy, sparkle_r, (*sparkle_rgb, 255))

            # 3b. Nickname (pastel variation of user's accent colour, bold, dynamic sizing)
            _draw_centered_text_auto(
                fdraw,
                cx,
                NICK_YC * s - fg_y0,
                display_name,
                base_size=56 * s,
                min_size=32 * s,
                weight="bold",
                fill=(*nick_rgb, 255),
                max_width=text_max_w,
            )

            # 3c. @username (smaller semibold, complementary secondary colour)
            _draw_centered_text_auto(
                fdraw,
                cx,
                USER_YC * s - fg_y0,
                f"@{username}",
                base_size=30 * s,
                min_size=20 * s,
                weight="semibold",
                fill=(*sec_rgb, 245),
                max_width=text_max_w,
            )

            # 3d. Birthday Date Pill (compact, fully rounded, ordinal day + full month only)
            if birthday_date_label:
                pill_font = _load_font(28 * s, weight="semibold")
                pill_tw = fdraw.textlength(birthday_date_label, font=pill_font)
                pill_h_px = PILL_H * s
                pill_pad_x = 34 * s
                pill_w_px = min(text_max_w, int(round(pill_tw + pill_pad_x * 2)))
                px0 = int(round(cx - pill_w_px / 2))
                py0 = int(round(PILL_YC * s - fg_y0 - pill_h_px / 2))
                px1 = px0 + pill_w_px
                py1 = py0 + pill_h_px
                pill_rad = pill_h_px // 2

                fdraw.rounded_rectangle((px0, py0, px1, py1), radius=pill_rad, fill=pill_fill_rgba)
                pbb = fdraw.textbbox((0, 0), birthday_date_label, font=pill_font)
                ptx = int(round(cx - pill_tw / 2))
                pty = int(round((py0 + py1) / 2 - (pbb[3] - pbb[1]) / 2 - pbb[1]))
                fdraw.text((ptx, pty), birthday_date_label, font=pill_font, fill=pill_text_rgba)

            # 3e. Personalised Birthday Wish (over completely transparent lower region)
            if wish_text and wish_text.strip():
                wish_max_w = (BODY_W - 220) * s
                wish_max_h = (WISH_AREA_Y1 - WISH_AREA_Y0) * s
                lines, wish_font, wish_size, line_step = _layout_wish_text(
                    fdraw,
                    wish_text,
                    max_width=wish_max_w,
                    max_height=wish_max_h,
                    base_size=34 * s,
                    min_size=22 * s,
                )
                if lines:
                    wbb = fdraw.textbbox((0, 0), "Ag", font=wish_font)
                    glyph_h = max(1, wbb[3] - wbb[1])
                    block_h = glyph_h + max(0, len(lines) - 1) * line_step
                    area_mid_y = ((WISH_AREA_Y0 + WISH_AREA_Y1) / 2) * s - fg_y0
                    start_y = int(round(area_mid_y - block_h / 2 - wbb[1]))
                    for idx, line in enumerate(lines):
                        if not line:
                            continue
                        _draw_runs_centered_line(
                            fdraw,
                            cx,
                            start_y + idx * line_step,
                            line,
                            wish_font,
                            wish_size,
                            (*WARM_IVORY, 255),
                        )

            canvas.alpha_composite(fg_layer, (0, fg_y0))
        finally:
            fg_layer.close()

        # 4. Downsample 2x -> 1400x1120 crisp transparent PNG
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
# PUBLIC ASYNC ENTRYPOINT
# ==============================================================================

async def generate_birthday_card_bytes(
    member: discord.Member | discord.User,
    day: int,
    month: int,
    wish_text: str,
    guild_id: int | None = None,
    bot: discord.Client | None = None,
) -> bytes:
    """Fetch user prefs & assets and render the Birthday Wish Card PNG bytes."""
    db = get_db()
    resolved_guild_id = guild_id if guild_id is not None else (
        member.guild.id if isinstance(member, discord.Member) and member.guild else None
    )

    prefs = await get_card_prefs(member.id)
    need_auto_color = (prefs.get("theme", "auto") == "auto") and not prefs.get("bg_color")

    avatar_bytes: bytes | None = None
    avatar_color: str | None = None
    active_bg_bytes: bytes | None = None
    bg_color_auto: str | None = None
    decoration_bytes: bytes | None = None

    try:
        # 1. Avatar (cached & deduplicated)
        av_asset = member.display_avatar
        av_key = f"avatar:{member.id}:{av_asset.key}"
        avatar_bytes, avatar_color = await _fetch_asset_cached(
            av_asset,
            av_key,
            size=512,
            format_name="png",
            extract_color=need_auto_color,
        )

        # 2. Background Image Priority:
        #    a) Server Birthday Wish Card template uploaded via /bday img (if set)
        #    b) User's custom Rank Card background
        #    c) User's guild Discord profile banner
        #    d) User's global Discord profile banner
        #    e) Avatar-derived / accent colour gradient
        fetched_user = None
        active_bg_bytes, bg_color_auto = await load_birthday_template(resolved_guild_id, db)

        if not active_bg_bytes and db is not None:
            active_bg_bytes, bg_color_auto, _ = await _load_custom_background(member.id, prefs, db)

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

        if not active_bg_bytes and bot is not None:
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

        # 3. Avatar Decoration (respects user's Rank Card preference)
        if prefs.get("show_avatar_decoration", True):
            deco_asset = getattr(member, "guild_avatar_decoration", None) or getattr(member, "avatar_decoration", None)
            if deco_asset is None and bot is not None:
                if fetched_user is None:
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
        username = member.name
        date_label = format_ordinal_birthday(day, month)

        async with _image_semaphore:
            return await _run_image_job(
                _render_birthday_card_sync,
                display_name,
                username,
                date_label,
                wish_text,
                avatar_bytes,
                prefs,
                active_bg_bytes,
                decoration_bytes,
                bg_color_auto,
                avatar_color,
            )
    finally:
        avatar_bytes = None
        active_bg_bytes = None
        decoration_bytes = None

import base64
import hashlib
import io
import math
import os
from pathlib import Path

import discord
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont

from bot_functions.rank_card import (
    _apply_fine_grain_inplace,
    _image_semaphore,
    _load_font,
    _run_image_job,
)

# ==============================================================================
# HONEYPOT WARNING CARD CONSTANTS (1800 x 900px, 2:1 aspect ratio, 2x SS)
# ==============================================================================

CARD_WIDTH = 1800
CARD_HEIGHT = 900
SS = 2  # Render at 3600x1800 and downsample via Lanczos for crisp anti-aliasing

MARGIN_X = 15
BODY_X0 = MARGIN_X
BODY_Y0 = 285
BODY_W = CARD_WIDTH - MARGIN_X * 2  # 1770
BODY_H = CARD_HEIGHT - BODY_Y0 - MARGIN_X  # 600
BODY_X1 = BODY_X0 + BODY_W  # 1785
BODY_Y1 = BODY_Y0 + BODY_H  # 885
BODY_RADIUS = 60

ICON_TARGET_W = 360  # 20% of 1800px canvas width
ICON_PROTRUDE_RATIO = 0.70  # ~70% of visible icon protrudes above BODY_Y0
CUTOUT_GAP = 18  # Narrow uniform transparent gap (16-20px spec)
SHOULDER_SMOOTH_R = 14  # Smooth shoulder rounding where cutout meets top edge

HEADING_YC = 490
DESC_LINE1_YC = 620
DESC_LINE2_YC = 710

HEADING_FONT_SIZE = 72
WARN_ICON_SIZE = 96
DESC_FONT_SIZE = 58

HEADING_TEXT = "DO NOT SEND MESSAGES IN THIS CHANNEL"
DESC_LINE_1 = "This channel is used to catch spam bots."
DESC_LINE_2_PREFIX = "Any messages sent here will result in "
DESC_LINE_2_HIGHLIGHT = "a softban."

ACCESSIBLE_WARNING_DESCRIPTION = (
    "Warning: DO NOT SEND MESSAGES IN THIS CHANNEL. "
    "This channel is used to catch spam bots. "
    "Any messages sent here will result in a softban."
)

FALLBACK_WARNING_TEXT = (
    "⚠️ **DO NOT SEND MESSAGES IN THIS CHANNEL**\n"
    "This channel is used to catch spam bots.\n"
    "Any messages sent here will result in **a softban.**"
)

# Warm honey-to-charcoal vertical gradient stops (card body top 0% -> bottom 100%)
BG_GRADIENT_STOPS = (
    (0.00, (0x50, 0x35, 0x1B)),  # #50351B
    (0.25, (0x39, 0x27, 0x18)),  # #392718
    (0.50, (0x29, 0x1E, 0x16)),  # #291E16
    (0.75, (0x1D, 0x18, 0x15)),  # #1D1815
    (1.00, (0x11, 0x11, 0x13)),  # #111113
)

GOLD_COLOR = (0xFF, 0xC2, 0x1C, 255)  # #FFC21C
DARK_EXCLAMATION = (0x1D, 0x18, 0x15, 255)  # #1D1815
WHITE_COLOR = (255, 255, 255, 255)

DESIGN_VERSION = "honeypot-card-v1"
REPO_ROOT = Path(__file__).resolve().parent.parent
CACHE_DIR = REPO_ROOT / "data" / "honeypot_cards"

# Embedded transparent WebP (256x256 RGBA) of the custom Honeypot icon.
# An external assets/Honeypot.webp file on disk still takes priority if present.
EMBEDDED_HONEYPOT_WEBP_B64 = (
    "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"
)

_cached_png_bytes: bytes | None = None
_cached_fingerprint: str | None = None
_font_cache: dict[tuple[int, str], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}


# ==============================================================================
# FONT & ASSET RESOLUTION
# ==============================================================================

def _find_rounded_font_path(weight: str = "extrabold") -> str | None:
    """Resolve rounded bold/semibold sans-serif fonts (Fredoka Bold / Nunito ExtraBold / Poppins)."""
    fonts_dir = REPO_ROOT / "assets" / "fonts"
    if weight == "extrabold":
        bundled = [
            "Fredoka-Bold.ttf",
            "Nunito-ExtraBold.ttf",
            "Nunito-Bold.ttf",
            "Poppins-ExtraBold.ttf",
            "Poppins-Bold.ttf",
        ]
        system = [
            "/usr/share/fonts/truetype/fredoka/Fredoka-Bold.ttf",
            "/usr/share/fonts/truetype/nunito/Nunito-ExtraBold.ttf",
            "/usr/share/fonts/truetype/nunito/Nunito-Bold.ttf",
            "/usr/share/fonts/truetype/poppins/Poppins-Bold.ttf",
            r"C:\Windows\Fonts\ARLRDBD.TTF",
            r"C:\Windows\Fonts\segoeuib.ttf",
        ]
    else:
        bundled = [
            "Fredoka-SemiBold.ttf",
            "Nunito-SemiBold.ttf",
            "Nunito-Bold.ttf",
            "Poppins-SemiBold.ttf",
            "Poppins-Medium.ttf",
        ]
        system = [
            "/usr/share/fonts/truetype/fredoka/Fredoka-SemiBold.ttf",
            "/usr/share/fonts/truetype/nunito/Nunito-SemiBold.ttf",
            "/usr/share/fonts/truetype/poppins/Poppins-SemiBold.ttf",
            "/usr/share/fonts/truetype/noto/NotoSans-SemiBold.ttf",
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


def _load_rounded_font(size: int, weight: str = "extrabold") -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    key = (size, weight)
    if key in _font_cache:
        return _font_cache[key]
    path = _find_rounded_font_path(weight=weight)
    if path:
        try:
            f = ImageFont.truetype(path, size=size)
            _font_cache[key] = f
            return f
        except Exception:
            pass
    fallback_weight = "bold" if weight == "extrabold" else "semibold"
    f = _load_font(size, weight=fallback_weight)
    _font_cache[key] = f
    return f


def _find_honeypot_asset() -> Path | None:
    """Locate Honeypot.webp in assets/ or repository root."""
    candidates = [
        REPO_ROOT / "assets" / "Honeypot.webp",
        REPO_ROOT / "assets" / "honeypot.webp",
        REPO_ROOT / "Honeypot.webp",
        REPO_ROOT / "honeypot.webp",
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _compute_fingerprint(asset_path: Path | None) -> str:
    """Compute a deterministic cache key from design version, text, dimensions, and asset metadata."""
    h = hashlib.sha256()
    h.update(DESIGN_VERSION.encode("utf-8"))
    h.update(f"{CARD_WIDTH}x{CARD_HEIGHT}:{BODY_Y0}:{BODY_RADIUS}:{CUTOUT_GAP}".encode("utf-8"))
    h.update(HEADING_TEXT.encode("utf-8"))
    h.update(DESC_LINE_1.encode("utf-8"))
    h.update((DESC_LINE_2_PREFIX + DESC_LINE_2_HIGHLIGHT).encode("utf-8"))
    if asset_path is not None and asset_path.is_file():
        st = asset_path.stat()
        h.update(f"{asset_path.name}:{st.st_size}:{st.st_mtime_ns}".encode("utf-8"))
    elif EMBEDDED_HONEYPOT_WEBP_B64:
        h.update(b"embedded-honeypot-webp:")
        h.update(EMBEDDED_HONEYPOT_WEBP_B64.encode("ascii"))
    else:
        h.update(b"vector-fallback-honeypot")
    return h.hexdigest()[:16]


def _render_fallback_honeypot_icon(width_px: int) -> Image.Image:
    """Render a clean vector honey pot icon if assets/Honeypot.webp has not been placed yet."""
    w = width_px
    h = int(round(width_px * 0.96))
    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # Pot body (warm terracotta/amber ceramic jar)
    d.ellipse((int(w * 0.10), int(h * 0.24), int(w * 0.90), int(h * 0.96)), fill=(217, 134, 48, 255))
    # Subtle warm highlight on left curve
    d.ellipse((int(w * 0.18), int(h * 0.34), int(w * 0.56), int(h * 0.80)), fill=(235, 158, 66, 255))
    # Jar collar & rim
    d.rounded_rectangle(
        (int(w * 0.22), int(h * 0.13), int(w * 0.78), int(h * 0.29)),
        radius=int(h * 0.08),
        fill=(186, 108, 34, 255),
    )
    # Honey pool inside opening
    d.ellipse((int(w * 0.26), int(h * 0.15), int(w * 0.74), int(h * 0.26)), fill=(255, 194, 28, 255))
    # Smooth golden honey drips over the rim
    for dx0, dx1, dy1 in (
        (0.28, 0.42, 0.50),
        (0.41, 0.59, 0.62),
        (0.58, 0.72, 0.46),
    ):
        d.rounded_rectangle(
            (int(w * dx0), int(h * 0.20), int(w * dx1), int(h * dy1)),
            radius=int(w * 0.07),
            fill=(255, 194, 28, 255),
        )
    return img


# ==============================================================================
# VECTOR WARNING TRIANGLE & SILHOUETTE CUTOUT HELPERS
# ==============================================================================

def _draw_warning_triangle(
    draw: ImageDraw.ImageDraw,
    cx: float,
    cy: float,
    size: float,
    fill: tuple[int, int, int, int],
    mark_fill: tuple[int, int, int, int],
) -> None:
    """Draw a crisp rounded equilateral warning triangle with a centered dark exclamation mark."""
    half_w = size * 0.50
    tri_h = size * 0.866
    top_y = cy - tri_h * 0.52
    bot_y = cy + tri_h * 0.48
    corner_r = size * 0.10

    # Three vertices of the triangle, inset slightly so rounded circles at corners form smooth tips
    v_top = (cx, top_y + corner_r)
    v_bl = (cx - half_w + corner_r * 0.9, bot_y - corner_r * 0.6)
    v_br = (cx + half_w - corner_r * 0.9, bot_y - corner_r * 0.6)

    # Rounded corner circles
    for vx, vy in (v_top, v_bl, v_br):
        draw.ellipse((vx - corner_r, vy - corner_r, vx + corner_r, vy + corner_r), fill=fill)

    # Connect corner circles with smooth outer edge strips + inner core triangle
    def _edge_quad(p1: tuple[float, float], p2: tuple[float, float], r: float):
        dx, dy = p2[0] - p1[0], p2[1] - p1[1]
        length = max(1e-6, math.hypot(dx, dy))
        nx, ny = -dy / length * r, dx / length * r
        return [
            (p1[0] + nx, p1[1] + ny),
            (p2[0] + nx, p2[1] + ny),
            (p2[0] - nx, p2[1] - ny),
            (p1[0] - nx, p1[1] - ny),
        ]

    draw.polygon(_edge_quad(v_top, v_br, corner_r), fill=fill)
    draw.polygon(_edge_quad(v_br, v_bl, corner_r), fill=fill)
    draw.polygon(_edge_quad(v_bl, v_top, corner_r), fill=fill)
    draw.polygon([v_top, v_br, v_bl], fill=fill)

    # Centered dark exclamation mark (tapered rounded stem + circular dot)
    stem_top = top_y + tri_h * 0.31
    stem_bot = top_y + tri_h * 0.67
    stem_w = size * 0.115
    draw.rounded_rectangle(
        (cx - stem_w / 2, stem_top, cx + stem_w / 2, stem_bot),
        radius=stem_w / 2,
        fill=mark_fill,
    )
    dot_r = size * 0.068
    dot_cy = top_y + tri_h * 0.805
    draw.ellipse((cx - dot_r, dot_cy - dot_r, cx + dot_r, dot_cy + dot_r), fill=mark_fill)


def _interpolate_honey_rgb(t: float) -> tuple[int, int, int]:
    t = max(0.0, min(1.0, t))
    for i in range(len(BG_GRADIENT_STOPS) - 1):
        t0, c0 = BG_GRADIENT_STOPS[i]
        t1, c1 = BG_GRADIENT_STOPS[i + 1]
        if t0 <= t <= t1:
            local = (t - t0) / max(1e-6, t1 - t0)
            smooth = local * local * (3.0 - 2.0 * local)
            r = int(round(c0[0] + (c1[0] - c0[0]) * smooth))
            g = int(round(c0[1] + (c1[1] - c0[1]) * smooth))
            b = int(round(c0[2] + (c1[2] - c0[2]) * smooth))
            return r, g, b
    return BG_GRADIENT_STOPS[-1][1]


def _fill_honey_gradient_inplace(surface: Image.Image) -> None:
    """Fill card surface with the smooth warm-honey-to-dark-charcoal vertical gradient."""
    w, h = surface.size
    grad_1d = Image.new("RGBA", (1, h))
    full = None
    try:
        px = grad_1d.load()
        denom = max(1, h - 1)
        for y in range(h):
            r, g, b = _interpolate_honey_rgb(y / denom)
            px[0, y] = (r, g, b, 255)
        full = grad_1d.resize((w, h), Image.Resampling.NEAREST)
        surface.paste(full, (0, 0))
    finally:
        if full is not None:
            full.close()
        grad_1d.close()


def _build_silhouette_cutout_mask(
    cw: int,
    ch: int,
    s: int,
    icon_rgba: Image.Image,
    icon_x: int,
    icon_y: int,
) -> Image.Image:
    """Build rounded card body alpha mask with a smooth concave alpha-silhouette cutout for the icon."""
    body_mask = Image.new("L", (cw, ch), 0)
    bdraw = ImageDraw.Draw(body_mask)
    bdraw.rounded_rectangle(
        (BODY_X0 * s, BODY_Y0 * s, BODY_X1 * s, BODY_Y1 * s),
        radius=BODY_RADIUS * s,
        fill=255,
    )

    # Extract visible silhouette (alpha > 12) onto a compact ROI around the icon
    gap_px = CUTOUT_GAP * s
    smooth_r = SHOULDER_SMOOTH_R * s
    pad = gap_px + smooth_r * 2 + 16
    iw, ih = icon_rgba.size

    roi_x0 = max(0, icon_x - pad)
    roi_y0 = max(0, icon_y - pad)
    roi_x1 = min(cw, icon_x + iw + pad)
    roi_y1 = min(ch, icon_y + ih + pad)
    rw, rh = roi_x1 - roi_x0, roi_y1 - roi_y0

    icon_alpha = None
    binary_sil = None
    roi_sil = None
    dilated = None
    body_roi = None
    punched = None
    smoothed = None
    try:
        icon_alpha = icon_rgba.getchannel("A")
        binary_sil = icon_alpha.point(lambda a: 255 if a > 12 else 0)
        roi_sil = Image.new("L", (rw, rh), 0)
        roi_sil.paste(binary_sil, (icon_x - roi_x0, icon_y - roi_y0))

        # Smooth circular dilation by `gap_px` via multi-pass Gaussian + threshold for round silhouette offset
        # (a Gaussian blur of radius r thresholded at ~12 gives a clean isotropic circular dilation without box corners)
        dilated = roi_sil.filter(ImageFilter.GaussianBlur(radius=gap_px * 0.62))
        dilated = dilated.point(lambda v: 255 if v >= 14 else 0)
        # Anti-alias the dilated cutout edge cleanly
        dilated = dilated.filter(ImageFilter.GaussianBlur(radius=2.0 * s))

        body_roi = body_mask.crop((roi_x0, roi_y0, roi_x1, roi_y1))
        punched = ImageChops.subtract(body_roi, dilated)

        # Smoothly round the shoulders where the silhouette cutout meets the flat top edge of the card
        top_edge_local = BODY_Y0 * s - roi_y0
        if 0 <= top_edge_local < rh:
            smoothed = punched.filter(ImageFilter.GaussianBlur(radius=smooth_r * 0.45))
            smoothed = smoothed.point(lambda v: 255 if v >= 128 else 0)
            smoothed = smoothed.filter(ImageFilter.GaussianBlur(radius=1.5 * s))
            # Apply shoulder smoothing only near the upper cutout boundary so bottom corners stay untouched
            blend_h = min(rh, top_edge_local + int(round(ih * 0.55)) + gap_px + smooth_r)
            if blend_h > 0:
                upper_crop = smoothed.crop((0, 0, rw, blend_h))
                try:
                    punched.paste(upper_crop, (0, 0))
                finally:
                    upper_crop.close()

        body_mask.paste(punched, (roi_x0, roi_y0))
        return body_mask
    finally:
        for img in (smoothed, punched, body_roi, dilated, roi_sil, binary_sil, icon_alpha):
            if img is not None:
                img.close()


# ==============================================================================
# PILLOW PNG RENDERER (RUNS IN WORKER THREAD)
# ==============================================================================

def _render_honeypot_card_sync(asset_path: Path | None) -> bytes:
    """Render the 1800x900 transparent Honeypot Warning Card PNG using 2x supersampling."""
    s = SS
    cw, ch = CARD_WIDTH * s, CARD_HEIGHT * s
    target_icon_w = ICON_TARGET_W * s

    # 1. Load & scale the Honeypot icon preserving aspect ratio and transparency
    #    Priority: external assets/Honeypot.webp -> embedded base64 WebP -> vector fallback
    icon_rgba: Image.Image | None = None
    icon_source = None
    if asset_path is not None and asset_path.is_file():
        icon_source = asset_path
    elif EMBEDDED_HONEYPOT_WEBP_B64:
        icon_source = io.BytesIO(base64.b64decode(EMBEDDED_HONEYPOT_WEBP_B64))

    if icon_source is not None:
        try:
            with Image.open(icon_source) as raw_icon:
                src = raw_icon.convert("RGBA")
                try:
                    ow, oh = src.size
                    scale = target_icon_w / max(1, ow)
                    new_h = max(1, int(round(oh * scale)))
                    icon_rgba = src.resize((target_icon_w, new_h), Image.Resampling.LANCZOS)
                finally:
                    src.close()
        except Exception:
            icon_rgba = None

    if icon_rgba is None:
        icon_rgba = _render_fallback_honeypot_icon(target_icon_w)

    canvas = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    body_mask = None
    card_surface = None
    mask_crop = None
    fg_layer = None
    try:
        # Position icon horizontally centered with ~70% of visible alpha silhouette protruding above BODY_Y0
        iw, ih = icon_rgba.size
        alpha_ch = icon_rgba.getchannel("A")
        try:
            vis_bbox = alpha_ch.getbbox() or (0, 0, iw, ih)
        finally:
            alpha_ch.close()

        vis_x0, vis_y0, vis_x1, vis_y1 = vis_bbox
        vis_w = max(1, vis_x1 - vis_x0)
        vis_h = max(1, vis_y1 - vis_y0)

        # Center visible silhouette horizontally on canvas center
        icon_x = int(round((cw / 2) - (vis_x0 + vis_w / 2)))
        # Place visible top so 70% of visible height is above BODY_Y0 and 30% sits in the cutout
        icon_y = int(round(BODY_Y0 * s - vis_y0 - vis_h * ICON_PROTRUDE_RATIO))
        # Clamp top to >= 8px so nothing ever clips at the top canvas edge
        if icon_y + vis_y0 < 8 * s:
            icon_y = 8 * s - vis_y0

        # 2. Build card background surface with honey-to-charcoal gradient + subtle 2.5% grain
        bx0, by0 = BODY_X0 * s, BODY_Y0 * s
        bw, bh = BODY_W * s, BODY_H * s
        card_surface = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        _fill_honey_gradient_inplace(card_surface)
        _apply_fine_grain_inplace(card_surface, opacity=0.025)

        # 3. Build rounded card mask with concave silhouette cutout & composite card body
        body_mask = _build_silhouette_cutout_mask(cw, ch, s, icon_rgba, icon_x, icon_y)
        mask_crop = body_mask.crop((bx0, by0, bx0 + bw, by0 + bh))
        card_surface.putalpha(mask_crop)
        canvas.alpha_composite(card_surface, (bx0, by0))

        # 4. Composite floating Honeypot icon directly on top (zero border, circle, shadow, or glow)
        canvas.alpha_composite(icon_rgba, (icon_x, icon_y))

        # 5. Typography & Vector Warning Icon (isolated transparent layer for crisp anti-aliasing)
        fg_layer = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        fdraw = ImageDraw.Draw(fg_layer)
        cx = cw // 2
        max_content_w = (BODY_W - 110) * s

        # 5a. Single-line uppercase heading with solid golden vector warning triangle
        h_size = HEADING_FONT_SIZE * s
        min_h_size = 44 * s
        icon_ratio = WARN_ICON_SIZE / HEADING_FONT_SIZE
        gap_ratio = 0.34

        while h_size > min_h_size:
            h_font = _load_rounded_font(h_size, weight="extrabold")
            w_icon_sz = int(round(h_size * icon_ratio))
            h_gap = int(round(h_size * gap_ratio))
            if w_icon_sz + h_gap + fdraw.textlength(HEADING_TEXT, font=h_font) <= max_content_w:
                break
            h_size -= 2 * s

        h_font = _load_rounded_font(h_size, weight="extrabold")
        w_icon_sz = int(round(h_size * icon_ratio))
        h_gap = int(round(h_size * gap_ratio))
        text_w = fdraw.textlength(HEADING_TEXT, font=h_font)
        total_head_w = w_icon_sz + h_gap + text_w
        head_start_x = cx - total_head_w / 2

        _draw_warning_triangle(
            fdraw,
            cx=head_start_x + w_icon_sz / 2,
            cy=HEADING_YC * s,
            size=w_icon_sz,
            fill=GOLD_COLOR,
            mark_fill=DARK_EXCLAMATION,
        )
        h_bb = fdraw.textbbox((0, 0), HEADING_TEXT, font=h_font)
        h_y = int(round(HEADING_YC * s - (h_bb[3] - h_bb[1]) / 2 - h_bb[1]))
        fdraw.text((int(round(head_start_x + w_icon_sz + h_gap)), h_y), HEADING_TEXT, font=h_font, fill=GOLD_COLOR)

        # 5b. Two centred description lines with inline golden bold "a softban."
        d_size = DESC_FONT_SIZE * s
        min_d_size = 34 * s
        while d_size > min_d_size:
            d_reg = _load_rounded_font(d_size, weight="semibold")
            d_bold = _load_rounded_font(d_size, weight="extrabold")
            w1 = fdraw.textlength(DESC_LINE_1, font=d_reg)
            w2 = fdraw.textlength(DESC_LINE_2_PREFIX, font=d_reg) + fdraw.textlength(DESC_LINE_2_HIGHLIGHT, font=d_bold)
            if max(w1, w2) <= max_content_w:
                break
            d_size -= 2 * s

        d_reg = _load_rounded_font(d_size, weight="semibold")
        d_bold = _load_rounded_font(d_size, weight="extrabold")

        # Line 1
        l1_w = fdraw.textlength(DESC_LINE_1, font=d_reg)
        l1_bb = fdraw.textbbox((0, 0), DESC_LINE_1, font=d_reg)
        l1_x = int(round(cx - l1_w / 2))
        l1_y = int(round(DESC_LINE1_YC * s - (l1_bb[3] - l1_bb[1]) / 2 - l1_bb[1]))
        fdraw.text((l1_x, l1_y), DESC_LINE_1, font=d_reg, fill=WHITE_COLOR)

        # Line 2 (inline white prefix + bold golden highlight aligned on shared baseline)
        pref_w = fdraw.textlength(DESC_LINE_2_PREFIX, font=d_reg)
        hl_w = fdraw.textlength(DESC_LINE_2_HIGHLIGHT, font=d_bold)
        l2_total_w = pref_w + hl_w
        l2_x = int(round(cx - l2_total_w / 2))
        l2_bb = fdraw.textbbox((0, 0), "Ag", font=d_reg)
        l2_y = int(round(DESC_LINE2_YC * s - (l2_bb[3] - l2_bb[1]) / 2 - l2_bb[1]))
        fdraw.text((l2_x, l2_y), DESC_LINE_2_PREFIX, font=d_reg, fill=WHITE_COLOR)
        fdraw.text((int(round(l2_x + pref_w)), l2_y), DESC_LINE_2_HIGHLIGHT, font=d_bold, fill=GOLD_COLOR)

        canvas.alpha_composite(fg_layer)

        # 6. Downsample 2x -> 1800x900 crisp transparent PNG
        final_img = canvas.resize((CARD_WIDTH, CARD_HEIGHT), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        try:
            final_img.save(out, format="PNG", optimize=True)
            return out.getvalue()
        finally:
            out.close()
            final_img.close()
    finally:
        for img in (fg_layer, mask_crop, body_mask, card_surface, icon_rgba, canvas):
            if img is not None:
                img.close()


# ==============================================================================
# STATIC DISK + MEMORY CACHE ENTRYPOINT
# ==============================================================================

def _read_or_generate_card_sync() -> tuple[bytes, str]:
    asset_path = _find_honeypot_asset()
    fp = _compute_fingerprint(asset_path)
    cache_file = CACHE_DIR / f"warning_card_{fp}.png"

    if cache_file.is_file():
        try:
            return cache_file.read_bytes(), fp
        except OSError:
            pass

    png_bytes = _render_honeypot_card_sync(asset_path)
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        # Clean up older cached versions when design or asset changes
        for old in CACHE_DIR.glob("warning_card_*.png"):
            if old != cache_file:
                try:
                    old.unlink()
                except OSError:
                    pass
        tmp = CACHE_DIR / f".warning_card_{fp}.{os.getpid()}.tmp"
        tmp.write_bytes(png_bytes)
        os.replace(tmp, cache_file)
    except OSError:
        pass

    return png_bytes, fp


async def get_honeypot_warning_card_file() -> discord.File:
    """Return a ready-to-send discord.File for the cached Honeypot Warning Card PNG."""
    global _cached_png_bytes, _cached_fingerprint

    asset_path = _find_honeypot_asset()
    fp = _compute_fingerprint(asset_path)
    if _cached_png_bytes is not None and _cached_fingerprint == fp:
        return discord.File(
            io.BytesIO(_cached_png_bytes),
            filename="honeypot_warning.png",
            description=ACCESSIBLE_WARNING_DESCRIPTION,
        )

    async with _image_semaphore:
        png_bytes, resolved_fp = await _run_image_job(_read_or_generate_card_sync)

    _cached_png_bytes = png_bytes
    _cached_fingerprint = resolved_fp
    return discord.File(
        io.BytesIO(png_bytes),
        filename="honeypot_warning.png",
        description=ACCESSIBLE_WARNING_DESCRIPTION,
    )

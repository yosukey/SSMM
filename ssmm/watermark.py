# watermark.py
import math
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont

from ssmm import config
from ssmm.models import ProjectParameters
from ssmm.utils import resolve_resource_path


def render_watermark_overlay(params: ProjectParameters, width: int, height: int) -> Optional[Image.Image]:
    """Render the watermark as a transparent RGBA overlay of size ``(width, height)``.

    Returns the overlay image, or ``None`` when the watermark is disabled or has no
    text. The drawing logic mirrors the final-video watermark so previews match the
    exported result. Raises ``FileNotFoundError`` if the configured font is missing.
    """
    if not params.add_watermark or not params.watermark_text:
        return None

    font_file = config.BUNDLED_FONTS.get(params.watermark_fontfamily)
    if not font_file:
        raise FileNotFoundError(f"Font definition for '{params.watermark_fontfamily}' not found.")

    font_path = resolve_resource_path(Path('resources') / 'fonts' / font_file)
    if not font_path.exists():
        raise FileNotFoundError(f"Font file not found: {font_path}")

    font_size_px = max(1, int(height * (params.watermark_fontsize / 100)))
    font = ImageFont.truetype(str(font_path), font_size_px)

    rgb_color = config.WATERMARK_COLOR_OPTIONS_RGB.get(params.watermark_color, (255, 255, 255))
    fill_color = (*rgb_color, int(255 * (params.watermark_opacity / 100)))
    # Transparent pixels carry the text color, so resampling during rotation does
    # not pull dark fringes into the edges.
    clear = (*rgb_color, 0)

    bbox = font.getbbox(params.watermark_text)
    # Clamp to at least 1px so unrenderable text does not produce a zero-sized canvas.
    text_width = max(1, bbox[2] - bbox[0])
    text_height = max(1, bbox[3] - bbox[1])

    stamp_img = Image.new('RGBA', (text_width, text_height), clear)
    # Offset by the bbox origin so glyphs that start left of the pen position (or
    # above the ascender line) are not clipped.
    ImageDraw.Draw(stamp_img).text((-bbox[0], -bbox[1]), params.watermark_text, font=font, fill=fill_color)

    angle = -int(params.watermark_rotation) if params.watermark_rotation != "None" else 0

    if params.watermark_tile:
        step_x = max(1, text_width + int(text_width * 0.8))
        step_y = max(1, text_height + int(text_height * 2.0))
        if not angle:
            return _tile(stamp_img, width, height, step_x, step_y, clear)
        # Tile an unrotated canvas that covers the frame at any angle, then rotate it
        # as a whole, so the spacing between rows matches the unrotated layout.
        side = math.ceil(math.hypot(width, height))
        tiled = _tile(stamp_img, side, side, step_x, step_y, clear)
        tiled = tiled.rotate(angle, resample=Image.BILINEAR, fillcolor=clear)
        left, top = (side - width) // 2, (side - height) // 2
        return tiled.crop((left, top, left + width, top + height))

    if angle:
        stamp_img = stamp_img.rotate(angle, expand=True, resample=Image.BILINEAR, fillcolor=clear)
    final_image = Image.new('RGBA', (width, height), clear)
    _composite(final_image, stamp_img, (width - stamp_img.width) // 2, (height - stamp_img.height) // 2)
    return final_image


def _composite(dest: Image.Image, src: Image.Image, x: int, y: int):
    """Alpha-composite ``src`` onto ``dest`` at (x, y); parts outside ``dest`` are dropped.

    Image.paste() with a mask would interpolate the alpha channel instead of
    compositing it (a 50% stamp on a transparent canvas would end up at 25%).
    """
    left, top = max(0, -x), max(0, -y)
    right, bottom = min(src.width, dest.width - x), min(src.height, dest.height - y)
    if right > left and bottom > top:
        dest.alpha_composite(src, dest=(x + left, y + top), source=(left, top, right, bottom))


def _tile(stamp: Image.Image, width: int, height: int, step_x: int, step_y: int, clear) -> Image.Image:
    """Tile ``stamp`` over a canvas, every other row shifted by half a step.

    The grid is anchored at the canvas centre, so a stamp is always centred even
    when the spacing is larger than the canvas.
    """
    canvas = Image.new('RGBA', (width, height), clear)
    center_x = (width - stamp.width) // 2
    center_y = (height - stamp.height) // 2
    rows_above = math.ceil((center_y + stamp.height) / step_y)
    rows_below = math.ceil((height - center_y) / step_y)
    for row in range(-rows_above, rows_below + 1):
        y = center_y + row * step_y
        x_start = center_x + (step_x // 2 if row % 2 else 0)
        x_start -= math.ceil((x_start + stamp.width) / step_x) * step_x
        for x in range(x_start, width, step_x):
            _composite(canvas, stamp, x, y)
    return canvas

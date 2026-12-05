# media_utils.py
"""Pure helpers shared by the validator, the renderer and the UI previews.

Keeping these in one module guarantees that the timeline, the PinP geometry and the
rotation handling are computed identically everywhere (validation report, slide
thumbnails, chapter math and the actual FFmpeg command lines).
"""
import math
from pathlib import Path
from typing import Optional

from ssmm import config


def quantize_duration(duration: float, fps: int) -> float:
    """Round a duration up to a whole number of frames at ``fps``."""
    if not duration or duration <= 0 or not fps or fps <= 0:
        return 0.0
    # Subtract a tiny epsilon so values that are already on the frame grid (e.g. 3.3s
    # at 30 fps -> 99.00000000000001 frames) do not gain an extra frame.
    return math.ceil(duration * fps - 1e-9) / fps


def slide_timeline(slides, fps: int) -> tuple[list[float], float]:
    """Return (start time of each slide, total duration) of the rendered timeline."""
    start_times = []
    current = 0.0
    for idx, slide in enumerate(slides):
        start_times.append(current)
        current += quantize_duration(slide.duration, fps)
        if idx < len(slides) - 1:
            current += quantize_duration(slide.interval_to_next, fps)
    return start_times, current


def normalize_rotation(display_matrix_rotation=None, rotate_tag=None) -> Optional[str]:
    """Convert ffprobe rotation metadata into a clockwise display rotation.

    ffprobe reports the display-matrix rotation counter-clockwise (a portrait phone
    clip is ``-90``), while the legacy ``rotate`` stream tag is clockwise (``90`` for
    the same clip). The result is one of ``"90"``, ``"180"``, ``"270"`` (degrees the
    coded frame must be turned clockwise to be displayed upright) or ``None``.
    """
    degrees = None
    if display_matrix_rotation is not None:
        try:
            degrees = -float(display_matrix_rotation)
        except (TypeError, ValueError):
            degrees = None
    if degrees is None and rotate_tag is not None:
        try:
            degrees = float(rotate_tag)
        except (TypeError, ValueError):
            degrees = None
    if degrees is None:
        return None
    snapped = int(round(degrees / 90.0)) * 90 % 360
    return str(snapped) if snapped else None


def is_quarter_turn(rotation: Optional[str]) -> bool:
    return rotation in ("90", "270")


def rotation_filters(rotation: Optional[str]) -> list[str]:
    """FFmpeg filters that turn the coded frame upright (input decoded with -noautorotate)."""
    if rotation == "90":
        return ["transpose=clock"]
    if rotation == "180":
        return ["hflip", "vflip"]
    if rotation == "270":
        return ["transpose=cclock"]
    return []


def _parse_ratio(ratio_str) -> Optional[float]:
    if not ratio_str or ':' not in str(ratio_str) or ratio_str == '0:1':
        return None
    try:
        num, den = map(int, str(ratio_str).split(':'))
    except (TypeError, ValueError):
        return None
    if num <= 0 or den <= 0:
        return None
    return num / den


def has_dar_override(tech_info: dict) -> bool:
    """True when the DAR metadata differs from the coded width/height ratio."""
    w, h = tech_info.get('width', 0) or 0, tech_info.get('height', 0) or 0
    dar = _parse_ratio(tech_info.get('dar'))
    return bool(w > 0 and h > 0 and dar is not None and abs((w / h) - dar) > 1e-4)


def display_dimensions(tech_info: dict) -> tuple[int, int]:
    """Width/height of the video as displayed (after rotation)."""
    w, h = tech_info.get('width', 0) or 0, tech_info.get('height', 0) or 0
    if is_quarter_turn(tech_info.get('rotate')):
        w, h = h, w
    return w, h


def display_aspect_ratio(tech_info: dict) -> Optional[float]:
    """Displayed aspect ratio, honouring DAR metadata and rotation; None if unknown."""
    w, h = display_dimensions(tech_info)
    if w <= 0 or h <= 0:
        return None
    aspect = w / h
    dar = _parse_ratio(tech_info.get('dar'))
    if dar is not None:
        # DAR describes the coded (un-rotated) frame; invert it for a quarter turn.
        aspect = (1.0 / dar) if is_quarter_turn(tech_info.get('rotate')) else dar
    return aspect


def pinp_geometry(tech_info: dict, video_scale: float, video_position: Optional[str],
                  output_width: int, output_height: int) -> Optional[dict]:
    """Size and top-left position of the PinP video in the output frame.

    Used by the renderer, the thumbnails and the validation report. The size is
    rounded to even pixels (at least 2) for 4:2:0 encoding; an unknown position
    falls back to ``Center``. Returns None if the video's dimensions are unknown.
    """
    aspect_ratio = display_aspect_ratio(tech_info)
    if aspect_ratio is None:
        return None

    height_float = output_height * video_scale / 100.0
    width = max(2, round(height_float * aspect_ratio / 2) * 2)
    height = max(2, round(height_float / 2) * 2)

    free_x, free_y = output_width - width, output_height - height
    positions = {
        'Center': (free_x / 2, free_y / 2),
        'Upper Left': (0, 0),
        'Upper Right': (free_x, 0),
        'Bottom Left': (0, free_y),
        'Bottom Right': (free_x, free_y),
    }
    x, y = positions.get(video_position, positions['Center'])
    return {'x': math.floor(x), 'y': math.floor(y), 'width': width, 'height': height}


def normalize_video_effects(effects) -> list[str]:
    """Drop unknown/duplicate effects and resolve combinations the renderer cannot apply.

    Applies the same rules as the effects dialog: at most one effect each from the
    Shape and Color groups, and no Color, Blur or Pixelate together with Chroma.
    """
    if not isinstance(effects, (list, tuple)):
        return []
    result = []
    for effect in effects:
        if isinstance(effect, str) and effect in config.VIDEO_EFFECT_MAP and effect != "None" and effect not in result:
            result.append(effect)
    for group in ("Shape", "Color"):
        members = [e for e in result if e in config.EFFECT_GROUPS[group]]
        result = [e for e in result if e not in members[1:]]
    if "Chroma" in result:
        result = [e for e in result if e not in config.CHROMA_KEY_CONFLICTS]
    return result


def find_project_pdfs(folder: Optional[Path]) -> list[Path]:
    """All PDF files directly inside ``folder``, sorted for a deterministic choice."""
    if not folder or not Path(folder).is_dir():
        return []
    return sorted(Path(folder).glob('*.[pP][dD][fF]'))


def find_project_pdf(folder: Optional[Path]) -> Optional[Path]:
    pdfs = find_project_pdfs(folder)
    return pdfs[0] if pdfs else None


def format_duration_suffix(total_seconds: float) -> str:
    """Format a duration as ``"<m>m<s>s"`` / ``"<s>s"`` for output file names."""
    total = int(round(max(0.0, total_seconds)))
    minutes, secs = divmod(total, 60)
    return f"{minutes}m{secs}s" if minutes > 0 else f"{secs}s"


def plays_as_video(slide) -> bool:
    """Whether a slide's material is treated as video in the UI (player, selection).

    Probed materials follow their streams, so an audio-only .mp4/.mov is audio. When
    probing failed (no stream information at all), fall back to the file extension.
    """
    if slide.is_video:
        return True
    if slide.tech_info or slide.audio_streams or not slide.filename:
        return False
    return slide.filename.lower().endswith(config.SUPPORTED_VIDEO_FORMATS)


# ffprobe color_space values mapped to the scale filter's color matrix names.
_SCALE_COLOR_MATRICES = {
    'bt709': 'bt709',
    'smpte170m': 'bt601',
    'bt470bg': 'bt601',
    'smpte240m': 'smpte240m',
    'fcc': 'fcc',
    'bt2020nc': 'bt2020',
    'bt2020c': 'bt2020',
}


def source_color_matrix(tech_info: dict) -> str:
    """The YUV matrix of a video stream, as a scale filter color matrix name.

    Untagged streams follow the usual player convention: BT.601 below 720 lines,
    BT.709 from 720 lines up.
    """
    tagged = _SCALE_COLOR_MATRICES.get(tech_info.get('color_space'))
    if tagged:
        return tagged
    height = tech_info.get('height') or 0
    return 'bt601' if isinstance(height, int) and 0 < height < 720 else 'bt709'


# Luma coefficients (Kr, Kb) of the scale filter's color matrices.
_MATRIX_COEFFICIENTS = {
    'bt601': (0.299, 0.114),
    'bt709': (0.2126, 0.0722),
    'bt2020': (0.2627, 0.0593),
    'smpte240m': (0.212, 0.087),
    'fcc': (0.30, 0.11),
}


def chroma_key_filter(matrix: str) -> str:
    """The chromakey filter with the key given in limited-range YUV of ``matrix``.

    chromakey would otherwise convert the RGB key with BT.601, which misses the
    key on BT.709 video. The input must already be limited range.
    """
    kr, kb = _MATRIX_COEFFICIENTS[matrix]
    r, g, b = (c / 255 for c in config.CHROMA_KEY_COLOR_RGB)
    y = kr * r + (1 - kr - kb) * g + kb * b
    u = 128 + 224 * (b - y) / (2 * (1 - kb))
    v = 128 + 224 * (r - y) / (2 * (1 - kr))
    color = "0x80{:02X}{:02X}".format(*(max(0, min(255, round(c))) for c in (u, v)))
    return (f"chromakey=color={color}:yuv=1:similarity={config.CHROMA_KEY_SIMILARITY}:"
            f"blend={config.CHROMA_KEY_BLEND}")


_RGB_PIX_FMT_PREFIXES = ('rgb', 'bgr', 'argb', 'abgr', 'gbr', '0rgb', '0bgr', 'x2rgb', 'x2bgr', 'pal8')


def is_rgb_pix_fmt(pix_fmt) -> bool:
    """Whether frames of this FFmpeg pixel format are RGB rather than YUV/gray."""
    return isinstance(pix_fmt, str) and pix_fmt.startswith(_RGB_PIX_FMT_PREFIXES)


_PALETTED_PIX_FMTS = {'pal8', 'rgb8', 'bgr8', 'rgb4', 'bgr4', 'rgb4_byte', 'bgr4_byte'}


def is_paletted_pix_fmt(pix_fmt) -> bool:
    """Whether swscale converts this RGB format through a palette (always with BT.601)."""
    return pix_fmt in _PALETTED_PIX_FMTS


def has_alpha_pix_fmt(pix_fmt) -> bool:
    """Whether this FFmpeg pixel format carries an alpha channel."""
    if not isinstance(pix_fmt, str):
        return False
    return (pix_fmt.startswith(('yuva', 'gbrap', 'ya', 'argb', 'abgr', 'rgba', 'bgra',
                                'uyva', 'vuya', 'ayuv'))
            or pix_fmt == 'pal8')

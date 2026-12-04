"""Every PinP effect combination on every kind of source, checked against fixed rules.

The PinP filter chain combines FFmpeg filters whose pixel formats differ; FFmpeg
connects them by inserting conversions on its own, and its choices differ between
versions. Rather than one test per known case, each combination is checked for:

* rendering at all, with the exact frame count;
* no conversion inserted by FFmpeg that changes colours (RGB <-> YUV, gray <-> colour,
  full <-> limited range); every such conversion must be explicit in the chain;
* colours and transparency matching a reference model of the effects.

These renders take a few minutes, so they run only with SSMM_RENDER_MATRIX=1 (CI does).
"""
import itertools
import os
import re
import shutil
import subprocess
from types import SimpleNamespace

import pytest
from PIL import Image

from ssmm.media_utils import has_alpha_pix_fmt, is_rgb_pix_fmt, normalize_video_effects
from ssmm.models import ProjectParameters, Slide
from ssmm.validator import ProjectValidator
from ssmm.video_processing import VideoProcessor

pytestmark = [
    pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg not installed"),
    pytest.mark.skipif(os.environ.get("SSMM_RENDER_MATRIX") != "1", reason="set SSMM_RENDER_MATRIX=1 to run"),
]

W, H = 640, 360
ORANGE, GREEN, PAGE = (200, 100, 50), (0, 177, 64), (255, 0, 255)
FPS, DURATION = 30, 0.2

# Source frame: orange left half, green screen top right, transparent (or black)
# bottom right. The sample points sit inside the inscribed circle and well away
# from the quadrant edges, so Blur/Pixelate/Circle leave them unchanged.
SAMPLES = [(220, 120), (420, 120), (420, 240), (220, 240)]


def _yuv(matrix, rng, fmt, tags):
    # Tagged on the frames as well: recent FFmpeg ignores the tag options for some codecs.
    csp = {"bt709": "bt709", "bt601": "smpte170m"}[matrix]
    prim = {"bt709": "bt709", "bt601": "smpte170m"}[matrix]
    return ["-vf", f"scale=out_color_matrix={matrix}:out_range={rng},format={fmt},"
                   f"setparams=colorspace={csp}:color_primaries={prim}:color_trc={prim}:range={rng}",
            "-movflags", "+write_colr", *tags]


_BT709_TAGS = ["-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709"]

# name: (has alpha, ffmpeg arguments, extension, check colours)
SOURCES = {
    "h264_yuv420p_bt709": (False, _yuv("bt709", "tv", "yuv420p", _BT709_TAGS) + ["-c:v", "libx264", "-qp", "0"], "mp4", True),
    "h264_yuv420p_bt601": (False, _yuv("bt601", "tv", "yuv420p", ["-colorspace", "smpte170m"]) + ["-c:v", "libx264", "-qp", "0"], "mp4", True),
    "h264_yuv420p10_full": (False, _yuv("bt709", "pc", "yuv420p10le", _BT709_TAGS + ["-color_range", "pc"]) + ["-c:v", "libx264", "-qp", "0"], "mp4", True),
    # Full-range 8-bit H.264, decoded as yuvj420p. (Converting to yuvj420p directly
    # is wrong on FFmpeg 7.0, so the source is made as full-range yuv420p.)
    "h264_yuvj420p": (False, _yuv("bt709", "pc", "yuv420p", _BT709_TAGS + ["-color_range", "pc"]) + ["-c:v", "libx264", "-qp", "0"], "mp4", True),
    "prores_yuv422p10": (False, _yuv("bt709", "tv", "yuv422p10le", _BT709_TAGS) + ["-c:v", "prores_ks"], "mov", True),
    "qtrle_rgb24": (False, ["-c:v", "qtrle", "-pix_fmt", "rgb24"], "mov", True),
    "qtrle_argb": (True, ["-c:v", "qtrle", "-pix_fmt", "argb"], "mov", True),
    "prores4444_alpha": (True, _yuv("bt709", "tv", "yuva444p10le", _BT709_TAGS) + ["-c:v", "prores_ks", "-profile:v", "4444"], "mov", True),
    "png_pal8_alpha": (True, ["-c:v", "png"], "mov", True),
    "ffv1_gray": (False, ["-c:v", "ffv1", "-pix_fmt", "gray"], "avi", False),
    "h264_yuv422p10_full_rotated": (False, _yuv("bt709", "pc", "yuv422p10le", _BT709_TAGS + ["-color_range", "pc"]) + ["-c:v", "libx264"], "mp4", False),
}

SHAPES = [None, "Circle", "Chroma", "Vignette"]
COLORS = [None, "Grayscale", "Sepia", "Negative"]
PROCESSING = [[], ["HFlip"], ["VFlip"], ["Blur"], ["Pixelate"], ["HFlip", "VFlip", "Blur", "Pixelate"]]
EFFECT_SETS = list(dict.fromkeys(
    tuple(normalize_video_effects([e for e in (shape, color) if e] + list(processing)))
    for shape, color, processing in itertools.product(SHAPES, COLORS, PROCESSING)))


@pytest.fixture(scope="module")
def sources(tmp_path_factory):
    folder = tmp_path_factory.mktemp("matrix_sources")
    frame = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    frame.paste(ORANGE + (255,), (0, 0, W // 2, H))
    frame.paste(GREEN + (255,), (W // 2, 0, W, H // 2))
    frame.save(folder / "rgba.png")
    frame.convert("RGB").save(folder / "rgb.png")
    frame.convert("P", palette=Image.Palette.ADAPTIVE).save(folder / "pal8.png")  # keeps transparency
    paths = {}
    for name, (alpha, args, ext, _check) in SOURCES.items():
        image = "pal8.png" if name.startswith("png_pal8") else ("rgba.png" if alpha else "rgb.png")
        path = folder / f"{name}.{ext}"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-loop", "1", "-i", str(folder / image), "-t", str(DURATION),
                        "-r", str(FPS), *args, str(path)], check=True)
        if name.endswith("_rotated"):
            rotated = folder / f"{name}_r.mov"
            subprocess.run(["ffmpeg", "-v", "error", "-y", "-display_rotation", "90", "-i", str(path), "-c", "copy",
                            str(rotated)], check=True)
            path = rotated
        paths[name] = path
    Image.new("RGB", (W, H), PAGE).save(folder / "page.png")
    return folder, paths


class _LoggingProcessor(VideoProcessor):
    """Runs FFmpeg with verbose logging and keeps the log."""

    def __init__(self):
        super().__init__()
        self.logs = []

    def _run_subprocess(self, command_list, capture_output=False, timeout_sec=None):
        command = [str(c) for c in command_list]
        if "-loglevel" in command:
            command[command.index("-loglevel") + 1] = "verbose"
        else:
            command[1:1] = ["-loglevel", "verbose"]
        result = subprocess.run(command, capture_output=True, text=True, errors="replace")
        self.logs.append(result.stderr + result.stdout)
        if result.returncode != 0:
            raise RuntimeError(result.stderr[-3000:])
        return result.stdout


def _family(pix_fmt: str) -> str:
    if is_rgb_pix_fmt(pix_fmt):
        return "rgb"
    if pix_fmt.startswith(("gray", "ya8", "ya16")):
        return "gray"
    return "yuvj" if pix_fmt.startswith("yuvj") else "yuv"


_AUTO_SCALE = re.compile(
    r"\[(auto_scale_\d+) @ [^\]]+\] w:\d+ h:\d+ fmt:(\S+)(?: csp:(\S+) range:(\S+))? sar:\S+ -> "
    r"w:\d+ h:\d+ fmt:(\S+)(?: csp:(\S+) range:(\S+))? sar:")


def _colour_changing_conversions(log: str) -> list[str]:
    # FFmpeg 7.1 and later also log the colour space and range of each side.
    details = {m[0]: m[1:] for m in _AUTO_SCALE.findall(log)}
    found = []
    for name, before, after in re.findall(
            r"auto-inserting filter '(auto_scale_\d+)' between the filter '([^']+)' and the filter '([^']+)'", log):
        if name not in details:
            found.append(f"{before} -> {after}: unknown conversion")
            continue
        src, src_csp, src_range, dst, dst_csp, dst_range = details[name]
        changed = _family(src) != _family(dst)
        for a, b in ((src_csp, dst_csp), (src_range, dst_range)):
            changed |= bool(a and b and "unknown" not in (a, b) and a != b)
        if changed:
            found.append(f"{before} -> {after}: {src} {src_csp} {src_range} -> {dst} {dst_csp} {dst_range}")
    return found


def _expected(region, effects, alpha_source):
    """Colour expected at a sample point, or PAGE where the slide shows through."""
    if region == "green" and "Chroma" in effects:
        return PAGE
    if region == "empty":
        if alpha_source and "Chroma" not in effects:   # Chroma replaces the alpha
            return PAGE
        color = (0, 0, 0)
    else:
        color = ORANGE if region == "orange" else GREEN
    if "Chroma" in effects:   # green spill limiter
        r, g, b = color
        color = (r, min(g, max(r, b)), b)
    if "Grayscale" in effects:
        y = round(0.2126 * color[0] + 0.7152 * color[1] + 0.0722 * color[2])
        color = (y, y, y)
    elif "Sepia" in effects:
        r, g, b = color
        color = tuple(min(255, round(a * r + b_ * g + c * b)) for a, b_, c in
                      ((.393, .769, .189), (.349, .686, .168), (.272, .534, .131)))
    elif "Negative" in effects:
        color = tuple(255 - c for c in color)
    return color


def _region(x, y, effects):
    if "HFlip" in effects:
        x = W - 1 - x
    if "VFlip" in effects:
        y = H - 1 - y
    if x < W // 2:
        return "orange"
    return "green" if y < H // 2 else "empty"


def _frame(path):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-frames:v", "1", "-vf",
                          "scale=in_color_matrix=bt709:in_range=tv,format=rgb24", "-f", "rawvideo", "-"],
                         capture_output=True, check=True).stdout
    return lambda x, y: tuple(raw[(y * W + x) * 3:(y * W + x) * 3 + 3])


@pytest.mark.parametrize("effects", EFFECT_SETS, ids=lambda e: "+".join(e) or "none")
@pytest.mark.parametrize("source", list(SOURCES))
def test_pinp_effect_matrix(sources, source, effects, tmp_path):
    folder, paths = sources
    alpha, _args, _ext, check_colours = SOURCES[source]
    video = paths[source]
    slide = Slide(filename=video.name, video_scale=100, video_effects=list(effects))
    ProjectValidator().analyze_material(video, slide)
    assert has_alpha_pix_fmt(slide.tech_info.get("pix_fmt")) == alpha, slide.tech_info.get("pix_fmt")

    processor = _LoggingProcessor()
    out = tmp_path / "seg.mov"
    model = SimpleNamespace(parameters=ProjectParameters(resolution=f"{W}x{H}", fps=FPS))
    processor._overlay_video_on_image(model, folder / "page.png", video, out, "libx264", slide)

    frames = subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-select_streams", "v",
                             "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(out)],
                            capture_output=True, text=True, check=True).stdout.strip()
    assert int(frames) == round(DURATION * FPS)

    conversions = [c for log in processor.logs for c in _colour_changing_conversions(log)]
    assert not conversions, conversions

    if not check_colours:
        return
    pixel = _frame(out)
    for x, y in SAMPLES:
        expected = _expected(_region(x, y, effects), effects, alpha)
        actual = pixel(x, y)
        if "Vignette" in effects and expected != PAGE:
            # Darkened towards the edges by a factor this far from the centre.
            assert all(0.6 * e - 8 <= a <= e + 8 for a, e in zip(actual, expected)), ((x, y), actual, expected)
        else:
            assert all(abs(a - e) <= 10 for a, e in zip(actual, expected)), ((x, y), actual, expected)
    if "Circle" in effects:
        assert all(abs(a - e) <= 10 for a, e in zip(pixel(12, 12), PAGE)), pixel(12, 12)

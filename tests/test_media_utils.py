from types import SimpleNamespace

import pytest

from ssmm.media_utils import (display_aspect_ratio, format_duration_suffix, has_dar_override,
                              normalize_rotation, normalize_video_effects, pinp_geometry, plays_as_video,
                              quantize_duration, rotation_filters, slide_timeline)


def test_quantize_rounds_up_to_frame_grid():
    assert quantize_duration(1.01, 30) == pytest.approx(31 / 30)
    assert quantize_duration(3.3, 30) == pytest.approx(3.3)  # already on the grid
    assert quantize_duration(0, 30) == 0.0
    assert quantize_duration(2.0, 0) == 0.0


@pytest.mark.parametrize("matrix, tag, expected", [
    (-90, None, "90"),      # portrait phone clip as reported by current ffprobe
    (90, None, "270"),
    (-180, None, "180"),
    (180, None, "180"),
    ("-90.00", None, "90"),
    (None, "90", "90"),     # legacy clockwise 'rotate' tag
    (None, "270", "270"),
    (0, None, None),
    (None, None, None),
])
def test_normalize_rotation(matrix, tag, expected):
    assert normalize_rotation(matrix, tag) == expected


def test_rotation_filters():
    assert rotation_filters("90") == ["transpose=clock"]
    assert rotation_filters("270") == ["transpose=cclock"]
    assert rotation_filters("180") == ["hflip", "vflip"]
    assert rotation_filters(None) == []


def test_display_aspect_ratio_handles_rotation_and_dar():
    assert display_aspect_ratio({'width': 1920, 'height': 1080}) == pytest.approx(16 / 9)
    assert display_aspect_ratio({'width': 1920, 'height': 1080, 'rotate': "90"}) == pytest.approx(9 / 16)
    anamorphic = {'width': 1440, 'height': 1080, 'dar': '16:9'}
    assert display_aspect_ratio(anamorphic) == pytest.approx(16 / 9)
    assert has_dar_override(anamorphic)
    assert display_aspect_ratio({**anamorphic, 'rotate': "270"}) == pytest.approx(9 / 16)
    assert display_aspect_ratio({'width': 0, 'height': 0}) is None


@pytest.mark.parametrize("seconds, expected", [
    (299.6, "5m0s"),   # not "4m60s"
    (59.4, "59s"),
    (61, "1m1s"),
    (0, "0s"),
])
def test_format_duration_suffix(seconds, expected):
    assert format_duration_suffix(seconds) == expected


def test_slide_timeline_ignores_last_interval():
    slides = [SimpleNamespace(duration=2.0, interval_to_next=1),
              SimpleNamespace(duration=1.01, interval_to_next=1),
              SimpleNamespace(duration=3.0, interval_to_next=5)]
    starts, total = slide_timeline(slides, 30)
    assert starts == pytest.approx([0.0, 3.0, 3.0 + 31 / 30 + 1])
    assert total == pytest.approx(3.0 + 31 / 30 + 1 + 3.0)


def test_display_aspect_ratio_rejects_zero_width():
    assert display_aspect_ratio({'width': 0, 'height': 1080}) is None


def test_pinp_geometry_size_position_and_fallbacks():
    info = {'width': 1920, 'height': 1080}
    assert pinp_geometry(info, 50, 'Bottom Right', 1920, 1080) == {'x': 960, 'y': 540, 'width': 960, 'height': 540}
    # Unknown position falls back to Center, as in the renderer.
    assert pinp_geometry(info, 50, None, 1920, 1080) == pinp_geometry(info, 50, 'Center', 1920, 1080)
    # Never rounds down to a 0 px dimension (FFmpeg reads 0 as "keep the input size").
    tall = pinp_geometry({'width': 20, 'height': 1000}, 5, 'Center', 426, 240)
    assert tall['width'] >= 2 and tall['height'] >= 2
    assert pinp_geometry({'width': 0, 'height': 0}, 50, 'Center', 1920, 1080) is None


def test_normalize_video_effects_applies_dialog_rules():
    assert normalize_video_effects(["Chroma", "Grayscale", "Blur", "HFlip"]) == ["Chroma", "HFlip"]
    assert normalize_video_effects(["Blur", "Blur", "Sepia", "Negative", "Unknown", "None", 3]) == ["Blur", "Sepia"]
    assert normalize_video_effects(["Circle", "Vignette"]) == ["Circle"]
    assert normalize_video_effects("Circle") == []


def test_plays_as_video_falls_back_to_extension_only_without_probe_data():
    def slide(filename, is_video=False, tech_info=None, audio_streams=None):
        return SimpleNamespace(filename=filename, is_video=is_video, tech_info=tech_info or {},
                               audio_streams=audio_streams or [])
    assert plays_as_video(slide("clip.mp4", is_video=True, tech_info={'width': 2}))
    assert not plays_as_video(slide("voice.mp4", audio_streams=[{'index': 0}]))  # probed audio-only
    assert plays_as_video(slide("broken.mp4"))  # probing failed
    assert not plays_as_video(slide("song.mp3"))
    assert not plays_as_video(slide(None))


def test_alpha_pixel_formats():
    from ssmm.media_utils import has_alpha_pix_fmt
    for fmt in ("yuva420p", "yuva444p12le", "gbrap", "ya8", "argb", "rgba64le", "bgra", "pal8",
                "uyva", "vuya", "ayuv64le"):
        assert has_alpha_pix_fmt(fmt), fmt
    for fmt in ("yuv420p", "yuyv422", "uyvy422", "rgb24", "bgr0", "gbrp", "gray", None):
        assert not has_alpha_pix_fmt(fmt), fmt

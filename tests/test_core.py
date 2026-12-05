import shutil
import sys
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from ssmm import config
from ssmm.media_utils import quantize_duration
from ssmm.models import ProjectParameters, Slide
from ssmm.settings_manager import SettingsManager
from ssmm.validator import ProjectValidator
from ssmm.video_processing import OutputCommitError, VideoProcessor

HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _make_pdf(path: Path, pages: int = 2):
    images = [Image.new("RGB", (320, 180), (40 * i, 80, 120)) for i in range(pages)]
    images[0].save(path, "PDF", save_all=True, append_images=images[1:])


# --- settings loading -------------------------------------------------------

def test_legacy_labels_and_types_are_coerced(qapp):
    manager = SettingsManager(main_window=None)
    params = ProjectParameters()
    params.encoding_mode = "Bitrate (VBR)"          # label stored by older versions
    params.encoding_pass = "2-Pass"
    params.normalize_loudness_mode = "1-Pass (Faster)"
    params.encoding_value = "4000"
    params.add_watermark = "true"
    params.watermark_opacity = 250
    params.hardware_encoding = "UnknownGPU"
    manager._coerce_and_validate_parameters(params)
    assert params.encoding_mode == "VBR"
    assert params.encoding_pass == "TWO_PASS"
    assert params.normalize_loudness_mode == "ONE_PASS"
    assert params.encoding_value == 4000
    assert params.add_watermark is True
    assert params.watermark_opacity == 100
    assert params.hardware_encoding is None


def test_mpeg4_quality_value_uses_qscale_range(qapp):
    manager = SettingsManager(main_window=None)
    params = ProjectParameters(codec='MPEG-4 Part 2', encoding_mode="QUALITY", encoding_value=45)
    manager._coerce_and_validate_parameters(params)
    assert params.encoding_value == 31


# --- validator ------------------------------------------------------------

def test_pdf_structure_ignores_stale_cancel_flag(tmp_path):
    pdf = tmp_path / "deck.pdf"
    _make_pdf(pdf, pages=3)
    validator = ProjectValidator()
    validator.cancel()  # left over from a cancelled validation run
    assert validator.get_pdf_structure(pdf)['page_count'] == 3
    validator.start_validation()
    assert not validator.is_canceled()


def test_file_hash_full_and_sampled(tmp_path, monkeypatch):
    validator = ProjectValidator()
    small = tmp_path / "a.mp3"
    small.write_bytes(b"x" * 1000)
    assert len(validator.get_file_hash(small)) == 64

    monkeypatch.setattr(config, "FULL_HASH_MAX_BYTES", 100)
    monkeypatch.setattr(config, "SAMPLED_HASH_BLOCK_BYTES", 10)
    big = tmp_path / "b.mp4"
    big.write_bytes(bytes(range(256)) * 4)
    first = validator.get_file_hash(big)
    data = bytearray(big.read_bytes())
    data[-1] ^= 0xFF  # change inside the sampled tail block
    big.write_bytes(bytes(data))
    validator.file_hash_cache.clear()
    assert validator.get_file_hash(big) != first


def test_snapshot_reports_unreadable_files_consistently(tmp_path, monkeypatch):
    _make_pdf(tmp_path / "deck.pdf")
    (tmp_path / "ok.mp3").write_bytes(b"audio")
    (tmp_path / "bad.mp3").write_bytes(b"audio")
    (tmp_path / "notes.txt").write_text("ignored")
    validator = ProjectValidator()
    real = validator.get_file_hash
    monkeypatch.setattr(validator, "get_file_hash", lambda p: "" if p.name == "bad.mp3" else real(p))
    snapshot, unreadable = validator.snapshot_project_files(tmp_path)
    assert set(snapshot) == {"deck.pdf", "ok.mp3"}
    assert unreadable == ["bad.mp3"]
    # A second snapshot (as taken before rendering) compares equal.
    assert validator.snapshot_project_files(tmp_path)[0] == snapshot


# --- renderer ---------------------------------------------------------------

def test_encoding_options():
    vp = VideoProcessor()
    params = ProjectParameters(codec="H.264/MPEG-4 AVC", encoding_mode="VBR", encoding_value=3000, encoding_pass="TWO_PASS")
    opts = vp._get_video_encoding_options(params, pass_num=2)
    assert '-level' not in opts
    assert opts[opts.index('-pass') + 1] == '2'
    assert opts[opts.index('-maxrate') + 1] == '4500k'

    nvenc = ProjectParameters(codec="H.264/MPEG-4 AVC", hardware_encoding="NVIDIA", encoding_mode="CBR",
                              encoding_value=3000, encoding_pass="TWO_PASS")
    opts = vp._get_video_encoding_options(nvenc)
    assert '-pass' not in opts and opts[opts.index('-multipass') + 1] == 'fullres'
    assert not vp._uses_two_pass(nvenc, 'h264_nvenc')

    qsv = ProjectParameters(codec="H.264/MPEG-4 AVC", hardware_encoding="Intel", encoding_mode="VBR",
                            encoding_pass="TWO_PASS")
    assert '-pass' not in vp._get_video_encoding_options(qsv)


def test_commit_output_keeps_render_when_destination_is_locked(tmp_path):
    rendered = tmp_path / "out.tmp.mp4"
    rendered.write_bytes(b"video")
    blocked = tmp_path / "out.mp4"
    blocked.mkdir()
    (blocked / "keep").write_text("x")  # a non-empty directory cannot be replaced
    with pytest.raises(OutputCommitError) as excinfo:
        VideoProcessor._commit_output(rendered, blocked)
    assert rendered.exists()
    assert str(rendered) in str(excinfo.value)


def test_ffmetadata_escape():
    assert VideoProcessor._escape_ffmetadata("a=b;c#d\\e\nf") == "a\\=b\\;c\\#d\\\\e\\\nf"


def test_chapter_metadata_matches_timeline(tmp_path):
    vp = VideoProcessor()
    model = type("M", (), {})()
    model.parameters = ProjectParameters(fps=30)
    model.slides = [Slide(duration=2.0, interval_to_next=1, chapter_title="A"),
                    Slide(duration=1.01, interval_to_next=1),
                    Slide(duration=3.0, chapter_title="B")]
    path = tmp_path / "meta.txt"
    vp._generate_ffmetadata(model, path)
    text = path.read_text()
    assert "START=0\nEND=5033\ntitle=A" in text
    assert "START=5033\nEND=8033\ntitle=B" in text


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("matrix_rotation", [-90, 90, 180])
def test_rotation_filters_match_ffmpeg_autorotate(tmp_path, matrix_rotation):
    from ssmm.media_utils import normalize_rotation, rotation_filters

    def run(*args):
        subprocess.run(["ffmpeg", "-v", "error", "-y", *args], check=True)

    src = tmp_path / "src.mp4"
    rotated = tmp_path / "rot.mp4"
    run("-f", "lavfi", "-i", "testsrc=s=96x64:r=5:d=1", "-c:v", "libx264", "-pix_fmt", "yuv444p", str(src))
    run("-display_rotation", str(matrix_rotation), "-i", str(src), "-c", "copy", str(rotated))
    run("-i", str(rotated), "-frames:v", "1", "-vf", "format=rgb24", str(tmp_path / "auto.png"))
    filters = ",".join(rotation_filters(normalize_rotation(matrix_rotation)) + ["format=rgb24"])
    run("-noautorotate", "-i", str(rotated), "-frames:v", "1", "-vf", filters, str(tmp_path / "app.png"))
    assert Image.open(tmp_path / "auto.png").tobytes() == Image.open(tmp_path / "app.png").tobytes()


# --- UI helpers -------------------------------------------------------------

def test_emitting_stream_emits_whole_lines(qapp):
    from ssmm.main_window import EmittingStream
    stream = EmittingStream()
    lines = []
    stream.text_written.connect(lambda text, source: lines.append(text))
    print("hello", file=stream)
    stream.write("partial")
    assert lines == ["hello"]
    stream.flush()
    assert lines == ["hello", "partial"]


@pytest.mark.parametrize("version, expected", [
    ("1.2.0", "1.2.0"),
    ("1.2.0-3-gabc1234", "1.2.0"),
    ("abc1234", None),
])
def test_release_version_parsing(version, expected):
    from ssmm.main_window import MainWindow
    parsed = MainWindow._release_version(version)
    assert (str(parsed) if parsed else None) == expected


def test_letterbox_matches_output_aspect():
    from ssmm.ui_helpers import letterbox_to_output
    page = Image.new("RGB", (400, 300))  # 4:3 page
    framed = letterbox_to_output(page, 1920, 1080)
    assert framed.size == (533, 300)
    assert letterbox_to_output(Image.new("RGB", (320, 180)), 1920, 1080).size == (320, 180)


def test_settings_round_trip_and_legacy_file(tmp_path, qapp, monkeypatch):
    from types import SimpleNamespace
    from PySide6.QtWidgets import QMessageBox
    from ssmm.models import ProjectModel
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: QMessageBox.Ok))

    _make_pdf(tmp_path / "deck.pdf", pages=2)
    (tmp_path / "[001]a.mp3").write_bytes(b"audio")
    fake_window = SimpleNamespace(validator=ProjectValidator(), __version__="test")
    manager = SettingsManager(main_window=fake_window)

    model = ProjectModel(project_folder=tmp_path)
    model.parameters = ProjectParameters(encoding_mode="CBR", encoding_value=5000, encoding_pass="TWO_PASS")
    model.slides = [Slide(filename="[001]a.mp3", chapter_title="Intro", interval_to_next=2, transition_to_next="Fade"),
                    Slide(filename=config.SILENT_MATERIAL_NAME, duration=4)]
    assert manager._perform_save(tmp_path / "settings.toml", model)

    loaded = manager.load_from_file(tmp_path / "settings.toml")
    assert loaded.parameters.encoding_mode == "CBR"
    assert loaded.parameters.encoding_pass == "TWO_PASS"
    assert loaded.slides[0].filename == "[001]a.mp3"
    assert loaded.slides[0].transition_to_next == "Fade"
    assert loaded.slides[1].duration == 4

    legacy = (tmp_path / "settings.toml").read_text(encoding="utf-8")
    legacy = legacy.replace('encoding_mode = "CBR"', 'encoding_mode = "Bitrate (CBR)"')
    legacy = legacy.replace('interval_to_next = 2', 'interval_to_next = 9999')
    (tmp_path / "settings.toml").write_text(legacy, encoding="utf-8")
    loaded = manager.load_from_file(tmp_path / "settings.toml")
    assert loaded.parameters.encoding_mode == "CBR"
    assert loaded.slides[0].interval_to_next == config.INTERVAL_RANGE[1]


@pytest.mark.parametrize("codec, ext", [
    ("libx264", ".mov"), ("hevc_nvenc", ".mov"), ("mpeg4", ".mov"),
    ("libaom-av1", ".mp4"), ("av1_nvenc", ".mp4"), ("av1_qsv", ".mp4"), ("av1_amf", ".mp4"),
])
def test_intermediate_container_per_encoder(codec, ext):
    assert VideoProcessor._intermediate_container_for(codec) == ext


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("encoder", ["libx264", "libaom-av1"])
def test_intermediate_segment_accepts_encoder_with_pcm(tmp_path, encoder):
    # FFmpeg's MOV muxer rejects AV1; the chosen container must accept every encoder.
    encoders = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True).stdout
    if f" {encoder} " not in encoders:
        pytest.skip(f"{encoder} not available")
    out = tmp_path / f"seg{VideoProcessor._intermediate_container_for(encoder)}"
    extra = ["-cpu-used", "8", "-crf", "50", "-b:v", "0"] if encoder == "libaom-av1" else []
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=64x48:r=10:d=0.5",
                    "-f", "lavfi", "-i", "sine=d=0.5", "-t", "0.5", "-c:v", encoder, *extra, "-pix_fmt", "yuv420p",
                    "-c:a", config.INTERMEDIATE_AUDIO_CODEC, str(out)], check=True)
    assert out.stat().st_size > 0


def test_libx265_two_pass_uses_x265_stats():
    vp = VideoProcessor()
    params = ProjectParameters(codec="H.265/HEVC", encoding_mode="VBR", encoding_value=3000, encoding_pass="TWO_PASS")
    opts = vp._get_video_encoding_options(params, pass_num=2, pass_log_prefix="C:\\tmp\\o'k\\slide_001")
    assert '-pass' not in opts and '-passlogfile' not in opts
    assert opts[opts.index('-x265-params') + 1] == "pass=2:stats='C:/tmp/o'\\''k/slide_001-x265.log'"
    x264 = ProjectParameters(codec="H.264/MPEG-4 AVC", encoding_mode="VBR", encoding_value=3000, encoding_pass="TWO_PASS")
    opts = vp._get_video_encoding_options(x264, pass_num=1, pass_log_prefix="/tmp/p")
    assert opts[opts.index('-passlogfile') + 1] == "/tmp/p"


def test_av1_intermediate_support_check(monkeypatch, qapp):
    import ssmm.validator as validator_module
    from ssmm.models import ValidationMessages
    av1 = ProjectParameters(codec="AV1")
    if HAS_FFMPEG:
        messages = ValidationMessages()
        ProjectValidator()._check_intermediate_container_support(av1, messages)
        assert not messages.has_errors()
    # An FFmpeg that cannot write the container is reported as an error.
    monkeypatch.setattr(validator_module, "get_ffmpeg_path", lambda: Path(shutil.which("false") or "/bin/false"))
    messages = ValidationMessages()
    ProjectValidator()._check_intermediate_container_support(av1, messages)
    assert messages.has_errors()
    messages = ValidationMessages()
    ProjectValidator()._check_intermediate_container_support(ProjectParameters(codec="H.264/MPEG-4 AVC"), messages)
    assert not messages.has_errors()


def test_concat_list_uses_absolute_paths(tmp_path, monkeypatch):
    # The concat demuxer resolves relative entries against the list file's folder,
    # and Python < 3.12 keeps mkdtemp() results relative.
    monkeypatch.chdir(tmp_path)
    (tmp_path / "out").mkdir()
    vp = VideoProcessor()
    list_path = vp._write_concat_list(Path("out") / "list.txt", [Path("out") / "a.mov", Path("out") / "it's.mov"])
    lines = list_path.read_text(encoding="utf-8").splitlines()
    assert lines[0] == f"file '{(tmp_path / 'out' / 'a.mov').as_posix()}'"
    assert lines[1].endswith("/out/it'\\''s.mov'")


def test_option_values_in_the_wrong_form_are_recovered(qapp):
    manager = SettingsManager(main_window=None)
    params = ProjectParameters()
    params.audio_sample_rate = 48000      # number instead of "48000"
    params.resolution = "1280X720"
    params.watermark_rotation = 45
    params.audio_bitrate = "999k"         # genuinely invalid -> default
    manager._coerce_and_validate_parameters(params)
    assert params.audio_sample_rate == "48000"
    assert params.resolution == "1280x720"
    assert params.watermark_rotation == "45"
    assert params.audio_bitrate == ProjectParameters().audio_bitrate


def test_state_change_keeps_still_enabled_controls_untouched(qapp, monkeypatch):
    # Disabling and re-enabling the slide table on VALIDATED -> READY_TO_VALIDATE
    # would drop keyboard focus, so typing "12" into an interval cell would store 1.
    from PySide6.QtCore import QEvent, QObject
    from PySide6.QtWidgets import QMessageBox
    from ssmm.main_window import MainWindow
    from ssmm.models import AppState
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))
    window = MainWindow()
    try:
        window.ui_manager.update_ui_for_state(AppState.VALIDATED)

        class Counter(QObject):
            changes = 0

            def eventFilter(self, obj, event):
                if event.type() == QEvent.EnabledChange:
                    Counter.changes += 1
                return False

        counter = Counter()
        window.slide_table.installEventFilter(counter)
        window.ui_manager.update_ui_for_state(AppState.READY_TO_VALIDATE)
        assert window.slide_table.isEnabled()
        assert not window.create_video_button.isEnabled()
        assert Counter.changes == 0
        window.ui_manager.update_ui_for_state(AppState.PROCESSING)
        assert not window.slide_table.isEnabled() and window.cancel_button.isEnabled()
    finally:
        window._dirty = False
        window.close()


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_waveform_job_delivers_png_and_can_be_cancelled(tmp_path, qapp):
    from PySide6.QtTest import QTest
    from ssmm.ui_dialogs import _WaveformJob
    audio = tmp_path / "a.wav"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1", str(audio)], check=True)
    results = []
    job = _WaveformJob(audio, 200, 60)
    job.ready.connect(results.append)
    job.start()
    for _ in range(100):
        if results:
            break
        QTest.qWait(100)
    assert results and results[0].startswith(b"\x89PNG")

    slow = _WaveformJob(audio, 200, 60)
    slow._command = ["sleep", "20"]
    slow.start()
    QTest.qWait(300)
    slow.cancel()
    QTest.qWait(300)
    # wait() rather than poll(): the job thread may still hold Popen's internal lock.
    assert slow._process is not None and slow._process.wait(timeout=5) is not None


def _pump(ms):
    # Wait in a real event loop. QTest.qWait can keep the GIL held under PySide6,
    # which starves the app's Python worker threads while the test waits.
    from PySide6.QtCore import QEventLoop, QTimer
    loop = QEventLoop()
    QTimer.singleShot(ms, loop.quit)
    loop.exec()


def _count_streams(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-show_entries",
                          "stream=codec_type,nb_read_packets,duration", "-of", "json", str(path)],
                         capture_output=True, text=True).stdout
    import json
    return {s["codec_type"]: s for s in json.loads(out)["streams"]}


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("fps", [3, 5, 30])
def test_transition_interval_keeps_audio_at_low_frame_rates(tmp_path, fps):
    # With xfade and acrossfade in one graph FFmpeg drops the audio stream at 3-5 fps.
    from types import SimpleNamespace
    for name, color in (("a.png", "red"), ("b.png", "blue")):
        Image.new("RGB", (160, 90), color).save(tmp_path / name)
    vp = VideoProcessor()
    model = SimpleNamespace(parameters=ProjectParameters(resolution="160x90", fps=fps))
    slide = Slide(interval_to_next=1, transition_to_next="Fade")
    out = vp._build_interval(model, tmp_path / "a.png", tmp_path / "b.png", slide, tmp_path, "libx264", "t",
                             apply_watermark=False)
    streams = _count_streams(out)
    assert int(streams["video"]["nb_read_packets"]) == fps
    assert "audio" in streams and float(streams["audio"]["duration"]) == pytest.approx(1.0, abs=0.01)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_pinp_segment_has_exact_frame_count(tmp_path):
    # A 0.92 s 50 fps clip at 60 fps output must give ceil(0.92*60) = 56 frames; a
    # background still looping at the image2 default of 25 fps would cut it to 55.
    from types import SimpleNamespace
    video = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=160x120:r=50:d=0.92",
                    "-f", "lavfi", "-i", "sine=d=0.45", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)], check=True)
    Image.new("RGB", (160, 90), "gray").save(tmp_path / "page.png")
    slide = Slide(filename="v.mp4")
    ProjectValidator().analyze_material(video, slide)
    vp = VideoProcessor()
    model = SimpleNamespace(parameters=ProjectParameters(resolution="160x90", fps=60))
    out = tmp_path / "seg.mov"
    vp._overlay_video_on_image(model, tmp_path / "page.png", video, out, "libx264", slide)
    streams = _count_streams(out)
    assert int(streams["video"]["nb_read_packets"]) == 56
    assert float(streams["audio"]["duration"]) == pytest.approx(56 / 60, abs=0.01)


def test_pinp_effects_run_after_scaling():
    # Effects on the scaled frame keep a Circle round for anamorphic video and make
    # Blur/Pixelate independent of the source resolution.
    slide = Slide(is_video=True, tech_info={'width': 1440, 'height': 1080, 'dar': '16:9'},
                  video_effects=["Chroma", "Blur", "Pixelate", "Circle"])
    filters = VideoProcessor._pinp_video_filters(slide, 320, 180)
    scale_at = next(i for i, f in enumerate(filters) if f.startswith("scale=320:180"))
    key_at = next(i for i, f in enumerate(filters) if f.startswith("chromakey"))
    assert key_at < scale_at and not any(f.startswith(("boxblur", "scale=20:")) for f in filters[:key_at])
    assert all(filters.index(f) > scale_at for f in filters if f.startswith(("boxblur", "format=yuva420p")))
    assert not any("eval=frame" in f for f in filters)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_pinp_video_is_held_until_segment_end(tmp_path):
    # The video stream (1 s) is shorter than its audio (1.5 s); the PinP must not
    # vanish for the rest of the segment.
    from types import SimpleNamespace
    video = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=green:s=160x90:r=24:d=1",
                    "-f", "lavfi", "-i", "sine=d=1.5", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)], check=True)
    Image.new("RGB", (160, 90), "red").save(tmp_path / "page.png")
    slide = Slide(filename="v.mp4", video_scale=100)
    ProjectValidator().analyze_material(video, slide)
    vp = VideoProcessor()
    model = SimpleNamespace(parameters=ProjectParameters(resolution="160x90", fps=30))
    out = tmp_path / "seg.mov"
    vp._overlay_video_on_image(model, tmp_path / "page.png", video, out, "libx264", slide)
    pixel = subprocess.run(["ffmpeg", "-v", "error", "-sseof", "-0.1", "-i", str(out), "-frames:v", "1",
                            "-vf", "format=rgb24,crop=1:1:80:45", "-f", "rawvideo", "-"],
                           capture_output=True, check=True).stdout
    red, green, _blue = pixel[:3]
    assert green > 80 and red < 60


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_cover_art_is_not_a_pinp_video(tmp_path):
    Image.new("RGB", (64, 64), "blue").save(tmp_path / "cover.png")
    material = tmp_path / "song.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=d=1", "-i", str(tmp_path / "cover.png"),
                    "-map", "0:a", "-map", "1:v", "-c:a", "aac", "-c:v", "mjpeg",
                    "-disposition:v:0", "attached_pic", str(material)], check=True)
    slide = Slide(filename="song.mp4")
    ProjectValidator().analyze_material(material, slide)
    assert slide.is_video is False
    assert slide.audio_streams and slide.duration > 0


def test_pinp_preview_blends_with_the_slide():
    slide = Slide(is_video=True, tech_info={'width': 1920, 'height': 1080}, video_scale=50,
                  video_effects=["Circle"])
    base = Image.new("RGBA", (192, 108), (255, 0, 0, 255))
    from ssmm.ui_helpers import _create_preview_image
    preview = _create_preview_image(base, slide, 1920, 1080)
    center = preview.getpixel((96, 54))
    assert center[3] == 255 and center[0] > 100  # blended with the red page, not replaced
    assert preview.getpixel((96 - 45, 54 - 25)) == (255, 0, 0, 255)  # box corner outside the circle


def test_conflicting_effects_are_normalized_on_load(tmp_path, qapp):
    from types import SimpleNamespace
    _make_pdf(tmp_path / "deck.pdf", pages=1)
    (tmp_path / "clip.mp4").write_bytes(b"")
    (tmp_path / "settings.toml").write_text(
        'slides = [ { material = "clip.mp4", video_effects = ["Chroma", "Grayscale", "Blur", "Blur", "HFlip"] } ]\n'
        '[paths]\nproject_folder_is_self = true\n',
        encoding="utf-8")
    manager = SettingsManager(main_window=SimpleNamespace(validator=ProjectValidator(), __version__="t"))
    model = manager.load_from_file(tmp_path / "settings.toml")
    assert model.slides[0].video_effects == ["Chroma", "HFlip"]


def test_malformed_settings_file_loads_with_defaults(tmp_path, qapp):
    from types import SimpleNamespace
    _make_pdf(tmp_path / "deck.pdf", pages=2)
    (tmp_path / "settings.toml").write_text(
        'slides = [ { material = [1, 2], transition_to_next = ["Fade"], p_hash = 5, '
        'video_position = { a = 1 }, video_effects = [ { x = 1 }, "Circle" ] }, "not a table" ]\n'
        '[paths]\nproject_folder_is_self = true\noutput_folder = 42\n'
        '[parameters]\nresolution = [1920, 1080]\nhardware_encoding = { gpu = "x" }\nencoding_mode = ["VBR"]\n'
        'fps = 30.0\nwatermark_text = 7\n',
        encoding="utf-8")
    manager = SettingsManager(main_window=SimpleNamespace(validator=ProjectValidator(), __version__="t"))
    model = manager.load_from_file(tmp_path / "settings.toml")
    defaults = ProjectParameters()
    assert model.output_folder is None
    assert model.parameters.resolution == defaults.resolution
    assert model.parameters.hardware_encoding is None
    assert model.parameters.encoding_mode == defaults.encoding_mode
    assert model.parameters.fps == 30 and model.parameters.watermark_text == ""
    # The toml parser itself drops the non-table array element.
    assert len(model.slides) == 1
    assert model.slides[0].filename is None and model.slides[0].transition_to_next == "None"
    assert model.slides[0].p_hash is None

    (tmp_path / "settings.toml").write_text('slides = "not a list"\n[paths]\nproject_folder_is_self = true\n', encoding="utf-8")
    assert manager.load_from_file(tmp_path / "settings.toml").slides == []


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_project_path_given_at_startup_is_loaded(tmp_path, qapp, monkeypatch):
    # The project from the command line is loaded right after the startup encoder
    # test, which must not count as a running task that blocks loading.
    from PySide6.QtWidgets import QMessageBox
    from ssmm import app_settings
    from ssmm.main_window import MainWindow
    from ssmm.models import AppState
    monkeypatch.setattr(app_settings, "_settings_path", lambda: str(tmp_path / "settings.ini"))
    shown = []
    for name in ("question", "information", "warning", "critical"):
        monkeypatch.setattr(QMessageBox, name, staticmethod(lambda *a, _n=name, **k: shown.append(_n) or QMessageBox.Yes))
    project = tmp_path / "proj"
    project.mkdir()
    _make_pdf(project / "deck.pdf", pages=2)
    window = MainWindow(project_path_on_startup=project)
    window.show()
    try:
        for _ in range(600):
            if window.state_machine.state in (AppState.PREPARE_TO_VALIDATE, AppState.READY_TO_VALIDATE):
                break
            _pump(100)
        assert window.state_machine.state in (AppState.PREPARE_TO_VALIDATE, AppState.READY_TO_VALIDATE), window.state_machine.state
        assert window.project_model.project_folder == project
        assert len(window.project_model.slides) == 2
        assert not shown, shown
    finally:
        window._dirty = False
        window.close()


def test_youtube_export_toggle_invalidates_validation(qapp, monkeypatch):
    # Enabling the export adds chapter rules to the validation, so it must not be
    # treated as a cosmetic option.
    from PySide6.QtWidgets import QMessageBox
    from ssmm.main_window import MainWindow
    from ssmm.models import AppState
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))
    window = MainWindow()
    try:
        window.project_model.output_folder = Path("/tmp")
        window.state_machine.transition_to(AppState.VALIDATED)
        window.export_youtube_chapters_checkbox.setChecked(not window.export_youtube_chapters_checkbox.isChecked())
        assert window.state_machine.state == AppState.READY_TO_VALIDATE
    finally:
        window._dirty = False
        window.close()


def test_validation_request_while_previous_task_unwinds_keeps_state(qapp, monkeypatch):
    # Right after a result arrives the finished worker thread can still be running for
    # a moment; a new validation request then must not strand the app in VALIDATING.
    from PySide6.QtWidgets import QMessageBox
    from ssmm.main_window import MainWindow
    from ssmm.models import AppState
    shown = []
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: shown.append(a)))
    window = MainWindow()
    try:
        window.state_machine.transition_to(AppState.READY_TO_VALIDATE)
        monkeypatch.setattr(window.worker_manager, "is_transient_busy", lambda: True)
        window.run_validation()
        assert window.state_machine.state == AppState.READY_TO_VALIDATE
        assert len(shown) == 1
    finally:
        window._dirty = False
        window.close()


def test_signal_emit_keeps_bool_refcount(qapp):
    # Some PySide6 releases (6.12.0) drop a reference to True on every emit(); before
    # Python 3.12 that aborts the process (e.g. during a render, which emits per log line).
    import gc
    import sys
    from PySide6.QtCore import QObject, Signal

    class Emitter(QObject):
        fired = Signal(str)

    emitter = Emitter()
    gc.collect()
    before = sys.getrefcount(True)
    for _ in range(50):
        emitter.fired.emit("x")
    gc.collect()
    assert sys.getrefcount(True) >= before - 5


# --- encoding, colour and validation -----------------------------------------

def test_cbr_pins_the_rate_and_videotoolbox_quality_stays_in_range():
    vp = VideoProcessor()
    cbr = ProjectParameters(codec="H.264/MPEG-4 AVC", encoding_mode="CBR", encoding_value=4000)
    opts = vp._get_video_encoding_options(cbr)
    assert opts[opts.index('-b:v') + 1] == '4000k'
    assert opts[opts.index('-minrate') + 1] == '4000k'
    assert opts[opts.index('-maxrate') + 1] == '4000k'
    assert '-bufsize' in opts

    nvenc = ProjectParameters(codec="H.264/MPEG-4 AVC", hardware_encoding="NVIDIA", encoding_mode="CBR",
                              encoding_value=4000)
    opts = vp._get_video_encoding_options(nvenc)
    assert opts[opts.index('-rc') + 1] == 'cbr'

    worst = config.ENCODING_CRF_RANGE[1]
    vt = ProjectParameters(codec="H.264/MPEG-4 AVC", hardware_encoding="videotoolbox", encoding_mode="QUALITY",
                           encoding_value=worst)
    opts = vp._get_video_encoding_options(vt)
    assert int(opts[opts.index('-q:v') + 1]) >= 1


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_slide_background_is_converted_with_bt709(tmp_path):
    Image.new("RGB", (64, 64), (255, 0, 0)).save(tmp_path / "red.png")
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(tmp_path / "red.png"),
                          "-vf", VideoProcessor._slide_background_filter(64, 64),
                          "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-"],
                         check=True, capture_output=True).stdout
    y, u, v = raw[0], raw[64 * 64], raw[64 * 64 + 32 * 32]
    # BT.709 limited range red is (63, 102, 240); BT.601 would give (81, 90, 240).
    assert abs(y - 63) <= 2 and abs(u - 102) <= 2 and abs(v - 240) <= 2


def test_watermark_opacity_and_tiny_frames(qapp):
    from ssmm.watermark import render_watermark_overlay
    params = ProjectParameters(add_watermark=True, watermark_text="SAMPLE", watermark_opacity=50,
                               watermark_fontsize=20, watermark_color="white", watermark_rotation="None",
                               watermark_tile=False)
    overlay = render_watermark_overlay(params, 640, 360)
    alphas = overlay.getchannel("A").getextrema()
    assert alphas[1] == 127  # 50 % opacity, not squared to 25 %
    for rotation, tile in (("None", True), ("45", True), ("45", False)):
        params.watermark_rotation, params.watermark_tile, params.watermark_fontsize = rotation, tile, 1
        overlay = render_watermark_overlay(params, 80, 45)
        assert overlay.size == (80, 45)


def test_output_folder_equal_to_project_folder_is_rejected(tmp_path):
    from ssmm.models import ProjectModel, ValidationMessages
    model = ProjectModel(project_folder=tmp_path, output_folder=tmp_path / ".")
    messages = ValidationMessages()
    ProjectValidator()._validate_output_folder(model, messages)
    assert messages.project_errors
    model.output_folder = tmp_path / "out"
    messages = ValidationMessages()
    ProjectValidator()._validate_output_folder(model, messages)
    assert not messages.project_errors


def test_settings_drop_malformed_p_hash(tmp_path, qapp):
    from types import SimpleNamespace
    _make_pdf(tmp_path / "deck.pdf", pages=2)
    (tmp_path / "settings.toml").write_text(
        'slides = [ { p_hash = "abc" }, { p_hash = "0123456789abcdef" } ]\n'
        '[paths]\nproject_folder_is_self = true\n', encoding="utf-8")
    manager = SettingsManager(main_window=SimpleNamespace(validator=ProjectValidator(), __version__="t"))
    model = manager.load_from_file(tmp_path / "settings.toml")
    assert model.slides[0].p_hash is None
    assert model.slides[1].p_hash == "0123456789abcdef"


def test_remove_recent_project(tmp_path, qapp, monkeypatch):
    from ssmm import app_settings
    monkeypatch.setattr(app_settings, "_settings_path", lambda: str(tmp_path / "settings.ini"))
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    app_settings.add_recent_project(str(a))
    app_settings.add_recent_project(str(b))
    app_settings.remove_recent_project(str(a))
    assert app_settings.get_recent_projects() == [str(b)]


@pytest.mark.parametrize("project_json", [
    '[]',
    '{"pages": {"image": "p.png"}}',
    '{"pages": [{"image": ["p.png"]}]}',
])
def test_dmj_import_rejects_malformed_metadata(tmp_path, project_json):
    import zipfile
    from ssmm.dougameijin_importer import import_project
    dmj = tmp_path / "deck.dmj"
    with zipfile.ZipFile(dmj, "w") as zf:
        zf.writestr("project.json", project_json)
    with pytest.raises(ValueError):
        import_project(dmj)
    assert not (tmp_path / "deck").exists()


def test_dmj_import_tolerates_odd_optional_fields(tmp_path):
    import io
    import zipfile
    from ssmm.dougameijin_importer import import_project
    png = io.BytesIO()
    Image.new("RGB", (32, 18), "white").save(png, "PNG")
    dmj = tmp_path / "deck.dmj"
    with zipfile.ZipFile(dmj, "w") as zf:
        zf.writestr("project.json", '{"pages": [{"image": "p.png", "audio": 5}], '
                                    '"resolution": ["1080p"], "fps": [30], "transition": {"x": 1}}')
        zf.writestr("p.png", png.getvalue())
    model = import_project(dmj)
    assert model.slides[0].filename == config.SILENT_MATERIAL_NAME
    assert model.slides[0].transition_to_next == "None"
    assert (model.project_folder / "deck.pdf").exists()


def _render_pinp(tmp_path, video, resolution, page_color="red", fps=30, **slide_kwargs):
    from types import SimpleNamespace
    width, height = (int(v) for v in resolution.split("x"))
    Image.new("RGB", (width, height), page_color).save(tmp_path / "page.png")
    slide = Slide(filename=video.name, **slide_kwargs)
    ProjectValidator().analyze_material(video, slide)
    model = SimpleNamespace(parameters=ProjectParameters(resolution=resolution, fps=fps))
    out = tmp_path / "seg.mov"
    VideoProcessor()._overlay_video_on_image(model, tmp_path / "page.png", video, out, "libx264", slide)
    return out, slide


def _first_frame_rgb(path, width, height):
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-frames:v", "1",
                          "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, check=True).stdout
    assert len(raw) == width * height * 3
    return lambda x, y: tuple(raw[(y * width + x) * 3:(y * width + x) * 3 + 3])


def _is_green(rgb):
    return rgb[1] > 100 and rgb[0] < 80


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_pinp_circle_stays_round_for_anamorphic_video(tmp_path):
    # 160x120 stored pixels with a 4:3 SAR display as 16:9.
    video = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=green:s=160x120:r=30:d=0.3",
                    "-vf", "setsar=4/3", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)], check=True)
    out, _ = _render_pinp(tmp_path, video, "320x180", video_scale=100, video_effects=["Circle"])
    pixel = _first_frame_rgb(out, 320, 180)
    span_x = sum(_is_green(pixel(x, 90)) for x in range(320))
    span_y = sum(_is_green(pixel(160, y)) for y in range(180))
    assert abs(span_x - span_y) <= 4 and span_y >= 170


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_pinp_with_late_start_time_is_shown_from_the_first_frame(tmp_path):
    video = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "color=green:s=160x90:r=30:d=1",
                    "-f", "lavfi", "-i", "sine=d=1", "-c:v", "libx264", "-pix_fmt", "yuv420p",
                    "-output_ts_offset", "2", str(video)], check=True)
    start = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=start_time", "-of", "csv=p=0",
                            str(video)], capture_output=True, text=True, check=True).stdout
    assert float(start) >= 1.9
    out, slide = _render_pinp(tmp_path, video, "160x90", video_scale=100)
    assert slide.duration == pytest.approx(1.0, abs=0.1)
    assert _is_green(_first_frame_rgb(out, 160, 90)(80, 45))
    expected_frames = round(quantize_duration(slide.duration, 30) * 30)
    assert int(_count_streams(out)["video"]["nb_read_packets"]) == expected_frames


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("effects", [
    ["Pixelate"], ["Blur"], ["Grayscale"], ["Sepia"], ["Negative"], ["Chroma"], ["Vignette"], ["Circle"],
    ["Chroma", "HFlip", "VFlip", "Blur", "Pixelate", "Circle"],
])
def test_pinp_effects_render_at_the_smallest_size(tmp_path, effects):
    video = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=s=1920x1080:r=30:d=0.2",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)], check=True)
    out, _ = _render_pinp(tmp_path, video, "426x240", video_scale=5, video_effects=effects)
    assert int(_count_streams(out)["video"]["nb_read_packets"]) == 6


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_materials_without_usable_streams_fail_validation(tmp_path, monkeypatch):
    from ssmm.models import ProjectModel, ValidationMessages
    (tmp_path / "subs.srt").write_text("1\n00:00:00,000 --> 00:00:01,000\nhello\n", encoding="utf-8")
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", str(tmp_path / "subs.srt"), "-c:s", "mov_text",
                    str(tmp_path / "subs_only.mov")], check=True)
    model = ProjectModel(project_folder=tmp_path, slides=[Slide(filename="subs_only.mov")])
    messages = ValidationMessages()
    validator = ProjectValidator()
    validator._add_slide_information(model, messages)
    assert messages.project_errors and model.slides[0].is_video is False

    # A zero duration is rejected as well, whatever the streams are.
    def zero_duration(path, slide):
        slide.duration, slide.is_video, slide.audio_streams = 0.0, False, [{'codec': 'aac'}]
    monkeypatch.setattr(validator, "analyze_material", zero_duration)
    # Reported once even when the file is used on several slides.
    model.slides = [Slide(filename="subs_only.mov"), Slide(filename="subs_only.mov")]
    messages = ValidationMessages()
    validator._add_slide_information(model, messages)
    assert len(messages.project_errors) == 1


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("late", ["video", "audio"])
def test_pinp_keeps_av_sync_when_one_stream_starts_late(tmp_path, late):
    # A white flash and a beep at 0.5 s of their own streams; one stream is muxed
    # 0.3 s late, so its event belongs at 0.8 s and the other's stays at 0.5 s.
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    # 25 fps: the 0.3 s offset is not a whole number of source frames.
                    "color=black:s=160x90:r=25:d=1.5,drawbox=c=white:t=fill:enable='between(t,0.5,0.6)'",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", str(tmp_path / "v.mp4")], check=True)
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                    "aevalsrc='if(between(t,0.5,0.6),sin(2*PI*1000*t),0)':d=1.5", "-c:a", "aac",
                    str(tmp_path / "a.m4a")], check=True)
    video_args = ["-itsoffset", "0.3"] if late == "video" else []
    audio_args = ["-itsoffset", "0.3"] if late == "audio" else []
    material = tmp_path / "m.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", *video_args, "-i", str(tmp_path / "v.mp4"),
                    *audio_args, "-i", str(tmp_path / "a.m4a"), "-map", "0:v", "-map", "1:a", "-c", "copy",
                    str(material)], check=True)
    out, _ = _render_pinp(tmp_path, material, "160x90", page_color="red", video_scale=100)

    luma = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-vf", "crop=2:2:80:45,format=gray",
                           "-f", "rawvideo", "-"], capture_output=True, check=True).stdout[::4]
    assert luma[0] < 40  # the PinP's first frame, not the red slide
    flash_at = next(i for i, v in enumerate(luma) if v > 128) / 30

    samples = subprocess.run(["ffmpeg", "-v", "error", "-i", str(out), "-map", "0:a", "-f", "s16le", "-ac", "1",
                              "-ar", "48000", "-"], capture_output=True, check=True).stdout
    import array
    pcm = array.array("h", samples)
    beep_at = next(i for i, v in enumerate(pcm) if abs(v) > 1000) / 48000
    # The first lit source frame is at 0.52 s; output frames are 1/30 s apart.
    assert flash_at == pytest.approx(0.82 if late == "video" else 0.52, abs=1 / 30)
    assert beep_at == pytest.approx(0.8 if late == "audio" else 0.5, abs=0.04)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("size, matrix, tags", [
    ("640x480", "bt601", ["-colorspace", "smpte170m"]),
    ("640x480", "bt601", []),            # untagged SD is BT.601
    ("1280x720", "bt709", ["-colorspace", "bt709"]),
    ("1280x720", "bt709", []),           # untagged HD is BT.709
])
def test_pinp_colors_are_converted_to_bt709(tmp_path, size, matrix, tags):
    video = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", f"color=c=0x28B45A:s={size}:r=30:d=0.2",
                    "-vf", f"format=rgb24,scale=out_color_matrix={matrix}:out_range=tv,format=yuv420p", *tags,
                    "-c:v", "libx264", str(video)], check=True)
    out, _ = _render_pinp(tmp_path, video, "320x180", video_scale=100)

    def rgb(path, source_matrix):
        return tuple(subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-frames:v", "1", "-vf",
                                     f"crop=2:2:100:100,scale=in_color_matrix={source_matrix}:in_range=tv,"
                                     "format=rgb24", "-f", "rawvideo", "-"],
                                    capture_output=True, check=True).stdout[:3])
    # Compared with the source as decoded with its own matrix: rounding differs a little
    # between FFmpeg releases, while reading the source with the wrong matrix is off by ~20.
    expected = rgb(video, matrix)
    assert all(abs(a - b) <= 4 for a, b in zip(rgb(out, "bt709"), expected)), (rgb(out, "bt709"), expected)


def test_tiled_watermark_is_never_blank():
    from ssmm.watermark import render_watermark_overlay
    for rotation in ("None", "45", "-45"):
        for size in (1, 10, 50, 90, 100):
            params = ProjectParameters(add_watermark=True, watermark_text="Sample", watermark_opacity=50,
                                       watermark_fontsize=size, watermark_color="white",
                                       watermark_rotation=rotation, watermark_tile=True)
            overlay = render_watermark_overlay(params, 1280, 720)
            assert overlay.getchannel("A").getextrema()[1] > 0, (rotation, size)


def _full_range(pix_fmt):
    """Filters that make full-range BT.709 frames in pix_fmt. A yuvj format is made by
    relabelling full-range yuv420p: converting to it directly gives wrong colours in
    some FFmpeg releases (7.0)."""
    if pix_fmt.startswith("yuvj"):
        plain = pix_fmt.replace("yuvj", "yuv")
        return (f"scale=out_color_matrix=bt709:out_range=pc,format={plain},"
                f"setparams=range=pc,format={pix_fmt}")
    return f"scale=out_color_matrix=bt709:out_range=pc,format={pix_fmt}"


_GREEN_SCREENS = [(0x00, 0xB1, 0x40), (0x28, 0x8C, 0x3C), (0x5A, 0xC8, 0x64), (0x00, 0xFF, 0x00)]
_KEEP_COLORS = [(0xF1, 0xC2, 0x7D), (0x8D, 0x55, 0x24), (0x00, 0x80, 0x80), (0xC0, 0xE0, 0x30), (128, 128, 128)]


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("size, encode", [
    ("640x360", ["-vf", "scale=out_color_matrix=bt601:out_range=tv,format=yuv420p", "-colorspace", "smpte170m"]),
    ("1280x720", ["-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv420p"]),  # untagged HD
    ("1280x720", ["-vf", _full_range("yuvj420p"), "-colorspace", "bt709",
                  "-color_range", "pc"]),
])
def test_chroma_key_removes_common_green_screens(tmp_path, size, encode):
    width, height = (int(v) for v in size.split("x"))
    colors = _GREEN_SCREENS + _KEEP_COLORS
    stripe = width // len(colors)
    frame = Image.new("RGB", (width, height))
    for i, color in enumerate(colors):
        frame.paste(color, (i * stripe, 0, (i + 1) * stripe, height))
    frame.save(tmp_path / "stripes.png")
    video = tmp_path / "v.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-loop", "1", "-i", str(tmp_path / "stripes.png"), "-t", "0.2",
                    "-r", "30", *encode, "-c:v", "libx264", str(video)], check=True)
    out, _ = _render_pinp(tmp_path, video, "640x360", page_color=(255, 0, 255), video_scale=100,
                          video_effects=["Chroma"])
    pixel = _first_frame_rgb(out, 640, 360)
    out_stripe = 640 / len(colors)
    for i, color in enumerate(colors):
        r, g, b = pixel(int((i + 0.5) * out_stripe), 180)
        keyed = r > 200 and g < 60 and b > 200  # the magenta page shows through
        assert keyed == (color in _GREEN_SCREENS), (color, (r, g, b))
        if color in _KEEP_COLORS:
            # The spill limiter only caps green above both red and blue.
            expected = (color[0], min(color[1], max(color[0], color[2])), color[2])
            assert all(abs(a - e) <= 6 for a, e in zip((r, g, b), expected)), (color, (r, g, b))


def _encode(tmp_path, name, image, args):
    path = tmp_path / name
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-loop", "1", "-i", str(image), "-t", "0.2", "-r", "30", *args,
                    str(path)], check=True)
    return path


def _near(actual, expected, tolerance=6):
    return all(abs(a - e) <= tolerance for a, e in zip(actual, expected))


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_transparent_sd_pinp_keeps_its_alpha(tmp_path):
    frame = Image.new("RGBA", (640, 360), (0, 0, 0, 0))
    frame.paste((200, 30, 30, 255), (220, 130, 420, 230))
    frame.save(tmp_path / "alpha.png")
    video = _encode(tmp_path, "alpha.mov", tmp_path / "alpha.png", ["-c:v", "qtrle", "-pix_fmt", "argb"])
    out, slide = _render_pinp(tmp_path, video, "640x360", page_color=(255, 0, 255), video_scale=100)
    assert slide.tech_info["pix_fmt"] == "argb"
    pixel = _first_frame_rgb(out, 640, 360)
    assert _near(pixel(40, 40), (255, 0, 255)), pixel(40, 40)   # the slide shows through
    assert _near(pixel(320, 180), (200, 30, 30)), pixel(320, 180)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("effects, expected", [
    ([], (0x00, 0xB1, 0x40)),
    (["Sepia"], (148, 132, 103)),   # the sepia matrix applied to #00B140
])
@pytest.mark.parametrize("source", ["rgb_hd", "yuv601_sd"])
def test_pinp_colors_are_right_for_rgb_and_sd_sources(tmp_path, source, effects, expected):
    size = (1280, 720) if source == "rgb_hd" else (640, 360)
    Image.new("RGB", size, (0x00, 0xB1, 0x40)).save(tmp_path / "c.png")
    if source == "rgb_hd":
        args = ["-c:v", "qtrle", "-pix_fmt", "rgb24"]
        name = "c.mov"
    else:
        args = ["-vf", "scale=out_color_matrix=bt601:out_range=tv,format=yuv420p", "-colorspace", "smpte170m",
                "-c:v", "libx264"]
        name = "c.mp4"
    video = _encode(tmp_path, name, tmp_path / "c.png", args)
    out, _ = _render_pinp(tmp_path, video, "640x360", video_scale=100, video_effects=effects)
    pixel = _first_frame_rgb(out, 640, 360)(320, 180)
    assert _near(pixel, expected), pixel


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_chroma_key_on_rgb_source(tmp_path):
    frame = Image.new("RGB", (1280, 720), (0x00, 0xB1, 0x40))
    frame.paste((0xF1, 0xC2, 0x7D), (440, 260, 840, 460))
    frame.save(tmp_path / "gs.png")
    video = _encode(tmp_path, "gs.mov", tmp_path / "gs.png", ["-c:v", "qtrle", "-pix_fmt", "rgb24"])
    out, _ = _render_pinp(tmp_path, video, "640x360", page_color=(255, 0, 255), video_scale=100,
                          video_effects=["Chroma"])
    pixel = _first_frame_rgb(out, 640, 360)
    assert _near(pixel(40, 40), (255, 0, 255)), pixel(40, 40)
    assert _near(pixel(320, 180), (0xF1, 0xC2, 0x7D)), pixel(320, 180)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("args, name", [
    (["-vf", "scale=out_color_matrix=bt709:out_range=tv,format=yuv444p", "-colorspace", "bt709",
      "-c:v", "libx264", "-qp", "0"], "hair.mp4"),
    (["-c:v", "qtrle", "-pix_fmt", "rgb24"], "hair.mov"),
])
def test_chroma_key_keeps_thin_lines(tmp_path, args, name):
    # A 2-pixel skin-tone line on a green screen stays opaque when the source has
    # full chroma resolution.
    frame = Image.new("RGB", (640, 360), (0x00, 0xB1, 0x40))
    frame.paste((0xF1, 0xC2, 0x7D), (0, 181, 640, 183))
    frame.save(tmp_path / "hair.png")
    video = _encode(tmp_path, name, tmp_path / "hair.png", args)
    out, _ = _render_pinp(tmp_path, video, "640x360", page_color=(255, 0, 255), video_scale=100,
                          video_effects=["Chroma"])
    pixel = _first_frame_rgb(out, 640, 360)
    assert _near(pixel(320, 100), (255, 0, 255)), pixel(320, 100)

    def luma(rgb):
        return 0.2126 * rgb[0] + 0.7152 * rgb[1] + 0.0722 * rgb[2]
    # Luma, since the 4:2:0 output mixes the line's chroma with the next row's.
    for y in (181, 182):
        assert abs(luma(pixel(320, y)) - luma((0xF1, 0xC2, 0x7D))) < 15, pixel(320, y)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_paletted_source_is_converted_with_bt709(tmp_path):
    Image.new("RGB", (640, 360), (200, 80, 48)).convert("P", palette=Image.Palette.ADAPTIVE).save(tmp_path / "c.png")
    video = _encode(tmp_path, "c.mov", tmp_path / "c.png", ["-c:v", "png"])
    out, slide = _render_pinp(tmp_path, video, "640x360", video_scale=100)
    assert slide.tech_info["pix_fmt"] == "pal8"
    pixel = _first_frame_rgb(out, 640, 360)(320, 180)
    assert _near(pixel, (200, 80, 48), 3), pixel


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("effects", [["Grayscale"], ["Vignette"], ["Circle"], ["Vignette", "Sepia"],
                                     ["Vignette", "Pixelate"], ["Vignette", "Grayscale", "Pixelate"]])
def test_effects_keep_the_alpha_of_transparent_sources(tmp_path, effects):
    frame = Image.new("RGBA", (640, 360), (0, 0, 0, 0))
    frame.paste((200, 200, 200, 255), (220, 130, 420, 230))
    frame.save(tmp_path / "alpha.png")
    video = _encode(tmp_path, "alpha.mov", tmp_path / "alpha.png", ["-c:v", "qtrle", "-pix_fmt", "argb"])
    out, _ = _render_pinp(tmp_path, video, "640x360", page_color=(255, 0, 255), video_scale=100,
                          video_effects=effects)
    pixel = _first_frame_rgb(out, 640, 360)
    assert _near(pixel(180, 180), (255, 0, 255), 10), pixel(180, 180)   # transparent, inside the circle
    assert not _near(pixel(320, 180), (255, 0, 255), 60), pixel(320, 180)


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("effect", ["Grayscale", "Vignette", "Circle"])
def test_chroma_key_survives_other_effects(tmp_path, effect):
    Image.new("RGB", (640, 360), (0x00, 0xB1, 0x40)).save(tmp_path / "g.png")
    video = _encode(tmp_path, "g.mp4", tmp_path / "g.png", ["-c:v", "libx264", "-pix_fmt", "yuv420p"])
    out, _ = _render_pinp(tmp_path, video, "640x360", page_color=(255, 0, 255), video_scale=100,
                          video_effects=["Chroma", effect])
    pixel = _first_frame_rgb(out, 640, 360)
    assert _near(pixel(320, 180), (255, 0, 255)), pixel(320, 180)


def test_install_dialog_cancels_instead_of_hiding_while_running(qapp):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from ssmm.ui_dialogs import InstallProgressDialog
    dialog = InstallProgressDialog()
    requests = []
    dialog.cancel_requested.connect(lambda: requests.append(True))
    dialog.show()
    QTest.keyClick(dialog, Qt.Key_Escape)
    assert dialog.isVisible() and requests == [True]
    dialog.close()
    dialog.cancel_button.click()
    assert dialog.isVisible() and requests == [True]   # asked once
    dialog._is_running = False
    QTest.keyClick(dialog, Qt.Key_Escape)
    assert not dialog.isVisible()
    dialog.deleteLater()


def test_step_column_scrolls_to_focus_coming_from_outside(qapp):
    from PySide6.QtCore import Qt
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QVBoxLayout, QWidget
    from ssmm.ui_main import VerticalScrollArea
    window = QWidget()
    content = QWidget()
    column = QVBoxLayout(content)
    edits = [QLineEdit() for _ in range(30)]
    for edit in edits:
        column.addWidget(edit)
    area = VerticalScrollArea()
    area.setWidget(content)
    area.setWidgetResizable(True)
    area.setFocusPolicy(Qt.NoFocus)
    outside = QLineEdit()
    row = QHBoxLayout(window)
    row.addWidget(area)
    row.addWidget(outside)
    window.resize(400, 200)
    window.show()
    window.activateWindow()
    assert QTest.qWaitForWindowActive(window)
    outside.setFocus()
    QTest.keyClick(outside, Qt.Key_Backtab)
    qapp.processEvents()
    assert qapp.focusWidget() is edits[-1]
    top = edits[-1].mapTo(area.viewport(), edits[-1].rect().topLeft()).y()
    assert 0 <= top and top + edits[-1].height() <= area.viewport().height()

    # A click must not scroll, or the control would move away from the pointer.
    area.verticalScrollBar().setValue(0)
    edits[-2].setFocus(Qt.MouseFocusReason)
    qapp.processEvents()
    assert area.verticalScrollBar().value() == 0
    window.deleteLater()


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("args, name", [
    (["-c:v", "qtrle", "-pix_fmt", "rgb24"], "n.mov"),
    (["-c:v", "libx264", "-pix_fmt", "yuv420p"], "n.mp4"),
])
def test_negative_stays_within_the_limited_range(tmp_path, args, name):
    frame = Image.new("RGB", (640, 360), (255, 255, 255))
    frame.paste((128, 128, 128), (0, 120, 640, 240))
    frame.paste((0, 0, 0), (0, 240, 640, 360))
    frame.save(tmp_path / "n.png")
    video = _encode(tmp_path, name, tmp_path / "n.png", args)
    out, _ = _render_pinp(tmp_path, video, "640x360", video_scale=100, video_effects=["Negative"])
    pixel = _first_frame_rgb(out, 640, 360)
    assert _near(pixel(320, 60), (0, 0, 0), 3), pixel(320, 60)
    assert _near(pixel(320, 180), (127, 127, 127), 4), pixel(320, 180)
    assert _near(pixel(320, 300), (255, 255, 255), 3), pixel(320, 300)


def _fake_brew_installer(tmp_path, monkeypatch, script):
    import types
    import ssmm.ffmpeg_installer as installer_module
    fake = tmp_path / "brew"
    fake.write_text("#!/bin/sh\n" + script)
    fake.chmod(0o755)
    monkeypatch.setattr(installer_module, "platform", types.SimpleNamespace(system=lambda: "Darwin"))
    monkeypatch.setattr(installer_module.FFmpegInstaller, "_get_tool_executable_path", lambda self, name: str(fake))
    installer = installer_module.FFmpegInstaller()
    results = []
    installer.install_finished.connect(lambda ok, message: results.append((ok, message)))
    return installer, results


@pytest.mark.skipif(sys.platform == "win32", reason="uses a shell script as the package manager")
def test_canceled_install_stops_and_reports_it(qapp, tmp_path, monkeypatch):
    import time
    # The package manager starts a process that keeps its output pipe open.
    child_pid_file = tmp_path / "child.pid"
    installer, results = _fake_brew_installer(
        tmp_path, monkeypatch, f"echo installing\nsleep 30 &\necho $! > {child_pid_file}\nwait\n")
    installer.start()
    deadline = time.monotonic() + 5
    while not child_pid_file.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.1)
    start = time.monotonic()
    installer.cancel()
    assert installer.wait(5000)
    qapp.processEvents()
    assert time.monotonic() - start < 3
    assert installer.was_canceled
    assert results and results[0][0] is False and "canceled" in results[0][1]
    # The started process is gone too (or a zombie, where nothing reaps orphans).
    status = Path(f"/proc/{int(child_pid_file.read_text())}/status")
    time.sleep(0.2)
    if status.exists():
        assert "zombie" in status.read_text()


@pytest.mark.skipif(sys.platform == "win32", reason="uses a shell script as the package manager")
def test_cancel_after_a_finished_install_keeps_the_success(qapp, tmp_path, monkeypatch):
    import subprocess as sp
    import ssmm.ffmpeg_installer as installer_module
    installer, results = _fake_brew_installer(tmp_path, monkeypatch, "echo done\nexit 0\n")

    class LateCancelPopen(sp.Popen):
        def wait(self, *args, **kwargs):
            code = super().wait(*args, **kwargs)
            installer.cancel()   # the user clicks Cancel just as it finishes
            return code
    monkeypatch.setattr(installer_module.subprocess, "Popen", LateCancelPopen)
    installer.start()
    assert installer.wait(5000)
    qapp.processEvents()
    assert results == [(True, results[0][1])] and not installer.was_canceled


def test_effects_button_label_follows_the_checkbox(qapp, monkeypatch):
    from ssmm.ui_dialogs import EditSlidesDialog
    dialog = EditSlidesDialog([{"number": 1, "type": "movie"}], True, False, False)
    answers = iter([True, False])

    def fake_dialog():
        accepted = next(answers)
        if accepted:
            dialog.selected_effects = ["Sepia"]
            dialog._update_effects_button_label()
        return accepted
    monkeypatch.setattr(dialog, "_open_effects_dialog", fake_dialog)
    checkbox, button = dialog.widgets["video_effects"]
    checkbox.setChecked(True)
    assert "1" in button.text()
    checkbox.setChecked(False)
    checkbox.setChecked(True)        # the effects dialog is canceled this time
    assert not checkbox.isChecked()
    assert dialog.get_changes() == {}
    assert "1" not in button.text()


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("codec_name", ["H.264/MPEG-4 AVC", "MPEG-4 Part 2"])
def test_segments_are_tagged_bt709(tmp_path, codec_name):
    from types import SimpleNamespace
    params = ProjectParameters(resolution="640x480", fps=30)
    params.codec, params.hardware_encoding = codec_name, None
    processor = VideoProcessor()
    codec = processor._resolve_codec_option(codec_name, None)
    Image.new("RGB", (640, 480), (200, 100, 50)).save(tmp_path / "p.png")
    out = tmp_path / "seg.mov"
    processor._process_slide(SimpleNamespace(parameters=params), tmp_path / "p.png", out, codec,
                             Slide(filename="x"), duration=0.2)
    tags = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries",
                           "stream=color_space,color_transfer,color_primaries", "-of", "csv=p=0", str(out)],
                          capture_output=True, text=True, check=True).stdout.strip()
    assert tags == "bt709,bt709,bt709"


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
def test_pixelate_keeps_transparent_areas_transparent(tmp_path):
    frame = Image.new("RGBA", (640, 360), (0, 0, 0, 0))
    frame.paste((200, 30, 30, 255), (320, 0, 640, 360))
    frame.save(tmp_path / "half.png")
    video = _encode(tmp_path, "half.mov", tmp_path / "half.png", ["-c:v", "qtrle", "-pix_fmt", "argb"])
    out, _ = _render_pinp(tmp_path, video, "640x360", page_color=(255, 255, 255), video_scale=100,
                          video_effects=["Pixelate"])
    assert _first_frame_rgb(out, 640, 360)(100, 180) == (255, 255, 255)


def test_full_range_yuv_passes_its_range_to_scale():
    for effects in ([], ["Chroma"]):
        for color_space in ("bt709", "smpte170m"):
            slide = Slide(filename="v.mp4", video_effects=effects)
            slide.tech_info = {"pix_fmt": "yuv420p10le", "color_range": "pc", "color_space": color_space}
            chain = ",".join(VideoProcessor._pinp_video_filters(slide, 320, 180))
            assert "in_range=pc" in chain, (effects, color_space)
    for pix_fmt in ("rgb24", "yuvj420p"):   # RGB has no range; yuvj carries its own
        slide = Slide(filename="v.mov")
        slide.tech_info = {"pix_fmt": pix_fmt, "color_range": "pc"}
        assert "in_range" not in ",".join(VideoProcessor._pinp_video_filters(slide, 320, 180))


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not installed")
@pytest.mark.parametrize("pix_fmt", ["yuv422p", "yuv422p10le", "yuvj420p"])
def test_rotated_full_range_video_keeps_its_levels(tmp_path, pix_fmt):
    frame = Image.new("RGB", (320, 240), (0, 0, 0))
    frame.paste((200, 100, 50), (0, 80, 320, 160))
    frame.paste((255, 255, 255), (0, 160, 320, 240))
    frame.save(tmp_path / "bars.png")
    encoded = _encode(tmp_path, "bars.mp4", tmp_path / "bars.png",
                      ["-vf", _full_range(pix_fmt),
                       "-colorspace", "bt709", "-color_range", "pc", "-c:v", "libx264"])
    video = tmp_path / "rot.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-display_rotation", "90", "-i", str(encoded),
                    "-c", "copy", str(video)], check=True)
    out, slide = _render_pinp(tmp_path, video, "320x320", video_scale=100)
    assert slide.tech_info["color_range"] == "pc"
    pixel = _first_frame_rgb(out, 320, 320)
    # Rotated 90 degrees counter-clockwise: the bars now run from left to right.
    left, middle, right = pixel(160 - 100, 160), pixel(160, 160), pixel(160 + 100, 160)
    colors = sorted([left, middle, right])
    assert _near(colors[0], (0, 0, 0), 4) and _near(colors[2], (255, 255, 255), 4), (left, middle, right)
    assert _near(colors[1], (200, 100, 50), 6), (left, middle, right)


@pytest.mark.skipif(sys.platform == "win32", reason="uses a shell script as the package manager")
@pytest.mark.parametrize("scenario, expected_ok, expected_canceled, expected_started", [
    ("success", True, False, True),
    ("failure", False, False, True),
    ("cancel_before_start", False, True, False),
    ("cancel_during_probe", False, True, False),
    ("cancel_while_running", False, True, True),
    ("cancel_after_success", True, False, True),
])
def test_install_outcomes(qapp, tmp_path, monkeypatch, scenario, expected_ok, expected_canceled, expected_started):
    # Every point at which a cancel can arrive, with the result each must report.
    import threading
    import time
    import subprocess as sp
    import ssmm.ffmpeg_installer as installer_module
    started = tmp_path / "started"
    body = {"failure": "exit 3\n", "cancel_while_running": "sleep 30\n"}.get(scenario, "exit 0\n")
    installer, results = _fake_brew_installer(tmp_path, monkeypatch, f"touch {started}\necho run\n{body}")
    if scenario == "cancel_during_probe":
        probing = threading.Event()
        fake = str(tmp_path / "brew")

        def slow_probe(self, name):
            probing.set()
            time.sleep(0.5)
            return fake
        monkeypatch.setattr(installer_module.FFmpegInstaller, "_get_tool_executable_path", slow_probe)
    if scenario == "cancel_after_success":
        class LateCancelPopen(sp.Popen):
            def wait(self, *args, **kwargs):
                code = super().wait(*args, **kwargs)
                installer.cancel()
                return code
        monkeypatch.setattr(installer_module.subprocess, "Popen", LateCancelPopen)

    if scenario == "cancel_before_start":
        installer.cancel()
    installer.start()
    if scenario == "cancel_during_probe":
        assert probing.wait(5)
        installer.cancel()
    if scenario == "cancel_while_running":
        deadline = time.monotonic() + 5
        while not started.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        installer.cancel()
    assert installer.wait(10000)
    qapp.processEvents()
    assert len(results) == 1
    assert results[0][0] is expected_ok, results
    assert installer.was_canceled is expected_canceled
    assert started.exists() is expected_started

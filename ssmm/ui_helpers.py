# ui_helpers.py
import base64
import io
import subprocess
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw, ImageFont
from PySide6.QtGui import QColor, QImage, QPainter, QPixmap

from ssmm import config
from ssmm import pdf_utils
from ssmm.media_utils import pinp_geometry
from ssmm.models import Slide, ProjectParameters
from ssmm.utils import resolve_resource_path, get_ffmpeg_path
from ssmm.watermark import render_watermark_overlay


def waveform_command(audio_path: Path, width: int, height: int) -> Optional[list[str]]:
    """FFmpeg command that writes a waveform PNG of ``audio_path`` to stdout."""
    try:
        ffmpeg_path = get_ffmpeg_path()
    except Exception:
        return None
    return [
        str(ffmpeg_path),
        '-v', 'error',
        '-i', str(audio_path),
        '-filter_complex', f'showwavespic=s={width}x{height}:colors={config.WAVEFORM_COLOR}',
        '-frames:v', '1',
        '-c:v', 'png',
        '-f', 'image2pipe',
        '-',
    ]


def generate_waveform_png_bytes(audio_path: Path, width: int, height: int) -> Optional[bytes]:
    # Thread-safe: runs ffmpeg and returns raw PNG bytes without touching any GUI
    # object, so it can be called from a worker thread. QPixmap must NOT be created
    # off the GUI thread, so the caller builds the pixmap from these bytes itself.
    cmd = waveform_command(audio_path, width, height)
    if cmd is None:
        return None
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            timeout=config.WAVEFORM_GEN_TIMEOUT_S,
            creationflags=config.SUBPROCESS_CREATION_FLAGS,
        )
        if result.returncode != 0 or not result.stdout:
            return None
        return bytes(result.stdout)
    except Exception:
        return None


def generate_waveform_pixmap(audio_path: Path, width: int, height: int) -> Optional[QPixmap]:
    # GUI-thread only (creates a QPixmap).
    data = generate_waveform_png_bytes(audio_path, width, height)
    if not data:
        return None
    pixmap = QPixmap()
    if pixmap.loadFromData(data, "PNG"):
        return pixmap
    return None


def render_pdf_page_to_pixmap(pdf_path: Optional[Path], page_index: int, target_width: int) -> Optional[QPixmap]:
    if not pdf_path:
        return None
    doc = None
    try:
        doc = pdf_utils.open_pdf(pdf_path)
        if not (0 <= page_index < pdf_utils.num_pages(doc)):
            return None
        pil_image = pdf_utils.render_page_to_pil(doc, page_index, target_width=target_width)
        data = pil_image.tobytes("raw", "RGB")
        qimage = QImage(data, pil_image.width, pil_image.height, pil_image.width * 3, QImage.Format_RGB888)
        # QImage shares the `data` buffer; copy() detaches before `data` is freed.
        return QPixmap.fromImage(qimage.copy())
    except Exception:
        return None
    finally:
        pdf_utils.close_pdf(doc)


def _draw_pinp_overlay(base_image: Image.Image, geometry: dict, video_effects: list[str],
                       font: ImageFont.FreeTypeFont) -> Image.Image:
    """Blend the PinP box (or circle) and its effect labels onto ``base_image``."""
    x, y, w, h = geometry['x'], geometry['y'], geometry['w'], geometry['h']

    # Drawing a translucent fill straight onto an RGBA image replaces the pixels
    # instead of blending them, so draw on a transparent layer and composite it.
    overlay = Image.new("RGBA", base_image.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    if "Circle" in video_effects:
        radius = min(w, h) / 2
        center_x, center_y = x + w / 2, y + h / 2
        circle_bounds = [center_x - radius, center_y - radius, center_x + radius, center_y + radius]
        draw.ellipse(circle_bounds, fill=config.PINP_OVERLAY_FILL_COLOR, outline=config.PINP_OVERLAY_OUTLINE_COLOR, width=1)
        draw.rectangle([x, y, x + w, y + h], outline=config.PINP_OVERLAY_OUTLINE_COLOR, width=1)
    else:
        draw.rectangle([x, y, x + w, y + h], fill=config.PINP_OVERLAY_FILL_COLOR, outline=config.PINP_OVERLAY_OUTLINE_COLOR, width=1)

    effect_label_map = {
        "Chroma": "Chroma", "Vignette": "Vignette", "HFlip": "Flip H",
        "VFlip": "Flip V", "Grayscale": "B&W", "Sepia": "Sepia",
        "Negative": "Neg", "Blur": "Blur", "Pixelate": "Pixel"
    }
    labels_to_draw = [label for key, label in effect_label_map.items() if key in video_effects]
    if labels_to_draw:
        # Two labels per line.
        lines = [" ".join(f"[{label}]" for label in labels_to_draw[i:i + 2])
                 for i in range(0, len(labels_to_draw), 2)]
        # A box wider than the frame starts off-screen; keep the text visible.
        text_x = max(x, 0) + 3
        text_y = max(y, 0) + 1
        draw.text((text_x, text_y), "\n".join(lines), font=font, fill="black")

    return Image.alpha_composite(base_image.convert("RGBA"), overlay)

def calculate_pinp_geometry(slide: Slide, output_width: int, output_height: int) -> dict | None:
    if not slide.is_video:
        return None
    return pinp_geometry(slide.tech_info, slide.video_scale, slide.video_position, output_width, output_height)

def qimage_to_pil(qimage: QImage) -> Image.Image:
    rgba = qimage.convertToFormat(QImage.Format_RGBA8888)
    data = bytes(rgba.constBits())[:rgba.sizeInBytes()]
    return Image.frombuffer("RGBA", (rgba.width(), rgba.height()), data, "raw", "RGBA", rgba.bytesPerLine(), 1).copy()

def pil_to_qimage(pil_im: Image.Image) -> QImage:
    rgba = pil_im.convert("RGBA")
    data = rgba.tobytes("raw", "RGBA")
    # QImage shares the buffer; copy() detaches before `data` is freed.
    return QImage(data, rgba.width, rgba.height, rgba.width * 4, QImage.Format_RGBA8888).copy()

def letterbox_to_output(image: Image.Image, output_width: int, output_height: int) -> Image.Image:
    """Fit ``image`` into a canvas with the output aspect ratio, padding with black.

    This mirrors the renderer's scale+pad step, so overlays drawn in output-frame
    coordinates (PinP box, watermark) land where they will appear in the video even
    when the PDF page and the output resolution have different aspect ratios.
    """
    img_w, img_h = image.size
    if img_w <= 0 or img_h <= 0 or output_width <= 0 or output_height <= 0:
        return image
    target_aspect = output_width / output_height
    if abs(img_w / img_h - target_aspect) <= config.PDF_ASPECT_RATIO_TOLERANCE:
        return image
    if img_w / img_h > target_aspect:
        canvas_w, canvas_h = img_w, max(1, round(img_w / target_aspect))
    else:
        canvas_w, canvas_h = max(1, round(img_h * target_aspect)), img_h
    mode = image.mode if image.mode in ("RGB", "RGBA") else "RGBA"
    canvas = Image.new(mode, (canvas_w, canvas_h), (0, 0, 0, 255) if mode == "RGBA" else (0, 0, 0))
    canvas.paste(image, ((canvas_w - img_w) // 2, (canvas_h - img_h) // 2))
    return canvas

def letterbox_pixmap(base_pixmap: QPixmap, output_width: int, output_height: int) -> QPixmap:
    """QPixmap counterpart of letterbox_to_output (same canvas size and placement)."""
    if base_pixmap.isNull() or base_pixmap.height() == 0 or output_height == 0:
        return base_pixmap
    img_w, img_h = base_pixmap.width(), base_pixmap.height()
    target_aspect = output_width / output_height
    if abs(img_w / img_h - target_aspect) <= config.PDF_ASPECT_RATIO_TOLERANCE:
        return base_pixmap
    if img_w / img_h > target_aspect:
        canvas_w, canvas_h = img_w, max(1, round(img_w / target_aspect))
    else:
        canvas_w, canvas_h = max(1, round(img_h * target_aspect)), img_h
    # Composite with QPainter: no PIL/PNG round trip, which took seconds for a
    # page rendered at 4K output width.
    canvas = QPixmap(canvas_w, canvas_h)
    canvas.fill(QColor("black"))
    painter = QPainter(canvas)
    painter.drawPixmap((canvas_w - img_w) // 2, (canvas_h - img_h) // 2, base_pixmap)
    painter.end()
    return canvas

def fitted_page_width(page_width: float, page_height: float, output_width: int, output_height: int) -> int:
    """Render width at which a page fits inside the output frame (as the renderer scales it)."""
    if page_width <= 0 or page_height <= 0:
        return output_width
    return max(1, min(output_width, round(output_height * page_width / page_height)))

def _create_preview_image(base_image: Image.Image, slide: Slide, output_width: int, output_height: int) -> Image.Image:
    pinp_geometry = calculate_pinp_geometry(slide, output_width, output_height)
    if not pinp_geometry:
        return base_image

    thumb_w, thumb_h = base_image.size
    scale_x = thumb_w / output_width
    scale_y = thumb_h / output_height
    scaled_geometry = {
        'x': pinp_geometry['x'] * scale_x,
        'y': pinp_geometry['y'] * scale_y,
        'w': pinp_geometry['width'] * scale_x,
        'h': pinp_geometry['height'] * scale_y
    }

    try:
        # Sized to the frame, but small enough for two lines to fit in the PinP box.
        font_size = max(10, int(min(thumb_h * 0.1, scaled_geometry['h'] * 0.4)))
        font_path = resolve_resource_path("resources/fonts/NotoSans-Regular.ttf")
        font = ImageFont.truetype(str(font_path), font_size)
    except Exception:
        font = ImageFont.load_default()

    return _draw_pinp_overlay(base_image, scaled_geometry, slide.video_effects, font)

def superimpose_pinp_info(base_pixmap: QPixmap, slide: Slide, output_width: int, output_height: int) -> QPixmap:
    pil_image = qimage_to_pil(base_pixmap.toImage())
    pil_image_with_overlay = _create_preview_image(pil_image, slide, output_width, output_height)
    result_qimage = pil_to_qimage(pil_image_with_overlay)
    return QPixmap.fromImage(result_qimage)

def superimpose_watermark(base_pixmap: QPixmap, params: ProjectParameters) -> QPixmap:
    # Generate the overlay at the pixmap's own pixel size so it scales proportionally
    # and matches the final video. Any failure leaves the preview untouched.
    try:
        overlay = render_watermark_overlay(params, base_pixmap.width(), base_pixmap.height())
        if overlay is None:
            return base_pixmap
        data = overlay.tobytes("raw", "RGBA")
        overlay_image = QImage(data, overlay.width, overlay.height, overlay.width * 4, QImage.Format_RGBA8888)
        result = QPixmap(base_pixmap)
        painter = QPainter(result)
        painter.drawImage(0, 0, overlay_image)  # 'data' stays referenced until here
        painter.end()
        return result
    except Exception:
        return base_pixmap

def create_pinp_preview_for_report(base_slide_image: Optional[Image.Image], slide: Slide, output_width: int, output_height: int) -> str:
    try:
        preview_width = config.PINP_VALIDATION_PREVIEW_WIDTH
        
        if base_slide_image:
            base_slide_image = letterbox_to_output(base_slide_image, output_width, output_height)
            base_w, base_h = base_slide_image.size
            preview_height = int(preview_width * (base_h / base_w))
            image = base_slide_image.resize((preview_width, preview_height), Image.Resampling.LANCZOS)
        else:
            preview_height = int(preview_width * (output_height / output_width))
            image = Image.new('RGB', (preview_width, preview_height), color=config.PINP_VALIDATION_PREVIEW_BG_COLOR)
            draw = ImageDraw.Draw(image)
            draw.rectangle([0, 0, preview_width - 1, preview_height - 1], outline=config.PINP_VALIDATION_PREVIEW_OUTLINE_COLOR, width=1)

        image_with_overlay = _create_preview_image(image, slide, output_width, output_height)

        buffered = io.BytesIO()
        image_with_overlay.save(buffered, format="PNG")
        img_str = base64.b64encode(buffered.getvalue()).decode('utf-8')
        return img_str
    except Exception:
        return ""
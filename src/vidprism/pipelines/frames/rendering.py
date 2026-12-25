"""Contact-sheet layout, adaptive millisecond/frame badges, and Pillow rendering."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from ...output import format_hms, format_hms_ms
from .models import ImageFormat, SelectedFrame

_BG_COLOR = (17, 19, 24)
_HEADER_BG = (24, 27, 36)
_TILE_EMPTY_BG = (28, 31, 40)
_BORDER_COLOR = (46, 52, 68)
_TEXT_COLOR = (244, 246, 250)
_MUTED_TEXT_COLOR = (178, 186, 204)
_BADGE_BG = (12, 14, 20, 215)
_GUTTER = 6
_HEADER_HEIGHT = 40
_MAX_DEFAULT_SHEET_WIDTH = 2048


def default_tile_width(cols: int) -> int:
    """Choose a balanced per-tile width keeping default sheet width <= 2048px for any COLS×ROWS grid."""
    if cols <= 3:
        return 640
    raw = (_MAX_DEFAULT_SHEET_WIDTH - _GUTTER) // cols - _GUTTER
    even = raw - (raw % 2)
    return max(160, min(504, even))


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def should_use_subsecond_labels(frames: list[SelectedFrame]) -> bool:
    """Switch contact-sheet labels to millisecond precision when whole-second labels would collide or blur."""
    if not frames:
        return False
    if any(f.frame_index is not None for f in frames):
        return True
    if (frames[-1].time_sec - frames[0].time_sec) < 10.0:
        return True
    if any((frames[i + 1].time_sec - frames[i].time_sec) < 1.0 for i in range(len(frames) - 1)):
        return True
    hms_labels = [format_hms(f.time_sec) for f in frames]
    return len(set(hms_labels)) < len(hms_labels)


def compose_contact_sheet(
    tile_entries: list[tuple[SelectedFrame, Path]],
    *,
    cols: int,
    rows: int,
    tile_width: int,
    sheet_index: int,
    total_sheets: int,
    canonical_id: str,
    out_path: Path,
    img_format: ImageFormat,
) -> tuple[int, int, list[dict[str, Any]]]:
    """Compose a timestamped COLS×ROWS contact sheet using Pillow into `out_path`."""
    opened: list[tuple[SelectedFrame, Image.Image]] = []
    tile_height = max(120, int(round(tile_width * 9 / 16)))

    for frame, img_path in tile_entries:
        with Image.open(img_path) as im:
            rgb = im.convert("RGB")
            if rgb.width != tile_width:
                new_h = max(1, int(round(rgb.height * (tile_width / rgb.width))))
                rgb = rgb.resize((tile_width, new_h), Image.Resampling.LANCZOS)
            opened.append((frame, rgb))

    if opened:
        tile_height = max(im.height for _, im in opened)

    canvas_w = _GUTTER + cols * (tile_width + _GUTTER)
    canvas_h = _HEADER_HEIGHT + _GUTTER + rows * (tile_height + _GUTTER)

    canvas = Image.new("RGBA", (canvas_w, canvas_h), _BG_COLOR + (255,))
    draw = ImageDraw.Draw(canvas, "RGBA")

    draw.rectangle([0, 0, canvas_w, _HEADER_HEIGHT], fill=_HEADER_BG + (255,))
    header_font = _load_font(max(13, min(18, int(tile_width * 0.032))))
    badge_font = _load_font(max(12, min(20, int(tile_width * 0.034))))
    cell_font = _load_font(max(10, min(15, int(tile_width * 0.024))))

    sheet_frames = [f for f, _ in opened]
    use_subsec = should_use_subsecond_labels(sheet_frames)
    ts_fmt = format_hms_ms if use_subsec else format_hms
    t_start = ts_fmt(opened[0][0].time_sec) if opened else ts_fmt(0.0)
    t_end = ts_fmt(opened[-1][0].time_sec) if opened else ts_fmt(0.0)
    if opened and opened[0][0].frame_index is not None and opened[-1][0].frame_index is not None:
        frame_span = f"F{opened[0][0].frame_index}-F{opened[-1][0].frame_index}  |  "
    else:
        frame_span = ""
    header_text = (
        f"Sheet {sheet_index}/{total_sheets}  |  {frame_span}{t_start} - {t_end}  |  {cols}x{rows}  |  {canonical_id}"
    )
    draw.text((12, (_HEADER_HEIGHT - 16) // 2), header_text, fill=_TEXT_COLOR + (255,), font=header_font)

    frames_meta: list[dict[str, Any]] = []

    for idx in range(cols * rows):
        r, c = divmod(idx, cols)
        x = _GUTTER + c * (tile_width + _GUTTER)
        y = _HEADER_HEIGHT + _GUTTER + r * (tile_height + _GUTTER)

        if idx >= len(opened):
            draw.rectangle(
                [x, y, x + tile_width, y + tile_height],
                fill=_TILE_EMPTY_BG + (255,),
                outline=_BORDER_COLOR + (255,),
                width=1,
            )
            continue

        frame, tile_im = opened[idx]
        draw.rectangle([x, y, x + tile_width, y + tile_height], fill=(0, 0, 0, 255))
        y_off = y + (tile_height - tile_im.height) // 2
        canvas.paste(tile_im, (x, y_off))
        draw.rectangle(
            [x, y, x + tile_width - 1, y + tile_height - 1],
            outline=_BORDER_COLOR + (255,),
            width=1,
        )

        cell_label = f"r{r + 1}c{c + 1}"
        ts_label = ts_fmt(frame.time_sec)
        badge_label = f"F{frame.frame_index} · {ts_label}" if frame.frame_index is not None else ts_label

        c_bbox = draw.textbbox((0, 0), cell_label, font=cell_font)
        cw = c_bbox[2] - c_bbox[0]
        ch = c_bbox[3] - c_bbox[1]
        draw.rounded_rectangle(
            [x + 6, y + 6, x + 6 + cw + 10, y + 6 + ch + 6],
            radius=4,
            fill=_BADGE_BG,
        )
        draw.text((x + 11, y + 8), cell_label, fill=_MUTED_TEXT_COLOR + (255,), font=cell_font)

        t_bbox = draw.textbbox((0, 0), badge_label, font=badge_font)
        tw = t_bbox[2] - t_bbox[0]
        th = t_bbox[3] - t_bbox[1]
        bx0 = x + 6
        by1 = y + tile_height - 6
        by0 = by1 - th - 10
        bx1 = bx0 + tw + 14
        draw.rounded_rectangle([bx0, by0, bx1, by1], radius=5, fill=_BADGE_BG)
        draw.text((bx0 + 7, by0 + 4), badge_label, fill=_TEXT_COLOR + (255,), font=badge_font)

        meta_entry: dict[str, Any] = {
            "cell": cell_label,
            "time_sec": frame.time_sec,
            "time_hms": ts_label,
            "source": frame.source,
        }
        if frame.frame_index is not None:
            meta_entry["frame_index"] = frame.frame_index
        frames_meta.append(meta_entry)

    final_img = canvas.convert("RGB")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if img_format == "png":
        final_img.save(out_path, format="PNG", optimize=True)
    else:
        final_img.save(out_path, format="JPEG", quality=88, optimize=True)
    return canvas_w, canvas_h, frames_meta

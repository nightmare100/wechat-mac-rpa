"""Render markings on a copy of a matched treasure map."""
from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PIL import Image, ImageDraw, ImageFont

from .grid import COLS, DEFAULT_COVER_DIR, ROWS, board_for, prize_cells, read_rgb

if TYPE_CHECKING:
    from .recognition import BoardObservation
    from .structure import StructuredBoard

_GRID_COLOR = (181, 229, 255, 220)
_PRIZE_COLOR = (255, 213, 59, 96)
_COVER_COLOR = (70, 170, 255, 110)
_REVEALED_DIM = (17, 28, 21, 130)
_RANK_FILL = (235, 203, 128, 230)
_RANK_OUTLINE = (255, 245, 200, 255)
_RANK_TEXT = (26, 20, 10, 255)
_LABEL_BG = (20, 26, 21)
_LABEL_TEXT = (230, 238, 224, 255)


def render_match_image(source: Path, target: Path, *, cover_dir: Path = DEFAULT_COVER_DIR) -> None:
    pixels = read_rgb(source)
    board = board_for(pixels)
    prizes = prize_cells(pixels, board, cover_dir)
    image = Image.fromarray(pixels)
    draw = ImageDraw.Draw(image, "RGBA")

    for row, col in prizes:
        x0, y0, x1, y1 = board.cell_bounds(row, col)
        draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=_PRIZE_COLOR)

    left, top = board.x, board.y
    right, bottom = left + board.width - 1, top + board.height - 1
    width = max(1, round(board.width / 375))
    draw.rectangle((left, top, right, bottom), outline=_GRID_COLOR, width=width)
    for col in range(1, COLS):
        x, _, _, _ = board.cell_bounds(0, col)
        draw.line((x, top, x, bottom), fill=_GRID_COLOR, width=width)
    for row in range(1, ROWS):
        _, y, _, _ = board.cell_bounds(row, 0)
        draw.line((left, y, right, y), fill=_GRID_COLOR, width=width)

    image.save(target, format="PNG")


def _load_font(size: int):
    for candidate in (
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/SFNS.ttf",
    ):
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def render_prediction_image(
    pixels, structured: StructuredBoard, prediction: dict, target: Path
) -> None:
    """Render cropped board with 1-based row/col headers, heatmap tint, and Top-3 rank badges."""
    board = structured.board
    cropped = Image.fromarray(pixels).crop((board.x, board.y, board.x + board.width, board.y + board.height))
    cell_w = board.width / COLS
    cell_h = board.height / ROWS
    margin = max(24, round(min(cell_w, cell_h) * 0.65))

    canvas = Image.new("RGB", (board.width + margin, board.height + margin), _LABEL_BG)
    canvas.paste(cropped, (margin, margin))
    draw = ImageDraw.Draw(canvas, "RGBA")

    label_font = _load_font(max(12, round(margin * 0.52)))
    rank_font = _load_font(max(16, round(min(cell_w, cell_h) * 0.55)))

    for col in range(COLS):
        cx = margin + (col + 0.5) * cell_w
        draw.text((cx, margin / 2), str(col + 1), fill=_LABEL_TEXT, font=label_font, anchor="mm")
    for row in range(ROWS):
        cy = margin + (row + 0.5) * cell_h
        draw.text((margin / 2, cy), str(row + 1), fill=_LABEL_TEXT, font=label_font, anchor="mm")

    cells = prediction.get("cells") or []
    scores = [cell["recommendScore"] for cell in cells if cell.get("recommendScore") is not None]
    low = min(scores) if scores else 0.0
    high = max(scores) if scores else 0.0
    ranks = {
        (item["row"], item["col"]): idx + 1
        for idx, item in enumerate(prediction.get("recommendedCells") or [])
    }

    for cell in cells:
        row, col = cell["row"], cell["col"]
        x0 = margin + int(col * cell_w)
        x1 = margin + int((col + 1) * cell_w)
        y0 = margin + int(row * cell_h)
        y1 = margin + int((row + 1) * cell_h)
        if cell.get("revealed"):
            fill = _PRIZE_COLOR if cell.get("itemType") == "crown" else _REVEALED_DIM
            draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=fill)
        elif cell.get("recommendScore") is not None:
            portion = (cell["recommendScore"] - low) / (high - low) if high > low else 0.0
            alpha = int(28 + portion * 105)
            draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=(212, 168, 72, alpha))

    line_w = max(1, round(board.width / 375))
    for col in range(COLS + 1):
        x = margin + int(col * cell_w)
        draw.line((x, margin, x, margin + board.height), fill=_GRID_COLOR, width=line_w)
    for row in range(ROWS + 1):
        y = margin + int(row * cell_h)
        draw.line((margin, y, margin + board.width, y), fill=_GRID_COLOR, width=line_w)

    for (row, col), rank in ranks.items():
        x0 = margin + int(col * cell_w)
        x1 = margin + int((col + 1) * cell_w)
        y0 = margin + int(row * cell_h)
        y1 = margin + int((row + 1) * cell_h)
        draw.rectangle((x0 + 1, y0 + 1, x1 - 2, y1 - 2), outline=_RANK_OUTLINE, width=max(2, line_w + 1))
        radius = max(10, int(min(cell_w, cell_h) * 0.34))
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=_RANK_FILL, outline=_RANK_OUTLINE, width=2)
        draw.text((cx, cy), str(rank), fill=_RANK_TEXT, font=rank_font, anchor="mm")

    canvas.save(target, format="PNG")


def render_observation(pixels, observation: BoardObservation, target: Path) -> None:
    image = Image.fromarray(pixels)
    draw = ImageDraw.Draw(image, "RGBA")
    board = observation.board
    crowns = {(crown.row, crown.col) for crown in observation.crowns}
    marks = {cell: _COVER_COLOR for cell in observation.cover_candidates}
    marks.update({cell: _PRIZE_COLOR for cell in crowns})
    for row in range(ROWS):
        for col in range(COLS):
            x0, y0, x1, y1 = board.cell_bounds(row, col)
            draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=marks.get((row, col)), outline=_GRID_COLOR, width=2)
    image.save(target, format="PNG")


def _load_font(size: int):
    for candidate in (
        "/System/Library/Fonts/Helvetica.ttc",
        "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
        "/System/Library/Fonts/SFNS.ttf",
    ):
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def render_prediction_image(
    pixels, structured: StructuredBoard, prediction: dict, target: Path
) -> None:
    """Render cropped board with 1-based row/col headers, heatmap tint, and Top-3 rank badges."""
    board = structured.board
    cropped = Image.fromarray(pixels).crop((board.x, board.y, board.x + board.width, board.y + board.height))
    cell_w = board.width / COLS
    cell_h = board.height / ROWS
    margin = max(24, round(min(cell_w, cell_h) * 0.65))

    canvas = Image.new("RGB", (board.width + margin, board.height + margin), _LABEL_BG)
    canvas.paste(cropped, (margin, margin))
    draw = ImageDraw.Draw(canvas, "RGBA")

    label_font = _load_font(max(12, round(margin * 0.52)))
    rank_font = _load_font(max(16, round(min(cell_w, cell_h) * 0.55)))

    for col in range(COLS):
        cx = margin + (col + 0.5) * cell_w
        draw.text((cx, margin / 2), str(col + 1), fill=_LABEL_TEXT, font=label_font, anchor="mm")
    for row in range(ROWS):
        cy = margin + (row + 0.5) * cell_h
        draw.text((margin / 2, cy), str(row + 1), fill=_LABEL_TEXT, font=label_font, anchor="mm")

    cells = prediction.get("cells") or []
    scores = [cell["recommendScore"] for cell in cells if cell.get("recommendScore") is not None]
    low = min(scores) if scores else 0.0
    high = max(scores) if scores else 0.0
    ranks = {
        (item["row"], item["col"]): idx + 1
        for idx, item in enumerate(prediction.get("recommendedCells") or [])
    }

    for cell in cells:
        row, col = cell["row"], cell["col"]
        x0 = margin + int(col * cell_w)
        x1 = margin + int((col + 1) * cell_w)
        y0 = margin + int(row * cell_h)
        y1 = margin + int((row + 1) * cell_h)
        if cell.get("revealed"):
            fill = _PRIZE_COLOR if cell.get("itemType") == "crown" else _REVEALED_DIM
            draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=fill)
        elif cell.get("recommendScore") is not None:
            portion = (cell["recommendScore"] - low) / (high - low) if high > low else 0.0
            alpha = int(28 + portion * 105)
            draw.rectangle((x0, y0, x1 - 1, y1 - 1), fill=(212, 168, 72, alpha))

    line_w = max(1, round(board.width / 375))
    for col in range(COLS + 1):
        x = margin + int(col * cell_w)
        draw.line((x, margin, x, margin + board.height), fill=_GRID_COLOR, width=line_w)
    for row in range(ROWS + 1):
        y = margin + int(row * cell_h)
        draw.line((margin, y, margin + board.width, y), fill=_GRID_COLOR, width=line_w)

    for (row, col), rank in ranks.items():
        x0 = margin + int(col * cell_w)
        x1 = margin + int((col + 1) * cell_w)
        y0 = margin + int(row * cell_h)
        y1 = margin + int((row + 1) * cell_h)
        draw.rectangle((x0 + 1, y0 + 1, x1 - 2, y1 - 2), outline=_RANK_OUTLINE, width=max(2, line_w + 1))
        radius = max(10, int(min(cell_w, cell_h) * 0.34))
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        draw.ellipse((cx - radius, cy - radius, cx + radius, cy + radius), fill=_RANK_FILL, outline=_RANK_OUTLINE, width=2)
        draw.text((cx, cy), str(rank), fill=_RANK_TEXT, font=rank_font, anchor="mm")

    canvas.save(target, format="PNG")

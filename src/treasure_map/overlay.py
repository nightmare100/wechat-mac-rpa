"""Render markings on a copy of a matched treasure map."""
from pathlib import Path

from PIL import Image, ImageDraw

from .grid import COLS, DEFAULT_COVER_DIR, ROWS, board_for, prize_cells, read_rgb

_GRID_COLOR = (181, 229, 255, 220)
_PRIZE_COLOR = (255, 213, 59, 96)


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

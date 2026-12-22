"""Recognize item placements for the observed new-version board profile."""
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from .grid import COLS, ROWS, Board
from .prediction import ITEM_CODES, ITEM_TYPES, UNKNOWN, ObservedCell
from .recognition import BoardRecognizer

_CELL = 50
_PADDING = 45
_ALIGNMENT = 5
_EMPTY_MARGIN = 6
_EMPTY_MAX_MAD = 4.5
_ASSETS = Path(__file__).with_name("assets") / "items"
_EMPTY_TILE = Path(__file__).with_name("assets") / "empty_tile.png"

# Origin offsets are measured relative to each shape's logical center. These
# masks describe the occupied cells, including rotations, independently of ink
# that extends into adjacent cells.
_PROFILES = (
    ("key", (-71, -18), ((1, 1, 1),), 0.070, (0, 1, 2, 3)),
    ("sword", (-43, -25), ((1, 1),), 0.035, (0, 3)),
    ("anchor", (-48, -41), ((0, 1, 0), (1, 1, 1)), 0.055, (0, 1, 2, 3)),
    ("dice", (-40, -42), ((1, 1), (1, 1)), 0.045, (0,)),
    ("bow", (-53, -75), ((1, 1, 1), (0, 1, 1), (0, 0, 1)), 0.100, (0, 1, 2, 3)),
    ("chest", (-66, -44), ((1, 1, 1), (1, 1, 1)), 0.048, (0, 3)),
)


@dataclass(frozen=True)
class ItemPlacement:
    item_type: str
    row: int
    col: int
    rotation: int
    occupied_cells: tuple[tuple[int, int], ...]
    template_error: float


@dataclass(frozen=True)
class StructuredBoard:
    board: Board
    items: tuple[ItemPlacement, ...]
    cover_candidates: tuple[tuple[int, int], ...]
    conflicts: tuple[tuple[int, int], ...]
    empty_cells: tuple[tuple[int, int], ...] = ()

    @property
    def complete(self) -> bool:
        # Inventory check for the supplied new-version dataset. A single missing
        # or overlapping detection must go to review instead of filling blanks.
        inventory = Counter(item.item_type for item in self.items)
        return (
            not self.cover_candidates and not self.conflicts
            and inventory["crown"] == inventory["sword"] == 8
            and inventory["key"] + inventory["dice"] + inventory["anchor"] == 9
            and inventory["chest"] + inventory["bow"] == 9
        )

    def matrix(self, complete: bool = False) -> tuple[int, ...]:
        cells = [ITEM_CODES["empty"] if complete else UNKNOWN] * (ROWS * COLS)
        excluded = set(self.cover_candidates) | set(self.conflicts)
        for item in self.items:
            for row, col in item.occupied_cells:
                if (row, col) not in excluded:
                    cells[row * COLS + col] = ITEM_CODES[item.item_type]
        if not complete:
            for row, col in self.empty_cells:
                idx = row * COLS + col
                if (row, col) not in excluded and cells[idx] == UNKNOWN:
                    cells[idx] = ITEM_CODES["empty"]
        return tuple(cells)

    def observations(self) -> tuple[ObservedCell, ...]:
        output = []
        known_covers = set(self.cover_candidates)
        conflicts = set(self.conflicts)
        for cell, code in enumerate(self.matrix(complete=self.complete)):
            row, col = divmod(cell, COLS)
            if code == UNKNOWN:
                if known_covers and (row, col) not in known_covers:
                    confidence = 0.0 if (row, col) in conflicts else 0.80
                    output.append(ObservedCell(row, col, True, confidence=confidence))
                continue
            if code == ITEM_CODES["crown"]:
                confidence = 0.95
            elif code == ITEM_CODES["empty"]:
                confidence = 0.90
            else:
                confidence = 0.80
            output.append(ObservedCell(row, col, True, ITEM_TYPES[code], confidence))
        return tuple(output)


@dataclass(frozen=True)
class _Template:
    item_type: str
    rotation: int
    pixels: np.ndarray
    mask: np.ndarray
    offset: tuple[int, int]
    height: int
    width: int
    cells: tuple[tuple[int, int], ...]
    max_error: float


class LayoutRecognizer:
    def __init__(self, board_recognizer: BoardRecognizer | None = None):
        self.board_recognizer = board_recognizer or BoardRecognizer()
        self.templates = tuple(_load_templates())
        self._empty_tile = _load_empty_tile()

    def recognize(self, image: np.ndarray) -> StructuredBoard:
        observation = self.board_recognizer.recognize(image)
        board = observation.board
        patch = image[board.y:board.y + board.height, board.x:board.x + board.width]
        normalized = cv2.resize(patch, (COLS * _CELL, ROWS * _CELL))
        padded = cv2.copyMakeBorder(
            normalized, _PADDING, _PADDING, _PADDING, _PADDING, cv2.BORDER_CONSTANT, value=(125, 54, 32)
        )
        items = [
            ItemPlacement("crown", crown.row, crown.col, 0, ((crown.row, crown.col),), crown.template_error)
            for crown in observation.crowns
        ]
        for template in self.templates:
            items.extend(_find_placements(padded, template))
        claims = Counter(cell for item in items for cell in item.occupied_cells)
        conflicts = tuple(sorted(cell for cell, occurrences in claims.items() if occurrences > 1))
        empty_cells = _find_empty_cells(normalized, self._empty_tile, set(observation.cover_candidates) | set(claims))
        items.sort(key=lambda item: (item.row, item.col, item.item_type, item.rotation))
        return StructuredBoard(board, tuple(items), observation.cover_candidates, conflicts, empty_cells)


def _load_empty_tile() -> np.ndarray | None:
    if not _EMPTY_TILE.is_file():
        return None
    with Image.open(_EMPTY_TILE) as image:
        return np.asarray(image.convert("RGB"), dtype=np.float32)


def _find_empty_cells(
    normalized: np.ndarray, empty_tile: np.ndarray | None, occupied_or_covered: set[tuple[int, int]]
) -> tuple[tuple[int, int], ...]:
    if empty_tile is None:
        return ()
    detected = []
    for row in range(ROWS):
        y0, y1 = row * _CELL + _EMPTY_MARGIN, (row + 1) * _CELL - _EMPTY_MARGIN
        for col in range(COLS):
            if (row, col) in occupied_or_covered:
                continue
            x0, x1 = col * _CELL + _EMPTY_MARGIN, (col + 1) * _CELL - _EMPTY_MARGIN
            tile = normalized[y0:y1, x0:x1].astype(np.float32)
            if float(np.mean(np.abs(tile - empty_tile))) <= _EMPTY_MAX_MAD:
                detected.append((row, col))
    return tuple(detected)


def _load_templates():
    for item, (x, y), shape, threshold, rotations in _PROFILES:
        with Image.open(_ASSETS / f"{item}.png") as image:
            rgba = np.asarray(image.convert("RGBA"))
        corners = np.array([[x, y], [x + rgba.shape[1], y + rgba.shape[0]]])
        footprint = np.asarray(shape)
        for rotation in range(4):
            if rotation in rotations:
                height, width = footprint.shape
                offset = tuple(int(value) for value in corners.min(axis=0))
                cells = tuple((int(row), int(col)) for row, col in zip(*np.nonzero(footprint)))
                yield _Template(
                    item, rotation * 90, rgba[..., :3].copy(), (rgba[..., 3] > 0).astype(np.uint8),
                    offset, height, width, cells, threshold,
                )
            rgba = cv2.rotate(rgba, cv2.ROTATE_90_CLOCKWISE)
            footprint = np.rot90(footprint, -1)
            corners = np.column_stack((-corners[:, 1], corners[:, 0]))


def _find_placements(patch: np.ndarray, template: _Template):
    scores = cv2.matchTemplate(patch, template.pixels, cv2.TM_SQDIFF_NORMED, mask=template.mask)
    offset_x, offset_y = template.offset
    base_x = _PADDING + template.width * _CELL // 2 + offset_x
    base_y = _PADDING + template.height * _CELL // 2 + offset_y
    for row in range(ROWS + 1 - template.height):
        for col in range(COLS + 1 - template.width):
            y, x = base_y + row * _CELL, base_x + col * _CELL
            window = scores[y - _ALIGNMENT:y + _ALIGNMENT + 1, x - _ALIGNMENT:x + _ALIGNMENT + 1]
            finite_scores = window[np.isfinite(window)]
            if not finite_scores.size:
                continue
            error = max(0.0, float(finite_scores.min()))
            if error <= template.max_error:
                cells = tuple((row + dy, col + dx) for dy, dx in template.cells)
                yield ItemPlacement(template.item_type, row, col, template.rotation, cells, round(error, 5))

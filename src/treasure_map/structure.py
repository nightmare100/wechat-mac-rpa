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
_SUB_MARGIN = 4
_SUB_MAX_ERROR = 0.050
_ASSETS = Path(__file__).with_name("assets") / "items"
_EMPTY_TILE = Path(__file__).with_name("assets") / "empty_tile.png"

# Origin offsets are measured relative to each shape's logical center. These
# masks describe the occupied cells, including rotations, independently of ink
# that extends into adjacent cells.
_PROFILES = (
    ("key", (-71, -43), ((1, 1, 1), (1, 0, 0)), 0.070, (0, 1, 2, 3)),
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


def _shape_variants() -> dict[str, tuple[tuple[int, tuple[tuple[int, int], ...]], ...]]:
    variants: dict[str, list[tuple[int, tuple[tuple[int, int], ...]]]] = {}
    for item_type, _, shape, _, rotations in _PROFILES:
        footprint = np.asarray(shape)
        entries: list[tuple[int, tuple[tuple[int, int], ...]]] = []
        for rotation in range(4):
            if rotation in rotations:
                cells = tuple((int(r), int(c)) for r, c in zip(*np.nonzero(footprint)))
                entries.append((rotation * 90, cells))
            footprint = np.rot90(footprint, -1)
        variants[item_type] = tuple(entries)
    return variants


_SHAPE_VARIANTS = _shape_variants()


def _unique_missing_item(
    resolved: list[ItemPlacement],
    covers: set[tuple[int, int]],
    empties: set[tuple[int, int]],
) -> ItemPlacement | None:
    """Infer a single missing item only when its placement is logically unique."""
    inventory = Counter(item.item_type for item in resolved)
    if inventory["crown"] != 8:
        return None
    missing_swords = 8 - inventory["sword"]
    missing_medium = 9 - (inventory["key"] + inventory["dice"] + inventory["anchor"])
    missing_large = 9 - (inventory["bow"] + inventory["chest"])
    if missing_swords < 0 or missing_medium < 0 or missing_large < 0:
        return None
    if missing_swords + missing_medium + missing_large != 1:
        return None

    occupied = {cell for item in resolved for cell in item.occupied_cells}
    remaining_covers = covers - occupied
    if not remaining_covers:
        return None

    if missing_swords == 1:
        # A completely hidden sword must lie entirely inside remaining_covers.
        target_types = ("sword",)
        allowed_cells = remaining_covers
    elif missing_medium == 1:
        target_types = ("key", "dice", "anchor")
        allowed_cells = {(r, c) for r in range(ROWS) for c in range(COLS)} - occupied - empties
    else:
        target_types = ("bow", "chest")
        allowed_cells = {(r, c) for r in range(ROWS) for c in range(COLS)} - occupied - empties

    candidates: list[ItemPlacement] = []
    for item_type in target_types:
        for rotation, rel_cells in _SHAPE_VARIANTS[item_type]:
            max_r = max(dr for dr, _ in rel_cells)
            max_c = max(dc for _, dc in rel_cells)
            for row in range(ROWS - max_r):
                for col in range(COLS - max_c):
                    cells = tuple((row + dr, col + dc) for dr, dc in rel_cells)
                    cell_set = set(cells)
                    if cell_set <= allowed_cells and (cell_set & remaining_covers):
                        candidates.append(ItemPlacement(item_type, row, col, rotation, cells, 0.0))
                        if len(candidates) > 1:
                            return None
    return candidates[0] if len(candidates) == 1 else None


def _has_full_inventory(items: tuple[ItemPlacement, ...]) -> bool:
    inventory = Counter(item.item_type for item in items)
    return (
        inventory["crown"] == inventory["sword"] == 8
        and inventory["key"] + inventory["dice"] + inventory["anchor"] == 9
        and inventory["chest"] + inventory["bow"] == 9
    )


@dataclass(frozen=True)
class StructuredBoard:
    board: Board
    items: tuple[ItemPlacement, ...]
    cover_candidates: tuple[tuple[int, int], ...]
    conflicts: tuple[tuple[int, int], ...]
    empty_cells: tuple[tuple[int, int], ...] = ()
    inferred_items: tuple[ItemPlacement, ...] = ()

    @property
    def resolved_items(self) -> tuple[ItemPlacement, ...]:
        """All full items plus unambiguous partial items that resolve covered cells."""
        if not self.cover_candidates:
            return self.items
        if self.conflicts:
            return ()
        covers = set(self.cover_candidates)
        occupied = {cell for item in self.items for cell in item.occupied_cells}
        empties = set(self.empty_cells)
        candidates = []
        for item in self.inferred_items:
            cells = set(item.occupied_cells)
            if not (cells & covers) or not (cells - covers):
                continue
            if cells & occupied or cells & empties:
                continue
            candidates.append(item)
        accepted: list[ItemPlacement] = []
        claimed: dict[tuple[int, int], float] = {}
        for item in sorted(
            candidates,
            key=lambda candidate: (candidate.template_error, candidate.row, candidate.col, candidate.item_type, candidate.rotation),
        ):
            overlaps = [claimed[cell] for cell in item.occupied_cells if cell in claimed]
            if overlaps:
                # Reject the whole board if an overlapping partial match has a comparable error.
                if item.template_error <= max(overlaps) * 2.0:
                    return ()
                continue
            accepted.append(item)
            for cell in item.occupied_cells:
                claimed[cell] = item.template_error
        combined = [*self.items, *accepted]
        if not _has_full_inventory(tuple(combined)):
            inferred_last = _unique_missing_item(combined, covers, empties)
            if inferred_last is not None:
                combined.append(inferred_last)
        return tuple(sorted(
            combined,
            key=lambda item: (item.row, item.col, item.item_type, item.rotation),
        ))

    @property
    def complete(self) -> bool:
        # Inventory check for the supplied new-version dataset. A physically
        # open board or a partially covered board whose full 34-item inventory
        # is unambiguously determined (leaving any remaining covers forced empty)
        # counts as complete; anything missing or conflicting goes to review.
        if self.conflicts:
            return False
        if not self.cover_candidates:
            return _has_full_inventory(self.items)
        resolved = self.resolved_items
        return bool(resolved) and _has_full_inventory(resolved)

    def matrix(self, complete: bool = False) -> tuple[int, ...]:
        cells = [ITEM_CODES["empty"] if complete else UNKNOWN] * (ROWS * COLS)
        if complete and self.complete:
            for item in self.resolved_items:
                for row, col in item.occupied_cells:
                    cells[row * COLS + col] = ITEM_CODES[item.item_type]
            return tuple(cells)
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
        inferred: dict[tuple[int, int], str] = {}
        for item in sorted(
            self.inferred_items,
            key=lambda candidate: (
                candidate.template_error, candidate.row, candidate.col, candidate.item_type, candidate.rotation
            ),
        ):
            if any(cell in inferred or cell in conflicts for cell in item.occupied_cells):
                continue
            for cell in item.occupied_cells:
                inferred[cell] = item.item_type

        for cell, code in enumerate(self.matrix(complete=self.complete)):
            row, col = divmod(cell, COLS)
            if code == UNKNOWN:
                inferred_type = inferred.get((row, col))
                if inferred_type is not None and (row, col) not in conflicts:
                    output.append(ObservedCell(row, col, True, inferred_type, 0.80))
                    continue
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


@dataclass(frozen=True)
class _SubTemplate:
    template: _Template
    dy: int
    dx: int
    pixels: np.ndarray


class LayoutRecognizer:
    def __init__(self, board_recognizer: BoardRecognizer | None = None):
        self.board_recognizer = board_recognizer or BoardRecognizer()
        self.templates = tuple(_load_templates())
        self._empty_tile = _load_empty_tile()
        self._sub_templates = tuple(_load_sub_templates(self.templates, self._empty_tile))

    def recognize(self, image: np.ndarray) -> StructuredBoard:
        observation = self.board_recognizer.recognize(image)
        result = self._recognize_board(image, observation.board, observation.crowns, observation.cover_candidates)
        if not result.complete and not result.conflicts:
            occupied = {cell for item in result.items for cell in item.occupied_cells} | set(result.cover_candidates)
            row0_empty = all((0, col) not in occupied for col in range(COLS))
            row11_empty = all((ROWS - 1, col) not in occupied for col in range(COLS))
            row_step = round(observation.board.height / ROWS)
            shifts = ([1] if row0_empty else []) + ([-1] if row11_empty else [])
            for delta in shifts:
                shifted_y = observation.board.y + delta * row_step
                if not (0 <= shifted_y and shifted_y + observation.board.height <= image.shape[0]):
                    continue
                shifted_board = Board(
                    observation.board.x, shifted_y, observation.board.width, observation.board.height
                )
                shifted_crowns = tuple(
                    type(crown)(crown.row - delta, crown.col, crown.template_error)
                    for crown in observation.crowns
                    if 0 <= crown.row - delta < ROWS
                )
                shifted_covers = tuple(
                    (row - delta, col)
                    for row, col in observation.cover_candidates
                    if 0 <= row - delta < ROWS
                )
                candidate = self._recognize_board(image, shifted_board, shifted_crowns, shifted_covers)
                if candidate.complete or (not candidate.conflicts and len(candidate.items) > len(result.items)):
                    result = candidate
                    if result.complete:
                        break
        return result

    def _recognize_board(
        self, image: np.ndarray, board: Board, crowns, cover_candidates: tuple[tuple[int, int], ...]
    ) -> StructuredBoard:
        patch = image[board.y:board.y + board.height, board.x:board.x + board.width]
        normalized = cv2.resize(patch, (COLS * _CELL, ROWS * _CELL))
        padded = cv2.copyMakeBorder(
            normalized, _PADDING, _PADDING, _PADDING, _PADDING, cv2.BORDER_CONSTANT, value=(125, 54, 32)
        )
        items = [
            ItemPlacement("crown", crown.row, crown.col, 0, ((crown.row, crown.col),), crown.template_error)
            for crown in crowns
        ]
        for template in self.templates:
            items.extend(_find_placements(padded, template))
        claims = Counter(cell for item in items for cell in item.occupied_cells)
        conflicts = tuple(sorted(cell for cell, occurrences in claims.items() if occurrences > 1))
        covers = set(cover_candidates)
        empty_cells = _find_empty_cells(normalized, self._empty_tile, covers | set(claims))
        inferred_items = (
            _find_partial_placements(normalized, self._sub_templates, covers, set(claims) | set(empty_cells))
            if covers else ()
        )
        items.sort(key=lambda item: (item.row, item.col, item.item_type, item.rotation))
        return StructuredBoard(board, tuple(items), cover_candidates, conflicts, empty_cells, inferred_items)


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


def _load_sub_templates(templates: tuple[_Template, ...], empty_tile: np.ndarray | None):
    bg = tuple(int(v) for v in np.median(empty_tile, axis=(0, 1))) if empty_tile is not None else (65, 42, 31)
    size = _CELL - 2 * _SUB_MARGIN
    for template in templates:
        ox, oy = template.offset
        tx = template.width * _CELL // 2 + ox
        ty = template.height * _CELL // 2 + oy
        canvas = np.full((template.height * _CELL, template.width * _CELL, 3), bg, dtype=np.uint8)
        th, tw = template.pixels.shape[:2]
        y0, x0 = max(0, ty), max(0, tx)
        y1, x1 = min(canvas.shape[0], ty + th), min(canvas.shape[1], tx + tw)
        sy0, sx0 = y0 - ty, x0 - tx
        sy1, sx1 = sy0 + (y1 - y0), sx0 + (x1 - x0)
        if y1 > y0 and x1 > x0:
            fg = template.mask[sy0:sy1, sx0:sx1] > 0
            canvas[y0:y1, x0:x1][fg] = template.pixels[sy0:sy1, sx0:sx1][fg]
        for dy, dx in template.cells:
            cy, cx = dy * _CELL + _SUB_MARGIN, dx * _CELL + _SUB_MARGIN
            yield _SubTemplate(template, dy, dx, canvas[cy:cy + size, cx:cx + size].copy())


def _find_partial_placements(
    normalized: np.ndarray,
    sub_templates: tuple[_SubTemplate, ...],
    covers: set[tuple[int, int]],
    known_occupied: set[tuple[int, int]],
) -> tuple[ItemPlacement, ...]:
    if not sub_templates:
        return ()
    sub_lookup = {
        (sub.template.item_type, sub.template.rotation, sub.dy, sub.dx): sub.pixels
        for sub in sub_templates
    }
    patch_cache: dict[tuple[int, int], np.ndarray] = {}
    err_cache: dict[tuple[int, int, str, int, int, int], float] = {}

    def _cell_error(cr: int, cc: int, item_type: str, rotation: int, dy: int, dx: int) -> float:
        ckey = (cr, cc, item_type, rotation, dy, dx)
        cached = err_cache.get(ckey)
        if cached is not None:
            return cached
        patch = patch_cache.get((cr, cc))
        if patch is None:
            patch = normalized[cr * _CELL:(cr + 1) * _CELL, cc * _CELL:(cc + 1) * _CELL]
            patch_cache[(cr, cc)] = patch
        scores = cv2.matchTemplate(patch, sub_lookup[(item_type, rotation, dy, dx)], cv2.TM_SQDIFF_NORMED)
        val = max(0.0, float(scores.min()))
        err_cache[ckey] = val
        return val

    inferred: dict[tuple[str, int, int, int], ItemPlacement] = {}
    checked: set[tuple[str, int, int, int]] = set()
    max_single = _SUB_MAX_ERROR * 1.5
    for row in range(ROWS):
        for col in range(COLS):
            if (row, col) in covers or (row, col) in known_occupied:
                continue
            for sub in sub_templates:
                origin_r = row - sub.dy
                origin_c = col - sub.dx
                key = (sub.template.item_type, origin_r, origin_c, sub.template.rotation)
                if key in checked:
                    continue
                cells = tuple((origin_r + dy, origin_c + dx) for dy, dx in sub.template.cells)
                if not all(0 <= cr < ROWS and 0 <= cc < COLS for cr, cc in cells):
                    continue
                if not any(cell in covers for cell in cells):
                    continue
                if any(cell in known_occupied for cell in cells):
                    continue
                checked.add(key)
                # Fast-reject on the triggering cell before scoring remaining uncovered cells.
                first_err = _cell_error(row, col, sub.template.item_type, sub.template.rotation, sub.dy, sub.dx)
                if first_err > max_single:
                    continue
                errs = []
                rejected = False
                for dy, dx in sub.template.cells:
                    cr, cc = origin_r + dy, origin_c + dx
                    if (cr, cc) in covers:
                        continue
                    err = _cell_error(cr, cc, sub.template.item_type, sub.template.rotation, dy, dx)
                    if err > max_single:
                        rejected = True
                        break
                    errs.append(err)
                if rejected or not errs:
                    continue
                mean_err = float(np.mean(errs))
                if mean_err <= _SUB_MAX_ERROR:
                    inferred[key] = ItemPlacement(
                        sub.template.item_type, origin_r, origin_c, sub.template.rotation, cells, round(mean_err, 5)
                    )
    return tuple(sorted(inferred.values(), key=lambda item: (item.row, item.col, item.item_type, item.rotation)))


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

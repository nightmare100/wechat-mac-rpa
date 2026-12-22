"""Locate the screenshot board and extract visible crown evidence for review."""
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

from .grid import COLS, DEFAULT_COVER_DIR, ROWS, Board, cells_matching_cover, load_cover_templates
from .models import IMAGE_SUFFIXES, CoverTemplateError, TreasureMapError

_NORMALIZED_WIDTH = 540
_EXPECTED_PITCH = 49.0
_TEMPLATE_SIZES = (39, 44, 48, 52)
_MAX_TEMPLATE_ERROR = 0.05
_MAX_CENTER_ERROR = 5.0
_WOOD_COVER = Path(__file__).with_name("assets") / "cover_wood.png"


@dataclass(frozen=True)
class CrownObservation:
    row: int
    col: int
    template_error: float


@dataclass(frozen=True)
class BoardObservation:
    board: Board
    crowns: tuple[CrownObservation, ...]
    cover_candidates: tuple[tuple[int, int], ...]


@dataclass(frozen=True)
class _CrownLocation:
    x: float
    y: float
    error: float


class BoardRecognizer:
    def __init__(self, cover_dir: Path = DEFAULT_COVER_DIR):
        try:
            with Image.open(cover_dir / "prize.png") as source:
                template = np.asarray(source.convert("RGBA"))
        except (OSError, ValueError) as exc:
            raise CoverTemplateError("无法读取皇冠模板 prize.png") from exc
        self._templates = []
        for size in _TEMPLATE_SIZES:
            tile = cv2.resize(template, (size, size), interpolation=cv2.INTER_AREA)
            mask = (tile[..., 3] >= 235).astype(np.uint8)
            if not mask.any() or np.all(mask):
                raise CoverTemplateError("皇冠模板需要透明背景及可见的皇冠图案")
            self._templates.append((tile[..., :3].copy(), mask))
        self._cover_templates = load_cover_templates(cover_dir, (_WOOD_COVER,))
        # Global landmark templates are separate from the per-cell cover check.
        self._cover_landmarks = []
        cover_paths = list(cover_dir.iterdir()) if cover_dir.is_dir() else []
        for path in [_WOOD_COVER, *cover_paths]:
            if path.name == "prize.png" or not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            with Image.open(path) as image:
                cover = np.asarray(image.convert("RGB"))
            for size in (46, 49, 51):
                tile = cv2.resize(cover, (size, size), interpolation=cv2.INTER_AREA)
                mask = np.zeros((size, size), dtype=np.uint8)
                mask[3:-3, 3:-3] = 1
                self._cover_landmarks.append((tile, mask))

    def recognize(self, image: np.ndarray) -> BoardObservation:
        height, width = image.shape[:2]
        normalized_height = round(height * _NORMALIZED_WIDTH / width)
        if not 1000 <= normalized_height <= 1350:
            raise TreasureMapError("截图比例不在已校验的棋盘范围内")
        normalized = cv2.resize(image, (_NORMALIZED_WIDTH, normalized_height), interpolation=cv2.INTER_AREA)
        locations = self._template_locations(normalized, self._templates, _MAX_TEMPLATE_ERROR)
        try:
            x0, y0, pitch_x, pitch_y = _lattice(locations, normalized_height)
        except TreasureMapError:
            covers = self._template_locations(normalized, self._cover_landmarks, 0.012)
            if len(covers) < 6:
                raise
            x0, y0, pitch_x, pitch_y = _lattice(covers, normalized_height)
        x_scale, y_scale = width / _NORMALIZED_WIDTH, height / normalized_height
        left = round((x0 - pitch_x / 2) * x_scale)
        top = round((y0 - pitch_y / 2) * y_scale)
        right = round((x0 + (COLS - 0.5) * pitch_x) * x_scale)
        bottom = round((y0 + (ROWS - 0.5) * pitch_y) * y_scale)
        if not (0 <= left < right <= width and 0 <= top < bottom <= height):
            raise TreasureMapError("推断的藏宝图棋盘超出图片范围")
        board = Board(left, top, right - left, bottom - top)
        crowns = []
        for candidate in locations:
            col = round((candidate.x - x0) / pitch_x)
            row = round((candidate.y - y0) / pitch_y)
            if (
                0 <= col < COLS and 0 <= row < ROWS
                and abs(candidate.x - x0 - col * pitch_x) <= _MAX_CENTER_ERROR
                and abs(candidate.y - y0 - row * pitch_y) <= _MAX_CENTER_ERROR
            ):
                crowns.append(CrownObservation(row, col, round(candidate.error, 5)))
        cover_candidates = tuple(sorted(cells_matching_cover(image, board, self._cover_templates)))
        covered = set(cover_candidates)
        visible = tuple(sorted(
            (crown for crown in crowns if (crown.row, crown.col) not in covered),
            key=lambda crown: (crown.row, crown.col),
        ))
        return BoardObservation(board, visible, cover_candidates)

    def _template_locations(self, image: np.ndarray, templates, threshold: float) -> list[_CrownLocation]:
        top, bottom = round(image.shape[0] * 0.24), round(image.shape[0] * 0.86)
        search = image[top:bottom]
        candidates = []
        neighborhood = np.ones((7, 7), dtype=np.uint8)
        for template, mask in templates:
            size = template.shape[0]
            scores = cv2.matchTemplate(search, template, cv2.TM_SQDIFF_NORMED, mask=mask)
            ys, xs = np.nonzero((scores <= threshold) & (scores == cv2.erode(scores, neighborhood)))
            candidates.extend(
                _CrownLocation(float(x + size / 2), float(y + size / 2 + top), float(scores[y, x]))
                for y, x in zip(ys, xs)
            )
        locations = []
        for hit in sorted(candidates, key=lambda candidate: candidate.error):
            if all((hit.x - kept.x) ** 2 + (hit.y - kept.y) ** 2 > 18 ** 2 for kept in locations):
                locations.append(hit)
        return locations


def _lattice(locations: list[_CrownLocation], normalized_height: int) -> tuple[float, float, float, float]:
    # Screenshot families in the supplied library keep square cells at almost
    # the same scale. The vertical anchor shifts with the viewport height.
    first_x = (_NORMALIZED_WIDTH - (COLS - 1) * _EXPECTED_PITCH) / 2
    first_y = 0.40 * normalized_height - 122
    points = np.array([(candidate.x, candidate.y) for candidate in locations], dtype=float).reshape(-1, 2)
    first = np.array([first_x, first_y])
    dimensions = np.array([COLS, ROWS])
    # Exclude HUD decorations before inferring either lattice phase.
    near_board = np.all(
        (points >= first - 24) & (points <= first + (dimensions - 1) * _EXPECTED_PITCH + 24),
        axis=1,
    )
    points = points[near_board]
    x0, pitch_x, columns, valid_x = _fit_axis(points[:, 0], first_x, COLS)
    y0, pitch_y, rows, valid_y = _fit_axis(points[:, 1], first_y, ROWS)
    valid = valid_x & valid_y
    if (
        len(set(columns[valid])) < 3
        or len(set(rows[valid])) < 3
        or abs(pitch_x - pitch_y) > 1.5
    ):
        raise TreasureMapError("皇冠位置不足以确认棋盘网格")
    return x0, y0, pitch_x, pitch_y


def _fit_axis(points: np.ndarray, anchor: float, size: int) -> tuple[float, float, np.ndarray, np.ndarray]:
    if len(points) < 3:
        raise TreasureMapError("皇冠位置不足以确认棋盘网格")
    # Competing phases can differ by an entire row. Prefer the phase nearest
    # the measured viewport anchor when the same detections support both.
    best = None
    for pivot in points:
        for pitch in (47.5, 48.0, 48.5, 49.0, 49.5, 50.0):
            first = pivot - round((pivot - anchor) / pitch) * pitch
            indexes = np.rint((points - first) / pitch).astype(int)
            errors = np.abs(points - first - pitch * indexes)
            valid = (indexes >= 0) & (indexes < size) & (errors <= _MAX_CENTER_ERROR)
            if len(np.unique(indexes[valid])) < 3:
                continue
            score = (int(valid.sum()), -float(errors[valid].sum()), -abs(first - anchor))
            if best is None or score > best[0]:
                best = (score, indexes, valid)
    if best is None:
        raise TreasureMapError("无法将皇冠位置对齐到棋盘网格")
    _, indexes, valid = best
    pitch, first = np.polyfit(indexes[valid], points[valid], 1)
    indexes = np.rint((points - first) / pitch).astype(int)
    valid = (indexes >= 0) & (indexes < size) & (np.abs(points - first - pitch * indexes) <= _MAX_CENTER_ERROR)
    return float(first), float(pitch), indexes, valid

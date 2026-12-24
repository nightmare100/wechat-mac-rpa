"""Build and load the new-version layout catalog."""
import hashlib
import json
import os
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

import numpy as np

from .grid import COLS, ROWS, file_sha256, read_rgb
from .models import IMAGE_SUFFIXES, TreasureMapError
from .prediction import CELL_COUNT, ITEM_CODES, Layout, PredictionIndex
from .structure import LayoutRecognizer

GAME_VERSION = "new_version"
DEFAULT_SOURCE = Path(__file__).resolve().parents[3] / "images" / GAME_VERSION
DEFAULT_MODEL = Path(__file__).resolve().parents[2] / "data" / "treasure_map" / "new_version_model.json"
_SCHEMA = 1


def _digest(value) -> str:
    return hashlib.sha256(json.dumps(value, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def _recognized(path: Path, recognizer: LayoutRecognizer) -> dict:
    result = {"source": path.name}
    try:
        result["source_hash"] = file_sha256(path)
        board = recognizer.recognize(read_rgb(path))
        items = board.resolved_items if board.complete else board.items
        return {
            **result, "complete": board.complete,
            "items": [asdict(item) for item in items],
            "cells": board.matrix(complete=board.complete),
            "cover_candidates": board.cover_candidates, "conflicts": board.conflicts,
        }
    except TreasureMapError as exc:
        return {**result, "error": str(exc).split("：")[0]}


def _review_cells(items: list[dict]) -> tuple[int, ...]:
    board = [ITEM_CODES["empty"]] * CELL_COUNT
    for item in items:
        if not isinstance(item, dict) or not {"item_type", "row", "col", "rotation", "occupied_cells"} <= item.keys():
            raise TreasureMapError("复核物品缺少类别、坐标、旋转或占格")
        kind = item["item_type"]
        if not isinstance(kind, str) or kind not in ITEM_CODES or kind == "empty":
            raise TreasureMapError("复核记录包含无效物品")
        positions = item["occupied_cells"]
        if not isinstance(positions, list) or not positions or item["rotation"] not in (0, 90, 180, 270):
            raise TreasureMapError("复核记录包含空占格或无效旋转")
        if type(item["row"]) is not int or type(item["col"]) is not int or not (
            0 <= item["row"] < ROWS and 0 <= item["col"] < COLS
        ):
            raise TreasureMapError("复核物品位置超出棋盘")
        for position in positions:
            if not isinstance(position, (tuple, list)) or len(position) != 2:
                raise TreasureMapError("复核格子须提供行、列坐标")
            row, col = position
            if type(row) is not int or type(col) is not int or not (0 <= row < ROWS and 0 <= col < COLS):
                raise TreasureMapError("复核记录中的格子超出棋盘")
            cell = row * COLS + col
            if board[cell] != ITEM_CODES["empty"]:
                raise TreasureMapError("复核记录中有重叠占格")
            board[cell] = ITEM_CODES[kind]
    return tuple(board)


def _layout_key(items: list[dict]) -> str:
    placements = sorted(
        (item["item_type"], item["rotation"], tuple(sorted(tuple(cell) for cell in item["occupied_cells"])))
        for item in items
    )
    return _digest(placements)


def build_catalog(
    source: Path = DEFAULT_SOURCE, output: Path = DEFAULT_MODEL, *,
    review: Path | None = None, workers: int = 4,
) -> dict:
    files = sorted(path for path in source.iterdir() if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES)
    if not files:
        raise TreasureMapError("新版图库中没有可识别的图片")
    try:
        reviews = json.loads(review.read_text(encoding="utf-8")) if review else {}
    except (ValueError, OSError) as exc:
        raise TreasureMapError("无法读取复核文件") from exc
    if not isinstance(reviews, dict):
        raise TreasureMapError("复核文件须以原图哈希为键")
    recognizer = LayoutRecognizer()
    samples, layouts, seen = [], {}, set()
    with ThreadPoolExecutor(max_workers=workers) as executor:
        for result in executor.map(lambda path: _recognized(path, recognizer), files):
            samples.append(result)
            if "source_hash" not in result:
                result["status"] = "recognition_failed"
                continue
            source_hash = result["source_hash"]
            if source_hash in seen:
                result["status"] = "duplicate_source"
                continue
            seen.add(source_hash)
            correction = reviews.get(source_hash)
            if correction is False:
                result["status"] = "rejected"
                continue
            if isinstance(correction, list):
                result["cells"] = _review_cells(correction)
                result["items"] = correction
                result["status"] = "reviewed_complete"
            elif correction is not None:
                raise TreasureMapError("复核值须为 false 或完整物品清单")
            elif "error" in result:
                result["status"] = "recognition_failed"
                continue
            elif result["complete"]:
                result["status"] = "inventory_checked"
            else:
                result["status"] = "review_required"
                continue
            signature = _layout_key(result["items"])
            result["layout_hash"] = signature
            placements = [
                {key: item[key] for key in ("item_type", "row", "col", "rotation", "occupied_cells")}
                for item in result["items"]
            ]
            layout = layouts.setdefault(signature, {
                "layout_hash": signature, "cells": result["cells"], "items": placements, "sources": [],
            })
            layout["sources"].append(result["source"])
    if not layouts:
        raise TreasureMapError("没有通过完整性筛选的新版布局")

    identity = _digest(sorted(layouts))[:12]
    catalog = {
        "schema": _SCHEMA, "game_version": GAME_VERSION, "model_version": f"{GAME_VERSION}-{identity}",
        "layouts": list(layouts.values()), "samples": samples,
    }
    catalog["exploration"] = explore_catalog(catalog)
    _write_json(output, catalog)
    return {
        "modelVersion": catalog["model_version"], "sourceImages": len(files),
        "uniqueLayouts": len(layouts), "sampleStatus": dict(Counter(r["status"] for r in samples)),
    }


def _write_json(output: Path, value: dict) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w", dir=output.parent, encoding="utf-8", prefix=f".{output.name}.", delete=False
    ) as handle:
        pending = Path(handle.name)
        try:
            json.dump(value, handle, ensure_ascii=False, separators=(",", ":"))
            handle.flush()
            os.replace(pending, output)
        finally:
            pending.unlink(missing_ok=True)


def load_catalog(path: Path = DEFAULT_MODEL) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TreasureMapError("新版预测图库尚未生成或无法读取，请运行 build-model") from exc
    if not isinstance(data, dict) or data.get("schema") != _SCHEMA or data.get("game_version") != GAME_VERSION:
        raise TreasureMapError("新版预测图库版本不兼容，请重新运行 build-model")
    return data


def layout_from_record(record: dict) -> Layout:
    return Layout(record["layout_hash"], tuple(record["cells"]))


def explore_catalog(catalog: dict) -> dict:
    layouts = catalog["layouts"]
    if not layouts:
        raise TreasureMapError("新版图库没有可统计的完整布局")
    maps = np.array([record["cells"] for record in layouts], dtype=np.int8).reshape(-1, ROWS, COLS)
    signatures = {matrix.tobytes() for matrix in maps}
    crowns = maps == ITEM_CODES["crown"]
    counts = Counter(len(record["sources"]) for record in layouts)
    item_counts = {kind: Counter() for kind in ITEM_CODES if kind != "empty"}
    for record in layouts:
        quantities = Counter(item["item_type"] for item in record["items"])
        for kind, histogram in item_counts.items():
            histogram[quantities[kind]] += 1
    symmetries = {}
    for name, transform in (
        ("horizontal", lambda matrix: matrix[:, ::-1]),
        ("vertical", lambda matrix: matrix[::-1, :]),
        ("rotation180", lambda matrix: matrix[::-1, ::-1]),
    ):
        equivalent = 0
        for matrix in maps:
            original, transformed = matrix.tobytes(), transform(matrix).tobytes()
            if transformed != original and transformed in signatures:
                equivalent += 1
        symmetries[name] = equivalent
    return {
        "layoutOccurrences": dict(sorted(counts.items())),
        "itemCountHistograms": {kind: dict(sorted(histogram.items())) for kind, histogram in item_counts.items()},
        "cellTypeSymmetryMatches": symmetries,
        "crownCountsByCell": crowns.sum(axis=0).tolist(),
        "adjacentCrownPairsPerMap": {
            "horizontal": float((crowns[:, :, :-1] & crowns[:, :, 1:]).sum() / len(layouts)),
            "vertical": float((crowns[:, :-1, :] & crowns[:, 1:, :]).sum() / len(layouts)),
        },
    }


def _estimate_coverage_prior(layouts: list[dict]) -> float:
    unique_layouts = len(layouts)
    if unique_layouts <= 0:
        return 0.05
    f1 = sum(1 for item in layouts if len(item.get("sources") or ()) == 1)
    f2 = sum(1 for item in layouts if len(item.get("sources") or ()) == 2)
    if f2 > 0:
        estimated_pool = max(unique_layouts, round(unique_layouts + (f1 * f1) / (2.0 * f2)))
    else:
        estimated_pool = max(unique_layouts, 1000)
    return min(0.95, max(0.05, unique_layouts / estimated_pool))


def load_index(path: Path = DEFAULT_MODEL) -> PredictionIndex:
    from .constraints import ConstraintSampler
    from .exact_cover import ExactCoverSolver

    data = load_catalog(path)
    return PredictionIndex(
        map(layout_from_record, data["layouts"]),
        model_version=data["model_version"],
        sampler=ConstraintSampler(data["layouts"]),
        exact_cover=ExactCoverSolver(data["layouts"]),
        coverage_prior=_estimate_coverage_prior(data["layouts"]),
    )

import json
from io import BytesIO

import numpy as np
from fastapi.testclient import TestClient
from PIL import Image

from src.treasure_map import server
from src.treasure_map.backtest import _split
from src.treasure_map.constraints import ConstraintSampler
from src.treasure_map.grid import Board
from src.treasure_map.prediction import CELL_COUNT, ITEM_CODES, Layout, ObservedCell, PredictionIndex
from src.treasure_map.structure import ItemPlacement, StructuredBoard


def _record(identity, crowns, names=None, sword_at=None):
    cells = [0] * CELL_COUNT
    placements = []
    for index, code in [(cell, "crown") for cell in crowns] + ([(sword_at, "sword")] if sword_at is not None else []):
        cells[index] = ITEM_CODES[code]
        row, col = divmod(index, 10)
        placements.append({"item_type": code, "row": row, "col": col, "rotation": 0, "occupied_cells": [(row, col)]})
    return {"layout_hash": identity, "cells": cells, "items": placements, "sources": names or [identity + ".png"]}


def _index():
    records = [
        _record(str(number), pair, sword_at=5 if number < 3 else 6)
        for number, pair in enumerate([(0, 1), (0, 1), (0, 2), (3, 4), (3, 4)])
    ]
    return PredictionIndex(
        [Layout(record["layout_hash"], tuple(record["cells"])) for record in records], model_version="test"
    )


def test_prior_conditional_and_sparse_fallback_exclude_revealed():
    index = _index()
    prior = index.predict([])
    assert prior["method"] == "version_prior"
    assert prior["recommendedCells"][0] == {"row": 0, "col": 0}
    assert all(cell["crownProbability"] is None for cell in prior["cells"])

    conditional = index.predict([ObservedCell(0, 0, True, "crown")], remaining_digs=1)
    assert conditional["method"] == "historical_conditional"
    assert conditional["effectiveSampleSize"] == 3
    assert conditional["cells"][0]["recommendScore"] is None
    assert conditional["recommendedCells"] == [{"row": 0, "col": 1}]

    sparse = index.predict([ObservedCell(0, 2, True, "crown")])
    assert sparse["matchedMapCount"] == 1
    assert sparse["method"] == "version_prior"
    assert not index.predict([ObservedCell(0, 0, True, "crown"), ObservedCell(0, 1, True, "crown")])["recommendedCells"]


def test_sampler_preserves_known_empty_crown_and_item_cells():
    record = _record("seed", (1, 2), sword_at=4)
    sampler = ConstraintSampler([record])
    observations = (ObservedCell(1, 0, True, "crown"), ObservedCell(0, 2, True, "empty"),
                    ObservedCell(0, 4, True, "sword"))
    result = sampler.sample(observations, np.full(CELL_COUNT, 2 / CELL_COUNT), limit=60, timeout=0.5)
    assert result is not None and result.samples == 60 and result.distinct >= 8
    assert result.probabilities[10] == 1
    assert result.probabilities[2] == result.probabilities[4] == 0
    assert np.isclose(result.probabilities.sum(), 2)


def test_split_keeps_duplicate_crown_patterns_and_latest_capture_out_of_training():
    layouts = [_record(str(cell), (cell, 0)) for cell in range(1, 21)]
    layouts[2]["sources"] = ["2026-12-22_2119_004.png"]
    layouts.append(_record("reencoded", (3, 0)))
    train, validation, test = _split({"layouts": layouts}, 42)
    groups = [set(tuple(row["cells"]) for row in rows) for rows in (train, validation, test)]
    assert not any(groups[a] & groups[b] for a, b in [(0, 1), (0, 2), (1, 2)])
    assert tuple(layouts[2]["cells"]) in groups[2]


def test_api_validates_images_and_uses_board_only_preview(tmp_path, monkeypatch):
    model = tmp_path / "test-model.json"
    data = {"schema": 1, "game_version": "new_version", "model_version": "test", "layouts": [_record("test", (0, 1))]}
    model.write_text(json.dumps(data))
    board = StructuredBoard(
        Board(10, 20, 100, 120),
        (ItemPlacement("crown", 0, 0, 0, ((0, 0),), 0.01),),
        ((1, 2), (3, 4)), (),
    )
    monkeypatch.setattr(server, "_recognizer", lambda: type("Recognizer", (), {"recognize": lambda self, image: board})())
    stream = BytesIO()
    Image.new("RGB", (128, 160), "brown").save(stream, format="PNG")
    client = TestClient(server.create_app(model))
    assert client.get("/").status_code == 200
    result = client.post("/v1/treasure/predict", files={"image": ("map.png", stream.getvalue(), "image/png")})
    assert result.status_code == 200
    prediction = result.json()
    assert prediction["boardImage"].startswith("data:image/webp;base64,")
    assert prediction["recommendedCells"] == [{"row": 1, "col": 2}, {"row": 3, "col": 4}]
    assert len(prediction["observations"]) == 118
    error = client.post("/v1/treasure/predict", files={"image": ("invalid.png", b"invalid", "image/png")})
    assert error.json()["detail"]["code"] == "INVALID_IMAGE"
    bad = client.post("/v1/treasure/predict/observations", json={"observations": [
        {"row": 0, "col": 0, "revealed": False, "itemType": "crown"},
    ]})
    assert bad.json()["detail"]["code"] == "INCONSISTENT_OBSERVATION"

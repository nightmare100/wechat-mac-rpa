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


def test_revealed_unknown_cells_supply_negative_crown_evidence_and_preserve_conflicts():
    board = StructuredBoard(
        Board(0, 0, 100, 120),
        (ItemPlacement("crown", 0, 0, 0, ((0, 0),), 0.01),),
        ((0, 2),),
        ((0, 3),),
    )
    by_coord = {(cell.row, cell.col): cell for cell in board.observations()}
    assert by_coord[(0, 0)].confidence == 0.95
    assert by_coord[(0, 1)].item_type is None and by_coord[(0, 1)].confidence == 0.80
    assert by_coord[(0, 3)].item_type is None and by_coord[(0, 3)].confidence == 0.0

    index = _index()
    # Cell (0, 0) has crowns in records 0, 1, 2 and no crown in records 3, 4.
    # Marking (0, 0) as revealed unknown (not a crown) should shift weight away from records 0..2.
    result = index.predict([ObservedCell(0, 0, True, None, 0.80)])
    assert result["matchedMapCount"] == 5
    assert result["recommendedCells"][0] in ({"row": 0, "col": 3}, {"row": 0, "col": 4})


def test_sampler_uses_recognized_item_confidence_and_skips_infeasible_seeds():
    # Two seeds: first has only 1 free cell left once (0, 1) is forbidden, second has plenty.
    crowded = _record("crowded", (0, 1), sword_at=4)
    for cell in range(2, CELL_COUNT):
        if cell != 4:
            crowded["cells"][cell] = ITEM_CODES["sword"]
    spacious = _record("spacious", (0, 1), sword_at=4)
    sampler = ConstraintSampler([crowded, spacious])
    observations = (
        ObservedCell(0, 4, True, "sword", 0.80),
        ObservedCell(0, 0, True, None, 0.80),
        ObservedCell(0, 1, True, None, 0.80),
    )
    result = sampler.sample(observations, np.full(CELL_COUNT, 2 / CELL_COUNT), limit=40, timeout=0.5)
    assert result is not None and result.samples == 40
    assert result.probabilities[0] == 0 and result.probabilities[1] == 0 and result.probabilities[4] == 0


def test_zero_remaining_digs_skips_ig_and_rollout_and_constraints_bypass_cache():
    index = _index()
    one_dig, probs_one = index.estimate(
        [ObservedCell(0, 0, True, "crown")], remaining_digs=1, information_weight=0.5, rollout=True
    )
    zero_dig, probs_zero = index.estimate(
        [ObservedCell(0, 0, True, "crown")], remaining_digs=0, information_weight=0.5, rollout=True
    )
    assert zero_dig["recommendedCells"] == []
    assert np.allclose(probs_one, probs_zero)
    for cell_one, cell_zero in zip(one_dig["cells"], zero_dig["cells"]):
        assert cell_one["recommendScore"] == cell_zero["recommendScore"]

    calls = 0

    class FakeIndex:
        def predict(
            self, observations, remaining_digs, *, use_constraints=False, rollout=False, constraint_timeout=0.060
        ):
            nonlocal calls
            calls += 1
            return {"calls": calls, "use_constraints": use_constraints, "rollout": rollout}

    fake = FakeIndex()
    assert server._predict(fake, (), None, use_constraints=True, rollout=True)["calls"] == 1
    assert server._predict(fake, (), None, use_constraints=True, rollout=True)["calls"] == 2
    assert server._predict(fake, (), None, use_constraints=False, rollout=True)["calls"] == 3
    assert server._predict(fake, (), None, use_constraints=False, rollout=True)["calls"] == 3


def test_structured_board_emits_confirmed_empty_cells_with_high_confidence():
    board = StructuredBoard(
        Board(0, 0, 100, 120),
        (ItemPlacement("crown", 0, 0, 0, ((0, 0),), 0.01),),
        ((0, 3),),
        (),
        empty_cells=((0, 1),),
    )
    by_coord = {(cell.row, cell.col): cell for cell in board.observations()}
    assert by_coord[(0, 0)].item_type == "crown" and by_coord[(0, 0)].confidence == 0.95
    assert by_coord[(0, 1)].item_type == "empty" and by_coord[(0, 1)].confidence == 0.90
    assert by_coord[(0, 2)].item_type is None and by_coord[(0, 2)].confidence == 0.80
    assert (0, 3) not in by_coord


def test_inferred_partial_items_exclude_covered_extension_cells_from_recommendations():
    # Cell (8, 6) is a revealed bottom-right corner of a 2x3 chest covering (7..8, 4..6),
    # including covered cell (8, 5).
    chest_cells = ((7, 4), (7, 5), (7, 6), (8, 4), (8, 5), (8, 6))
    board = StructuredBoard(
        Board(0, 0, 100, 120),
        (),
        ((7, 4), (7, 5), (7, 6), (8, 4), (8, 5), (0, 0)),
        (),
        inferred_items=(ItemPlacement("chest", 7, 4, 0, chest_cells, 0.02),),
    )
    by_coord = {(cell.row, cell.col): cell for cell in board.observations()}
    assert by_coord[(8, 5)].revealed is True
    assert by_coord[(8, 5)].item_type == "chest"
    assert (0, 0) not in by_coord

    index = _index()
    prediction = index.predict(board.observations())
    recommended = {(item["row"], item["col"]) for item in prediction["recommendedCells"]}
    assert not (recommended & set(chest_cells))


def test_key_profile_uses_four_cell_l_shape_across_all_rotations():
    from src.treasure_map.structure import _PROFILES, _load_templates

    key_profile = next(profile for profile in _PROFILES if profile[0] == "key")
    assert key_profile[1] == (-71, -43)
    assert key_profile[2] == ((1, 1, 1), (1, 0, 0))
    assert key_profile[4] == (0, 1, 2, 3)

    key_templates = {t.rotation: t for t in _load_templates() if t.item_type == "key"}
    assert set(key_templates) == {0, 90, 180, 270}
    assert key_templates[0].cells == ((0, 0), (0, 1), (0, 2), (1, 0))
    assert key_templates[90].cells == ((0, 0), (0, 1), (1, 1), (2, 1))
    assert key_templates[180].cells == ((0, 2), (1, 0), (1, 1), (1, 2))
    assert key_templates[270].cells == ((0, 0), (1, 0), (2, 0), (2, 1))


def test_logically_complete_board_resolves_covered_items_and_forced_empty_cells():
    # 8 crowns + 8 swords + 9 medium (keys) + 8 full chests + 1 partially covered chest
    # leaves one extra covered cell (11, 9) which must be empty.
    items = [
        *(ItemPlacement("crown", 0, c, 0, ((0, c),), 0.01) for c in range(8)),
        *(ItemPlacement("sword", 1, c, 0, ((1, c),), 0.01) for c in range(8)),
        *(ItemPlacement("key", 2, c, 0, ((2, c),), 0.01) for c in range(9)),
        *(ItemPlacement("chest", 3, c, 0, ((3, c),), 0.01) for c in range(8)),
    ]
    partial_chest = ItemPlacement(
        "chest", 6, 7, 0, ((6, 7), (6, 8), (6, 9), (7, 7), (7, 8), (7, 9)), 0.02
    )
    board = StructuredBoard(
        Board(0, 0, 100, 120),
        tuple(items),
        cover_candidates=((6, 7), (6, 9), (11, 9)),
        conflicts=(),
        inferred_items=(partial_chest,),
    )
    assert board.complete is True
    assert len(board.resolved_items) == 34
    matrix = board.matrix(complete=True)
    assert matrix[6 * 10 + 7] == ITEM_CODES["chest"]
    assert matrix[6 * 10 + 9] == ITEM_CODES["chest"]
    assert matrix[11 * 10 + 9] == ITEM_CODES["empty"]

    # Missing a crown makes the same covered board incomplete.
    incomplete = StructuredBoard(
        Board(0, 0, 100, 120),
        tuple(items[1:]),
        cover_candidates=((6, 7), (6, 9), (11, 9)),
        conflicts=(),
        inferred_items=(partial_chest,),
    )
    assert incomplete.complete is False

    # A much weaker overlapping false-positive partial match is discarded cleanly.
    weak_false = ItemPlacement(
        "bow", 6, 7, 0, ((6, 7), (6, 8), (6, 9), (7, 8), (7, 9), (8, 9)), 0.045
    )
    with_weak = StructuredBoard(
        Board(0, 0, 100, 120),
        tuple(items),
        cover_candidates=((6, 7), (6, 9), (11, 9)),
        conflicts=(),
        inferred_items=(partial_chest, weak_false),
    )
    assert with_weak.complete is True
    assert len(with_weak.resolved_items) == 34

    # A comparable-error overlapping partial match remains ambiguous and is rejected.
    ambiguous = ItemPlacement(
        "bow", 6, 7, 0, ((6, 7), (6, 8), (6, 9), (7, 8), (7, 9), (8, 9)), 0.030
    )
    with_ambiguous = StructuredBoard(
        Board(0, 0, 100, 120),
        tuple(items),
        cover_candidates=((6, 7), (6, 9), (11, 9)),
        conflicts=(),
        inferred_items=(partial_chest, ambiguous),
    )
    assert with_ambiguous.complete is False

    # observations() keeps the lower-error inferred item when two same-type partial matches overlap.
    strong_bow = ItemPlacement("bow", 9, 3, 180, ((9, 3), (9, 4), (10, 4)), 0.009)
    weak_bow = ItemPlacement("bow", 9, 4, 0, ((9, 4), (9, 5), (10, 5)), 0.035)
    overlap_board = StructuredBoard(
        Board(0, 0, 100, 120),
        (),
        ((9, 3), (9, 5), (10, 5)),
        (),
        inferred_items=(weak_bow, strong_bow),
    )
    by_coord = {(cell.row, cell.col): cell for cell in overlap_board.observations()}
    assert by_coord[(9, 3)].item_type == "bow"
    assert (9, 5) not in by_coord and (10, 5) not in by_coord


def test_exact_cover_solver_enforces_observations_completed_items_and_repulsion():
    from src.treasure_map.exact_cover import ExactCoverSolver

    # Build synthetic layout with 1x2 horizontal/vertical swords and 2 crowns.
    def make_layout(identity, crowns, swords):
        cells = [0] * CELL_COUNT
        items = []
        for r, c in crowns:
            cells[r * 10 + c] = ITEM_CODES["crown"]
            items.append({"item_type": "crown", "row": r, "col": c, "rotation": 0, "occupied_cells": [(r, c)]})
        for occ in swords:
            for r, c in occ:
                cells[r * 10 + c] = ITEM_CODES["sword"]
            items.append({
                "item_type": "sword", "row": occ[0][0], "col": occ[0][1],
                "rotation": 0 if occ[0][0] == occ[1][0] else 270, "occupied_cells": list(occ),
            })
        return {"layout_hash": identity, "cells": cells, "items": items, "sources": [f"{identity}.png"]}

    records = [
        make_layout("a", [(2, 2), (5, 5)], [((0, 0), (0, 1)), ((0, 2), (1, 2))]),
        make_layout("b", [(2, 7), (5, 4)], [((0, 8), (0, 9)), ((0, 7), (1, 7))]),
    ]
    solver = ExactCoverSolver(records)
    assert solver.ready is True

    # Completed horizontal sword at (0, 0)-(0, 1) and revealed crown at (2, 2).
    obs = (
        ObservedCell(0, 0, True, "sword", 0.9),
        ObservedCell(0, 1, True, "sword", 0.9),
        ObservedCell(2, 2, True, "crown", 0.95),
        ObservedCell(3, 3, True, "empty", 0.9),
    )
    probs = solver.solve(obs)
    assert probs is not None
    assert probs.shape == (CELL_COUNT,)
    assert np.isclose(probs[0], 0.0) and np.isclose(probs[1], 0.0)
    assert np.isclose(probs[22], 1.0)
    assert np.isclose(probs[33], 0.0)

    index = PredictionIndex(
        [Layout(r["layout_hash"], tuple(r["cells"])) for r in records],
        model_version="test-ipf",
        exact_cover=solver,
    )
    pred = index.predict(obs, remaining_digs=3, use_exact_cover=True)
    assert pred["method"] == "exact_cover_ipf"
    assert pred["confidence"] == "medium"
    assert len(pred["recommendedCells"]) == 3
    rec_coords = {(c["row"], c["col"]) for c in pred["recommendedCells"]}
    assert not (rec_coords & {(0, 0), (0, 1), (2, 2), (3, 3)})

    # Web server prediction helper uses template-first matching + exact_cover_ipf fallback when ready.
    web_pred = server._predict(index, obs, 3, use_constraints=False)
    assert web_pred["method"] in ("template_match", "template_blend")
    assert web_pred["recommendedCells"][0] == {"row": 5, "col": 5}

    unseen_obs = (
        ObservedCell(0, 0, True, "empty", 0.95),
        ObservedCell(0, 8, True, "empty", 0.95),
    )
    fallback_pred = server._predict(index, unseen_obs, 3, use_constraints=False)
    assert fallback_pred["method"] == "exact_cover_ipf"
    assert fallback_pred["templatePosterior"] == 0.0


def test_template_match_prioritizes_catalog_and_falls_back_to_exact_cover_ipf():
    from src.bot.treasure_flow import _format_prediction_reply
    from src.treasure_map.exact_cover import ExactCoverSolver

    def make_layout(identity, crowns, swords):
        cells = [0] * CELL_COUNT
        items = []
        for r, c in crowns:
            cells[r * 10 + c] = ITEM_CODES["crown"]
            items.append({"item_type": "crown", "row": r, "col": c, "rotation": 0, "occupied_cells": [(r, c)]})
        for occ in swords:
            for r, c in occ:
                cells[r * 10 + c] = ITEM_CODES["sword"]
            items.append({
                "item_type": "sword", "row": occ[0][0], "col": occ[0][1],
                "rotation": 0 if occ[0][0] == occ[1][0] else 270, "occupied_cells": list(occ),
            })
        return {"layout_hash": identity, "cells": cells, "items": items, "sources": [f"{identity}.png"]}

    records = [
        make_layout("m1", [(2, 2), (7, 8)], [((0, 0), (0, 1)), ((4, 4), (4, 5))]),
        make_layout("m2", [(1, 8), (9, 1)], [((0, 8), (0, 9)), ((6, 2), (6, 3))]),
        make_layout("m3", [(3, 5), (8, 3)], [((2, 0), (3, 0)), ((5, 7), (5, 8))]),
    ]
    solver = ExactCoverSolver(records)
    index = PredictionIndex(
        [Layout(r["layout_hash"], tuple(r["cells"])) for r in records],
        model_version="test-hybrid",
        exact_cover=solver,
        coverage_prior=0.55,
    )

    # Empty observations -> exact_cover_ipf prior
    empty_pred = index.predict((), remaining_digs=3, use_exact_cover=True, use_template_match=True)
    assert empty_pred["method"] == "exact_cover_ipf"
    assert empty_pred["templatePosterior"] is None

    # Strong evidence uniquely matching m1 -> template_match recommends remaining crown (7, 8)
    matched_obs = (
        ObservedCell(0, 0, True, "sword", 0.95),
        ObservedCell(0, 1, True, "sword", 0.95),
        ObservedCell(4, 4, True, "sword", 0.95),
        ObservedCell(4, 5, True, "sword", 0.95),
        ObservedCell(2, 2, True, "crown", 0.95),
    )
    matched_pred = index.predict(matched_obs, remaining_digs=3, use_exact_cover=True, use_template_match=True)
    assert matched_pred["method"] == "template_match"
    assert matched_pred["confidence"] == "high"
    assert matched_pred["matchedMapCount"] == 1
    assert matched_pred["templatePosterior"] >= 0.85
    assert matched_pred["recommendedCells"][0] == {"row": 7, "col": 8}

    dummy_board = StructuredBoard(Board(0, 0, 100, 120), (), ((7, 8),), ())
    reply = _format_prediction_reply(dummy_board, matched_pred)
    assert "命中图库模板" in reply
    assert "第8行第9列" in reply

    # Conflicting with all catalog templates -> automatic fallback to exact_cover_ipf
    unseen_obs = (
        ObservedCell(0, 0, True, "empty", 0.95),
        ObservedCell(0, 8, True, "empty", 0.95),
        ObservedCell(2, 0, True, "empty", 0.95),
    )
    unseen_pred = index.predict(unseen_obs, remaining_digs=3, use_exact_cover=True, use_template_match=True)
    assert unseen_pred["method"] == "exact_cover_ipf"
    assert unseen_pred["matchedMapCount"] == 0
    assert unseen_pred["templatePosterior"] == 0.0


def test_template_match_handles_soft_confidence_single_error_tolerance_and_all_crowns():
    from src.treasure_map.exact_cover import ExactCoverSolver

    def make_layout(identity, crowns, swords):
        cells = [0] * CELL_COUNT
        items = []
        for r, c in crowns:
            cells[r * 10 + c] = ITEM_CODES["crown"]
            items.append({"item_type": "crown", "row": r, "col": c, "rotation": 0, "occupied_cells": [(r, c)]})
        for occ in swords:
            for r, c in occ:
                cells[r * 10 + c] = ITEM_CODES["sword"]
            items.append({
                "item_type": "sword", "row": occ[0][0], "col": occ[0][1],
                "rotation": 0 if occ[0][0] == occ[1][0] else 270, "occupied_cells": list(occ),
            })
        return {"layout_hash": identity, "cells": cells, "items": items, "sources": [f"{identity}.png"]}

    m1_crowns = [(2, 2), (7, 8), (8, 1), (9, 4), (10, 7), (11, 2)]
    records = [
        make_layout("m1", m1_crowns, [((0, 0), (0, 1)), ((3, 3), (3, 4)), ((5, 5), (5, 6))]),
        make_layout("m2", [(1, 8), (9, 1), (4, 1), (6, 8), (10, 2), (11, 9)], [((0, 8), (0, 9)), ((6, 2), (6, 3)), ((7, 4), (7, 5))]),
        make_layout("m3", [(3, 5), (8, 3), (1, 1), (4, 8), (9, 9), (11, 5)], [((2, 0), (3, 0)), ((5, 7), (5, 8)), ((8, 6), (8, 7))]),
    ]
    solver = ExactCoverSolver(records)
    index = PredictionIndex(
        [Layout(r["layout_hash"], tuple(r["cells"])) for r in records],
        model_version="test-tolerance",
        exact_cover=solver,
        coverage_prior=0.58,
    )

    # 1) Soft-confidence (0.80) inferred observations only -> matchedMapCount reports effective 1, not all 3.
    soft_obs = (
        ObservedCell(0, 0, True, "sword", 0.80),
        ObservedCell(0, 1, True, "sword", 0.80),
        ObservedCell(3, 3, True, "sword", 0.80),
        ObservedCell(3, 4, True, "sword", 0.80),
    )
    soft_pred = index.predict(soft_obs, use_exact_cover=True, use_template_match=True)
    assert soft_pred["matchedMapCount"] == 1
    assert soft_pred["method"] in ("template_match", "template_blend")

    # 2) Single misrecognized cell alongside strong matching evidence still recovers m1.
    noisy_obs = (
        ObservedCell(0, 0, True, "sword", 0.95),
        ObservedCell(0, 1, True, "sword", 0.95),
        ObservedCell(3, 3, True, "sword", 0.95),
        ObservedCell(3, 4, True, "sword", 0.95),
        ObservedCell(5, 5, True, "sword", 0.95),
        ObservedCell(5, 6, True, "sword", 0.95),
        ObservedCell(2, 2, True, "crown", 0.95),
        ObservedCell(11, 9, True, "sword", 0.95),  # 1 spurious misrecognition
    )
    noisy_pred = index.predict(noisy_obs, use_exact_cover=True, use_template_match=True)
    assert noisy_pred["method"] == "template_match"
    assert noisy_pred["matchedMapCount"] == 1
    # 3) All 5 remaining crowns of m1 are returned when remaining_digs is not capped.
    remaining_m1 = {(r, c) for r, c in m1_crowns if (r, c) != (2, 2)}
    recommended_coords = {(c["row"], c["col"]) for c in noisy_pred["recommendedCells"]}
    assert recommended_coords == remaining_m1

    # Respects explicit remaining_digs cap even on template_match.
    capped = index.predict(noisy_obs, remaining_digs=2, use_exact_cover=True, use_template_match=True)
    assert len(capped["recommendedCells"]) == 2


def test_unique_missing_hidden_sword_completes_only_when_unambiguous():
    items = [
        *(ItemPlacement("crown", 0, c, 0, ((0, c),), 0.01) for c in range(8)),
        *(ItemPlacement("sword", 1, c, 0, ((1, c),), 0.01) for c in range(7)),
        *(ItemPlacement("key", 2, c, 0, ((2, c),), 0.01) for c in range(9)),
        *(ItemPlacement("chest", 3, c, 0, ((3, c),), 0.01) for c in range(9)),
    ]
    # Unique adjacent pair (8, 6)-(9, 6) plus isolated cover (6, 2) -> completes cleanly.
    unique_board = StructuredBoard(
        Board(0, 0, 100, 120), tuple(items), cover_candidates=((6, 2), (8, 6), (9, 6)), conflicts=(),
    )
    assert unique_board.complete is True
    assert len(unique_board.resolved_items) == 34

    # Two disjoint adjacent pairs -> ambiguous, must stay incomplete.
    ambiguous_board = StructuredBoard(
        Board(0, 0, 100, 120), tuple(items), cover_candidates=((4, 6), (4, 7), (5, 9), (6, 9)), conflicts=(),
    )
    assert ambiguous_board.complete is False

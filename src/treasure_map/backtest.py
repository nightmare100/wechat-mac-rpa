"""Group-isolated replay of a fixed dig budget on the new-version catalog."""
import re
from collections import Counter, defaultdict
from pathlib import Path
from time import perf_counter

import numpy as np

from .catalog import DEFAULT_SOURCE, _write_json, layout_from_record, load_catalog
from .constraints import ConstraintSampler
from .exact_cover import ExactCoverSolver
from .grid import COLS, CellComparer, board_for, read_rgb
from .models import TreasureMapError
from .prediction import CELL_COUNT, CROWN, ITEM_TYPES, ObservedCell, PredictionIndex


class _SiftBaseline:
    def __init__(self, train: list[dict], source: Path):
        self.source = source
        self.records = sorted(train, key=lambda record: min(record["sources"]))
        self.comparer = CellComparer()
        self.features = {}
        self.agreement = {}

    def _features(self, record: dict):
        identifier = record["layout_hash"]
        if identifier not in self.features:
            image = read_rgb(self.source / min(record["sources"]))
            coordinates = [divmod(cell, COLS) for cell in range(CELL_COUNT)]
            self.features[identifier] = self.comparer.descriptors(image, board_for(image), coordinates)
        return self.features[identifier]

    def scores(self, target: dict, observations: tuple[ObservedCell, ...]) -> np.ndarray | None:
        if not observations:
            return None
        query = self._features(target)
        hits = np.zeros(len(self.records), dtype=int)
        for observed in observations:
            coordinate = (observed.row, observed.col)
            key = target["layout_hash"], coordinate
            if key not in self.agreement:
                single = {coordinate: query[coordinate]}
                self.agreement[key] = np.array([
                    self.comparer.agreement(single, self._features(record)) for record in self.records
                ])
            hits += self.agreement[key]
        winner = int(hits.argmax())
        if hits[winner] * 100 <= 70 * len(observations):
            return None
        return (np.asarray(self.records[winner]["cells"]) == CROWN).astype(float)


def _split(data: dict, seed: int) -> tuple[list[dict], list[dict], list[dict]]:
    groups = defaultdict(list)
    for layout in data["layouts"]:
        crowns = tuple(index for index, cell in enumerate(layout["cells"]) if cell == CROWN)
        groups[crowns].append(layout)
    if len(groups) < 12:
        raise TreasureMapError("至少需要 12 组独立皇冠布局才能运行分组回测")
    # Keep the latest identifiable capture batch together with any earlier
    # occurrences of its crown patterns.
    batches = defaultdict(set)
    for key, layouts in groups.items():
        for source in (source for layout in layouts for source in layout["sources"]):
            stamp = re.match(r"^(\d{4}-\d{2}-\d{2})[_ ](\d{4})", source)
            if stamp:
                batches[stamp.groups()].add(key)
    latest = batches[max(batches)] if batches else set()
    keys = sorted(set(groups) - latest)
    rng = np.random.default_rng(seed)
    shuffled = [keys[i] for i in rng.permutation(len(keys))]
    validation_count = max(2, len(groups) // 5)
    test_count = max(0, len(groups) // 4 - len(latest))
    test = [*sorted(latest), *shuffled[:test_count]]
    validation = shuffled[test_count:test_count + validation_count]
    train = shuffled[test_count + validation_count:]
    if not train or not validation or not test:
        raise TreasureMapError("当前图库无法构造训练、验证和测试分组")
    # One representative per crown group avoids overstating repeated evidence
    # in evaluation even if two full layouts share the same crown positions.
    return (
        [record for key in train for record in groups[key]],
        [groups[key][0] for key in validation],
        [groups[key][0] for key in test],
    )


def _item_reveal(record: dict) -> dict[int, tuple[int, ...]]:
    result = {}
    for placement in record["items"]:
        cells = tuple(row * COLS + col for row, col in placement["occupied_cells"])
        result.update({cell: cells for cell in cells})
    return result


def _observations(board: tuple[int, ...], known: set[int]) -> tuple[ObservedCell, ...]:
    return tuple(
        ObservedCell(cell // COLS, cell % COLS, True, ITEM_TYPES[board[cell]], 1.0)
        for cell in sorted(known)
    )


def _decision(
    strategy: str, index: PredictionIndex, observations: tuple[ObservedCell, ...],
    unknown: np.ndarray, rng, weight: float, remaining_digs: int = 1,
) -> tuple[int, np.ndarray, bool]:
    if strategy == "random":
        scores = np.full(CELL_COUNT, 8 / CELL_COUNT)
        return int(rng.choice(unknown)), scores, False
    if strategy == "prior":
        scores = index.prior
        return int(unknown[np.argmax(scores[unknown])]), scores, False
    if strategy == "template":
        if observations:
            cols = [cell.row * COLS + cell.col for cell in observations]
            types = [ITEM_TYPES.index(cell.item_type) for cell in observations]
            matches = np.mean(index.cells[:, cols] == types, axis=1)
            top = np.flatnonzero(matches == matches.max())
            if matches[top[0]] > 0.70:
                scores = index.crowns[top].mean(axis=0)
                return int(unknown[np.argmax(scores[unknown])]), scores, True
        return int(rng.choice(unknown)), np.full(CELL_COUNT, 8 / CELL_COUNT), False
    prediction, probabilities = index.estimate(
        observations, remaining_digs,
        use_constraints=strategy == "constraints",
        use_exact_cover=strategy in ("exact_cover", "template_hybrid"),
        use_template_match=strategy == "template_hybrid",
        rollout=strategy == "rollout",
        information_weight=weight if strategy == "information_gain" else 0.0,
    )
    recommended = prediction["recommendedCells"]
    choice = recommended[0]["row"] * COLS + recommended[0]["col"] if recommended else unknown[0]
    return int(choice), probabilities, prediction["method"] != "version_prior"


def _replay(
    index: PredictionIndex, records: list[dict], strategy: str, digs: int, seed: int,
    *, reveal_item: bool, information_weight: float = 0.0, legacy: _SiftBaseline | None = None,
) -> list[dict]:
    output = []
    for offset, record in enumerate(records):
        rng = np.random.default_rng(seed + offset)
        board = tuple(record["cells"])
        actual = np.asarray(board) == CROWN
        reveal = _item_reveal(record) if reveal_item else {}
        known, hits, first, coverage, latencies = set(), 0, None, 0, []
        calibration, turns = [], []
        for turn in range(digs):
            unknown = np.array(sorted(set(range(CELL_COUNT)) - known), dtype=int)
            if not len(unknown):
                break
            start = perf_counter()
            observations = _observations(board, known)
            if strategy == "template" and legacy is not None:
                scores = legacy.scores(record, observations)
                matched = scores is not None
                if scores is None:
                    choice, probabilities, _ = _decision("random", index, observations, unknown, rng, 0.0)
                else:
                    probabilities = scores
                    choice = int(unknown[np.argmax(scores[unknown])])
            else:
                choice, probabilities, matched = _decision(
                    strategy, index, observations, unknown, rng, information_weight, digs - turn
                )
            latencies.append(1000 * (perf_counter() - start))
            calibration.extend(zip(probabilities[unknown].tolist(), actual[unknown].tolist()))
            coverage += matched
            turns.append((bool(actual[choice]), matched))
            if actual[choice]:
                hits += 1
                if first is None:
                    first = turn + 1
            known.update(reveal.get(choice, (choice,)))
        output.append({"hits": hits, "first": first, "digs": len(latencies), "coverage": coverage,
                       "latencies": latencies, "calibration": calibration, "turns": turns})
    return output


def _summarize(records: list[dict]) -> dict:
    total = sum(record["digs"] for record in records)
    hits = sum(record["hits"] for record in records)
    first = [record["first"] for record in records if record["first"] is not None]
    latency = np.array([ms for record in records for ms in record["latencies"]])
    samples = np.array([pair for record in records for pair in record["calibration"]])
    probability, actual = samples.T
    buckets = np.minimum((probability * 10).astype(int), 9)
    ece = 0.0
    reliability = []
    for bucket in range(10):
        included = buckets == bucket
        if included.any():
            predicted, observed = float(probability[included].mean()), float(actual[included].mean())
            ece += included.mean() * abs(predicted - observed)
            reliability.append({"samples": int(included.sum()), "predicted": predicted, "observed": observed})
    stages = {}
    for name, early in (("early", True), ("late", False)):
        stage = [
            (hit, matched) for record in records for index, (hit, matched) in enumerate(record["turns"])
            if (index < (record["digs"] + 1) // 2) == early
        ]
        if stage:
            stages[name] = {
                "crownsPer100Digs": 100 * sum(hit for hit, _ in stage) / len(stage),
                "candidateCoverage": sum(matched for _, matched in stage) / len(stage),
            }
    return {
        "crownsPer100Digs": 100 * hits / total, "atLeastOne": len(first) / len(records),
        "firstCrownDigsWhenFound": float(np.mean(first)) if first else None,
        "firstCrownNotFound": len(records) - len(first), "brier": float(np.mean((probability - actual) ** 2)),
        "ece": float(ece), "p50Ms": float(np.percentile(latency, 50)), "p95Ms": float(np.percentile(latency, 95)),
        "candidateCoverage": sum(record["coverage"] for record in records) / total,
        "reliability": reliability, "stages": stages,
    }


def _paired_interval(strategy: list[dict], baseline: list[dict], seed: int) -> list[float]:
    rng = np.random.default_rng(seed)
    values = np.array([[a["hits"], a["digs"], b["hits"], b["digs"]] for a, b in zip(strategy, baseline)])
    samples = values[rng.integers(len(values), size=(4000, len(values)))].sum(axis=1)
    effect = 100 * (samples[:, 0] / samples[:, 1] - samples[:, 2] / samples[:, 3])
    return [float(point) for point in np.percentile(effect, [2.5, 97.5])]


def _calibration_check(validation: list[dict], test: list[dict]) -> dict:
    from sklearn.isotonic import IsotonicRegression

    x, y = np.asarray([pair for record in validation for pair in record["calibration"]]).T
    model = IsotonicRegression(y_min=0, y_max=1, out_of_bounds="clip").fit(x, y)
    differences = []
    for record in test:
        predicted, actual = np.asarray(record["calibration"]).T
        before = np.mean((predicted - actual) ** 2)
        after = np.mean((model.predict(predicted) - actual) ** 2)
        differences.append((before, after))
    raw, calibrated = np.asarray(differences).mean(axis=0)
    return {"uncalibratedBrier": float(raw), "isotonicBrier": float(calibrated), "deployed": False}


def run_backtest(
    path: Path, *, digs: int = 8, seed: int = 20261222, report: Path | None = None,
    source: Path | None = DEFAULT_SOURCE,
) -> dict:
    if not 1 <= digs <= 20 or seed < 0:
        raise TreasureMapError("回测挖掘次数须在 1 到 20 之间，随机种子须非负")
    catalog = load_catalog(path)
    train, validation, test = _split(catalog, seed)
    legacy = _SiftBaseline(train, source) if source and all(
        (source / min(record["sources"])).is_file() for record in [*train, *test]
    ) else None
    index = PredictionIndex(
        map(layout_from_record, train),
        model_version=catalog["model_version"],
        sampler=ConstraintSampler(train),
        exact_cover=ExactCoverSolver(train),
    )
    output = {
        "modelVersion": catalog["model_version"], "trainLayouts": len(train),
        "validationGroups": len(validation), "testGroups": len(test), "budget": digs, "seed": seed,
        "regimes": {},
        "templateBaseline": "legacy SIFT at revealed coordinates" if legacy else "revealed-cell type agreement proxy",
        "inventory": dict(Counter(item["item_type"] for record in train for item in record["items"])),
    }
    for reveal_item in (False, True):
        weights = (0.0, 0.005, 0.015, 0.03)
        chosen = max(weights, key=lambda weight: _summarize(_replay(
            index, validation, "information_gain", digs, seed, reveal_item=reveal_item, information_weight=weight,
        ))["crownsPer100Digs"])
        traces = {
            strategy: _replay(
                index, test, strategy, digs, seed, reveal_item=reveal_item, information_weight=chosen, legacy=legacy
            )
            for strategy in (
                "random", "prior", "template", "conditional", "constraints", "exact_cover", "information_gain", "rollout"
            )
        }
        result = {}
        for strategy, records in traces.items():
            summary = _summarize(records)
            summary["vsRandomCI95"] = _paired_interval(records, traces["random"], seed)
            summary["vsPriorCI95"] = _paired_interval(records, traces["prior"], seed)
            summary["vsTemplateCI95"] = _paired_interval(records, traces["template"], seed)
            result[strategy] = summary
        validation_trace = _replay(index, validation, "conditional", digs, seed, reveal_item=reveal_item)
        output["regimes"]["whole_item" if reveal_item else "one_cell"] = {
            "informationWeight": chosen, "strategies": result,
            "calibration": _calibration_check(validation_trace, traces["conditional"]),
        }
    if report:
        _write_json(report, output)
    return output

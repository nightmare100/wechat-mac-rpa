"""Exact-cover Maximum Entropy IPF solver for new-version treasure boards."""
from __future__ import annotations

from collections import Counter, defaultdict

import numpy as np

from .grid import COLS, ROWS
from .prediction import CELL_COUNT, CROWN, ITEM_CODES, ObservedCell

_EMPTY = ITEM_CODES["empty"]
_SWORD = ITEM_CODES["sword"]
_MEDIUM_CODES = (ITEM_CODES["key"], ITEM_CODES["dice"], ITEM_CODES["anchor"])
_LARGE_CODES = (ITEM_CODES["bow"], ITEM_CODES["chest"])
_MIN_CONFIDENCE = 0.8

_ADJ = np.zeros((CELL_COUNT, CELL_COUNT), dtype=np.float64)
for _r in range(ROWS):
    for _c in range(COLS):
        _u = _r * COLS + _c
        for _dr, _dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
            _nr, _nc = _r + _dr, _c + _dc
            if 0 <= _nr < ROWS and 0 <= _nc < COLS:
                _ADJ[_u, _nr * COLS + _nc] = 1.0


def _standard_inventory(records: list[dict]) -> bool:
    for record in records:
        counts = Counter(item["item_type"] for item in record.get("items", ()))
        if not (
            counts["crown"] == 8
            and counts["sword"] == 8
            and counts["key"] + counts["dice"] + counts["anchor"] == 9
            and counts["bow"] + counts["chest"] == 9
        ):
            return False
    return bool(records)


class ExactCoverSolver:
    """Factor-graph MaxEnt IPF over all valid polyomino, crown, and empty placements."""

    def __init__(
        self,
        records: list[dict],
        *,
        poly_smooth: float = 2.5,
        crown_alpha: float = 5.0,
        damping: float = 0.12,
        max_iter: int = 80,
        tol: float = 1e-3,
        crown_repel: float = 0.25,
    ):
        self.damping = damping
        self.max_iter = max_iter
        self.tol = tol
        self.crown_repel = crown_repel
        self.ready = False

        if not records:
            return

        shapes: dict[int, set[tuple[tuple[int, int], ...]]] = defaultdict(set)
        for record in records:
            for item in record.get("items", ()):
                code = ITEM_CODES[item["item_type"]]
                if code in (CROWN, _EMPTY):
                    continue
                cells = item["occupied_cells"]
                top = min(r for r, _ in cells)
                left = min(c for _, c in cells)
                shapes[code].add(tuple(sorted((r - top, c - left) for r, c in cells)))

        if not shapes:
            return

        placements: list[tuple[int, tuple[int, ...]]] = []
        for code in sorted(shapes):
            seen: set[tuple[int, ...]] = set()
            for shape in sorted(shapes[code]):
                max_r = max(dr for dr, _ in shape)
                max_c = max(dc for _, dc in shape)
                for row in range(ROWS - max_r):
                    for col in range(COLS - max_c):
                        pcells = tuple(sorted((row + dr) * COLS + (col + dc) for dr, dc in shape))
                        if pcells not in seen:
                            seen.add(pcells)
                            placements.append((code, pcells))
        for cell in range(CELL_COUNT):
            placements.append((CROWN, (cell,)))
        for cell in range(CELL_COUNT):
            placements.append((_EMPTY, (cell,)))

        total = len(placements)
        incidence = np.zeros((CELL_COUNT, total), dtype=np.float64)
        p_codes = np.array([code for code, _ in placements], dtype=np.int8)
        for j, (_, pcells) in enumerate(placements):
            for cell in pcells:
                incidence[cell, j] = 1.0

        self.A = incidence
        self.p_codes = p_codes
        self.sizes = incidence.sum(axis=0)
        self.crown_idx = np.flatnonzero(p_codes == CROWN)
        self.empty_idx = np.flatnonzero(p_codes == _EMPTY)

        grids = np.asarray([record["cells"] for record in records], dtype=np.int8).reshape(-1, ROWS, COLS)
        count = len(records)
        c_emp = (grids == CROWN).mean(axis=0)
        e_emp = (grids == _EMPTY).mean(axis=0)
        # All item types are horizontally symmetric, while bow/anchor/empty are vertically asymmetric.
        c_emp = 0.5 * (c_emp + c_emp[:, ::-1])
        e_emp = 0.5 * (e_emp + e_emp[:, ::-1])

        mean_crowns = float((grids == CROWN).sum() / count)
        mean_empties = float((grids == _EMPTY).sum() / count)

        placement_lookup = {key: j for j, key in enumerate(placements)}
        p_counts = np.zeros(total, dtype=np.float64)
        for record in records:
            for item in record.get("items", ()):
                code = ITEM_CODES[item["item_type"]]
                if code in (CROWN, _EMPTY):
                    continue
                pcells = tuple(sorted(r * COLS + c for r, c in item["occupied_cells"]))
                j = placement_lookup.get((code, pcells))
                fcells = tuple(sorted(r * COLS + (COLS - 1 - c) for r, c in item["occupied_cells"]))
                jf = placement_lookup.get((code, fcells))
                if j is not None and jf is not None:
                    p_counts[j] += 0.5
                    p_counts[jf] += 0.5
                elif j is not None:
                    p_counts[j] += 1.0

        w0 = np.ones(total, dtype=np.float64)
        w0[self.crown_idx] = (c_emp.ravel() * count + crown_alpha * (mean_crowns / CELL_COUNT)) / (count + crown_alpha)
        w0[self.empty_idx] = (e_emp.ravel() * count + crown_alpha * (mean_empties / CELL_COUNT)) / (count + crown_alpha)
        for code in sorted(shapes):
            idx = np.flatnonzero(p_codes == code)
            w0[idx] = (p_counts[idx] + poly_smooth) / (p_counts[idx].sum() + poly_smooth * len(idx))
        self.w0 = w0

        if _standard_inventory(records):
            self.groups = (
                (self.crown_idx, 8.0),
                (self.empty_idx, 6.0),
                (np.flatnonzero(p_codes == _SWORD), 8.0),
                (np.flatnonzero(np.isin(p_codes, _MEDIUM_CODES)), 9.0),
                (np.flatnonzero(np.isin(p_codes, _LARGE_CODES)), 9.0),
            )
        else:
            item_totals = Counter(
                ITEM_CODES[item["item_type"]]
                for record in records
                for item in record.get("items", ())
            )
            groups = [(self.crown_idx, mean_crowns), (self.empty_idx, mean_empties)]
            for code in sorted(shapes):
                target = item_totals[code] / count
                if target > 0:
                    groups.append((np.flatnonzero(p_codes == code), float(target)))
            self.groups = tuple(groups)

        self.ready = True

    def solve(self, observations: tuple[ObservedCell, ...]) -> np.ndarray | None:
        if not self.ready:
            return None

        w = self.w0.copy()
        obs_map: dict[int, int] = {}
        for obs in observations:
            if obs.revealed and obs.confidence >= _MIN_CONFIDENCE:
                cell = obs.row * COLS + obs.col
                obs_map[cell] = ITEM_CODES[obs.item_type] if obs.item_type is not None else -1

        if obs_map:
            valid = np.ones(len(w), dtype=bool)
            obs_by_code: dict[int, list[int]] = defaultdict(list)
            for cell, code in obs_map.items():
                covers = self.A[cell] > 0
                if code == -1:
                    valid &= ~(covers & (self.p_codes == CROWN))
                else:
                    valid &= ~(covers & (self.p_codes != code))
                    obs_by_code[code].append(cell)

            # Auto-detect completed item cells: any observed cell covered by a
            # 100%-observed valid placement of its type cannot be partially
            # overlapped by another placement extending into unrevealed cells.
            completed_cells = np.zeros(CELL_COUNT, dtype=bool)
            for code, cells in obs_by_code.items():
                if code in (CROWN, _EMPTY):
                    completed_cells[cells] = True
                    continue
                code_mask = np.zeros(CELL_COUNT, dtype=bool)
                code_mask[cells] = True
                cov = self.A[code_mask].sum(axis=0)
                full = valid & (self.p_codes == code) & (cov == self.sizes)
                if full.any():
                    completed_cells |= self.A[:, full].sum(axis=1) > 0
            if completed_cells.any():
                comp_cov = self.A[completed_cells].sum(axis=0)
                partial = (comp_cov > 0) & (comp_cov < self.sizes)
                valid &= ~partial

            w[~valid] = 0.0

        if self.crown_repel != 0.0 and obs_map:
            rev_crowns = np.array(
                [1.0 if obs_map.get(cell) == CROWN else 0.0 for cell in range(CELL_COUNT)],
                dtype=np.float64,
            )
            if rev_crowns.any():
                w[self.crown_idx] *= np.exp(-self.crown_repel * (_ADJ @ rev_crowns))

        for iteration in range(self.max_iter):
            cell_sum = self.A @ w
            active = cell_sum > 1e-12
            if not active.any():
                return None
            if iteration >= 10 and np.max(np.abs(cell_sum[active] - 1.0)) < self.tol:
                break
            cell_scale = np.where(active, 1.0 / np.where(active, cell_sum, 1.0), 1.0)
            factor = np.exp(self.damping * (self.A.T @ np.log(np.maximum(cell_scale, 1e-12))))
            w *= factor
            for g_idx, target in self.groups:
                mass = w[g_idx].sum()
                if mass > 1e-12:
                    w[g_idx] *= target / mass

        cell_sum = self.A @ w
        unrevealed = np.array([cell not in obs_map for cell in range(CELL_COUNT)], dtype=bool)
        if unrevealed.any() and not np.all(cell_sum[unrevealed] > 1e-12):
            return None
        probs = np.where(cell_sum > 1e-12, w[self.crown_idx] / np.where(cell_sum > 1e-12, cell_sum, 1.0), 0.0)
        if not np.all(np.isfinite(probs)):
            return None
        return np.clip(probs, 0.0, 1.0)

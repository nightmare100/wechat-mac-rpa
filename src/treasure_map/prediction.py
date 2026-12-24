"""Version-specific crown priors and conditional layout matching."""
from dataclasses import dataclass
from typing import TYPE_CHECKING, Iterable

import numpy as np

from .grid import COLS, ROWS
from .models import TreasureMapError

if TYPE_CHECKING:
    from .constraints import ConstraintSampler
    from .exact_cover import ExactCoverSolver

CELL_COUNT = ROWS * COLS
ITEM_TYPES = ("empty", "crown", "sword", "key", "dice", "anchor", "bow", "chest")
ITEM_CODES = {item: code for code, item in enumerate(ITEM_TYPES)}
CROWN = ITEM_CODES["crown"]
UNKNOWN = -1
MIN_CONDITIONAL_ESS = 3.0
PRIOR_STRENGTH = 10.0
CONSTRAINT_BLEND_WEIGHT = 0.3


@dataclass(frozen=True)
class ObservedCell:
    row: int
    col: int
    revealed: bool
    item_type: str | None = None
    confidence: float = 1.0


@dataclass(frozen=True)
class Layout:
    layout_hash: str
    cells: tuple[int, ...]
    # Known independent occurrences may have weight greater than one. Unlinked
    # screenshots with the same layout share a single unit of weight.
    weight: int = 1


class PredictionIndex:
    def __init__(
        self,
        layouts: Iterable[Layout],
        *,
        model_version: str,
        sampler: "ConstraintSampler | None" = None,
        exact_cover: "ExactCoverSolver | None" = None,
        coverage_prior: float | None = None,
    ):
        self.layouts = tuple(layouts)
        if not self.layouts:
            raise TreasureMapError("当前版本没有可用于预测的已复核地图")
        if any(
            len(layout.cells) != CELL_COUNT or layout.weight <= 0
            or any(code < UNKNOWN or code >= len(ITEM_TYPES) for code in layout.cells)
            for layout in self.layouts
        ):
            raise TreasureMapError("图库存在无效的棋盘矩阵")
        self.model_version = model_version
        self.sampler = sampler
        self.exact_cover = exact_cover
        if coverage_prior is None:
            self.coverage_prior = min(0.85, max(0.05, len(self.layouts) / 1000.0))
        else:
            self.coverage_prior = min(0.99, max(0.01, float(coverage_prior)))
        self.cells = np.asarray([layout.cells for layout in self.layouts], dtype=np.int8)
        self.weights = np.asarray([layout.weight for layout in self.layouts], dtype=np.float64)
        self.crowns = self.cells == CROWN
        counts_per_map = self.crowns.sum(1)
        self.crown_count = int(counts_per_map[0]) if np.all(counts_per_map == counts_per_map[0]) else None
        self.typed = self.cells != UNKNOWN
        self._by_cell = {code: self.cells == code for code in ITEM_CODES.values()}
        counts = self.crowns.T @ self.weights
        background = counts.sum() / (self.weights.sum() * CELL_COUNT)
        self.prior = (counts + PRIOR_STRENGTH * background) / (self.weights.sum() + PRIOR_STRENGTH)
        total_weight = float(self.weights.sum())
        self._cell_item_prob = np.vstack([
            ((self._by_cell[code].T @ self.weights) + 1.0) / (total_weight + len(ITEM_TYPES))
            for code in range(len(ITEM_TYPES))
        ])
        self._crown_marginal = (counts + 1.0) / (total_weight + 2.0)

    def _evidence_blocks(self, given: dict[int, ObservedCell]) -> list[tuple[str | None, list[int]]]:
        """Group active revealed observations into independent item blocks."""
        active = {
            cell: obs for cell, obs in given.items()
            if obs.revealed and obs.confidence > 0
        }
        visited: set[int] = set()
        blocks: list[tuple[str | None, list[int]]] = []
        for cell, obs in active.items():
            if cell in visited:
                continue
            if obs.item_type is None or obs.item_type in ("crown", "empty"):
                visited.add(cell)
                blocks.append((obs.item_type, [cell]))
                continue
            component = [cell]
            visited.add(cell)
            queue = [cell]
            while queue:
                current = queue.pop()
                row, col = divmod(current, COLS)
                for dr, dc in ((-1, 0), (1, 0), (0, -1), (0, 1)):
                    nr, nc = row + dr, col + dc
                    if 0 <= nr < ROWS and 0 <= nc < COLS:
                        neighbor = nr * COLS + nc
                        if (
                            neighbor not in visited
                            and neighbor in active
                            and active[neighbor].item_type == obs.item_type
                        ):
                            visited.add(neighbor)
                            component.append(neighbor)
                            queue.append(neighbor)
            blocks.append((obs.item_type, component))
        return blocks

    def _template_match_posterior(
        self, given: dict[int, ObservedCell]
    ) -> tuple[np.ndarray, float, int]:
        """Compute symmetric block-level template weights, posterior P(in_lib | E), and effective match count."""
        blocks = self._evidence_blocks(given)
        if not blocks:
            return self.weights.copy(), 0.0, 0

        block_weights = self.weights.copy()
        mismatches = np.zeros(len(self.layouts), dtype=np.int32)
        log_p_new = 0.0
        has_evidence = False

        for item_type, component in blocks:
            if item_type is None:
                cell = component[0]
                conf = given[cell].confidence
                eps = 0.02 if conf >= 0.9 else max(0.02, 1.0 - conf)
                has_evidence = True
                bad = self.crowns[:, cell]
                mismatches[bad] += 1
                block_weights[bad] *= eps
                p = float(1.0 - self._crown_marginal[cell])
                p_eff = p + (1.0 - p) * eps
                log_p_new += float(np.log(max(p_eff, 1e-6)))
                continue

            code = ITEM_CODES[item_type]
            known = np.ones(len(self.layouts), dtype=bool)
            all_match = np.ones(len(self.layouts), dtype=bool)
            for cell in component:
                cell_known = np.ones(len(self.layouts), dtype=bool) if code == CROWN else self.typed[:, cell]
                known &= cell_known
                all_match &= self._by_cell[code][:, cell]
            if not known.any():
                continue
            has_evidence = True
            max_conf = max(given[cell].confidence for cell in component)
            eps = 0.02 if max_conf >= 0.9 else max(0.02, 1.0 - max_conf)
            bad = known & ~all_match
            mismatches[bad] += 1
            block_weights[bad] *= eps

            block_probs = []
            for cell in component:
                p = float(self._cell_item_prob[code, cell])
                cell_conf = given[cell].confidence
                cell_eps = 0.02 if cell_conf >= 0.9 else max(0.02, 1.0 - cell_conf)
                block_probs.append(p + (1.0 - p) * cell_eps)
            log_p_new += float(np.log(max(min(block_probs), 1e-9)))

        if not has_evidence:
            return self.weights.copy(), 0.0, 0

        min_mismatch = int(mismatches.min())
        # Allow at most 1 mismatched evidence block only when enough independent blocks (>= 4) exist.
        max_allowed_mismatch = 1 if len(blocks) >= 4 else 0
        if min_mismatch > max_allowed_mismatch:
            return np.zeros_like(self.weights), 0.0, 0

        eligible = mismatches <= max_allowed_mismatch
        active_weights = np.where(eligible, block_weights, 0.0)
        weight_sum = float(active_weights.sum())
        if weight_sum <= 0:
            return np.zeros_like(self.weights), 0.0, 0

        p_e_lib = weight_sum / float(self.weights.sum())
        p_e_new = float(np.exp(log_p_new))
        pi = self.coverage_prior
        denom = pi * p_e_lib + (1.0 - pi) * p_e_new
        posterior = (pi * p_e_lib / denom) if denom > 0 else 0.0

        # Effective matched layout count: layouts achieving the best mismatch count (0 if exact, 1 if tolerated).
        effective_matched = int(np.count_nonzero(mismatches == min_mismatch)) if (
            min_mismatch == 0 or posterior >= 0.15
        ) else 0
        if min_mismatch > 0 and posterior < 0.15:
            return np.zeros_like(self.weights), 0.0, 0
        return active_weights, posterior, effective_matched

    def estimate(
        self, observations: Iterable[ObservedCell], remaining_digs: int | None = None, *,
        use_constraints: bool = False, use_exact_cover: bool = False, use_template_match: bool = False,
        information_weight: float = 0.0, rollout: bool = False, constraint_timeout: float = 0.060,
    ) -> tuple[dict, np.ndarray]:
        if remaining_digs is not None and remaining_digs < 0:
            raise TreasureMapError("剩余挖掘次数不能小于 0")
        given: dict[int, ObservedCell] = {}
        for observation in observations:
            if not (0 <= observation.row < ROWS and 0 <= observation.col < COLS):
                raise TreasureMapError("观测坐标超出棋盘")
            if not 0 <= observation.confidence <= 1 or (
                observation.item_type is not None
                and (observation.item_type not in ITEM_CODES or not observation.revealed)
            ):
                raise TreasureMapError("观测物品或识别置信度无效")
            key = observation.row * COLS + observation.col
            if key in given:
                raise TreasureMapError("同一个格子存在重复观测")
            given[key] = observation

        weights = self.weights.copy()
        evidence = False
        for cell, observation in given.items():
            if not observation.revealed or observation.confidence == 0:
                continue
            confidence = observation.confidence
            if observation.item_type is None:
                evidence = True
                mismatch = self.crowns[:, cell]
                weights[mismatch] *= 0.0 if confidence >= 0.9 else 1.0 - confidence
                continue
            code = ITEM_CODES[observation.item_type]
            matching = self._by_cell[code][:, cell]
            # Crown-only layouts have useful positive/negative crown evidence,
            # but supply no assertion about the identity of non-crown cells.
            known = self.typed[:, cell]
            if code == CROWN:
                known = np.ones(len(weights), dtype=bool)
            if not known.any():
                continue
            evidence = True
            mismatch = known & ~matching
            weights[mismatch] *= 0.0 if confidence >= 0.9 else 1.0 - confidence

        warnings = ["当前样本仅支持相对排序，格子概率有待独立校准。"]
        matched = int(np.count_nonzero(weights)) if evidence else 0
        ess = float(weights.sum() ** 2 / (weights @ weights)) if matched else None
        info: np.ndarray | None = None
        template_posterior: float | None = None
        solved = (
            self.exact_cover.solve(tuple(given.values()))
            if use_exact_cover and self.exact_cover is not None else None
        )
        if solved is not None:
            if use_template_match and evidence:
                tpl_weights, template_posterior, matched = self._template_match_posterior(given)
                if matched > 0 and tpl_weights.sum() > 0:
                    ess = float(tpl_weights.sum() ** 2 / (tpl_weights @ tpl_weights))
                    p_lib = (self.crowns.T @ tpl_weights) / tpl_weights.sum()
                    probabilities = template_posterior * p_lib + (1.0 - template_posterior) * solved
                    if template_posterior >= 0.85:
                        method = "template_match"
                        confidence = "high"
                    elif template_posterior >= 0.15:
                        method = "template_blend"
                        confidence = "high" if template_posterior >= 0.70 else "medium"
                    else:
                        method = "exact_cover_ipf"
                        confidence = "medium"
                else:
                    ess = None
                    probabilities = solved
                    method = "exact_cover_ipf"
                    confidence = "medium"
            else:
                probabilities = solved
                method = "exact_cover_ipf"
                confidence = "medium" if evidence else "low"
        elif ess is not None and ess >= MIN_CONDITIONAL_ESS:
            conditional = (self.crowns.T @ weights) / weights.sum()
            # Shrink sparse conditional estimates towards the version prior.
            probabilities = (ess * conditional + PRIOR_STRENGTH * self.prior) / (ess + PRIOR_STRENGTH)
            method = "historical_conditional"
            confidence = "medium" if ess >= 15 else "low"
            groups = np.stack([matrix.T @ weights for matrix in self._by_cell.values()])
            known_mass = groups.sum(0)
            if np.allclose(known_mass, weights.sum()):
                fractions = groups / weights.sum()
                info = -(fractions * np.log2(np.maximum(fractions, np.finfo(float).tiny))).sum(0)
        else:
            probabilities = self.prior.copy()
            method = "version_prior"
            confidence = "low"
            sampled = (
                self.sampler.sample(tuple(given.values()), self.prior, timeout=constraint_timeout)
                if evidence and use_constraints and self.sampler else None
            )
            if sampled is not None:
                probabilities = (
                    CONSTRAINT_BLEND_WEIGHT * sampled.probabilities
                    + (1.0 - CONSTRAINT_BLEND_WEIGHT) * self.prior
                )
                method = "experimental_constraints"
                warnings.append(f"使用了 {sampled.distinct} 种不同的约束皇冠组合。")
            elif evidence:
                warnings.append("相符的历史布局太少，使用该版本的总体位置排序。")

        revealed = {cell for cell, observation in given.items() if observation.revealed}
        seen_crowns = sum(
            observation.item_type == "crown" and observation.confidence >= 0.9 for observation in given.values()
        )
        if self.crown_count is not None and seen_crowns > self.crown_count:
            raise TreasureMapError("已标注的皇冠数超过新版样本的固定皇冠数")
        sufficient_crowns = self.crown_count is not None and seen_crowns == self.crown_count
        available = set(range(CELL_COUNT)) - revealed
        scores = probabilities.copy()
        if info is not None and (remaining_digs is None or remaining_digs > 1):
            if rollout and len(available) > 1:
                scores = self._two_dig_scores(probabilities, weights, available)
            if information_weight:
                scores += information_weight * info
        order = [] if sufficient_crowns else sorted(available, key=lambda cell: (-scores[cell], cell))
        if remaining_digs is not None:
            max_recommendations = 8 if method == "template_match" else 3
            recommendation_count = min(max_recommendations, remaining_digs)
        elif method == "template_match":
            high_prob_crowns = sum(1 for cell in available if scores[cell] >= 0.85)
            recommendation_count = max(3, min(8, high_prob_crowns))
        else:
            recommendation_count = 3
        cells = []
        for cell in range(CELL_COUNT):
            row, col = divmod(cell, COLS)
            item = given[cell].item_type if cell in given else None
            cells.append({
                "row": row,
                "col": col,
                "revealed": cell in revealed,
                "itemType": item,
                "crownProbability": None,
                "informationGain": float(info[cell]) if info is not None and cell not in revealed else None,
                "recommendScore": float(scores[cell]) if cell not in revealed and not sufficient_crowns else None,
            })
        return ({
            "rows": ROWS,
            "columns": COLS,
            "cells": cells,
            "matchedMapCount": matched,
            "effectiveSampleSize": ess,
            "templatePosterior": template_posterior,
            "confidence": confidence if order else "unavailable",
            "recommendedCells": [{"row": cell // COLS, "col": cell % COLS} for cell in order[:recommendation_count]],
            "modelVersion": self.model_version,
            "method": method,
            "warnings": warnings,
        }, probabilities)

    def _two_dig_scores(self, probabilities: np.ndarray, weights: np.ndarray, available: set[int]) -> np.ndarray:
        # Limit the two-step comparison to the best current cells and evaluate
        # future outcomes only on the historical candidates with nonzero weight.
        shortlist = sorted(available, key=lambda cell: (-probabilities[cell], cell))[:10]
        scores = probabilities.copy()
        total = weights.sum()
        for cell in shortlist:
            future = 0.0
            remaining = sorted(available - {cell})
            for matches in self._by_cell.values():
                outcome = weights * matches[:, cell]
                mass = outcome.sum()
                if mass:
                    next_prob = (self.crowns.T @ outcome + PRIOR_STRENGTH * self.prior) / (mass + PRIOR_STRENGTH)
                    future += (mass / total) * next_prob[remaining].max()
            scores[cell] += future
        return scores

    def predict(
        self, observations: Iterable[ObservedCell], remaining_digs: int | None = None, *,
        use_constraints: bool = False, use_exact_cover: bool = False, use_template_match: bool = False,
        rollout: bool = False, constraint_timeout: float = 0.060,
    ) -> dict:
        prediction, _ = self.estimate(
            observations, remaining_digs, use_constraints=use_constraints, use_exact_cover=use_exact_cover,
            use_template_match=use_template_match, rollout=rollout, constraint_timeout=constraint_timeout,
        )
        return prediction

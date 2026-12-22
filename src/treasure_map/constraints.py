"""Bounded sampling with observed shapes, joint inventories and fixed cells."""
from collections import Counter, defaultdict
from dataclasses import dataclass
from time import monotonic

import numpy as np

from .grid import COLS, ROWS
from .prediction import CELL_COUNT, CROWN, ITEM_CODES, ObservedCell

_EMPTY = ITEM_CODES["empty"]
_BOARD_MASK = (1 << CELL_COUNT) - 1
_MIN_CONSTRAINT_CONFIDENCE = 0.8


def _positions(mask: int):
    while mask:
        bit = mask & -mask
        yield bit.bit_length() - 1
        mask ^= bit


@dataclass(frozen=True)
class ConstraintResult:
    probabilities: np.ndarray
    samples: int
    distinct: int


class ConstraintSampler:
    def __init__(self, records: list[dict]):
        self.reference = np.array([record["cells"] for record in records], dtype=np.int8)
        inventories = Counter()
        shapes = defaultdict(set)
        for record in records:
            counts = Counter(ITEM_CODES[item["item_type"]] for item in record["items"])
            inventories[tuple(sorted(counts.items()))] += 1
            for item in record["items"]:
                cells = item["occupied_cells"]
                top, left = min(row for row, _ in cells), min(col for _, col in cells)
                shapes[ITEM_CODES[item["item_type"]]].add(tuple(sorted((row - top, col - left) for row, col in cells)))
        self.inventories = tuple(inventories)
        self.inventory_weights = np.array(list(inventories.values()), dtype=float)
        self.inventory_weights /= self.inventory_weights.sum()
        self.placements = {}
        for code, options in shapes.items():
            if code in (CROWN, _EMPTY):
                continue
            self.placements[code] = tuple(sorted({
                sum(1 << ((row + dy) * COLS + col + dx) for dy, dx in shape)
                for shape in options
                for row in range(ROWS - max(dy for dy, _ in shape))
                for col in range(COLS - max(dx for _, dx in shape))
            }))

    def sample(
        self, observations: tuple[ObservedCell, ...], prior: np.ndarray, *,
        seed: int = 0, limit: int = 1000, timeout: float = 0.025,
    ) -> ConstraintResult | None:
        deadline = monotonic() + timeout
        rng = np.random.default_rng(seed)
        required: dict[int, int] = defaultdict(int)
        revealed_non_crown = 0
        for cell in observations:
            if not cell.revealed or cell.confidence < _MIN_CONSTRAINT_CONFIDENCE:
                continue
            bit = 1 << (cell.row * COLS + cell.col)
            if cell.item_type is None:
                revealed_non_crown |= bit
            else:
                required[ITEM_CODES[cell.item_type]] |= bit
        fixed = sum(required.values())
        allowed = {
            code: tuple(mask for mask in options if mask & (fixed ^ required[code]) == 0)
            for code, options in self.placements.items()
        }
        required_crowns = required[CROWN]
        forced_empty = required[_EMPTY]
        forbidden_crowns = forced_empty | revealed_non_crown

        compatible = np.ones(len(self.reference), dtype=bool)
        for code, mask in required.items():
            for cell in _positions(mask):
                if code in (CROWN, _EMPTY):
                    compatible &= (self.reference[:, cell] == CROWN) | (self.reference[:, cell] == _EMPTY)
                else:
                    compatible &= self.reference[:, cell] == code
        seeds = []
        required_crown_count = required_crowns.bit_count()
        for record in self.reference[compatible]:
            free = sum(1 << int(cell) for cell in np.flatnonzero((record == CROWN) | (record == _EMPTY)))
            crown_count = int(np.count_nonzero(record == CROWN))
            unknown_mask = free & ~forbidden_crowns & ~required_crowns
            remaining = crown_count - required_crown_count
            if 0 <= remaining <= unknown_mask.bit_count():
                seeds.append((unknown_mask, remaining))

        crown_counts = np.zeros(CELL_COUNT)
        distinct = set()
        samples = 0
        while samples < limit and monotonic() < deadline:
            if seeds:
                unknown_mask, remaining = seeds[int(rng.integers(len(seeds)))]
            else:
                inventory = dict(self.inventories[rng.choice(len(self.inventories), p=self.inventory_weights)])
                crown_count = inventory.pop(CROWN, 0)
                occupied = _pack(inventory, required, allowed, rng, deadline, forced_empty | required_crowns)
                if occupied is None:
                    continue
                free = (_BOARD_MASK ^ occupied) | required_crowns
                unknown_mask = free & ~forbidden_crowns & ~required_crowns
                remaining = crown_count - required_crown_count
                if not 0 <= remaining <= unknown_mask.bit_count():
                    continue
            unknown = np.array(list(_positions(unknown_mask)), dtype=int)
            weights = np.maximum(prior[unknown], 1e-6)
            drawn = rng.choice(unknown, remaining, replace=False, p=weights / weights.sum()) if remaining else ()
            crown_cells = tuple(sorted([*_positions(required_crowns), *(int(cell) for cell in drawn)]))
            crown_counts[list(crown_cells)] += 1
            distinct.add(crown_cells)
            samples += 1
        if samples < 32 or len(distinct) < 8:
            return None
        return ConstraintResult(crown_counts / samples, samples, len(distinct))


def _pack(inventory, required, allowed, rng, deadline: float, occupied: int) -> int | None:
    # Place pieces covering an observation first, then attempt larger pieces.
    outstanding = {code: bits for code, bits in required.items() if code not in (CROWN, _EMPTY) and bits}
    if any(inventory.get(code, 0) == 0 for code in outstanding):
        return None

    def visit(counts: dict[int, int], missing: dict[int, int], used: int) -> int | None:
        if monotonic() >= deadline:
            return None
        if not counts:
            return used if not any(missing.values()) else None
        forced = [code for code, bits in missing.items() if bits and code in counts]
        code = min(forced, key=lambda kind: len(allowed[kind])) if forced else max(
            counts, key=lambda kind: allowed[kind][0].bit_count() if allowed.get(kind) else 0
        )
        remaining = missing.get(code, 0)
        first = remaining & -remaining
        options = [mask for mask in allowed.get(code, ()) if not (mask & used) and (not first or mask & first)]
        reduced = dict(counts)
        reduced[code] -= 1
        if reduced[code] == 0:
            del reduced[code]
        # Limit branching per restart so multiple joint inventories can be tried.
        for choice in rng.permutation(len(options))[:6]:
            mask = options[choice]
            next_missing = remaining & ~mask
            if next_missing and code not in reduced:
                continue
            result = visit(reduced, {**missing, code: next_missing}, used | mask)
            if result is not None:
                return result
        return None

    return visit(inventory, outstanding, occupied)

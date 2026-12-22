"""Index observations for offline review without counting them as complete boards."""
import json
import sqlite3
from collections import Counter
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import asdict
from itertools import islice
from pathlib import Path

from .grid import COLS, ROWS, file_sha256, read_rgb
from .models import IMAGE_SUFFIXES, TreasureMapError
from .recognition import BoardRecognizer

_SCHEMA = """
CREATE TABLE IF NOT EXISTS board_observations (
    game_version TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    source_path TEXT NOT NULL,
    observation_json TEXT,
    recognition_error TEXT,
    PRIMARY KEY (game_version, source_hash)
);
"""


def scan_dataset(
    source: Path, database: Path, game_version: str, recognizer: BoardRecognizer, *, workers: int = 1
) -> dict:
    if not source.exists():
        raise TreasureMapError(f"找不到图库：{source}")
    if not game_version.strip():
        raise TreasureMapError("请输入图库版本标签")
    if source.is_file() and source.suffix.lower() not in IMAGE_SUFFIXES:
        raise TreasureMapError(f"不支持的藏宝图图片格式：{source.suffix or '无扩展名'}")
    files = [source] if source.is_file() else sorted(p for p in source.rglob("*") if p.is_file())
    counts: Counter[str] = Counter(
        review_required=0, with_cover_candidates=0, recognition_failed=0, duplicate_sources=0, unsupported=0
    )
    errors = []
    database.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(database)) as connection, ThreadPoolExecutor(max_workers=workers) as pool:
        connection.executescript(_SCHEMA)
        indexed = {
            source_hash for source_hash, in connection.execute(
                """SELECT source_hash FROM board_observations
                   WHERE game_version = ? AND observation_json IS NOT NULL""",
                (game_version,),
            )
        }
        jobs = _pending_sources(files, indexed, counts, errors)
        while batch := list(islice(jobs, 2 * workers)):
            results = pool.map(lambda path: _recognize(path, recognizer), (path for path, _ in batch))
            with connection:
                for (path, source_hash), (observation, error) in zip(batch, results):
                    cursor = connection.execute(
                        """INSERT INTO board_observations VALUES (?, ?, ?, ?, ?)
                           ON CONFLICT(game_version, source_hash) DO UPDATE SET
                               source_path = excluded.source_path,
                               observation_json = excluded.observation_json,
                               recognition_error = excluded.recognition_error
                           WHERE board_observations.observation_json IS NULL""",
                        (game_version, source_hash, str(path.resolve()),
                         json.dumps(observation) if observation is not None else None, error),
                    )
                    if not cursor.rowcount:
                        counts["duplicate_sources"] += 1
                    elif observation is not None:
                        counts["review_required"] += 1
                        counts["with_cover_candidates"] += bool(observation["cover_candidates"])
                    else:
                        counts["recognition_failed"] += 1
                        errors.append({"path": str(path), "error": error})
    return {"game_version": game_version, **counts, "errors": errors}


def _pending_sources(
    files: list[Path], indexed: set[str], counts: Counter[str], errors: list[dict]
) -> Iterator[tuple[Path, str]]:
    for path in files:
        if path.suffix.lower() not in IMAGE_SUFFIXES:
            counts["unsupported"] += 1
            continue
        try:
            source_hash = file_sha256(path)
        except TreasureMapError as exc:
            counts["recognition_failed"] += 1
            errors.append({"path": str(path), "error": str(exc)})
            continue
        if source_hash in indexed:
            counts["duplicate_sources"] += 1
            continue
        indexed.add(source_hash)
        yield path, source_hash


def _recognize(path: Path, recognizer: BoardRecognizer) -> tuple[dict | None, str | None]:
    try:
        observation = asdict(recognizer.recognize(read_rgb(path)))
    except TreasureMapError as exc:
        return None, str(exc)
    observation.update(rows=ROWS, columns=COLS)
    return observation, None

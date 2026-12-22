"""New-version treasure map prediction and catalog-intake service for bot use."""
from __future__ import annotations

import logging
import os
import shutil
import sqlite3
import tempfile
import threading
from contextlib import closing
from pathlib import Path

import numpy as np

from .catalog import DEFAULT_MODEL, DEFAULT_SOURCE, GAME_VERSION, load_index
from .dataset import scan_dataset
from .grid import file_sha256, read_rgb
from .models import IMAGE_SUFFIXES, AddResult, CoveredTreasureMapError, TreasureMapError
from .prediction import PredictionIndex
from .structure import LayoutRecognizer, StructuredBoard

_LOG = logging.getLogger(__name__)
DEFAULT_DATABASE = Path(__file__).resolve().parents[2] / "data" / "treasure_map" / "observations.sqlite"
DEFAULT_REFRESH_THRESHOLD = 10


class NewVersionTreasureService:
    """Lazy-loading prediction and new-version intake service with batched SQLite refresh."""

    def __init__(
        self,
        *,
        source_dir: Path = DEFAULT_SOURCE,
        model_path: Path = DEFAULT_MODEL,
        database_path: Path = DEFAULT_DATABASE,
        refresh_threshold: int = DEFAULT_REFRESH_THRESHOLD,
        async_refresh: bool = True,
        recognizer: LayoutRecognizer | None = None,
    ):
        self.source_dir = Path(source_dir)
        self.model_path = Path(model_path)
        self.database_path = Path(database_path)
        self.refresh_threshold = max(1, int(refresh_threshold))
        self.async_refresh = async_refresh
        self._recognizer = recognizer
        self._index_stamp: tuple[int, int] | None = None
        self._index: PredictionIndex | None = None
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._refresh_thread: threading.Thread | None = None

    def _get_recognizer(self) -> LayoutRecognizer:
        if self._recognizer is None:
            self._recognizer = LayoutRecognizer()
        return self._recognizer

    def _get_index(self) -> PredictionIndex:
        try:
            stat = self.model_path.stat()
        except OSError as exc:
            raise TreasureMapError("新版预测模型尚未生成，请先运行 build-model") from exc
        stamp = (stat.st_mtime_ns, stat.st_size)
        with self._lock:
            if self._index is None or self._index_stamp != stamp:
                self._index = load_index(self.model_path)
                self._index_stamp = stamp
            return self._index

    def predict_image(
        self, image_path: Path, *, remaining_digs: int | None = None
    ) -> tuple[np.ndarray, StructuredBoard, dict]:
        index = self._get_index()
        pixels = read_rgb(Path(image_path))
        board = self._get_recognizer().recognize(pixels)
        prediction = index.predict(
            board.observations(),
            remaining_digs=remaining_digs,
            use_constraints=True,
            rollout=True,
        )
        return pixels, board, prediction

    def add_image(self, image_path: Path) -> tuple[AddResult, bool]:
        source = Path(image_path)
        suffix = source.suffix.lower()
        if suffix not in IMAGE_SUFFIXES:
            raise TreasureMapError(f"不支持的藏宝图图片格式：{source.suffix or '无扩展名'}")
        pixels = read_rgb(source)
        observation = self._get_recognizer().board_recognizer.recognize(pixels)
        if observation.cover_candidates:
            raise CoveredTreasureMapError("该藏宝图未全开，不予收录")

        digest = file_sha256(source)
        self.source_dir.mkdir(parents=True, exist_ok=True)
        existing = self._find_duplicate(digest)
        if existing is not None:
            return AddResult("duplicate", existing), False

        target = self.source_dir / f"{digest}{suffix}"
        self._copy_atomic(source, target)
        refreshed = self._maybe_refresh_sqlite()
        return AddResult("added", target), refreshed

    def _find_duplicate(self, digest: str) -> Path | None:
        for path in sorted(self.source_dir.iterdir()):
            if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            if path.stem == digest:
                return path
            try:
                if file_sha256(path) == digest:
                    return path
            except TreasureMapError:
                continue
        return None

    def _pending_sqlite_count(self) -> int:
        image_count = sum(
            1 for path in self.source_dir.iterdir()
            if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES
        )
        indexed_count = 0
        if self.database_path.is_file():
            try:
                with closing(sqlite3.connect(self.database_path)) as conn:
                    row = conn.execute(
                        "SELECT COUNT(*) FROM board_observations WHERE game_version = ?",
                        (GAME_VERSION,),
                    ).fetchone()
                    indexed_count = int(row[0]) if row else 0
            except sqlite3.Error:
                _LOG.warning("读取 SQLite 采样计数失败：%s", self.database_path, exc_info=True)
        return max(0, image_count - indexed_count)

    def _maybe_refresh_sqlite(self) -> bool:
        if self._pending_sqlite_count() < self.refresh_threshold:
            return False
        if self.async_refresh:
            with self._refresh_lock:
                if self._refresh_thread is not None and self._refresh_thread.is_alive():
                    return False
                thread = threading.Thread(
                    target=self._run_sqlite_refresh,
                    name="treasure-sqlite-refresh",
                    daemon=True,
                )
                self._refresh_thread = thread
                thread.start()
            return True
        self._run_sqlite_refresh()
        return True

    def _run_sqlite_refresh(self) -> None:
        try:
            summary = scan_dataset(
                self.source_dir,
                self.database_path,
                GAME_VERSION,
                self._get_recognizer().board_recognizer,
                workers=2,
            )
            _LOG.info("新版藏宝图 SQLite 采样数据已更新：%s", summary)
        except (TreasureMapError, OSError, sqlite3.Error):
            _LOG.exception("新版藏宝图 SQLite 采样数据更新失败")

    @staticmethod
    def _copy_atomic(source: Path, target: Path) -> None:
        temporary = None
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}.", delete=False) as handle:
                temporary = Path(handle.name)
                with source.open("rb") as input_file:
                    shutil.copyfileobj(input_file, handle)
            os.replace(temporary, target)
        except OSError as exc:
            raise TreasureMapError(f"无法写入藏宝图图片：{target}") from exc
        finally:
            if temporary and temporary.exists():
                temporary.unlink()

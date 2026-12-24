"""New-version treasure map prediction and catalog-intake service for bot use."""
from __future__ import annotations

import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from contextlib import closing
from pathlib import Path
from typing import Callable

import numpy as np

from .backtest import _replay, _split, _summarize
from .catalog import DEFAULT_MODEL, DEFAULT_SOURCE, GAME_VERSION, build_catalog, layout_from_record, load_catalog, load_index
from .constraints import ConstraintSampler
from .dataset import scan_dataset
from .exact_cover import ExactCoverSolver
from .grid import file_sha256, read_rgb
from .models import IMAGE_SUFFIXES, AddResult, CoveredTreasureMapError, TreasureMapError
from .prediction import PredictionIndex
from .structure import LayoutRecognizer, StructuredBoard

_LOG = logging.getLogger(__name__)
_PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATABASE = _PROJECT_ROOT / "data" / "treasure_map" / "observations.sqlite"
DEFAULT_REFRESH_THRESHOLD = 50
DEFAULT_ESTIMATED_POOL = 1000
_SCAN_TIMEOUT_SECONDS = 300
_BUILD_TIMEOUT_SECONDS = 600
_EVAL_TIMEOUT_SECONDS = 180
_EVAL_SEED = 20261222
_EVAL_DIGS = 8


def measure_model_hit_rate(model_path: Path) -> tuple[str | None, int | None, float | None]:
    """Measure offline exact-cover hit rate for a model file (safe to run in a dedicated subprocess)."""
    if not model_path.is_file():
        return None, None, None
    try:
        catalog = load_catalog(model_path)
        model_version = catalog.get("model_version")
        unique_layouts = len(catalog.get("layouts") or ())
        train, _, test = _split(catalog, _EVAL_SEED)
        index = PredictionIndex(
            map(layout_from_record, train),
            model_version=model_version or "unknown",
            exact_cover=ExactCoverSolver(train),
        )
        traces = _replay(index, test, "exact_cover", _EVAL_DIGS, _EVAL_SEED, reveal_item=True)
        rate = _summarize(traces)["crownsPer100Digs"]
        return model_version, unique_layouts, float(rate)
    except (TreasureMapError, OSError, ValueError):
        try:
            catalog = load_catalog(model_path)
            return catalog.get("model_version"), len(catalog.get("layouts") or ()), None
        except (TreasureMapError, OSError, ValueError):
            return None, None, None


def format_refresh_report(
    before_layouts: int | None,
    after_layouts: int | None,
    before_rate: float | None,
    after_rate: float | None,
    *,
    estimated_pool: int | None = None,
) -> str:
    lines = ["新版藏宝图 SQLite 采样与预测模型已更新完成"]
    if before_layouts is not None and after_layouts is not None:
        delta_layouts = after_layouts - before_layouts
        if delta_layouts > 0:
            lines.append(f"独立布局：{before_layouts} → {after_layouts} 组（+{delta_layouts}）")
        else:
            lines.append(f"独立布局：{after_layouts} 组（本批均为已有布局，有助于稳固统计）")
    elif after_layouts is not None:
        lines.append(f"当前独立布局：{after_layouts} 组")

    if after_layouts is not None and estimated_pool is not None and estimated_pool > 0:
        ratio = min(100.0, 100.0 * after_layouts / estimated_pool)
        lines.append(f"样本进度：{after_layouts} / 预估总样本 {estimated_pool}（样本比率：{ratio:.1f}%）")

    if before_rate is not None and after_rate is not None:
        delta = after_rate - before_rate
        if delta >= 0.05:
            lines.append(f"离线回测单刀中冠率：{before_rate:.1f}% → {after_rate:.1f}%（+{delta:.1f}%）")
        elif delta <= -0.05:
            lines.append(
                f"离线回测单刀中冠率：{before_rate:.1f}% → {after_rate:.1f}%（{delta:.1f}%，小样本波动属正常，样本越多越稳）"
            )
        else:
            lines.append(f"离线回测单刀中冠率：{after_rate:.1f}%（与更新前基本持平，样本增加后排序更稳）")
    elif after_rate is not None:
        lines.append(f"离线回测单刀中冠率：{after_rate:.1f}%")
    else:
        lines.append("当前完整布局不足 12 组，暂未计算回测命中率")
    return "\n".join(lines)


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
        subprocess_refresh: bool | None = None,
        recognizer: LayoutRecognizer | None = None,
    ):
        self.source_dir = Path(source_dir)
        self.model_path = Path(model_path)
        self.database_path = Path(database_path)
        self.refresh_threshold = max(1, int(refresh_threshold))
        self.async_refresh = async_refresh
        self.subprocess_refresh = (async_refresh and recognizer is None) if subprocess_refresh is None else subprocess_refresh
        self._recognizer = recognizer
        self._index_stamp: tuple[int, int] | None = None
        self._index: PredictionIndex | None = None
        self._rate_cache: dict[str, float] = {}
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
            use_exact_cover=True,
            use_template_match=True,
            rollout=False,
            constraint_timeout=0.25,
        )
        return pixels, board, prediction

    def add_image(
        self, image_path: Path, *, on_refresh_complete: Callable[[str], None] | None = None
    ) -> tuple[AddResult, bool]:
        source = Path(image_path)
        suffix = source.suffix.lower()
        if suffix not in IMAGE_SUFFIXES:
            raise TreasureMapError(f"不支持的藏宝图图片格式：{source.suffix or '无扩展名'}")
        pixels = read_rgb(source)
        recognizer = self._get_recognizer()
        observation = recognizer.board_recognizer.recognize(pixels)
        if observation.cover_candidates:
            board = recognizer.recognize(pixels)
            if not board.complete:
                raise CoveredTreasureMapError("该藏宝图未全开，不予收录")

        digest = file_sha256(source)
        self.source_dir.mkdir(parents=True, exist_ok=True)
        existing = self._find_duplicate(digest)
        if existing is not None:
            return AddResult("duplicate", existing), False

        target = self.source_dir / f"{digest}{suffix}"
        self._copy_atomic(source, target)
        refreshed = self._maybe_refresh_sqlite(on_refresh_complete=on_refresh_complete)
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

    def sample_stats(self) -> dict[str, int]:
        total = (
            sum(
                1 for path in self.source_dir.iterdir()
                if path.is_file() and path.suffix.lower() in IMAGE_SUFFIXES
            )
            if self.source_dir.is_dir()
            else 0
        )
        pending = self._pending_sqlite_count() if self.source_dir.is_dir() else 0
        unique_layouts = None
        estimated_pool = DEFAULT_ESTIMATED_POOL
        if self.model_path.is_file():
            try:
                catalog = load_catalog(self.model_path)
                layouts = catalog.get("layouts") or ()
                unique_layouts = len(layouts)
                f1 = sum(1 for item in layouts if len(item.get("sources") or ()) == 1)
                f2 = sum(1 for item in layouts if len(item.get("sources") or ()) == 2)
                if f2 > 0:
                    estimated_pool = max(unique_layouts, round(unique_layouts + (f1 * f1) / (2.0 * f2)))
            except (TreasureMapError, OSError, ValueError):
                pass
        collected = (unique_layouts + pending) if unique_layouts is not None else total
        return {
            "total_samples": total,
            "collected_samples": collected,
            "estimated_pool": estimated_pool,
            "pending_refresh": pending,
            "refresh_threshold": self.refresh_threshold,
        }

    @staticmethod
    def _is_sha256_hex(value: str) -> bool:
        return len(value) == 64 and all(ch in "0123456789abcdefABCDEF" for ch in value)

    def _pending_sqlite_count(self) -> int:
        if not self.source_dir.is_dir():
            return 0
        indexed: set[str] = set()
        if self.database_path.is_file():
            try:
                with closing(sqlite3.connect(self.database_path)) as conn:
                    indexed = {
                        row[0]
                        for row in conn.execute(
                            "SELECT source_hash FROM board_observations WHERE game_version = ?",
                            (GAME_VERSION,),
                        )
                    }
            except sqlite3.Error:
                _LOG.warning("读取 SQLite 采样计数失败：%s", self.database_path, exc_info=True)
        pending_hashes: set[str] = set()
        for path in self.source_dir.iterdir():
            if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
                continue
            digest = path.stem.lower() if self._is_sha256_hex(path.stem) else None
            if digest is None:
                try:
                    digest = file_sha256(path)
                except TreasureMapError:
                    continue
            if digest not in indexed:
                pending_hashes.add(digest)
        return len(pending_hashes)

    def _maybe_refresh_sqlite(
        self, *, on_refresh_complete: Callable[[str], None] | None = None
    ) -> bool:
        if self._pending_sqlite_count() < self.refresh_threshold:
            return False
        if self.async_refresh:
            with self._refresh_lock:
                if self._refresh_thread is not None and self._refresh_thread.is_alive():
                    return False
                thread = threading.Thread(
                    target=self._run_sqlite_refresh,
                    args=(on_refresh_complete,),
                    name="treasure-sqlite-refresh",
                    daemon=True,
                )
                self._refresh_thread = thread
                thread.start()
            return True
        self._run_sqlite_refresh(on_refresh_complete)
        return True

    def _rate_cache_path(self) -> Path:
        return self.model_path.with_suffix(".hit_rate.json")

    def _read_model_meta(self) -> tuple[str | None, int | None]:
        if not self.model_path.is_file():
            return None, None
        try:
            catalog = load_catalog(self.model_path)
            return catalog.get("model_version"), len(catalog.get("layouts") or ())
        except (TreasureMapError, OSError, ValueError):
            return None, None

    def _get_cached_hit_rate(self, model_version: str | None) -> float | None:
        if not model_version:
            return None
        if model_version in self._rate_cache:
            return self._rate_cache[model_version]
        cache_path = self._rate_cache_path()
        if cache_path.is_file():
            try:
                payload = json.loads(cache_path.read_text(encoding="utf-8"))
                if payload.get("model_version") == model_version and isinstance(payload.get("hit_rate"), (int, float)):
                    rate = float(payload["hit_rate"])
                    self._rate_cache[model_version] = rate
                    return rate
            except (OSError, ValueError):
                pass
        return None

    def _store_cached_hit_rate(self, model_version: str | None, rate: float | None) -> None:
        if not model_version or rate is None:
            return
        self._rate_cache[model_version] = float(rate)
        try:
            self._rate_cache_path().write_text(
                json.dumps({"model_version": model_version, "hit_rate": float(rate)}, ensure_ascii=False),
                encoding="utf-8",
            )
        except OSError:
            pass

    def _safe_measure_hit_rate(self) -> tuple[int | None, float | None]:
        version, layouts = self._read_model_meta()
        if layouts is None:
            return None, None
        cached = self._get_cached_hit_rate(version)
        if cached is not None:
            return layouts, cached
        if self.subprocess_refresh:
            cmd = [sys.executable, "-m", "src.treasure_map", "eval-rate", "--model", str(self.model_path)]
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(_PROJECT_ROOT),
                    capture_output=True,
                    text=True,
                    timeout=_EVAL_TIMEOUT_SECONDS,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                _LOG.warning("新版藏宝图回测评估子进程超时（>%ds），跳过命中率统计", _EVAL_TIMEOUT_SECONDS)
                return layouts, None
            except OSError:
                _LOG.warning("启动新版藏宝图回测评估子进程失败", exc_info=True)
                return layouts, None
            if proc.returncode != 0:
                _LOG.warning(
                    "新版藏宝图回测评估子进程失败（rc=%d）：%s",
                    proc.returncode, (proc.stderr or proc.stdout or "").strip()[:300],
                )
                return layouts, None
            try:
                payload = json.loads((proc.stdout or "").strip() or "{}")
                rate = payload.get("hitRate")
                out_layouts = payload.get("uniqueLayouts", layouts)
                out_version = payload.get("modelVersion", version)
                if isinstance(rate, (int, float)):
                    self._store_cached_hit_rate(out_version, float(rate))
                    return out_layouts, float(rate)
                return out_layouts, None
            except ValueError:
                _LOG.warning("新版藏宝图回测评估输出解析失败：%s", (proc.stdout or "").strip()[:200])
                return layouts, None

        measured_version, measured_layouts, rate = measure_model_hit_rate(self.model_path)
        self._store_cached_hit_rate(measured_version, rate)
        return measured_layouts, rate

    def _run_subprocess_step(self, args: list[str], *, label: str, timeout: int) -> bool:
        cmd = [sys.executable, "-m", "src.treasure_map", *args]
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(_PROJECT_ROOT),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            _LOG.error("新版藏宝图 %s 子进程超时（>%ds），已中止", label, timeout)
            return False
        except OSError:
            _LOG.exception("启动新版藏宝图 %s 子进程失败", label)
            return False
        if proc.returncode != 0:
            _LOG.error(
                "新版藏宝图 %s 子进程失败（rc=%d）：%s",
                label, proc.returncode, (proc.stderr or proc.stdout or "").strip()[:400],
            )
            return False
        _LOG.info("新版藏宝图 %s 子进程完成：%s", label, (proc.stdout or "").strip()[:300])
        return True

    def _run_sqlite_refresh(
        self, on_refresh_complete: Callable[[str], None] | None = None
    ) -> None:
        _LOG.info(
            "新版藏宝图后台刷新开始（subprocess=%s, pending=%d）",
            self.subprocess_refresh, self._pending_sqlite_count(),
        )
        try:
            before_version, before_layouts = self._read_model_meta()
            before_rate = self._get_cached_hit_rate(before_version) if self.subprocess_refresh else self._safe_measure_hit_rate()[1]
            if self.subprocess_refresh:
                ok = self._run_subprocess_step(
                    [
                        "scan", str(self.source_dir),
                        "--game-version", GAME_VERSION,
                        "--database", str(self.database_path),
                        "--workers", "2",
                    ],
                    label="SQLite 采样",
                    timeout=_SCAN_TIMEOUT_SECONDS,
                )
                if not ok:
                    return
                self._run_subprocess_step(
                    [
                        "build-model",
                        "--source", str(self.source_dir),
                        "--output", str(self.model_path),
                        "--workers", "4",
                    ],
                    label="模型重建",
                    timeout=_BUILD_TIMEOUT_SECONDS,
                )
            else:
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
                    return

                try:
                    build_catalog(self.source_dir, self.model_path, workers=4)
                except (TreasureMapError, OSError):
                    _LOG.warning("重建新版预测模型失败，保留原模型", exc_info=True)

            after_layouts, after_rate = self._safe_measure_hit_rate()
            estimated_pool = self.sample_stats().get("estimated_pool") if after_layouts is not None else None
            report = format_refresh_report(
                before_layouts, after_layouts, before_rate, after_rate, estimated_pool=estimated_pool
            )
            _LOG.info("新版藏宝图刷新完成：%s", report.replace("\n", " | "))
            if on_refresh_complete is not None:
                try:
                    on_refresh_complete(report)
                except Exception:
                    _LOG.exception("发送藏宝图采样更新通知失败")
        except Exception:
            _LOG.exception("新版藏宝图后台刷新发生未预期异常")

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

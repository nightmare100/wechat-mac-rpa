"""Command-line adapter for the treasure map library."""
import argparse
import json
import sqlite3
import sys
from dataclasses import asdict
from pathlib import Path
from typing import Sequence

from .library import TreasureMapLibrary
from .models import AddResult, MatchResult, TreasureMapError

DEFAULT_LIBRARY_DIR = Path(__file__).resolve().parents[3] / "images"
DEFAULT_CACHE_DIR = Path(__file__).resolve().parents[2] / "data" / "treasure_map"


def main(argv: Sequence[str] | None = None, library: TreasureMapLibrary | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if args.command in ("inspect", "scan"):
            print(json.dumps(_observe(args), ensure_ascii=False))
            return 0
        if args.command in ("build-model", "backtest", "predict", "explore", "eval-rate"):
            print(json.dumps(_prediction_command(args), ensure_ascii=False))
            return 0
        active_library = library or TreasureMapLibrary(args.library, args.cache_dir)
        if args.command == "match":
            result = active_library.match(args.image)
        else:
            result = active_library.add(args.image)
    except (TreasureMapError, OSError, sqlite3.Error) as exc:
        print(f"藏宝图处理失败：{exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(_payload(result), ensure_ascii=False))
    else:
        print(_text(result))
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="藏宝图布局匹配与去重收录")
    parser.add_argument("--library", type=Path, default=DEFAULT_LIBRARY_DIR, help="图库目录")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR, help="特征缓存目录")
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("match", "查找最相似的藏宝图"), ("add", "去重后收录全开藏宝图")):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("image", type=Path, help="输入图片路径")
        command.add_argument("--json", action="store_true", help="输出 JSON")
    inspect = commands.add_parser("inspect", help="输出棋盘及皇冠候选坐标")
    inspect.add_argument("image", type=Path)
    inspect.add_argument("--overlay", type=Path, help="输出复核用 PNG")
    scan = commands.add_parser("scan", help="扫描单个图库版本并生成 SQLite 复核记录")
    scan.add_argument("source", type=Path, help="图片或图库目录")
    scan.add_argument("--game-version", required=True, help="该图库的版本标签")
    scan.add_argument("--database", type=Path, help="SQLite 路径，默认写入特征缓存目录")
    scan.add_argument("--workers", type=int, choices=range(1, 9), default=1, help="并行识别线程数")
    build = commands.add_parser("build-model", help="从新版图库生成预测模型和复核记录")
    build.add_argument("--source", type=Path)
    build.add_argument("--output", type=Path)
    build.add_argument("--review", type=Path)
    build.add_argument("--workers", type=int, choices=range(1, 9), default=4)
    backtest = commands.add_parser("backtest", help="按布局分组运行新版挖掘回测")
    backtest.add_argument("--model", type=Path)
    backtest.add_argument("--seed", type=int, default=20261222)
    backtest.add_argument("--digs", type=int, default=8)
    backtest.add_argument("--report", type=Path)
    backtest.add_argument("--source", type=Path, help="用于逐格 SIFT 基线的原始图库")
    predict = commands.add_parser("predict", help="预测新版藏宝图截图")
    predict.add_argument("image", type=Path)
    predict.add_argument("--model", type=Path)
    predict.add_argument("--remaining-digs", type=int)
    explore = commands.add_parser("explore", help="统计新版布局重复、对称和皇冠位置")
    explore.add_argument("--model", type=Path)
    eval_rate = commands.add_parser("eval-rate", help="评估新版预测模型离线回测单刀中冠率")
    eval_rate.add_argument("--model", type=Path)
    return parser


def _prediction_command(args: argparse.Namespace) -> dict:
    from .catalog import DEFAULT_MODEL, DEFAULT_SOURCE, build_catalog, explore_catalog, load_catalog, load_index

    if args.command == "build-model":
        return build_catalog(
            args.source or DEFAULT_SOURCE, args.output or DEFAULT_MODEL, review=args.review, workers=args.workers
        )
    if args.command == "backtest":
        from .backtest import run_backtest

        return run_backtest(
            args.model or DEFAULT_MODEL, digs=args.digs, seed=args.seed, report=args.report,
            source=args.source or DEFAULT_SOURCE,
        )
    if args.command == "explore":
        catalog = load_catalog(args.model or DEFAULT_MODEL)
        return {"modelVersion": catalog["model_version"], **explore_catalog(catalog)}
    if args.command == "eval-rate":
        from .service import measure_model_hit_rate

        model_path = args.model or DEFAULT_MODEL
        version, layouts, rate = measure_model_hit_rate(model_path)
        return {"modelVersion": version, "uniqueLayouts": layouts, "hitRate": rate}
    from .grid import read_rgb
    from .structure import LayoutRecognizer

    board = LayoutRecognizer().recognize(read_rgb(args.image))
    return load_index(args.model or DEFAULT_MODEL).predict(
        board.observations(), args.remaining_digs, use_exact_cover=True, use_template_match=True
    )


def _observe(args: argparse.Namespace) -> dict:
    from .dataset import scan_dataset
    from .grid import COLS, ROWS, read_rgb
    from .overlay import render_observation
    from .recognition import BoardRecognizer

    recognizer = BoardRecognizer()
    if args.command == "scan":
        database = args.database or (args.cache_dir / "observations.sqlite")
        return scan_dataset(args.source, database, args.game_version, recognizer, workers=args.workers)
    pixels = read_rgb(args.image)
    result = recognizer.recognize(pixels)
    if args.overlay:
        if args.image.resolve() == args.overlay.resolve() or args.overlay.exists():
            raise TreasureMapError("复核图输出路径已存在")
        render_observation(pixels, result, args.overlay)
    return {"status": "review_required", "rows": ROWS, "columns": COLS, **asdict(result)}


def _payload(result: MatchResult | AddResult) -> dict:
    payload = {
        "status": result.status,
        "path": str(result.path) if result.path else None,
        "similarity": asdict(result.similarity) if result.similarity else None,
    }
    if isinstance(result, MatchResult):
        payload["runner_up"] = asdict(result.runner_up) if result.runner_up else None
        payload["note"] = _note(result)
    return payload


def _note(result: MatchResult) -> str | None:
    if result.status == "found":
        return None
    if result.path is not None:
        return "最相似，未匹配成功"
    return "未匹配成功"


def _text(result: MatchResult | AddResult) -> str:
    if isinstance(result, AddResult):
        prefix = "已重复" if result.status == "duplicate" else "已加入"
        return f"{prefix}：{result.path}"
    if result.status == "not_found":
        if result.path is not None:
            return f"最相似，未匹配成功：{result.path}"
        return "未匹配成功"
    output = f"匹配成功：{result.path}"
    if result.similarity:
        output += f"\n匹配特征：{result.similarity.inliers}，覆盖区域：{result.similarity.coverage}"
    return output

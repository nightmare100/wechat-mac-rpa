#!/usr/bin/env python3
"""提醒子命令入口：读取 stdin 上下文，根据本地配置调用 Codex 准备朋友圈图片。"""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.bot.moments_assets import generate_moments_assets


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path("data/moments_assets.json"))
    parser.add_argument("--plan-only", action="store_true", help="只准备提示词计划，不调用 Codex")
    args = parser.parse_args()
    try:
        context = json.load(sys.stdin)
        output_dir = Path(context["output_dir"])
        result = generate_moments_assets(args.config, context, output_dir, plan_only=args.plan_only)
    except Exception as exc:
        print(f"朋友圈素材准备失败：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""在微信当前聊天窗口发送一条语音（支持百炼千问 / Fish Audio）。

用法（在 wechat-mac-rpa 目录下）：
    # 百炼千问（默认，或 .env 配置 TTS_PROVIDER=dashscope）
    .venv/bin/python scripts/send_voice.py "周活动快结束啦" --mood 开心
    .venv/bin/python scripts/send_voice.py "测试一下" --mood 撒娇 --dry-run   # 只合成并用扬声器播放，不发微信
    .venv/bin/python scripts/send_voice.py "大宝，讨厌" --mood 撒娇 --rate 0.9 --style "尾音拖长一点"

    # Fish Audio（默认模型 drama-3，支持直接传 Drama 3 演绎文本或 --file 读取脚本）
    .venv/bin/python scripts/send_voice.py "[bright, showing off] 这就是我刚收拾好的书房！" --provider fish --dry-run
    .venv/bin/python scripts/send_voice.py --file script.txt --provider fish --model drama-3 --voice id0,id1 --dry-run -o out.wav

    .venv/bin/python scripts/send_voice.py --list                            # 列出可选心情

发送前请先在微信里打开目标聊天窗口；发送期间不要碰键盘鼠标。
"""

import argparse
import os
import subprocess  # nosec B404
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).parent.parent
sys.path.insert(0, str(ROOT))

env_file = ROOT / ".env"
if env_file.exists():
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

from src.action.voice_sender import (  # noqa: E402
    DEFAULT_MOOD,
    MOODS,
    VoiceSender,
    build_fish_tts_payload,
    build_tts_input,
    normalize_provider,
    wav_seconds,
)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="在微信当前聊天窗口发送一条语音（支持千问百炼与 Fish Audio）")
    p.add_argument("text", nargs="?", help="要说的话（Fish Audio 可直接传 Drama 3 演绎文本）")
    p.add_argument("--file", dest="text_file", help="从文本文件读取要合成的内容（与位置参数 text 二选一）")
    p.add_argument("--provider", choices=["dashscope", "qwen", "fish"], help="TTS 引擎，默认读 .env 的 TTS_PROVIDER（未配为 dashscope）")
    p.add_argument("--model", help="临时覆盖 TTS 模型（如 drama-3 / s3-pro / qwen-audio-3.1-tts-plus）")
    p.add_argument("--voice", help="临时覆盖音色 ID（Fish Audio 多角色用逗号分隔，如 id0,id1）")
    p.add_argument("--mood", default=DEFAULT_MOOD, help=f"心情，默认{DEFAULT_MOOD}")
    p.add_argument("--rate", type=float, help="语速 0.5–2.0，默认 1.0")
    p.add_argument("--volume", type=float, help="音量：百炼 0–100（整数），Fish Audio 为 dB 偏移（-20–20）")
    p.add_argument("--style", help="补充语气描述，接在心情语气后面，如「尾音拖长一点」")
    p.add_argument("--temperature", type=float, help="仅 Fish Audio：采样温度 0.0–1.0（Drama 3 常用 1.0）")
    p.add_argument("--top-p", dest="top_p", type=float, help="仅 Fish Audio：nucleus sampling 0.0–1.0（Drama 3 常用 0.9）")
    p.add_argument("-o", "--out", help="将合成的 wav 保存到指定路径（仅 --dry-run 时保留，不自动删除）")
    p.add_argument("--no-play", action="store_true", help="配合 --dry-run 使用：只合成/保存，不播放")
    p.add_argument("--dry-run", action="store_true", help="只合成并用扬声器播放，不发微信")
    p.add_argument("--list", action="store_true", help="列出可选心情")
    args = p.parse_args(argv)

    if args.list:
        for name, (tag, ins) in MOODS.items():
            print(f"{name:<4} 标签={tag or '—':<16} 语气={ins or '—'}")
        return 0

    text = args.text
    if args.text_file:
        if text:
            p.error("text 与 --file 不能同时指定")
        text_path = Path(args.text_file)
        if not text_path.exists():
            p.error(f"找不到文本文件：{text_path}")
        text = text_path.read_text(encoding="utf-8").strip()
    if not text:
        p.error("请提供要说的话（位置参数或 --file）")
    if args.mood not in MOODS:
        p.error(f"未知心情「{args.mood}」，可选：{'、'.join(MOODS)}")

    try:
        provider = normalize_provider(args.provider or os.environ.get("TTS_PROVIDER", "dashscope"))
    except ValueError as e:
        p.error(str(e))

    volume = args.volume
    if provider == "dashscope" and volume is not None:
        if not float(volume).is_integer():
            p.error("百炼引擎的 --volume 需为 0–100 的整数")
        volume = int(volume)

    tune = {
        k: v
        for k, v in (
            ("rate", args.rate),
            ("volume", volume),
            ("style", args.style),
            ("temperature", args.temperature),
            ("top_p", args.top_p),
        )
        if v is not None
    }

    try:
        if provider == "fish":
            build_fish_tts_payload(text, mood=args.mood, voice_id=args.voice, **tune)
        else:
            if args.temperature is not None or args.top_p is not None:
                p.error("--temperature 和 --top-p 仅支持 --provider fish")
            build_tts_input(text, args.mood, "", **tune)  # 先校验范围，不发请求
    except ValueError as e:
        p.error(str(e))

    sender = VoiceSender(provider=provider, model=args.model, voice_id=args.voice)
    if args.dry_run:
        data = sender.synthesize(text, args.mood, **tune)
        if args.out:
            out_path = Path(args.out)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(data)
            wav_path = out_path
            cleanup = False
        else:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
                f.write(data)
                wav_path = Path(f.name)
            cleanup = True
        try:
            active_model = sender.fish_model if provider == "fish" else sender.model
            info = f"合成完成 [{provider}:{active_model}] {wav_seconds(data):.1f}s"
            if args.out:
                info += f"，已保存至 {wav_path}"
            if not args.no_play:
                print(f"{info}，扬声器播放中…")
                subprocess.run(["afplay", str(wav_path)], check=False)
            else:
                print(info)
        finally:
            if cleanup:
                wav_path.unlink(missing_ok=True)
        return 0

    result = sender.send(text, args.mood, **tune)
    print("✅ 已发送" if result.success else f"❌ 发送失败：{result.error}")
    return 0 if result.success else 1


if __name__ == "__main__":
    sys.exit(main())

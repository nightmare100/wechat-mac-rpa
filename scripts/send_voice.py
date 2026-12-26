#!/usr/bin/env python3
"""在微信当前聊天窗口发送一条语音（支持百炼千问 / Fish Audio）。

用法（在 wechat-mac-rpa 目录下）：
    # 百炼千问（默认，或 .env 配置 TTS_PROVIDER=dashscope）
    .venv/bin/python scripts/send_voice.py "周活动快结束啦" --mood 开心
    .venv/bin/python scripts/send_voice.py "测试一下" --mood 撒娇 --dry-run   # 只合成并用扬声器播放，不发微信
    .venv/bin/python scripts/send_voice.py "大宝，讨厌" --mood 撒娇 --rate 0.9 --style "尾音拖长一点"

    # Fish Audio（支持 drama-3 / s3-pro / s3-pro-free，支持直接传演绎文本或 --file 读取脚本）
    .venv/bin/python scripts/send_voice.py "[bright, showing off] 这就是我刚收拾好的书房！" --provider fish --model drama-3 --dry-run
    .venv/bin/python scripts/send_voice.py "[bright, showing off] 这就是我刚收拾好的书房！" --provider fish --model s3-pro --dry-run
    .venv/bin/python scripts/send_voice.py --file script.txt --provider fish --compare --dry-run -o ../sound_test/ab
    .venv/bin/python scripts/send_voice.py --file script.txt --provider fish --model drama-3,s3-pro --voice id0,id1 --dry-run -o out.wav

    # 直接播放或发送已有音频文件（跳过 TTS 合成）
    .venv/bin/python scripts/send_voice.py --audio ../sound_test/fish_s3_rate1.2/01.wav --dry-run
    .venv/bin/python scripts/send_voice.py --audio ../sound_test/fish_s3_rate1.2/01.wav

    .venv/bin/python scripts/send_voice.py --list                            # 列出可选心情

发送前请先在微信里打开目标聊天窗口；发送期间不要碰键盘鼠标。
"""

import argparse
import os
import subprocess  # nosec B404
import sys
import tempfile
import time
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
    FISH_COMPARE_MODELS,
    MOODS,
    VoiceSender,
    build_fish_tts_payload,
    build_tts_input,
    normalize_fish_model,
    normalize_provider,
    wav_seconds,
)


def _default_dry_run_path(provider: str, model_name: str) -> Path:
    """未指定 -o 时，将 --dry-run 音频保留在系统临时目录，方便后续用 --audio 直接发送。"""
    safe_model = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in (model_name or "default"))
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out_dir = Path(tempfile.gettempdir()) / "send_voice"
    out_dir.mkdir(parents=True, exist_ok=True)
    base = out_dir / f"{provider}_{safe_model}_{stamp}.wav"
    if not base.exists():
        return base
    idx = 1
    while True:
        candidate = out_dir / f"{provider}_{safe_model}_{stamp}_{idx}.wav"
        if not candidate.exists():
            return candidate
        idx += 1


def _load_audio_as_wav(audio_path: Path) -> bytes:
    """读取已有音频文件；若非 RIFF wav，则通过 ffmpeg 转为 24kHz 单声道 wav。"""
    data = audio_path.read_bytes()
    if data[:4] == b"RIFF":
        return data
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(audio_path),
         "-ar", "24000", "-ac", "1", "-f", "wav", "pipe:1"],
        capture_output=True,
        timeout=30,
    )
    if proc.returncode != 0 or proc.stdout[:4] != b"RIFF":
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:200]
        raise RuntimeError(f"无法将音频转为 wav：{detail or audio_path}")
    return proc.stdout


def _resolve_out_path(out_arg: str, model_name: str, multi: bool) -> Path:
    """单模型直接写入目标文件；多模型对比时按目录或文件名自动附加模型后缀。"""
    base = Path(out_arg)
    if not multi:
        return base
    if base.suffix.lower() == ".wav":
        return base.with_name(f"{base.stem}_{model_name}{base.suffix}")
    return base / f"{model_name}.wav"


def _parse_models(provider: str, model_arg: str | None, compare: bool) -> list[str | None]:
    if compare:
        if model_arg:
            raise ValueError("--compare 与 --model 不能同时指定")
        if provider != "fish":
            raise ValueError("--compare 仅支持 --provider fish")
        return list(FISH_COMPARE_MODELS)
    if not model_arg:
        return [None]
    parts = [item.strip() for item in model_arg.split(",") if item.strip()]
    if not parts:
        return [None]
    if len(parts) > 1 and provider != "fish":
        raise ValueError("多模型对比仅支持 --provider fish")
    if provider == "fish":
        return [normalize_fish_model(item) for item in parts]
    return parts


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="在微信当前聊天窗口发送一条语音（支持千问百炼与 Fish Audio）")
    p.add_argument("text", nargs="?", help="要说的话（Fish Audio 可直接传 Drama 3 演绎文本）")
    p.add_argument("--file", dest="text_file", help="从文本文件读取要合成的内容（与位置参数 text、--audio 互斥）")
    p.add_argument("--audio", dest="audio_file", help="直接指定已有音频文件播放（--dry-run）或发送到微信，跳过 TTS 合成")
    p.add_argument("--provider", choices=["dashscope", "qwen", "fish"], help="TTS 引擎，默认读 .env 的 TTS_PROVIDER（未配为 dashscope）")
    p.add_argument("--model", help="临时覆盖 TTS 模型（Fish 支持 drama-3 / s3-pro / s3-pro-free，逗号分隔可做多模型对比）")
    p.add_argument("--compare", action="store_true", help="仅 Fish Audio + --dry-run：同时用 drama-3 与 s3-pro 合成同一文本以便对比")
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

    if args.audio_file:
        if args.text or args.text_file:
            p.error("--audio 不能与 text 或 --file 同时指定")
        conflict = [
            flag for flag, val in (
                ("--compare", args.compare),
                ("--model", args.model),
                ("--voice", args.voice),
                ("--rate", args.rate),
                ("--volume", args.volume),
                ("--style", args.style),
                ("--temperature", args.temperature),
                ("--top-p", args.top_p),
                ("-o/--out", args.out),
            )
            if val not in (None, False)
        ]
        if conflict:
            p.error(f"--audio 直接使用已有音频，不能与 {', '.join(conflict)} 同时指定")
        audio_path = Path(args.audio_file).expanduser().resolve()
        if not audio_path.exists():
            p.error(f"找不到音频文件：{audio_path}")
        if args.dry_run:
            try:
                sec_info = f" {wav_seconds(audio_path.read_bytes()):.1f}s" if audio_path.read_bytes()[:4] == b"RIFF" else ""
            except Exception:
                sec_info = ""
            info = f"音频文件{sec_info}：{audio_path}"
            if not args.no_play:
                print(f"{info}，扬声器播放中…")
                subprocess.run(["afplay", str(audio_path)], check=False)
            else:
                print(info)
            return 0
        try:
            wav_data = _load_audio_as_wav(audio_path)
        except Exception as e:
            print(f"❌ 读取音频失败：{e}")
            return 1
        sender = VoiceSender()
        result = sender.send_wav(wav_data)
        print(f"✅ 已发送：{audio_path}" if result.success else f"❌ 发送失败：{result.error}")
        return 0 if result.success else 1

    text = args.text
    if args.text_file:
        if text:
            p.error("text 与 --file 不能同时指定")
        text_path = Path(args.text_file)
        if not text_path.exists():
            p.error(f"找不到文本文件：{text_path}")
        text = text_path.read_text(encoding="utf-8").strip()
    if not text:
        p.error("请提供要说的话（位置参数、--file 或 --audio）")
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
        models = _parse_models(provider, args.model, args.compare)
        if len(models) > 1 and not args.dry_run:
            p.error("多模型对比仅支持配合 --dry-run 使用，避免重复发送微信语音")
        if provider == "fish":
            build_fish_tts_payload(text, mood=args.mood, voice_id=args.voice, **tune)
        else:
            if args.temperature is not None or args.top_p is not None:
                p.error("--temperature 和 --top-p 仅支持 --provider fish")
            build_tts_input(text, args.mood, "", **tune)  # 先校验范围，不发请求
    except ValueError as e:
        p.error(str(e))

    if args.dry_run:
        multi = len(models) > 1
        for model_name in models:
            sender = VoiceSender(provider=provider, model=model_name, voice_id=args.voice)
            active_model = sender.fish_model if provider == "fish" else sender.model
            t0 = time.monotonic()
            data = sender.synthesize(text, args.mood, **tune)
            elapsed = time.monotonic() - t0
            if args.out:
                out_path = _resolve_out_path(args.out, active_model, multi=multi)
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_bytes(data)
                wav_path = out_path.resolve()
            else:
                wav_path = _default_dry_run_path(provider, active_model)
                wav_path.write_bytes(data)
            info = (
                f"合成完成 [{provider}:{active_model}] 音频 {wav_seconds(data):.1f}s"
                f"（耗时 {elapsed:.1f}s），文件：{wav_path}"
            )
            if not args.no_play:
                print(f"{info}，扬声器播放中…")
                subprocess.run(["afplay", str(wav_path)], check=False)
            else:
                print(info)
        return 0

    sender = VoiceSender(provider=provider, model=models[0], voice_id=args.voice)
    result = sender.send(text, args.mood, **tune)
    print("✅ 已发送" if result.success else f"❌ 发送失败：{result.error}")
    return 0 if result.success else 1


if __name__ == "__main__":
    sys.exit(main())

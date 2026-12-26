#!/usr/bin/env python3
"""手动发送语音的外层封装脚本：

1. 默认模式：传入一句普通口语 → 调用 DeepSeek 生成适合 Fish Audio s3-pro 的演绎文案与动态语速
   → 调用 scripts/send_voice.py 以 --dry-run 模式合成、保存并试听，同时记录为「上一条语音」。
2. 发送上一条：--send-last 直接调用 scripts/send_voice.py --audio <上一条路径> 发到微信当前聊天窗口。

用法（在 wechat-mac-rpa 目录下）：
    # 1) 生成并试听（默认 s3-pro，自动记为上一条）
    .venv/bin/python scripts/say_voice.py "快看快看，我这一发就出金了"
    .venv/bin/python scripts/say_voice.py "别难过啦，下次肯定能抽到" --hint "温柔安慰，语速慢一点"
    .venv/bin/python scripts/say_voice.py "陪我玩一会儿嘛" --model drama-3 --rate 1.1

    # 2) 试听满意后，直接发送上一条到微信当前打开的聊天窗口
    .venv/bin/python scripts/say_voice.py --send-last

    # 3) 查看历史列表 / 交互选择发送 / 按编号发送或重听
    .venv/bin/python scripts/say_voice.py --history
    .venv/bin/python scripts/say_voice.py --pick
    .venv/bin/python scripts/say_voice.py --send 2
    .venv/bin/python scripts/say_voice.py --replay 2
    .venv/bin/python scripts/say_voice.py --replay-last
    .venv/bin/python scripts/say_voice.py --show-last

    # 4) 直接试听或发送本地已有音频文件（跳过 DeepSeek 与 TTS）
    .venv/bin/python scripts/say_voice.py --audio ../sound_test/fish_s3_dynamic_rate/01.wav --dry-run
    .venv/bin/python scripts/say_voice.py --audio ../sound_test/fish_s3_dynamic_rate/01.wav
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess  # nosec B404
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional

ROOT = Path(__file__).parent.parent
SEND_VOICE_SCRIPT = Path(__file__).parent / "send_voice.py"
sys.path.insert(0, str(ROOT))

env_file = ROOT / ".env"
if env_file.exists():
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip())

from src.action.voice_sender import normalize_fish_model  # noqa: E402
from src.utils.qwen_client import QwenClient  # noqa: E402

DEFAULT_MODEL = "s3-pro"
RATE_MIN = 0.90
RATE_MAX = 1.25
HISTORY_LIMIT = 50
ALLOWED_XML_TAGS = {"whisper", "emphasis", "soft", "fast", "slow", "stress", "forceful"}
NONVERBAL_CUES = {"sighs", "chuckles", "laughs", "gasps", "breath", "shaky breath", "short pause"}

REWRITE_SYSTEM_PROMPT = """你是一位专门为 Fish Audio `s3-pro` 编写微信真人语音演绎脚本的配音导演。

你的任务：把用户给的一句中文口语，改写成更有活人感、像真人对着手机发微信语音的演绎文本 `script`，并给出最合适的动态语速 `rate`。

核心人设与去朗读腔原则（非常重要）：
1. **严禁空泛中性的导演指令**：绝对不要只写 `[温柔自然]`、`[语气平和]`、`[亲切自然]` 这类太空泛的词——没有具体状态锚点时，TTS 会自动滑回一字一顿的标准普通话播音/朗读腔。
2. **普通日常对话也要给“具体活人小状态”**：整体保持女生亲切柔和、不尖锐的底色，但即使是普通的问候、闲聊、提醒、分享、道谢，也要给一个真实、具体的微状态与呼吸感，例如：
   - `[带点小懒散，随口一说]`、`[憋着笑，声音软软的]`、`[有点小得意，尾音轻快]`
   - `[刚缓过神，松了口气]`、`[贴近手机，轻声随口聊]`、`[轻轻叹口气，语气温柔]`
3. **鲜明情绪场景放开表现起伏**：当原话或提示属于**傲娇、嘴硬、吐槽/diss、斗嘴、耳语、犯困、抱怨、发愁、惊喜**等场景时，充分保留鲜明的态度、气口与强弱对比，大胆跳出温柔底色，让语气有真实的抑扬顿挫。

严格遵守以下语法规则：
1. **尽量保留原话字词与意思**，不要大幅扩写或改成书面语；可保留或微调少量自然口语停顿（逗号、省略号）。
2. 导演指令写在 `[...]` 内放在句首或句中情绪转折处，用简短具体的中文描述「情绪/微状态 + 声音质感」。
3. 善用非语言音效增强活人感：`[chuckles]`、`[sighs]`、`[laughs]`、`[gasps]`、`[breath]`、`[short pause]`（用在真正贴合情绪的位置，不要机械堆砌）。
4. 词级成对标签**只允许**这 7 个：`<whisper>`、`<emphasis>`、`<soft>`、`<fast>`、`<slow>`、`<stress>`、`<forceful>`，只包裹需要局部突出、放轻、放慢、耳语或强调的短词/短语，不要包裹整句。
5. **严禁**旧版圆括号标签如 `(happy)` `(sigh)`；**严禁**编造上述 7 个之外的任何 XML 标签（例如绝不能写 `<sighs>`，必须写 `[sighs]`）；**严禁**连续堆叠两个情绪方括号。
6. 动态语速 `rate`（0.95 ~ 1.25 之间，保留两位小数）参考标尺：
   - `1.16 ~ 1.25`（利落偏快）：开心报喜、斗嘴/diss 反击、急着催促、惊讶感叹、脱口吐槽；
   - `1.06 ~ 1.15`（日常略快）：带小状态的日常闲聊、好奇追问、轻快俏皮、日常提醒；
   - `0.95 ~ 1.05`（柔和偏慢）：温柔安慰、轻轻撒娇、发愁无奈、深夜犯困、压低声音悄悄话。

严格返回 JSON 对象，不要输出任何额外文字：
{
  "script": "带 [...] 与必要词级标签的完整演绎文案",
  "rate": 1.12,
  "reason": "选择该微状态与语速的简短说明（15字以内）"
}
"""


def default_state_dir() -> Path:
    return Path(tempfile.gettempdir()) / "send_voice"


def state_file_path(state_dir: Optional[Path] = None) -> Path:
    return (state_dir or default_state_dir()) / "last_voice.json"


def history_file_path(state_dir: Optional[Path] = None) -> Path:
    return (state_dir or default_state_dir()) / "history.json"


def sanitize_script(script: str) -> str:
    """修正模型偶发误用：把 <sighs> 等非语言音效转为 [sighs]，剔除非法 XML/圆括号标签。"""
    def _fix_xml(m: re.Match) -> str:
        raw = m.group(0)
        is_close = raw.startswith("</")
        name = m.group(1).strip().lower()
        if name in ALLOWED_XML_TAGS:
            return raw
        if not is_close and name in NONVERBAL_CUES:
            return f"[{name}]"
        return ""

    cleaned = re.sub(r"</?([a-zA-Z\s_-]+?)(?:\s*/)?>", _fix_xml, script)
    cleaned = re.sub(r"\([a-zA-Z\s,]+\)", "", cleaned)
    return cleaned.strip()


def clamp_rate(raw_rate, default: float = 1.08) -> float:
    try:
        val = float(raw_rate)
    except (TypeError, ValueError):
        val = default
    return round(min(RATE_MAX, max(RATE_MIN, val)), 2)


def rewrite_with_deepseek(
    plain_text: str,
    hint: Optional[str] = None,
    llm_model: Optional[str] = None,
    client: Optional[QwenClient] = None,
) -> dict:
    """调用 DeepSeek 生成演绎文案与动态语速。"""
    llm = client or QwenClient(model=llm_model or "")
    user_msg = f"原话：{plain_text}"
    if hint:
        user_msg += f"\n补充语气/语速提示：{hint}"
    raw = llm.chat(
        messages=[
            {"role": "system", "content": REWRITE_SYSTEM_PROMPT},
            {"role": "user", "content": user_msg},
        ],
        temperature=0.6,
        max_tokens=400,
        response_format={"type": "json_object"},
        raise_on_error=True,
    )
    data = json.loads(raw)
    script = sanitize_script(str(data.get("script") or plain_text))
    if not script:
        script = plain_text
    rate = clamp_rate(data.get("rate"))
    reason = str(data.get("reason") or "").strip()
    return {
        "script": script,
        "rate": rate,
        "reason": reason,
        "llm_model": getattr(llm, "model", llm_model or ""),
    }


def _next_audio_path(model_name: str, state_dir: Path) -> Path:
    state_dir.mkdir(parents=True, exist_ok=True)
    safe_model = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in model_name)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    base = state_dir / f"say_{safe_model}_{stamp}.wav"
    if not base.exists():
        return base
    idx = 1
    while True:
        candidate = state_dir / f"say_{safe_model}_{stamp}_{idx}.wav"
        if not candidate.exists():
            return candidate
        idx += 1


def load_history(state_dir: Optional[Path] = None) -> list[dict]:
    """读取历史语音列表（索引 0 为最新）；若无 history.json 则回退读取旧版 last_voice.json。"""
    hpath = history_file_path(state_dir)
    if hpath.exists():
        try:
            data = json.loads(hpath.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [item for item in data if isinstance(item, dict) and item.get("audio_path")]
        except (OSError, ValueError):
            pass
    legacy = load_last_record(state_dir)
    return [legacy] if legacy and legacy.get("audio_path") else []


def save_last_record(record: dict, state_dir: Optional[Path] = None) -> Path:
    """保存为最新一条并写入历史列表顶部（同路径去重，最多保留 HISTORY_LIMIT 条）。"""
    path = state_file_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")

    items = load_history(state_dir)
    audio_path = record.get("audio_path")
    items = [it for it in items if it.get("audio_path") != audio_path]
    items.insert(0, record)
    items = items[:HISTORY_LIMIT]
    history_file_path(state_dir).write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_last_record(state_dir: Optional[Path] = None) -> Optional[dict]:
    path = state_file_path(state_dir)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _format_history_line(idx: int, rec: dict) -> str:
    audio_path = Path(rec.get("audio_path", ""))
    exists_tag = "" if audio_path.exists() else " [文件已丢失]"
    created = str(rec.get("created_at") or "")[-8:]
    model = rec.get("model") or "-"
    rate = rec.get("rate")
    rate_str = f"{float(rate):.2f}x" if isinstance(rate, (int, float)) else "-"
    plain = str(rec.get("plain_text") or "").replace("\n", " ")
    if len(plain) > 36:
        plain = plain[:35] + "…"
    return f"  [{idx:>2}] {created:<8} | {model:<11} | {rate_str:<5} | {plain}{exists_tag}"


def _print_history(items: list[dict], limit: int = 20) -> None:
    shown = items[:limit]
    print(f"最近生成过的语音（共 {len(items)} 条，显示最新 {len(shown)} 条，#1 为最新）：")
    for idx, rec in enumerate(shown, 1):
        print(_format_history_line(idx, rec))


def _dispatch_record(rec: dict, *, replay: bool, no_play: bool, run: Callable) -> int:
    audio_path = Path(rec["audio_path"])
    if not audio_path.exists():
        print(f"❌ 音频文件已不存在：{audio_path}")
        return 1
    cmd = [sys.executable, str(SEND_VOICE_SCRIPT), "--audio", str(audio_path)]
    if replay:
        cmd.append("--dry-run")
        if no_play:
            cmd.append("--no-play")
        print(f"▶ 试听：{rec.get('plain_text', '')}")
    else:
        print(f"📤 正在发送到微信当前窗口：{rec.get('plain_text', '')}")
    proc = run(cmd)
    return int(getattr(proc, "returncode", 0))


def _pick_from_history(items: list[dict], *, no_play: bool, run: Callable, input_fn: Callable = input) -> int:
    _print_history(items, limit=20)
    print("操作：输入编号直接发送（如 2），输入 p 编号 试听（如 p 2），直接回车或 q 退出。")
    while True:
        try:
            raw = input_fn("请选择> ").strip()
        except EOFError:
            return 0
        if not raw or raw.lower() in {"q", "quit", "exit"}:
            return 0
        parts = raw.split()
        replay = False
        if len(parts) == 2 and parts[0].lower() in {"p", "play", "r", "replay"}:
            replay = True
            num_str = parts[1]
        elif len(parts) == 2 and parts[0].lower() in {"s", "send"}:
            num_str = parts[1]
        elif len(parts) == 1:
            num_str = parts[0]
        else:
            print("格式无效：请输入编号（如 2）或 p 2 试听，q 退出。")
            continue
        if not num_str.isdigit():
            print("请输入有效数字编号。")
            continue
        idx = int(num_str)
        if not (1 <= idx <= len(items)):
            print(f"编号超出范围（1–{len(items)}）。")
            continue
        rec = items[idx - 1]
        rc = _dispatch_record(rec, replay=replay, no_play=no_play, run=run)
        if not replay:
            return rc


def main(
    argv: list[str] | None = None,
    *,
    run: Callable = subprocess.run,
    rewrite_fn: Callable = rewrite_with_deepseek,
    state_dir: Optional[Path] = None,
    input_fn: Callable = input,
) -> int:
    p = argparse.ArgumentParser(
        description="手动语音发送封装：DeepSeek 生成演绎文案与语速 → s3-pro 试听 → 一键发送上一条到微信"
    )
    p.add_argument("text", nargs="?", help="要说的普通口语内容")
    p.add_argument("--file", dest="text_file", help="从文本文件读取要说的内容（与位置参数 text、--audio 互斥）")
    p.add_argument("--audio", dest="audio_file", help="直接指定本地音频文件：配合 --dry-run 试听（并记为上一条），不加则直接发到微信")
    p.add_argument("--dry-run", action="store_true", help="配合 --audio 使用：只试听不发微信（文本生成模式默认就是试听）")
    p.add_argument("--hint", help="给 DeepSeek 的补充语气/节奏提示，如「傲娇一点」「温柔慢点」")
    p.add_argument("--model", default=DEFAULT_MODEL, help=f"Fish Audio 模型，默认 {DEFAULT_MODEL}（可选 s3-pro / drama-3 / s3-pro-free）")
    p.add_argument("--llm-model", dest="llm_model", help="临时覆盖改写用的 LLM 模型（默认读 .env 的 LLM_MODEL）")
    p.add_argument("--voice", help="临时覆盖 Fish Audio 音色 ID")
    p.add_argument("--rate", type=float, help="手动覆盖 DeepSeek 推荐的语速（0.5–2.0）")
    p.add_argument("-o", "--out", help="自定义保存 wav 的路径（不填则自动保存到系统临时目录）")
    p.add_argument("--no-play", action="store_true", help="生成后只保存并记录，不自动播放")
    p.add_argument("--send-last", action="store_true", help="直接发送上一条生成的语音到微信当前打开的聊天窗口")
    p.add_argument("--replay-last", action="store_true", help="重新试听上一条生成的语音（不重新合成）")
    p.add_argument("--show-last", action="store_true", help="查看上一条生成语音的文案、语速与文件路径")
    p.add_argument("--history", "--list", dest="show_history", action="store_true", help="列出历史生成过的语音列表（#1 为最新）")
    p.add_argument("--pick", action="store_true", help="交互式查看历史列表并快速试听或发送")
    p.add_argument("--send", dest="send_index", type=int, metavar="N", help="直接发送历史列表第 N 条语音到微信（1 为最新）")
    p.add_argument("--replay", dest="replay_index", type=int, metavar="N", help="试听历史列表第 N 条语音（1 为最新）")
    args = p.parse_args(argv)

    history_actions = [
        args.send_last,
        args.replay_last,
        args.show_last,
        args.show_history,
        args.pick,
        args.send_index is not None,
        args.replay_index is not None,
    ]
    if sum(bool(x) for x in history_actions) > 1:
        p.error("--send-last / --replay-last / --show-last / --history / --pick / --send / --replay 只能选一个")

    base_dir = state_dir or default_state_dir()

    if args.audio_file:
        if args.text or args.text_file or any(history_actions):
            p.error("--audio 不能与 text、--file 或历史操作参数同时指定")
        conflict = [
            flag for flag, val in (
                ("--hint", args.hint),
                ("--llm-model", args.llm_model),
                ("--voice", args.voice),
                ("--rate", args.rate),
                ("-o/--out", args.out),
            )
            if val not in (None, False)
        ]
        if conflict:
            p.error(f"--audio 直接使用本地音频，不能与 {', '.join(conflict)} 同时指定")
        audio_path = Path(args.audio_file).expanduser().resolve()
        if not audio_path.exists():
            p.error(f"找不到音频文件：{audio_path}")
        cmd = [sys.executable, str(SEND_VOICE_SCRIPT), "--audio", str(audio_path)]
        if args.dry_run:
            cmd.append("--dry-run")
            if args.no_play:
                cmd.append("--no-play")
            print(f"▶ 试听本地音频：{audio_path}")
        else:
            print(f"📤 正在发送本地音频到微信当前窗口：{audio_path}")
        proc = run(cmd)
        rc = int(getattr(proc, "returncode", 0))
        if rc == 0 and args.dry_run:
            save_last_record(
                {
                    "plain_text": f"[本地音频] {audio_path.name}",
                    "hint": "",
                    "script": "",
                    "rate": "",
                    "reason": "本地音频",
                    "llm_model": "",
                    "model": "local-audio",
                    "audio_path": str(audio_path),
                    "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                },
                state_dir=base_dir,
            )
            print("💡 如听感满意，执行以下命令发送到微信当前窗口：")
            print("   .venv/bin/python scripts/say_voice.py --send-last")
        return rc

    if any(history_actions):
        if args.text or args.text_file:
            p.error("历史操作参数不能与新文本同时指定")
        items = load_history(base_dir)
        if not items:
            print("❌ 还没有生成过语音记录，请先运行 say_voice.py \"要说的话\" 生成并试听。")
            return 1
        if args.show_history:
            _print_history(items)
            print("💡 发送指定编号：.venv/bin/python scripts/say_voice.py --send 1")
            print("   交互式选发：  .venv/bin/python scripts/say_voice.py --pick")
            return 0
        if args.pick:
            return _pick_from_history(items, no_play=args.no_play, run=run, input_fn=input_fn)
        if args.show_last:
            rec = items[0]
            audio_path = Path(rec["audio_path"])
            print(f"原话：{rec.get('plain_text', '')}")
            print(f"演绎：{rec.get('script', '')}")
            print(f"模型：{rec.get('model', '')} | 语速：{rec.get('rate', '')}x | 理由：{rec.get('reason', '')}")
            print(f"文件：{audio_path}（{'存在' if audio_path.exists() else '已丢失'}）")
            return 0 if audio_path.exists() else 1

        target_idx = 1
        replay = False
        if args.send_index is not None:
            target_idx = args.send_index
        elif args.replay_index is not None:
            target_idx = args.replay_index
            replay = True
        elif args.replay_last:
            replay = True

        if not (1 <= target_idx <= len(items)):
            print(f"❌ 编号 {target_idx} 超出范围（当前共 {len(items)} 条，可用 --history 查看）。")
            return 1
        return _dispatch_record(items[target_idx - 1], replay=replay, no_play=args.no_play, run=run)

    text = args.text
    if args.text_file:
        if text:
            p.error("text 与 --file 不能同时指定")
        text_path = Path(args.text_file)
        if not text_path.exists():
            p.error(f"找不到文本文件：{text_path}")
        text = text_path.read_text(encoding="utf-8").strip()
    if not text:
        p.error("请提供要说的话（位置参数、--file，或使用 --send-last / --replay-last / --show-last）")

    try:
        tts_model = normalize_fish_model(args.model)
    except ValueError as e:
        p.error(str(e))

    print(f"1/2 调用 DeepSeek 生成演绎文案与动态语速…")
    rewritten = rewrite_fn(text, hint=args.hint, llm_model=args.llm_model)
    script = rewritten["script"]
    rate = args.rate if args.rate is not None else rewritten["rate"]
    reason = rewritten.get("reason", "")
    print(f"    原话：{text}")
    print(f"    演绎：{script}")
    print(f"    语速：{rate:.2f}x" + (f"（{reason}）" if reason else ""))

    out_path = Path(args.out).expanduser().resolve() if args.out else _next_audio_path(tts_model, base_dir)
    cmd = [
        sys.executable,
        str(SEND_VOICE_SCRIPT),
        script,
        "--provider", "fish",
        "--model", tts_model,
        "--rate", f"{rate:.2f}",
        "--dry-run",
        "-o", str(out_path),
    ]
    if args.voice:
        cmd.extend(["--voice", args.voice])
    if args.no_play:
        cmd.append("--no-play")

    print(f"2/2 调用 send_voice.py [{tts_model}] 生成并试听…")
    proc = run(cmd)
    rc = int(getattr(proc, "returncode", 0))
    if rc != 0:
        return rc

    save_last_record(
        {
            "plain_text": text,
            "hint": args.hint or "",
            "script": script,
            "rate": rate,
            "reason": reason,
            "llm_model": rewritten.get("llm_model", ""),
            "model": tts_model,
            "audio_path": str(out_path),
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        },
        state_dir=base_dir,
    )
    print("💡 如听感满意，执行以下命令发送到微信当前窗口：")
    print("   .venv/bin/python scripts/say_voice.py --send-last")
    return 0


if __name__ == "__main__":
    sys.exit(main())

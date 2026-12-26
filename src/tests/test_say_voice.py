import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def _load_say_voice():
    script_path = Path(__file__).resolve().parents[2] / "scripts" / "say_voice.py"
    spec = importlib.util.spec_from_file_location("say_voice_cli", script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_sanitize_script_fixes_nonverbal_xml_and_legacy_parens():
    mod = _load_say_voice()
    raw = "(happy)[开心]<sighs> 哎呀，<soft>别夸了</soft><angry>哼</angry>"
    cleaned = mod.sanitize_script(raw)
    assert cleaned == "[开心][sighs] 哎呀，<soft>别夸了</soft>哼"


def test_clamp_rate_bounds_and_fallback():
    mod = _load_say_voice()
    assert mod.clamp_rate(1.8) == 1.25
    assert mod.clamp_rate(0.5) == 0.90
    assert mod.clamp_rate(1.186) == 1.19
    assert mod.clamp_rate("bad") == 1.08


def test_say_voice_generate_records_last_and_sends_last(tmp_path, capsys):
    mod = _load_say_voice()
    calls = []

    def fake_run(cmd):
        calls.append(cmd)
        if "-o" in cmd:
            out_path = Path(cmd[cmd.index("-o") + 1])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"RIFFfakewav")
        return SimpleNamespace(returncode=0)

    def fake_rewrite(text, hint=None, llm_model=None):
        assert text == "快看快看，我出金了"
        assert hint == "兴奋一点"
        return {
            "script": "[开心脱口而出] 快看快看，我<emphasis>出金</emphasis>了",
            "rate": 1.22,
            "reason": "兴奋报喜语速偏快",
            "llm_model": "deepseek-flash",
        }

    rc = mod.main(
        ["快看快看，我出金了", "--hint", "兴奋一点", "--no-play"],
        run=fake_run,
        rewrite_fn=fake_rewrite,
        state_dir=tmp_path,
    )
    assert rc == 0
    assert len(calls) == 1
    gen_cmd = calls[0]
    assert gen_cmd[1].endswith("scripts/send_voice.py")
    assert "--provider" in gen_cmd and gen_cmd[gen_cmd.index("--provider") + 1] == "fish"
    assert "--model" in gen_cmd and gen_cmd[gen_cmd.index("--model") + 1] == "s3-pro"
    assert "--rate" in gen_cmd and gen_cmd[gen_cmd.index("--rate") + 1] == "1.22"
    assert "--dry-run" in gen_cmd
    assert "--no-play" in gen_cmd

    rec = json.loads((tmp_path / "last_voice.json").read_text(encoding="utf-8"))
    assert rec["plain_text"] == "快看快看，我出金了"
    assert rec["rate"] == 1.22
    saved_audio = Path(rec["audio_path"])
    assert saved_audio.exists()

    # --show-last
    rc_show = mod.main(["--show-last"], run=fake_run, state_dir=tmp_path)
    assert rc_show == 0
    assert str(saved_audio) in capsys.readouterr().out

    # --replay-last
    rc_replay = mod.main(["--replay-last", "--no-play"], run=fake_run, state_dir=tmp_path)
    assert rc_replay == 0
    assert calls[-1][1].endswith("scripts/send_voice.py")
    assert calls[-1][2:] == ["--audio", str(saved_audio), "--dry-run", "--no-play"]

    # --send-last
    rc_send = mod.main(["--send-last"], run=fake_run, state_dir=tmp_path)
    assert rc_send == 0
    assert calls[-1][1].endswith("scripts/send_voice.py")
    assert calls[-1][2:] == ["--audio", str(saved_audio)]


def test_say_voice_send_last_missing_record_returns_nonzero(tmp_path):
    mod = _load_say_voice()
    rc = mod.main(["--send-last"], run=lambda cmd: SimpleNamespace(returncode=0), state_dir=tmp_path)
    assert rc == 1


def test_say_voice_local_audio_dry_run_and_direct_send(tmp_path):
    mod = _load_say_voice()
    wav_file = tmp_path / "local.wav"
    wav_file.write_bytes(b"RIFFlocal")
    calls = []

    def fake_run(cmd):
        calls.append(cmd)
        return SimpleNamespace(returncode=0)

    # --audio + --dry-run：试听并记为上一条
    rc_play = mod.main(["--audio", str(wav_file), "--dry-run", "--no-play"], run=fake_run, state_dir=tmp_path)
    assert rc_play == 0
    assert calls[-1][2:] == ["--audio", str(wav_file.resolve()), "--dry-run", "--no-play"]
    rec = json.loads((tmp_path / "last_voice.json").read_text(encoding="utf-8"))
    assert rec["audio_path"] == str(wav_file.resolve())

    # 随后可直接 --send-last 发送
    rc_last = mod.main(["--send-last"], run=fake_run, state_dir=tmp_path)
    assert rc_last == 0
    assert calls[-1][2:] == ["--audio", str(wav_file.resolve())]

    # --audio 不带 --dry-run：直接发送
    rc_direct = mod.main(["--audio", str(wav_file)], run=fake_run, state_dir=tmp_path)
    assert rc_direct == 0
    assert calls[-1][2:] == ["--audio", str(wav_file.resolve())]

    with pytest.raises(SystemExit):
        mod.main(["你好", "--audio", str(wav_file)], run=fake_run, state_dir=tmp_path)
    with pytest.raises(SystemExit):
        mod.main(["--audio", str(wav_file), "--hint", "温柔"], run=fake_run, state_dir=tmp_path)


def test_say_voice_history_list_send_replay_and_pick(tmp_path, capsys):
    mod = _load_say_voice()
    calls = []

    def fake_run(cmd):
        calls.append(cmd)
        if "-o" in cmd:
            out_path = Path(cmd[cmd.index("-o") + 1])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"RIFFwav")
        return SimpleNamespace(returncode=0)

    def fake_rewrite(text, hint=None, llm_model=None):
        return {"script": f"[温柔] {text}", "rate": 1.10, "reason": "自然", "llm_model": "deepseek-flash"}

    assert mod.main(["第一句测试", "--no-play"], run=fake_run, rewrite_fn=fake_rewrite, state_dir=tmp_path) == 0
    assert mod.main(["第二句测试", "--no-play"], run=fake_run, rewrite_fn=fake_rewrite, state_dir=tmp_path) == 0

    history = mod.load_history(tmp_path)
    assert len(history) == 2
    assert history[0]["plain_text"] == "第二句测试"
    assert history[1]["plain_text"] == "第一句测试"

    # --history
    assert mod.main(["--history"], run=fake_run, state_dir=tmp_path) == 0
    out = capsys.readouterr().out
    assert "第二句测试" in out and "第一句测试" in out

    # --replay 2（重听第一句）
    assert mod.main(["--replay", "2", "--no-play"], run=fake_run, state_dir=tmp_path) == 0
    assert calls[-1][2:] == ["--audio", history[1]["audio_path"], "--dry-run", "--no-play"]

    # --send 2（发送第一句）
    assert mod.main(["--send", "2"], run=fake_run, state_dir=tmp_path) == 0
    assert calls[-1][2:] == ["--audio", history[1]["audio_path"]]

    # --pick：先 p 2 试听，再输入 1 发送最新那条
    answers = iter(["p 2", "1"])
    assert mod.main(["--pick", "--no-play"], run=fake_run, state_dir=tmp_path, input_fn=lambda _: next(answers)) == 0
    assert calls[-2][2:] == ["--audio", history[1]["audio_path"], "--dry-run", "--no-play"]
    assert calls[-1][2:] == ["--audio", history[0]["audio_path"]]

    # 超出编号范围返回非 0
    assert mod.main(["--send", "99"], run=fake_run, state_dir=tmp_path) == 1

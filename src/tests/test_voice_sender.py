import io
import wave
from types import SimpleNamespace

import pytest

from src.action.voice_sender import (
    MOODS,
    VoiceSender,
    build_fish_tts_payload,
    build_tts_input,
    find_audiotoolbox_index,
    normalize_fish_model,
    normalize_provider,
    parse_fish_reference_id,
    wav_seconds,
)


def _wav(seconds: float) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(24000)
        w.writeframes(b"\0\0" * int(24000 * seconds))
    return buf.getvalue()


DEVICES = (
    "[AudioToolbox @ 0x1] CoreAudio devices:\n"
    "[AudioToolbox @ 0x1] [1]                  BlackHole 2ch, BlackHole2ch_UID\n"
    "[AudioToolbox @ 0x1] [3]           MacBook Pro Speakers, BuiltInSpeakerDevice\n"
)


class FakeRun:
    def __init__(self, fail=None):
        self.calls, self.input, self.fail = [], "MacBook Pro Microphone", fail or set()

    def __call__(self, cmd, **kw):
        self.calls.append(cmd)
        name = cmd[0]
        if name == "SwitchAudioSource" and "-c" in cmd:
            return SimpleNamespace(returncode=0, stdout=self.input + "\n", stderr="")
        if name == "SwitchAudioSource":
            if "switch" in self.fail:
                return SimpleNamespace(returncode=1, stdout="", stderr="")
            self.input = cmd[-1]
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if name == "ffmpeg" and "-list_devices" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr=DEVICES)
        if name == "ffmpeg":
            return SimpleNamespace(returncode=1 if "play" in self.fail else 0, stdout="", stderr="boom")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def _sender(run, keys):
    return VoiceSender(run=run, key=keys.append, sleep=lambda s: None, http=object())


def test_wav_seconds_ignores_placeholder_header_length():
    import struct
    data = bytearray(_wav(3.36))
    data[4:8] = struct.pack("<I", 2147483583)   # 百炼返回的流式占位长度
    i = data.find(b"data")
    data[i + 4:i + 8] = struct.pack("<I", 2147483547)
    assert abs(wav_seconds(bytes(data)) - 3.36) < 0.01


def test_build_input_tag_and_instruction():
    body = build_tts_input("周活动快结束啦", "开心", "vid")
    assert body["text"] == "[excited]周活动快结束啦"
    assert body["instruction"] == "语气开心、轻快"
    assert body["voice"] == "vid"


def test_build_input_mood_without_tag_or_instruction():
    assert build_tts_input("好", "撒娇", "v")["text"] == "好"
    assert "instruction" not in build_tts_input("好", "平静", "v")


def test_unknown_mood_rejected():
    with pytest.raises(ValueError):
        build_tts_input("好", "暴躁", "v")


def test_at_least_five_moods():
    assert len(MOODS) >= 5


def test_find_device_index_by_name():
    assert find_audiotoolbox_index("BlackHole 2ch", FakeRun()) == 1
    assert find_audiotoolbox_index("不存在", FakeRun()) is None


def test_send_sequence_and_restore():
    run, keys = FakeRun(), []
    result = _sender(run, keys).send_wav(_wav(2))
    assert result.success
    assert keys == [True, False]
    play = [c for c in run.calls if c[0] == "ffmpeg" and "-list_devices" not in c][0]
    assert play[play.index("-audio_device_index") + 1] == "1"
    assert run.input == "MacBook Pro Microphone"  # 发完切回原输入


def test_play_failure_still_releases_key_and_restores_input():
    run, keys = FakeRun(fail={"play"}), []
    result = _sender(run, keys).send_wav(_wav(2))
    assert not result.success
    assert keys == [True, False]
    assert run.input == "MacBook Pro Microphone"


def test_switch_failure_never_presses_key():
    run, keys = FakeRun(fail={"switch"}), []
    result = _sender(run, keys).send_wav(_wav(2))
    assert not result.success and keys == []


def test_too_long_rejected_before_touching_anything():
    run, keys = FakeRun(), []
    result = _sender(run, keys).send_wav(_wav(60))
    assert not result.success and keys == [] and run.calls == []


def test_recording_uses_short_buffers_around_playback():
    run = FakeRun()
    events = []

    def execute(cmd, **kwargs):
        if cmd[0] == "ffmpeg" and "-list_devices" not in cmd:
            events.append("play")
        return run(cmd, **kwargs)

    sender = VoiceSender(
        run=execute, key=lambda down: events.append(("key", down)),
        sleep=lambda seconds: events.append(("sleep", seconds)), http=object(),
    )
    assert sender.send_wav(_wav(59)).success
    assert events == [
        ("sleep", 1.0), ("key", True), ("sleep", 0.3),
        "play", ("sleep", 0.15), ("key", False),
    ]


def test_tune_params_and_style_appended():
    body = build_tts_input("好", "撒娇", "v", rate=0.9, volume=60, style="尾音拖长一点")
    assert body["rate"] == 0.9 and body["volume"] == 60
    assert body["instruction"] == "撒娇的语气，声音软软的；尾音拖长一点"
    assert build_tts_input("好", "平静", "v", style="慢一点")["instruction"] == "慢一点"
    assert "rate" not in build_tts_input("好", "平静", "v")


@pytest.mark.parametrize("kw", [{"rate": 2.5}, {"rate": 0.4}, {"volume": 101}])
def test_tune_out_of_range_rejected(kw):
    with pytest.raises(ValueError):
        build_tts_input("好", "平静", "v", **kw)


def test_seed_passed_and_range_checked():
    assert build_tts_input("好", "平静", "v", seed=123)["seed"] == 123
    with pytest.raises(ValueError):
        build_tts_input("好", "平静", "v", seed=70000)


def test_last_pressed_flag():
    run, keys = FakeRun(fail={"play"}), []
    s = _sender(run, keys)
    s.send_wav(_wav(2))
    assert s.last_pressed is True
    run, keys = FakeRun(fail={"switch"}), []
    s = _sender(run, keys)
    s.send_wav(_wav(2))
    assert s.last_pressed is False


def test_last_pressed_reset_when_synthesis_fails():
    s = _sender(FakeRun(), [])
    s.last_pressed = True
    s.synthesize = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("tts down"))
    assert not s.send("好").success
    assert s.last_pressed is False


def test_normalize_provider_and_aliases():
    assert normalize_provider(None) == "dashscope"
    assert normalize_provider("") == "dashscope"
    assert normalize_provider("qwen") == "dashscope"
    assert normalize_provider("FISH") == "fish"
    assert normalize_provider("fish-audio") == "fish"
    with pytest.raises(ValueError):
        normalize_provider("unknown")


def test_parse_fish_reference_id():
    assert parse_fish_reference_id("") is None
    assert parse_fish_reference_id(None) is None
    assert parse_fish_reference_id("vid1") == "vid1"
    assert parse_fish_reference_id("vid1, vid2 ") == ["vid1", "vid2"]
    assert parse_fish_reference_id(["v1", "v2"]) == ["v1", "v2"]


def test_build_fish_payload_preserves_drama3_cues_and_speaker_tags():
    raw = "[bright, showing off] 这就是书房！<whisper>别告诉房东。</whisper>"
    p = build_fish_tts_payload(raw, mood="撒娇", voice_id="v1", rate=1.1, temperature=1.0, top_p=0.9)
    assert p["text"] == raw  # 已有 [..] 开头时不重复包裹
    assert p["reference_id"] == "v1"
    assert p["format"] == "wav"
    assert p["prosody"] == {"speed": 1.1}
    assert p["temperature"] == 1.0 and p["top_p"] == 0.9

    multi = "<|speaker:0|>[sighs] 你好\n<|speaker:1|>[calm] 嗯"
    p2 = build_fish_tts_payload(multi, mood="开心", voice_id="v0,v1")
    assert p2["text"] == multi
    assert p2["reference_id"] == ["v0", "v1"]


def test_build_fish_payload_adds_mood_and_style_for_plain_text():
    p = build_fish_tts_payload("大宝，讨厌", mood="撒娇", style="尾音拖长一点", volume=-3.0, seed=123)
    assert p["text"] == "[撒娇的语气，声音软软的；尾音拖长一点] 大宝，讨厌"
    assert p["prosody"] == {"volume": -3.0}
    assert "seed" not in p
    assert "reference_id" not in p


@pytest.mark.parametrize("kw", [{"rate": 2.5}, {"volume": 30}, {"temperature": 1.5}, {"top_p": -0.1}])
def test_build_fish_payload_out_of_range_rejected(kw):
    with pytest.raises(ValueError):
        build_fish_tts_payload("你好", **kw)


def test_voice_sender_fish_synthesize_request_and_response(monkeypatch):
    monkeypatch.setenv("FISH_API_KEY", "fk-test")
    monkeypatch.setenv("FISH_API_BASE", "https://api.fish.audio/")
    monkeypatch.setenv("FISH_TTS_MODEL", "drama-3")
    monkeypatch.setenv("FISH_VOICE_ID", "voice-abc")

    wav_bytes = _wav(1.5)
    captured = {}

    class FakeHttp:
        def post(self, url, json, headers):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return SimpleNamespace(status_code=200, content=wav_bytes, text="")

    sender = VoiceSender(run=FakeRun(), key=lambda _: None, sleep=lambda _: None, http=FakeHttp(), provider="fish")
    out = sender.synthesize("[warm] 你好呀", temperature=1.0, top_p=0.9)
    assert out == wav_bytes
    assert captured["url"] == "https://api.fish.audio/v1/tts"
    assert captured["headers"]["Authorization"] == "Bearer fk-test"
    assert captured["headers"]["model"] == "drama-3"
    assert captured["json"]["reference_id"] == "voice-abc"
    assert captured["json"]["text"] == "[warm] 你好呀"


def test_voice_sender_fish_missing_key_raises(monkeypatch):
    monkeypatch.delenv("FISH_API_KEY", raising=False)
    sender = VoiceSender(run=FakeRun(), key=lambda _: None, sleep=lambda _: None, http=object(), provider="fish")
    with pytest.raises(RuntimeError, match="FISH_API_KEY"):
        sender.synthesize("你好")


def test_normalize_fish_model_and_aliases():
    assert normalize_fish_model(None) == "drama-3"
    assert normalize_fish_model("") == "drama-3"
    assert normalize_fish_model("drama3") == "drama-3"
    assert normalize_fish_model("s3") == "s3-pro"
    assert normalize_fish_model("S3Pro") == "s3-pro"
    assert normalize_fish_model("s3-free") == "s3-pro-free"
    with pytest.raises(ValueError, match="未知 Fish Audio 模型"):
        normalize_fish_model("drama-99")


def test_voice_sender_fish_supports_s3_pro_header(monkeypatch):
    monkeypatch.setenv("FISH_API_KEY", "fk-test")
    wav_bytes = _wav(1.0)
    captured = {}

    class FakeHttp:
        def post(self, url, json, headers):
            captured["headers"] = headers
            return SimpleNamespace(status_code=200, content=wav_bytes, text="")

    sender = VoiceSender(
        run=FakeRun(), key=lambda _: None, sleep=lambda _: None,
        http=FakeHttp(), provider="fish", model="s3",
    )
    assert sender.fish_model == "s3-pro"
    assert sender.synthesize("你好") == wav_bytes
    assert captured["headers"]["model"] == "s3-pro"


def test_send_voice_cli_fish_dry_run_with_file_and_out(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    script_path = Path(__file__).resolve().parents[2] / "scripts" / "send_voice.py"
    spec = importlib.util.spec_from_file_location("send_voice_cli", script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    script_file = tmp_path / "line.txt"
    script_file.write_text("[bright] 你好呀", encoding="utf-8")
    out_wav = tmp_path / "out.wav"
    wav_bytes = _wav(1.0)
    calls = {}

    class DummySender:
        def __init__(self, provider=None, model=None, voice_id=None):
            calls["init"] = (provider, model, voice_id)
            self.fish_model = model or "drama-3"
            self.model = model or ""

        def synthesize(self, text, mood, **tune):
            calls["synth"] = (text, mood, tune)
            return wav_bytes

    monkeypatch.setattr(mod, "VoiceSender", DummySender)
    rc = mod.main([
        "--file", str(script_file),
        "--provider", "fish",
        "--model", "drama-3",
        "--voice", "v1,v2",
        "--temperature", "1.0",
        "--top-p", "0.9",
        "--dry-run",
        "--no-play",
        "-o", str(out_wav),
    ])
    assert rc == 0
    assert out_wav.read_bytes() == wav_bytes
    assert calls["init"] == ("fish", "drama-3", "v1,v2")
    assert calls["synth"] == ("[bright] 你好呀", "平静", {"temperature": 1.0, "top_p": 0.9})


def test_send_voice_cli_fish_compare_saves_both_models(tmp_path, monkeypatch):
    import importlib.util
    from pathlib import Path

    script_path = Path(__file__).resolve().parents[2] / "scripts" / "send_voice.py"
    spec = importlib.util.spec_from_file_location("send_voice_cli_cmp", script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    out_dir = tmp_path / "ab"
    out_file = tmp_path / "sample.wav"
    seen_models = []

    class DummySender:
        def __init__(self, provider=None, model=None, voice_id=None):
            self.fish_model = model or "drama-3"
            self.model = model or ""
            seen_models.append(self.fish_model)

        def synthesize(self, text, mood, **tune):
            return _wav(1.0 if self.fish_model == "drama-3" else 1.5)

    monkeypatch.setattr(mod, "VoiceSender", DummySender)

    rc1 = mod.main(["你好呀", "--provider", "fish", "--compare", "--dry-run", "--no-play", "-o", str(out_dir)])
    assert rc1 == 0
    assert seen_models == ["drama-3", "s3-pro"]
    assert (out_dir / "drama-3.wav").exists()
    assert (out_dir / "s3-pro.wav").exists()

    seen_models.clear()
    rc2 = mod.main(["你好呀", "--provider", "fish", "--model", "drama3,s3", "--dry-run", "--no-play", "-o", str(out_file)])
    assert rc2 == 0
    assert seen_models == ["drama-3", "s3-pro"]
    assert (tmp_path / "sample_drama-3.wav").exists()
    assert (tmp_path / "sample_s3-pro.wav").exists()


def test_send_voice_cli_compare_requires_dry_run_and_fish():
    import importlib.util
    from pathlib import Path

    script_path = Path(__file__).resolve().parents[2] / "scripts" / "send_voice.py"
    spec = importlib.util.spec_from_file_location("send_voice_cli_err", script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    with pytest.raises(SystemExit):
        mod.main(["你好", "--provider", "fish", "--compare"])
    with pytest.raises(SystemExit):
        mod.main(["你好", "--provider", "dashscope", "--compare", "--dry-run"])


def test_send_voice_cli_dry_run_prints_audio_path_without_out(tmp_path, monkeypatch, capsys):
    import importlib.util
    from pathlib import Path

    script_path = Path(__file__).resolve().parents[2] / "scripts" / "send_voice.py"
    spec = importlib.util.spec_from_file_location("send_voice_cli_path", script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    target_wav = tmp_path / "kept.wav"

    class DummySender:
        def __init__(self, provider=None, model=None, voice_id=None):
            self.fish_model = model or "s3-pro"
            self.model = model or ""

        def synthesize(self, text, mood, **tune):
            return _wav(1.2)

    monkeypatch.setattr(mod, "VoiceSender", DummySender)
    monkeypatch.setattr(mod, "_default_dry_run_path", lambda provider, model_name: target_wav)
    rc = mod.main(["你好", "--provider", "fish", "--model", "s3-pro", "--dry-run", "--no-play"])
    assert rc == 0
    assert target_wav.exists()
    out = capsys.readouterr().out
    assert str(target_wav) in out


def test_send_voice_cli_audio_dry_run_and_send(tmp_path, monkeypatch, capsys):
    import importlib.util
    from pathlib import Path
    from src.models.base import ActionResult

    script_path = Path(__file__).resolve().parents[2] / "scripts" / "send_voice.py"
    spec = importlib.util.spec_from_file_location("send_voice_cli_audio", script_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    wav_file = tmp_path / "ready.wav"
    wav_bytes = _wav(1.5)
    wav_file.write_bytes(wav_bytes)

    played = []
    monkeypatch.setattr(mod.subprocess, "run", lambda cmd, **kw: played.append(cmd))
    rc_play = mod.main(["--audio", str(wav_file), "--dry-run"])
    assert rc_play == 0
    assert played == [["afplay", str(wav_file.resolve())]]
    assert str(wav_file.resolve()) in capsys.readouterr().out

    sent_payloads = []

    class DummySender:
        def send_wav(self, data):
            sent_payloads.append(data)
            return ActionResult(success=True)

    monkeypatch.setattr(mod, "VoiceSender", DummySender)
    rc_send = mod.main(["--audio", str(wav_file)])
    assert rc_send == 0
    assert sent_payloads == [wav_bytes]

    with pytest.raises(SystemExit):
        mod.main(["你好", "--audio", str(wav_file)])
    with pytest.raises(SystemExit):
        mod.main(["--audio", str(wav_file), "--rate", "1.2"])

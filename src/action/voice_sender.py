"""发送微信语音条：TTS 合成（百炼千问 / Fish Audio）→ 播放到 BlackHole → 按住右 Option 让微信录音 → 松开发送。

链路验证与原理见 docs/sound-record.md。只发到微信**当前打开的聊天窗口**，不切换会话。

配置（.env）：
    TTS_PROVIDER                             合成引擎：dashscope（默认，千问/百炼）或 fish（Fish Audio）
    DASHSCOPE_API_KEY / DASHSCOPE_BASE_URL   百炼鉴权与业务空间地址
    TTS_MODEL / TTS_VOICE_ID                 百炼复刻声音绑定的模型与 voice_id
    FISH_API_KEY / FISH_API_BASE             Fish Audio 鉴权与 API 地址（默认 https://api.fish.audio）
    FISH_TTS_MODEL / FISH_VOICE_ID           Fish Audio 模型（默认 drama-3，也支持 s3-pro / s3-pro-free）与音色 ID（可选，多角色用逗号分隔）
    VOICE_INPUT_DEVICE                       虚拟声卡名，默认 "BlackHole 2ch"
"""

import io
import logging
import os
import re
import subprocess  # nosec B404
import tempfile
import time
import wave
from pathlib import Path
from typing import Callable, Optional, Union

import httpx

from src.models.base import ActionResult

_logger = logging.getLogger("src.voice_sender")

# 心情 → (控制类标签, instruction)。标签写在文本开头，instruction 放在请求 input 里。
MOODS: dict[str, tuple[Optional[str], Optional[str]]] = {
    "平静": (None, None),
    "开心": ("[excited]", "语气开心、轻快"),
    "撒娇": (None, "撒娇的语气，声音软软的"),
    "调皮": ("[mischievously]", "调皮、俏皮的语气"),
    "好奇": ("[curious]", "好奇地问"),
    "惊讶": ("[amazed]", "惊讶的语气"),
    "难过": ("[sad]", "有点难过、低落"),
    "生气": ("[angry]", "有点生气，但不凶"),
    "疲惫": ("[tired]", "有气无力、很累"),
    "安慰": ("[empathetic]", "温柔地安慰对方"),
    "不情愿": ("[reluctantly]", "不太情愿的语气"),
    "悄悄话": ("[whispers]", "小声说悄悄话"),
}
DEFAULT_MOOD = "平静"
MAX_SECONDS = 60.0          # 微信单条语音上限
PRE_ROLL = 0.3              # 给微信开始录音留出短缓冲
POST_ROLL = 0.15            # 给虚拟声卡播放尾部留出短缓冲
RIGHT_OPTION_KEYCODE = 61
_NX_DEVICERALTKEYMASK = 0x40  # 右 Alt 的设备位；微信只认右 Option


# 可调参数 → 取值范围（百炼 HTTP 接口文档）
RANGES = {"rate": (0.5, 2.0), "volume": (0, 100), "seed": (0, 65535)}

TTS_PROVIDERS = ("dashscope", "fish")
_PROVIDER_ALIASES = {
    "qwen": "dashscope",
    "aliyun": "dashscope",
    "fish_audio": "fish",
    "fish-audio": "fish",
}
DEFAULT_FISH_BASE_URL = "https://api.fish.audio"
DEFAULT_FISH_MODEL = "drama-3"
FISH_MODELS = ("drama-3", "s3-pro", "s3-pro-free", "s2.1-pro", "s2.1-pro-free", "s2-pro", "s1")
FISH_COMPARE_MODELS = ("drama-3", "s3-pro")
_FISH_MODEL_ALIASES = {
    "drama3": "drama-3",
    "s3": "s3-pro",
    "s3pro": "s3-pro",
    "s3-free": "s3-pro-free",
    "s3pro-free": "s3-pro-free",
    "s2.1": "s2.1-pro",
    "s2.1pro": "s2.1-pro",
    "s2": "s2-pro",
    "s2pro": "s2-pro",
}
FISH_RANGES = {
    "rate": (0.5, 2.0),
    "volume": (-20.0, 20.0),
    "temperature": (0.0, 1.0),
    "top_p": (0.0, 1.0),
}


def normalize_provider(raw: Optional[str]) -> str:
    """规范化 TTS 引擎名；空值默认 dashscope（千问/百炼）。"""
    name = (raw or "dashscope").strip().lower()
    name = _PROVIDER_ALIASES.get(name, name)
    if name not in TTS_PROVIDERS:
        raise ValueError(f"未知 TTS 引擎「{raw}」，可选：{'、'.join(TTS_PROVIDERS)}")
    return name


def normalize_fish_model(raw: Optional[str]) -> str:
    """规范化 Fish Audio 模型名并校验，避免拼错后被服务端静默回退到 s3-pro。"""
    name = (raw or DEFAULT_FISH_MODEL).strip().lower()
    name = _FISH_MODEL_ALIASES.get(name, name)
    if name not in FISH_MODELS:
        raise ValueError(f"未知 Fish Audio 模型「{raw}」，可选：{'、'.join(FISH_MODELS)}")
    return name


def parse_fish_reference_id(voice_id: Union[str, list[str], None]) -> Union[str, list[str], None]:
    """解析 Fish Audio 的 reference_id：单音色返回字符串，逗号分隔多音色返回列表，空值返回 None。"""
    if voice_id is None:
        return None
    if isinstance(voice_id, list):
        items = [str(v).strip() for v in voice_id if str(v).strip()]
        return items or None
    items = [v.strip() for v in str(voice_id).split(",") if v.strip()]
    if not items:
        return None
    return items[0] if len(items) == 1 else items


def build_fish_tts_payload(
    text: str,
    mood: str = DEFAULT_MOOD,
    voice_id: Union[str, list[str], None] = None,
    rate: Optional[float] = None,
    volume: Optional[float] = None,
    style: Optional[str] = None,
    temperature: Optional[float] = None,
    top_p: Optional[float] = None,
    **ignored,
) -> dict:
    """组装 Fish Audio POST /v1/tts 请求体。

    若文本已包含 Drama 3 开头的 `[...]` 导演指令或 `<|speaker:` 多角色标记，则原样透传；
    否则当指定了非平静 mood 或 style 时，在句首自动拼入一条自然语言 `[...]` 指令。
    """
    del ignored  # 兼容百炼专属参数（如 seed）
    if mood not in MOODS:
        raise ValueError(f"未知心情「{mood}」，可选：{'、'.join(MOODS)}")
    _, mood_instruction = MOODS[mood]
    direction = "；".join(x for x in (mood_instruction, style) if x)
    stripped = text.lstrip()
    if direction and not stripped.startswith("[") and not stripped.startswith("<|speaker:"):
        final_text = f"[{direction}] {text}"
    else:
        final_text = text

    payload: dict = {"text": final_text, "format": "wav", "sample_rate": 24000}
    ref_id = parse_fish_reference_id(voice_id)
    if ref_id is not None:
        payload["reference_id"] = ref_id

    prosody: dict = {}
    if rate is not None:
        lo, hi = FISH_RANGES["rate"]
        if not lo <= rate <= hi:
            raise ValueError(f"rate 取值范围 {lo}–{hi}，当前 {rate}")
        prosody["speed"] = rate
    if volume is not None:
        lo, hi = FISH_RANGES["volume"]
        if not lo <= volume <= hi:
            raise ValueError(f"volume(dB) 取值范围 {lo}–{hi}，当前 {volume}")
        prosody["volume"] = volume
    if prosody:
        payload["prosody"] = prosody

    for name, value in (("temperature", temperature), ("top_p", top_p)):
        if value is None:
            continue
        lo, hi = FISH_RANGES[name]
        if not lo <= value <= hi:
            raise ValueError(f"{name} 取值范围 {lo}–{hi}，当前 {value}")
        payload[name] = value
    return payload


def build_tts_input(
    text: str, mood: str, voice_id: str,
    rate: Optional[float] = None, volume: Optional[int] = None, style: Optional[str] = None,
    seed: Optional[int] = None,
) -> dict:
    """组装合成请求的 input：控制类标签加在文本开头，instruction = 心情语气 + style。"""
    if mood not in MOODS:
        raise ValueError(f"未知心情「{mood}」，可选：{'、'.join(MOODS)}")
    tag, instruction = MOODS[mood]
    body = {"text": f"{tag}{text}" if tag else text, "voice": voice_id, "format": "wav", "sample_rate": 24000}
    instruction = "；".join(x for x in (instruction, style) if x)
    if instruction:
        body["instruction"] = instruction
    for name, value in (("rate", rate), ("volume", volume), ("seed", seed)):
        if value is None:
            continue
        lo, hi = RANGES[name]
        if not lo <= value <= hi:
            raise ValueError(f"{name} 取值范围 {lo}–{hi}，当前 {value}")
        body[name] = value
    return body


def wav_seconds(data: bytes) -> float:
    """按实际字节数算时长：百炼返回的 wav 头里长度字段是流式占位值（约 2GB），不能用 getnframes()。"""
    with wave.open(io.BytesIO(data)) as w:
        bytes_per_sec = w.getframerate() * w.getnchannels() * w.getsampwidth()
    start = data.find(b"data") + 8
    return max(0, len(data) - start) / float(bytes_per_sec)


def find_audiotoolbox_index(device_name: str, run: Callable = subprocess.run) -> Optional[int]:
    """按设备名查 ffmpeg audiotoolbox 输出设备序号（新增或拔出设备后序号会变，不能写死）。"""
    out = run(
        ["ffmpeg", "-hide_banner", "-f", "lavfi", "-i", "anullsrc", "-t", "0.05",
         "-f", "audiotoolbox", "-list_devices", "true", "-"],
        capture_output=True, text=True, timeout=15,
    )
    for line in (out.stderr or "").splitlines():
        m = re.search(r"\[(\d+)\]\s+(.+?),", line)
        if m and m.group(2).strip() == device_name:
            return int(m.group(1))
    return None


def post_right_option(down: bool) -> None:
    import Quartz as Q
    ev = Q.CGEventCreateKeyboardEvent(None, RIGHT_OPTION_KEYCODE, down)
    Q.CGEventSetType(ev, Q.kCGEventFlagsChanged)
    Q.CGEventSetFlags(ev, (Q.kCGEventFlagMaskAlternate | _NX_DEVICERALTKEYMASK) if down else 0)
    Q.CGEventPost(Q.kCGHIDEventTap, ev)


class VoiceSender:
    def __init__(
        self,
        run: Callable = subprocess.run,
        key: Callable[[bool], None] = post_right_option,
        sleep: Callable[[float], None] = time.sleep,
        http: Optional[httpx.Client] = None,
        provider: Optional[str] = None,
        model: Optional[str] = None,
        voice_id: Optional[Union[str, list[str]]] = None,
    ):
        self.provider = normalize_provider(provider or os.environ.get("TTS_PROVIDER", "dashscope"))
        self.api_key = os.environ.get("DASHSCOPE_API_KEY", "")
        base = os.environ.get("DASHSCOPE_BASE_URL", "https://dashscope.aliyuncs.com/compatible-mode/v1")
        self.tts_url = base.split("/compatible-mode")[0] + "/api/v1/services/audio/tts/SpeechSynthesizer"
        self.model = os.environ.get("TTS_MODEL", "")
        self.voice_id = os.environ.get("TTS_VOICE_ID", "")

        self.fish_api_key = os.environ.get("FISH_API_KEY", "")
        fish_base = os.environ.get("FISH_API_BASE", DEFAULT_FISH_BASE_URL).rstrip("/")
        self.fish_tts_url = f"{fish_base}/v1/tts"
        self.fish_model = os.environ.get("FISH_TTS_MODEL", DEFAULT_FISH_MODEL)
        self.fish_voice_id: Union[str, list[str], None] = os.environ.get("FISH_VOICE_ID", "")

        if self.provider == "fish":
            self.fish_model = normalize_fish_model(model if model is not None else self.fish_model)
            if voice_id is not None:
                self.fish_voice_id = voice_id
        else:
            if model is not None:
                self.model = model
            if voice_id is not None:
                self.voice_id = str(voice_id)

        self.device = os.environ.get("VOICE_INPUT_DEVICE", "BlackHole 2ch")
        self.run, self.key, self.sleep = run, key, sleep
        # 上一次 send_wav 是否已按下右 Option：按下后再失败，微信会把已录的部分发出去，调用方不能再补文字
        self.last_pressed = False
        # 与项目现有百炼客户端一致：百炼不走本地代理；Fish Audio 允许走系统代理
        self.http = http or httpx.Client(transport=httpx.HTTPTransport(proxy=None), timeout=60)
        self._fish_http = http

    # ---- 合成 ----
    def synthesize(self, text: str, mood: str = DEFAULT_MOOD, **tune) -> bytes:
        """tune：百炼支持 rate / volume / style / seed；Fish Audio 支持 rate / volume(dB) / style / temperature / top_p。"""
        if self.provider == "fish":
            return self._synthesize_fish(text, mood, **tune)
        return self._synthesize_dashscope(text, mood, **tune)

    def _synthesize_dashscope(self, text: str, mood: str = DEFAULT_MOOD, **tune) -> bytes:
        if not (self.api_key and self.model and self.voice_id):
            raise RuntimeError("缺少配置：DASHSCOPE_API_KEY / TTS_MODEL / TTS_VOICE_ID")
        r = self.http.post(
            self.tts_url,
            json={"model": self.model, "input": build_tts_input(text, mood, self.voice_id, **tune)},
            headers={"Authorization": f"Bearer {self.api_key}"},
        )
        if r.status_code != 200:
            raise RuntimeError(f"TTS HTTP {r.status_code}: {r.text[:300]}")
        url = r.json()["output"]["audio"]["url"]
        data = self.http.get(url).content  # OSS 签名链接：不能带 Authorization 头
        if data[:4] != b"RIFF":
            raise RuntimeError(f"下载的音频不是 wav: {data[:120]!r}")
        return data

    def _synthesize_fish(self, text: str, mood: str = DEFAULT_MOOD, **tune) -> bytes:
        if not self.fish_api_key:
            raise RuntimeError("缺少配置：FISH_API_KEY")
        payload = build_fish_tts_payload(text, mood=mood, voice_id=self.fish_voice_id, **tune)
        client = self._fish_http
        if client is None:
            client = httpx.Client(timeout=120)
            self._fish_http = client
        r = client.post(
            self.fish_tts_url,
            json=payload,
            headers={
                "Authorization": f"Bearer {self.fish_api_key}",
                "Content-Type": "application/json",
                "model": self.fish_model,
            },
        )
        if r.status_code != 200:
            raise RuntimeError(f"Fish Audio TTS HTTP {r.status_code}: {r.text[:300]}")
        data = r.content
        if data[:4] != b"RIFF":
            raise RuntimeError(f"Fish Audio 返回的音频不是 wav: {data[:120]!r}")
        return data

    # ---- 发送 ----
    def _current_input(self) -> str:
        return self.run(["SwitchAudioSource", "-c", "-t", "input"],
                        capture_output=True, text=True, timeout=5).stdout.strip()

    def _set_input(self, name: str) -> bool:
        return self.run(["SwitchAudioSource", "-t", "input", "-s", name],
                        capture_output=True, text=True, timeout=5).returncode == 0

    def send_wav(self, data: bytes) -> ActionResult:
        """把 wav 作为语音条发到微信当前聊天窗口。"""
        self.last_pressed = False
        seconds = wav_seconds(data)
        if seconds > MAX_SECONDS - PRE_ROLL - POST_ROLL:
            return ActionResult(success=False, error=f"语音 {seconds:.1f}s 太长，微信单条上限 60s")
        index = find_audiotoolbox_index(self.device, self.run)
        if index is None:
            return ActionResult(success=False, error=f"找不到音频设备「{self.device}」，请确认已安装 BlackHole")
        original = self._current_input()
        with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
            f.write(data)
            wav_path = f.name
        pressed = False
        try:
            if self.run(["osascript", "-e", 'tell application "WeChat" to activate'],
                        capture_output=True, text=True, timeout=5).returncode != 0:
                return ActionResult(success=False, error="激活微信失败")
            self.sleep(1.0)
            if not self._set_input(self.device):
                return ActionResult(success=False, error=f"切换输入设备到「{self.device}」失败")
            self.key(True)
            pressed = self.last_pressed = True
            self.sleep(PRE_ROLL)
            play = self.run(
                ["ffmpeg", "-hide_banner", "-loglevel", "error", "-re", "-i", wav_path,
                 "-f", "audiotoolbox", "-audio_device_index", str(index), "-"],
                capture_output=True, text=True, timeout=seconds + 15,
            )
            self.sleep(POST_ROLL)
            if play.returncode != 0:
                # 已经在录音：松开会把空白/半截语音发出去，这里仍需松开，由调用方知晓失败
                return ActionResult(success=False, error=f"播放失败: {play.stderr.strip()[:200]}")
            return ActionResult(success=True)
        finally:
            if pressed:
                self.key(False)
            if original:
                self._set_input(original)
            Path(wav_path).unlink(missing_ok=True)

    def send(self, text: str, mood: str = DEFAULT_MOOD, **tune) -> ActionResult:
        self.last_pressed = False
        try:
            data = self.synthesize(text, mood, **tune)
        except Exception as e:
            _logger.error("[VoiceSender] 合成失败: %s", e)
            return ActionResult(success=False, error=f"合成失败: {e}")
        result = self.send_wav(data)
        if result.success:
            result.sent_text = text
        _logger.info("[VoiceSender] provider=%s mood=%s tune=%s text=%r success=%s error=%s",
                     self.provider, mood, tune, text, result.success, result.error)
        return result

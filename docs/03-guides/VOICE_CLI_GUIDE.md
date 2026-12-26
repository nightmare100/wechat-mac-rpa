# 语音命令行工具速查（`send_voice.py` / `say_voice.py`）

所有命令均在 `wechat-mac-rpa/` 目录下执行。  
**发送到微信前**：请先在 Mac 微信中打开目标聊天窗口，发送期间不要碰键盘鼠标。

---

## 一、日常推荐：`scripts/say_voice.py`（先听后发，两步闭环）

给一句普通大白话 → 自动调 DeepSeek 润色语气并定语速 → Fish Audio `s3-pro` 试听并记住为「上一条」→ 满意后一键发出。

```bash
# 1. 生成并试听（不发微信，自动保存路径并记为上一条）
.venv/bin/python scripts/say_voice.py "快看快看，我这一发就出金了"

# 可附带语气/节奏提示，或手动指定语速/模型
.venv/bin/python scripts/say_voice.py "别难过啦，下次肯定能抽到" --hint "温柔安慰，慢一点"
.venv/bin/python scripts/say_voice.py "陪我玩一会儿嘛" --model drama-3 --rate 1.1

# 2. 听着满意，直接发送上一条到微信当前窗口（不重复合成计费）
.venv/bin/python scripts/say_voice.py --send-last

# 3. 查看历史列表 / 交互选发 / 按编号直接发送或重听（#1 为最新，保留最近 50 条）
.venv/bin/python scripts/say_voice.py --history
.venv/bin/python scripts/say_voice.py --pick        # 交互选择：输 2 直接发送，输 p 2 试听，q 退出
.venv/bin/python scripts/say_voice.py --send 2
.venv/bin/python scripts/say_voice.py --replay 2
.venv/bin/python scripts/say_voice.py --replay-last
.venv/bin/python scripts/say_voice.py --show-last

# 直接试听或发送本地音频文件
.venv/bin/python scripts/say_voice.py --audio ../sound_test/demo.wav --dry-run
.venv/bin/python scripts/say_voice.py --audio ../sound_test/demo.wav
```

---

## 二、底层控制：`scripts/send_voice.py` 核心命令

### 1. Fish Audio 试听与保存（`--dry-run` 只播不发，终端会打印并保留 wav 路径）

```bash
# s3-pro 试听（推荐：自然、快、低成本）
.venv/bin/python scripts/send_voice.py "[温柔自然，带点笑意] 收到啦，马上上线。" --provider fish --model s3-pro --rate 1.12 --dry-run

# drama-3 试听（偏表演感，可调采样温度）
.venv/bin/python scripts/send_voice.py "[撒娇软萌] 陪我玩一会儿嘛，<soft>就一会儿</soft>好不好。" --provider fish --model drama-3 --temperature 1.0 --top-p 0.9 --dry-run

# 免费模型测试
.venv/bin/python scripts/send_voice.py "测试一下免费模型" --provider fish --model s3-pro-free --dry-run

# 只保存到指定文件，不播放
.venv/bin/python scripts/send_voice.py "你好呀" --provider fish --model s3-pro --dry-run --no-play -o ../sound_test/out.wav

# 从文本文件读取长脚本
.venv/bin/python scripts/send_voice.py --file script.txt --provider fish --model s3-pro --dry-run
```

### 2. 双模型对比（必须配合 `--dry-run`）

```bash
# 一键对比 drama-3 与 s3-pro（依次播放并打印各自文件路径）
.venv/bin/python scripts/send_voice.py "[调皮打趣] 就你这操作，还好意思说带我飞呢。" --provider fish --compare --dry-run

# 对比并输出到目录（自动生成 drama-3.wav、s3-pro.wav）
.venv/bin/python scripts/send_voice.py "你好呀" --provider fish --compare --dry-run --no-play -o ../sound_test/ab

# 逗号指定多个模型（自动派生 out_drama-3.wav、out_s3-pro.wav）
.venv/bin/python scripts/send_voice.py "你好呀" --provider fish --model drama-3,s3-pro --dry-run -o ../sound_test/out.wav
```

### 3. 直接使用已有音频（跳过 TTS 合成）

```bash
# 试听已有音频（输出绝对路径与时长）
.venv/bin/python scripts/send_voice.py --audio /tmp/send_voice/xxx.wav --dry-run

# 直接发送到微信当前聊天窗口（非 wav 自动经 ffmpeg 转码）
.venv/bin/python scripts/send_voice.py --audio /tmp/send_voice/xxx.wav
```

### 4. 直接合成并发送到微信（不加 `--dry-run`）

```bash
# Fish Audio 合成并发送
.venv/bin/python scripts/send_voice.py "[温柔自然] 收到啦，马上上线。" --provider fish --model s3-pro --rate 1.12

# 百炼千问（默认引擎）合成并发送
.venv/bin/python scripts/send_voice.py "周活动快结束啦" --mood 开心 --rate 1.1 --style "尾音上扬"

# 百炼千问仅试听
.venv/bin/python scripts/send_voice.py "大宝，讨厌" --provider dashscope --mood 撒娇 --rate 0.9 --dry-run
```

---

## 三、常用参数速查

| 参数 | 适用脚本 | 说明 |
| --- | --- | --- |
| `--provider fish\|dashscope` | `send_voice.py` | TTS 引擎，默认读 `.env` 的 `TTS_PROVIDER`（未配为 `dashscope`） |
| `--model` | 两者 | Fish 支持 `s3-pro` / `drama-3` / `s3-pro-free`（别名 `s3` / `drama3` / `s3-free`）；`send_voice.py` 支持逗号多模型 |
| `--compare` | `send_voice.py` | 仅 Fish + `--dry-run`：同时跑 `drama-3` 和 `s3-pro` 对比 |
| `--rate` | 两者 | 语速 `0.5–2.0`（`s3-pro` 真人舒适带推荐 `1.00–1.16`） |
| `--temperature` / `--top-p` | `send_voice.py` | 仅 Fish：`0.0–1.0`，调高（如 `0.9 / 0.88`）可减轻播音腔 |
| `--audio <路径>` | 两者 | 直接使用本地音频，跳过 TTS 合成 |
| `--dry-run` | 两者 | 只合成/播放不发微信；未指定 `-o` 时默认保留在 `/tmp/send_voice/` 并打印路径 |
| `-o <路径>` / `--no-play` | 两者 | 指定保存路径 / 只保存不播放 |
| `--list` | `send_voice.py` | 查看内置可选 `--mood` 列表 |

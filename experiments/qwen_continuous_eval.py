"""Qwen Realtime 连续视觉流评测（真实语音提问 + 合成画面）。

目的
----
用「真实的中文语音问题（Windows SAPI TTS 合成，16 kHz PCM16，100 ms 实时分块）」
而不是 send_text，配合纯本地合成的测试画面，比较单帧基线与 1/4/8/10 fps 连续
``input_image_buffer.append`` 下的识别准确率、首响应时延、总时延、Token/费用与错误。

与 ``qwen_frame_rate_probe.py`` 的区别：后者只验证协议层能否追加图像（静音 +
send_text），本的每次运行都会真正送入语音问题，并记录 ASR 转写、回答文本与
``response.done.usage``（含 video_tokens 明细）。

设计要点（已实测得到的协议约束）
--------------------------------
1. 图像缓冲区随音频提交一起提交（``input_audio_buffer.commit`` / VAD 自动提交）。
   在 ``speech_started`` 之前发送的图像可能不属于本轮；单帧基线必须在
   ``speech_started`` 之后再送 1 帧；连续流则从首段音频开始持续送帧。
2. 首个事件必须是 audio append，之后才能发 image append（官方文档要求）。
3. TTS 在问号处有约 0.9 s 的句内停顿；默认 450 ms 的 server_vad
   silence_duration_ms 会把一句话切成两轮（见报告「VAD 切分」）。本脚本把
   silence_duration_ms 调到 1500 ms，并在句尾追加 3.5 s 静音。
4. 不修改核心 ``qwen_client.py``；子类只重写 connect() 以发送评测专用的
   instructions / tools=[] / turn_detection。API Key 只在内存里，不写入文件。

用法
----
    python experiments/qwen_continuous_eval.py
    python experiments/qwen_continuous_eval.py --conditions single,1,4,8,10 --trials num_42,color_red
    python experiments/qwen_continuous_eval.py --skip-tts   # 复用已有 wav（默认缺文件才合成）

输出
----
    experiments/qwen_continuous/
      audio/*.wav                 TTS 问题音频（16 kHz mono PCM16）
      frames/*.jpg                纯合成测试画面（1024x640）
      runs.jsonl                  每次尝试一行的原始结果（含 usage / 全部关键 metrics）
      summary.json                按 fps 聚合的统计与费用
      traces/<run_id>.json        完整事件时间线（相对音频 t0）
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import math
import os
import re
import ssl
import statistics
import subprocess
import sys
import time
import wave
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent  # luozi/
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw, ImageFont  # noqa: E402
from websockets.asyncio.client import connect  # noqa: E402

from qwen_client import DEFAULT_BASE, MODEL, QwenRealtime  # noqa: E402
from server import load_api_key  # noqa: E402

OUT_DIR = HERE / "qwen_continuous"
AUDIO_DIR = OUT_DIR / "audio"
FRAMES_DIR = OUT_DIR / "frames"
TRACE_DIR = OUT_DIR / "traces"
TZ = timezone(timedelta(hours=8))

# ---------------------------------------------------------------------------
# 评测配置
# ---------------------------------------------------------------------------

EVAL_INSTRUCTIONS = (
    "你是视觉问答评测助手。你会同时收到用户的实时语音提问和持续更新的屏幕画面。"
    "请只根据最新画面和听到的问题，用简短中文回答；只回答所问的内容，不要解释，不要调用任何工具。"
)

# 从 QwenRealtime.connect() 复制而来的最小 session；仅评测相关字段与生产不同。
SILENCE_MS = 1500  # 生产默认 450ms；TTS 句内停顿约 0.9s，必须调大避免切轮
THRESHOLD = 0.2
PREFIX_PADDING_MS = 300
PRE_SILENCE_MS = 300  # 问题音频前的静音，让 VAD 稳定起音
POST_SILENCE_MS = 3500  # 问题音频后的静音，足够触发 1500ms 的 VAD 结束判定
AUDIO_RATE = 16000
CHUNK_BYTES = AUDIO_RATE * 2 * 100 // 1000  # 100 ms @16k PCM16 = 3200 B

# 帧率档位：("标签", 目标帧率或 None 表示单帧基线)
CONDITIONS: list[tuple[str, float | None]] = [
    ("single", None),
    ("1fps", 1.0),
    ("4fps", 4.0),
    ("8fps", 8.0),
    ("10fps", 10.0),
]
DEFAULT_TRIALS = ["num_42", "num_73", "num_58", "color_red", "color_blue", "color_green"]

# 问题音频（同一问题音频在不同画面/档位间复用；每个 run 都是全新 WebSocket 会话，无会话内记忆）
QUESTIONS = {
    "number": {
        "text": "屏幕上最大的数字是多少？只回答数字。",
        "wav": "number.wav",
    },
    "color": {
        "text": "画面中左边的按钮是什么颜色？只回答颜色。",
        "wav": "color.wav",
    },
}

# 合成画面规格。数字题：中央超大数字 + 两个小号干扰数字（"最大的数字"）。
NUM_TRIALS = {
    "num_42": {"truth": "42", "small": ("7", "19")},
    "num_73": {"truth": "73", "small": ("8", "26")},
    "num_58": {"truth": "58", "small": ("9", "31")},
}
# 颜色题：左右两个带文字的圆角按钮，题目问"左边"的颜色。
COLOR_PALETTE = {
    "red": (220, 50, 47),
    "blue": (30, 110, 220),
    "green": (34, 150, 80),
    "orange": (240, 140, 20),
}
COLOR_CN = {"red": "红色", "blue": "蓝色", "green": "绿色", "orange": "橙色"}
COLOR_TRIALS = {
    "color_red": {"left": "red", "right": "blue"},
    "color_blue": {"left": "blue", "right": "orange"},
    "color_green": {"left": "green", "right": "red"},
}
TRIALS: dict[str, dict[str, Any]] = {}
for _tid, _spec in NUM_TRIALS.items():
    TRIALS[_tid] = {
        "trial_id": _tid,
        "question": "number",
        "truth": _spec["truth"],
        "truth_kind": "number",
        "image_file": f"{_tid}.jpg",
    }
for _tid, _spec in COLOR_TRIALS.items():
    TRIALS[_tid] = {
        "trial_id": _tid,
        "question": "color",
        "truth": COLOR_CN[_spec["left"]],
        "truth_color": _spec["left"],
        "truth_kind": "color",
        "image_file": f"{_tid}.jpg",
    }

# 公开单价：华北2（北京），元 / 百万 Token。
# 来源：https://help.aliyun.com/zh/model-studio/qwen3-8-omni-flash-realtime
# 输入 音频 6；输入 文本/图片/视频 1.5；输出 文本 4.5；输出 音频 12。
PRICING = {
    "source_url": "https://help.aliyun.com/zh/model-studio/qwen3-8-omni-flash-realtime",
    "retrieved": "2026-12-17",
    "currency": "CNY",
    "region": "华北2（北京）",
    "unit": "元/百万 Token",
    "input_audio": 6.0,
    "input_text_image_video": 1.5,
    "output_text": 4.5,
    "output_audio": 12.0,
    "note": "本评测 modalities=['text']，无音频输出；输入转写 qwen3-asr-flash-realtime 的独立计费未计入。",
    "free_quota": "北京地域 100 万 Token 免费额度（以控制台为准），本报告按标价估算、未扣除免费额度。",
}

MAX_WAIT_S = 26.0  # 单次尝试从 t0 起的最长等待
DRAIN_AFTER_DONE_S = 0.4

FONT_ARIAL_BOLD = r"C:\Windows\Fonts\arialbd.ttf"
FONT_MSYH_BOLD = r"C:\Windows\Fonts\msyhbd.ttc"
FONT_MSYH = r"C:\Windows\Fonts\msyh.ttc"


# ---------------------------------------------------------------------------
# 资产：TTS 音频 & 合成画面
# ---------------------------------------------------------------------------


def synth_tts(path: Path, text: str) -> None:
    """用 Windows 自带 System.Speech（Microsoft Huihui Desktop）合成 16k 单声道 PCM16 WAV。"""
    ps = r"""
Add-Type -AssemblyName System.Speech
$s = New-Object System.Speech.Synthesis.SpeechSynthesizer
$s.SelectVoice("Microsoft Huihui Desktop")
$fmt = New-Object System.Speech.AudioFormat.SpeechAudioFormatInfo(16000, [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen, [System.Speech.AudioFormat.AudioChannel]::Mono)
$s.SetOutputToWaveFile("__PATH__", $fmt)
$s.Speak("__TEXT__")
$s.Dispose()
""".replace("__PATH__", str(path)).replace("__TEXT__", text)
    encoded = base64.b64encode(ps.encode("utf-16le")).decode("ascii")
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-EncodedCommand", encoded],
        capture_output=True,
        text=True,
        timeout=90,
    )
    if proc.returncode != 0 or not path.exists() or path.stat().st_size < 1000:
        raise RuntimeError(f"TTS failed for {path.name}: rc={proc.returncode} stderr={proc.stderr[:300]!r}")
    with wave.open(str(path), "rb") as w:
        if (w.getnchannels(), w.getsampwidth(), w.getframerate()) != (1, 2, 16000):
            raise RuntimeError(f"unexpected wav format for {path}: {w.getnchannels()}/{w.getsampwidth()}/{w.getframerate()}")


def ensure_audio(force: bool = False) -> dict[str, Path]:
    AUDIO_DIR.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for qname, spec in QUESTIONS.items():
        path = AUDIO_DIR / spec["wav"]
        if force or not path.exists():
            print(f"[assets] TTS -> {path.name}: {spec['text']}", flush=True)
            synth_tts(path, spec["text"])
        paths[qname] = path
    return paths


def _font(path: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(path, size)


def _number_frame(big: str, small: tuple[str, str]) -> Image.Image:
    img = Image.new("RGB", (1024, 640), (248, 249, 252))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((28, 28, 996, 612), radius=22, outline=(180, 192, 210), width=3, fill=(255, 255, 255))
    d.text((512, 78), "合成测试画面 · 数字", fill=(120, 130, 145), font=_font(FONT_MSYH, 32), anchor="mm")
    d.text((512, 330), big, fill=(16, 20, 28), font=_font(FONT_ARIAL_BOLD, 260), anchor="mm")
    d.text((170, 548), small[0], fill=(120, 132, 150), font=_font(FONT_ARIAL_BOLD, 64), anchor="mm")
    d.text((854, 548), small[1], fill=(120, 132, 150), font=_font(FONT_ARIAL_BOLD, 64), anchor="mm")
    return img


def _color_frame(left: str, right: str) -> Image.Image:
    img = Image.new("RGB", (1024, 640), (248, 249, 252))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((28, 28, 996, 612), radius=22, outline=(180, 192, 210), width=3, fill=(255, 255, 255))
    d.text((512, 88), "合成测试画面 · 按钮", fill=(120, 130, 145), font=_font(FONT_MSYH, 32), anchor="mm")
    for (x0, x1), cname, label in (
        ((150, 470), left, "按钮 A"),
        ((554, 874), right, "按钮 B"),
    ):
        d.rounded_rectangle((x0, 210, x1, 440), radius=30, fill=COLOR_PALETTE[cname], outline=(30, 35, 45), width=4)
        d.text(((x0 + x1) // 2, 325), label, fill=(255, 255, 255), font=_font(FONT_MSYH_BOLD, 56), anchor="mm")
    return img


def ensure_frames(force: bool = False) -> dict[str, Path]:
    FRAMES_DIR.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}
    for tid in NUM_TRIALS:
        spec = NUM_TRIALS[tid]
        img = _number_frame(spec["truth"], spec["small"])
        paths[tid] = _save_jpeg(img, FRAMES_DIR / f"{tid}.jpg", force)
    for tid in COLOR_TRIALS:
        spec = COLOR_TRIALS[tid]
        img = _color_frame(spec["left"], spec["right"])
        paths[tid] = _save_jpeg(img, FRAMES_DIR / f"{tid}.jpg", force)
    return paths


def _save_jpeg(img: Image.Image, path: Path, force: bool) -> Path:
    if force or not path.exists():
        img.save(path, format="JPEG", quality=82)
    if path.stat().st_size > 190 * 1024:
        # 重新以更低质量压缩，满足官方"编码前建议 <190KB"
        img.save(path, format="JPEG", quality=70)
    return path


# ---------------------------------------------------------------------------
# 音频能量分析：找出真正说完最后一个字的 100ms 块（时延基准）
# ---------------------------------------------------------------------------


def _chunk_rms(chunk: bytes) -> float:
    import array

    if not chunk:
        return 0.0
    a = array.array("h")
    a.frombytes(chunk[: len(chunk) - (len(chunk) % 2)])
    if not a:
        return 0.0
    return math.sqrt(sum(x * x for x in a) / len(a))


def load_pcm(path: Path) -> bytes:
    with wave.open(str(path), "rb") as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2 and w.getframerate() == AUDIO_RATE, (
            w.getnchannels(),
            w.getsampwidth(),
            w.getframerate(),
        )
        return w.readframes(w.getnframes())


def prepare_audio(path: Path) -> dict[str, Any]:
    """返回 prepend/问题/append 静音的 PCM、100ms 块、语音能量结束块索引。"""
    pcm = load_pcm(path)
    pre = b"\x00\x00" * (AUDIO_RATE * PRE_SILENCE_MS // 1000)
    post = b"\x00\x00" * (AUDIO_RATE * POST_SILENCE_MS // 1000)
    full = pre + pcm + post
    chunks = [full[i : i + CHUNK_BYTES] for i in range(0, len(full), CHUNK_BYTES)]
    rms = [_chunk_rms(c) for c in chunks]
    peak = max(rms) if rms else 0.0
    thresh = max(120.0, 0.025 * peak)
    speech_idxs = [i for i, r in enumerate(rms) if r > thresh]
    last_speech_idx = speech_idxs[-1] if speech_idxs else None
    first_speech_idx = speech_idxs[0] if speech_idxs else None
    return {
        "chunks": chunks,
        "n_chunks": len(chunks),
        "wav_seconds": round(len(pcm) / (AUDIO_RATE * 2), 3),
        "first_speech_chunk": first_speech_idx,
        "last_speech_chunk": last_speech_idx,
        "planned_speech_end_s": None if last_speech_idx is None else round((last_speech_idx + 1) * 0.1, 3),
        "pre_silence_s": PRE_SILENCE_MS / 1000.0,
        "post_silence_s": POST_SILENCE_MS / 1000.0,
        "peak_chunk_rms": round(peak, 1),
        "energy_threshold": round(thresh, 1),
    }


# ---------------------------------------------------------------------------
# 评测专用客户端：只替换 session 配置，不改 qwen_client.py
# ---------------------------------------------------------------------------


class EvalQwenRealtime(QwenRealtime):
    """与 QwenRealtime 相同的 WebSocket 端点/鉴权，但使用评测专用 session 配置。"""

    def session_payload(self) -> dict[str, Any]:
        return {
            "modalities": ["text"],
            "instructions": EVAL_INSTRUCTIONS,
            "voice": "Tina",
            "input_audio_format": "pcm16",
            "output_audio_format": "pcm16",
            "turn_detection": {
                "type": "server_vad",
                "threshold": THRESHOLD,
                "prefix_padding_ms": PREFIX_PADDING_MS,
                "silence_duration_ms": SILENCE_MS,
                "create_response": True,
                "interrupt_response": True,
            },
            "input_audio_transcription": {"model": "qwen3-asr-flash-realtime"},
            "tools": [],
        }

    async def connect(self) -> None:
        # 与 qwen_client.QwenRealtime.connect 相同的连接参数，仅 session.update 内容不同。
        self._ws = await connect(
            self.url(),
            additional_headers={"Authorization": f"Bearer {self.api_key}"},
            max_size=16 << 20,
            ssl=ssl.create_default_context(),
            ping_interval=20,
            ping_timeout=20,
            close_timeout=3,
        )
        self.connected_at = time.time()
        await self._send({"type": "session.update", "session": self.session_payload()})


# ---------------------------------------------------------------------------
# 评分
# ---------------------------------------------------------------------------

COLOR_WORDS = [
    ("红色", "red"), ("红", "red"), ("red", "red"),
    ("蓝色", "blue"), ("蓝", "blue"), ("blue", "blue"),
    ("绿色", "green"), ("绿", "green"), ("green", "green"),
    ("橙色", "orange"), ("橙", "orange"), ("orange", "orange"),
    ("黄色", "yellow"), ("黄", "yellow"), ("yellow", "yellow"),
    ("紫色", "purple"), ("紫", "purple"), ("purple", "purple"),
    ("黑色", "black"), ("黑", "black"), ("black", "black"),
    ("白色", "white"), ("白", "white"), ("white", "white"),
    ("粉色", "pink"), ("粉", "pink"), ("pink", "pink"),
]


def _first_color(text: str) -> str | None:
    low = text.lower()
    best: tuple[int, str] | None = None
    for word, cname in COLOR_WORDS:
        pos = low.find(word.lower())
        if pos >= 0 and (best is None or pos < best[0]):
            best = (pos, cname)
    return best[1] if best else None


def score_answer(answer: str, trial: dict[str, Any]) -> dict[str, Any]:
    text = (answer or "").strip()
    if trial["truth_kind"] == "number":
        nums = [int(m.replace(",", "")) for m in re.findall(r"\d[\d,]*", text)]
        truth = int(trial["truth"])
        correct = bool(nums) and nums[0] == truth
        return {"correct": correct, "parsed": nums, "method": "first_integer==truth"}
    cname = _first_color(text)
    correct = cname == trial.get("truth_color")
    return {"correct": correct, "parsed": cname, "method": "first_color_word==truth"}


# ---------------------------------------------------------------------------
# 单次运行
# ---------------------------------------------------------------------------


def _iso_now() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


async def run_attempt(
    *,
    fps_label: str,
    target_fps: float | None,
    trial_id: str,
    repeat: int,
    tag: str,
    audio_paths: dict[str, Path],
    frame_paths: dict[str, Path],
    api_key: str,
) -> dict[str, Any]:
    trial = TRIALS[trial_id]
    q_spec = QUESTIONS[trial["question"]]
    audio = prepare_audio(audio_paths[trial["question"]])
    jpeg = frame_paths[trial_id].read_bytes()
    chunks = audio["chunks"]
    n_chunks = audio["n_chunks"]
    last_speech_idx = audio["last_speech_chunk"]

    run_id = f"{tag}_{fps_label}_{trial_id}_{repeat}"
    rec: dict[str, Any] = {
        "run_id": run_id,
        "tag": tag,
        "fps_label": fps_label,
        "target_fps": target_fps,
        "trial_id": trial_id,
        "question": trial["question"],
        "question_text": q_spec["text"],
        "question_audio": q_spec["wav"],
        "truth": trial["truth"],
        "truth_kind": trial["truth_kind"],
        "repeat": repeat,
        "image_file": trial["image_file"],
        "image_bytes": len(jpeg),
        "started_at": _iso_now(),
        "audio": {
            "wav_seconds": audio["wav_seconds"],
            "chunks_100ms": n_chunks,
            "pre_silence_s": audio["pre_silence_s"],
            "post_silence_s": audio["post_silence_s"],
            "planned_speech_end_s": audio["planned_speech_end_s"],
            "last_speech_chunk_index": last_speech_idx,
        },
        "session_config": {
            "modalities": ["text"],
            "instructions": EVAL_INSTRUCTIONS,
            "tools": [],
            "turn_detection": {"type": "server_vad", "threshold": THRESHOLD,
                               "prefix_padding_ms": PREFIX_PADDING_MS,
                               "silence_duration_ms": SILENCE_MS},
            "input_audio_transcription": "qwen3-asr-flash-realtime",
            "temperature": "server default (0.6 for qwen3.8-omni-flash-realtime, not overridden)",
        },
        "completed": False,
        "correct": False,
        "error_events": 0,
        "failed_attempt": True,
    }

    state: dict[str, Any] = {
        "events": [],
        "frames": [],  # rel send times
        "audio_sends": [],  # rel send times (per chunk)
        "updated": asyncio.Event(),
        "speech_started": asyncio.Event(),
        "speech_stopped": asyncio.Event(),
        "first_audio": asyncio.Event(),
        "done": asyncio.Event(),
        "closed": asyncio.Event(),
        "stop": asyncio.Event(),
        "errors": [],
        "send_errors": [],
        "audio_send_durations": [],
        "audio_send_targets": [],
        "frame_send_durations": [],
        "done_count": 0,
        "ws_error": None,
        # 协议约束：input_audio_buffer.commit 之后必须再次 append audio 才能 append image。
        # 记录最近一次 commit 的时刻与最近一次 audio append 的时刻，图像发送前据此避让。
        "commit_abs": None,
        "last_audio_send_abs": None,
    }
    t0 = time.monotonic()
    q = EvalQwenRealtime(api_key)

    async def reader() -> None:
        try:
            while True:
                ev = await q.recv()
                now = time.monotonic()
                state["events"].append((now, ev))  # 绝对 monotonic 时间；分析时再换算相对 t0
                kind = ev.get("type")
                if kind == "session.updated":
                    state["updated"].set()
                elif kind == "input_audio_buffer.speech_started":
                    state["speech_started"].set()
                elif kind == "input_audio_buffer.speech_stopped":
                    state["speech_stopped"].set()
                elif kind == "response.done":
                    state["done_count"] += 1
                    state["done"].set()
                elif kind == "input_audio_buffer.committed":
                    state["commit_abs"] = now
                elif kind == "error":
                    state["errors"].append({"error": ev.get("error", ev)})
        except asyncio.CancelledError:
            if os.environ.get("QWEN_EVAL_DEBUG"):
                print("[debug] reader cancelled", flush=True)
            raise
        except Exception as exc:  # websocket closed / protocol error
            if os.environ.get("QWEN_EVAL_DEBUG"):
                print(f"[debug] reader exception: {type(exc).__name__}: {exc}", flush=True)
            state["ws_error"] = f"{type(exc).__name__}: {exc}"
            state["closed"].set()
            state["done"].set()  # unblock waiter
        finally:
            if os.environ.get("QWEN_EVAL_DEBUG"):
                print("[debug] reader finally -> closed.set()", flush=True)
            state["closed"].set()

    # 1) 连接 + 等待 session.updated（先于任何输入）
    try:
        await q.connect()
    except Exception as exc:
        rec["fatal"] = f"connect: {type(exc).__name__}: {exc}"
        state["stop"].set()
        rec["errors"] = [{"error": rec["fatal"]}]
        rec["failed_attempt"] = True
        return rec

    reader_task = asyncio.create_task(reader())
    try:
        await asyncio.wait_for(state["updated"].wait(), timeout=6.0)
    except asyncio.TimeoutError:
        rec["fatal"] = "session.updated timeout"
    if state["errors"]:
        rec["fatal"] = rec.get("fatal") or f"session error: {state['errors'][0]['error']}"
    if rec.get("fatal"):
        state["stop"].set()
        reader_task.cancel()
        try:
            await reader_task
        except BaseException:
            pass
        try:
            await q.close()
        except Exception:
            pass
        rec["completed"] = False
        rec["errors"] = state["errors"] or [{"error": rec["fatal"]}]
        rec["failed_attempt"] = True
        return rec

    await asyncio.sleep(0.08)  # 让 session.updated 稳定
    # t0 = 真正开始送音频的时刻（此前连接/session 协商时间不计入时延）
    t0 = time.monotonic()
    state["t0"] = t0

    # 2) 实时音频（100ms/块）+ 连续图像
    async def feed_audio() -> None:
        for i, chunk in enumerate(chunks):
            if state["stop"].is_set() or state["done_count"] >= 1:
                break
            target = t0 + i * 0.1
            delay = target - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            t_send = time.monotonic()
            try:
                await q.send_audio(chunk)
            except Exception as exc:
                state["send_errors"].append({"kind": "audio", "index": i, "error": f"{type(exc).__name__}: {exc}"})
                break
            state["audio_sends"].append(time.monotonic() - t0)
            state["audio_send_durations"].append(time.monotonic() - t_send)
            state["audio_send_targets"].append(i * 0.1)
            state["last_audio_send_abs"] = time.monotonic()
            if i == 0:
                state["first_audio"].set()

    async def feed_frames() -> None:
        try:
            if target_fps is None:
                # 单帧基线：等 server VAD 确认 speech_started 后再送 1 帧，
                # 保证这一帧属于本轮图像缓冲区（随本轮音频一起 commit）。
                try:
                    await asyncio.wait_for(state["speech_started"].wait(), timeout=4.0)
                except asyncio.TimeoutError:
                    pass
                await asyncio.sleep(0.25)
                if state["stop"].is_set():
                    return
                await q.send_frame(jpeg)
                state["frames"].append(time.monotonic() - t0)
                return
            # 连续流：先确保至少一个 audio append 已发送，再以目标 fps 送帧
            await state["first_audio"].wait()
            interval = 1.0 / target_fps
            next_t = t0
            # 帧只送到 server 判定 speech_stopped（随后同批 commit）为止：commit 之后
            # 的帧不属于本轮回答；且 commit / response.done 边界与 audio append 有竞态，
            # 继续送帧会偶发 "Error append image before append audio."（见报告）。
            while (
                not state["stop"].is_set()
                and state["done_count"] == 0
                and not state["speech_stopped"].is_set()
            ):
                now = time.monotonic()
                if next_t > now:
                    await asyncio.sleep(next_t - now)
                if (
                    state["stop"].is_set()
                    or state["done_count"] >= 1
                    or state["speech_stopped"].is_set()
                ):
                    break
                # 若本轮音频 buffer 已 commit，先等下一块 audio append 发出，避免
                # "Error append image before append audio."（commit 清空了图像缓冲区的归属）
                commit_abs = state.get("commit_abs")
                if commit_abs is not None and (state.get("last_audio_send_abs") or 0.0) <= commit_abs:
                    wait_until = time.monotonic() + 1.5
                    while time.monotonic() < wait_until and not state["stop"].is_set() and state["done_count"] == 0:
                        await asyncio.sleep(0.02)
                        if (state.get("last_audio_send_abs") or 0.0) > commit_abs:
                            break
                    if state["stop"].is_set() or state["done_count"] >= 1:
                        break
                    if (state.get("last_audio_send_abs") or 0.0) <= commit_abs:
                        # 新一轮 audio append 还没发出（服务端/发送端积压）：跳过本帧而不是违反协议
                        next_t += interval
                        if next_t < time.monotonic():
                            next_t = time.monotonic() + interval
                        continue
                t_send = time.monotonic()
                await q.send_frame(jpeg)
                state["frames"].append(time.monotonic() - t0)
                state["frame_send_durations"].append(time.monotonic() - t_send)
                next_t += interval
                if next_t < time.monotonic():  # 落后时重新对齐，避免突发补帧
                    next_t = time.monotonic() + interval
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state["send_errors"].append({"kind": "image", "error": f"{type(exc).__name__}: {exc}"})

    audio_task = asyncio.create_task(feed_audio())
    frame_task = asyncio.create_task(feed_frames())

    # 3) 等待 response.done / 超时
    deadline = t0 + MAX_WAIT_S
    timed_out = False
    done_at = None
    while True:
        if state["done_count"] >= 1:
            done_at = time.monotonic()
            if os.environ.get("QWEN_EVAL_DEBUG"):
                print("[debug] loop break: done", flush=True)
            break
        if state["closed"].is_set() and state["done_count"] == 0:
            if os.environ.get("QWEN_EVAL_DEBUG"):
                print("[debug] loop break: closed", flush=True)
            break
        if time.monotonic() > deadline:
            timed_out = True
            if os.environ.get("QWEN_EVAL_DEBUG"):
                print("[debug] loop break: deadline", flush=True)
            break
        await asyncio.sleep(0.04)
    if done_at is not None:
        await asyncio.sleep(DRAIN_AFTER_DONE_S)
    state["stop"].set()
    for task in (audio_task, frame_task):
        task.cancel()
    await asyncio.gather(audio_task, frame_task, return_exceptions=True)
    reader_task.cancel()
    try:
        await reader_task
    except BaseException:
        pass
    try:
        await q.close()
    except Exception:
        pass
    elapsed = time.monotonic() - t0

    # 4) 分析事件
    events: list[tuple[float, dict[str, Any]]] = [(abs_t - t0, ev) for abs_t, ev in state["events"]]
    trace: list[dict[str, Any]] = []
    responses: dict[str, dict[str, Any]] = {}
    response_order: list[str] = []
    first_speech_started_rel = None
    first_speech_stopped_rel = None
    committed_rel = None
    transcript_parts: list[str] = []
    error_events: list[dict[str, Any]] = []

    for rel, ev in events:
        kind = ev.get("type", "")
        trace.append({"t": round(rel, 4), "type": kind, "event": ev})
        if kind == "error":
            error_events.append({"rel": round(rel, 4), "error": ev.get("error", ev)})
        elif kind == "input_audio_buffer.speech_started" and first_speech_started_rel is None:
            first_speech_started_rel = rel
        elif kind == "input_audio_buffer.speech_stopped" and first_speech_stopped_rel is None:
            first_speech_stopped_rel = rel
        elif kind == "input_audio_buffer.committed" and committed_rel is None:
            committed_rel = rel
        elif kind == "conversation.item.input_audio_transcription.completed":
            t = ev.get("transcript")
            if isinstance(t, str) and t:
                transcript_parts.append(t)
        elif kind == "response.created":
            rid = (ev.get("response") or {}).get("id") or f"resp_{len(response_order)}"
            if rid not in responses:
                responses[rid] = {
                    "id": rid, "created": rel, "first_text": None, "done": None,
                    "deltas": [], "done_text": None, "usage": None, "status": None,
                    "output_text": None, "text_done": None,
                }
                response_order.append(rid)
        elif kind == "response.text.delta":
            rid = ev.get("response_id") or (response_order[-1] if response_order else "unknown")
            r = responses.setdefault(rid, {"id": rid, "created": None, "first_text": None, "done": None,
                                           "deltas": [], "done_text": None, "usage": None, "status": None,
                                           "output_text": None, "text_done": None})
            if rid not in response_order:
                response_order.append(rid)
            r["deltas"].append(str(ev.get("delta") or ""))
            if r["first_text"] is None:
                r["first_text"] = rel
        elif kind == "response.text.done":
            rid = ev.get("response_id") or (response_order[-1] if response_order else "unknown")
            r = responses.get(rid)
            if r is not None:
                r["text_done"] = str(ev.get("text") or "")
                if r["first_text"] is None:
                    r["first_text"] = rel
        elif kind == "response.done":
            resp = ev.get("response") or {}
            rid = resp.get("id") or (response_order[-1] if response_order else "unknown")
            r = responses.get(rid)
            if r is None:
                r = {"id": rid, "created": None, "first_text": None, "done": None, "deltas": [],
                     "done_text": None, "usage": None, "status": None, "output_text": None, "text_done": None}
                responses[rid] = r
                response_order.append(rid)
            r["done"] = rel
            r["usage"] = resp.get("usage")
            r["status"] = resp.get("status")
            # 提取 response.output 中的文本，作为 delta 缺失时的兜底
            out_texts: list[str] = []
            try:
                for item in resp.get("output") or []:
                    for part in item.get("content") or []:
                        if isinstance(part, dict) and isinstance(part.get("text"), str):
                            out_texts.append(part["text"])
            except Exception:
                pass
            if out_texts:
                r["output_text"] = "".join(out_texts)

    # 每个 response 的最终文本
    resp_summaries: list[dict[str, Any]] = []
    for rid in response_order:
        r = responses[rid]
        delta_text = "".join(r["deltas"])
        text = delta_text.strip()
        if not text and r.get("done_text"):
            text = r["done_text"].strip()
        if not text and r.get("output_text"):
            text = r["output_text"].strip()
        r["text"] = text
        resp_summaries.append({
            "id": rid,
            "text": text,
            "first_text_rel": None if r["first_text"] is None else round(r["first_text"], 4),
            "done_rel": None if r["done"] is None else round(r["done"], 4),
            "usage": r["usage"],
            "status": r["status"],
        })

    answer = " ".join(s["text"] for s in resp_summaries if s["text"]).strip()
    scoring = score_answer(answer, trial)

    # 时延基准：最后一块"含语音能量"的 100ms 块发送完成时刻
    audio_sends: list[float] = state["audio_sends"]
    speech_end_rel = None
    if last_speech_idx is not None and last_speech_idx < len(audio_sends):
        speech_end_rel = audio_sends[last_speech_idx] + 0.1
    first_text_rel = None
    first_created_rel = None
    for rid in response_order:
        r = responses[rid]
        if first_created_rel is None and r["created"] is not None:
            first_created_rel = r["created"]
        if r["first_text"] is not None:
            first_text_rel = r["first_text"] if first_text_rel is None else min(first_text_rel, r["first_text"])
    done_rels = [responses[rid]["done"] for rid in response_order if responses[rid]["done"] is not None]
    last_done_rel = max(done_rels) if done_rels else None
    committed_rel_val = committed_rel

    def _lat(a: float | None, b: float | None) -> float | None:
        if a is None or b is None:
            return None
        return round(a - b, 4)

    frames_sent = [round(x, 4) for x in state["frames"]]
    attached_frames = None
    if committed_rel_val is not None:
        attached_frames = sum(1 for x in state["frames"] if x <= committed_rel_val)
    in_turn_frames = None
    if (
        committed_rel_val is not None
        and first_speech_started_rel is not None
        and first_speech_stopped_rel is not None
    ):
        in_turn_frames = sum(
            1 for x in state["frames"] if first_speech_started_rel <= x <= first_speech_stopped_rel
        )
    pre_speech_frames = None
    if first_speech_started_rel is not None:
        pre_speech_frames = sum(1 for x in state["frames"] if x < first_speech_started_rel)
    attached_fps = None
    if in_turn_frames is not None and first_speech_stopped_rel is not None and first_speech_started_rel is not None:
        dur = max(0.001, first_speech_stopped_rel - first_speech_started_rel)
        attached_fps = round(in_turn_frames / dur, 2)

    usage_all = [r["usage"] for r in responses.values() if isinstance(r.get("usage"), dict)]
    usage_raw = usage_all[0] if usage_all else None
    usage = parse_usage(usage_raw)
    cost = compute_cost(usage)

    error_list: list[dict[str, Any]] = []
    for e in error_events:
        error_list.append({"kind": "error_event", **e})
    for e in state["send_errors"]:
        error_list.append({"kind": "send", **e})
    if state.get("ws_error"):
        error_list.append({"kind": "ws", "error": state["ws_error"]})
    if timed_out:
        error_list.append({"kind": "timeout", "error": f"no response.done within {MAX_WAIT_S}s of t0"})
    if rec.get("fatal"):
        error_list.append({"kind": "fatal", "error": rec["fatal"]})

    completed = bool(last_done_rel is not None and answer)
    rec.update({
        "completed": completed,
        "answer": answer,
        "response_texts": [s["text"] for s in resp_summaries],
        "n_responses": len(resp_summaries),
        "correct": bool(scoring["correct"]) if completed else False,
        "scoring": scoring,
        "asr_transcript": " ".join(transcript_parts).strip(),
        "asr_matches_question": " ".join(transcript_parts).strip() == q_spec["text"],
        "timings_rel_t0_s": {
            "speech_end": None if speech_end_rel is None else round(speech_end_rel, 4),
            "speech_started_event": None if first_speech_started_rel is None else round(first_speech_started_rel, 4),
            "speech_stopped_event": None if first_speech_stopped_rel is None else round(first_speech_stopped_rel, 4),
            "committed_event": None if committed_rel_val is None else round(committed_rel_val, 4),
            "response_created": None if first_created_rel is None else round(first_created_rel, 4),
            "first_text": None if first_text_rel is None else round(first_text_rel, 4),
            "last_done": None if last_done_rel is None else round(last_done_rel, 4),
            "elapsed": round(elapsed, 3),
        },
        "latency_s": {
            # 首响应：从"最后一个含语音的 100ms 块发送完成"到首个 response 文本
            "first_response": _lat(first_text_rel, speech_end_rel),
            # response.created 时延：从说完到服务端开始响应（含 VAD 等待）
            "first_created": _lat(first_created_rel, speech_end_rel),
            # 纯模型/服务端首字：response.created -> 首文本
            "ttft_from_created": _lat(first_text_rel, first_created_rel),
            # 总时延：从说完到最后一个 response.done（含 VAD 等待、生成与收尾）
            "total": _lat(last_done_rel, speech_end_rel),
            # VAD 收尾等待：说完 -> speech_stopped
            "vad_hangover": _lat(first_speech_stopped_rel, speech_end_rel),
            # speech_stopped -> response.created
            "created_after_speech_stopped": _lat(first_created_rel, first_speech_stopped_rel),
        },
        "frames": {
            "target_fps": target_fps,
            "sent_total": len(frames_sent),
            "attached_before_commit": attached_frames,
            "in_turn_frames": in_turn_frames,
            "sent_before_speech_started": pre_speech_frames,
            "attached_effective_fps": attached_fps,
            "first_send_rel": frames_sent[0] if frames_sent else None,
            "last_send_rel": frames_sent[-1] if frames_sent else None,
            "send_duration_max_s": round(max(state["frame_send_durations"]), 4) if state["frame_send_durations"] else None,
            "send_duration_mean_s": round(statistics.mean(state["frame_send_durations"]), 4) if state["frame_send_durations"] else None,
            "send_times_rel": frames_sent,
        },
        "audio_send": {
            "chunks_sent": len(audio_sends),
            "first_send_rel": round(audio_sends[0], 4) if audio_sends else None,
            "last_send_rel": round(audio_sends[-1], 4) if audio_sends else None,
            "send_duration_max_s": round(max(state["audio_send_durations"]), 4) if state["audio_send_durations"] else None,
            "send_duration_mean_s": round(statistics.mean(state["audio_send_durations"]), 4) if state["audio_send_durations"] else None,
            "max_lag_vs_100ms_schedule_s": (
                round(max(s - t for s, t in zip(audio_sends, state["audio_send_targets"])), 4)
                if audio_sends and len(state["audio_send_targets"]) == len(audio_sends) else None
            ),
            "send_times_rel": [round(x, 4) for x in audio_sends],
        },
        "usage_raw": usage_raw,
        "usage": usage,
        "cost_cny": cost,
        "errors": error_list,
        "error_events": len(error_events),
        "failed_attempt": (not completed) or bool(error_list),
        "timed_out": timed_out,
        "ws_error": state.get("ws_error"),
        "elapsed_s": round(elapsed, 3),
    })
    rec["_trace"] = trace
    return rec


# ---------------------------------------------------------------------------
# usage / 费用
# ---------------------------------------------------------------------------


def parse_usage(usage: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(usage, dict):
        return None
    inp = usage.get("input_tokens")
    out = usage.get("output_tokens")
    in_detail = usage.get("input_tokens_details") or {}
    out_detail = usage.get("output_tokens_details") or {}
    text_in = _num(in_detail.get("text_tokens"))
    audio_in = _num(in_detail.get("audio_tokens"))
    video_in = _num(in_detail.get("video_tokens"))
    if video_in == 0:
        video_in = _num(in_detail.get("image_tokens"))
    text_out = _num(out_detail.get("text_tokens"))
    audio_out = _num(out_detail.get("audio_tokens"))
    return {
        "total_tokens": _num(usage.get("total_tokens")),
        "input_tokens": _num(inp),
        "output_tokens": _num(out),
        "input_text_tokens": text_in,
        "input_audio_tokens": audio_in,
        "input_video_tokens": video_in,
        "output_text_tokens": text_out,
        "output_audio_tokens": audio_out,
        "detail_keys": {
            "input_tokens_details": sorted(in_detail.keys()) if isinstance(in_detail, dict) else [],
            "output_tokens_details": sorted(out_detail.keys()) if isinstance(out_detail, dict) else [],
        },
    }


def _num(v: Any) -> int:
    try:
        return int(v) if v is not None else 0
    except (TypeError, ValueError):
        return 0


def compute_cost(u: dict[str, Any] | None) -> dict[str, Any] | None:
    if not u:
        return None
    c_text_in = u["input_text_tokens"] * PRICING["input_text_image_video"] / 1e6
    c_video_in = u["input_video_tokens"] * PRICING["input_text_image_video"] / 1e6
    c_audio_in = u["input_audio_tokens"] * PRICING["input_audio"] / 1e6
    c_text_out = u["output_text_tokens"] * PRICING["output_text"] / 1e6
    c_audio_out = u["output_audio_tokens"] * PRICING["output_audio"] / 1e6
    return {
        "input_text_cny": round(c_text_in, 8),
        "input_video_cny": round(c_video_in, 8),
        "input_audio_cny": round(c_audio_in, 8),
        "output_text_cny": round(c_text_out, 8),
        "output_audio_cny": round(c_audio_out, 8),
        "total_cny": round(c_text_in + c_video_in + c_audio_in + c_text_out + c_audio_out, 8),
        "formula": "(input_text+input_video)*1.5/1e6 + input_audio*6/1e6 + output_text*4.5/1e6 + output_audio*12/1e6",
    }


# ---------------------------------------------------------------------------
# 聚合
# ---------------------------------------------------------------------------


def _median(vals: list[float]) -> float | None:
    vals = [v for v in vals if v is not None]
    return round(statistics.median(vals), 4) if vals else None


def _mean(vals: list[float]) -> float | None:
    vals = [v for v in vals if v is not None]
    return round(sum(vals) / len(vals), 4) if vals else None


def _sum(vals: list[float]) -> float:
    return round(sum(v for v in vals if v is not None), 6)


def summarize(runs: list[dict[str, Any]], tag: str) -> dict[str, Any]:
    by_cond: list[dict[str, Any]] = []
    for label, target_fps in CONDITIONS:
        rs = [r for r in runs if r["fps_label"] == label]
        if not rs:
            continue
        completed = [r for r in rs if r.get("completed")]
        correct = [r for r in rs if r.get("correct")]
        first_lats = [r["latency_s"]["first_response"] for r in completed if r["latency_s"]["first_response"] is not None]
        created_lats = [r["latency_s"]["first_created"] for r in completed if r["latency_s"]["first_created"] is not None]
        ttft_lats = [r["latency_s"]["ttft_from_created"] for r in completed if r["latency_s"]["ttft_from_created"] is not None]
        total_lats = [r["latency_s"]["total"] for r in completed if r["latency_s"]["total"] is not None]
        vad_lats = [r["latency_s"]["vad_hangover"] for r in completed if r["latency_s"]["vad_hangover"] is not None]
        usages = [r["usage"] for r in completed if r.get("usage")]
        costs = [r["cost_cny"]["total_cny"] for r in completed if r.get("cost_cny")]
        agg: dict[str, Any] = {
            "fps_label": label,
            "target_fps": target_fps,
            "attempts": len(rs),
            "completed": len(completed),
            "correct": len(correct),
            "accuracy": round(len(correct) / len(rs), 4) if rs else None,
            "accuracy_completed": round(len(correct) / len(completed), 4) if completed else None,
            "first_response_p50_s": _median(first_lats),
            "first_response_mean_s": _mean(first_lats),
            "first_created_p50_s": _median(created_lats),
            "ttft_from_created_p50_s": _median(ttft_lats),
            "total_latency_p50_s": _median(total_lats),
            "total_latency_mean_s": _mean(total_lats),
            "vad_hangover_p50_s": _median(vad_lats),
            "avg_input_tokens": _mean([u["input_tokens"] for u in usages]),
            "avg_output_tokens": _mean([u["output_tokens"] for u in usages]),
            "avg_input_text_tokens": _mean([u["input_text_tokens"] for u in usages]),
            "avg_input_audio_tokens": _mean([u["input_audio_tokens"] for u in usages]),
            "avg_input_video_tokens": _mean([u["input_video_tokens"] for u in usages]),
            "avg_output_text_tokens": _mean([u["output_text_tokens"] for u in usages]),
            "avg_frames_sent": _mean([r["frames"]["sent_total"] for r in completed]),
            "avg_frames_attached": _mean([r["frames"]["attached_before_commit"] for r in completed]),
            "avg_in_turn_frames": _mean([r["frames"]["in_turn_frames"] for r in completed]),
            "avg_attached_fps": _mean([r["frames"]["attached_effective_fps"] for r in completed]),
            "avg_cost_cny": _mean(costs),
            "total_cost_cny": _sum(costs),
            "error_events_total": sum(int(r.get("error_events") or 0) for r in rs),
            "failed_attempts": sum(1 for r in rs if r.get("failed_attempt")),
            "answers": [
                {
                    "trial_id": r["trial_id"],
                    "truth": r["truth"],
                    "answer": r.get("answer", ""),
                    "correct": bool(r.get("correct")),
                    "completed": bool(r.get("completed")),
                    "first_latency_s": (r.get("latency_s") or {}).get("first_response"),
                    "total_latency_s": (r.get("latency_s") or {}).get("total"),
                    "input_tokens": (r.get("usage") or {}).get("input_tokens"),
                    "video_tokens": (r.get("usage") or {}).get("input_video_tokens"),
                    "cost_cny": (r.get("cost_cny") or {}).get("total_cny"),
                }
                for r in rs
            ],
        }
        by_cond.append(agg)
    totals = {
        "attempts": len(runs),
        "completed": sum(1 for r in runs if r.get("completed")),
        "correct": sum(1 for r in runs if r.get("correct")),
        "accuracy": round(sum(1 for r in runs if r.get("correct")) / len(runs), 4) if runs else None,
        "error_events_total": sum(int(r.get("error_events") or 0) for r in runs),
        "failed_attempts": sum(1 for r in runs if r.get("failed_attempt")),
        "total_cost_cny": _sum([r["cost_cny"]["total_cny"] for r in runs if r.get("cost_cny")]),
        "total_input_tokens": sum((r.get("usage") or {}).get("input_tokens", 0) for r in runs if r.get("usage")),
        "total_output_tokens": sum((r.get("usage") or {}).get("output_tokens", 0) for r in runs if r.get("usage")),
        "total_video_tokens": sum((r.get("usage") or {}).get("input_video_tokens", 0) for r in runs if r.get("usage")),
        "total_audio_input_tokens": sum((r.get("usage") or {}).get("input_audio_tokens", 0) for r in runs if r.get("usage")),
    }
    return {
        "generated_at": _iso_now(),
        "tag": tag,
        "model": MODEL,
        "endpoint_base": DEFAULT_BASE,
        "region": "cn-beijing",
        "runtime": "Python 3.12 / websockets 17.4 (luozi/.venv)",
        "truth_source": "纯本地合成画面（PIL 生成，1024x640），无真实桌面/私人内容上传",
        "questions": {k: v["text"] for k, v in QUESTIONS.items()},
        "trials": {tid: {"question": t["question"], "truth": t["truth"]} for tid, t in TRIALS.items()},
        "eval_config": {
            "instructions": EVAL_INSTRUCTIONS,
            "tools": [],
            "modalities": ["text"],
            "turn_detection": {"type": "server_vad", "threshold": THRESHOLD,
                               "prefix_padding_ms": PREFIX_PADDING_MS,
                               "silence_duration_ms": SILENCE_MS,
                               "create_response": True, "interrupt_response": True},
            "input_audio_transcription": "qwen3-asr-flash-realtime",
            "pre_silence_ms": PRE_SILENCE_MS,
            "post_silence_ms": POST_SILENCE_MS,
            "audio_rate": AUDIO_RATE,
            "audio_chunk_ms": 100,
            "single_frame_baseline": "wait for server speech_started, then send 1 frame 0.25s later; no further frames",
            "continuous": "send frames at target fps from first audio append until stop; frames before speech_started are sent but not counted as attached",
            "latency_reference": "speech_end = send-completion time of last 100ms audio chunk whose RMS is above speech threshold (pre/post silence excluded)",
            "temperature": "not overridden (server default 0.6)",
        },
        "pricing": PRICING,
        "totals": totals,
        "by_condition": by_cond,
    }


def write_outputs(runs: list[dict[str, Any]], tag: str) -> dict[str, Any]:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    TRACE_DIR.mkdir(parents=True, exist_ok=True)
    # 完整 trace 单独落盘，runs.jsonl 里不放 trace（避免文件过大）
    for r in runs:
        trace = r.pop("_trace", None)
        if trace is not None:
            trace_path = TRACE_DIR / f"{r['run_id']}.json"
            with open(trace_path, "w", encoding="utf-8") as f:
                json.dump({"run_id": r["run_id"], "t0_definition": "relative seconds from audio feed start t0",
                           "events": trace}, f, ensure_ascii=False, indent=1)
    runs_path = OUT_DIR / "runs.jsonl"
    with open(runs_path, "w", encoding="utf-8") as f:
        for r in runs:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")
    summary = summarize(runs, tag)
    with open(OUT_DIR / "summary.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    with open(OUT_DIR / f"summary_{tag}.json", "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)
    return summary


def print_summary(summary: dict[str, Any]) -> None:
    print("\n=== Qwen 连续视觉流评测汇总 ===", flush=True)
    print(f"model={summary['model']}  attempts={summary['totals']['attempts']}  "
          f"completed={summary['totals']['completed']}  correct={summary['totals']['correct']}  "
          f"errors={summary['totals']['error_events_total']}  failed={summary['totals']['failed_attempts']}", flush=True)
    for c in summary["by_condition"]:
        print(
            f"{c['fps_label']:>6}  n={c['attempts']} ok={c['completed']} acc={c['correct']}/{c['attempts']}  "
            f"first_p50={c['first_response_p50_s']}  total_p50={c['total_latency_p50_s']}  "
            f"in={c['avg_input_tokens']} out={c['avg_output_tokens']}  video={c['avg_input_video_tokens']}  "
            f"frames_att={c['avg_frames_attached']}  cost={c['avg_cost_cny']}  err={c['error_events_total']}/{c['failed_attempts']}",
            flush=True,
        )
    print(f"total cost estimate: ¥{summary['totals']['total_cost_cny']}", flush=True)


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------


async def async_main(args: argparse.Namespace) -> int:
    api_key = load_api_key()
    if not api_key:
        print("DASHSCOPE_API_KEY not found in env or user registry; cannot run live eval.", file=sys.stderr)
        return 2
    tag = args.tag or datetime.now(TZ).strftime("%Y%m%d_%H%M%S")
    audio_paths = ensure_audio(force=args.synth_audio)
    frame_paths = ensure_frames(force=args.regen_frames)

    # --conditions 支持 "single,1,4,8,10"
    cond_map = {"single": ("single", None)}
    for c in CONDITIONS:
        if c[1] is not None:
            cond_map[c[0]] = c
            cond_map[str(int(c[1]))] = c
    if args.conditions:
        chosen = []
        for token in args.conditions.split(","):
            token = token.strip()
            if token not in cond_map:
                raise SystemExit(f"unknown condition {token!r}; choose from {sorted(cond_map)}")
            if cond_map[token] not in chosen:
                chosen.append(cond_map[token])
        conditions = chosen
    else:
        conditions = CONDITIONS
    trials = [t.strip() for t in args.trials.split(",")] if args.trials else DEFAULT_TRIALS
    for t in trials:
        if t not in TRIALS:
            raise SystemExit(f"unknown trial {t!r}; choose from {list(TRIALS)}")

    print(f"[eval] tag={tag} model={MODEL} conditions={[c[0] for c in conditions]} trials={trials}", flush=True)
    print(f"[eval] out={OUT_DIR}", flush=True)
    runs: list[dict[str, Any]] = []
    total = len(conditions) * len(trials) * args.repeats
    idx = 0
    for fps_label, target_fps in conditions:
        for trial_id in trials:
            for repeat in range(args.repeats):
                idx += 1
                print(f"[{idx}/{total}] {fps_label} {trial_id} repeat={repeat} ...", end=" ", flush=True)
                try:
                    rec = await run_attempt(
                        fps_label=fps_label, target_fps=target_fps, trial_id=trial_id,
                        repeat=repeat, tag=tag, audio_paths=audio_paths,
                        frame_paths=frame_paths, api_key=api_key,
                    )
                except Exception as exc:  # 不让单次失败中断整轮
                    rec = {
                        "run_id": f"{tag}_{fps_label}_{trial_id}_{repeat}",
                        "tag": tag, "fps_label": fps_label, "target_fps": target_fps,
                        "trial_id": trial_id, "question": TRIALS[trial_id]["question"],
                        "truth": TRIALS[trial_id]["truth"], "repeat": repeat,
                        "started_at": _iso_now(), "completed": False, "correct": False,
                        "answer": "", "fatal": f"{type(exc).__name__}: {exc}",
                        "error_events": 0, "failed_attempt": True,
                        "errors": [{"kind": "exception", "error": f"{type(exc).__name__}: {exc}"}],
                        "latency_s": {}, "frames": {}, "usage": None, "cost_cny": None,
                        "asr_transcript": "", "asr_matches_question": False,
                        "timings_rel_t0_s": {}, "elapsed_s": None,
                    }
                runs.append(rec)
                if rec.get("completed"):
                    lat = rec["latency_s"]
                    print(
                        f"answer={rec.get('answer')!r} truth={rec.get('truth')!r} correct={rec.get('correct')} "
                        f"first={lat.get('first_response')}s total={lat.get('total')}s "
                        f"in={((rec.get('usage') or {}).get('input_tokens'))} out={((rec.get('usage') or {}).get('output_tokens'))} "
                        f"errors={len(rec.get('errors') or [])}",
                        flush=True,
                    )
                else:
                    print(f"FAILED: {rec.get('fatal') or rec.get('errors')}", flush=True)
                # 增量落盘，避免进程中断丢数据
                try:
                    write_outputs([dict(r) for r in runs], tag)
                except Exception as exc:
                    print(f"[warn] incremental save failed: {exc}", flush=True)

    summary = write_outputs(runs, tag)
    print_summary(summary)
    print(f"[eval] wrote {OUT_DIR / 'runs.jsonl'} and {OUT_DIR / 'summary.json'}", flush=True)
    return 0


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="Qwen Realtime continuous-vision eval with real spoken questions")
    ap.add_argument("--conditions", default="", help="comma separated: single,1,4,8,10 (default all)")
    ap.add_argument("--trials", default="", help=f"comma separated subset of {DEFAULT_TRIALS}")
    ap.add_argument("--repeats", type=int, default=1)
    ap.add_argument("--tag", default="")
    ap.add_argument("--synth-audio", action="store_true", help="force regenerate TTS wav files")
    ap.add_argument("--regen-frames", action="store_true", help="force regenerate synthetic frames")
    args = ap.parse_args()
    return asyncio.run(async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())

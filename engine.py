"""Realtime orchestration for Luozi (落子).

One session streams microphone audio (16 kHz PCM16) and screen frames
(<= 1 fps JPEG) to Qwen3.8-Omni-Flash-Realtime. Model text and tool calls are
forwarded to the local dashboard as structured UI events.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import threading
import time
from collections import OrderedDict
from typing import Any

from capture import (
    AudioCapture,
    ScreenGrabber,
    coordinate_grid_jpeg,
    load_wav_as_16k,
    rms_level,
    stream_test_wav,
)
from executor import ACTION_NAMES, ActionAborted, WindowsActionExecutor
from qwen_client import DEFAULT_BASE, MODEL, MODEL_LABEL, QwenRealtime

# Fast, low-token Qwen3-VL grounding prompt (label-free bbox-only). Measured
# on the local RTX 4050 pilot: same 6/6 hit rate as the long official prompt,
# mean ~1.7s vs ~2.9s per target with max_new_tokens=32. Target description is
# appended by HFGrounder.prompt_for().
FAST_GROUNDER_PROMPT = (
    "You are a GUI grounding assistant. Locate the single UI element in the screenshot "
    "that matches the target description and return its bounding box.\n"
    'Reply with ONLY the JSON object {"bbox_2d": [x1, y1, x2, y2]} where x1, y1, x2, y2 '
    "are integers normalized to 0-1000 (0 = left/top edge, 1000 = right/bottom edge). "
    'No markdown, no explanation, no label. If the target is not visible, reply exactly '
    '{"bbox_2d": null}.'
)

# v2.2.1 app-launch safety: when the user asks to open an application, a
# visually-verified click is not enough — WPS opening is also a visible screen
# change. These aliases map known app names/utterances to expected foreground
# window title tokens. Only used for launch intent (打开/启动 or clicking an
# app icon/shortcut); ordinary in-app button clicks are unaffected.
APP_TITLE_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("DeepSeek", ("deepseek harness", "deepseek", "deep seek", "deep sick", "deep six", "deep sleep")),
    ("企业微信", ("企业微信", "wecom", "wxwork")),
    ("微信", ("微信", "wechat", "weixin")),
    ("WPS", ("wps office", "wps文字", "wps表格", "wps演示", "wps")),
    ("QQ", ("腾讯qq", "qq")),
    ("钉钉", ("钉钉", "dingtalk")),
    ("飞书", ("飞书", "feishu", "lark")),
    ("Chrome", ("google chrome", "chrome", "谷歌浏览器")),
    ("Edge", ("microsoft edge", "edge")),
    ("记事本", ("记事本", "notepad")),
    ("计算器", ("计算器", "calculator")),
    ("设置", ("设置", "settings")),
    ("文件资源管理器", ("文件资源管理器", "资源管理器", "explorer")),
    ("回收站", ("回收站", "recycle bin")),
    ("任务管理器", ("任务管理器", "task manager")),
    ("终端", ("windows terminal", "终端", "terminal")),
    ("PowerShell", ("powershell",)),
    ("命令提示符", ("命令提示符", "cmd.exe", "command prompt")),
    ("网易云音乐", ("网易云音乐", "cloudmusic")),
    ("腾讯会议", ("腾讯会议", "tencent meeting", "wemeet")),
    ("百度网盘", ("百度网盘", "baidunetdisk")),
    ("剪映", ("剪映", "jianying", "capcut")),
    ("Excel", ("excel",)),
    ("Word", ("microsoft word", "winword", "word")),
)
_LAUNCH_VERB_RE = re.compile(r"(打开|启动|运行|唤起|开启|开一下|开下|open\s+|launch\s+|start\s+)", re.I)
_ICON_CONTEXT_RE = re.compile(r"(图标|快捷方式|任务栏|托盘|开始菜单|桌面)", re.I)
_LAUNCH_LOCATION_RE = re.compile(r"(桌面|任务栏|快捷方式|开始菜单|托盘)", re.I)


def _merge_partial(old: str, new: str) -> str:
    """Merge partial transcription snapshots / increments."""
    if not new:
        return old
    if not old:
        return new
    if new.startswith(old):
        return new
    if old.startswith(new):
        return old
    if old.endswith(new):
        return old
    return old + new


def _as_float(value: Any, default: float = 0.5) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError):
        return default
    return max(0.0, min(1.0, f))


class RealtimeDeckEngine:
    def __init__(
        self,
        api_key: str,
        *,
        model: str = MODEL,
        base_url: str = DEFAULT_BASE,
        test_audio_file: str | None = None,
    ) -> None:
        self.api_key = api_key
        self.model = model
        self.base_url = base_url
        self.test_audio_file = test_audio_file
        # v2.0 default: pure-vision planner + fast local visual pointer.
        # Set LUOZI_VISION_MODE=v1 to fall back to the old v1.10 prompt/tools.
        self.vision_mode = (os.environ.get("LUOZI_VISION_MODE") or "pure").strip().lower()
        self.grounder_mode = self._resolve_grounder_mode()
        self._grounder: Any = None
        self._grounder_lock = threading.Lock()
        self._grounder_warmed = False
        self._grounder_load_ms: int | None = None
        self._vision_pointer: Any = None
        # P2#2: optional speculative grounding wrapper (voice partial -> prefetch).
        self._speculation: Any = None
        self._speculation_error: str | None = None
        self._vision_stream: Any = None
        self._last_vision_observation: dict[str, Any] | None = None
        # Duplicate-click guard: remembers a dispatched-but-unverified click.
        self._last_unverified_click: dict[str, Any] | None = None
        # v2.2 planner-direct fast path diagnostics (cumulative, reset per session).
        self._fastpath_stats: dict[str, Any] = {
            "used": 0, "verified": 0, "unverified": 0,
            "corrected": 0, "corrected_verified": 0, "background_wait_ms": 0.0,
        }
        self._last_planner_approx: dict[str, Any] | None = None
        # v2.2.1: expected-app guard for the most recent visual_click + wrong-app memory.
        self._last_click_app_guard: dict[str, Any] | None = None
        self._wrong_app_memory: dict[str, Any] | None = None
        # v2.2.3: text-only promise guard ("好的，我这就去…" but no tool call).
        self._turn_tool_calls = 0
        self._text_nudges = 0
        self._turn_started_at = 0.0
        self._nudge_exhausted_reported = False
        # v2.3 forced-tool fallback planner (replaces useless text nudging).
        self._response_tool_calls = 0
        self._fallback_steps = 0
        self._fallback_stats: dict[str, Any] = {"used": 0, "ok": 0, "failed": 0, "last": None}
        self._last_ui_frame_ts = 0.0

        self.clients: set[Any] = set()
        self._broadcast_lock = asyncio.Lock()
        self.qwen: QwenRealtime | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        self._audio_q: asyncio.Queue[bytes] | None = None
        self._audio_capture: AudioCapture | None = None
        self._screen = ScreenGrabber()
        self.executor = WindowsActionExecutor()
        # v0.7 self-correction: deterministic failure monitor + optional
        # vision critic. Lazily imported so older isolated tests / stripped
        # installs never fail to start if the optional modules are absent.
        self._action_monitor: Any = None
        self._action_critic: Any = None
        try:
            from action_monitor import ActionMonitor

            self._action_monitor = ActionMonitor()
        except Exception:
            self._action_monitor = None
        try:
            from action_critic import ActionCritic

            self._action_critic = ActionCritic(api_key) if api_key else None
        except Exception:
            self._action_critic = None
        self._abort = threading.Event()
        self.actions: list[dict[str, Any]] = []
        self.finish_summary: str | None = None
        self._pointer_pixel: tuple[float, float] | None = None
        self._audio_ready = asyncio.Event()
        self._can_send_image = False
        self._suspend_audio = False
        self._running = False
        self._started_at: float | None = None

        self.phase = "idle"
        self.muted = False
        self.last_error: str | None = None
        self.mic_name = ""
        self._user_speaking = False
        self._speech_stopped_at: float | None = None
        self._first_after_stop = False
        self._can_send_image = False
        self._pending_calls: list[dict[str, Any]] = []
        self._assistant_active: set[str] = set()

        self.transcripts: "OrderedDict[str, dict[str, Any]]" = OrderedDict()
        self.plan: dict[str, Any] | None = None
        self.prediction: dict[str, Any] | None = None
        self.plan_rev = 0
        self.last_frame_b64: str | None = None
        self.last_frame_w = 0
        self.last_frame_h = 0
        self.last_frame_ts = 0.0
        self.last_frame_was_sent = False

        self.frames_captured = 0
        self.frames_sent = 0
        self.audio_chunks = 0
        self.audio_seconds = 0.0
        self.level = 0.0
        self.usage_total = {"input": 0, "output": 0, "total": 0}
        self.last_usage: dict[str, Any] | None = None
        self.last_transcript_latency_ms: int | None = None
        self.last_response_latency_ms: int | None = None
        self.first_response_latency_ms: int | None = None

    # ------------------------------------------------------------------ status
    def status(self) -> dict[str, Any]:
        return {
            "phase": self.phase,
            "connection": "connected" if self._running and self.qwen is not None else "disconnected",
            "muted": self.muted,
            "modelLabel": MODEL_LABEL,
            "model": self.model,
            "micName": self.mic_name,
            "lastError": self.last_error,
            "latencyMs": self.last_response_latency_ms,
            "firstResponseMs": self.first_response_latency_ms,
            "transcriptMs": self.last_transcript_latency_ms,
            "usage": dict(self.usage_total),
            "framesCaptured": self.frames_captured,
            "framesSent": self.frames_sent,
            "audioChunks": self.audio_chunks,
            "audioSeconds": round(self.audio_seconds, 1),
            "planRev": self.plan_rev,
            "startedAt": self._started_at,
            "testAudio": bool(self.test_audio_file),
            "actionsDone": self.executor.actions_done,
            "lastAction": self.executor.last_action,
            "finishSummary": self.finish_summary,
            "visionMode": self.vision_mode,
            "grounderMode": self.grounder_mode,
            "grounderReady": bool(self._grounder_warmed),
            "grounderLoadMs": self._grounder_load_ms,
            "speculation": (
                self._speculation.snapshot()
                if self._speculation is not None and hasattr(self._speculation, "snapshot")
                else None
            ),
            "speculationError": self._speculation_error,
            "fastpath": dict(self._fastpath_stats),
            "fallbackPlanner": dict(self._fallback_stats),
            "lastPlannerApprox": self._last_planner_approx,
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "type": "snapshot",
            "status": self.status(),
            "transcripts": list(self.transcripts.values()),
            "plan": self.plan,
            "prediction": self.prediction,
            "actions": self.actions[-30:],
            "lastFrame": self.last_frame_b64,
            "frameMeta": {
                "width": self.last_frame_w,
                "height": self.last_frame_h,
                "ts": self.last_frame_ts,
                "sent": self.last_frame_was_sent,
            },
        }

    async def broadcast(self, event: dict[str, Any]) -> None:
        if not self.clients:
            return
        data = json.dumps(event, ensure_ascii=False)
        async with self._broadcast_lock:
            dead: list[Any] = []
            for ws in list(self.clients):
                try:
                    await ws.send_text(data)
                except Exception:
                    dead.append(ws)
            for ws in dead:
                self.clients.discard(ws)

    async def _status(self) -> None:
        await self.broadcast({"type": "status", "status": self.status()})

    async def register(self, ws: Any) -> None:
        self.clients.add(ws)
        try:
            await ws.send_text(json.dumps(self.snapshot(), ensure_ascii=False))
        except Exception:
            self.clients.discard(ws)

    def unregister(self, ws: Any) -> None:
        self.clients.discard(ws)

    # ----------------------------------------------------------------- commands
    async def handle_command(self, msg: dict[str, Any]) -> None:
        cmd = msg.get("type")
        if cmd == "start":
            if not self._running and self.phase not in {"connecting"}:
                asyncio.create_task(self.start_session())
        elif cmd == "stop":
            await self.stop_session()
        elif cmd == "mute":
            self.muted = bool(msg.get("value", not self.muted))
            await self._status()
        elif cmd == "text":
            text = str(msg.get("text") or "").strip()
            if text:
                await self.send_user_text(text)
        elif cmd == "get_snapshot":
            await self.broadcast(self.snapshot())
        elif cmd == "ping":
            await self.broadcast({"type": "pong", "ts": time.time()})

    async def send_user_text(self, text: str) -> None:
        text = text.strip()
        if not text:
            return
        if self._action_monitor is not None:
            try:
                self._action_monitor.reset_turn()
            except Exception:
                pass
        # v0.6: explicit clipboard / window / URL instructions can run through
        # the structured tools without needing the realtime voice session (and
        # without asking a vision model to guess where things are on screen).
        if await self._try_structured_text(text):
            return
        if not self._running or self.qwen is None:
            await self.broadcast({"type": "error", "message": "请先点击“开始实时监听”。"})
            return
        self.finish_summary = None
        self._pointer_pixel = None
        # Preserve a wrong-app guard across the user's correction/retry; an
        # ordinary unverified click is cleared by explicit new input.
        if not (self._last_unverified_click and self._last_unverified_click.get("wrong_app")):
            self._last_unverified_click = None
        self._last_ui_frame_ts = 0.0
        self._reset_speculation_utterance()
        self._turn_tool_calls = 0
        self._text_nudges = 0
        self._turn_started_at = time.time()
        self._nudge_exhausted_reported = False
        self._response_tool_calls = 0
        self._fallback_steps = 0
        key = f"typed:{time.time_ns()}"
        self.transcripts[key] = {
            "id": key,
            "role": "user",
            "text": text,
            "final": True,
            "ts": time.time(),
            "source": "typed",
        }
        self._speech_stopped_at = time.monotonic()
        self._first_after_stop = False
        self.last_response_latency_ms = None
        await self.broadcast({"type": "transcript", **self.transcripts[key]})
        # Bonus: typed commands also benefit from prefetch overlapping planner
        # inference (the full text is already known here).
        self._note_speculation(text)
        self.phase = "thinking"
        await self._status()
        try:
            await self.qwen.send_text(text)
        except Exception as exc:
            await self._fail(f"发送文字失败：{exc}")

    # ----------------------------------------------------- v0.6 structured ops
    @staticmethod
    def _structured_result_text(name: str, result: dict[str, Any]) -> str:
        """Turn a structured-tool result into a readable Chinese transcript."""
        if not isinstance(result, dict):
            return str(result)[:3000]
        if result.get("ok") is False:
            return f"系统操作未完成：{result.get('error') or '未知错误'}"
        if name == "get_windows":
            windows = result.get("windows") or []
            if not windows:
                return "当前没有找到可见的窗口。"
            lines = [f"当前可见窗口（{len(windows)} 个）："]
            for i, w in enumerate(windows[:20], 1):
                title = str(w.get("title") or "").strip()
                mark = "（前台）" if w.get("is_foreground") else ""
                lines.append(f"{i}. {title}{mark}")
            return "\n".join(lines)
        if name == "focus_window":
            w = result.get("window") if isinstance(result.get("window"), dict) else {}
            title = w.get("title") or result.get("target") or "目标窗口"
            return f"已切换到窗口：{title}"
        if name == "read_clipboard":
            content = str(result.get("text") or "")
            if not content:
                return "剪贴板当前为空。"
            suffix = "\n…（已截断显示，完整内容见工具结果）" if len(content) > 3000 else ""
            return "剪贴板内容：\n" + content[:3000] + suffix
        if name == "write_clipboard":
            return f"已写入剪贴板（{result.get('length', result.get('chars', 0))} 字）。"
        if name == "read_window":
            title = result.get("title") or "当前窗口"
            content = str(result.get("text") or "")
            source = result.get("source") or "uia"
            if not content:
                return f"窗口「{title}」没有读到可访问的文字（来源：{source}）。"
            suffix = "\n…（已截断显示，完整内容见工具结果）" if len(content) > 3000 else ""
            return f"窗口「{title}」文字（来源：{source}）：\n" + content[:3000] + suffix
        if name == "open_url":
            return f"已打开链接：{result.get('url')}"
        return json.dumps(result, ensure_ascii=False)[:3000]

    async def _try_structured_text(self, text: str) -> bool:
        """Run explicit system commands locally before touching the voice model."""
        try:
            import system_tools
        except Exception:
            return False
        try:
            routed = await asyncio.to_thread(system_tools.try_structured_command, text)
        except Exception:
            return False
        if not isinstance(routed, dict) or not routed.get("name"):
            return False
        name = str(routed.get("name") or "")
        result = routed.get("result") if isinstance(routed.get("result"), dict) else {}
        now = time.time()
        user_key = f"structured-user:{time.time_ns()}"
        self.transcripts[user_key] = {
            "id": user_key,
            "role": "user",
            "text": text,
            "final": True,
            "ts": now,
            "source": "typed",
        }
        await self.broadcast({"type": "transcript", **self.transcripts[user_key]})
        answer = self._structured_result_text(name, result)
        reply_key = f"structured-reply:{time.time_ns()}"
        self.transcripts[reply_key] = {
            "id": reply_key,
            "role": "assistant",
            "text": answer,
            "final": True,
            "ts": time.time(),
            "source": "system",
        }
        await self.broadcast({"type": "transcript", **self.transcripts[reply_key]})
        ok = bool(result.get("ok", True))
        detail = answer.splitlines()[0][:200] if answer else name
        entry = {"name": name, "ok": ok, "detail": detail, "ts": time.time(), "source": "structured"}
        self.actions.append(entry)
        self.actions = self.actions[-100:]
        if ok:
            self.last_action = detail
        await self.broadcast({"type": "action", "action": entry})
        return True

    async def insert_text_to_active(self, text: str, *, delay: float = 0.0) -> dict[str, Any]:
        """Paste long-form text into the current foreground window.

        The dashboard "插入当前窗口" button lives in the browser, so a short
        configurable delay gives the user time to focus the target app after
        clicking. The executor's clipboard-paste path keeps Chinese and long
        text intact and restores the previous clipboard afterwards.
        """
        value = str(text or "")
        if not value.strip():
            return {"ok": False, "error": "要插入的文本为空。"}
        if len(value) > 100000:
            return {"ok": False, "error": "要插入的文本过长（上限 100000 字符）。"}
        wait = max(0.0, min(10.0, float(delay or 0.0)))
        if wait:
            await asyncio.sleep(wait)
        try:
            result = await asyncio.to_thread(
                self.executor.run, "type_text", {"text": value}, threading.Event()
            )
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"粘贴失败：{type(exc).__name__}: {exc}"[:300]}
        if not isinstance(result, dict):
            result = {"ok": False, "error": "执行器没有返回结果"}
        ok = bool(result.get("ok"))
        if ok:
            detail = f"插入长文本 {len(value)} 字"
            entry = {"name": "type_text", "ok": True, "detail": detail, "ts": time.time(), "source": "chat_insert"}
            self.actions.append(entry)
            self.actions = self.actions[-100:]
            self.last_action = detail
            await self.broadcast({"type": "action", "action": entry})
        return {
            "ok": ok,
            "error": None if ok else str(result.get("error") or "粘贴失败")[:300],
            "chars": len(value),
        }

    # --------------------------------------------------------------- lifecycle
    async def start_session(self) -> None:
        if self._running or self.phase == "connecting":
            return
        self.phase = "connecting"
        self.last_error = None
        self.muted = False
        self._abort.clear()
        self._clear_session_state()
        await self.broadcast({"type": "reset"})
        await self._status()
        try:
            instructions = None
            tools = None
            if self.vision_mode == "pure":
                import vision_prompt

                instructions = vision_prompt.SYSTEM_PROMPT
                tools = vision_prompt.TOOLS
            self.qwen = QwenRealtime(
                self.api_key,
                model=self.model,
                base_url=self.base_url,
                instructions=instructions,
                tools=tools,
            )
            await self.qwen.connect()
            self._running = True
            self._started_at = time.time()
            self._audio_q = asyncio.Queue()
            self._audio_ready = asyncio.Event()
            self.mic_name = (
                f"测试音频：{self.test_audio_file.split(chr(92))[-1]}"
                if self.test_audio_file
                else ""
            )
            self._spawn(self._receive_loop())
            self._spawn(self._audio_send_loop())
            self._spawn(self._screen_loop())
            self._spawn(self._escape_watch_loop())
            if self.vision_mode == "pure":
                self._spawn(self._warm_grounder())
            if self.test_audio_file:
                self._spawn(stream_test_wav(self._audio_q, self.test_audio_file, realtime=True))
            else:
                self._audio_capture = AudioCapture(asyncio.get_running_loop(), self._audio_q)
                await asyncio.to_thread(self._audio_capture.start)
                self.mic_name = self._audio_capture.device_name
            await self._status()
        except Exception as exc:
            self._running = False
            self.phase = "error"
            self.last_error = f"{type(exc).__name__}: {exc}"
            await self._status()
            await self.broadcast({"type": "error", "message": f"无法启动实时会话：{exc}"})
            await self._cleanup()

    def _spawn(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(lambda t: self._on_task_done(t))
        return task

    def _on_task_done(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            print("[task error]", type(exc).__name__, exc, flush=True)

    def _clear_session_state(self) -> None:
        self.transcripts.clear()
        self.plan = None
        self.prediction = None
        self.plan_rev = 0
        self.last_frame_b64 = None
        self.last_frame_w = self.last_frame_h = 0
        self.last_frame_ts = 0.0
        self.last_frame_was_sent = False
        self.frames_captured = self.frames_sent = 0
        self.audio_chunks = 0
        self.audio_seconds = 0.0
        self.level = 0.0
        self.usage_total = {"input": 0, "output": 0, "total": 0}
        self.last_usage = None
        self.last_transcript_latency_ms = None
        self.last_response_latency_ms = None
        self.first_response_latency_ms = None
        self._pending_calls.clear()
        self._assistant_active.clear()
        self._user_speaking = False
        self._speech_stopped_at = None
        self._first_after_stop = False
        self._can_send_image = False
        self._last_model_frame_ts = 0.0
        self.actions = []
        self.finish_summary = None
        self._pointer_pixel = None
        self._last_unverified_click = None
        self._last_click_app_guard = None
        self._wrong_app_memory = None
        self._turn_tool_calls = 0
        self._text_nudges = 0
        self._turn_started_at = 0.0
        self._nudge_exhausted_reported = False
        self._response_tool_calls = 0
        self._fallback_steps = 0
        self._fallback_stats = {"used": 0, "ok": 0, "failed": 0, "last": None}
        self._fastpath_stats = {
            "used": 0, "verified": 0, "unverified": 0,
            "corrected": 0, "corrected_verified": 0, "background_wait_ms": 0.0,
        }
        self.executor.actions_done = 0
        self.executor.last_action = ""
        if self._action_monitor is not None:
            try:
                self._action_monitor.reset_turn()
            except Exception:
                pass

    async def stop_session(self) -> None:
        self._running = False
        self._abort.set()
        await self._cleanup()
        self.phase = "stopped"
        await self._status()

    async def _cleanup(self) -> None:
        cap, self._audio_capture = self._audio_capture, None
        if cap is not None:
            await asyncio.to_thread(cap.stop)
        stream, self._vision_stream = self._vision_stream, None
        if stream is not None:
            try:
                await asyncio.to_thread(stream.stop)
            except Exception:
                pass
        current = asyncio.current_task()
        tasks = [t for t in list(self._tasks) if t is not current]
        for t in tasks:
            t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        q, self.qwen = self.qwen, None
        if q is not None:
            await q.close()
        self.muted = False
        self.level = 0.0

    async def _fail(self, message: str) -> None:
        self.phase = "error"
        self.last_error = message
        await self._status()
        await self.broadcast({"type": "error", "message": message})

    async def _escape_watch_loop(self) -> None:
        """Physical Esc twice within one second is the global emergency stop."""
        if os.name != "nt":
            return
        try:
            import ctypes

            user32 = ctypes.windll.user32
            was_down = False
            last_press = 0.0
            while self._running:
                down = bool(user32.GetAsyncKeyState(0x1B) & 0x8000)
                if down and not was_down:
                    now = time.monotonic()
                    if now - last_press <= 1.0:
                        self._abort.set()
                        await self.stop_session()
                        return
                    last_press = now
                was_down = down
                await asyncio.sleep(0.025)
        except asyncio.CancelledError:
            raise
        except Exception:
            return

    # ---------------------------------------------------------------- audio IO
    async def _audio_send_loop(self) -> None:
        assert self._audio_q is not None
        try:
            while self._running:
                chunk = await self._audio_q.get()
                if not chunk:
                    continue
                level = rms_level(chunk)
                if self._suspend_audio:
                    # While a tool is running (especially the multi-second
                    # Start-search/launcher), do not feed the mic to the
                    # model. Otherwise server VAD can start a new turn and
                    # invalidate the in-flight function call id.
                    self.level = 0.0
                    await self.broadcast({"type": "level", "value": 0.0})
                    continue
                self.level = 0.0 if self.muted else level
                await self.broadcast({"type": "level", "value": self.level})
                if self.muted or self.qwen is None:
                    continue
                await self.qwen.send_audio(chunk)
                self.audio_chunks += 1
                self.audio_seconds += len(chunk) / 2.0 / 16000.0
                # A new audio append re-arms image input. The gateway rejects
                # an image sent after a commit until fresh audio arrives.
                self._can_send_image = True
                if not self._audio_ready.is_set():
                    self._audio_ready.set()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._running:
                self._running = False
                await self._fail(f"音频流中断：{exc}")
                await self._cleanup()

    # --------------------------------------------------------------- screen IO
    async def _screen_loop(self) -> None:
        if self.vision_mode == "pure":
            await self._screen_loop_v2()
            return
        next_at = time.monotonic()
        while self._running:
            try:
                jpeg, width, height, diff = await asyncio.to_thread(self._screen.grab)
                self.executor.set_monitor(
                    self._screen.monitor_left,
                    self._screen.monitor_top,
                    self._screen.monitor_width,
                    self._screen.monitor_height,
                )
                ts = time.time()
                self.frames_captured += 1
                self.last_frame_b64 = base64.b64encode(jpeg).decode("ascii")
                self.last_frame_w, self.last_frame_h, self.last_frame_ts = width, height, ts
                self.last_frame_was_sent = False
                await self.broadcast(
                    {
                        "type": "frame",
                        "jpeg": self.last_frame_b64,
                        "width": width,
                        "height": height,
                        "ts": ts,
                        "diff": round(diff, 2),
                    }
                )
                # Only send to the model after at least one audio append; Qwen
                # requires an audio event before an image event. Send changed
                # frames and a keepalive every 3 seconds.
                send_to_model = False
                if self._audio_ready.is_set() and self._can_send_image and self.phase == "listening":
                    send_to_model = diff > 1.0 or (ts - self._last_model_frame_ts) >= 2.5
                if send_to_model and self.qwen is not None:
                    # Always append a tiny PCM16 silence right before an
                    # image. Besides satisfying Qwen's "audio before image"
                    # rule, this re-arms the buffer after a server-VAD
                    # commit, when the gateway may reject an image arriving
                    # before the next microphone chunk.
                    await self.qwen.send_audio(b"\x00\x00" * 480)
                    await self.qwen.send_frame(
                        await asyncio.to_thread(coordinate_grid_jpeg, jpeg, self._pointer_pixel)
                    )
                    self.frames_sent += 1
                    self._last_model_frame_ts = ts
                    self.last_frame_was_sent = True
                await self.broadcast({"type": "frame_meta", "width": width, "height": height, "ts": ts, "sent": self.last_frame_was_sent})
                # Once per captured frame, refresh counters/latency in every
                # open dashboard (audio itself streams at 10 chunks/s and
                # should not trigger a full status broadcast each time).
                await self._status()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await self.broadcast({"type": "error", "message": f"屏幕捕获失败：{exc}"})
                await asyncio.sleep(1.0)
            next_at += 1.0
            delay = max(0.05, next_at - time.monotonic())
            await asyncio.sleep(delay)

    async def _screen_loop_v2(self) -> None:
        """v2.0 adaptive continuous visual stream (diff/keyframe/acting fps)."""
        from vision_stream import AdaptiveScreenStream, VisionStreamConfig

        try:
            cfg = VisionStreamConfig(
                target_width=int(os.environ.get("LUOZI_STREAM_WIDTH", "1024") or 1024),
                jpeg_quality=int(os.environ.get("LUOZI_STREAM_QUALITY", "72") or 72),
                idle_fps=1.0,
                # Speed-first: keep the original 5fps listening capture so the
                # model gets fresh frames quickly; speech_started also requests
                # an immediate keyframe. (A 3fps cost-saving default was tried
                # in v2.1.0 but the user prioritizes speed over tokens/CPU.)
                listening_fps=float(os.environ.get("LUOZI_LISTENING_FPS", "5") or 5),
                acting_fps=float(os.environ.get("LUOZI_ACTING_FPS", "8") or 8),
                change_threshold=float(os.environ.get("LUOZI_CHANGE_THRESHOLD", "0.5") or 0.5),
                min_send_interval_s=0.04,
                keyframe_interval_s=2.5,
                always_send_routes=("acting",),
                queue_size=1,
            )
            stream = AdaptiveScreenStream(cfg)
            await asyncio.to_thread(stream.start)
            self._vision_stream = stream
            monitor = stream.monitor
            if monitor is not None:
                self.executor.set_monitor(monitor.left, monitor.top, monitor.width, monitor.height)
            while self._running:
                # Only active acting is continuous; waiting/speaking uses change
                # gating + keyframes (5fps captures). This keeps Qwen token cost
                # bounded while giving the fast eye native frames on demand.
                mode = "acting" if self.phase == "executing" else "listening"
                stream.set_mode(mode)
                if self.qwen is None:
                    await asyncio.sleep(0.05)
                    continue
                frame = await asyncio.to_thread(stream.next_frame, 0.2)
                if frame is None:
                    continue
                ts = frame.captured_at
                jpeg = frame.jpeg
                self.frames_captured += 1
                self.last_frame_b64 = base64.b64encode(jpeg).decode("ascii")
                self.last_frame_w, self.last_frame_h, self.last_frame_ts = frame.width, frame.height, ts
                self.last_frame_was_sent = False
                # UI preview is throttled to ~2fps: sending 8-12 full JPEGs per
                # second over the UI WebSocket wastes IO without visual value.
                # The model path is not affected by this preview throttle.
                show_ui = (ts - self._last_ui_frame_ts) >= 0.5 or ts < self._last_ui_frame_ts
                if show_ui:
                    self._last_ui_frame_ts = ts
                    await self.broadcast(
                        {
                            "type": "frame",
                            "jpeg": self.last_frame_b64,
                            "width": frame.width,
                            "height": frame.height,
                            "ts": ts,
                            "diff": round(frame.diff, 2),
                            "fps": round(stream.stats().fps, 2) if hasattr(stream, "stats") else None,
                        }
                    )
                # In pure mode the visual loop is continuous while acting and
                # change-gated while listening; always refresh the realtime
                # model with what the eyes see (audio is continuously appended).
                send_to_model = False
                # Qwen only attaches frames for a turn between speech_started
                # and commit; frames sent after commit are ignored or can
                # trigger "append image before append audio". So only feed
                # the planner while listening (user turn) or while executing
                # (fresh visual feedback after tool actions). The fast eye
                # always gets native frames on demand regardless.
                if self._audio_ready.is_set() and self._running:
                    if self.phase == "executing":
                        # We append tiny silence ourselves immediately before
                        # each image, so no dependence on the mic audio loop
                        # (which is suspended while a tool is running).
                        send_to_model = True
                    elif self.phase == "listening" and self._can_send_image:
                        send_to_model = frame.keyframe or frame.diff >= cfg.change_threshold
                if send_to_model:
                    try:
                        await self.qwen.send_audio(b"\x00\x00" * 480)
                        await self.qwen.send_frame(
                            await asyncio.to_thread(coordinate_grid_jpeg, jpeg, self._pointer_pixel)
                        )
                        self.frames_sent += 1
                        self._last_model_frame_ts = ts
                        self.last_frame_was_sent = True
                    except Exception as exc:
                        await self.broadcast({"type": "error", "message": f"发送画面帧失败：{exc}"})
                await self.broadcast(
                    {
                        "type": "frame_meta",
                        "width": frame.width,
                        "height": frame.height,
                        "ts": ts,
                        "sent": self.last_frame_was_sent,
                        "mode": mode,
                        "fps": round(stream.stats().fps, 2) if hasattr(stream, "stats") else None,
                    }
                )
                await self._status()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            if self._running:
                self._running = False
                await self._fail(f"连续视觉流失败：{type(exc).__name__}: {exc}")
                await self._cleanup()
        finally:
            stream = getattr(self, "_vision_stream", None)
            self._vision_stream = None
            if stream is not None:
                try:
                    await asyncio.to_thread(stream.stop)
                except Exception:
                    pass

    _last_model_frame_ts: float = 0.0

    # --------------------------------------------------------------- receive IO
    async def _receive_loop(self) -> None:
        assert self.qwen is not None
        try:
            while self._running:
                ev = await self.qwen.recv()
                await self._handle_event(ev)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._running:
                self._running = False
                await self._fail(f"实时连接已断开：{exc}")
                await self._cleanup()

    def _mark_first_response(self) -> None:
        if self._first_after_stop or self._speech_stopped_at is None:
            return
        self._first_after_stop = True
        self.first_response_latency_ms = int((time.monotonic() - self._speech_stopped_at) * 1000)
        if self.last_response_latency_ms is None:
            self.last_response_latency_ms = self.first_response_latency_ms

    def _latest_assistant_text_this_turn(self) -> str:
        best, best_ts = "", -1.0
        since = float(self._turn_started_at or 0.0) - 1.0
        for item in self.transcripts.values():
            if item.get("role") != "assistant":
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            try:
                ts = float(item.get("ts") or 0.0)
            except (TypeError, ValueError):
                ts = 0.0
            if ts >= since and ts >= best_ts:
                best, best_ts = text, ts
        return best

    @staticmethod
    def _is_actionable_user_request(text: str) -> bool:
        """Heuristic: user is asking for a UI action / urging execution, not chat."""
        t = re.sub(r"\s+", "", str(text or ""))
        if not t:
            return False
        # Short continuation / urging commands (full match; never "你好").
        short = re.sub(r"[。.!！~～]+$", "", t)
        if len(short) <= 14 and re.fullmatch(
            r"(好的?|好呀|好哒|嗯+|行|可以|对|对呀|开始吧?|做呀|做吧|做啊|继续吧?|动手|执行|快点|赶快|快去|去吧|去呀|干吧|点开|点一下|点进|点它|打开吧|做|快去呀|快做|去)",
            short,
        ):
            return True
        if re.match(
            r"^(打开|启动|关闭|关掉|点击|点开|点一下|点进|进入|下载|搜索|查找|输入|填写|复制|粘贴|发送|删除|保存|刷新|切换|返回|滚动|拖动|运行|安装|播放|暂停|退出|登录|上传|新建|创建|重命名|解压|压缩|访问|浏览|提交|确认|取消|开始|做|去|帮)",
            t,
        ):
            return True
        if re.search(r"(帮我|帮忙|请帮|请你|麻烦|我想|我要|能不能|可以帮|去把|把.+?(打开|关掉|下载|发出去|删掉))", t) and re.search(
            r"(打开|启动|关闭|关掉|下载|搜索|查找|输入|点击|点开|点进|进入|复制|粘贴|发送|删除|保存|刷新|切换|返回|滚动|拖动|运行|安装|播放|暂停|退出|登录|上传|新建|创建|重命名|解压|压缩|访问|浏览|提交|确认|取消|做|开始|去)",
            t,
        ):
            return True
        return False

    @staticmethod
    def _looks_like_action_promise(text: str) -> bool:
        """Heuristic: assistant promised an action/claimed completion instead of calling a tool."""
        t = str(text or "").strip()
        if len(t) < 2:
            return False
        if t.endswith(("？", "?")) or re.search(r"(请问|要不要|是否|需要我|需要你|告诉我|你想|你可以先|建议你|你可以试试|无法|做不到|不能|找不到|没有找到|失败|不确定|不知道)", t):
            return False
        action_verb = re.search(
            r"(打开|启动|关闭|关掉|点击|点开|点一下|点进|进入|下载|搜索|输入|找一下|找找|操作|执行|处理|运行|安装|切换|保存|发送|删除|刷新|拖动|滚动|返回|提交|确认|去点|去打开|重新点)",
            t,
        )
        commitment = re.search(
            r"((?:^|[。！!；;\n])\s*(?:好的?|好呀|行|可以)[,，。!！]?\s*(?:开始|我|这就)|我(这就|现在|马上|立刻|立即|先|来|去|会|将|要|重新|直接|帮你|开始)|开始[,，。!！]?\s*我?|明白了?[,，。!！]?\s*我|让我|正在|马上|立刻|这就)",
            t,
        )
        completion_claim = re.search(
            r"((已经|已)(打开|启动|点击|进入|关闭|关掉|下载|保存|发送|输入|完成|切换|返回|安装|运行)|(打开|点击|进入|关闭|下载|保存|发送|输入|完成|启动)了)",
            t,
        )
        return bool((commitment and action_verb) or completion_claim)

    @staticmethod
    def _looks_like_bare_ack(text: str) -> bool:
        """Very short acknowledgment with no action content ("好的。"/"收到"/"行")."""
        return bool(re.fullmatch(
            r"(好的?|好呀|好哒|嗯+|行|可以|收到|明白|明白了|OK|ok|没问题|知道了)[。.!！~～]*",
            str(text or "").strip(),
        ))

    # ------------------------------------------- v2.3 forced-tool fallback
    def _should_use_fallback_planner(self) -> bool:
        """Use the forced-tool planner only when the realtime model stalled with text."""
        if not self._running or self.qwen is None or self.finish_summary is not None:
            return False
        if os.environ.get("LUOZI_FALLBACK_PLANNER", "1").lower() in {"0", "false", "no", "off"}:
            return False
        try:
            max_steps = int(os.environ.get("LUOZI_FALLBACK_PLANNER_MAX", "4") or 4)
        except ValueError:
            max_steps = 4
        if max_steps <= 0 or int(self._fallback_steps) >= max_steps:
            return False
        if int(self._response_tool_calls) != 0:
            return False
        atext = self._latest_assistant_text_this_turn()
        utext = self._latest_user_text()
        if re.search(r"(不要操作|先不要|只告诉我|只回复|只说明|别动|不要动|只制定|先别|不要执行|别点|不要点|只计划|讲解)", utext or ""):
            return False
        if self._looks_like_action_promise(atext):
            return True
        if self._looks_like_bare_ack(atext) and self._is_actionable_user_request(utext):
            return True
        # Clear action request + a non-question, non-refusal answer with no
        # tool call: also enforce execution (e.g. "好的，我来做。").
        if (
            self._is_actionable_user_request(utext)
            and atext
            and not atext.rstrip().endswith(("？", "?"))
            and not re.search(r"(无法|做不到|不能|找不到|失败|不确定|需要你|请问)", atext)
        ):
            return True
        return False

    def _fallback_context_text(self) -> str:
        lines: list[str] = [
            "注意：落子Luozi自己的悬浮窗/右上角深色错误弹窗/红色“停止/关闭”按钮属于助手UI，必须忽略，绝不能作为任务目标点击。"
        ]
        for item in list(self.transcripts.values())[-14:]:
            role = {"user": "用户", "assistant": "助手"}.get(str(item.get("role") or ""), "系统")
            text = re.sub(r"\s+", " ", str(item.get("text") or "")).strip()[:400]
            if text:
                lines.append(f"{role}：{text}")
        actions = self.actions[-8:]
        if actions:
            lines.append("最近动作：")
            for a in actions:
                detail = re.sub(r"\s+", " ", str(a.get("detail") or ""))[:180]
                lines.append(
                    f"- {a.get('name')} ok={a.get('ok')} verified={a.get('verified')} 详情：{detail}"
                )
        fg = self._get_foreground_window_title()
        if fg:
            lines.append(f"当前前台窗口：{fg}")
        if self.last_error:
            lines.append(f"最近错误：{str(self.last_error)[:200]}")
        return "\n".join(lines)

    @staticmethod
    def _is_overlay_control_target(target: str) -> bool:
        """True if a fallback plan targets Luozi's own overlay/error/stop UI."""
        t = str(target or "")
        return bool(re.search(
            r"(落子|Luozi|悬浮窗|悬浮面板|浮窗|错误弹窗|错误提示|深色弹窗|"
            r"弹窗.{0,16}(停止|关闭|红色|红按钮)|停止/关闭|停止或关闭|"
            r"助手.{0,8}(弹窗|面板|停止|关闭按钮)|右上角.{0,12}(弹窗|浮窗))",
            t,
            re.I,
        ))

    def _fallback_frame_jpeg(self) -> bytes:
        """Current screen as a compact JPEG for the fallback planner (<=~190KB)."""
        from io import BytesIO
        from PIL import Image

        frame = self._capture_native_frame().convert("RGB")
        if frame.width > 1024:
            h = max(1, int(frame.height * 1024.0 / frame.width))
            frame = frame.resize((1024, h), Image.LANCZOS)
        data = b""
        for q in (82, 72, 62, 52):
            buf = BytesIO()
            frame.save(buf, format="JPEG", quality=q)
            data = buf.getvalue()
            if len(data) <= 190_000:
                break
        return data

    def _run_fallback_planner_sync(self, user_text: str, context_text: str, jpeg: bytes) -> dict[str, Any] | None:
        import action_planner
        import vision_prompt

        tools = getattr(self.qwen, "tools", None) or vision_prompt.TOOLS
        monitor = getattr(self, "_action_monitor", None)
        if monitor is not None:
            try:
                guidance = str(monitor.planner_guidance() or "").strip()
                if guidance:
                    context_text = (context_text + "\n\n" + guidance)[-7000:]
            except Exception:
                pass
        return action_planner.plan_action(
            user_text, context_text, jpeg, tools, self.api_key, timeout=30.0,
        )

    async def _maybe_fallback_action_planner(self) -> bool:
        """Zero-tool text turn → forced-tool offline planner → execute action directly.

        This replaces the previous "nudge" experiment: instead of asking the
        realtime model again (and hoping), the fallback model is forced with
        ``tool_choice="required"`` to return an actual tool call. The engine
        runs that tool, then tells the realtime model the execution result so
        it can continue/finish. Bounded per user turn.
        """
        if not self._should_use_fallback_planner():
            return False
        self._fallback_steps = int(self._fallback_steps) + 1
        self._fallback_stats["used"] = int(self._fallback_stats.get("used", 0)) + 1
        self._suspend_audio = True
        self.phase = "planning"
        await self._status()
        try:
            jpeg = await asyncio.to_thread(self._fallback_frame_jpeg)
            user_text = self._latest_user_text()
            context = self._fallback_context_text()
            try:
                plan = await asyncio.to_thread(self._run_fallback_planner_sync, user_text, context, jpeg)
            except Exception as exc:  # noqa: BLE001
                self._fallback_stats["failed"] = int(self._fallback_stats.get("failed", 0)) + 1
                self._fallback_stats["last"] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
                self.last_error = f"强制动作规划失败：{type(exc).__name__}: {exc}"[:400]
                await self._status()
                await self.broadcast({"type": "error", "message": self.last_error})
                return False
            if not isinstance(plan, dict) or not str(plan.get("name") or "").strip():
                self._fallback_stats["failed"] = int(self._fallback_stats.get("failed", 0)) + 1
                self._fallback_stats["last"] = {"error": "planner returned no tool call"}
                self.last_error = "强制动作规划器没有返回工具调用。"
                await self._status()
                return False
            name = str(plan.get("name") or "").strip()
            args = plan.get("args") if isinstance(plan.get("args"), dict) else {}
            import vision_prompt

            if name not in vision_prompt.TOOL_NAMES:
                self._fallback_stats["failed"] = int(self._fallback_stats.get("failed", 0)) + 1
                self._fallback_stats["last"] = {"error": f"unknown tool {name}"}
                return False
            if name in {"visual_click", "visual_move"} and self._is_overlay_control_target(str(args.get("target") or "")):
                self._fallback_stats["failed"] = int(self._fallback_stats.get("failed", 0)) + 1
                self._fallback_stats["last"] = {
                    "error": "planner selected Luozi overlay/stop/error control; refused",
                    "target": str(args.get("target") or "")[:200],
                }
                self.last_error = "强制动作规划器误选了落子自己的悬浮窗/停止按钮，已拒绝执行。"
                await self._status()
                await self.broadcast({"type": "error", "message": self.last_error})
                return False
            self._fallback_stats["last"] = {
                "name": name,
                "args": args,
                "planner_ms": plan.get("latency_ms"),
                "model": plan.get("model"),
                "step": self._fallback_steps,
            }
            before_b64 = self.last_frame_b64
            result = await self._apply_tool(name, args)
            entry = self.actions[-1] if self.actions else None
            decision = await self._observe_action_result(name, args, result, entry, before_b64)
            ok = bool(result.get("ok"))
            if ok:
                self._fallback_stats["ok"] = int(self._fallback_stats.get("ok", 0)) + 1
            else:
                self._fallback_stats["failed"] = int(self._fallback_stats.get("failed", 0)) + 1
            await self._status()
            if self.finish_summary is not None:
                return True
            if name == "ask_user" and result.get("asked"):
                return True
            # Inform the realtime model so it can continue or finish. This is
            # a system-result note, not a new user instruction.
            summary = json.dumps(result, ensure_ascii=False)[:1000]
            arg_text = json.dumps(args, ensure_ascii=False)[:500]
            note = (
                "【系统已执行强制动作｜不是用户新指令】\n"
                f"动作：{name}\n参数：{arg_text}\n结果：{summary}\n"
                "屏幕已更新。请根据结果继续：需要下一步就直接调用工具；若已完成立即调用 finish；"
                "若失败请修正，不要只重复承诺或“好的/开始”。"
            )
            if decision is not None and getattr(decision, "should_reflect", False):
                prompt = str(getattr(decision, "prompt", "") or "").strip()
                if prompt:
                    note += "\n\n" + prompt
            try:
                await self.qwen.send_text(note)
            except Exception as exc:  # noqa: BLE001
                self.last_error = f"通知模型执行结果失败：{exc}"[:300]
                await self._status()
            return True
        except Exception as exc:  # noqa: BLE001
            self._fallback_stats["failed"] = int(self._fallback_stats.get("failed", 0)) + 1
            self._fallback_stats["last"] = {"error": f"{type(exc).__name__}: {exc}"[:300]}
            self.last_error = f"强制动作执行失败：{type(exc).__name__}: {exc}"[:400]
            await self._status()
            await self.broadcast({"type": "error", "message": self.last_error})
            return False
        finally:
            self._suspend_audio = False

    async def _handle_event(self, ev: dict[str, Any]) -> None:
        kind = str(ev.get("type") or "")
        if kind in {"session.created", "session.updated"}:
            if kind == "session.updated":
                self.phase = "listening"
                await self._status()
            return
        if kind == "input_audio_buffer.speech_started":
            self._user_speaking = True
            self.finish_summary = None
            self._pointer_pixel = None
            # A new user utterance is an explicit signal to allow a fresh
            # attempt even on the same button — except when the last click
            # opened the WRONG APP: retrying the same spot would repeat it.
            if not (self._last_unverified_click and self._last_unverified_click.get("wrong_app")):
                self._last_unverified_click = None
            # Wake the stream and force one encoded keyframe immediately so the
            # model has a fresh screen for this utterance even at 3fps idle.
            stream = getattr(self, "_vision_stream", None)
            if stream is not None and hasattr(stream, "request_keyframe"):
                try:
                    stream.request_keyframe()
                except Exception:
                    pass
            self._reset_speculation_utterance()
            self._turn_tool_calls = 0
            self._text_nudges = 0
            self._turn_started_at = time.time()
            self._nudge_exhausted_reported = False
            self._response_tool_calls = 0
            self._fallback_steps = 0
            if self._action_monitor is not None:
                try:
                    self._action_monitor.reset_turn()
                except Exception:
                    pass
            self.phase = "listening"
            await self.broadcast({"type": "activity", "active": True})
            await self._status()
            return
        if kind == "input_audio_buffer.speech_stopped":
            self._user_speaking = False
            self._speech_stopped_at = time.monotonic()
            self._first_after_stop = False
            self.last_response_latency_ms = None
            self.phase = "thinking"
            await self.broadcast({"type": "activity", "active": False})
            await self._status()
            return
        if kind == "input_audio_buffer.committed":
            self._can_send_image = False
            return
        if kind == "conversation.item.input_audio_transcription.delta":
            delta_text = str(ev.get("text", ev.get("delta", "")) or "")
            stash = str(ev.get("stash") or "")
            await self._update_user_transcript(
                ev.get("item_id") or "user-current",
                delta_text,
                False,
            )
            # P2#2: during the user's speech we already have a stable prefix
            # plus an unstable stash. Feed it to speculative grounding so the
            # fast eye can work in parallel with the rest of the utterance and
            # the planner's first response.
            partial = (delta_text + stash).strip()
            if partial:
                self._note_speculation(partial)
            return
        if kind == "conversation.item.input_audio_transcription.completed":
            item_id = ev.get("item_id") or "user-current"
            if self._speech_stopped_at is not None:
                self.last_transcript_latency_ms = int((time.monotonic() - self._speech_stopped_at) * 1000)
            await self._update_user_transcript(item_id, ev.get("transcript", ""), True)
            transcript = str(ev.get("transcript") or "").strip()
            if transcript:
                self._note_speculation(transcript)
            await self._status()
            return
        if kind == "response.created":
            self._response_tool_calls = 0
            return
        if kind in {"response.text.delta", "response.output_text.delta"}:
            self._mark_first_response()
            self.phase = "speaking"
            rid = ev.get("response_id") or ev.get("item_id") or "current"
            self._assistant_active.add(rid)
            key = f"assistant:{rid}"
            item = self.transcripts.get(key)
            delta = str(ev.get("delta") or "")
            if item is None:
                item = {"id": key, "role": "assistant", "text": "", "final": False, "ts": time.time()}
                self.transcripts[key] = item
            item["text"] = _merge_partial(str(item.get("text") or ""), delta)
            await self.broadcast({"type": "transcript", **item})
            await self.broadcast({"type": "level", "value": self.level})
            return
        if kind in {"response.text.done", "response.output_text.done"}:
            rid = ev.get("response_id") or ev.get("item_id") or "current"
            key = f"assistant:{rid}"
            # If no response_id was present on delta events we used "current".
            if ev.get("response_id") and key not in self.transcripts and "assistant:current" in self.transcripts:
                old = self.transcripts.pop("assistant:current")
                old["id"] = key
                self.transcripts[key] = old
            item = self.transcripts.get(key)
            if item is None:
                item = {"id": key, "role": "assistant", "text": "", "final": True, "ts": time.time()}
                self.transcripts[key] = item
            if ev.get("text"):
                item["text"] = str(ev["text"])
            item["final"] = True
            item["ts"] = time.time()
            await self.broadcast({"type": "transcript", **item})
            return
        if kind in {"response.audio_transcript.delta", "response.audio.delta"}:
            return  # text-only session; reserved for voice-reply upgrade
        if kind == "response.function_call_arguments.done":
            self._mark_first_response()
            self.phase = "planning"
            name = str(ev.get("name") or "")
            raw_args = ev.get("arguments") or "{}"
            try:
                args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                if not isinstance(args, dict):
                    raise ValueError("arguments must be an object")
            except Exception:
                args = {"_invalid": str(raw_args)[:500]}
            self._pending_calls.append(
                {"call_id": str(ev.get("call_id") or ""), "name": name, "args": args}
            )
            self._turn_tool_calls = int(self._turn_tool_calls) + 1
            self._response_tool_calls = int(self._response_tool_calls) + 1
            await self._status()
            return
        if kind == "response.done":
            resp = ev.get("response") or {}
            if isinstance(resp, dict) and resp.get("usage"):
                await self._account_usage(resp["usage"])
            # Finalize any assistant message whose .done we did not receive.
            rid = resp.get("id") if isinstance(resp, dict) else None
            if rid:
                key = f"assistant:{rid}"
                item = self.transcripts.get(key)
                if item is not None and not item.get("final"):
                    item["final"] = True
                    item["ts"] = time.time()
                    await self.broadcast({"type": "transcript", **item})
            if self._pending_calls:
                pending, self._pending_calls = self._pending_calls, []
                await self._handle_tool_calls(pending)
                return
            # v2.3: the realtime model emitted text with zero tool calls.
            # Don't nudge/re-ask (that proved unreliable); run a forced-tool
            # fallback planner that MUST return a real tool call, execute it,
            # then tell the realtime model the execution result.
            if await self._maybe_fallback_action_planner():
                return
            self.phase = "listening"
            await self._status()
            return
        if kind == "error":
            err = ev.get("error")
            if isinstance(err, dict):
                msg = str(err.get("message") or err.get("code") or err)
            else:
                msg = str(err or "未知错误")
            if "append image before append audio" in msg:
                # Harmless race at a server-VAD commit boundary. Audio chunks
                # arrive continuously and re-arm the image buffer; suppressing
                # this message avoids alarming the user with a transient
                # non-fatal server error. Fresh frames are still retried on
                # the next action / screen tick.
                self._can_send_image = False
                return
            self.last_error = msg[:500]
            await self._status()
            await self.broadcast({"type": "error", "message": msg[:500]})
            return
        if kind == "conversation.item.input_audio_transcription.failed":
            await self.broadcast({"type": "error", "message": "语音转写失败，请重试。"})
            return

    async def _update_user_transcript(self, item_id: str, incoming: Any, final: bool) -> None:
        key = f"user:{item_id}"
        text = str(incoming or "")
        item = self.transcripts.get(key)
        if item is None:
            if not text and not final:
                return
            item = {"id": key, "role": "user", "text": "", "final": False, "ts": time.time(), "source": "voice"}
            self.transcripts[key] = item
        if final:
            item["text"] = text
            item["final"] = True
            item["ts"] = time.time()
        else:
            item["text"] = _merge_partial(str(item.get("text") or ""), text)
        await self.broadcast({"type": "transcript", **item})

    async def _account_usage(self, usage: dict[str, Any]) -> None:
        inp = int(usage.get("input_tokens") or 0)
        out = int(usage.get("output_tokens") or 0)
        total = int(usage.get("total_tokens") or inp + out)
        self.last_usage = {"input": inp, "output": out, "total": total}
        self.usage_total["input"] += inp
        self.usage_total["output"] += out
        self.usage_total["total"] += total
        if self._speech_stopped_at is not None:
            self.last_response_latency_ms = int((time.monotonic() - self._speech_stopped_at) * 1000)

    # ------------------------------------------- v0.7 self-correction loop
    def _monitor_user_goal(self) -> str:
        try:
            return str(self._latest_user_text() or "").strip()[:1200]
        except Exception:
            return ""

    async def _critic_review_action(
        self,
        name: str,
        args: dict[str, Any],
        result: dict[str, Any],
        entry: dict[str, Any] | None,
        before_b64: str | None,
    ) -> dict[str, Any] | None:
        """Semantic review for visually 'verified' actions (wrong button/page)."""
        critic = getattr(self, "_action_critic", None)
        if critic is None or not isinstance(entry, dict):
            return None
        if name not in {"visual_click", "drag", "scroll", "type_text", "press_key"}:
            return None
        if not result.get("ok") or not entry.get("evidence_relevant") or not entry.get("verified"):
            return None
        after_b64 = self.last_frame_b64
        if not after_b64:
            return None
        try:
            after_jpeg = base64.b64decode(after_b64)
            before_jpeg = base64.b64decode(before_b64) if before_b64 else None
        except Exception:
            return None
        try:
            review = await asyncio.to_thread(
                critic.review,
                self._monitor_user_goal(),
                name,
                args,
                result,
                after_jpeg=after_jpeg,
                before_jpeg=before_jpeg,
                context=self._fallback_context_text()[:1500],
            )
        except Exception:
            return None
        return review if isinstance(review, dict) else None

    async def _observe_action_result(
        self,
        name: str,
        args: dict[str, Any],
        result: dict[str, Any],
        entry: dict[str, Any] | None,
        before_b64: str | None = None,
    ) -> Any:
        """Run deterministic monitor + optional vision critic, then announce it."""
        monitor = getattr(self, "_action_monitor", None)
        if monitor is None:
            return None
        if isinstance(result, dict) and str(result.get("error") or "") == "recovery_exhausted":
            # The tool gate already blocked another blind action; do not count
            # this as a fresh attempt or re-trigger the same reflection.
            return None
        review: dict[str, Any] | None = None
        try:
            review = await self._critic_review_action(name, args, result, entry, before_b64)
        except Exception:
            review = None
        monitor_result: dict[str, Any] = result if isinstance(result, dict) else {}
        monitor_entry: dict[str, Any] | None = dict(entry) if isinstance(entry, dict) else None
        if review is not None:
            try:
                from action_critic import is_suspect

                suspect = bool(is_suspect(review))
            except Exception:
                suspect = str(review.get("verdict") or "") in {"wrong", "uncertain"}
            if suspect:
                verdict = str(review.get("verdict") or "uncertain")
                monitor_result = dict(monitor_result)
                monitor_result["verified"] = False
                monitor_result["reason"] = f"critic_{verdict}"
                monitor_result["critic"] = review
                if monitor_entry is not None:
                    monitor_entry["verified"] = False
                    monitor_entry["reason"] = f"critic_{verdict}"
        try:
            decision = monitor.observe(
                name,
                args,
                monitor_result,
                monitor_entry,
                user_text=self._monitor_user_goal(),
                context=self._fallback_context_text()[:1500],
            )
        except Exception:
            return None
        if getattr(decision, "should_reflect", False):
            await self._announce_monitor_reflection(decision, review)
        elif getattr(decision, "resolved", False):
            await self._announce_monitor_recovered(decision)
        return decision

    async def _announce_monitor_reflection(self, decision: Any, review: dict[str, Any] | None = None) -> None:
        try:
            diagnosis = str(getattr(decision, "diagnosis", "") or getattr(decision, "reason", "") or "上一步动作未通过自检")[:300]
            escalate = bool(getattr(decision, "escalate", False))
            if escalate:
                text = f"【自我纠错】连续纠正仍未通过自检（{diagnosis}）。我先停下来向你确认，不再盲目继续。"
            else:
                text = f"【自我纠错】{diagnosis}。我会先重新核对画面，再修正上一步，不会继续原计划硬做。"
            key = f"monitor:{time.time_ns()}"
            self.transcripts[key] = {
                "id": key,
                "role": "assistant",
                "text": text,
                "final": True,
                "ts": time.time(),
                "source": "monitor",
            }
            await self.broadcast({"type": "transcript", **self.transcripts[key]})
            event: dict[str, Any] = {}
            try:
                event = decision.to_event()
            except Exception:
                event = {
                    "status": str(getattr(decision, "status", "unknown")),
                    "diagnosis": diagnosis,
                    "attempt": int(getattr(decision, "attempt", 0) or 0),
                    "max_attempts": int(getattr(decision, "max_attempts", 0) or 0),
                }
            event = dict(event)
            event["active"] = True
            event["ts"] = time.time()
            if isinstance(review, dict):
                event["critic"] = {
                    "verdict": review.get("verdict"),
                    "diagnosis": str(review.get("diagnosis") or "")[:300],
                    "correction": str(review.get("correction") or "")[:300],
                    "confidence": review.get("confidence"),
                }
            await self.broadcast({"type": "reflection", "active": True, "decision": event, "ts": time.time()})
            action_entry = {
                "name": "self_check",
                "ok": False,
                "detail": f"自检发现异常：{diagnosis}"[:240],
                "ts": time.time(),
                "source": "monitor",
                "escalate": escalate,
            }
            await self.broadcast({"type": "action", "action": action_entry})
        except Exception:
            pass

    async def _announce_monitor_recovered(self, decision: Any) -> None:
        try:
            key = f"monitor-ok:{time.time_ns()}"
            self.transcripts[key] = {
                "id": key,
                "role": "assistant",
                "text": "【自我纠错】修正后的动作已通过验证，已从异常状态恢复。",
                "final": True,
                "ts": time.time(),
                "source": "monitor",
            }
            await self.broadcast({"type": "transcript", **self.transcripts[key]})
            await self.broadcast(
                {
                    "type": "reflection",
                    "active": False,
                    "resolved": True,
                    "decision": {"status": str(getattr(decision, "status", "recovered"))},
                    "ts": time.time(),
                }
            )
        except Exception:
            pass

    # ------------------------------------------------------------------- tools
    async def _handle_tool_calls(self, calls: list[dict[str, Any]]) -> None:
        assert self.qwen is not None
        self._suspend_audio = True
        reflection_prompts: list[str] = []
        try:
            for call in calls:
                name = call["name"]
                args = call["args"]
                before_b64 = self.last_frame_b64
                result = await self._apply_tool(name, args)
                entry = self.actions[-1] if self.actions else None
                decision = await self._observe_action_result(name, args, result, entry, before_b64)
                if decision is not None and getattr(decision, "should_reflect", False):
                    prompt = str(getattr(decision, "prompt", "") or "").strip()
                    if prompt:
                        reflection_prompts.append(prompt)
                try:
                    await self.qwen.send_tool_result(call["call_id"], name, result)
                except Exception as exc:
                    await self.broadcast({"type": "error", "message": f"返回工具结果失败：{exc}"})
            try:
                if reflection_prompts:
                    # Instead of letting the realtime model immediately proceed
                    # with its old plan, inject a system self-check note. The note
                    # explains what looked wrong, forbids repeating the same
                    # failed action, and requires diagnosis/correction first.
                    await self.qwen.send_text("\n\n".join(reflection_prompts))
                else:
                    await self.qwen.request_response()
            except Exception as exc:
                await self._fail(f"请求模型继续回答失败：{exc}")
        finally:
            self._suspend_audio = False

    # ------------------------------------------------------- v2.0 pure vision
    async def _warm_grounder(self) -> None:
        """Pre-load the local visual grounder in the background."""
        if self.vision_mode != "pure":
            return
        if self._grounder_warmed:
            await self._prepare_speculation_safe()
            return
        started = time.monotonic()
        try:
            g = await asyncio.to_thread(self._get_grounder)
            # Load + run one tiny inference to absorb first-call kernel /
            # allocator overhead before the user's first real action.
            await asyncio.to_thread(g.warmup, True)
            self._grounder_warmed = True
            self._grounder_load_ms = int((time.monotonic() - started) * 1000)
            await self._prepare_speculation_safe()
            await self._status()
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"快眼模型加载失败：{type(exc).__name__}: {exc}"
            await self._status()
            await self.broadcast({"type": "error", "message": self.last_error})

    def _ensure_speculation(self) -> Any:
        """Lazily create the speculative-grounding wrapper around the raw grounder."""
        if self._speculation is not None:
            return self._speculation
        from speculation import SpeculativeGrounder

        base = self._get_grounder()
        self._speculation = SpeculativeGrounder(
            base,
            frame_provider=self._capture_native_frame,
            request_id_prefix="luozi-spec",
        )
        return self._speculation

    async def _prepare_speculation_safe(self) -> None:
        if os.environ.get("LUOZI_SPECULATION", "1").lower() in {"0", "false", "no", "off"}:
            return
        try:
            await asyncio.to_thread(self._ensure_speculation)
            self._speculation_error = None
        except Exception as exc:  # noqa: BLE001 - speculation is an optimization only
            self._speculation_error = f"{type(exc).__name__}: {exc}"[:300]

    def _note_speculation(self, partial_text: str) -> None:
        """Non-blocking: feed partial ASR/text to the speculative grounder."""
        sp = self._speculation
        if not sp or not isinstance(partial_text, str) or not partial_text.strip():
            return
        try:
            sp.note_partial(partial_text)
        except Exception as exc:  # noqa: BLE001
            self._speculation_error = f"{type(exc).__name__}: {exc}"[:300]

    def _reset_speculation_utterance(self) -> None:
        sp = self._speculation
        if sp is not None and hasattr(sp, "reset_utterance"):
            try:
                sp.reset_utterance()
            except Exception:
                pass

    @staticmethod
    def _resolve_grounder_mode() -> str:
        """Select local GPU grounder vs online API grounder.

        Priority: env LUOZI_GROUNDER_MODE > shared %APPDATA%/Luozi/grounder_mode.txt
        > project grounder_mode.txt > "local". The shared file lets the desktop
        version and workspace version share one switch.
        """
        env = (os.environ.get("LUOZI_GROUNDER_MODE") or "").strip().lower()
        if env in {"api", "local"}:
            return env
        root = os.path.dirname(os.path.abspath(__file__))
        paths: list[str] = []
        appdata = os.environ.get("APPDATA")
        if appdata:
            paths.append(os.path.join(appdata, "Luozi", "grounder_mode.txt"))
        paths.append(os.path.join(root, "grounder_mode.txt"))
        for path in paths:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    value = f.read().strip().lower()
                if value in {"api", "local"}:
                    return value
            except OSError:
                continue
        return "local"

    def _get_grounder(self) -> Any:
        if self._grounder is not None:
            return self._grounder
        with self._grounder_lock:
            if self._grounder is not None:
                return self._grounder
            if self.grounder_mode == "api":
                from grounding.api_grounder import ApiGrounder

                # Optional P2 experiment: concurrent hedged API requests.
                # Default OFF because the 28-target benchmark showed no
                # stable latency gain (mean/p50 slower, tokens 2x).
                if os.environ.get("LUOZI_HEDGE", "0").lower() in {"1", "true", "yes", "on"}:
                    try:
                        from grounding.hedge import HedgedGrounder, default_hedge_n

                        n = default_hedge_n()
                        if n >= 2:
                            self._grounder = HedgedGrounder(
                                [ApiGrounder() for _ in range(n)], hedge_n=n
                            )
                            return self._grounder
                    except Exception:
                        pass
                # API mode: no torch import, no local weights, no GPU memory.
                self._grounder = ApiGrounder()
                return self._grounder
            from grounding.hf_grounder import HFGrounder

            root = os.path.dirname(os.path.abspath(__file__))
            configured = (os.environ.get("LUOZI_GROUNDER_MODEL") or "").strip()
            default_local = os.path.join(
                root, "research", "grounding", "models", "Qwen3-VL-2B-Instruct"
            )
            model_path: str | None = configured or (default_local if os.path.isdir(default_local) else None)
            self._grounder = HFGrounder(
                model_path,
                device=os.environ.get("LUOZI_GROUNDER_DEVICE", "auto"),
                # On this RTX 4050, bf16 (no quantization) was both more accurate
                # and faster than 4bit for the 2B grounder (93.4% vs 86.8%
                # point-in-bbox; p50 1.51s vs 2.74s), using ~4.1 GB VRAM.
                quantization=(
                    os.environ.get("LUOZI_GROUNDER_QUANTIZATION")
                    or os.environ.get("LUOZI_GROUNDER_QUANT")
                    or "none"
                ),
                # auto: CUDA bf16 when supported (RTX 4050 -> bfloat16),
                # otherwise float16 (e.g. GTX 1080 Ti / Pascal has no native bf16).
                dtype=os.environ.get("LUOZI_GROUNDER_DTYPE", "auto"),
                max_new_tokens=int(
                    os.environ.get("LUOZI_GROUNDER_MAX_NEW_TOKENS")
                    or os.environ.get("LUOZI_GROUNDER_MAX_NEW")
                    or "32"
                ),
                prompt_variant=os.environ.get("LUOZI_GROUNDER_PROMPT_VARIANT", "bbox_only"),
                use_logprob_confidence=True,
            )
            return self._grounder

    def _capture_native_frame(self) -> Any:
        """Fresh primary-screen frame for the fast eye, bounded to model input size.

        mss grabs at native 2560x1600; passing that directly to Qwen3-VL made
        preprocessing/generation far slower than the 1024x640 benchmark input.
        We therefore downscale to ~1024 wide (same geometry as the planner
        frames) before grounding. FastVisualPointer converts the resulting
        frame-pixel center to 0..1000 normalized monitor coordinates, so the
        real mouse click is still mapped to the full physical screen.
        """
        import mss
        from PIL import Image

        with mss.mss() as sct:
            shot = sct.grab(sct.monitors[1])
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        try:
            target_w = int(os.environ.get("LUOZI_GROUNDER_FRAME_WIDTH", "1024") or 1024)
        except ValueError:
            target_w = 1024
        target_w = max(512, min(2560, target_w))
        if img.width > target_w:
            target_h = max(1, int(round(img.height * target_w / img.width)))
            img = img.resize((target_w, target_h), Image.Resampling.BILINEAR)
        return img

    def _get_vision_pointer(self) -> Any:
        if self._vision_pointer is not None:
            return self._vision_pointer
        from vision_policy import FastVisualPointer

        try:
            # Calibrated on the 76-target synthetic benchmark: threshold 0.70
            # accepts ~84% of targets with ~95% precision (vs threshold 0.55
            # accepting everything at 93% precision). Low confidence => no click.
            threshold = float(os.environ.get("LUOZI_CONFIDENCE_THRESHOLD", "0.70"))
        except ValueError:
            threshold = 0.70
        verify_delays = None
        if os.environ.get("LUOZI_VERIFY_ADAPTIVE", "1").lower() not in {"0", "false", "no", "off"}:
            verify_delays = self._env_delays("LUOZI_VERIFY_POLL_MS", "100,120,140")
        pointer_grounder = self._get_grounder()
        if os.environ.get("LUOZI_SPECULATION", "1").lower() not in {"0", "false", "no", "off"}:
            try:
                pointer_grounder = self._speculation or self._ensure_speculation()
            except Exception as exc:  # noqa: BLE001 - always keep raw grounder fallback
                self._speculation_error = f"{type(exc).__name__}: {exc}"[:300]
        self._vision_pointer = FastVisualPointer(
            pointer_grounder,
            self.executor,
            frame_provider=self._capture_native_frame,
            confidence_threshold=max(0.0, min(1.0, threshold)),
            preview=False,
            confirm_preview=False,
            max_attempts=int(os.environ.get("LUOZI_MAX_GROUND_ATTEMPTS", "2") or 2),
            verify="change",
            settle_delay=float(os.environ.get("LUOZI_SETTLE_DELAY", "0.25") or 0.25),
            verify_delays=verify_delays,
            screen_size=None,
            request_id_prefix="luozi-v2",
        )
        return self._vision_pointer

    @staticmethod
    def _env_delays(name: str, default: str, *, minimum: float = 0.0, maximum: float = 2.0) -> tuple[float, ...]:
        """Parse comma-separated wait timeouts (milliseconds) for adaptive polling."""
        raw = os.environ.get(name)
        text = raw if raw is not None and str(raw).strip() else default
        out: list[float] = []
        for part in str(text).split(","):
            try:
                value = float(part.strip()) / 1000.0
            except ValueError:
                continue
            if value < minimum or value > maximum:
                continue
            out.append(value)
        return tuple(out) if out else tuple(float(p.strip()) / 1000.0 for p in default.split(","))

    def _wait_for_sensitive_change_sync(
        self, before: Any, env_name: str = "LUOZI_SECONDARY_VERIFY_POLL_MS", default: str = "100,120"
    ) -> tuple[bool, dict[str, Any]]:
        """Adaptive second-chance frame diff: wake on first observed change."""
        last_info: dict[str, Any] = {}
        for delay in self._env_delays(env_name, default):
            time.sleep(delay)
            after = self._capture_native_frame()
            changed, info = self._sensitive_screen_changed(before, after)
            last_info = info
            if changed:
                return True, info
        return False, last_info

    @staticmethod
    def _sensitive_screen_changed(before: Any, after: Any) -> tuple[bool, dict[str, Any]]:
        """Second-chance change detection for small UI state text/cursor updates.

        The normal FastVisualPointer verification uses conservative thresholds
        tuned for click targets. A Save button may update only a few small
        status strings outside its bbox, which can be under those thresholds.
        This global check is intentionally more sensitive; it is only used as
        supporting evidence (generic type/key actions and a second look after
        an otherwise unverified click/drag).
        """
        try:
            from vision_policy import ChangeThresholds, frame_change, is_visual_change

            th = ChangeThresholds(
                global_mean_diff=0.05,
                global_changed_ratio=0.00008,
                pixel_tolerance=3.0,
            )
            change = frame_change(before, after, None, th)
            ok = bool(is_visual_change(change, th)) if change is not None else False
            info = None
            if change is not None:
                info = {
                    "mean_diff": round(float(change.mean_diff), 4),
                    "changed_ratio": round(float(change.changed_ratio), 6),
                }
            return ok, (info or {"error": "could_not_decode_frame"})
        except Exception as exc:  # noqa: BLE001
            return False, {"error": f"{type(exc).__name__}: {exc}"}

    def _check_duplicate_click_sync(
        self, pointer: Any, frame: Any, target: str, fw: int, fh: int
    ) -> dict[str, Any] | None:
        """Block a repeat click on nearly the same spot after an unverified click.

        The new target is grounded first (same model, pure-vision); if its
        center lies within a small radius of the previously dispatched but
        unverified click and is still inside the safety window, the physical
        click is NOT sent. Any new user utterance clears the guard.
        """
        prev = self._last_unverified_click
        if not prev:
            return None
        try:
            window = float(os.environ.get("LUOZI_DUPLICATE_WINDOW_S", "8.0") or 8.0)
        except ValueError:
            window = 8.0
        if prev.get("wrong_app"):
            try:
                window = max(window, float(os.environ.get("LUOZI_WRONG_APP_WINDOW_S", "120") or 120))
            except ValueError:
                window = max(window, 120.0)
        age = time.time() - float(prev.get("ts", 0.0))
        if age < 0 or age > window:
            self._last_unverified_click = None
            return None
        try:
            hit = pointer.locate(frame, target)
        except Exception:
            return None
        if not hit.ok or hit.center is None:
            return None
        try:
            nx = float(hit.center[0]) / max(1.0, float(fw)) * 1000.0
            ny = float(hit.center[1]) / max(1.0, float(fh)) * 1000.0
            dist = ((nx - float(prev.get("nx", 0.0))) ** 2 + (ny - float(prev.get("ny", 0.0))) ** 2) ** 0.5
            try:
                radius_px = float(os.environ.get("LUOZI_DUPLICATE_RADIUS_PX", "18") or 18)
            except ValueError:
                radius_px = 18.0
            radius_norm = max(1.0, radius_px / max(1.0, float(fw)) * 1000.0)
            if dist <= radius_norm:
                hint = (
                    "上一次点击该位置后没有观察到确认变化，系统已阻止重复点击。"
                    "请不要再次点击相同位置；先检查最新画面/状态，必要时 ask_user；"
                    "仍无法确认就如实 finish(success=false)。"
                )
                if prev.get("wrong_app"):
                    hint = (
                        f"上一次在同一位置打开的是“{prev.get('wrong_app_title') or '其他应用'}”，"
                        f"不是目标应用“{prev.get('expected_app') or '目标'}”；已阻止重复点击同一位置。"
                        "请重新找真正匹配的图标（可改用 Win 搜索应用名），或 ask_user；不要再次点这里。"
                    )
                raw = {
                    "ok": False,
                    "executed": False,
                    "verified": False,
                    "needs_clarification": True,
                    "reason": "duplicate_click_blocked",
                    "confidence": hit.confidence,
                    "error": "duplicate_click_blocked",
                    "hint": hint,
                    "target": target,
                }
                return raw
        except Exception:
            return None
        return None

    def _update_unverified_click_after(
        self, name: str, raw: dict[str, Any], target: str, fw: int, fh: int
    ) -> None:
        if name != "visual_click":
            if raw.get("verified"):
                self._last_unverified_click = None
            return
        if raw.get("verified"):
            self._last_unverified_click = None
            return
        # A dispatched click with no confirmed change must arm the duplicate
        # guard even if the result also asks the planner for clarification
        # (the v2.2 planner-fastpath unverified case does both).
        if raw.get("ok") and raw.get("center"):
            try:
                nx = float(raw["center"][0]) / max(1.0, float(fw)) * 1000.0
                ny = float(raw["center"][1]) / max(1.0, float(fh)) * 1000.0
                mem = {
                    "nx": nx,
                    "ny": ny,
                    "ts": time.time(),
                    "target": target,
                }
                if raw.get("wrong_app"):
                    mem["wrong_app"] = True
                    mem["wrong_app_title"] = str(raw.get("wrong_app_title") or raw.get("window_title") or "")[:200]
                    mem["expected_app"] = str(raw.get("expected_app") or "")[:100]
                self._last_unverified_click = mem
            except Exception:
                pass

    def _fastpath_allowed_confidences(self) -> set[str]:
        raw = os.environ.get("LUOZI_FASTPATH_CONFIDENCES", "high")
        out = {p.strip().lower() for p in str(raw).split(",") if p.strip()}
        return out & {"high", "medium", "low"}

    def _fastpath_approx_point(self, args: dict[str, Any]) -> tuple[float, float, str] | None:
        raw = args.get("approx_point")
        if not isinstance(raw, (list, tuple)) or len(raw) != 2:
            return None
        try:
            x = float(raw[0])
            y = float(raw[1])
        except (TypeError, ValueError):
            return None
        if not (x == x and y == y) or not (0.0 <= x <= 1000.0 and 0.0 <= y <= 1000.0):
            return None
        conf = str(args.get("approx_confidence") or "medium").strip().lower()
        if conf not in {"high", "medium", "low"}:
            conf = "medium"
        if conf not in self._fastpath_allowed_confidences():
            return None
        return x, y, conf

    def _check_duplicate_point_sync(self, nx: float, ny: float, target: str) -> dict[str, Any] | None:
        """Duplicate-click guard using the planner's own candidate point (no grounder call)."""
        prev = self._last_unverified_click
        if not prev:
            return None
        try:
            window = float(os.environ.get("LUOZI_DUPLICATE_WINDOW_S", "8.0") or 8.0)
        except ValueError:
            window = 8.0
        if prev.get("wrong_app"):
            try:
                window = max(window, float(os.environ.get("LUOZI_WRONG_APP_WINDOW_S", "120") or 120))
            except ValueError:
                window = max(window, 120.0)
        age = time.time() - float(prev.get("ts", 0.0))
        if age < 0 or age > window:
            self._last_unverified_click = None
            return None
        dist = ((nx - float(prev.get("nx", 0.0))) ** 2 + (ny - float(prev.get("ny", 0.0))) ** 2) ** 0.5
        try:
            radius_px = float(os.environ.get("LUOZI_DUPLICATE_RADIUS_PX", "18") or 18)
        except ValueError:
            radius_px = 18.0
        radius_norm = max(1.0, radius_px / 1024.0 * 1000.0)
        if dist <= radius_norm:
            hint = (
                "上一次点击该位置后没有观察到确认变化，系统已阻止重复点击。"
                "请不要再次点击相同位置；先检查最新画面/状态，必要时 ask_user；"
                "仍无法确认就如实 finish(success=false)。"
            )
            if prev.get("wrong_app"):
                hint = (
                    f"上一次在同一位置打开的是“{prev.get('wrong_app_title') or '其他应用'}”，"
                    f"不是目标应用“{prev.get('expected_app') or '目标'}”；已阻止重复点击同一位置。"
                    "请重新找真正匹配的图标（可改用 Win 搜索应用名），或 ask_user；不要再次点这里。"
                )
            return {
                "ok": False,
                "executed": False,
                "verified": False,
                "needs_clarification": True,
                "reason": "duplicate_click_blocked",
                "error": "duplicate_click_blocked",
                "hint": hint,
                "target": target,
            }
        return None

    def _wait_planner_click_change_sync(
        self, before: Any, px: float, py: float, fw: int, fh: int
    ) -> tuple[bool, dict[str, Any]]:
        """Adaptive verification for the planner-direct fast path (local + sensitive global)."""
        try:
            from vision_policy import DEFAULT_CHANGE_THRESHOLDS, frame_change, is_visual_change
        except Exception:
            DEFAULT_CHANGE_THRESHOLDS = None  # type: ignore[assignment]
        margin_x, margin_y = 120.0, 90.0
        local = (
            max(0.0, px - margin_x), max(0.0, py - margin_y),
            min(float(fw), px + margin_x), min(float(fh), py + margin_y),
        )
        last_info: dict[str, Any] = {}
        for delay in self._env_delays("LUOZI_VERIFY_POLL_MS", "100,120,140"):
            time.sleep(delay)
            if self._abort.is_set():
                return False, {"cancelled": True}
            after = self._capture_native_frame()
            global_changed, info = self._sensitive_screen_changed(before, after)
            local_changed = False
            if DEFAULT_CHANGE_THRESHOLDS is not None:
                try:
                    ch = frame_change(before, after, bbox=local, thresholds=DEFAULT_CHANGE_THRESHOLDS)
                    local_changed = bool(is_visual_change(ch, DEFAULT_CHANGE_THRESHOLDS))
                except Exception:
                    pass
            last_info = {**(info or {}), "local_changed": local_changed}
            if global_changed or local_changed:
                return True, last_info
        return False, last_info

    def _latest_user_text(self) -> str:
        best, best_ts = "", -1.0
        for item in self.transcripts.values():
            if item.get("role") != "user":
                continue
            text = str(item.get("text") or "").strip()
            if not text:
                continue
            try:
                ts = float(item.get("ts") or 0.0)
            except (TypeError, ValueError):
                ts = 0.0
            if ts >= best_ts:
                best, best_ts = text, ts
        return best

    @staticmethod
    def _find_app_group(text: str) -> tuple[str, tuple[str, ...]] | None:
        low = str(text or "").casefold()
        if not low:
            return None
        for app, aliases in APP_TITLE_GROUPS:
            if any(alias.casefold() in low for alias in aliases):
                return app, aliases
        return None

    def _expected_launch_app(self, target: str) -> dict[str, Any] | None:
        """Infer an expected app only for launch-intent clicks (not in-app buttons)."""
        target = str(target or "")
        latest = self._latest_user_text()
        target_group = self._find_app_group(target)
        user_group = self._find_app_group(latest)
        target_context = bool(_LAUNCH_LOCATION_RE.search(target) or _LAUNCH_VERB_RE.search(target))
        user_launch = bool(_LAUNCH_VERB_RE.search(latest)) and user_group is not None
        if target_context:
            # "桌面上的微信图标"/"打开微信": target is clearly an icon/launch click.
            group = target_group or (user_group if user_launch else None)
        elif user_launch:
            # Plain target "微信" or a generic visual description ("那个绿色图标")
            # while the user explicitly said "打开微信". A target naming a
            # *different* app than the user's request is not treated as launch.
            if target_group is not None:
                if target_group[0] != user_group[0]:
                    return None
                group = user_group
            elif re.search(r"(图标|快捷方式|应用|程序)", target):
                group = user_group
            else:
                # Unrelated in-app control (e.g. a red "stop/close" button on a
                # popup) must never be hijacked into launching the app the
                # user mentioned earlier. Only actual icon/app descriptions
                # qualify when the target itself has no app name.
                return None
        else:
            # In-app buttons / unrelated controls (e.g. "WPS 窗口关闭按钮")
            # must not be treated as launching the user's earlier app request.
            return None
        if group is None:
            return None
        app, aliases = group
        return {"app": app, "aliases": tuple(aliases), "target": target}

    @staticmethod
    def _get_foreground_window_title() -> str:
        if os.name != "nt":
            return ""
        try:
            import ctypes

            user32 = ctypes.windll.user32
            hwnd = user32.GetForegroundWindow()
            if not hwnd:
                return ""
            length = int(user32.GetWindowTextLengthW(hwnd))
            buf = ctypes.create_unicode_buffer(max(2, length + 2))
            user32.GetWindowTextW(hwnd, buf, len(buf))
            return str(buf.value).strip()
        except Exception:
            return ""

    @staticmethod
    def _title_matches_app(title: str, aliases: tuple[str, ...] | list[str]) -> bool:
        text = str(title or "").casefold()
        if not text:
            return False
        return any(str(a).casefold() in text for a in aliases)

    def _wait_expected_app_title(self, expected: dict[str, Any], timeout: float | None = None) -> tuple[str, bool]:
        if timeout is None:
            try:
                timeout = max(0.0, min(5.0, float(os.environ.get("LUOZI_APP_VERIFY_TIMEOUT_S", "1.5"))))
            except ValueError:
                timeout = 1.5
        timeout = max(0.0, min(10.0, float(timeout)))
        deadline = time.monotonic() + timeout
        title = ""
        while True:
            title = self._get_foreground_window_title()
            if title and self._title_matches_app(title, expected.get("aliases") or ()):
                return title, True
            if time.monotonic() >= deadline:
                return title, False
            time.sleep(0.08)

    def _apply_app_launch_guard(self, target: str, d: dict[str, Any]) -> dict[str, Any]:
        """v2.2.1: opening the wrong app is a visible change too — verify the foreground window.

        Bug fixed: target "桌面上微信图标" was grounded to the WPS taskbar icon,
        clicking it opened WPS; the pixel diff said verified=true and finish
        claimed "已打开微信". For launch-intent clicks we now require the
        expected app name in the real foreground window title. If another app
        is foreground, mark unverified/needs_clarification, expose the actual
        title to the planner, and arm a longer wrong-app duplicate guard.
        """
        expected = self._expected_launch_app(target)
        if expected is None:
            self._last_click_app_guard = None
            return d
        if not d.get("ok") or not d.get("executed"):
            return d
        title, matched = self._wait_expected_app_title(expected)
        if title:
            d["window_title"] = title
        d["expected_app"] = expected["app"]
        if matched:
            d["verified"] = True
            d["needs_clarification"] = False
            d["reason"] = "app_launch_window_verified"
            d["app_window_verified"] = True
            d["hint"] = (
                f"已确认前台窗口是目标应用“{title}”。若这已是用户要求的最终状态，"
                "请立即调用 finish(summary=..., success=true)；不要重复打开同一应用。"
            )
            d.pop("wrong_app", None)
            self._last_click_app_guard = {
                "app": expected["app"],
                "aliases": list(expected["aliases"]),
                "target": target,
                "ts": time.time(),
                "wrong": False,
            }
            return d
        if not title:
            # Window title unavailable (e.g. unusual full-screen app): do not
            # falsely reject; fall back to the existing visual evidence.
            self._last_click_app_guard = {
                "app": expected["app"],
                "aliases": list(expected["aliases"]),
                "target": target,
                "ts": time.time(),
                "wrong": False,
            }
            return d
        d["verified"] = False
        d["needs_clarification"] = True
        d["reason"] = "app_launch_window_mismatch"
        d["app_window_verified"] = False
        d["wrong_app"] = True
        d["wrong_app_title"] = title
        d["hint"] = (
            f"点击后前台窗口是“{title}”，不是目标应用“{expected['app']}”。很可能点错了图标/快捷方式。"
            "不要原样重复相同 target/位置，也不要声称已打开目标；请重新看最新画面中的图标文字与外观，"
            "可尝试按 Win 键搜索应用名，或 ask_user。"
        )
        self._wrong_app_memory = {
            "expected_app": expected["app"],
            "wrong_title": title,
            "target": target,
            "ts": time.time(),
        }
        self._last_click_app_guard = {
            "app": expected["app"],
            "aliases": list(expected["aliases"]),
            "target": target,
            "ts": time.time(),
            "wrong": True,
            "wrong_title": title,
        }
        return d

    @staticmethod
    def _find_start_menu_app_shortcut(aliases: tuple[str, ...] | list[str]) -> str | None:
        """Find the visible Start-menu .lnk for a known app (no PowerShell/UIA needed)."""
        if os.name != "nt":
            return None
        roots = [
            r"C:\ProgramData\Microsoft\Windows\Start Menu\Programs",
            os.path.join(os.environ.get("APPDATA") or "", r"Microsoft\Windows\Start Menu\Programs"),
        ]
        wanted = [str(a).casefold() for a in aliases if str(a).strip()]
        best: tuple[int, int, str] | None = None
        for root in roots:
            if not root or not os.path.isdir(root):
                continue
            try:
                for dirpath, _dirs, files in os.walk(root):
                    for fn in files:
                        if not fn.lower().endswith(".lnk"):
                            continue
                        stem = os.path.splitext(fn)[0]
                        low = stem.casefold()
                        if any(x in low for x in ("卸载", "uninstall", "unins")):
                            continue
                        for alias in wanted:
                            if alias and alias in low:
                                # Prefer exact stem matches, then shorter names
                                # (微信.lnk over 企业微信.lnk when target is 微信).
                                score = (0 if low == alias else 1, len(low))
                                cand = (score[0], score[1], os.path.join(dirpath, fn))
                                if best is None or cand < best:
                                    best = cand
                                break
            except OSError:
                continue
        return best[2] if best is not None else None

    @staticmethod
    def _launch_app_path(path: str) -> bool:
        """Launch a Windows shortcut. Kept separate so tests can stub it."""
        if os.name != "nt" or not path or not os.path.exists(path):
            return False
        try:
            os.startfile(path)  # type: ignore[attr-defined]
            return True
        except Exception:
            return False

    def _try_system_app_launch_sync(self, target: str) -> tuple[dict[str, Any], str] | None:
        """v2.2.2: for recognized app-launch intents, open the installed app via its
        Start-menu shortcut and verify the foreground window, instead of guessing
        a possibly-covered desktop icon with grounding.

        This is deliberately an app-launch accelerator: generic in-app UI actions
        stay pure-vision. Set LUOZI_SYSTEM_APP_LAUNCH=0 to require visual icon
        clicking for launches too.
        """
        disabled = os.environ.get("LUOZI_SYSTEM_APP_LAUNCH", "1").lower() in {"0", "false", "no", "off"}
        if disabled or os.name != "nt":
            return None
        expected = self._expected_launch_app(target)
        if expected is None:
            return None
        try:
            path = self._find_start_menu_app_shortcut(expected["aliases"])
        except Exception:
            path = None
        if not path:
            return None
        try:
            launched = self._launch_app_path(path)
        except Exception:
            launched = False
        if not launched:
            return None
        try:
            timeout = max(0.5, min(10.0, float(os.environ.get("LUOZI_SYSTEM_LAUNCH_TIMEOUT_S", "4.0"))))
        except ValueError:
            timeout = 4.0
        title, matched = self._wait_expected_app_title(expected, timeout=timeout)
        if not matched:
            return None
        self._last_click_app_guard = {
            "app": expected["app"],
            "aliases": list(expected["aliases"]),
            "target": target,
            "ts": time.time(),
            "wrong": False,
            "system_launcher": True,
        }
        self._wrong_app_memory = None
        raw: dict[str, Any] = {
            "ok": True,
            "executed": True,
            "verified": True,
            "reason": "app_launched_via_system",
            "confidence": 1.0,
            "app_launched": True,
            "system_launcher": True,
            "launcher": "start_menu_shortcut",
            "launcher_path": path,
            "expected_app": expected["app"],
            "window_title": title,
            "app_window_verified": True,
            "hint": (
                f"已通过系统启动器打开“{expected['app']}”（前台窗口：“{title}”）。"
                "若这已达到用户要求的最终状态，请立即调用 finish(summary=..., success=true)；不要重复打开。"
            ),
        }
        detail = f"系统启动器打开“{expected['app']}”（{os.path.basename(path)}）→ 已确认前台窗口“{title}”"
        return raw, detail

    def _run_planner_fastpath_sync(
        self,
        pointer: Any,
        frame: Any,
        fw: int,
        fh: int,
        target: str,
        button: str,
        clicks: int,
        expect_change: bool,
        args: dict[str, Any],
    ) -> tuple[dict[str, Any], str] | None:
        """v2.2: click the planner's visual coordinate candidate immediately; verify; fast-eye heals if needed.

        The planner sees the same screenshot, so its `approx_point` can be acted
        on without waiting ~1-2.5s for grounding. A background fast-eye locate is
        started in parallel as a safety net: if the first click shows no change,
        a credible different grounder hit is clicked once as a correction. The
        regular grounder is still used when no candidate/low confidence is given.
        """
        # v2.2.4: default OFF. Real-time high-confidence approx_point was
        # observed clicking the wrong icon (DeepSeek→Youdao; earlier WPS).
        # Keep the fast path opt-in only after calibration; reliability first.
        if os.environ.get("LUOZI_PLANNER_FASTPATH", "0").lower() in {"0", "false", "no", "off"}:
            return None
        approx = self._fastpath_approx_point(args)
        if approx is None:
            return None
        ax, ay, conf = approx
        px, py = ax / 1000.0 * fw, ay / 1000.0 * fh
        blocked = self._check_duplicate_point_sync(ax, ay, target)
        if blocked is not None:
            return blocked, f"慢脑坐标候选被重复点击保护阻止：“{target}”（上一次点击尚未确认生效）"
        self._fastpath_stats["used"] = int(self._fastpath_stats.get("used", 0)) + 1

        # Parallel safety net: start fast-eye grounding now, do not wait before clicking.
        bg: dict[str, Any] = {"done": threading.Event(), "hit": None, "error": None}

        def _bg_locate() -> None:
            try:
                bg["hit"] = pointer.locate(frame, target)
            except Exception as exc:  # noqa: BLE001
                bg["error"] = f"{type(exc).__name__}: {exc}"
            finally:
                bg["done"].set()

        threading.Thread(target=_bg_locate, daemon=True, name="luozi-fastpath-grounder").start()

        if self._abort.is_set():
            return {"ok": False, "executed": False, "verified": False, "reason": "cancelled", "error": "用户已停止执行"}, "用户已停止执行"
        try:
            out = self.executor.run("click", {"x": ax, "y": ay, "button": button, "clicks": clicks}, self._abort)
        except ActionAborted:
            return {"ok": False, "executed": False, "verified": False, "reason": "cancelled", "error": "用户已停止执行"}, "用户已停止执行"
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "executed": False, "verified": False, "reason": "click_failed", "error": f"{type(exc).__name__}: {exc}"}, f"慢脑坐标点击失败：{type(exc).__name__}: {exc}"
        if not out.get("ok"):
            err = str(out.get("error") or out.get("detail") or "click failed")
            return {"ok": False, "executed": False, "verified": False, "reason": "click_failed", "error": err}, f"慢脑坐标点击失败：{err}"

        conf_num = {"high": 0.95, "medium": 0.85, "low": 0.70}.get(conf, 0.85)
        base: dict[str, Any] = {
            "ok": True,
            "executed": True,
            "confidence": conf_num,
            "planner_fastpath": True,
            "planner_point": [ax, ay],
            "planner_confidence": conf,
            "center": [px, py],
            "bbox": None,
        }
        if not expect_change:
            raw = {**base, "verified": False, "reason": "planner_point_no_change_expected", "hint": "本轮按慢脑坐标直点，未要求变化验证；请检查最新画面。若已达成目标立即 finish。"}
            raw = self._apply_app_launch_guard(target, raw)
            if raw.get("verified"):
                self._fastpath_stats["verified"] = int(self._fastpath_stats.get("verified", 0)) + 1
                detail = f"慢脑坐标直点并已确认前台应用“{raw.get('window_title') or raw.get('expected_app')}”：“{target}” @ ({ax:.0f}, {ay:.0f})/1000"
                return raw, detail
            self._fastpath_stats["unverified"] = int(self._fastpath_stats.get("unverified", 0)) + 1
            detail = f"慢脑坐标直点“{target}” @ ({ax:.0f}, {ay:.0f})/1000（未要求变化验证）"
            return raw, detail
        changed, info = self._wait_planner_click_change_sync(frame, px, py, fw, fh)
        raw = {
            **base,
            "verified": bool(changed),
            "reason": "planner_point_verified" if changed else "planner_point_clicked_no_change",
            "verification": info,
        }
        # v2.2.1: a visible change is not enough for "open app" — check the
        # actual foreground window title (fixes WeChat→WPS false success).
        raw = self._apply_app_launch_guard(target, raw)
        if raw.get("verified"):
            self._fastpath_stats["verified"] = int(self._fastpath_stats.get("verified", 0)) + 1
            if raw.get("reason") == "app_launch_window_verified":
                detail = f"慢脑坐标直点并已确认前台应用“{raw.get('window_title') or raw.get('expected_app')}”：“{target}” @ ({ax:.0f}, {ay:.0f})/1000（无需等待快眼）"
            else:
                detail = f"慢脑坐标直点并已看到变化“{target}” @ ({ax:.0f}, {ay:.0f})/1000（像素 {px:.0f}, {py:.0f}；无需等待快眼）"
            return raw, detail

        # First click did not verify: wait briefly for the background fast-eye result.
        try:
            wait_s = max(0.0, min(4.0, float(os.environ.get("LUOZI_FASTPATH_BG_WAIT_MS", "1200")) / 1000.0))
        except ValueError:
            wait_s = 1.2
        wait_started = time.monotonic()
        bg["done"].wait(wait_s)
        self._fastpath_stats["background_wait_ms"] = round(
            float(self._fastpath_stats.get("background_wait_ms", 0.0)) + (time.monotonic() - wait_started) * 1000.0, 1
        )
        hit = bg.get("hit")
        hit_ok = bool(getattr(hit, "ok", False)) if hit is not None else False
        hc = getattr(hit, "center", None) if hit is not None else None
        hconf = getattr(hit, "confidence", None) if hit is not None else None
        try:
            th = float(getattr(pointer, "confidence_threshold", 0.70))
        except Exception:
            th = 0.70
        dist_norm: float | None = None
        hx = hy = hnx = hny = 0.0
        credible = False
        if hit_ok and hc is not None and hconf is not None:
            try:
                hx, hy = float(hc[0]), float(hc[1])
                hnx, hny = hx / max(1, fw) * 1000.0, hy / max(1, fh) * 1000.0
                dist_norm = ((hnx - ax) ** 2 + (hny - ay) ** 2) ** 0.5
                credible = float(hconf) >= th
            except (TypeError, ValueError, IndexError):
                credible = False
        try:
            min_corr = max(0.0, float(os.environ.get("LUOZI_FASTPATH_CORRECTION_MIN_NORM", "25") or 25))
        except ValueError:
            min_corr = 25.0

        if credible and dist_norm is not None and dist_norm >= min_corr and not self._abort.is_set():
            self._fastpath_stats["corrected"] = int(self._fastpath_stats.get("corrected", 0)) + 1
            try:
                out2 = self.executor.run("click", {"x": hnx, "y": hny, "button": button, "clicks": clicks}, self._abort)
            except ActionAborted:
                return {"ok": False, "executed": False, "verified": False, "reason": "cancelled", "error": "用户已停止执行"}, "用户已停止执行"
            except Exception as exc:  # noqa: BLE001
                out2 = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if out2.get("ok"):
                changed2, info2 = self._wait_planner_click_change_sync(frame, hx, hy, fw, fh)
                raw2 = {
                    **base,
                    "verified": bool(changed2),
                    "reason": "planner_point_corrected_by_grounder" if changed2 else "planner_point_and_grounder_unverified",
                    "center": [hx, hy],
                    "confidence": float(hconf),
                    "correction_used": True,
                    "correction_distance_norm": round(dist_norm, 1),
                    "verification": info2,
                }
                raw2 = self._apply_app_launch_guard(target, raw2)
                if raw2.get("verified"):
                    self._fastpath_stats["corrected_verified"] = int(self._fastpath_stats.get("corrected_verified", 0)) + 1
                    self._fastpath_stats["verified"] = int(self._fastpath_stats.get("verified", 0)) + 1
                    detail = (
                        f"慢脑坐标未确认，快眼兜底修正后点击并已看到变化“{target}” @ ({hnx:.0f}, {hny:.0f})/1000"
                        f"（像素 {hx:.0f}, {hy:.0f}；较慢脑点偏离 {dist_norm:.0f}/1000）"
                    )
                    return raw2, detail
                self._fastpath_stats["unverified"] = int(self._fastpath_stats.get("unverified", 0)) + 1
                raw2["needs_clarification"] = True
                if not raw2.get("hint"):
                    raw2["hint"] = "慢脑坐标未确认，快眼修正点击后新帧仍无变化；不要立即重复同一位置，请检查最新画面或 ask_user。"
                detail = f"慢脑坐标未确认，快眼修正点击“{target}” @ ({hnx:.0f}, {hny:.0f})/1000 后仍未观察到变化"
                return raw2, detail

        self._fastpath_stats["unverified"] = int(self._fastpath_stats.get("unverified", 0)) + 1
        if raw.get("wrong_app"):
            # Preserve the actionable wrong-app mismatch/hint so the planner
            # sees e.g. foregroundWindow=WPS instead of a generic "no change".
            detail = (
                f"慢脑坐标直点“{target}”后前台窗口是“{raw.get('window_title')}”，"
                f"不是目标应用“{raw.get('expected_app')}”（疑似点错图标）"
            )
            return raw, detail
        if credible and dist_norm is not None and dist_norm < min_corr:
            reason = "planner_point_unverified_grounder_agrees"
            hint = "慢脑坐标点击后未看到变化，快眼也指向同一附近位置；不要立即重复点击，先看最新画面或 ask_user。"
        elif bg["done"].is_set():
            reason = "planner_point_unverified"
            hint = "慢脑坐标点击后未看到变化；快眼兜底未给出可信的不同位置。不要立即重复点击，请检查最新画面或 ask_user。"
        else:
            reason = "planner_point_unverified"
            hint = "慢脑坐标点击后未看到变化；快眼兜底尚未完成或不可用。不要立即重复点击，先检查最新画面或 ask_user。"
        raw = {**base, "verified": False, "needs_clarification": True, "reason": reason, "hint": hint}
        detail = f"慢脑坐标直点“{target}” @ ({ax:.0f}, {ay:.0f})/1000（像素 {px:.0f}, {py:.0f}）未观察到变化"
        return raw, detail

    def _run_vision_pointer_sync(self, name: str, args: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """Worker-thread body: pure-vision ground→preview/click→verify."""
        pointer = self._get_vision_pointer()
        frame = self._capture_native_frame()
        fw, fh = frame.size
        target = str(args.get("target") or "").strip()
        button = str(args.get("button") or "left")
        if name == "visual_click":
            if not target:
                return {"ok": False, "error": "target description is empty", "reason": "missing_target"}, "缺少 target 描述"
            launched = self._try_system_app_launch_sync(target)
            if launched is not None:
                launched_raw, launched_detail = launched
                self._update_unverified_click_after("visual_click", launched_raw, target, fw, fh)
                return launched_raw, launched_detail
            click_count = max(1, min(3, int(args.get("clicks") or 1)))
            fast = self._run_planner_fastpath_sync(
                pointer, frame, fw, fh, target, button, click_count,
                bool(args.get("expect_change", True)), args,
            )
            if fast is not None:
                fast_raw, fast_detail = fast
                self._update_unverified_click_after("visual_click", fast_raw, target, fw, fh)
                return fast_raw, fast_detail
            blocked = self._check_duplicate_click_sync(pointer, frame, target, fw, fh)
            if blocked is not None:
                return blocked, f"已阻止重复点击同一位置：“{target}”（上一次点击尚未确认生效）"
            pr = pointer.click(
                frame,
                target,
                clicks=click_count,
                button=button,
                verify=None if args.get("expect_change", True) else "none",
                abort=self._abort,
            )
        elif name == "visual_move":
            if not target:
                return {"ok": False, "error": "target description is empty", "reason": "missing_target"}, "缺少 target 描述"
            pr = pointer.move(frame, target, abort=self._abort)
        elif name == "drag":
            from_target = str(args.get("from_target") or "").strip()
            to_target = str(args.get("to_target") or "").strip()
            if not from_target or not to_target:
                return {"ok": False, "error": "drag requires from_target and to_target", "reason": "missing_target"}, "缺少拖动目标描述"
            pr = pointer.drag(frame, from_target, to_target, button=button, abort=self._abort)
        elif name == "scroll":
            amount = int(args.get("amount") or 0)
            if amount == 0:
                return {"ok": False, "error": "amount must not be 0"}, "滚动量不能为 0"
            pr = pointer.move(frame, target, abort=self._abort)
            if pr.ok and not pr.needs_clarification and not self._abort.is_set():
                out = self.executor.run("scroll", {"amount": amount}, self._abort)
                d = pr.to_dict()
                d["ok"] = bool(out.get("ok"))
                d["executed"] = bool(out.get("ok"))
                d["reason"] = "scrolled" if out.get("ok") else "scroll_failed"
                d["error"] = out.get("error")
                d["detail"] = f"纯视觉定位“{target}”后滚动 {'下' if amount > 0 else '上'} {abs(amount)} 格"
                if d["ok"]:
                    try:
                        changed, info = self._wait_for_sensitive_change_sync(frame)
                        d["verified"] = bool(changed)
                        d["secondary_verify"] = info
                        if changed:
                            d["reason"] = "scrolled_verified"
                        else:
                            d["reason"] = "scrolled_no_visible_change"
                    except Exception:
                        d["verified"] = False
                else:
                    d["verified"] = False
                pr_dict = d
            else:
                pr_dict = pr.to_dict()
        else:
            return {"ok": False, "error": f"unsupported pure vision tool {name!r}"}, f"未知视觉工具 {name}"

        # Convert native-frame center to the 1024-wide model frame marker.
        try:
            center = getattr(pr, "center", None)
            if center is not None and fw > 0 and fh > 0 and self.last_frame_w and self.last_frame_h:
                self._pointer_pixel = (
                    float(center[0]) / fw * float(self.last_frame_w),
                    float(center[1]) / fh * float(self.last_frame_h),
                )
        except Exception:
            pass
        d = pr_dict if "pr_dict" in locals() else pr.to_dict()
        # Second-chance global diff for unverified click/drag: some small UI
        # changes (status text far from the button) may be below the pointer's
        # conservative local thresholds. Still only record verified when a
        # real pixel difference is detected.
        if (
            name in {"visual_click", "drag"}
            and d.get("ok")
            and not d.get("verified")
            and not d.get("needs_clarification")
        ):
            try:
                changed, info = self._wait_for_sensitive_change_sync(frame)
                d["secondary_verify"] = info
                if changed:
                    d["verified"] = True
                    d["reason"] = "secondary_visual_change_detected"
            except Exception:
                pass
        if name == "visual_click" and d.get("ok") and d.get("executed"):
            d = self._apply_app_launch_guard(target, d)
        self._update_unverified_click_after(name, d, target, fw, fh)
        target_label = target or f"{args.get('from_target', '')} → {args.get('to_target', '')}"
        if name == "visual_click":
            action_verb = "点击" + ("并已看到变化" if d.get("verified") else "")
        elif name == "visual_move":
            action_verb = "移动准星" + ("（低置信度，仅预览）" if d.get("needs_clarification") else "")
        elif name == "drag":
            action_verb = "拖动"
        else:
            action_verb = "滚动"
        if d.get("ok"):
            detail = f"纯视觉{action_verb}“{target_label}”"
            if d.get("center"):
                c = d["center"]
                detail += f" @ ({c[0]:.0f}, {c[1]:.0f})px"
            if d.get("confidence") is not None:
                detail += f"，置信度 {float(d['confidence']):.2f}"
            if not d.get("verified") and name in {"visual_click", "drag"}:
                detail += "（未观察到明显变化）"
        else:
            detail = f"纯视觉{action_verb}“{target_label}”未执行：{d.get('reason') or d.get('error') or 'failed'}"
        return d, detail

    @staticmethod
    def _vision_observation(name: str, target: str, raw: dict[str, Any], detail: str) -> dict[str, Any]:
        """The planner only sees structured outcomes, never pixel coordinates."""
        obs: dict[str, Any] = {
            "tool": name,
            "target": target,
            "ok": bool(raw.get("ok")),
            "executed": bool(raw.get("executed", raw.get("ok"))),
            "verified": bool(raw.get("verified")),
            "needs_clarification": bool(raw.get("needs_clarification")),
            "reason": raw.get("reason") or "",
            "detail": detail,
        }
        if raw.get("confidence") is not None:
            try:
                obs["confidence"] = round(float(raw["confidence"]), 3)
            except (TypeError, ValueError):
                pass
        if raw.get("error"):
            obs["error"] = str(raw["error"])[:300]
        if raw.get("attempts") is not None:
            obs["attempts"] = int(raw["attempts"])
        if raw.get("previewed"):
            obs["previewed"] = True
        if raw.get("hint"):
            obs["hint"] = str(raw["hint"])[:500]
        if raw.get("window_title"):
            obs["foregroundWindow"] = str(raw["window_title"])[:200]
        if raw.get("expected_app"):
            obs["expectedApp"] = str(raw["expected_app"])[:100]
        if raw.get("app_window_verified") is not None:
            obs["appWindowVerified"] = bool(raw["app_window_verified"])
        return obs

    async def _apply_vision_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "ask_user":
            question = str(args.get("question") or "").strip()
            if not question:
                return {"ok": False, "error": "question is empty"}
            self.phase = "listening"
            await self._status()
            return {
                "ok": True,
                "asked": True,
                "question": question[:400],
                "hint": "问题将显示给用户；在用户回答之前不要执行旧计划的动作。",
            }
        if "_invalid" in args:
            return {"ok": False, "error": "invalid arguments JSON"}
        if self.finish_summary is not None:
            return {"ok": False, "error": "This task is already marked finished. Do not call more action tools for it."}
        if not self._running or self.qwen is None:
            return {"ok": False, "error": "session is not running"}
        self.phase = "executing"
        await self._status()
        started = time.time()
        target = str(args.get("target") or args.get("from_target") or "").strip()
        if name == "visual_click":
            self._last_planner_approx = {
                "approx_point": args.get("approx_point"),
                "approx_confidence": args.get("approx_confidence"),
            }
        try:
            raw, detail = await asyncio.to_thread(self._run_vision_pointer_sync, name, args)
        except ActionAborted:
            raw, detail = {"ok": False, "error": "用户已停止执行", "reason": "cancelled"}, "用户已停止执行"
        except Exception as exc:  # noqa: BLE001
            raw = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "reason": "vision_action_error"}
            detail = f"纯视觉动作失败：{type(exc).__name__}: {exc}"
        observation = self._vision_observation(name, target, raw, detail)
        observation["expect_change"] = bool(args.get("expect_change", True)) if name == "visual_click" else True
        if raw.get("ok") and raw.get("verified") and not raw.get("hint"):
            observation["hint"] = (
                "已观察到画面变化。若这已经达到用户要求的最终状态，请立即调用 "
                "finish(summary=..., success=true) 结束任务；仅在文字里说“完成”不算任务结束。"
                "若还需要后续步骤，请继续调用工具。"
            )
        self._last_vision_observation = observation
        entry = {
            "name": name,
            "ok": bool(raw.get("ok")),
            "detail": detail,
            "ts": time.time(),
            "latency_ms": int((time.time() - started) * 1000),
            "vision": True,
        }
        if self.vision_mode == "pure":
            relevant = name in {"visual_click", "drag"} or (name == "scroll" and bool(args.get("target")))
            entry["evidence_relevant"] = bool(relevant)
            entry["verified"] = bool(raw.get("verified")) if relevant else False
            entry["expect_change"] = bool(args.get("expect_change", True)) if name == "visual_click" else True
            if raw.get("system_launcher"):
                entry["system_launcher"] = True
        self.actions.append(entry)
        self.actions = self.actions[-100:]
        if raw.get("ok"):
            self.last_action = detail
            self.executor.actions_done += 1
        await self.broadcast({"type": "action", "action": entry})
        if name in {"visual_move", "visual_click", "drag"} and raw.get("center") is not None:
            # Surface the pointer in the overlay/harness (the planner does not receive coordinates).
            try:
                await self.broadcast(
                    {
                        "type": "vision_point",
                        "target": target,
                        "center": list(raw["center"]),
                        "bbox": list(raw["bbox"]) if raw.get("bbox") else None,
                        "confidence": raw.get("confidence"),
                        "verified": bool(raw.get("verified")),
                    }
                )
            except Exception:
                pass
        await self._status()
        if raw.get("ok") and self._running and self.qwen is not None:
            await asyncio.sleep(0.08)
            try:
                await self._push_fresh_frame()
            except Exception:
                pass
        return observation

    async def _apply_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        monitor = getattr(self, "_action_monitor", None)
        if (
            monitor is not None
            and getattr(monitor, "exhausted", False)
            and name not in {"finish", "ask_user", "propose_plan", "predict_next"}
        ):
            return {
                "ok": False,
                "error": "recovery_exhausted",
                "message": "已连续自我纠正仍未通过验证，不能再继续盲目执行。",
                "hint": "请调用 ask_user 向用户说明当前情况并询问下一步，或如实 finish(success=false) 结束；不要重复旧动作，也不要宣称成功。",
            }
        if self.vision_mode == "pure":
            if name in {"visual_click", "visual_move", "ask_user"}:
                return await self._apply_vision_tool(name, args)
            if name == "drag" and (args.get("from_target") is not None or args.get("to_target") is not None):
                return await self._apply_vision_tool(name, args)
            if name == "scroll" and args.get("target"):
                return await self._apply_vision_tool(name, args)
        if name == "propose_plan":
            if "_invalid" in args:
                return {"ok": False, "error": "invalid arguments JSON"}
            goal = str(args.get("goal") or "").strip()
            raw_steps = args.get("steps") or []
            steps: list[dict[str, Any]] = []
            if isinstance(raw_steps, list):
                for raw in raw_steps:
                    if isinstance(raw, str):
                        title, detail = raw, ""
                    elif isinstance(raw, dict):
                        title = str(raw.get("title") or raw.get("step") or "").strip()
                        detail = str(raw.get("detail") or "").strip()
                    else:
                        continue
                    if not title:
                        continue
                    steps.append(
                        {
                            "n": len(steps) + 1,
                            "title": title[:180],
                            "detail": detail[:300],
                            "status": "planned",
                        }
                    )
            if not goal or not steps:
                return {"ok": False, "error": "propose_plan needs goal and at least one step"}
            self.plan_rev += 1
            self.plan = {
                "id": f"plan-{int(time.time() * 1000)}",
                "rev": self.plan_rev,
                "goal": goal[:300],
                "steps": steps[:7],
                "note": str(args.get("note") or "").strip()[:300],
                "updatedAt": time.time(),
            }
            self.prediction = None
            await self.broadcast({"type": "plan", "plan": self.plan, "prediction": None})
            return {"ok": True, "shown": True, "steps": len(steps), "revision": self.plan_rev}
        if name == "predict_next":
            if "_invalid" in args:
                return {"ok": False, "error": "invalid arguments JSON"}
            action = str(args.get("action") or "").strip()
            if not action:
                return {"ok": False, "error": "predict_next needs an action"}
            self.prediction = {
                "action": action[:240],
                "target": str(args.get("target") or "").strip()[:200],
                "confidence": _as_float(args.get("confidence"), 0.6),
                "reason": str(args.get("reason") or "").strip()[:300],
                "ts": time.time(),
            }
            await self.broadcast({"type": "prediction", "prediction": self.prediction})
            return {"ok": True, "shown": True}
        if name == "finish":
            if "_invalid" in args:
                return {"ok": False, "error": "invalid arguments JSON"}
            summary = str(args.get("summary") or "").strip()[:500] or "任务完成"
            success = bool(args.get("success", True))
            if success and self.vision_mode == "pure" and self.actions:
                relevant = [a for a in self.actions if a.get("evidence_relevant")]
                if not relevant:
                    return {
                        "ok": False,
                        "error": "finish_rejected_no_evidence",
                        "message": "本次任务还没有产生可验证的画面变化证据，不能仅凭自述判定完成。",
                        "hint": "只移动准星、等待或询问用户不算完成证据。请完成动作并确认新截图中的变化；无法确认时请 ask_user 或如实 finish(success=false)。",
                    }
                last_relevant = relevant[-1]
                if not last_relevant.get("verified"):
                    return {
                        "ok": False,
                        "error": "finish_rejected_unverified",
                        "message": "最近一步动作没有在新截图中观察到预期变化，不能仅凭自述判定完成。",
                        "hint": "请检查最新画面；若目标状态确已达成，请用新的画面证据核实后再 finish；若无法确认，请 ask_user 或如实 finish(success=false)。expect_change=false 不能绕过完成验收。",
                    }
                # v2.2.1: for app-launch clicks, final foreground window must
                # still match the expected app (blocks "opened WPS, claimed WeChat").
                guard = self._last_click_app_guard
                if guard is None:
                    # Keyboard launch path (Win search → type → Enter): no
                    # visual_click guard exists, but a pure "打开X" request
                    # still must end with X in the foreground.
                    latest = self._latest_user_text().strip()
                    m = re.match(r"^(?:请|帮我|麻烦|你)?\s*(?:打开|启动|运行|唤起|开启)\s*(.+?)(?:吧|。|！|!|\.)?$", latest)
                    if m and not re.search(r"(并|然后|再|后|和|，|,|及)", m.group(1)):
                        group = self._find_app_group(m.group(1))
                        if group is not None:
                            guard = {
                                "app": group[0],
                                "aliases": list(group[1]),
                                "ts": time.time(),
                                "wrong": False,
                                "from_user_text": True,
                            }
                if guard is not None:
                    try:
                        fresh = time.time() - float(guard.get("ts") or 0.0) <= 120.0
                    except (TypeError, ValueError):
                        fresh = False
                    if fresh:
                        title = self._get_foreground_window_title()
                        if title and not self._title_matches_app(title, guard.get("aliases") or ()):
                            return {
                                "ok": False,
                                "error": "finish_rejected_wrong_app",
                                "message": (
                                    f"前台窗口是“{title}”，不是目标应用“{guard.get('app')}”，不能判定为已打开目标应用。"
                                ),
                                "hint": (
                                    "不要声称目标应用已打开。请重新观察画面：找到文字/图标真正匹配的快捷方式；"
                                    "若桌面/任务栏找不到，可用 Win 键搜索应用名；仍不确定就 ask_user 或如实 finish(success=false)。"
                                ),
                                "foregroundWindow": title,
                                "expectedApp": guard.get("app"),
                            }
                if monitor is not None:
                    try:
                        allowed, info = monitor.finish_gate()
                    except Exception:
                        allowed, info = True, None
                    if not allowed:
                        rejection: dict[str, Any] = {
                            "ok": False,
                            "error": "finish_rejected_unresolved_error",
                            "message": "最近的动作异常/可疑尚未通过重新验证，不能直接判定任务成功。",
                            "hint": "请先重新观察画面：若上一步做错了，先纠正并确认目标状态真正达成；无法确认或已重试耗尽时请 ask_user 或如实 finish(success=false)。",
                        }
                        if isinstance(info, dict):
                            rejection.update(info)
                            rejection["ok"] = False
                        return rejection
            if not success:
                self.last_error = "任务未完成：" + summary
            self.finish_summary = summary
            self.executor.last_action = ("任务完成：" if success else "任务未完成：") + summary[:160]
            now = time.time()
            if self.plan:
                for step in self.plan.get("steps", []):
                    step["status"] = "done"
                self.plan["updatedAt"] = now
                await self.broadcast({"type": "plan", "plan": self.plan, "prediction": self.prediction})
            entry = {"name": "finish", "ok": True, "detail": summary, "ts": now}
            self.actions.append(entry)
            self.actions = self.actions[-100:]
            await self.broadcast({"type": "action", "action": entry})
            await self.broadcast({"type": "finished", "summary": summary})
            await self._status()
            return {"ok": True, "finished": True, "message": "任务已结束"}
        if name in ACTION_NAMES:
            if "_invalid" in args:
                return {"ok": False, "error": "invalid arguments JSON"}
            if self.finish_summary is not None:
                return {
                    "ok": False,
                    "error": "This task is already marked finished. Do not call more action tools for it.",
                }
            if not self._running or self.qwen is None:
                return {"ok": False, "error": "session is not running"}
            self.phase = "executing"
            await self._status()
            # Reflect progress in the visual plan: the first not-yet-started
            # step becomes active while the model performs its actions.
            if self.plan:
                steps = self.plan.get("steps", [])
                if steps and not any(s.get("status") == "active" for s in steps):
                    for s in steps:
                        if s.get("status", "planned") == "planned":
                            s["status"] = "active"
                            break
                    self.plan["updatedAt"] = time.time()
                    await self.broadcast({"type": "plan", "plan": self.plan, "prediction": self.prediction})
            # The model outputs pixel coordinates of the screenshot it saw
            # (normally 1024x640). The executor expects 0..1000 normalized
            # monitor coordinates, so convert here using the latest frame.
            self._remember_pointer_from_args(name, args)
            before_frame = None
            generic_evidence = self.vision_mode == "pure" and name in {"type_text", "press_key", "scroll"}
            if generic_evidence:
                try:
                    before_frame = await asyncio.to_thread(self._capture_native_frame)
                except Exception:
                    before_frame = None
            run_args, pixel_detail = self._pixel_args_for_executor(name, args)
            try:
                result = await asyncio.to_thread(self.executor.run, name, run_args, self._abort)
            except ActionAborted:
                result = {"ok": False, "error": "用户已停止执行"}
            except Exception as exc:
                result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            if name == "click_text" and result.get("ok"):
                point_norm = result.pop("point_norm", None)
                ocr_info = result.pop("ocr", None) or {}
                if point_norm:
                    fw, fh = float(self.last_frame_w or 1024), float(self.last_frame_h or 640)
                    self._pointer_pixel = (
                        point_norm[0] / 1000.0 * fw,
                        point_norm[1] / 1000.0 * fh,
                    )
                    clicks = int(args.get("clicks") or 1)
                    result["detail"] = (
                        f"OCR定位“{ocr_info.get('matched', args.get('text', ''))}”"
                        f"并点击画面像素 ({self._pointer_pixel[0]:.0f}, {self._pointer_pixel[1]:.0f}) ×{clicks}"
                    )
            if result.get("ok") and pixel_detail:
                # Give the model feedback in the same pixel-coordinate space
                # rather than physical-desktop pixels that could confuse it.
                result["detail"] = pixel_detail
            if generic_evidence and before_frame is not None:
                # Generic actions previously had no evidence at all. Capture a
                # before/after frame and use a sensitive change check so that
                # typing/pressing/scrolling can only count as verified when the
                # screen actually changed. (Global heuristic; not a semantic
                # state oracle, but closes the "everything is self-declared"
                # hole for non-click actions.)
                if result.get("ok"):
                    changed = False
                    info: dict[str, Any] = {}
                    for delay in self._env_delays("LUOZI_GENERIC_VERIFY_POLL_MS", "100,140,180"):
                        await asyncio.sleep(delay)
                        try:
                            after_frame = await asyncio.to_thread(self._capture_native_frame)
                            changed, info = await asyncio.to_thread(
                                self._sensitive_screen_changed, before_frame, after_frame
                            )
                        except Exception as exc:  # noqa: BLE001
                            changed, info = False, {"error": f"{type(exc).__name__}: {exc}"}
                        if changed:
                            break
                    result["verified"] = bool(changed)
                    result["secondary_verify"] = info
                    if changed:
                        # A real screen change from typing/pressing/scroll is
                        # new evidence; it resolves an earlier unverified-click
                        # concern and allows clicking nearby controls again.
                        self._last_unverified_click = None
                    base_detail = str(result.get("detail") or name)
                    result["detail"] = base_detail + ("，已确认画面变化" if changed else "，未观察到画面变化")
                else:
                    result["verified"] = False
            if result.get("ok"):
                if name == "mouse_move":
                    result["hint"] = (
                        "最新截图中的红色十字准星/红圈中心就是鼠标当前位置。"
                        "确认准星落在目标中心后再调用 click_here；若偏了，继续 mouse_move 微调。"
                    )
                elif name in {"click", "click_here", "click_text"}:
                    result["hint"] = "请检查这张操作后的新截图，确认目标状态确实发生了预期变化。"
                elif generic_evidence:
                    if result.get("verified"):
                        result["hint"] = (
                            "已检测到画面变化；请结合新截图核对最终状态。"
                            "若已完成，请立即调用 finish(summary=..., success=true)；仅在文字里说“完成”不算结束。"
                        )
                    else:
                        result["hint"] = "动作已派发，但未观察到屏幕变化；请检查焦点/输入框/窗口，不要直接声称成功。"
            detail = str(result.get("detail") or result.get("error") or name)
            entry = {"name": name, "ok": bool(result.get("ok")), "detail": detail, "ts": time.time()}
            if self.vision_mode == "pure":
                entry["evidence_relevant"] = bool(generic_evidence)
                entry["verified"] = bool(result.get("verified")) if generic_evidence else False
                entry["expect_change"] = True
            self.actions.append(entry)
            self.actions = self.actions[-100:]
            if result.get("ok"):
                self.last_action = detail
            await self.broadcast({"type": "action", "action": entry})
            await self._status()
            if result.get("ok") and self._running and self.qwen is not None:
                # Give the target application a moment to repaint, then push
                # a guaranteed fresh frame so the model sees its own result.
                try:
                    post_delay = max(0.0, min(1.5, float(os.environ.get("LUOZI_POST_ACTION_FRAME_DELAY", "0.12"))))
                except ValueError:
                    post_delay = 0.12
                await asyncio.sleep(post_delay)
                await self._push_fresh_frame()
            return result
        return {"ok": False, "error": f"unknown tool {name!r}"}

    def _pixel_args_for_executor(
        self, name: str, args: dict[str, Any]
    ) -> tuple[dict[str, Any], str | None]:
        """Convert Qwen's screenshot-pixel coordinates to 0..1000 monitor coords."""
        w = float(self.last_frame_w or 1024)
        h = float(self.last_frame_h or 640)
        out = dict(args)

        def axis(value: Any, size: float) -> float:
            try:
                v = float(value)
            except (TypeError, ValueError):
                return 0.0
            return max(0.0, min(1000.0, v / size * 1000.0))

        def pair(xk: str, yk: str) -> tuple[float, float] | None:
            if args.get(xk) is None or args.get(yk) is None:
                return None
            x, y = axis(args[xk], w), axis(args[yk], h)
            out[xk], out[yk] = x, y
            return float(args[xk]), float(args[yk])

        detail: str | None = None
        if name == "mouse_move":
            p = pair("x", "y")
            if p:
                detail = f"鼠标移动到画面像素 ({p[0]:.0f}, {p[1]:.0f})"
        elif name == "click":
            p = pair("x", "y")
            if p:
                button = str(args.get("button") or "left")
                clicks = int(args.get("clicks") or 1)
                detail = f"{button} 点击画面像素 ({p[0]:.0f}, {p[1]:.0f}) ×{clicks}"
        elif name == "click_here":
            button = str(args.get("button") or "left")
            clicks = int(args.get("clicks") or 1)
            if self._pointer_pixel is not None:
                detail = f"点击红色准星所在位置 ({self._pointer_pixel[0]:.0f}, {self._pointer_pixel[1]:.0f}) ×{clicks}"
            else:
                detail = f"{button} 在当前鼠标位置点击 ×{clicks}"
        elif name == "drag":
            a = pair("from_x", "from_y")
            b = pair("to_x", "to_y")
            if a and b:
                detail = f"拖动画面像素 ({a[0]:.0f}, {a[1]:.0f}) → ({b[0]:.0f}, {b[1]:.0f})"
        elif name == "scroll":
            p = pair("x", "y")
            amount = int(args.get("amount") or 0)
            detail = f"滚动{'向下' if amount > 0 else '向上'} {abs(amount)} 格"
            if p:
                detail += f"（位置 {p[0]:.0f}, {p[1]:.0f}）"
        return out, detail

    def _remember_pointer_from_args(self, name: str, args: dict[str, Any]) -> None:
        """Track where the pointer is in screenshot pixels for the reticle."""
        try:
            if name in {"mouse_move", "click"}:
                if args.get("x") is not None and args.get("y") is not None:
                    self._pointer_pixel = (float(args["x"]), float(args["y"]))
            elif name == "drag":
                if args.get("to_x") is not None and args.get("to_y") is not None:
                    self._pointer_pixel = (float(args["to_x"]), float(args["to_y"]))
            elif name == "scroll":
                if args.get("x") is not None and args.get("y") is not None:
                    self._pointer_pixel = (float(args["x"]), float(args["y"]))
        except (TypeError, ValueError):
            pass

    async def _push_fresh_frame(self) -> None:
        if self.qwen is None or not self._running:
            return
        try:
            grabber = ScreenGrabber()
            jpeg, width, height, diff = await asyncio.to_thread(grabber.grab)
            ts = time.time()
            self.last_frame_b64 = base64.b64encode(jpeg).decode("ascii")
            self.last_frame_w, self.last_frame_h, self.last_frame_ts = width, height, ts
            self.last_frame_was_sent = True
            self.frames_captured += 1
            self.frames_sent += 1
            self._last_model_frame_ts = ts
            await self.broadcast(
                {
                    "type": "frame",
                    "jpeg": self.last_frame_b64,
                    "width": width,
                    "height": height,
                    "ts": ts,
                    "diff": round(diff, 2),
                }
            )
            await self.qwen.send_audio(b"\x00\x00" * 480)
            await self.qwen.send_frame(
                await asyncio.to_thread(coordinate_grid_jpeg, jpeg, self._pointer_pixel)
            )
            await self.broadcast(
                {"type": "frame_meta", "width": width, "height": height, "ts": ts, "sent": True}
            )
        except Exception as exc:
            await self.broadcast({"type": "error", "message": f"刷新屏幕帧失败：{exc}"})

"""Local 落子 Luozi v2.0 server.

Run:
    .venv\\Scripts\\python.exe server.py --port 8766

The browser UI connects over loopback WebSocket. The API key stays in the
Python process and is never sent to the browser.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from chat_brain import (
    ChatAuthError,
    ChatBrain,
    ChatBrainError,
    ChatHTTPError,
    ChatInputError,
    ChatRateLimitError,
    ChatStreamError,
    ChatTransportError,
)
from engine import RealtimeDeckEngine
from qwen_client import DEFAULT_BASE, MODEL

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


def app_version() -> str:
    try:
        return (BASE_DIR / "VERSION").read_text(encoding="utf-8").strip() or "unknown"
    except Exception:
        return "unknown"


def load_api_key() -> str:
    """Process env first, then the saved Windows user environment variable."""
    key = (os.environ.get("DASHSCOPE_API_KEY") or "").strip()
    if key:
        return key
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as k:
                value, _ = winreg.QueryValueEx(k, "DASHSCOPE_API_KEY")
            return str(value).strip()
        except Exception:
            pass
    return ""


def create_app(
    *,
    model: str = MODEL,
    base_url: str = DEFAULT_BASE,
    test_audio_file: str | None = None,
    chat_history_path: str | Path | None = None,
) -> FastAPI:
    engine = RealtimeDeckEngine(
        load_api_key(), model=model, base_url=base_url, test_audio_file=test_audio_file
    )
    # v0.6 long-form conversation is independent of the realtime voice session:
    # it works even when the microphone/WS session has not been started.
    if chat_history_path is None:
        raw_history = os.environ.get("LUOZI_CHAT_HISTORY")
        if raw_history is None:
            base_dir = os.environ.get("APPDATA") or str(Path.home())
            resolved_history: str | Path | None = Path(base_dir) / "Luozi" / "chat_history.json"
        elif raw_history.strip().lower() in {"", "0", "off", "false", "no", "disabled"}:
            resolved_history = None
        else:
            resolved_history = Path(raw_history).expanduser()
    else:
        resolved_history = str(chat_history_path).strip() or None
    chat = ChatBrain(engine.api_key, history_path=resolved_history)
    chat_turn_lock = threading.Lock()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # Preload the local fast-eye model at backend startup instead of
        # waiting for the first user utterance; this removes the 6-15s cold
        # "thinking" pause after opening the app. Set LUOZI_PRELOAD_GROUNDER=0
        # to disable (e.g. on a machine where VRAM should stay free when idle).
        preload_task = None
        if engine.vision_mode == "pure" and os.environ.get("LUOZI_PRELOAD_GROUNDER", "1").lower() not in {"0", "false", "no", "off"}:
            preload_task = asyncio.create_task(engine._warm_grounder())
        try:
            yield
        finally:
            if preload_task is not None and not preload_task.done():
                preload_task.cancel()
                try:
                    await preload_task
                except BaseException:
                    pass
            await engine.stop_session()

    app = FastAPI(title="落子 Luozi", lifespan=lifespan)
    app.state.engine = engine
    app.state.chat = chat
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.get("/")
    async def index() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    @app.get("/api/health")
    async def health() -> dict[str, Any]:
        return {
            "ok": True,
            "hasKey": bool(engine.api_key),
            "model": engine.model,
            "phase": engine.phase,
            "app": "Luozi",
            "version": app_version(),
        }

    @app.get("/api/status")
    async def status() -> dict[str, Any]:
        return engine.status()

    # ------------------------------------------------------------ v0.6 chat
    def _ndjson(event: dict[str, Any]) -> str:
        return json.dumps(event, ensure_ascii=False) + "\n"

    def _chat_error_text(exc: BaseException) -> str:
        if isinstance(exc, ChatAuthError):
            if not chat.has_api_key:
                return "未配置 DASHSCOPE_API_KEY：请先配置 Qwen API Key 并重启服务，长文本对话无需启动实时语音。"
            return "Qwen API Key 无效或没有模型权限，请检查 DASHSCOPE_API_KEY。"
        if isinstance(exc, ChatRateLimitError):
            return "Qwen 接口限流或额度不足，请稍后再试或检查账户额度。"
        if isinstance(exc, ChatHTTPError):
            code = getattr(exc, "status_code", None)
            return f"文本模型接口返回错误（HTTP {code or '?'}），请稍后重试。"
        if isinstance(exc, ChatTransportError):
            return "无法连接文本模型服务，请检查网络后重试。"
        if isinstance(exc, ChatInputError):
            return "消息内容无效或过长，请调整后重试。"
        if isinstance(exc, ChatStreamError):
            return "文本模型响应流异常，请重试。"
        return "生成失败：" + (str(exc) or type(exc).__name__)[:300]

    @app.get("/api/chat")
    async def chat_state() -> dict[str, Any]:
        return {
            "ok": True,
            "messages": chat.get_history(),
            "model": chat.model,
            "busy": chat.busy,
            "max_tokens": chat.max_tokens,
            "has_key": chat.has_api_key,
            "version": app_version(),
        }

    @app.post("/api/chat")
    async def chat_send(request: Request) -> Any:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "请求格式错误，需要 JSON。"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "请求格式错误。"}, status_code=400)
        text = str(body.get("text") or "").strip()
        if not text:
            return JSONResponse({"ok": False, "error": "消息不能为空。"}, status_code=400)
        if len(text) > 60000:
            return JSONResponse({"ok": False, "error": "单条消息过长（上限 60000 字符）。"}, status_code=413)
        if not chat.has_api_key:
            return JSONResponse(
                {"ok": False, "error": "未配置 DASHSCOPE_API_KEY：请先配置 Qwen API Key 并重启服务。"},
                status_code=503,
            )
        # ChatBrain also has an internal turn lock; taking it here lets a
        # second concurrent HTTP request get a clean 409 instead of queueing.
        if not chat_turn_lock.acquire(blocking=False):
            return JSONResponse({"ok": False, "error": "上一条回复还在生成中，请稍候。"}, status_code=409)

        def event_stream():
            try:
                yield _ndjson({"type": "start", "model": chat.model, "ts": time.time()})
                parts: list[str] = []
                try:
                    for delta in chat.iter_reply(text):
                        parts.append(delta)
                        yield _ndjson({"type": "delta", "text": delta})
                    reply = "".join(parts)
                    history = chat.get_history()
                    yield _ndjson(
                        {
                            "type": "done",
                            "message": {"role": "assistant", "content": reply, "ts": time.time()},
                            "history_len": len(history),
                            "model": chat.model,
                        }
                    )
                except ChatBrainError as exc:
                    yield _ndjson({"type": "error", "message": _chat_error_text(exc)})
                except Exception as exc:  # noqa: BLE001
                    yield _ndjson({"type": "error", "message": _chat_error_text(exc)})
            finally:
                try:
                    chat_turn_lock.release()
                except RuntimeError:
                    pass

        return StreamingResponse(
            event_stream(),
            media_type="application/x-ndjson",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    @app.post("/api/chat/reset")
    async def chat_reset() -> Any:
        if chat.busy or chat_turn_lock.locked():
            return JSONResponse({"ok": False, "error": "正在生成中，请稍后再清空。"}, status_code=409)
        chat.reset()
        return {"ok": True, "messages": []}

    @app.post("/api/chat/insert")
    async def chat_insert(request: Request) -> Any:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"ok": False, "error": "请求格式错误。"}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "error": "请求格式错误。"}, status_code=400)
        text = str(body.get("text") or "")
        if not text.strip():
            return JSONResponse({"ok": False, "error": "要插入的文本为空。"}, status_code=400)
        if len(text) > 100000:
            return JSONResponse({"ok": False, "error": "要插入的文本过长（上限 100000 字符）。"}, status_code=413)
        try:
            delay_ms = float(body.get("delay_ms", 2500))
        except (TypeError, ValueError):
            delay_ms = 2500.0
        delay_s = max(0.0, min(10.0, delay_ms / 1000.0))
        result = await engine.insert_text_to_active(text, delay=delay_s)
        ok = bool(result.get("ok"))
        if ok:
            if delay_s > 0:
                message = f"将在 {delay_s:.1f} 秒后粘贴到当前前台窗口；请尽快切换到目标输入框（共 {len(text)} 字）。"
            else:
                message = f"已粘贴 {len(text)} 字到当前前台窗口。"
        else:
            message = str(result.get("error") or "粘贴失败，请确认目标窗口已聚焦。")
        return JSONResponse({"ok": ok, "message": message, "error": None if ok else message, "chars": len(text)})

    # --------------------------------------------------- v0.6 structured tools
    async def _system_call(name: str, args: dict[str, Any]) -> dict[str, Any]:
        try:
            import system_tools
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"结构化工具不可用：{type(exc).__name__}: {exc}"[:300]}
        return await asyncio.to_thread(system_tools.dispatch, name, args)

    async def _system_json(request: Request | None, name: str, defaults: dict[str, Any]) -> Any:
        body: dict[str, Any] = {}
        if request is not None:
            try:
                raw = await request.json()
                if isinstance(raw, dict):
                    body = raw
            except Exception:
                return JSONResponse({"ok": False, "error": "请求格式错误，需要 JSON。"}, status_code=400)
        args = {**defaults, **body}
        result = await _system_call(name, args)
        ok = bool(result.get("ok")) if isinstance(result, dict) else False
        return JSONResponse(result if isinstance(result, dict) else {"ok": False, "error": "工具结果格式错误"}, status_code=200 if ok else 400)

    @app.get("/api/system/clipboard")
    async def system_read_clipboard() -> Any:
        return await _system_json(None, "read_clipboard", {})

    @app.post("/api/system/clipboard")
    async def system_write_clipboard(request: Request) -> Any:
        return await _system_json(request, "write_clipboard", {"text": ""})

    @app.get("/api/system/windows")
    async def system_windows() -> Any:
        return await _system_json(None, "get_windows", {"include_own": True})

    @app.post("/api/system/focus")
    async def system_focus(request: Request) -> Any:
        return await _system_json(request, "focus_window", {"target": ""})

    @app.post("/api/system/read-window")
    async def system_read_window(request: Request) -> Any:
        return await _system_json(request, "read_window", {"target": None})

    @app.post("/api/system/open-url")
    async def system_open_url(request: Request) -> Any:
        return await _system_json(request, "open_url", {"url": ""})

    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        await ws.accept()
        await engine.register(ws)
        try:
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except Exception:
                    continue
                if isinstance(msg, dict):
                    await engine.handle_command(msg)
        except WebSocketDisconnect:
            pass
        except Exception:
            pass
        finally:
            engine.unregister(ws)

    return app


app = create_app()


def main() -> None:
    parser = argparse.ArgumentParser(description="落子 Luozi v2.0 server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--base-url", default=DEFAULT_BASE)
    parser.add_argument("--test-audio-file", default=os.environ.get("LUOZI_TEST_AUDIO_FILE"))
    args = parser.parse_args()

    import uvicorn

    application = create_app(
        model=args.model, base_url=args.base_url, test_audio_file=args.test_audio_file
    )
    print(f"落子 Luozi v2.0: http://{args.host}:{args.port}", flush=True)
    print(f"Qwen key configured: {bool(application.state.engine.api_key)}", flush=True)
    uvicorn.run(application, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()

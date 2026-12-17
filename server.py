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
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from engine import RealtimeDeckEngine
from qwen_client import DEFAULT_BASE, MODEL

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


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
) -> FastAPI:
    engine = RealtimeDeckEngine(
        load_api_key(), model=model, base_url=base_url, test_audio_file=test_audio_file
    )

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
        }

    @app.get("/api/status")
    async def status() -> dict[str, Any]:
        return engine.status()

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
    parser.add_argument("--test-audio-file", default=os.environ.get("FREEFALL_DECK_TEST_AUDIO"))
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

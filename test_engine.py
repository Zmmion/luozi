"""End-to-end test: WAV speech + real screen -> Qwen -> visual plan events.

Run with the project venv:
    .venv\\Scripts\\python.exe test_engine.py path\\to\\question.wav
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

from engine import RealtimeDeckEngine
from server import load_api_key


class DummyUI:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def send_text(self, data: str) -> None:
        self.events.append(json.loads(data))


async def main(path: str) -> int:
    client = DummyUI()
    eng = RealtimeDeckEngine(load_api_key(), test_audio_file=path)
    eng.clients.add(client)
    t0 = time.monotonic()
    await eng.start_session()

    def on(kind: str) -> list[dict]:
        return [e for e in client.events if e.get("type") == kind]

    deadline = t0 + 30
    while time.monotonic() < deadline:
        await asyncio.sleep(0.25)
        if eng.plan is not None and eng.prediction is not None and eng.phase == "listening":
            break
    elapsed = time.monotonic() - t0
    print("elapsed_s:", round(elapsed, 2))
    print("phase:", eng.phase)
    print("plan:", json.dumps(eng.plan, ensure_ascii=False))
    print("prediction:", json.dumps(eng.prediction, ensure_ascii=False))
    print("transcripts:")
    for e in on("transcript"):
        if e.get("final"):
            print(" ", e.get("role"), "|", e.get("text", "")[:240])
    print("events:", [e.get("type") for e in client.events])
    print("errors:", [e.get("message") for e in on("error")])
    print("frames:", len(on("frame")), "status latency:", eng.first_response_latency_ms)
    ok = bool(eng.plan and eng.plan.get("steps") and eng.prediction and eng.plan_rev >= 1)
    print("PLAN_TEST_OK" if ok else "PLAN_TEST_FAILED")
    await eng.stop_session()
    return 0 if ok else 1


if __name__ == "__main__":
    default_wav = Path(__file__).parent / "test_data" / "qwen_plan_question.wav"
    raise SystemExit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else str(default_wav))))

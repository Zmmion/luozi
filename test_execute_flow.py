"""End-to-end real execution test using a spoken instruction.

The default test instruction asks the model to open Notepad, type Chinese
text, and not save. It uses the real desktop, mouse and keyboard. Run only
when you are ready for the assistant to control the Windows desktop.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import tempfile
import time
from pathlib import Path

from engine import RealtimeDeckEngine
from server import load_api_key


class DummyUI:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def send_text(self, data: str) -> None:
        self.events.append(json.loads(data))


async def main(path: str, typed_text: str | None = None) -> int:
    client = DummyUI()
    audio_file = path if typed_text is None else str(Path(__file__).parent / "test_data" / "silence.wav")
    eng = RealtimeDeckEngine(load_api_key(), test_audio_file=audio_file)
    eng.clients.add(client)
    t0 = time.monotonic()
    await eng.start_session()
    if typed_text is not None:
        for _ in range(80):
            if eng.phase in {"listening", "error"}:
                break
            await asyncio.sleep(0.05)
        await eng.send_user_text(typed_text)

    def on(kind: str) -> list[dict]:
        return [e for e in client.events if e.get("type") == kind]

    deadline = t0 + 65
    last_phase = None
    printed_actions = 0
    while time.monotonic() < deadline:
        await asyncio.sleep(0.25)
        actions_now = on("action")
        while printed_actions < len(actions_now):
            a = actions_now[printed_actions].get("action") or {}
            print(f"  ACTION {a.get('name')} ok={a.get('ok')} :: {a.get('detail')}", flush=True)
            printed_actions += 1
        if eng.phase != last_phase:
            last_phase = eng.phase
            print(f"[{time.monotonic()-t0:5.1f}s] phase -> {eng.phase}; {eng.executor.last_action}", flush=True)
        if eng.phase == "executing":
            # print actions as they appear
            pass
        # Stop the diagnostic run as soon as the model declares completion.
        # (A separate target-state check verifies whether the action really
        # succeeded; the model's claim alone is NOT trusted.)
        if eng.finish_summary is not None:
            await asyncio.sleep(0.5)
            break
        if eng.phase == "error":
            break
    print("elapsed:", round(time.monotonic() - t0, 1), "s | phase:", eng.phase)
    print("finish_summary:", eng.finish_summary)
    print("plan:", json.dumps(eng.plan, ensure_ascii=False))
    print("prediction:", json.dumps(eng.prediction, ensure_ascii=False))
    print("errors:", [e.get("message") for e in on("error")])
    print("actions:")
    for a in on("action"):
        print(" ", json.dumps(a.get("action"), ensure_ascii=False))
    print("final transcripts:")
    for e in on("transcript"):
        if e.get("final"):
            print(" ", e.get("role"), "|", e.get("text", "")[:300])
    if eng.last_frame_b64:
        Path(tempfile.gettempdir(), "freefall_deck_last_frame.jpg").write_bytes(base64.b64decode(eng.last_frame_b64))
        print("saved final screen frame")
    ok = bool(eng.finish_summary and any((a.get("action") or {}).get("ok") and (a.get("action") or {}).get("name") not in {"finish"} for a in on("action")))
    print("EXECUTION_FLOW_OK" if ok else "EXECUTION_FLOW_FAILED")
    await eng.stop_session()
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--text":
        raise SystemExit(asyncio.run(main("", sys.argv[2])))
    default_wav = str(Path(__file__).parent / "test_data" / "qwen_execute_question.wav")
    raise SystemExit(asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else default_wav)))

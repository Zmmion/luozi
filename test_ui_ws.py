"""Exercise the real HTTP/WebSocket server the way the browser does."""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import time

import websockets


async def main(port: int = 8767) -> int:
    uri = f"ws://127.0.0.1:{port}/ws"
    counts: dict[str, int] = {}
    plan = None
    prediction = None
    phase = None
    first_latency = None
    frame_bytes = 0
    async with websockets.connect(uri, max_size=32 << 20) as ws:
        snap = json.loads(await ws.recv())
        print("snapshot keys:", sorted(snap), "phase:", snap["status"]["phase"])
        await ws.send(json.dumps({"type": "start"}))
        deadline = time.monotonic() + 28
        while time.monotonic() < deadline:
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=max(0.1, deadline - time.monotonic()))
            except asyncio.TimeoutError:
                break
            ev = json.loads(raw)
            kind = ev.get("type", "?")
            counts[kind] = counts.get(kind, 0) + 1
            if kind == "status":
                phase = ev["status"]["phase"]
                if ev["status"].get("firstResponseMs"):
                    first_latency = ev["status"]["firstResponseMs"]
            elif kind == "plan":
                plan = ev.get("plan")
            elif kind == "prediction":
                prediction = ev.get("prediction")
            elif kind == "frame":
                frame_bytes = len(base64.b64decode(ev.get("jpeg", "")))
            elif kind == "error":
                print("EVENT error:", ev.get("message"))
            if plan is not None and prediction is not None and phase == "listening":
                break
        print("event counts:", counts)
        print("phase:", phase, "first latency:", first_latency, "frame bytes:", frame_bytes)
        print("plan goal:", (plan or {}).get("goal"))
        print("plan steps:", len((plan or {}).get("steps", [])))
        print("prediction:", (prediction or {}).get("action"), (prediction or {}).get("confidence"))
        await ws.send(json.dumps({"type": "stop"}))
        await ws.send(json.dumps({"type": "get_snapshot"}))
        stop_phase = None
        try:
            for _ in range(20):
                ev = json.loads(await asyncio.wait_for(ws.recv(), 2))
                if ev.get("type") == "status":
                    stop_phase = ev["status"]["phase"]
                    break
        except Exception:
            pass
        print("after stop phase:", stop_phase)
        ok = bool(plan and plan.get("steps") and prediction and counts.get("frame", 0) > 0 and counts.get("transcript", 0) > 0)
        print("UI_WS_TEST_OK" if ok else "UI_WS_TEST_FAILED")
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 8767)))

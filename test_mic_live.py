"""Start a real-microphone session, verify streams arrive, then stop it."""

from __future__ import annotations

import asyncio
import json
import time

import websockets


async def main() -> int:
    async with websockets.connect("ws://127.0.0.1:8766/ws", max_size=32 << 20) as ws:
        snap = json.loads(await ws.recv())
        assert snap["type"] == "snapshot"
        await ws.send(json.dumps({"type": "start"}))
        status = None
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            try:
                ev = json.loads(await asyncio.wait_for(ws.recv(), 3))
            except asyncio.TimeoutError:
                continue
            if ev.get("type") == "status":
                status = ev["status"]
                if status.get("phase") == "listening" and status.get("audioChunks", 0) >= 10:
                    break
        print("status after start:", json.dumps(status, ensure_ascii=False))
        await asyncio.sleep(2.5)
        await ws.send(json.dumps({"type": "get_snapshot"}))
        deadline = time.monotonic() + 5
        final = None
        while time.monotonic() < deadline:
            ev = json.loads(await asyncio.wait_for(ws.recv(), 2))
            if ev.get("type") == "snapshot":
                final = ev
                break
        st = (final or {}).get("status", {})
        print("micName:", st.get("micName"))
        print("audioChunks:", st.get("audioChunks"), "audioSeconds:", st.get("audioSeconds"),
              "framesCaptured:", st.get("framesCaptured"), "framesSent:", st.get("framesSent"))
        ok = (st.get("phase") == "listening" and st.get("audioChunks", 0) > 20
              and st.get("audioSeconds", 0) > 1 and st.get("framesCaptured", 0) > 2
              and bool(st.get("micName")))
        print("MIC_LIVE_TEST_OK" if ok else "MIC_LIVE_TEST_FAILED")
        await ws.send(json.dumps({"type": "stop"}))
        try:
            for _ in range(10):
                ev = json.loads(await asyncio.wait_for(ws.recv(), 2))
                if ev.get("type") == "status" and ev["status"].get("phase") == "stopped":
                    print("stopped: true")
                    break
        except Exception:
            pass
        return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

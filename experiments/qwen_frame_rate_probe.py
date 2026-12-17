"""Probe how many image frames per second Qwen Realtime accepts."""
from __future__ import annotations

import asyncio
import io
import json
import sys
import time

sys.path.insert(0, r"D:\APP\deepseek\许愿池\luozi")
from PIL import Image, ImageDraw, ImageFont
from qwen_client import QwenRealtime
from server import load_api_key


def make_jpeg(n: int) -> bytes:
    img = Image.new("RGB", (1024, 640), (245, 248, 255))
    d = ImageDraw.Draw(img)
    d.rectangle((40, 40, 984, 600), outline=(20, 60, 110), width=4)
    d.ellipse((70 + n * 20, 90, 160 + n * 20, 180), fill=(30, 160, 220))
    big = ImageFont.truetype(r"C:\Windows\Fonts\arialbd.ttf", 150)
    d.text((300, 230), "42", fill=(0, 0, 0), font=big)
    d.text((80, 510), f"FRAME TEST {n}", fill=(0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=68)
    return buf.getvalue()


async def run_fps(fps: float) -> dict:
    key = load_api_key()
    q = QwenRealtime(key)
    await q.connect()
    errors: list[str] = []
    texts: list[str] = []
    stop = False

    async def reader():
        while not stop:
            try:
                ev = await asyncio.wait_for(q.recv(), timeout=0.2)
            except asyncio.TimeoutError:
                continue
            except Exception:
                break
            kind = ev.get("type")
            if kind == "error":
                errors.append(str(ev.get("error"))[:300])
            elif kind == "response.text.delta":
                texts.append(str(ev.get("delta") or ""))
            elif kind == "response.done":
                pass

    rt = asyncio.create_task(reader())
    # prime with 0.5s silence = 5 chunks
    for _ in range(5):
        await q.send_audio(b"\x00\x00" * 1600)  # 100ms @16k
        await asyncio.sleep(0.1)
    image_bytes = [make_jpeg(i) for i in range(8)]

    async def audio_feed():
        while True:
            await q.send_audio(b"\x00\x00" * 1600)
            await asyncio.sleep(0.1)

    feed = asyncio.create_task(audio_feed())
    sent = 0
    t0 = time.monotonic()
    interval = 1.0 / fps
    for i in range(int(fps * 2.5)):
        await q.send_frame(image_bytes[i % len(image_bytes)])
        sent += 1
        await asyncio.sleep(interval)
    dt = time.monotonic() - t0
    feed.cancel()
    await asyncio.sleep(0.5)
    await q.send_text("What number is shown on the screen? Answer with the number only.")
    await asyncio.sleep(5.0)
    stop = True
    rt.cancel()
    try:
        await rt
    except BaseException:
        pass
    await q.close()
    return {"fps": fps, "sent": sent, "dt": round(dt, 2), "errors": errors[:10], "nerr": len(errors), "text": "".join(texts)[:200]}


async def main() -> int:
    for fps in (2.0, 10.0):
        try:
            r = await asyncio.wait_for(run_fps(fps), timeout=25)
            print(json.dumps(r, ensure_ascii=False), flush=True)
        except Exception as exc:
            print(json.dumps({"fps": fps, "fatal": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

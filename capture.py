"""Microphone and screen capture for Freefall Realtime Deck."""

from __future__ import annotations

import asyncio
import io
import threading
import time
from typing import Callable

import numpy as np
from PIL import Image

MIC_RATE = 16_000
MIC_BLOCK_MS = 100


class AudioCapture:
    """Default microphone -> 16 kHz mono PCM16 chunks (100 ms each)."""

    def __init__(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[bytes]) -> None:
        self.loop = loop
        self.queue = queue
        self.stream = None
        self.device_name = ""
        self.error: str | None = None
        self.dropped = 0

    def start(self) -> None:
        import sounddevice as sd

        info = sd.query_devices(kind="input")
        self.device_name = str(info.get("name", "default microphone"))
        block = MIC_RATE * MIC_BLOCK_MS // 1000

        def callback(indata, frames, time_info, status) -> None:
            if status:
                self.error = str(status)
            # The callback runs on PortAudio's thread. Hand bytes to the event
            # loop without doing network I/O here.
            try:
                self.loop.call_soon_threadsafe(self._push, bytes(indata))
            except RuntimeError:
                pass

        self.stream = sd.InputStream(
            samplerate=MIC_RATE,
            channels=1,
            dtype="int16",
            blocksize=block,
            callback=callback,
        )
        self.stream.start()

    def _push(self, chunk: bytes) -> None:
        if self.queue.qsize() > 80:  # more than eight seconds of backlog: drop oldest
            try:
                self.queue.get_nowait()
                self.dropped += 1
            except asyncio.QueueEmpty:
                pass
        self.queue.put_nowait(chunk)

    def stop(self) -> None:
        stream, self.stream = self.stream, None
        if stream is not None:
            try:
                stream.stop()
            except Exception:
                pass
            try:
                stream.close()
            except Exception:
                pass


class ScreenGrabber:
    """Grab the primary screen as a small JPEG, with a cheap change score."""

    def __init__(self, max_width: int = 1024, quality: int = 72) -> None:
        self.max_width = max_width
        self.quality = quality
        self._last_thumb: np.ndarray | None = None
        self.monitor_left = 0
        self.monitor_top = 0
        self.monitor_width = 0
        self.monitor_height = 0

    def grab(self) -> tuple[bytes, int, int, float]:
        import mss

        with mss.mss() as sct:
            monitor = sct.monitors[1]
            self.monitor_left = int(monitor.get("left", 0))
            self.monitor_top = int(monitor.get("top", 0))
            self.monitor_width = int(monitor["width"])
            self.monitor_height = int(monitor["height"])
            shot = sct.grab(monitor)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
        if img.width > self.max_width:
            h = max(1, round(img.height * self.max_width / img.width))
            img = img.resize((self.max_width, h), Image.Resampling.LANCZOS)

        thumb = np.asarray(img.convert("L").resize((64, 40)), dtype=np.float32)
        diff = 0.0 if self._last_thumb is None else float(np.mean(np.abs(thumb - self._last_thumb)))
        self._last_thumb = thumb

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=self.quality, optimize=True)
        return buf.getvalue(), img.width, img.height, diff


def rms_level(pcm: bytes) -> float:
    """0.0..1.0-ish loudness, for the UI level meter only."""
    if len(pcm) < 2:
        return 0.0
    x = np.frombuffer(pcm[: len(pcm) // 2 * 2], dtype="<i2").astype(np.float32)
    if x.size == 0:
        return 0.0
    value = float(np.sqrt(np.mean(x * x)) / 32768.0)
    # Typical speech RMS is ~0.01..0.2. Apply a gentle curve for the meter.
    return min(1.0, round((value * 8.0) ** 0.65, 3))


_GRID_FONT = None


def coordinate_grid_jpeg(
    jpeg: bytes, marker: tuple[float, float] | None = None
) -> bytes:
    """Draw a subtle pixel-coordinate grid for the model.

    The user-facing screenshot stays clean; only frames sent to the model get
    the grid. Coordinates are in the JPEG's own pixel space (normally
    1024 x 640). Qwen Omni naturally points in image pixels; this overlay
    labels them so small buttons and text fields are easier to target.

    If ``marker`` is supplied (screenshot pixel x, y), a high-contrast red
    reticle is painted at the current/predicted pointer location. After
    ``mouse_move`` the model sees exactly where the cursor is and can refine
    the move before clicking (closed-loop visual servoing).
    """
    global _GRID_FONT
    from PIL import ImageDraw, ImageFont

    img = Image.open(io.BytesIO(jpeg)).convert("RGB")
    w, h = img.size
    overlay = Image.new("RGBA", img.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = None
    try:
        if _GRID_FONT is None:
            _GRID_FONT = ImageFont.truetype(r"C:\Windows\Fonts\segoeuib.ttf", 15)
        font = _GRID_FONT
    except Exception:
        font = ImageFont.load_default()
    for x in range(100, w, 100):
        value = x
        # Keep lines light enough not to hide tiny UI text.
        draw.line([(x, 0), (x, h)], fill=(0, 220, 255, 82), width=1)
        # Labels with a dark backing for legibility on both light and dark UI.
        lx = min(w - 36, x + 2)
        draw.rectangle((lx - 1, 1, lx + 30, 19), fill=(3, 15, 28, 185))
        draw.text((lx + 1, 2), str(value), fill=(255, 219, 106, 255), font=font)
    for y in range(100, h, 100):
        value = y
        draw.line([(0, y), (w, y)], fill=(0, 220, 255, 82), width=1)
        ly = min(h - 20, y + 1)
        draw.rectangle((1, ly - 1, 36, ly + 17), fill=(3, 15, 28, 185))
        draw.text((3, ly), str(value), fill=(255, 219, 106, 240), font=font)
    if marker is not None:
        try:
            mx, my = float(marker[0]), float(marker[1])
        except Exception:
            mx = my = -1
        if 0 <= mx < w and 0 <= my < h:
            r = 15
            # White halo first so the reticle stays visible on both dark and
            # bright applications; then a vivid red crosshair + ring.
            for width, color in ((8, (255, 255, 255, 225)), (4, (255, 38, 64, 255))):
                draw.ellipse((mx - r, my - r, mx + r, my + r), outline=color, width=width)
                draw.line((mx - r - 8, my, mx + r + 8, my), fill=color, width=width)
                draw.line((mx, my - r - 8, mx, my + r + 8), fill=color, width=width)
            # A small dark tag with the reticle label.
            label = "光标"
            try:
                cjk_font = ImageFont.truetype(r"C:\Windows\Fonts\msyhbd.ttc", 15)
            except Exception:
                cjk_font = font
                label = "HERE"
            tx = int(max(2, min(w - 52, mx + r + 6)))
            ty = int(max(2, min(h - 24, my - r - 24)))
            draw.rectangle((tx - 3, ty - 2, tx + 44, ty + 19), fill=(170, 10, 34, 235))
            draw.text((tx + 1, ty), label, fill=(255, 255, 255, 255), font=cjk_font)
    out = Image.alpha_composite(img.convert("RGBA"), overlay).convert("RGB")
    buf = io.BytesIO()
    out.save(buf, format="JPEG", quality=74, optimize=True)
    return buf.getvalue()


def load_wav_as_16k(path: str) -> bytes:
    """For deterministic tests: load 16-bit mono WAV and resample to 16 kHz."""
    import wave

    with wave.open(path, "rb") as wf:
        if wf.getsampwidth() != 2 or wf.getnchannels() != 1:
            raise ValueError("test WAV must be 16-bit mono")
        rate = wf.getframerate()
        frames = wf.readframes(wf.getnframes())
    if rate == MIC_RATE:
        return frames
    x = np.frombuffer(frames, dtype="<i2").astype(np.float32)
    n = int(len(x) * MIC_RATE / rate)
    y = np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x)
    return y.astype("<i2").tobytes()


async def stream_test_wav(queue: asyncio.Queue[bytes], path: str, realtime: bool = True) -> None:
    """Feed a WAV into the same audio queue the microphone uses (test mode)."""
    pcm = load_wav_as_16k(path)
    step = MIC_RATE * 2 * MIC_BLOCK_MS // 1000
    for i in range(0, len(pcm), step):
        queue.put_nowait(pcm[i : i + step])
        if realtime:
            await asyncio.sleep(MIC_BLOCK_MS / 1000)

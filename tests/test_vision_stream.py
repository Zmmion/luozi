"""Unit tests for ``vision_stream`` (run with the standard library unittest).

From the repository root::

    python -m unittest tests.test_vision_stream -v
    # or, without requiring tests/ to be a package:
    python -m unittest discover -s tests -p "test_vision_stream.py" -v

The default suite never touches the real desktop: a ``FakeSource`` supplies
deterministic Pillow images to the real producer/callback threads.  Set
``LUOZI_VISION_SMOKE=1`` to additionally run the opt-in real-mss smoke tests.

No screenshots are written anywhere by these tests.
"""

from __future__ import annotations

import io
import json
import os
import sys
import threading
import time
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from unittest import mock

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import vision_stream  # noqa: E402
from vision_stream import (  # noqa: E402
    ROUTES,
    AdaptiveScreenStream,
    FrameSender,
    MonitorInfo,
    MssCapture,
    ScreenFrame,
    SendDecision,
    StreamStats,
    VisionStreamConfig,
    encode_jpeg,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def solid(size: tuple[int, int] = (320, 200), value: int = 0) -> Image.Image:
    """Solid gray RGB image; PIL luma of (v, v, v) is exactly v."""
    return Image.new("RGB", size, (value, value, value))


def make_config(**overrides) -> VisionStreamConfig:
    """Fast, deterministic-ish config for thread tests.

    target_width 320 == FakeSource width (no resize), high capture rates so
    tests finish quickly, timing gates disabled unless the test overrides them,
    and a keyframe interval far beyond test duration so only explicit reasons
    fire.
    """
    base = dict(
        target_width=320,
        jpeg_quality=70,
        idle_fps=25.0,
        listening_fps=25.0,
        acting_fps=50.0,
        change_threshold=0.5,
        min_send_interval_s=0.0,
        keyframe_interval_s=60.0,
        thumbnail_size=(64, 40),
    )
    base.update(overrides)
    return VisionStreamConfig(**base)


class FakeSource:
    """In-memory CaptureSource; returns images in order and records regions."""

    def __init__(
        self,
        *,
        monitor: tuple[int, int, int, int] = (0, 0, 320, 200),
        images: list[Image.Image] | None = None,
        image: Image.Image | None = None,
        fail_grabs: int = 0,
        open_error: BaseException | None = None,
    ) -> None:
        self.monitor = MonitorInfo(*monitor)
        if images is not None:
            self._images = list(images)
        elif image is not None:
            self._images = [image]
        else:
            self._images = [solid((monitor[2], monitor[3]), 0)]
        if not self._images:
            raise ValueError("images must not be empty")
        self._fail_remaining = fail_grabs
        self._open_error = open_error
        self._lock = threading.Lock()
        self._success_index = 0
        self.open_calls = 0
        self.close_calls = 0
        self.grab_calls = 0
        self.regions: list[tuple[int, int, int, int]] = []

    def open(self) -> MonitorInfo:
        with self._lock:
            self.open_calls += 1
            if self._open_error is not None:
                raise self._open_error
            self._success_index = 0
            return self.monitor

    def grab(self, region: tuple[int, int, int, int]) -> Image.Image:
        with self._lock:
            self.grab_calls += 1
            self.regions.append(tuple(region))
            if self._fail_remaining > 0:
                self._fail_remaining -= 1
                raise OSError("simulated capture failure")
            index = self._success_index
            self._success_index += 1
            return self._images[min(index, len(self._images) - 1)]

    def close(self) -> None:
        with self._lock:
            self.close_calls += 1


def collect_frames(stream: AdaptiveScreenStream, count: int, timeout: float = 2.0) -> list[ScreenFrame]:
    """Pull up to ``count`` frames from the push channel before ``timeout``."""
    frames: list[ScreenFrame] = []
    deadline = time.monotonic() + timeout
    while len(frames) < count:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        frame = stream.next_frame(timeout=remaining)
        if frame is None:
            break
        frames.append(frame)
    return frames


def wait_until(predicate, timeout: float = 2.0, interval: float = 0.01) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def decode_jpeg(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


# ---------------------------------------------------------------------------
# Config / pure policy / helper tests
# ---------------------------------------------------------------------------
class VisionStreamConfigTests(unittest.TestCase):
    def test_defaults_match_v2_baseline(self) -> None:
        cfg = VisionStreamConfig()
        self.assertEqual(cfg.target_width, 1024)
        self.assertEqual(cfg.jpeg_quality, 72)
        self.assertEqual(cfg.idle_fps, 1.0)
        self.assertGreaterEqual(cfg.listening_fps, 4.0)
        self.assertLessEqual(cfg.listening_fps, 6.0)
        self.assertGreaterEqual(cfg.acting_fps, 10.0)
        self.assertLessEqual(cfg.acting_fps, 15.0)
        self.assertGreater(cfg.change_threshold, 0.0)
        self.assertGreaterEqual(cfg.min_send_interval_s, 0.0)
        self.assertGreater(cfg.keyframe_interval_s, 0.0)
        self.assertEqual(cfg.always_send_routes, ())
        self.assertEqual(cfg.thumbnail_size, (64, 40))
        self.assertIsNone(cfg.roi)
        self.assertEqual(cfg.monitor_index, 1)
        self.assertEqual(cfg.queue_size, 1)
        self.assertFalse(cfg.jpeg_optimize)
        self.assertEqual(cfg.fps_for("idle"), cfg.idle_fps)
        self.assertEqual(cfg.fps_for("listening"), cfg.listening_fps)
        self.assertEqual(cfg.fps_for("acting"), cfg.acting_fps)
        with self.assertRaises(ValueError):
            cfg.fps_for("executing")

    def test_reference_target_widths_are_accepted(self) -> None:
        for width in (1024, 1040, 1280, 1440):
            with self.subTest(width=width):
                cfg = VisionStreamConfig(target_width=width)
                self.assertEqual(cfg.target_width, width)
        # 2560x1600 primary screen -> expected encoded heights.
        expected = {1024: 640, 1040: 650, 1280: 800, 1440: 900}
        for width, height in expected.items():
            self.assertEqual(round(1600 * width / 2560), height)

    def test_invalid_values_raise_value_error(self) -> None:
        invalid = [
            {"target_width": 0},
            {"target_width": 63},
            {"target_width": 7681},
            {"target_width": True},
            {"target_width": 1024.0},
            {"jpeg_quality": 0},
            {"jpeg_quality": 101},
            {"jpeg_quality": 70.5},
            {"jpeg_quality": False},
            {"idle_fps": 0.0},
            {"idle_fps": -1.0},
            {"idle_fps": float("nan")},
            {"idle_fps": float("inf")},
            {"listening_fps": True},
            {"acting_fps": 120.1},
            {"change_threshold": -0.01},
            {"change_threshold": 255.1},
            {"change_threshold": float("nan")},
            {"min_send_interval_s": -0.01},
            {"min_send_interval_s": 60.1},
            {"keyframe_interval_s": 0.0},
            {"keyframe_interval_s": -1.0},
            {"thumbnail_size": (4,)},
            {"thumbnail_size": (2, 40)},
            {"thumbnail_size": ("64", 40)},
            {"thumbnail_size": (64, 600)},
            {"roi": (0, 0, 0, 10)},
            {"roi": (0, 0, 10)},
            {"roi": (-1, 0, 10, 10)},
            {"roi": "0,0,10,10"},
            {"roi": (0, 0, 10.5, 10)},
            {"always_send_routes": ("bogus",)},
            {"always_send_routes": 123},
            {"monitor_index": 0},
            {"monitor_index": 1.5},
            {"queue_size": 0},
            {"queue_size": 2.5},
            {"jpeg_optimize": "yes"},
            {"capture_backoff_s": 0.0},
            {"capture_backoff_s": float("inf")},
        ]
        for kwargs in invalid:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ValueError):
                    VisionStreamConfig(**kwargs)

    def test_normalises_route_and_roi_inputs(self) -> None:
        cfg = VisionStreamConfig(always_send_routes=["acting", "acting", "idle"], roi=[1, 2, 30, 40])
        self.assertEqual(cfg.always_send_routes, ("acting", "idle"))
        self.assertEqual(cfg.roi, (1, 2, 30, 40))
        self.assertEqual(VisionStreamConfig(always_send_routes="acting").always_send_routes, ("acting",))
        # Inputs are stored as an immutable tuple.
        self.assertIsInstance(cfg.always_send_routes, tuple)

    def test_config_and_frames_are_frozen(self) -> None:
        cfg = VisionStreamConfig()
        with self.assertRaises(FrozenInstanceError):
            cfg.target_width = 1280  # type: ignore[misc]
        frame = ScreenFrame(
            jpeg=b"x", width=1, height=1, captured_at=0.0, sequence=1, diff=0.0, route="idle", encode_ms=0.0
        )
        with self.assertRaises(FrozenInstanceError):
            frame.sequence = 2  # type: ignore[misc]
        self.assertEqual(frame.size_bytes, 1)
        meta = frame.to_meta()
        self.assertEqual(meta["bytes"], 1)
        self.assertEqual(meta["reason"], "first")
        json.dumps(meta)


class FrameSenderTests(unittest.TestCase):
    def test_first_frame_always_sends(self) -> None:
        sender = FrameSender(change_threshold=5.0, min_send_interval_s=10.0, keyframe_interval_s=10.0)
        decision = sender.decide(123.0, 0.0)
        self.assertIsInstance(decision, SendDecision)
        self.assertTrue(decision.send)
        self.assertEqual(decision.reason, "first")
        self.assertTrue(decision.keyframe)
        self.assertIsNone(decision.elapsed_s)
        # Repeated decide() calls do not mutate state.
        self.assertEqual(sender.decide(123.0, 0.0), decision)
        self.assertIsNone(sender.last_sent_at)
        self.assertEqual(sender.sent_count, 0)

    def test_unchanged_is_skipped_and_threshold_is_inclusive(self) -> None:
        sender = FrameSender(change_threshold=5.0, min_send_interval_s=0.05, keyframe_interval_s=10.0)
        sender.mark_sent(0.0)
        below = sender.decide(1.0, 4.999)
        self.assertFalse(below.send)
        self.assertEqual(below.reason, "unchanged")
        self.assertFalse(below.keyframe)
        self.assertAlmostEqual(below.elapsed_s, 1.0)
        at = sender.decide(1.0, 5.0)
        self.assertTrue(at.send)
        self.assertEqual(at.reason, "change")
        self.assertFalse(at.keyframe)
        above = sender.decide(1.0, 250.0)
        self.assertTrue(above.send)
        self.assertEqual(above.reason, "change")

    def test_min_interval_blocks_early_change_and_keyframe(self) -> None:
        sender = FrameSender(change_threshold=5.0, min_send_interval_s=0.05, keyframe_interval_s=10.0)
        sender.mark_sent(0.0)
        early = sender.decide(0.049, 99.0)
        self.assertFalse(early.send)
        self.assertEqual(early.reason, "min_interval")
        self.assertAlmostEqual(early.elapsed_s, 0.049)
        # Exactly at the boundary the gate is open.
        self.assertTrue(sender.decide(0.05, 99.0).send)
        self.assertFalse(sender.decide(0.0, 99.0).send)  # clock not advancing is still throttled
        self.assertTrue(sender.decide(0.0, 99.0, force=True).send)  # ... unless forced

    def test_min_interval_takes_precedence_over_keyframe(self) -> None:
        sender = FrameSender(change_threshold=5.0, min_send_interval_s=3.0, keyframe_interval_s=2.5)
        sender.mark_sent(0.0)
        early = sender.decide(2.6, 0.0)
        self.assertFalse(early.send)
        self.assertEqual(early.reason, "min_interval")
        due = sender.decide(3.0, 0.0)
        self.assertTrue(due.send)
        self.assertEqual(due.reason, "keyframe")
        self.assertTrue(due.keyframe)

    def test_keyframe_due_even_when_unchanged(self) -> None:
        sender = FrameSender(change_threshold=5.0, min_send_interval_s=0.05, keyframe_interval_s=2.5)
        sender.mark_sent(10.0)
        before = sender.decide(12.499, 0.0)
        self.assertFalse(before.send)
        self.assertEqual(before.reason, "unchanged")
        due = sender.decide(12.5, 0.0)
        self.assertTrue(due.send)
        self.assertEqual(due.reason, "keyframe")
        self.assertTrue(due.keyframe)
        self.assertAlmostEqual(due.elapsed_s, 2.5)

    def test_force_bypasses_threshold_min_interval_and_keyframe_age(self) -> None:
        sender = FrameSender(change_threshold=5.0, min_send_interval_s=10.0, keyframe_interval_s=10.0)
        forced_first = sender.decide(0.0, 0.0, force=True)
        self.assertEqual(forced_first.reason, "force")
        self.assertTrue(forced_first.send)
        self.assertTrue(forced_first.keyframe)
        self.assertIsNone(forced_first.elapsed_s)
        sender.mark_sent(5.0)
        forced = sender.decide(5.001, 0.0, force=True)
        self.assertTrue(forced.send)
        self.assertEqual(forced.reason, "force")
        self.assertTrue(forced.keyframe)
        self.assertAlmostEqual(forced.elapsed_s, 0.001)

    def test_continuous_route_only_bypasses_changed_gate(self) -> None:
        sender = FrameSender(change_threshold=5.0, min_send_interval_s=0.05, keyframe_interval_s=10.0)
        sender.mark_sent(0.0)
        plain = sender.decide(1.0, 0.0)
        self.assertFalse(plain.send)
        self.assertEqual(plain.reason, "unchanged")
        self.assertFalse(plain.keyframe)
        continuous = sender.decide(1.0, 0.0, continuous=True)
        self.assertTrue(continuous.send)
        self.assertEqual(continuous.reason, "continuous")
        self.assertFalse(continuous.keyframe)
        # A real change wins the reason; a keyframe still wins over both.
        self.assertEqual(sender.decide(1.0, 5.0, continuous=True).reason, "change")
        self.assertEqual(sender.decide(10.0, 0.0, continuous=True).reason, "keyframe")
        # Continuous still respects the minimum interval.
        early = sender.decide(0.01, 0.0, continuous=True)
        self.assertFalse(early.send)
        self.assertEqual(early.reason, "min_interval")

    def test_zero_threshold_and_zero_min_interval_send_every_capture(self) -> None:
        sender = FrameSender(change_threshold=0.0, min_send_interval_s=0.0, keyframe_interval_s=10.0)
        sender.mark_sent(0.0)
        decision = sender.decide(0.0, 0.0)
        self.assertTrue(decision.send)
        self.assertEqual(decision.reason, "change")
        self.assertFalse(decision.keyframe)

    def test_mark_sent_reset_and_from_config(self) -> None:
        cfg = VisionStreamConfig(
            change_threshold=0.75, min_send_interval_s=0.07, keyframe_interval_s=3.0
        )
        sender = FrameSender.from_config(cfg)
        self.assertEqual(sender.change_threshold, 0.75)
        self.assertEqual(sender.min_send_interval_s, 0.07)
        self.assertEqual(sender.keyframe_interval_s, 3.0)
        sender.mark_sent(0.0)
        self.assertEqual(sender.last_sent_at, 0.0)
        self.assertEqual(sender.sent_count, 1)
        sender.mark_sent(1.5)
        self.assertEqual(sender.sent_count, 2)
        sender.reset()
        self.assertIsNone(sender.last_sent_at)
        self.assertEqual(sender.sent_count, 0)
        self.assertEqual(sender.decide(1.5, 0.0).reason, "first")
        with self.assertRaises(ValueError):
            FrameSender(change_threshold=-1.0)
        with self.assertRaises(ValueError):
            FrameSender(min_send_interval_s=-0.1)
        with self.assertRaises(ValueError):
            FrameSender(keyframe_interval_s=0.0)

    def test_send_reasons_are_documented_values(self) -> None:
        self.assertEqual(
            set(vision_stream.SEND_REASONS),
            {"first", "force", "keyframe", "change", "continuous", "min_interval", "unchanged"},
        )
        self.assertEqual(ROUTES, ("idle", "listening", "acting"))


class EncodingHelperTests(unittest.TestCase):
    def test_encode_jpeg_roundtrip_rgb_and_rgba(self) -> None:
        for image in (solid((320, 200), 40), Image.new("RGBA", (64, 48), (10, 20, 30, 128))):
            data = encode_jpeg(image, quality=70)
            self.assertTrue(data.startswith(b"\xff\xd8\xff"), "JPEG SOI marker missing")
            decoded = decode_jpeg(data)
            self.assertEqual(decoded.format, "JPEG")
            self.assertEqual(decoded.mode, "RGB")
            self.assertEqual(decoded.size, image.size)
            # Lossy, but a solid colour survives closely.
            if image.mode == "RGB":
                r, g, b = decoded.getpixel((10, 10))
                self.assertAlmostEqual(r, 40, delta=3)
                self.assertAlmostEqual(g, 40, delta=3)
                self.assertAlmostEqual(b, 40, delta=3)

    def test_higher_quality_is_larger(self) -> None:
        rng = np.random.default_rng(7)
        pixels = rng.integers(0, 256, size=(200, 320, 3), dtype="uint8")
        noise = Image.fromarray(pixels)
        low = encode_jpeg(noise, quality=30)
        high = encode_jpeg(noise, quality=90)
        self.assertGreater(len(high), len(low))
        self.assertEqual(decode_jpeg(high).size, (320, 200))
        # optimize=True is still a valid JPEG; it should not inflate the output.
        optimized = encode_jpeg(noise, quality=60, optimize=True)
        plain = encode_jpeg(noise, quality=60, optimize=False)
        self.assertLessEqual(len(optimized), len(plain))


# ---------------------------------------------------------------------------
# Threaded stream tests with a fake capture source
# ---------------------------------------------------------------------------
class AdaptiveScreenStreamTests(unittest.TestCase):
    def make_stream(self, source: FakeSource, **overrides) -> AdaptiveScreenStream:
        kwargs = {}
        for key in ("on_frame", "clock", "wall_clock", "cpu_clock"):
            if key in overrides:
                kwargs[key] = overrides.pop(key)
        stream = AdaptiveScreenStream(make_config(**overrides), source=source, **kwargs)
        self.addCleanup(stream.stop, 3.0)
        return stream

    # ---- first frame, encoding, metadata ---------------------------------
    def test_first_frame_shape_metadata_and_no_repeat_on_static_screen(self) -> None:
        source = FakeSource(images=[solid((320, 200), 0)])
        stream = self.make_stream(source, idle_fps=20.0, change_threshold=5.0)
        before = time.time()
        stream.start()
        self.assertTrue(stream.running)
        window = stream.next_frame(timeout=2.0)
        after = time.time()
        self.assertIsNotNone(window)
        assert window is not None
        self.assertGreaterEqual(window.captured_at, before)
        self.assertLessEqual(window.captured_at, after)
        self.assertEqual(window.sequence, 1)
        self.assertEqual((window.width, window.height), (320, 200))
        self.assertEqual(window.route, "idle")
        self.assertEqual(window.diff, 0.0)
        self.assertTrue(window.keyframe)
        self.assertEqual(window.reason, "first")
        self.assertGreaterEqual(window.encode_ms, 0.0)
        self.assertGreaterEqual(window.capture_ms, 0.0)
        self.assertGreater(window.size_bytes, 100)
        self.assertEqual(window.size_bytes, len(window.jpeg))
        decoded = decode_jpeg(window.jpeg)
        self.assertEqual(decoded.size, (320, 200))
        self.assertEqual(source.regions[0], (0, 0, 320, 200))
        self.assertEqual(stream.monitor, MonitorInfo(0, 0, 320, 200))
        self.assertEqual(stream.region, (0, 0, 320, 200))
        self.assertIs(stream.latest_frame(), window)

        # Static screen below threshold: captures continue at ~20 fps, but no
        # further JPEGs are encoded (keyframe interval is 60 s here).
        self.assertIsNone(stream.next_frame(timeout=0.2))
        stats = stream.stats()
        self.assertGreaterEqual(stats.captures, 3)
        self.assertEqual(stats.frames_encoded, 1)
        self.assertEqual(stats.keyframes, 1)
        self.assertEqual(stats.change_frames, 0)
        self.assertGreaterEqual(stats.skipped_unchanged, 2)
        self.assertEqual(stats.frames_delivered, 1)
        self.assertEqual(stats.frames_dropped, 0)
        self.assertEqual(stats.frames_encoded, stats.keyframes + stats.change_frames + stats.continuous_frames)
        self.assertTrue(stats.running)

        self.assertTrue(stream.stop())
        self.assertFalse(stream.running)
        final = stream.stats()
        self.assertFalse(final.running)
        self.assertGreater(final.elapsed_s, 0.15)
        self.assertEqual(final.frames_encoded, 1)
        self.assertEqual(source.close_calls, 1)

    # ---- change detection uses the last encoded frame as reference --------
    def test_changed_frames_are_sent_and_diff_is_measured_against_last_encoded(self) -> None:
        values = (0, 0, 20, 20, 20, 60, 60, 60)
        source = FakeSource(images=[solid((320, 200), value) for value in values])
        stream = self.make_stream(
            source,
            idle_fps=20.0,
            change_threshold=10.0,
            min_send_interval_s=0.0,
            keyframe_interval_s=60.0,
        )
        stream.start()
        frames = collect_frames(stream, 3, timeout=3.0)
        self.assertEqual(len(frames), 3, "expected first frame + two change frames")
        self.assertEqual([f.sequence for f in frames], [1, 2, 3])
        self.assertEqual([f.reason for f in frames], ["first", "change", "change"])
        self.assertEqual([f.keyframe for f in frames], [True, False, False])
        self.assertAlmostEqual(frames[0].diff, 0.0, places=3)
        self.assertAlmostEqual(frames[1].diff, 20.0, delta=0.5)  # 20 vs last encoded 0
        self.assertAlmostEqual(frames[2].diff, 40.0, delta=0.5)  # 60 vs last encoded 20
        # Encoded pixels really match the supplied content (lossy JPEG tolerance).
        means = [
            float(np.asarray(decode_jpeg(f.jpeg).convert("L").resize((8, 8)), dtype=np.float32).mean())
            for f in frames
        ]
        self.assertAlmostEqual(means[0], 0.0, delta=5.0)
        self.assertAlmostEqual(means[1], 20.0, delta=5.0)
        self.assertAlmostEqual(means[2], 60.0, delta=5.0)

        self.assertIsNone(stream.next_frame(timeout=0.15))
        stats = stream.stats()
        self.assertEqual(stats.frames_encoded, 3)
        self.assertEqual(stats.keyframes, 1)
        self.assertEqual(stats.change_frames, 2)
        self.assertEqual(stats.continuous_frames, 0)
        self.assertGreaterEqual(stats.captures, 7)
        self.assertGreaterEqual(stats.skipped_unchanged, 3)
        self.assertEqual(stats.frames_delivered, 3)
        self.assertTrue(stream.stop())

    def test_slow_drift_accumulates_until_threshold_then_resets_reference(self) -> None:
        values = (0, 6, 12, 18, 24, 24, 24, 24)
        source = FakeSource(images=[solid((320, 200), value) for value in values])
        stream = self.make_stream(
            source,
            idle_fps=20.0,
            change_threshold=20.0,
            min_send_interval_s=0.0,
            keyframe_interval_s=60.0,
        )
        stream.start()
        frames = collect_frames(stream, 2, timeout=3.0)
        self.assertEqual(len(frames), 2)
        self.assertEqual(frames[0].reason, "first")
        self.assertEqual(frames[1].reason, "change")
        # Each step alone (6) is below threshold; the diff accumulates to 24
        # against the last *encoded* frame (black), not against the previous capture.
        self.assertAlmostEqual(frames[1].diff, 24.0, delta=0.5)
        self.assertIsNone(stream.next_frame(timeout=0.15), "drift after the send must be below threshold again")
        stats = stream.stats()
        self.assertEqual(stats.frames_encoded, 2)
        self.assertEqual(stats.change_frames, 1)
        self.assertTrue(stream.stop())

    # ---- mode switching / continuous route --------------------------------
    def test_acting_route_is_continuous_and_switch_back_to_listening_stops_sending(self) -> None:
        source = FakeSource(images=[solid((320, 200), 10)])
        stream = self.make_stream(
            source,
            idle_fps=25.0,
            listening_fps=25.0,
            acting_fps=40.0,
            change_threshold=50.0,
            min_send_interval_s=0.0,
            keyframe_interval_s=60.0,
            always_send_routes=("acting",),
        )
        stream.start()
        first = stream.next_frame(timeout=2.0)
        self.assertIsNotNone(first)
        assert first is not None
        self.assertEqual(first.sequence, 1)
        self.assertEqual(first.route, "idle")
        # Idle + static -> nothing more is sent.
        self.assertIsNone(stream.next_frame(timeout=0.12))

        stream.set_mode("acting")
        self.assertEqual(stream.mode, "acting")
        acting = collect_frames(stream, 4, timeout=2.0)
        self.assertEqual(len(acting), 4)
        self.assertEqual([f.reason for f in acting], ["continuous"] * 4)
        self.assertEqual([f.route for f in acting], ["acting"] * 4)
        self.assertEqual([f.sequence for f in acting], [2, 3, 4, 5])
        self.assertEqual([f.keyframe for f in acting], [False] * 4)
        self.assertEqual([f.diff for f in acting], [0.0] * 4)

        stream.set_mode("listening")
        # Drain at most one in-flight acting frame, then confirm silence.
        drained: list[ScreenFrame] = []
        while True:
            frame = stream.next_frame(timeout=0.12)
            if frame is None:
                break
            drained.append(frame)
        self.assertLessEqual(len(drained), 2)
        for frame in drained:
            self.assertIn(frame.route, ("acting", "listening"))
        self.assertIsNone(stream.next_frame(timeout=0.12))
        stats = stream.stats()
        self.assertGreaterEqual(stats.continuous_frames, 4)
        self.assertEqual(stats.change_frames, 0)
        self.assertEqual(stats.keyframes, 1)
        self.assertEqual(stats.frames_encoded, stats.keyframes + stats.change_frames + stats.continuous_frames)
        self.assertGreaterEqual(stats.skipped_unchanged, 2)
        self.assertEqual(stats.route, "listening")
        self.assertTrue(stream.stop())

    def test_default_policy_change_gates_even_the_acting_route(self) -> None:
        # Default always_send_routes=() follows ARCHITECTURE_V2's "static screen
        # is not re-encoded": acting still captures at 40 fps, but a static
        # screen only produces the first frame until the keyframe is due.
        source = FakeSource(images=[solid((320, 200), 10)])
        stream = self.make_stream(
            source,
            acting_fps=40.0,
            change_threshold=0.5,
            min_send_interval_s=0.0,
            keyframe_interval_s=60.0,
        )
        stream.set_mode("acting")
        stream.start()
        first = stream.next_frame(timeout=2.0)
        self.assertIsNotNone(first)
        assert first is not None
        self.assertEqual(first.reason, "first")
        self.assertEqual(first.route, "acting")
        self.assertIsNone(stream.next_frame(timeout=0.15))
        stats = stream.stats()
        self.assertGreaterEqual(stats.captures, 5)
        self.assertEqual(stats.frames_encoded, 1)
        self.assertEqual(stats.continuous_frames, 0)
        self.assertGreaterEqual(stats.skipped_unchanged, 4)
        self.assertEqual(stats.route, "acting")
        self.assertTrue(stream.stop())

    def test_set_mode_wakes_a_slow_idle_capture_promptly(self) -> None:
        source = FakeSource(images=[solid((320, 200), 10)])
        stream = self.make_stream(
            source,
            idle_fps=1.0,
            acting_fps=30.0,
            change_threshold=50.0,
            min_send_interval_s=0.0,
            keyframe_interval_s=60.0,
            always_send_routes=("acting",),
        )
        stream.start()
        first = stream.next_frame(timeout=2.0)
        self.assertIsNotNone(first)
        started = time.monotonic()
        stream.set_mode("acting")
        second = stream.next_frame(timeout=1.5)
        elapsed = time.monotonic() - started
        self.assertIsNotNone(second, "set_mode('acting') did not interrupt the 1 s idle wait")
        assert second is not None
        self.assertLess(elapsed, 0.6)
        self.assertEqual(second.route, "acting")
        self.assertEqual(second.reason, "continuous")
        self.assertEqual(second.sequence, 2)
        self.assertTrue(stream.stop())

    def test_set_mode_validation_and_pre_start_mode(self) -> None:
        source = FakeSource(images=[solid((320, 200), 10)])
        stream = self.make_stream(source, idle_fps=20.0, listening_fps=20.0, change_threshold=50.0)
        with self.assertRaises(ValueError):
            stream.set_mode("executing")
        self.assertEqual(stream.mode, "idle")
        stream.set_mode("listening")
        self.assertEqual(stream.mode, "listening")
        stream.start()
        frame = stream.next_frame(timeout=2.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.route, "listening")
        self.assertTrue(stream.stop())

    # ---- keyframes, min interval, forced keyframe ------------------------
    def test_keyframe_keepalive_resends_static_screen(self) -> None:
        source = FakeSource(images=[solid((320, 200), 10)])
        stream = self.make_stream(
            source,
            idle_fps=30.0,
            change_threshold=50.0,
            min_send_interval_s=0.0,
            keyframe_interval_s=0.18,
        )
        stream.start()
        frames = collect_frames(stream, 3, timeout=3.0)
        self.assertEqual(len(frames), 3, "expected first frame + two periodic keyframes")
        self.assertEqual([f.reason for f in frames], ["first", "keyframe", "keyframe"])
        self.assertEqual([f.keyframe for f in frames], [True, True, True])
        self.assertEqual([f.sequence for f in frames], [1, 2, 3])
        self.assertEqual([f.diff for f in frames], [0.0, 0.0, 0.0])
        self.assertGreaterEqual(frames[1].captured_at - frames[0].captured_at, 0.15)
        self.assertGreaterEqual(frames[2].captured_at - frames[1].captured_at, 0.15)
        stats = stream.stats()
        self.assertEqual(stats.keyframes, 3)
        self.assertEqual(stats.change_frames, 0)
        self.assertEqual(stats.continuous_frames, 0)
        self.assertGreaterEqual(stats.skipped_unchanged, 3)
        self.assertTrue(stream.stop())

    def test_min_send_interval_caps_continuous_acting_rate(self) -> None:
        source = FakeSource(images=[solid((320, 200), 10)])
        stream = self.make_stream(
            source,
            acting_fps=100.0,
            change_threshold=50.0,
            min_send_interval_s=0.08,
            keyframe_interval_s=60.0,
            always_send_routes=("acting",),
        )
        stream.set_mode("acting")
        stream.start()
        frames: list[ScreenFrame] = []
        deadline = time.monotonic() + 0.55
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            frame = stream.next_frame(timeout=remaining)
            if frame is None:
                break
            frames.append(frame)
        stats = stream.stats()
        self.assertTrue(stream.stop())
        self.assertGreaterEqual(len(frames), 4, "min-interval run produced too few frames")
        self.assertLessEqual(len(frames), 10, "minimum send interval of 80 ms was not enforced")
        self.assertEqual(frames[0].reason, "first")
        self.assertTrue(all(f.reason == "continuous" for f in frames[1:]))
        for previous, current in zip(frames, frames[1:]):
            self.assertGreaterEqual(current.captured_at - previous.captured_at, 0.065)
        if len(frames) >= 2:
            effective_fps = (len(frames) - 1) / (frames[-1].captured_at - frames[0].captured_at)
            self.assertLessEqual(effective_fps, 15.0)
        self.assertGreater(stats.skipped_min_interval, 0)
        self.assertGreater(stats.captures, stats.frames_encoded)

    def test_request_keyframe_wakes_idle_and_bypasses_timing_gates(self) -> None:
        source = FakeSource(images=[solid((320, 200), 10)])
        stream = self.make_stream(
            source,
            idle_fps=1.0,
            change_threshold=50.0,
            min_send_interval_s=10.0,
            keyframe_interval_s=60.0,
        )
        stream.start()
        first = stream.next_frame(timeout=2.0)
        self.assertIsNotNone(first)
        started = time.monotonic()
        stream.request_keyframe()
        second = stream.next_frame(timeout=1.2)
        elapsed = time.monotonic() - started
        self.assertIsNotNone(second, "request_keyframe() did not interrupt the idle wait")
        assert second is not None
        self.assertLess(elapsed, 0.7)
        self.assertEqual(second.sequence, 2)
        self.assertEqual(second.reason, "force")
        self.assertTrue(second.keyframe)
        self.assertEqual(second.route, "idle")
        stats = stream.stats()
        self.assertEqual(stats.forced_frames, 1)
        self.assertEqual(stats.keyframes, 2)
        self.assertEqual(stats.frames_encoded, 2)
        # The min-send gate still applies to ordinary captures after the force.
        self.assertIsNone(stream.next_frame(timeout=0.15))
        self.assertTrue(stream.stop())

    # ---- push channel semantics / backpressure ---------------------------
    def test_callback_drops_oldest_when_slow_and_never_blocks_capture(self) -> None:
        gate = threading.Event()
        received: list[ScreenFrame] = []
        received_lock = threading.Lock()

        def callback(frame: ScreenFrame) -> None:
            if frame.sequence == 1:
                gate.wait(timeout=5.0)
            with received_lock:
                received.append(frame)

        self.addCleanup(gate.set)  # runs before the stream.stop cleanup (LIFO)
        source = FakeSource(images=[solid((320, 200), 10)])
        stream = self.make_stream(
            source,
            on_frame=callback,
            acting_fps=50.0,
            change_threshold=50.0,
            min_send_interval_s=0.0,
            keyframe_interval_s=60.0,
            always_send_routes=("acting",),
            queue_size=1,
        )
        stream.set_mode("acting")
        stream.start()
        self.assertTrue(
            wait_until(lambda: stream.stats().frames_encoded >= 8, timeout=3.0),
            "producer did not keep encoding while the callback was blocked",
        )
        mid = stream.stats()
        self.assertEqual(mid.frames_delivered, 1, "callback is blocked inside the first frame")
        self.assertGreaterEqual(mid.frames_dropped, 2)
        self.assertEqual(mid.queue_depth, 1)
        self.assertEqual(mid.frames_encoded, mid.frames_delivered + mid.frames_dropped + mid.queue_depth)
        self.assertTrue(mid.running)

        gate.set()
        # Let the callback catch up and the producer publish a few more frames.
        self.assertTrue(wait_until(lambda: stream.stats().frames_delivered >= 3, timeout=2.0))
        self.assertTrue(stream.stop())
        final = stream.stats()
        with received_lock:
            sequences = [frame.sequence for frame in received]
        self.assertGreater(final.frames_dropped, 0)
        self.assertGreaterEqual(final.frames_delivered, 3)
        self.assertEqual(final.queue_depth, 0)
        self.assertEqual(final.frames_encoded, final.frames_delivered + final.frames_dropped)
        self.assertEqual(len(received), final.frames_delivered)
        self.assertEqual(sequences, sorted(set(sequences)), "callback must see strictly increasing frames")
        self.assertGreater(sequences[-1], 1)
        self.assertEqual(sequences[-1], final.latest_sequence)
        self.assertEqual(final.callback_errors, 0)

    def test_callback_exceptions_are_counted_and_do_not_kill_the_stream(self) -> None:
        seen: list[int] = []

        def callback(frame: ScreenFrame) -> None:
            seen.append(frame.sequence)
            raise ValueError("boom")

        source = FakeSource(images=[solid((320, 200), 10)])
        stream = self.make_stream(
            source,
            on_frame=callback,
            acting_fps=50.0,
            change_threshold=50.0,
            min_send_interval_s=0.0,
            keyframe_interval_s=60.0,
            always_send_routes=("acting",),
        )
        stream.set_mode("acting")
        stream.start()
        self.assertTrue(wait_until(lambda: stream.stats().callback_errors >= 3, timeout=2.0))
        stats = stream.stats()
        self.assertTrue(stats.running)
        self.assertGreaterEqual(stats.frames_delivered, 3)
        self.assertEqual(stats.frames_encoded, stats.frames_delivered + stats.frames_dropped)
        self.assertGreaterEqual(stats.frames_encoded, 3)
        self.assertTrue(stats.last_error is not None and stats.last_error.startswith("callback: ValueError: boom"))
        self.assertTrue(stream.stop())
        final = stream.stats()
        self.assertGreaterEqual(final.callback_errors, 3)
        self.assertEqual(len(seen), len(set(seen)), "frames should not be delivered twice")
        # Every delivered frame ran through the callback and raised; once the
        # queue is drained that equality is exact (a raising callback is fast,
        # so nothing should be dropped in this test).
        self.assertEqual(final.callback_errors, final.frames_delivered)

    def test_latest_frame_polling_uses_no_push_queue_and_counts_no_drops(self) -> None:
        source = FakeSource(images=[solid((320, 200), 10)])
        stream = self.make_stream(
            source,
            acting_fps=50.0,
            change_threshold=50.0,
            min_send_interval_s=0.0,
            keyframe_interval_s=60.0,
            always_send_routes=("acting",),
        )
        stream.set_mode("acting")
        stream.start()
        self.assertTrue(wait_until(lambda: stream.stats().frames_encoded >= 5, timeout=2.0))
        latest = stream.latest_frame()
        self.assertIsNotNone(latest)
        assert latest is not None
        stats = stream.stats()
        self.assertEqual(stats.frames_delivered, 0)
        self.assertEqual(stats.frames_dropped, 0)
        self.assertEqual(stats.queue_depth, 0)
        self.assertGreaterEqual(stats.latest_sequence, 5)
        self.assertEqual(latest.sequence, stats.latest_sequence)
        self.assertEqual(stats.continuous_frames, stats.frames_encoded - 1)
        self.assertEqual(stats.keyframes, 1)
        self.assertTrue(wait_until(lambda: stream.latest_frame() is not latest, timeout=1.0))
        newer = stream.latest_frame()
        assert newer is not None
        self.assertGreater(newer.sequence, latest.sequence)
        # Snapshot is JSON-friendly and internally consistent.
        data = stats.to_dict()
        json.dumps(data)
        self.assertEqual(data["dropped"], stats.frames_dropped)
        self.assertEqual(data["encoded"], stats.frames_encoded)
        self.assertEqual(stats.frames_encoded, stats.keyframes + stats.change_frames + stats.continuous_frames)
        self.assertGreater(stats.elapsed_s, 0.0)
        self.assertGreater(stats.fps, 0.0)
        self.assertGreaterEqual(stats.capture_fps, stats.fps)
        self.assertGreater(stats.avg_jpeg_bytes, 0.0)
        self.assertGreaterEqual(stats.max_jpeg_bytes, stats.avg_jpeg_bytes)
        self.assertEqual(stats.max_jpeg_bytes, max(len(f.jpeg) for f in [latest, newer]))
        self.assertGreaterEqual(stats.avg_frame_ms, stats.avg_capture_ms)
        self.assertGreaterEqual(stats.max_frame_ms, stats.avg_frame_ms)
        # process_time is coarse for a ~0.1 s session; never negative, and the
        # 12 s benchmark is what reports meaningful CPU percentages.
        self.assertGreaterEqual(stats.cpu_percent, 0.0)
        self.assertGreaterEqual(stats.cpu_time_s, 0.0)
        self.assertIsInstance(stats, StreamStats)
        self.assertTrue(stream.stop())

    def test_frames_generator_yields_in_order_and_ends_after_stop(self) -> None:
        source = FakeSource(images=[solid((320, 200), 10)])
        stream = self.make_stream(
            source,
            acting_fps=50.0,
            change_threshold=50.0,
            min_send_interval_s=0.0,
            keyframe_interval_s=60.0,
            always_send_routes=("acting",),
        )
        stream.set_mode("acting")
        stream.start()
        iterator = stream.frames()
        first_four = [next(iterator) for _ in range(4)]
        self.assertEqual([f.sequence for f in first_four], [1, 2, 3, 4])
        self.assertTrue(stream.stop())
        rest = list(iterator)
        final = stream.stats()
        sequences = [f.sequence for f in first_four + rest]
        self.assertEqual(sequences, sorted(set(sequences)))
        self.assertTrue(all(sequence > 4 for sequence in [f.sequence for f in rest]))
        self.assertEqual(len(sequences), final.frames_delivered)
        self.assertEqual(final.frames_encoded, final.frames_delivered + final.frames_dropped)
        self.assertEqual(sequences[-1], final.latest_sequence)
        self.assertIsNone(stream.next_frame(timeout=0.05))

    # ---- geometry / ROI / target widths ----------------------------------
    def test_roi_is_offset_clipped_and_target_width_applies_to_crop(self) -> None:
        # ROI fully inside: (40,20,200,100) on monitor at (100,50) -> abs (140,70,200,100).
        source = FakeSource(
            monitor=(100, 50, 400, 200),
            images=[solid((200, 100), 30)],
        )
        stream = self.make_stream(
            source, target_width=1024, roi=(40, 20, 200, 100), idle_fps=20.0, change_threshold=50.0
        )
        stream.start()
        frame = stream.next_frame(timeout=2.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(source.regions[0], (140, 70, 200, 100))
        # Region is narrower than target_width: never upscale.
        self.assertEqual((frame.width, frame.height), (200, 100))
        self.assertEqual(decode_jpeg(frame.jpeg).size, (200, 100))
        self.assertEqual(stream.monitor, MonitorInfo(100, 50, 400, 200))
        self.assertEqual(stream.region, (140, 70, 200, 100))
        self.assertTrue(stream.stop())

        # ROI partially outside the monitor: clip width/height, keep the offset.
        source2 = FakeSource(monitor=(100, 50, 400, 200), images=[solid((100, 50), 40)])
        stream2 = self.make_stream(
            source2, target_width=64, roi=(300, 150, 500, 500), idle_fps=20.0, change_threshold=50.0
        )
        stream2.start()
        frame2 = stream2.next_frame(timeout=2.0)
        self.assertIsNotNone(frame2)
        assert frame2 is not None
        self.assertEqual(source2.regions[0], (400, 200, 100, 50))
        # target_width 64 < crop width 100 -> downscale 100x50 to 64x32.
        self.assertEqual((frame2.width, frame2.height), (64, 32))
        self.assertEqual(decode_jpeg(frame2.jpeg).size, (64, 32))
        self.assertTrue(stream2.stop())

    def test_roi_outside_monitor_raises_value_error_and_closes_source(self) -> None:
        source = FakeSource(monitor=(100, 50, 400, 200), images=[solid((400, 200), 0)])
        stream = self.make_stream(source, roi=(400, 0, 10, 10))
        with self.assertRaises(ValueError) as raised:
            stream.start()
        self.assertIn("roi", str(raised.exception).lower())
        self.assertFalse(stream.running)
        self.assertEqual(source.close_calls, 1)
        self.assertTrue(stream.stop())
        self.assertIsNone(stream.latest_frame())
        self.assertIsNone(stream.next_frame(timeout=0.02))
        self.assertEqual(stream.stats().frames_encoded, 0)

    def test_benchmark_target_widths_downscale_2560x1600_primary(self) -> None:
        big = solid((2560, 1600), 128)
        expected = {1024: 640, 1040: 650, 1280: 800, 1440: 900}
        for target, expected_height in expected.items():
            with self.subTest(target_width=target):
                source = FakeSource(monitor=(0, 0, 2560, 1600), image=big)
                stream = self.make_stream(source, target_width=target, idle_fps=20.0, change_threshold=50.0)
                stream.start()
                frame = stream.next_frame(timeout=3.0)
                self.assertIsNotNone(frame)
                assert frame is not None
                self.assertEqual((frame.width, frame.height), (target, expected_height))
                self.assertEqual(decode_jpeg(frame.jpeg).size, (target, expected_height))
                self.assertEqual(source.regions[0], (0, 0, 2560, 1600))
                self.assertTrue(stream.stop())

    # ---- error handling / lifecycle --------------------------------------
    def test_capture_errors_are_counted_and_stream_recovers(self) -> None:
        source = FakeSource(images=[solid((320, 200), 0)], fail_grabs=2)
        stream = self.make_stream(
            source,
            idle_fps=30.0,
            change_threshold=50.0,
            capture_backoff_s=0.02,
        )
        stream.start()
        frame = stream.next_frame(timeout=2.0)
        self.assertIsNotNone(frame)
        assert frame is not None
        self.assertEqual(frame.sequence, 1)
        self.assertEqual(frame.reason, "first")
        stats = stream.stats()
        self.assertGreaterEqual(stats.capture_errors, 2)
        self.assertIsNotNone(stats.last_error)
        assert stats.last_error is not None
        self.assertIn("capture: OSError: simulated capture failure", stats.last_error)
        self.assertTrue(stats.running)
        self.assertEqual(stats.frames_encoded, 1)
        self.assertTrue(stream.stop())
        self.assertEqual(source.close_calls, 1)

    def test_encode_failure_is_counted_and_first_frame_is_retried(self) -> None:
        real_encode = vision_stream.encode_jpeg
        calls = {"count": 0}

        def flaky(image, quality=72, optimize=False):
            calls["count"] += 1
            if calls["count"] == 1:
                raise OSError("simulated encode failure")
            return real_encode(image, quality=quality, optimize=optimize)

        source = FakeSource(images=[solid((320, 200), 10)])
        with mock.patch.object(vision_stream, "encode_jpeg", side_effect=flaky):
            stream = self.make_stream(
                source,
                idle_fps=25.0,
                change_threshold=50.0,
                min_send_interval_s=0.0,
                keyframe_interval_s=60.0,
            )
            stream.start()
            frame = stream.next_frame(timeout=2.0)
            self.assertIsNotNone(frame)
            assert frame is not None
            # The failed encode must not consume the first-frame slot or advance
            # the reference thumbnail; the retry is still sequence 1 / "first".
            self.assertEqual(frame.sequence, 1)
            self.assertEqual(frame.reason, "first")
            self.assertTrue(frame.keyframe)
            self.assertEqual(frame.diff, 0.0)
            stats = stream.stats()
            self.assertEqual(stats.encode_errors, 1)
            self.assertGreaterEqual(stats.captures, 2)
            self.assertEqual(stats.frames_encoded, 1)
            self.assertIsNotNone(stats.last_error)
            assert stats.last_error is not None
            self.assertIn("encode: OSError: simulated encode failure", stats.last_error)
            self.assertTrue(stats.running)
            self.assertTrue(stream.stop())
        self.assertGreaterEqual(calls["count"], 2)

    def test_source_open_failure_surfaces_and_stop_is_safe(self) -> None:
        source = FakeSource(open_error=OSError("no display"))
        stream = self.make_stream(source)
        with self.assertRaises(RuntimeError) as raised:
            stream.start()
        self.assertIn("failed to open screen capture source", str(raised.exception))
        self.assertIsInstance(raised.exception.__cause__, OSError)
        self.assertFalse(stream.running)
        self.assertEqual(source.open_calls, 1)
        self.assertEqual(source.close_calls, 1)
        self.assertTrue(stream.stop())
        self.assertIsNone(stream.latest_frame())
        self.assertIsNone(stream.next_frame(timeout=0.05))
        stats = stream.stats()
        self.assertFalse(stats.running)
        self.assertEqual(stats.frames_encoded, 0)
        self.assertEqual(stats.captures, 0)

    def test_lifecycle_double_start_stop_restart_and_context_manager(self) -> None:
        source = FakeSource(images=[solid((320, 200), 0)])
        stream = self.make_stream(source, idle_fps=20.0, change_threshold=50.0)
        self.assertFalse(stream.running)
        self.assertIsNone(stream.next_frame(timeout=0.0), "next_frame before start returns immediately")

        stream.start()
        self.assertTrue(stream.running)
        with self.assertRaises(RuntimeError):
            stream.start()
        first = stream.next_frame(timeout=2.0)
        self.assertIsNotNone(first)
        assert first is not None
        self.assertEqual(first.sequence, 1)
        self.assertTrue(stream.stop())
        self.assertFalse(stream.running)
        self.assertTrue(stream.stop(), "stop() is idempotent")
        self.assertIsNone(stream.next_frame(timeout=0.05))

        # Restart: fresh session, sequence and counters reset, mode preserved.
        stream.start()
        self.assertTrue(stream.running)
        second = stream.next_frame(timeout=2.0)
        self.assertIsNotNone(second)
        assert second is not None
        self.assertEqual(second.sequence, 1)
        self.assertEqual(second.reason, "first")
        self.assertGreaterEqual(second.captured_at, first.captured_at)
        self.assertTrue(stream.stop())
        self.assertEqual(source.open_calls, 2)
        self.assertEqual(source.close_calls, 2)
        fresh = stream.stats()
        self.assertEqual(fresh.frames_encoded, 1)
        self.assertEqual(fresh.elapsed_s > 0, True)

        # Context manager starts and stops, and closes the source.
        source2 = FakeSource(images=[solid((320, 200), 0)])
        cfg = make_config(idle_fps=20.0, change_threshold=50.0)
        with AdaptiveScreenStream(cfg, source=source2) as managed:
            self.assertTrue(managed.running)
            frame = managed.next_frame(timeout=2.0)
            self.assertIsNotNone(frame)
        self.assertFalse(managed.running)
        self.assertEqual(source2.open_calls, 1)
        self.assertEqual(source2.close_calls, 1)


# ---------------------------------------------------------------------------
# Opt-in real-screen smoke tests (never run by default; no images persisted)
# ---------------------------------------------------------------------------
@unittest.skipUnless(
    os.environ.get("LUOZI_VISION_SMOKE") == "1",
    "set LUOZI_VISION_SMOKE=1 to grab the real primary screen (no images are saved)",
)
class RealScreenSmokeTests(unittest.TestCase):
    def test_mss_capture_open_grab_close(self) -> None:
        capture = MssCapture(1)
        info = capture.open()
        try:
            self.assertGreater(info.width, 0)
            self.assertGreater(info.height, 0)
            region = (info.left, info.top, min(640, info.width), min(360, info.height))
            image = capture.grab(region)
            self.assertEqual(image.mode, "RGB")
            self.assertEqual(image.size, (region[2], region[3]))
        finally:
            capture.close()

    def test_real_stream_first_frame_respects_target_width(self) -> None:
        cfg = VisionStreamConfig(target_width=1024, idle_fps=2.0, min_send_interval_s=0.0)
        source = MssCapture(cfg.monitor_index)
        monitor = source.open()
        source.close()
        stream = AdaptiveScreenStream(cfg)
        try:
            stream.start()
            frame = stream.next_frame(timeout=5.0)
            self.assertIsNotNone(frame)
            assert frame is not None
            expected_width = min(1024, monitor.width)
            expected_height = round(monitor.height * expected_width / monitor.width)
            self.assertEqual((frame.width, frame.height), (expected_width, expected_height))
            self.assertEqual(decode_jpeg(frame.jpeg).size, (expected_width, expected_height))
            self.assertEqual(frame.route, "idle")
            self.assertTrue(frame.keyframe)
            self.assertGreater(frame.size_bytes, 1000)
        finally:
            self.assertTrue(stream.stop(5.0))


if __name__ == "__main__":
    unittest.main(verbosity=2)

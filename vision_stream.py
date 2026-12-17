"""Adaptive continuous screen-frame stream for luozi v2.0.

This module upgrades the old ``capture.ScreenGrabber`` (one blocking
``mss`` grab -> JPEG per second) into a small, independently testable
capture pipeline intended for a pure-visual realtime agent:

    mss primary-screen grab
        -> downscale to ``target_width`` (no upscaling)
        -> 64x40 grayscale thumbnail + mean-abs-diff vs last encoded frame
        -> FrameSender policy (first frame / force / keyframe / change /
           continuous route / min-send-interval)
        -> JPEG encode only when a frame is actually going to be delivered
        -> latest-frame slot + optional bounded drop-oldest delivery queue
           (``next_frame()`` / ``frames()`` / ``on_frame`` callback)

The stream never sends input to the OS: it only reads pixels (``mss``) and
runs Pillow/numpy work on a worker thread.  It does not import PyAutoGUI.

Quick start
-----------
::

    from vision_stream import AdaptiveScreenStream, VisionStreamConfig

    stream = AdaptiveScreenStream(VisionStreamConfig(target_width=1024))
    stream.start()                      # idle ~1 fps, change-gated
    stream.set_mode("listening")        # ~5 fps captures
    frame = stream.latest_frame()       # ScreenFrame | None
    stream.set_mode("acting")           # ~12 fps captures
    stream.stop()

    print(stream.stats().to_dict())

Delivery model
--------------
* ``latest_frame()`` is always the most recently encoded frame.  Polling it
  never applies backpressure and never counts as a dropped frame.
* ``next_frame()`` / ``frames()`` / ``on_frame`` are an optional *push*
  channel.  The first consumer attaches a bounded FIFO (``queue_size``,
  default 1 = latest only).  When it is full, the oldest frame is evicted and
  ``frames_dropped`` increments; the producer never blocks.  If no push
  consumer is attached, nothing is queued and ``frames_dropped`` stays 0.
* ``on_frame`` runs on a dedicated dispatcher thread, not on the capture
  thread, so a slow callback cannot slow down capture.  A callback that is
  slower than the frame rate causes old queued frames to be dropped.
* ``frames()`` / ``next_frame()`` are single-consumer; do not mix them with
  ``on_frame`` or with multiple iterators if every frame matters.

Change metric
-------------
``diff`` is the mean absolute difference of 8-bit luminance thumbnails
(default 64x40, ``thumbnail_size``), in the same 0..255 units as v1.10's
``ScreenGrabber`` diff.  It is measured against the thumbnail of the last
*encoded* frame, so slow drifts accumulate until they cross
``change_threshold`` instead of being forgotten frame to frame.  The first
frame reports ``diff == 0.0`` and is always sent.  ``ScreenFrame.diff`` is
exposed raw; only the decision uses ``diff >= change_threshold``.

Send policy (``FrameSender.decide``), in order:

1. ``force=True`` (``request_keyframe()``)      -> send, keyframe
2. no frame sent yet                             -> send ("first"), keyframe
3. ``elapsed < min_send_interval_s``             -> skip ("min_interval")
4. ``elapsed >= keyframe_interval_s``            -> send, keyframe
5. ``diff >= change_threshold``                  -> send ("change")
6. route is in ``always_send_routes``            -> send ("continuous")
7. otherwise                                     -> skip ("unchanged")

The default ``always_send_routes`` is empty, so a static screen is never
re-encoded except for the periodic keyframe.  For closed-loop acting, where
the model should see every frame even when a click changes few pixels, set
``always_send_routes=("acting",)`` (engines can still gate forwarding to the
model independently of capture/encoding).

Only ``vision_stream.py`` is needed at runtime; there are no new third-party
dependencies beyond ``mss``, ``Pillow`` and ``numpy`` (already in
``requirements.txt``).  ``mss`` is imported lazily when the real capture
source is opened, so tests and CPU-only benchmarks can inject a
``CaptureSource`` without touching the desktop.
"""

from __future__ import annotations

import io
import threading
import time
from collections import deque
from dataclasses import asdict, dataclass
from typing import Any, Callable, Iterator, Literal, Protocol, runtime_checkable

import numpy as np
from PIL import Image

__all__ = [
    "ROUTES",
    "AdaptiveScreenStream",
    "CaptureSource",
    "FrameSender",
    "MonitorInfo",
    "MssCapture",
    "Route",
    "ScreenFrame",
    "SendDecision",
    "StreamStats",
    "VisionStreamConfig",
    "encode_jpeg",
]

Route = Literal["idle", "listening", "acting"]
ROUTES: tuple[Route, ...] = ("idle", "listening", "acting")
SEND_REASONS: tuple[str, ...] = (
    "first",
    "force",
    "keyframe",
    "change",
    "continuous",
    "min_interval",
    "unchanged",
)

_OPEN_TIMEOUT_S = 10.0
_MAX_TARGET_WIDTH = 7680
_MAX_FPS = 120.0


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
def _as_int(name: str, value: Any, *, minimum: int, maximum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int, got {value!r}")
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be in [{minimum}, {maximum}], got {value!r}")
    return value


def _as_float(
    name: str,
    value: Any,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    exclusive_min: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {value!r}")
    result = float(value)
    if not np.isfinite(result):
        raise ValueError(f"{name} must be finite, got {value!r}")
    if minimum is not None:
        if exclusive_min and not result > minimum:
            raise ValueError(f"{name} must be > {minimum}, got {value!r}")
        if not exclusive_min and result < minimum:
            raise ValueError(f"{name} must be >= {minimum}, got {value!r}")
    if maximum is not None and result > maximum:
        raise ValueError(f"{name} must be <= {maximum}, got {value!r}")
    return result


@dataclass(frozen=True)
class VisionStreamConfig:
    """Tunables for :class:`AdaptiveScreenStream`.

    All durations are in seconds and all ``*_fps`` values are capture rates.
    Invalid values raise ``ValueError`` at construction time.
    """

    target_width: int = 1024
    """Width of encoded frames.  Frames wider than this are downscaled with
    bilinear resampling; narrower frames are never upscaled.  ``1024``/``1040``
    /``1280``/``1440`` are the benchmarked options."""

    jpeg_quality: int = 72
    """Pillow JPEG quality (1..100).  72 matches the v1.10 default look."""

    idle_fps: float = 1.0
    """Capture rate while idle (no user speech / no task)."""

    listening_fps: float = 5.0
    """Capture rate while listening to the user."""

    acting_fps: float = 12.0
    """Capture rate while the agent is acting / verifying."""

    change_threshold: float = 0.5
    """Mean absolute luma diff (0..255) at/above which a frame is sent.
    ``0.0`` sends every capture that passes the min-send-interval gate.
    Real desktop noise measured ~0.03 on a 2560x1600 screen; 0.5 ignores that
    while still reacting to window/scroll/video changes.  Lower it (e.g. 0.15)
    if small UI updates must trigger sends; v1.10's keepalive threshold was
    1.0, which only reacts to large changes at 64x40."""

    min_send_interval_s: float = 0.05
    """Hard minimum between two encoded frames (except the first frame and an
    explicit ``request_keyframe()``).  ``0.0`` disables the gate."""

    keyframe_interval_s: float = 2.5
    """Maximum age of the last encoded frame.  A periodic keyframe is sent
    even when the screen did not change, replacing v1.10's 2.5 s keepalive.
    Must be > 0."""

    always_send_routes: tuple[Route, ...] = ()
    """Routes that send every capture (subject to ``min_send_interval_s``)
    even when ``diff`` is below the threshold.  Empty by default so static
    screens are not re-encoded.  Set ``("acting",)`` for closed-loop acting
    where the model should receive continuous visual feedback."""

    thumbnail_size: tuple[int, int] = (64, 40)
    """Grayscale thumbnail (width, height) used for the diff metric."""

    roi: tuple[int, int, int, int] | None = None
    """Optional ``(left, top, width, height)`` region in monitor pixels
    (relative to the primary monitor's top-left).  It is clipped to the
    monitor and then ``target_width`` applies to the cropped width.  When set,
    ScreenFrame coordinates describe the crop, not the full monitor."""

    monitor_index: int = 1
    """``mss`` monitor index.  mss reserves index 0 for the union of all
    monitors and exposes the primary monitor at index 1 (default)."""

    queue_size: int = 1
    """Capacity of the push-delivery FIFO.  1 keeps only the newest frame
    waiting for ``next_frame()``/``on_frame``; extra frames are dropped
    oldest-first and counted in ``frames_dropped``."""

    jpeg_optimize: bool = False
    """Pillow ``optimize=True`` shrinks JPEGs slightly but costs CPU; off for
    realtime capture."""

    capture_backoff_s: float = 0.25
    """Delay before retrying after a failed screen grab."""

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "target_width", _as_int("target_width", self.target_width, minimum=64, maximum=_MAX_TARGET_WIDTH)
        )
        object.__setattr__(self, "jpeg_quality", _as_int("jpeg_quality", self.jpeg_quality, minimum=1, maximum=100))
        for name in ("idle_fps", "listening_fps", "acting_fps"):
            object.__setattr__(
                self, name, _as_float(name, getattr(self, name), minimum=0.0, maximum=_MAX_FPS, exclusive_min=True)
            )
        object.__setattr__(
            self,
            "change_threshold",
            _as_float("change_threshold", self.change_threshold, minimum=0.0, maximum=255.0),
        )
        object.__setattr__(
            self,
            "min_send_interval_s",
            _as_float("min_send_interval_s", self.min_send_interval_s, minimum=0.0, maximum=60.0),
        )
        object.__setattr__(
            self,
            "keyframe_interval_s",
            _as_float("keyframe_interval_s", self.keyframe_interval_s, minimum=0.0, maximum=3600.0, exclusive_min=True),
        )
        thumb = self.thumbnail_size
        if not isinstance(thumb, (tuple, list)) or len(thumb) != 2:
            raise ValueError(f"thumbnail_size must be a (width, height) pair, got {thumb!r}")
        object.__setattr__(
            self,
            "thumbnail_size",
            (
                _as_int("thumbnail_size[0]", thumb[0], minimum=4, maximum=512),
                _as_int("thumbnail_size[1]", thumb[1], minimum=4, maximum=512),
            ),
        )
        roi = self.roi
        if roi is not None:
            if not isinstance(roi, (tuple, list)) or len(roi) != 4:
                raise ValueError(f"roi must be (left, top, width, height) or None, got {roi!r}")
            left, top, width, height = roi
            object.__setattr__(
                self,
                "roi",
                (
                    _as_int("roi.left", left, minimum=0, maximum=1_000_000),
                    _as_int("roi.top", top, minimum=0, maximum=1_000_000),
                    _as_int("roi.width", width, minimum=1, maximum=1_000_000),
                    _as_int("roi.height", height, minimum=1, maximum=1_000_000),
                ),
            )
        object.__setattr__(self, "monitor_index", _as_int("monitor_index", self.monitor_index, minimum=1, maximum=64))
        object.__setattr__(self, "queue_size", _as_int("queue_size", self.queue_size, minimum=1, maximum=1024))
        if not isinstance(self.jpeg_optimize, bool):
            raise ValueError(f"jpeg_optimize must be a bool, got {self.jpeg_optimize!r}")
        object.__setattr__(
            self,
            "capture_backoff_s",
            _as_float("capture_backoff_s", self.capture_backoff_s, minimum=0.01, maximum=10.0),
        )
        routes = self.always_send_routes
        if isinstance(routes, str):
            routes = (routes,)
        try:
            route_tuple = tuple(routes)
        except TypeError as exc:
            raise ValueError(f"always_send_routes must be an iterable of routes, got {routes!r}") from exc
        deduped: list[Route] = []
        for route in route_tuple:
            if route not in ROUTES:
                raise ValueError(f"always_send_routes contains unknown route {route!r}; valid: {ROUTES}")
            if route not in deduped:
                deduped.append(route)  # type: ignore[arg-type]
        object.__setattr__(self, "always_send_routes", tuple(deduped))

    def fps_for(self, mode: str) -> float:
        """Capture fps for ``"idle"``, ``"listening"`` or ``"acting"``."""
        if mode == "idle":
            return self.idle_fps
        if mode == "listening":
            return self.listening_fps
        if mode == "acting":
            return self.acting_fps
        raise ValueError(f"unknown mode {mode!r}; valid: {ROUTES}")


# ---------------------------------------------------------------------------
# Frames and statistics
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ScreenFrame:
    """One encoded screen frame.  ``jpeg`` is the only large field."""

    jpeg: bytes
    width: int
    height: int
    captured_at: float
    """Unix epoch seconds (``time.time``) sampled when the grab started."""

    sequence: int
    """1-based counter of *encoded* frames in this stream session."""

    diff: float
    """Mean absolute luma diff vs the last encoded frame; 0.0 for the first."""

    route: Route
    """Capture mode at the moment this frame was grabbed."""

    encode_ms: float
    """Time spent inside Pillow JPEG encoding for this frame."""

    keyframe: bool = False
    reason: str = "first"
    """One of :data:`SEND_REASONS`: first/force/keyframe/change/continuous."""

    capture_ms: float = 0.0
    """Time spent in ``source.grab()`` (mss grab + RGB conversion)."""

    @property
    def size_bytes(self) -> int:
        return len(self.jpeg)

    def to_meta(self) -> dict[str, Any]:
        """Small JSON-friendly metadata dict (no JPEG bytes)."""
        return {
            "sequence": self.sequence,
            "width": self.width,
            "height": self.height,
            "captured_at": round(self.captured_at, 3),
            "diff": round(self.diff, 4),
            "route": self.route,
            "encode_ms": round(self.encode_ms, 3),
            "capture_ms": round(self.capture_ms, 3),
            "bytes": len(self.jpeg),
            "keyframe": self.keyframe,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class StreamStats:
    """Immutable snapshot returned by :meth:`AdaptiveScreenStream.stats`.

    Definitions worth knowing:

    * ``captures`` counts successful grabs (including frames later skipped).
      ``capture_errors + captures`` is the number of grab attempts.
    * ``frames_encoded`` counts frames that were encoded and published.
      ``frames_encoded == keyframes + change_frames + continuous_frames``
      (``forced_frames`` is a subset of ``keyframes``; ``first`` is counted as
      a keyframe).
    * ``frames_delivered`` + ``frames_dropped`` equals the number of frames
      pushed to an attached push consumer once the queue has drained.
      Without an attached push consumer both stay 0 and every frame lives only
      in the latest-frame slot.
    * ``fps`` is encoded frames per second; ``capture_fps`` is grab attempts
      that succeeded per second; ``delivered_fps`` is push deliveries per sec.
    * ``avg_frame_ms`` / ``max_frame_ms`` cover every successful capture from
      grab start to "ready or skipped" (grab + resize + thumbnail + diff +
      decision + JPEG encode when sent).  Errors are excluded.  This is the
      in-process latency from capture to a deliverable frame; model/network
      latency is out of scope.
    * ``cpu_percent`` is ``time.process_time()`` delta / wall elapsed * 100
      for the **whole process** (producer + callback + caller).  It can exceed
      100 on multi-threaded workloads; it is not per-thread.
    """

    route: str = "idle"
    running: bool = False
    elapsed_s: float = 0.0
    captures: int = 0
    capture_errors: int = 0
    encode_errors: int = 0
    callback_errors: int = 0
    frames_encoded: int = 0
    frames_delivered: int = 0
    frames_dropped: int = 0
    keyframes: int = 0
    change_frames: int = 0
    continuous_frames: int = 0
    forced_frames: int = 0
    skipped_unchanged: int = 0
    skipped_min_interval: int = 0
    capture_fps: float = 0.0
    fps: float = 0.0
    delivered_fps: float = 0.0
    avg_jpeg_bytes: float = 0.0
    max_jpeg_bytes: int = 0
    total_jpeg_bytes: int = 0
    avg_capture_ms: float = 0.0
    max_capture_ms: float = 0.0
    avg_encode_ms: float = 0.0
    max_encode_ms: float = 0.0
    avg_frame_ms: float = 0.0
    max_frame_ms: float = 0.0
    cpu_time_s: float = 0.0
    cpu_percent: float = 0.0
    queue_depth: int = 0
    latest_sequence: int = 0
    last_error: str | None = None

    @property
    def dropped(self) -> int:
        """Alias for ``frames_dropped`` (matches the ``dropped`` wording in v2 docs)."""
        return self.frames_dropped

    @property
    def encoded(self) -> int:
        """Alias for ``frames_encoded``."""
        return self.frames_encoded

    def to_dict(self) -> dict[str, Any]:
        """JSON-serialisable dict of all fields plus the two aliases."""
        data = asdict(self)
        data["dropped"] = self.frames_dropped
        data["encoded"] = self.frames_encoded
        return data


# ---------------------------------------------------------------------------
# Pure send policy
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SendDecision:
    send: bool
    reason: str
    keyframe: bool
    elapsed_s: float | None = None
    """Seconds since the last encoded frame, or None if none was sent yet."""


class FrameSender:
    """Pure scheduler deciding whether a captured frame should be encoded.

    The sender is deliberately free of clocks, threads and image code so its
    policy can be unit-tested with explicit timestamps.  The caller passes a
    monotonic ``now``; call :meth:`mark_sent` with the same timestamp only
    after encoding succeeded.  Callers decide what "route" means: pass
    ``continuous=True`` for routes in ``VisionStreamConfig.always_send_routes``
    and ``force=True`` for an explicit keyframe request.
    """

    def __init__(
        self,
        *,
        change_threshold: float = 0.5,
        min_send_interval_s: float = 0.05,
        keyframe_interval_s: float = 2.5,
    ) -> None:
        self.change_threshold = _as_float("change_threshold", change_threshold, minimum=0.0, maximum=255.0)
        self.min_send_interval_s = _as_float("min_send_interval_s", min_send_interval_s, minimum=0.0, maximum=60.0)
        self.keyframe_interval_s = _as_float(
            "keyframe_interval_s", keyframe_interval_s, minimum=0.0, maximum=3600.0, exclusive_min=True
        )
        self._last_sent_at: float | None = None
        self.sent_count = 0

    @classmethod
    def from_config(cls, config: VisionStreamConfig) -> "FrameSender":
        return cls(
            change_threshold=config.change_threshold,
            min_send_interval_s=config.min_send_interval_s,
            keyframe_interval_s=config.keyframe_interval_s,
        )

    @property
    def last_sent_at(self) -> float | None:
        return self._last_sent_at

    def reset(self) -> None:
        """Forget the previous frame (used when a stream session restarts)."""
        self._last_sent_at = None
        self.sent_count = 0

    def decide(self, now: float, diff: float, *, force: bool = False, continuous: bool = False) -> SendDecision:
        """Return the decision for a capture at monotonic time ``now``.

        ``force`` and the first frame bypass every gate.  Otherwise, in
        order: minimum interval -> keyframe age -> change threshold ->
        continuous route -> skip.  This method never mutates state.
        """
        if force:
            elapsed = None if self._last_sent_at is None else max(0.0, float(now) - self._last_sent_at)
            return SendDecision(True, "force", True, elapsed)
        if self._last_sent_at is None:
            return SendDecision(True, "first", True, None)
        elapsed = max(0.0, float(now) - self._last_sent_at)
        if elapsed < self.min_send_interval_s:
            return SendDecision(False, "min_interval", False, elapsed)
        if elapsed >= self.keyframe_interval_s:
            return SendDecision(True, "keyframe", True, elapsed)
        if float(diff) >= self.change_threshold:
            return SendDecision(True, "change", False, elapsed)
        if continuous:
            return SendDecision(True, "continuous", False, elapsed)
        return SendDecision(False, "unchanged", False, elapsed)

    def mark_sent(self, now: float) -> None:
        """Record that a frame decided at ``now`` was actually encoded."""
        self._last_sent_at = float(now)
        self.sent_count += 1


# ---------------------------------------------------------------------------
# Capture sources
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class MonitorInfo:
    """Monitor rectangle in virtual-screen pixels, as reported by mss."""

    left: int
    top: int
    width: int
    height: int


@runtime_checkable
class CaptureSource(Protocol):
    """Injectable capture backend used by :class:`AdaptiveScreenStream`.

    ``open()`` is called once on the producer thread, ``grab(region)`` for
    every capture, and ``close()`` on the same thread when the producer
    exits.  ``region`` is an absolute ``(left, top, width, height)`` rectangle
    in virtual-screen pixels; ``grab`` returns an RGB (or convertible) Pillow
    image of that region.
    """

    def open(self) -> MonitorInfo:
        ...

    def grab(self, region: tuple[int, int, int, int]) -> Image.Image:
        ...

    def close(self) -> None:
        ...


class MssCapture:
    """Real primary-screen capture via ``mss``.

    The mss session is created and closed on the capture thread (all mss
    calls happen in ``open``/``grab``/``close``, which the stream invokes on
    its producer thread).  ``mss.MSS`` is used instead of the deprecated
    ``mss.mss`` alias; older mss versions without ``MSS`` fall back to
    ``mss.mss``.
    """

    def __init__(self, monitor_index: int = 1) -> None:
        if isinstance(monitor_index, bool) or not isinstance(monitor_index, int) or monitor_index < 1:
            raise ValueError(f"monitor_index must be an int >= 1, got {monitor_index!r}")
        self._monitor_index = monitor_index
        self._sct: Any = None

    def open(self) -> MonitorInfo:
        import mss  # lazy: tests/fakes and CPU-only tooling do not need a display

        factory = getattr(mss, "MSS", None) or getattr(mss, "mss")
        sct = factory()
        try:
            monitors = sct.monitors
            if self._monitor_index >= len(monitors):
                raise RuntimeError(
                    f"mss monitor index {self._monitor_index} not available (found {len(monitors)} monitor entries)"
                )
            monitor = monitors[self._monitor_index]
            info = MonitorInfo(
                left=int(monitor["left"]),
                top=int(monitor["top"]),
                width=int(monitor["width"]),
                height=int(monitor["height"]),
            )
        except BaseException:
            try:
                sct.close()
            except Exception:
                pass
            raise
        if info.width <= 0 or info.height <= 0:
            try:
                sct.close()
            except Exception:
                pass
            raise RuntimeError(f"mss reported an empty monitor rectangle: {info}")
        self._sct = sct
        return info

    def grab(self, region: tuple[int, int, int, int]) -> Image.Image:
        sct = self._sct
        if sct is None:
            raise RuntimeError("MssCapture.open() must be called before grab()")
        left, top, width, height = region
        shot = sct.grab({"left": int(left), "top": int(top), "width": int(width), "height": int(height)})
        # BGRA in memory -> RGB Pillow image; the same fast conversion v1.10 used.
        return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

    def close(self) -> None:
        sct, self._sct = self._sct, None
        if sct is not None:
            try:
                sct.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def encode_jpeg(image: Image.Image, quality: int = 72, optimize: bool = False) -> bytes:
    """Encode a Pillow image as baseline JPEG and return the bytes."""
    if image.mode != "RGB":
        image = image.convert("RGB")
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=int(quality), optimize=bool(optimize))
    return buffer.getvalue()


# ---------------------------------------------------------------------------
# Stream
# ---------------------------------------------------------------------------
class AdaptiveScreenStream:
    """Threaded adaptive screen capture with change-gated JPEG encoding.

    Parameters
    ----------
    config:
        :class:`VisionStreamConfig`; defaults are the v2.0 baseline
        (1024 px wide, quality 72, idle 1 fps / listening 5 fps / acting
        12 fps, change threshold 0.5, min send interval 50 ms, keyframe 2.5 s).
    source:
        Injectable :class:`CaptureSource`.  Defaults to :class:`MssCapture`
        for the primary monitor.  Tests use a fake source; benchmarks may
        wrap one to add instrumentation.
    on_frame:
        Optional callback invoked on a dedicated dispatcher thread for every
        frame accepted by the push channel.  Exceptions are caught, counted
        in ``callback_errors`` and stored in ``last_error``; the dispatcher
        keeps running.  Do not call blocking ``stop()`` from inside it.
    clock, wall_clock, cpu_clock:
        Injectable clocks for tests (monotonic seconds, Unix epoch seconds,
        process CPU seconds).  Defaults are ``time.perf_counter`` (high
        resolution on Windows, unlike the ~15.6 ms ``time.monotonic`` tick,
        which matters for 50 ms send gates), ``time.time`` and
        ``time.process_time``.

    Threads
    -------
    * ``vision-stream-capture``: opens the source, grabs, resizes, computes
      the diff, decides, encodes and publishes.  Owns all source calls.
    * ``vision-stream-callback``: only when ``on_frame`` is given; drains the
      push FIFO and calls ``on_frame`` outside the capture thread.

    Lifecycle: ``start()`` blocks briefly until the capture source is open
    (or raises ``RuntimeError``), raises if already running, and can be called
    again after ``stop()`` (a new session resets counters, sequence and
    sender state; the selected mode is kept).  ``stop()`` is idempotent, wakes
    the producer immediately and joins both threads up to ``timeout``.  The
    class is also a context manager.  ``set_mode()`` and
    ``request_keyframe()`` are safe to call from any thread, including before
    ``start()``.
    """

    def __init__(
        self,
        config: VisionStreamConfig | None = None,
        *,
        source: CaptureSource | None = None,
        on_frame: Callable[[ScreenFrame], Any] | None = None,
        clock: Callable[[], float] = time.perf_counter,
        wall_clock: Callable[[], float] = time.time,
        cpu_clock: Callable[[], float] = time.process_time,
    ) -> None:
        self.config = config if config is not None else VisionStreamConfig()
        if not isinstance(self.config, VisionStreamConfig):
            raise TypeError(f"config must be a VisionStreamConfig, got {type(self.config).__name__}")
        if source is not None and not hasattr(source, "grab"):
            raise TypeError("source must provide open()/grab()/close()")
        if on_frame is not None and not callable(on_frame):
            raise TypeError("on_frame must be callable or None")
        self._source: CaptureSource = source if source is not None else MssCapture(self.config.monitor_index)
        self._on_frame = on_frame
        self._clock = clock
        self._wall_clock = wall_clock
        self._cpu_clock = cpu_clock

        self._lifecycle_lock = threading.Lock()
        self._cond = threading.Condition(threading.RLock())
        self._stop_event = threading.Event()
        self._wakeup = threading.Event()
        self._ready = threading.Event()
        self._thread: threading.Thread | None = None
        self._callback_thread: threading.Thread | None = None
        self._open_error: BaseException | None = None
        self._mode: Route = "idle"

        self._monitor: MonitorInfo | None = None
        self._region: tuple[int, int, int, int] | None = None
        self._sender = FrameSender.from_config(self.config)
        self._reset_session(closed=True)

    # ------------------------------------------------------------- properties
    @property
    def running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def mode(self) -> Route:
        with self._cond:
            return self._mode

    @property
    def monitor(self) -> MonitorInfo | None:
        """Monitor rectangle reported by the source (``None`` before start)."""
        with self._cond:
            return self._monitor

    @property
    def region(self) -> tuple[int, int, int, int] | None:
        """Absolute capture rectangle (monitor or clipped ROI); ``None`` before start."""
        with self._cond:
            return self._region

    # --------------------------------------------------------------- controls
    def set_mode(self, mode: str) -> None:
        """Switch capture rate between ``idle``, ``listening`` and ``acting``.

        Takes effect immediately: a sleeping producer is woken and the next
        capture uses the new rate.  Raises ``ValueError`` for unknown modes.
        """
        if mode not in ROUTES:
            raise ValueError(f"unknown mode {mode!r}; valid: {ROUTES}")
        with self._cond:
            self._mode = mode  # type: ignore[assignment]
            self._wakeup.set()

    def request_keyframe(self) -> None:
        """Ask for the next captured frame to be encoded and delivered at once.

        The request bypasses the change threshold and both timing gates; it is
        remembered until a frame is successfully encoded, so an encode failure
        or a request issued before ``start()`` is not lost.  The producer is
        woken from its pacing wait so the keyframe is captured promptly.
        """
        with self._cond:
            self._force_seq += 1
            self._wakeup.set()

    # -------------------------------------------------------------- lifecycle
    def start(self) -> None:
        """Open the source and start capturing; returns once the source is open.

        Raises ``RuntimeError`` if the stream is already running, if a
        previous callback dispatcher is still stuck, or if the capture source
        fails to open.  The producer thread is a daemon; always ``stop()`` it
        for a deterministic shutdown.
        """
        with self._lifecycle_lock:
            old = self._thread
            if old is not None and old.is_alive():
                raise RuntimeError("AdaptiveScreenStream is already running")
            if old is not None:
                old.join(timeout=1.0)
                self._thread = None
            old_cb = self._callback_thread
            if old_cb is not None:
                old_cb.join(timeout=1.0)
                if old_cb.is_alive():
                    raise RuntimeError("previous on_frame callback is still running; cannot restart the stream")
                self._callback_thread = None

            self._reset_session()
            if self._on_frame is not None:
                callback_thread = threading.Thread(
                    target=self._callback_loop, name="vision-stream-callback", daemon=True
                )
                self._callback_thread = callback_thread
                callback_thread.start()
            capture_thread = threading.Thread(target=self._run, name="vision-stream-capture", daemon=True)
            self._thread = capture_thread
            capture_thread.start()

            ready = self._ready.wait(timeout=_OPEN_TIMEOUT_S)
            if not ready or self._open_error is not None or not capture_thread.is_alive():
                error = self._open_error
                self._stop_event.set()
                self._wakeup.set()
                capture_thread.join(timeout=2.0)
                if self._callback_thread is not None:
                    self._callback_thread.join(timeout=2.0)
                    self._callback_thread = None
                if not capture_thread.is_alive():
                    self._thread = None
                if isinstance(error, ValueError):
                    # Configuration/ROI errors are reported as ValueError; only
                    # genuine capture-backend failures are wrapped in RuntimeError.
                    raise error
                if error is not None:
                    raise RuntimeError(
                        f"failed to open screen capture source: {type(error).__name__}: {error}"
                    ) from error
                if not ready:
                    raise RuntimeError(f"screen capture source did not become ready within {_OPEN_TIMEOUT_S:.0f}s")
                raise RuntimeError("screen capture thread exited during startup")

    def stop(self, timeout: float | None = 2.0) -> bool:
        """Stop capturing and close the source.  Idempotent.

        Returns ``True`` when the producer (and callback dispatcher, if any)
        have finished within ``timeout`` seconds.  On timeout the frames stop
        being produced as soon as the in-flight grab/encode returns; call
        ``stop()`` again to join.  Never call from inside ``on_frame``.
        """
        with self._lifecycle_lock:
            thread = self._thread
            callback_thread = self._callback_thread
            self._stop_event.set()
            self._wakeup.set()
            current = threading.current_thread()
            if thread is not None:
                thread.join(timeout=timeout)
            if callback_thread is not None and callback_thread is not current:
                callback_thread.join(timeout=timeout)
            producer_done = thread is None or not thread.is_alive()
            callback_done = callback_thread is None or not callback_thread.is_alive() or callback_thread is current
            if producer_done:
                with self._cond:
                    if self._thread is thread:
                        self._thread = None
            if callback_done and callback_thread is not None and callback_thread is not current:
                with self._cond:
                    if self._callback_thread is callback_thread:
                        self._callback_thread = None
            return producer_done and callback_done

    def __enter__(self) -> "AdaptiveScreenStream":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.stop()
        return False

    # --------------------------------------------------------------- delivery
    def latest_frame(self) -> ScreenFrame | None:
        """Most recently encoded frame, or ``None`` if none exists yet.

        Always O(1) and never blocks; frames overwrite each other here, which
        is the intended "only the newest frame matters" path for agent loops.
        """
        with self._cond:
            return self._latest

    def next_frame(self, timeout: float | None = None) -> ScreenFrame | None:
        """Pop the oldest queued frame from the push channel.

        The first call attaches the push consumer.  Before that, frames only
        update the latest-frame slot; a consumer that attaches late receives
        the most recent frame immediately (as if it had been waiting in a
        size-1 queue), then every subsequent frame in order.  Returns ``None``
        on timeout or once the stream is stopped and the queue is drained.
        Single-consumer.
        """
        with self._cond:
            if not self._consumer_attached:
                self._consumer_attached = True
                if self._latest is not None:
                    # Hand a late-attaching consumer the newest frame so the
                    # first frame after start() is not lost to a scheduling race.
                    self._queue.append(self._latest)
            deadline = None if timeout is None else self._clock() + max(0.0, float(timeout))
            while True:
                if self._queue:
                    frame = self._queue.popleft()
                    self._frames_delivered += 1
                    return frame
                if self._closed:
                    return None
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - self._clock()
                    if remaining <= 0:
                        return None
                    self._cond.wait(remaining)

    def frames(self) -> Iterator[ScreenFrame]:
        """Yield frames from the push channel until the stream stops.

        Equivalent to calling ``next_frame()`` in a loop; the remaining
        queued frames are drained before the iterator ends.  Single-consumer.
        """
        while True:
            frame = self.next_frame()
            if frame is None:
                return
            yield frame

    def stats(self) -> StreamStats:
        """Return a consistent snapshot of counters, timings and CPU usage."""
        with self._cond:
            now = self._clock()
            if self._started_monotonic is None:
                elapsed = 0.0
            else:
                end = self._ended_monotonic if self._ended_monotonic is not None else now
                elapsed = max(0.0, end - self._started_monotonic)
            if self._cpu_start is None:
                cpu_time = 0.0
            else:
                cpu_now = self._cpu_end if self._cpu_end is not None else self._cpu_clock()
                cpu_time = max(0.0, cpu_now - self._cpu_start)
            timed = self._timed_frames
            encoded = self._frames_encoded
            thread = self._thread
            return StreamStats(
                route=self._mode,
                running=thread is not None and thread.is_alive(),
                elapsed_s=round(elapsed, 4),
                captures=self._captures,
                capture_errors=self._capture_errors,
                encode_errors=self._encode_errors,
                callback_errors=self._callback_errors,
                frames_encoded=encoded,
                frames_delivered=self._frames_delivered,
                frames_dropped=self._frames_dropped,
                keyframes=self._keyframes,
                change_frames=self._change_frames,
                continuous_frames=self._continuous_frames,
                forced_frames=self._forced_frames,
                skipped_unchanged=self._skipped_unchanged,
                skipped_min_interval=self._skipped_min_interval,
                capture_fps=round(self._captures / elapsed, 3) if elapsed > 0 else 0.0,
                fps=round(encoded / elapsed, 3) if elapsed > 0 else 0.0,
                delivered_fps=round(self._frames_delivered / elapsed, 3) if elapsed > 0 else 0.0,
                avg_jpeg_bytes=round(self._total_jpeg_bytes / encoded, 1) if encoded else 0.0,
                max_jpeg_bytes=self._max_jpeg_bytes,
                total_jpeg_bytes=self._total_jpeg_bytes,
                avg_capture_ms=round(self._sum_capture_ms / timed, 3) if timed else 0.0,
                max_capture_ms=round(self._max_capture_ms, 3),
                avg_encode_ms=round(self._sum_encode_ms / encoded, 3) if encoded else 0.0,
                max_encode_ms=round(self._max_encode_ms, 3),
                avg_frame_ms=round(self._sum_frame_ms / timed, 3) if timed else 0.0,
                max_frame_ms=round(self._max_frame_ms, 3),
                cpu_time_s=round(cpu_time, 4),
                cpu_percent=round(cpu_time / elapsed * 100.0, 2) if elapsed > 0 else 0.0,
                queue_depth=len(self._queue),
                latest_sequence=self._latest.sequence if self._latest is not None else 0,
                last_error=self._last_error,
            )

    # ------------------------------------------------------------- internals
    def _reset_session(self, *, closed: bool = False) -> None:
        """Reset all per-session state.  Called from __init__ and start()."""
        with self._cond:
            self._latest: ScreenFrame | None = None
            self._queue: deque[ScreenFrame] = deque()
            self._ref_thumb: np.ndarray | None = None
            self._next_sequence = 0
            self._consumer_attached = self._on_frame is not None
            self._force_seq = 0
            self._sent_force_seq = 0
            self._sender.reset()
            self._monitor = None
            self._region = None

            self._captures = 0
            self._capture_errors = 0
            self._encode_errors = 0
            self._callback_errors = 0
            self._frames_encoded = 0
            self._frames_delivered = 0
            self._frames_dropped = 0
            self._keyframes = 0
            self._change_frames = 0
            self._continuous_frames = 0
            self._forced_frames = 0
            self._skipped_unchanged = 0
            self._skipped_min_interval = 0
            self._total_jpeg_bytes = 0
            self._max_jpeg_bytes = 0
            self._sum_capture_ms = 0.0
            self._max_capture_ms = 0.0
            self._sum_encode_ms = 0.0
            self._max_encode_ms = 0.0
            self._sum_frame_ms = 0.0
            self._max_frame_ms = 0.0
            self._timed_frames = 0
            self._last_error: str | None = None

            self._closed = closed
            self._ended_monotonic: float | None = None
            self._cpu_end: float | None = None
            if closed:
                self._started_monotonic: float | None = None
                self._cpu_start: float | None = None
            else:
                self._started_monotonic = self._clock()
                self._cpu_start = self._cpu_clock()

        self._stop_event.clear()
        self._wakeup.clear()
        self._ready.clear()
        self._open_error = None

    @staticmethod
    def _resolve_region(
        monitor: MonitorInfo, roi: tuple[int, int, int, int] | None
    ) -> tuple[int, int, int, int]:
        """Compute the absolute capture rectangle, clipping ROI to the monitor."""
        if monitor.width <= 0 or monitor.height <= 0:
            raise ValueError(f"monitor has an empty rectangle: {monitor}")
        if roi is None:
            return (monitor.left, monitor.top, monitor.width, monitor.height)
        left, top, width, height = roi
        if left >= monitor.width or top >= monitor.height:
            raise ValueError(
                f"roi {roi} does not overlap the {monitor.width}x{monitor.height} monitor"
            )
        clipped_width = min(width, monitor.width - left)
        clipped_height = min(height, monitor.height - top)
        return (monitor.left + left, monitor.top + top, clipped_width, clipped_height)

    def _prepare(self, image: Image.Image) -> tuple[Image.Image, np.ndarray]:
        """Downscale to target_width (never upscale) and build the luma thumbnail."""
        if image.mode != "RGB":
            image = image.convert("RGB")
        target = self.config.target_width
        if image.width > target:
            height = max(1, round(image.height * target / image.width))
            image = image.resize((target, height), Image.Resampling.BILINEAR)
        thumbnail = image.convert("L").resize(self.config.thumbnail_size, Image.Resampling.BILINEAR)
        return image, np.asarray(thumbnail, dtype=np.float32)

    def _pace(self, iter_start: float, route: Route) -> None:
        """Sleep until the next capture is due; wake early for mode/keyframe/stop."""
        interval = 1.0 / self.config.fps_for(route)
        remaining = interval - (time.perf_counter() - iter_start)
        if remaining > 0:
            self._wakeup.wait(remaining)
        # A wakeup that arrives right after wait() is harmless: the loop reads
        # the current mode / force counter before every capture anyway.
        self._wakeup.clear()

    def _run(self) -> None:
        """Producer thread entry point: open source, capture loop, always close."""
        try:
            try:
                monitor = self._source.open()
                region = self._resolve_region(monitor, self.config.roi)
                with self._cond:
                    # Publish before ready so monitor/region are readable as
                    # soon as start() returns.
                    self._monitor = monitor
                    self._region = region
            except BaseException as exc:  # surfaced to start() through _open_error
                self._open_error = exc
                return
            finally:
                self._ready.set()

            self._capture_loop(region)
        finally:
            try:
                self._source.close()
            except Exception:
                pass
            with self._cond:
                self._ended_monotonic = self._clock()
                self._cpu_end = self._cpu_clock()
                # Frames still in the queue stay readable; next_frame() drains
                # them and then returns None.  Notify waiters (callback, etc.).
                self._closed = True
                self._cond.notify_all()

    def _capture_loop(self, region: tuple[int, int, int, int]) -> None:
        config = self.config
        sender = self._sender
        while not self._stop_event.is_set():
            iter_start = time.perf_counter()
            route: Route = self.mode

            # ---- 1. grab (only this call touches the source) -----------------
            captured_at = self._wall_clock()
            grab_started = time.perf_counter()
            try:
                image = self._source.grab(region)
            except Exception as exc:
                with self._cond:
                    self._capture_errors += 1
                    self._last_error = f"capture: {type(exc).__name__}: {exc}"
                if self._stop_event.wait(max(0.01, config.capture_backoff_s)):
                    break
                continue
            capture_ms = (time.perf_counter() - grab_started) * 1000.0
            if self._stop_event.is_set():
                break

            # ---- 2. downscale + thumbnail + diff vs last encoded frame -------
            try:
                frame_image, thumbnail = self._prepare(image)
                if self._ref_thumb is None:
                    diff = 0.0
                else:
                    diff = float(np.mean(np.abs(thumbnail - self._ref_thumb)))
            except Exception as exc:
                with self._cond:
                    self._captures += 1
                    self._encode_errors += 1
                    self._last_error = f"prepare: {type(exc).__name__}: {exc}"
                self._pace(iter_start, route)
                continue

            # ---- 3. decide whether this capture needs a JPEG -----------------
            now = self._clock()
            with self._cond:
                force_seq = self._force_seq
                force = force_seq > self._sent_force_seq
            decision = sender.decide(
                now,
                diff,
                force=force,
                continuous=route in config.always_send_routes,
            )

            if not decision.send:
                frame_ms = (time.perf_counter() - iter_start) * 1000.0
                with self._cond:
                    self._captures += 1
                    if decision.reason == "min_interval":
                        self._skipped_min_interval += 1
                    else:
                        self._skipped_unchanged += 1
                    self._timed_frames += 1
                    self._sum_capture_ms += capture_ms
                    self._max_capture_ms = max(self._max_capture_ms, capture_ms)
                    self._sum_frame_ms += frame_ms
                    self._max_frame_ms = max(self._max_frame_ms, frame_ms)
                self._pace(iter_start, route)
                continue

            # ---- 4. encode only frames that will be delivered ----------------
            encode_started = time.perf_counter()
            try:
                jpeg = encode_jpeg(frame_image, quality=config.jpeg_quality, optimize=config.jpeg_optimize)
            except Exception as exc:
                frame_ms = (time.perf_counter() - iter_start) * 1000.0
                with self._cond:
                    self._captures += 1
                    self._encode_errors += 1
                    self._last_error = f"encode: {type(exc).__name__}: {exc}"
                    self._timed_frames += 1
                    self._sum_capture_ms += capture_ms
                    self._max_capture_ms = max(self._max_capture_ms, capture_ms)
                    self._sum_frame_ms += frame_ms
                    self._max_frame_ms = max(self._max_frame_ms, frame_ms)
                # Do not mark_sent / advance the reference: the request (force or
                # keyframe age) and the accumulated visual change stay pending.
                self._pace(iter_start, route)
                continue
            encode_done = time.perf_counter()
            encode_ms = (encode_done - encode_started) * 1000.0
            frame_ms = (encode_done - iter_start) * 1000.0

            # ---- 5. publish: latest slot + optional drop-oldest push FIFO -----
            with self._cond:
                self._next_sequence += 1
                frame = ScreenFrame(
                    jpeg=jpeg,
                    width=frame_image.width,
                    height=frame_image.height,
                    captured_at=captured_at,
                    sequence=self._next_sequence,
                    diff=diff,
                    route=route,
                    encode_ms=round(encode_ms, 3),
                    keyframe=decision.keyframe,
                    reason=decision.reason,
                    capture_ms=round(capture_ms, 3),
                )
                # Commit sender/reference state only after a successful encode.
                sender.mark_sent(now)
                self._ref_thumb = thumbnail
                self._latest = frame
                if force_seq > self._sent_force_seq:
                    self._sent_force_seq = force_seq

                self._captures += 1
                self._frames_encoded += 1
                if decision.keyframe:
                    self._keyframes += 1
                if decision.reason == "force":
                    self._forced_frames += 1
                elif decision.reason == "change":
                    self._change_frames += 1
                elif decision.reason == "continuous":
                    self._continuous_frames += 1
                jpeg_size = len(jpeg)
                self._total_jpeg_bytes += jpeg_size
                self._max_jpeg_bytes = max(self._max_jpeg_bytes, jpeg_size)
                self._sum_encode_ms += encode_ms
                self._max_encode_ms = max(self._max_encode_ms, encode_ms)
                self._timed_frames += 1
                self._sum_capture_ms += capture_ms
                self._max_capture_ms = max(self._max_capture_ms, capture_ms)
                self._sum_frame_ms += frame_ms
                self._max_frame_ms = max(self._max_frame_ms, frame_ms)

                if self._consumer_attached:
                    self._queue.append(frame)
                    dropped_now = 0
                    while len(self._queue) > config.queue_size:
                        self._queue.popleft()
                        self._frames_dropped += 1
                        dropped_now += 1
                    if dropped_now or self._queue:
                        self._cond.notify_all()

            self._pace(iter_start, route)

    def _callback_loop(self) -> None:
        callback = self._on_frame
        if callback is None:
            return
        while True:
            frame = self.next_frame()
            if frame is None:
                return
            try:
                callback(frame)
            except Exception as exc:
                with self._cond:
                    self._callback_errors += 1
                    self._last_error = f"callback: {type(exc).__name__}: {exc}"

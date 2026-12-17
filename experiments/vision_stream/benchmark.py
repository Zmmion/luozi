"""Real-primary-screen benchmark for ``vision_stream.AdaptiveScreenStream``.

Measures the actual mss capture -> downscale -> diff -> JPEG pipeline on the
real primary monitor.  Only *statistics* are kept: frame sizes, timings,
counts, CPU time and observation latency.  No screenshot or JPEG is ever
written to disk by this script.

Run from the repository root with the project virtualenv::

    python experiments/vision_stream/benchmark.py

Default cells (all 10-15 s each, real primary screen, no synthetic stimulus):

* ``adaptive``  - default v2 policy: idle 1 fps / listening 5 fps / acting
  12 fps, change-gated sends + 2.5 s keyframe.  On a quiet desktop this
  shows the intended "static screen is not re-encoded" behaviour.
* ``saturated`` - change gate and min interval disabled and every route is
  always-send, at the normal 1/5/12 fps targets.  This is the cost/bytes
  table if every capture had to be encoded.
* ``ceiling``   - acting route at a 30 fps target with every capture encoded:
  the maximum sustained capture+encode rate the machine reaches per width.

All three suites are measured on the real desktop, so byte sizes depend on
what is currently on screen; CPU% comes from ``time.process_time()`` for the
whole benchmark process (capture thread + JPEG + this poll loop) and can be
compared across the rows of one run.  Other processes (DWM, browser, the
agent harness) are not included.  See docs/VISION_STREAM.md for the recorded
run, methodology and caveats.

Results are written to ``experiments/vision_stream/results/benchmark.json``
and a ready-to-paste Markdown table to
``experiments/vision_stream/results/benchmark_tables.md``.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
import time
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from vision_stream import (  # noqa: E402
    ROUTES,
    AdaptiveScreenStream,
    VisionStreamConfig,
)

HERE = Path(__file__).resolve().parent
DEFAULT_WIDTHS = (1024, 1280, 1440)
DEFAULT_MODES = ("idle", "listening", "acting")
SUITES = ("adaptive", "saturated", "ceiling")
POLL_INTERVAL_S = 0.02

SUITE_TITLES = {
    "adaptive": "A. adaptive（默认策略：变化门控 + 2.5 s keyframe；真实主屏近乎静止）",
    "saturated": "B. saturated（关闭变化门控与最小间隔，每帧都编码；目标 fps = 1/5/12）",
    "ceiling": "C. ceiling（acting 路由目标 30 fps，每帧都编码；测采集+编码吞吐上限）",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def percentile(values: list[float], fraction: float) -> float | None:
    """Linear-interpolated percentile; ``fraction`` in [0, 1]."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * fraction
    lower = int(position)
    upper = min(lower + 1, len(ordered) - 1)
    weight = position - lower
    return ordered[lower] + (ordered[upper] - ordered[lower]) * weight


def build_config(suite: str, width: int, quality: int, args: argparse.Namespace) -> VisionStreamConfig:
    if suite == "adaptive":
        return VisionStreamConfig(target_width=width, jpeg_quality=quality)
    if suite == "saturated":
        return VisionStreamConfig(
            target_width=width,
            jpeg_quality=quality,
            change_threshold=0.0,
            min_send_interval_s=0.0,
            keyframe_interval_s=60.0,
            always_send_routes=ROUTES,
        )
    if suite == "ceiling":
        return VisionStreamConfig(
            target_width=width,
            jpeg_quality=quality,
            idle_fps=args.ceiling_fps,
            listening_fps=args.ceiling_fps,
            acting_fps=args.ceiling_fps,
            change_threshold=0.0,
            min_send_interval_s=0.0,
            keyframe_interval_s=60.0,
            always_send_routes=ROUTES,
        )
    raise ValueError(f"unknown suite {suite!r}")


def collect_environment(primary: dict[str, int], args: argparse.Namespace) -> dict[str, Any]:
    import mss
    import numpy
    import PIL

    processor = platform.processor() or ""
    return {
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "platform": platform.platform(),
        "python": platform.python_version(),
        "pillow": PIL.__version__,
        "numpy": numpy.__version__,
        "mss": getattr(mss, "__version__", "unknown"),
        "cpu_count": os.cpu_count(),
        "processor": processor.strip(),
        "primary_monitor": primary,
        "windows_primary_screen": True,
        "screenshots_saved": 0,
        "cpu_measurement": "time.process_time() delta / elapsed * 100, whole benchmark process (not per-thread, excludes DWM/other apps)",
        "observation_latency": "time.time() at poll - frame.captured_at (poll every 20 ms); includes grab + resize + diff + JPEG + queue + poll delay",
        "warmup": "one unrecorded ~1 s acting/always-send run at the first width before the suites",
        "argv": sys.argv,
        "notes": [
            "Real primary screen content; byte sizes depend on what is on screen (this run: mostly a light desktop UI, i.e. optimistic for JPEG size).",
            "adaptive suite on a quiet desktop sends only the first frame + periodic keyframes; capture fps is still measured for every mode.",
            "ceiling uses acting_fps=30; actual fps is limited by mss grab + RGB conversion + bilinear resize + thumbnail + JPEG.",
            "A virtualenv package install (psutil) was not available; CPU% uses the standard library time.process_time().",
        ],
    }


def warm_up(width: int, quality: int) -> None:
    """Unrecorded short always-send acting run to load mss/Pillow code paths."""
    config = VisionStreamConfig(
        target_width=width,
        jpeg_quality=quality,
        change_threshold=0.0,
        min_send_interval_s=0.0,
        keyframe_interval_s=60.0,
        always_send_routes=ROUTES,
    )
    stream = AdaptiveScreenStream(config)
    stream.set_mode("acting")
    try:
        stream.start()
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            stream.latest_frame()
            time.sleep(POLL_INTERVAL_S)
    finally:
        stream.stop(timeout=10.0)


def run_case(
    suite: str,
    width: int,
    mode: str,
    quality: int,
    duration_s: float,
    args: argparse.Namespace,
) -> dict[str, Any]:
    config = build_config(suite, width, quality, args)
    target_fps = config.fps_for(mode)
    stream = AdaptiveScreenStream(config)
    stream.set_mode(mode)

    started = time.monotonic()
    stream.start()
    monitor = stream.monitor
    deadline = started + duration_s
    observed: list[dict[str, Any]] = []
    last_sequence = 0
    polls = 0
    while True:
        now = time.monotonic()
        if now >= deadline:
            break
        polls += 1
        frame = stream.latest_frame()
        if frame is not None and frame.sequence != last_sequence:
            observed_at = time.time()
            observed.append(
                {
                    "sequence": frame.sequence,
                    "observed_latency_ms": round((observed_at - frame.captured_at) * 1000.0, 2),
                    "bytes": frame.size_bytes,
                    "capture_ms": frame.capture_ms,
                    "encode_ms": frame.encode_ms,
                    "diff": round(frame.diff, 4),
                    "reason": frame.reason,
                    "keyframe": frame.keyframe,
                    "route": frame.route,
                }
            )
            last_sequence = frame.sequence
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(POLL_INTERVAL_S, remaining))

    mid = stream.stats()
    stopped_cleanly = stream.stop(timeout=10.0)
    final = stream.stats()
    wall_elapsed = time.monotonic() - started

    latencies = [item["observed_latency_ms"] for item in observed]
    observed_bytes = [item["bytes"] for item in observed]
    gaps = 0
    for previous, current in zip(observed, observed[1:]):
        if current["sequence"] - previous["sequence"] > 1:
            gaps += 1

    return {
        "suite": suite,
        "mode": mode,
        "target_width": width,
        "quality": quality,
        "target_fps": round(target_fps, 3),
        "planned_duration_s": duration_s,
        "wall_elapsed_s": round(wall_elapsed, 3),
        "stopped_cleanly": bool(stopped_cleanly),
        "mid_run_frames_encoded": mid.frames_encoded,
        "stats": final.to_dict(),
        "observed": {
            "polls": polls,
            "frames_observed": len(observed),
            "sequence_gaps": gaps,
            "avg_latency_ms": round(sum(latencies) / len(latencies), 2) if latencies else None,
            "p95_latency_ms": round(percentile(latencies, 0.95), 2) if latencies else None,
            "max_latency_ms": round(max(latencies), 2) if latencies else None,
            "avg_bytes": round(sum(observed_bytes) / len(observed_bytes), 1) if observed_bytes else None,
            "min_bytes": min(observed_bytes) if observed_bytes else None,
            "max_bytes": max(observed_bytes) if observed_bytes else None,
            "first_sequence": observed[0]["sequence"] if observed else None,
            "last_sequence": observed[-1]["sequence"] if observed else None,
        },
        "config": asdict(config),
        "monitor": asdict(monitor) if monitor is not None else None,
    }


# ---------------------------------------------------------------------------
# Markdown rendering (for docs/VISION_STREAM.md)
# ---------------------------------------------------------------------------
def _fmt(value: Any, digits: int = 1, suffix: str = "") -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{digits}f}{suffix}"
    return f"{value}{suffix}"


def _kb(value: float | int | None) -> str:
    if value is None:
        return "—"
    return f"{value / 1024.0:.1f}"


def render_markdown(meta: dict[str, Any], runs: list[dict[str, Any]]) -> str:
    lines: list[str] = []
    monitor = meta.get("primary_monitor", {})
    lines.append(
        f"测量时间：{meta.get('generated_at')}；主屏 {monitor.get('width')}×{monitor.get('height')}；"
        f"Python {meta.get('python')}，Pillow {meta.get('pillow')}，numpy {meta.get('numpy')}，mss {meta.get('mss')}；"
        f"JPEG quality={runs[0]['quality'] if runs else 72}。"
    )
    lines.append("")
    for suite in SUITES:
        suite_runs = [run for run in runs if run["suite"] == suite]
        if not suite_runs:
            continue
        lines.append(f"### {SUITE_TITLES[suite]}")
        lines.append("")
        lines.append(
            "| 模式 | 目标宽 | 目标 fps | 采集 fps | 发送 fps | 编码帧 (关键帧/变化/连续) | 平均 KB | 最大 KB | 采集 ms | 编码 ms | 处理 ms 平均/最大 | 观测延迟 ms 平均/p95/最大 | CPU % | 丢帧 |"
        )
        lines.append("|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---|---|---:|---:|")
        for run in suite_runs:
            stats = run["stats"]
            observed = run["observed"]
            keyframe_count = stats["keyframes"]
            encode_breakdown = f"{stats['frames_encoded']} ({keyframe_count}/{stats['change_frames']}/{stats['continuous_frames']})"
            lines.append(
                "| {mode} | {width} | {target} | {capture} | {emit} | {encoded} | {avg_kb} | {max_kb} | {cap} | {enc} | {avg_frame}/{max_frame} | {obs_avg}/{obs_p95}/{obs_max} | {cpu} | {dropped} |".format(
                    mode=run["mode"],
                    width=run["target_width"],
                    target=_fmt(run["target_fps"], 0),
                    capture=_fmt(stats["capture_fps"], 2),
                    emit=_fmt(stats["fps"], 2),
                    encoded=encode_breakdown,
                    avg_kb=_kb(stats["avg_jpeg_bytes"]),
                    max_kb=_kb(stats["max_jpeg_bytes"]),
                    cap=_fmt(stats["avg_capture_ms"], 1),
                    enc=_fmt(stats["avg_encode_ms"], 1),
                    avg_frame=_fmt(stats["avg_frame_ms"], 1),
                    max_frame=_fmt(stats["max_frame_ms"], 1),
                    obs_avg=_fmt(observed["avg_latency_ms"], 1),
                    obs_p95=_fmt(observed["p95_latency_ms"], 1),
                    obs_max=_fmt(observed["max_latency_ms"], 1),
                    cpu=_fmt(stats["cpu_percent"], 1),
                    dropped=stats["frames_dropped"],
                )
            )
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Real-screen benchmark for luozi.vision_stream")
    parser.add_argument("--suites", default="adaptive,saturated,ceiling", help="comma list of: adaptive,saturated,ceiling")
    parser.add_argument("--widths", default="1024,1280,1440", help="comma list of target widths")
    parser.add_argument("--modes", default="idle,listening,acting", help="comma list of routes for adaptive/saturated")
    parser.add_argument("--duration", type=float, default=12.0, help="seconds per adaptive cell (default 12)")
    parser.add_argument("--saturated-duration", type=float, default=10.0, help="seconds per saturated cell (default 10)")
    parser.add_argument("--ceiling-duration", type=float, default=10.0, help="seconds per ceiling cell (default 10)")
    parser.add_argument("--quality", type=int, default=72, help="JPEG quality (default 72)")
    parser.add_argument("--ceiling-fps", type=float, default=30.0, help="target fps for ceiling suite (default 30)")
    parser.add_argument("--out", default=str(HERE / "results" / "benchmark.json"), help="JSON output path")
    parser.add_argument(
        "--markdown-out", default=str(HERE / "results" / "benchmark_tables.md"), help="Markdown tables output path"
    )
    parser.add_argument("--no-warmup", action="store_true", help="skip the unrecorded 1 s warmup run")
    args = parser.parse_args(argv)

    suites = tuple(item.strip() for item in args.suites.split(",") if item.strip())
    for suite in suites:
        if suite not in SUITES:
            parser.error(f"unknown suite {suite!r}; choose from {SUITES}")
    try:
        widths = tuple(int(item) for item in args.widths.split(",") if item.strip())
    except ValueError:
        parser.error("--widths must be comma-separated integers")
    for width in widths:
        if not 64 <= width <= 7680:
            parser.error(f"width {width} outside [64, 7680]")
    modes = tuple(item.strip() for item in args.modes.split(",") if item.strip())
    for mode in modes:
        if mode not in ROUTES:
            parser.error(f"unknown mode {mode!r}; choose from {ROUTES}")
    if not suites or not widths or not modes:
        parser.error("suites, widths and modes must not be empty")
    for name in ("duration", "saturated_duration", "ceiling_duration"):
        if getattr(args, name) < 10.0:
            parser.error(f"--{name.replace('_', '-')} must be >= 10 s so every cell covers 10-15 s")
    if not 1 <= args.quality <= 100:
        parser.error("--quality must be in [1, 100]")
    args.suite_list = suites
    args.width_list = widths
    args.mode_list = modes
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    # PowerShell redirection on Windows defaults to the console code page;
    # force UTF-8 so redirected logs keep the Chinese table headers intact.
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    import mss

    with mss.MSS() as sct:
        primary = sct.monitors[1]
        primary_info = {
            "left": int(primary["left"]),
            "top": int(primary["top"]),
            "width": int(primary["width"]),
            "height": int(primary["height"]),
        }
    meta = collect_environment(primary_info, args)

    print("=" * 78)
    print("luozi vision_stream benchmark — real primary screen, statistics only (no screenshots saved)")
    print(f"primary monitor: {primary_info['width']}x{primary_info['height']} at ({primary_info['left']},{primary_info['top']})")
    print(f"suites={args.suite_list} widths={args.width_list} modes={args.mode_list} quality={args.quality}")
    print("=" * 78, flush=True)

    if not args.no_warmup:
        print("warmup: ~1 s unrecorded acting/always-send run ...", flush=True)
        warm_up(args.width_list[0], args.quality)

    runs: list[dict[str, Any]] = []
    total = 0
    for suite in args.suite_list:
        for width in args.width_list:
            suite_modes = args.mode_list if suite in ("adaptive", "saturated") else ("acting",)
            for mode in suite_modes:
                duration = {
                    "adaptive": args.duration,
                    "saturated": args.saturated_duration,
                    "ceiling": args.ceiling_duration,
                }[suite]
                total += 1
                print(f"[{total:02d}] suite={suite:<9} width={width:<4} mode={mode:<9} duration={duration:.0f}s ...", flush=True)
                try:
                    row = run_case(suite, width, mode, args.quality, duration, args)
                except Exception as exc:  # keep the run usable if one cell fails
                    print(f"     FAILED: {type(exc).__name__}: {exc}", flush=True)
                    row = {
                        "suite": suite,
                        "mode": mode,
                        "target_width": width,
                        "quality": args.quality,
                        "target_fps": None,
                        "planned_duration_s": duration,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                runs.append(row)
                if "error" in row:
                    continue
                stats = row["stats"]
                observed = row["observed"]
                print(
                    "     capture_fps={cap:.2f} emit_fps={emit:.2f} frames={frames} avg={avg_kb:.1f}KB max={max_kb:.1f}KB "
                    "capture={cap_ms:.1f}ms encode={enc_ms:.1f}ms frame={frame_ms:.1f}ms cpu={cpu:.1f}% dropped={dropped} "
                    "key/change/cont={key}/{change}/{cont} obs_lat_avg={obs:.1f}ms".format(
                        cap=stats["capture_fps"],
                        emit=stats["fps"],
                        frames=stats["frames_encoded"],
                        avg_kb=stats["avg_jpeg_bytes"] / 1024.0,
                        max_kb=stats["max_jpeg_bytes"] / 1024.0,
                        cap_ms=stats["avg_capture_ms"],
                        enc_ms=stats["avg_encode_ms"],
                        frame_ms=stats["avg_frame_ms"],
                        cpu=stats["cpu_percent"],
                        dropped=stats["frames_dropped"],
                        key=stats["keyframes"],
                        change=stats["change_frames"],
                        cont=stats["continuous_frames"],
                        obs=observed["avg_latency_ms"] if observed["avg_latency_ms"] is not None else float("nan"),
                    ),
                    flush=True,
                )
                time.sleep(0.2)

    payload = {"meta": meta, "runs": runs}
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    markdown = render_markdown(meta, [run for run in runs if "error" not in run])
    if args.markdown_out:
        markdown_path = Path(args.markdown_out)
        markdown_path.parent.mkdir(parents=True, exist_ok=True)
        markdown_path.write_text(markdown, encoding="utf-8")
        print(f"\nMarkdown tables -> {markdown_path}")
    print(f"JSON -> {out_path}")
    print("\n" + markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

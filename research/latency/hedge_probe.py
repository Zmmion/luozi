#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Luozi v2.2 P2 hedge 基准：单请求 vs HedgedGrounder(hedge_n=2)（真实在线 API）。

只写研究目录；不修改产品源码。API key 仅从 ``server.load_api_key()`` 读取，
绝不打印、绝不写入结果/日志/报告。

用法（在 luozi 根目录）：
    .\\.venv\\Scripts\\python.exe research/latency/hedge_probe.py --dry-run
    .\\.venv\\Scripts\\python.exe research/latency/hedge_probe.py
    .\\.venv\\Scripts\\python.exe research/latency/hedge_probe.py --render-only

口径摘要
--------
* 模型/分辨率：qwen3-vl-plus@1024；ApiGrounder 默认 API_PROMPT。
* 两个条件：
  - single：1 个独立 ApiGrounder，每次 1 个真实 HTTP 请求；
  - hedge2：HedgedGrounder 包装 2 个互相独立的 ApiGrounder（各自 requests.Session /
    连接池），每次并发 2 个真实 HTTP 请求；第一个 ok=True 立即返回，晚到者丢弃。
* 三个 ApiGrounder 实例均显式关闭 cache / ROI / 内置 warmup（cache_enabled=False,
  roi_enabled=False, warmup_connection=False），keepalive=True，各自独立 Session。
  为排除 TCP/TLS/模型冷启动，每个实例在统计前对样本外目标各做 1 次预调用
  （单独记录、不计入统计，token 单列）。
* 28 个 synth 目标（沿用 api_ab_probe.py 的确定性分层样本），覆盖 6 张图、9 种 kind、
  4 个英文指令与明/暗主题；非随机抽取。
* 逐目标交替顺序：偶数下标先 single 再 hedge2；奇数下标先 hedge2 再 single。
  每次 hedge2 返回后，等该次两路真实请求都结束并记账 token，再进入下一条件；
  drain 等待不计入 latency。
* latency 为调用方墙钟（perf_counter）：single=单次 locate；hedge2=HedgedGrounder.locate
  从派发到拿到第一个成功结果（含线程池/拷贝开销），不含 drain。
* hit：``ok=True`` 且预测点落在 GT bbox_xyxy 内（闭区间）；失败计为 miss。
* token：来自每次真实响应 usage；hedge2 为两路实际调用之和（含败者）。
  公开标价估算：qwen3-vl-plus 输入 1 元/M、输出 10 元/M（仅相对量级）。
* 不重试：ROI 关闭后 ApiGrounder 每次 locate 只发 1 次 HTTP 请求；失败如实计。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import statistics
import sys
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from grounding.api_grounder import ApiGrounder  # noqa: E402
from grounding.hedge import HedgedGrounder  # noqa: E402
from server import load_api_key  # noqa: E402

TZ = timezone(timedelta(hours=8))
DATASET = ROOT / "datasets" / "synth_grounding"
RESULTS_PATH = HERE / "hedge_results.json"
REPORT_PATH = HERE / "hedge_report.md"

MODEL = "qwen3-vl-plus"
MAX_WIDTH = 1024
WARMUP_ID = "dark_web_settings__logout_button"  # 不在样本内，仅用于三个实例的预调用

# 28 个目标：沿用 api_ab_probe.py 的确定性分层样本（非随机）——
# article 5 / console 5 / desktop 5 / settings 5 / login 4 / modal 4；
# 覆盖 6 张图、全部 9 种 kind、4 个英文指令、明/暗主题。
SAMPLE_IDS: list[str] = [
    # light_web_article (5)
    "light_web_article__nav_finance",       # text_link, zh
    "light_web_article__search_button",     # icon_only, zh
    "light_web_article__inline_link",       # text_link, zh
    "light_web_article__hot_workplace",     # text_link, zh
    "light_web_article__action_star",       # icon_label, zh
    # dark_web_console (5)
    "dark_web_console__rail_settings",      # icon_only, en
    "dark_web_console__refresh_button",     # icon_only, en
    "dark_web_console__search_input",       # input, zh
    "dark_web_console__tab_alerts",         # tab, zh
    "dark_web_console__export_button",      # button, en
    # light_desktop_files (5)
    "light_desktop_files__desktop_projects",  # icon_label, zh
    "light_desktop_files__task_browser",    # icon_only, zh
    "light_desktop_files__title_search",    # icon_only, zh
    "light_desktop_files__new_folder_button",  # button, zh
    "light_desktop_files__side_docs",       # text_link, zh
    # dark_web_settings (5)
    "dark_web_settings__back_button",       # icon_only, zh
    "dark_web_settings__nav_general",       # text_link, zh
    "dark_web_settings__display_name_input",  # input, zh
    "dark_web_settings__auto_update_toggle",  # toggle, zh
    "dark_web_settings__language_dropdown",  # dropdown, en
    # light_web_login (4)
    "light_web_login__account_input",       # input, zh
    "light_web_login__password_eye",        # icon_only, zh
    "light_web_login__remember_checkbox",   # checkbox, zh
    "light_web_login__login_button",        # button, zh
    # dark_web_modal (4)
    "dark_web_modal__modal_close",          # icon_only, zh
    "dark_web_modal__plan_details_link",    # text_link, zh
    "dark_web_modal__modal_cancel",         # button, zh
    "dark_web_modal__modal_confirm",        # button, zh
]

# 公开目录标价（与 api_ab_probe.py 同口径；仅作相对量级估算，未计缓存/免费额度）。
PRICING = {
    "source_url": "https://help.aliyun.com/zh/model-studio/model-pricing",
    "retrieved": "2026-12-17",
    "currency": "CNY",
    "models": {
        "qwen3-vl-plus": {
            "input_cny_per_m": 1.0,
            "output_cny_per_m": 10.0,
            "tier": "非思考模式, 0<Token<=32K",
        },
    },
    "note": "公开目录标价（元/百万 Token）；估算未扣免费额度/缓存折扣，也未计 region 差异；仅用于相对成本比较。",
}

_SECRET_KEY = ""  # 运行期由 main() 从 load_api_key() 注入；绝不输出
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]+")
_SK_RE = re.compile(r"\bsk-[A-Za-z0-9._\-]{6,}\b")


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def redact(text: Any, limit: int = 400) -> str | None:
    """脱敏：去掉运行期 key / Bearer token / sk- 样式串；不改变普通错误文本。"""
    if text is None:
        return None
    s = str(text)
    key = _SECRET_KEY
    if key:
        s = s.replace(key, "[redacted]")
    s = _BEARER_RE.sub(r"\1[redacted]", s)
    s = _SK_RE.sub("[redacted]", s)
    if len(s) > limit:
        s = s[:limit] + "…"
    return s


def pct(values: list[float], p: float) -> float | None:
    vals = sorted(float(v) for v in values)
    if not vals:
        return None
    if len(vals) == 1:
        return vals[0]
    k = (len(vals) - 1) * p
    f = int(math.floor(k))
    c = min(f + 1, len(vals) - 1)
    return float(vals[f] + (vals[c] - vals[f]) * (k - f))


def lat_stats(values: list[float]) -> dict[str, Any]:
    vals = [float(v) for v in values if v is not None]
    if not vals:
        return {"count": 0, "mean": None, "p50": None, "p95": None, "min": None, "max": None, "stdev": None}
    return {
        "count": len(vals),
        "mean": round(statistics.fmean(vals), 2),
        "p50": round(pct(vals, 0.50) or 0.0, 2),
        "p95": round(pct(vals, 0.95) or 0.0, 2),
        "min": round(min(vals), 2),
        "max": round(max(vals), 2),
        "stdev": round(statistics.stdev(vals), 2) if len(vals) > 1 else 0.0,
    }


def _ratio(a: float | None, b: float | None, ndigits: int = 3) -> float | None:
    if a is None or b is None or b == 0:
        return None
    return round(float(a) / float(b), ndigits)


def normalize_usage(raw: Any) -> dict[str, int | None] | None:
    if not isinstance(raw, dict):
        return None

    def _int(*keys: str) -> int | None:
        for key in keys:
            value = raw.get(key)
            if value is not None:
                try:
                    return int(value)
                except (TypeError, ValueError):
                    continue
        return None

    pt = _int("prompt_tokens", "input_tokens")
    ct = _int("completion_tokens", "output_tokens")
    tt = _int("total_tokens")
    if pt is None and ct is None and tt is None:
        return None
    if tt is None and pt is not None and ct is not None:
        tt = pt + ct
    return {"prompt_tokens": pt, "completion_tokens": ct, "total_tokens": tt}


def usage_sum(usages: list[Any]) -> dict[str, Any]:
    """把若干次调用的 usage 相加；缺失 usage 的调用只计 calls，不计 token。"""
    out: dict[str, Any] = {
        "calls": len(usages),
        "calls_with_usage": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }
    for usage in usages:
        if not isinstance(usage, dict):
            continue
        out["calls_with_usage"] += 1
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            value = usage.get(key)
            if value is not None:
                out[key] += int(value)
    return out


def est_cost_cny(tokens: dict[str, Any], model: str = MODEL) -> float | None:
    price = PRICING["models"].get(model)
    if not price:
        return None
    return round(
        (
            int(tokens.get("prompt_tokens") or 0) * price["input_cny_per_m"]
            + int(tokens.get("completion_tokens") or 0) * price["output_cny_per_m"]
        )
        / 1e6,
        8,
    )


def gt_box(target: dict[str, Any]) -> tuple[float, float, float, float]:
    box = target.get("bbox_xyxy")
    if box is not None and len(box) == 4:
        return tuple(float(v) for v in box)  # type: ignore[return-value]
    x, y, w, h = target["bbox"]
    return float(x), float(y), float(x) + float(w), float(y) + float(h)


def in_bbox(x: Any, y: Any, box: tuple[float, float, float, float]) -> bool:
    try:
        fx, fy = float(x), float(y)
    except (TypeError, ValueError):
        return False
    x0, y0, x1, y1 = box
    return (x0 - 1e-6) <= fx <= (x1 + 1e-6) and (y0 - 1e-6) <= fy <= (y1 + 1e-6)


def center_error_px(x: Any, y: Any, target: dict[str, Any]) -> float | None:
    try:
        fx, fy = float(x), float(y)
        cx, cy = target.get("center") or (None, None)
        if cx is None or cy is None:
            x0, y0, x1, y1 = gt_box(target)
            cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        return round(math.hypot(fx - float(cx), fy - float(cy)), 2)
    except (TypeError, ValueError):
        return None


def load_gt() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    gt = json.loads((DATASET / "ground_truth.json").read_text(encoding="utf-8"))
    by_id = {t["id"]: t for t in gt["targets"]}
    return gt, by_id


# ---------------------------------------------------------------------------
# 记录型 grounder（只包一层计时/记账，不改变结果与调用语义）
# ---------------------------------------------------------------------------
class RecordingGrounder:
    """把一次真实 ``ApiGrounder.locate`` 的耗时 / 结果 / usage 记进共享列表。"""

    def __init__(self, inner: Any, label: str, records: list[dict], lock: threading.Lock, active: list[int]) -> None:
        self.inner = inner
        self.label = label
        self._records = records
        self._lock = lock
        self._active = active

    @property
    def name(self) -> str:
        return f"{self.label}:{getattr(self.inner, 'name', 'api')}"

    @property
    def backend(self) -> str:
        return self.name

    def warmup(self, *args: Any, **kwargs: Any) -> Any:  # 本实验不调用；保留委托
        return self.inner.warmup(*args, **kwargs)

    def close(self) -> None:
        self.inner.close()

    def locate(
        self,
        screenshot: Any,
        instruction: str,
        *,
        screen_origin: tuple[int, int] = (0, 0),
        screen_size: tuple[int, int] | None = None,
        request_id: str | None = None,
        frame_scale: tuple[float, float] = (1.0, 1.0),
        **extra: Any,
    ) -> Any:
        t0 = time.perf_counter()
        rec: dict[str, Any] = {
            "label": self.label,
            "request_id": request_id,
            "started_at": t0,
            "finished_at": None,
            "latency_ms": None,
            "ok": False,
            "x": None,
            "y": None,
            "backend": "",
            "error": None,
            "usage": None,
            "reported_latency_ms": None,
        }
        with self._lock:
            self._records.append(rec)
            self._active[0] += 1
        try:
            res = self.inner.locate(
                screenshot,
                instruction,
                screen_origin=screen_origin,
                screen_size=screen_size,
                request_id=request_id,
                frame_scale=frame_scale,
                **extra,
            )
            ex = getattr(res, "extra", None) or {}
            rec["ok"] = bool(getattr(res, "ok", False))
            rec["x"] = getattr(res, "x", None)
            rec["y"] = getattr(res, "y", None)
            rec["backend"] = str(getattr(res, "backend", "") or "")
            rec["error"] = redact(getattr(res, "error", None))
            rec["reported_latency_ms"] = round(float(getattr(res, "latency_ms", 0.0) or 0.0), 2)
            usage = ex.get("usage") if isinstance(ex, dict) else None
            rec["usage"] = normalize_usage(usage)
            return res
        except BaseException as exc:  # noqa: BLE001 - 记录后照常抛给调用方（hedge / 主循环会兜底）
            rec["error"] = redact(f"{type(exc).__name__}: {exc}")
            raise
        finally:
            t1 = time.perf_counter()
            rec["finished_at"] = t1
            rec["latency_ms"] = round((t1 - t0) * 1000.0, 2)
            with self._lock:
                self._active[0] = max(0, self._active[0] - 1)


# ---------------------------------------------------------------------------
# 行/汇总构建
# ---------------------------------------------------------------------------
def build_single_row(target: dict[str, Any], res: Any, rec: dict | None, wall_ms: float, err: str | None, box: tuple) -> dict[str, Any]:
    ok = bool(res is not None and getattr(res, "ok", False))
    x = getattr(res, "x", None) if res is not None else None
    y = getattr(res, "y", None) if res is not None else None
    usage = rec.get("usage") if rec else None
    return {
        "ok": ok,
        "hit": bool(ok and in_bbox(x, y, box)),
        "x": x,
        "y": y,
        "center_error_px": center_error_px(x, y, target) if ok else None,
        "latency_ms": round(float(wall_ms), 2),
        "api_latency_ms": rec.get("latency_ms") if rec else None,
        "reported_latency_ms": rec.get("reported_latency_ms") if rec else None,
        "error": err if not ok else None,
        "backend": (rec.get("backend") if rec else "") or "",
        "attempts_recorded": 1 if rec else 0,
        "usage": usage,
        "tokens": usage_sum([usage]) if rec else usage_sum([]),
    }


def build_hedge_row(
    target: dict[str, Any],
    res: Any,
    attempts: list[dict],
    wall_ms: float,
    returned_at: float,
    err: str | None,
    box: tuple,
    labels: tuple[str, str],
) -> dict[str, Any]:
    ok = bool(res is not None and getattr(res, "ok", False))
    ex = dict(getattr(res, "extra", None) or {}) if res is not None else {}
    winner_index = ex.get("hedge_winner_index") if ok else None
    winner_label = labels[winner_index] if isinstance(winner_index, int) and 0 <= winner_index < len(labels) else None
    attempts_sorted = sorted(attempts, key=lambda r: r["label"])
    winner_rec = next((r for r in attempts_sorted if r["label"] == winner_label), None)
    # 全部失败时没有胜者，也不把任何一路称作“败者”（所有路都记在 attempts 里）。
    loser_rec = (
        next((r for r in attempts_sorted if r["label"] != winner_label), None)
        if winner_label is not None
        else None
    )
    attempt_rows = []
    for r in attempts_sorted:
        attempt_rows.append(
            {
                "label": r["label"],
                "ok": bool(r["ok"]),
                "hit": bool(r["ok"] and in_bbox(r["x"], r["y"], box)),
                "x": r["x"],
                "y": r["y"],
                "latency_ms": r["latency_ms"],
                "reported_latency_ms": r["reported_latency_ms"],
                "error": r["error"],
                "usage": r["usage"],
                "is_winner": bool(winner_label is not None and r["label"] == winner_label),
            }
        )
    loser_lag = None
    if loser_rec is not None and loser_rec.get("finished_at") is not None:
        loser_lag = round((float(loser_rec["finished_at"]) - float(returned_at)) * 1000.0, 2)
    winner_api = winner_rec.get("latency_ms") if winner_rec is not None else None
    loser_api = loser_rec.get("latency_ms") if loser_rec is not None else None
    x = getattr(res, "x", None) if res is not None else None
    y = getattr(res, "y", None) if res is not None else None
    return {
        "ok": ok,
        "hit": bool(ok and in_bbox(x, y, box)),
        "x": x,
        "y": y,
        "center_error_px": center_error_px(x, y, target) if ok else None,
        "latency_ms": round(float(wall_ms), 2),
        "hedge_elapsed_ms": ex.get("hedge_elapsed_ms") if ok else None,
        "winner_index": winner_index if ok else None,
        "winner_label": winner_label,
        "loser_label": loser_rec["label"] if loser_rec is not None else None,
        "winner_api_latency_ms": winner_api,
        "loser_api_latency_ms": loser_api,
        "loser_done_after_return_ms": loser_lag,
        "loser_finished": bool(loser_rec is not None and loser_rec.get("finished_at") is not None),
        "loser_ok": bool(loser_rec["ok"]) if loser_rec is not None else None,
        "loser_hit": bool(loser_rec["ok"] and in_bbox(loser_rec["x"], loser_rec["y"], box)) if loser_rec is not None else None,
        "winner_backend": ex.get("hedge_winner_backend") if ok else None,
        "error": err if not ok else None,
        "attempts_recorded": len(attempt_rows),
        "attempts": attempt_rows,
        "tokens": usage_sum([r.get("usage") for r in attempts_sorted]),
    }


def aggregate_tokens(items: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "calls": 0,
        "calls_with_usage": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }
    for item in items:
        tk = item.get("tokens") or {}
        out["calls"] += int(tk.get("calls") or 0)
        out["calls_with_usage"] += int(tk.get("calls_with_usage") or 0)
        for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
            out[key] += int(tk.get(key) or 0)
    return out


def summarize(rows: list[dict[str, Any]], model: str = MODEL) -> dict[str, Any]:
    n = len(rows)
    singles = [r["single"] for r in rows]
    hedges = [r["hedge"] for r in rows]
    s_lat = [r["latency_ms"] for r in singles if r.get("latency_ms") is not None]
    h_lat = [r["latency_ms"] for r in hedges if r.get("latency_ms") is not None]
    s_ok_lat = [r["latency_ms"] for r in singles if r.get("ok") and r.get("latency_ms") is not None]
    h_ok_lat = [r["latency_ms"] for r in hedges if r.get("ok") and r.get("latency_ms") is not None]
    pairs = [
        (float(s["latency_ms"]), float(h["latency_ms"]))
        for s, h in zip(singles, hedges)
        if s.get("latency_ms") is not None and h.get("latency_ms") is not None
    ]
    deltas = [s - h for s, h in pairs]
    ratios = [(s / h) if h > 0 else None for s, h in pairs]
    ratios_valid = [float(v) for v in ratios if v is not None]
    s_stats = lat_stats(s_lat)
    h_stats = lat_stats(h_lat)

    single_ok = sum(1 for r in singles if r.get("ok"))
    hedge_ok = sum(1 for r in hedges if r.get("ok"))
    single_hit = sum(1 for r in singles if r.get("hit"))
    hedge_hit = sum(1 for r in hedges if r.get("hit"))
    both_hit = sum(1 for s, h in zip(singles, hedges) if s.get("hit") and h.get("hit"))
    single_only = sum(1 for s, h in zip(singles, hedges) if s.get("hit") and not h.get("hit"))
    hedge_only = sum(1 for s, h in zip(singles, hedges) if h.get("hit") and not s.get("hit"))
    neither = n - both_hit - single_only - hedge_only

    s_tokens = aggregate_tokens(singles)
    h_tokens = aggregate_tokens(hedges)
    s_tokens["est_cost_cny"] = est_cost_cny(s_tokens, model)
    h_tokens["est_cost_cny"] = est_cost_cny(h_tokens, model)

    winner_counts = Counter()
    loser_ok_count = 0
    loser_hit_count = 0
    loser_lags = []
    loser_apis = []
    winner_apis = []
    gains_if_waited = []
    for r in hedges:
        idx = r.get("winner_index")
        if idx is not None:
            winner_counts[str(idx)] += 1
        if r.get("loser_ok"):
            loser_ok_count += 1
        if r.get("loser_hit"):
            loser_hit_count += 1
        if r.get("loser_done_after_return_ms") is not None:
            loser_lags.append(float(r["loser_done_after_return_ms"]))
        if r.get("loser_api_latency_ms") is not None:
            loser_apis.append(float(r["loser_api_latency_ms"]))
        if r.get("winner_api_latency_ms") is not None:
            winner_apis.append(float(r["winner_api_latency_ms"]))
        if r.get("winner_api_latency_ms") is not None and r.get("loser_api_latency_ms") is not None:
            gains_if_waited.append(float(r["loser_api_latency_ms"]) - float(r["winner_api_latency_ms"]))

    def _mean(values: list[float]) -> float | None:
        return round(statistics.fmean(values), 2) if values else None

    return {
        "n_targets": n,
        "latency_ms": {
            "single": {"all_calls": s_stats, "ok_only": lat_stats(s_ok_lat)},
            "hedge2": {"all_calls": h_stats, "ok_only": lat_stats(h_ok_lat)},
            "paired": {
                "n_pairs": len(pairs),
                "hedge_faster_targets": sum(1 for d in deltas if d > 0),
                "hedge_slower_targets": sum(1 for d in deltas if d < 0),
                "tie_targets": sum(1 for d in deltas if d == 0),
                "mean_delta_ms_single_minus_hedge": _mean(deltas),
                "median_delta_ms_single_minus_hedge": round(statistics.median(deltas), 2) if deltas else None,
                "p50_reduction_ms": round((s_stats["p50"] - h_stats["p50"]), 2) if s_stats["p50"] is not None and h_stats["p50"] is not None else None,
                "p95_reduction_ms": round((s_stats["p95"] - h_stats["p95"]), 2) if s_stats["p95"] is not None and h_stats["p95"] is not None else None,
                "mean_reduction_ms": round((s_stats["mean"] - h_stats["mean"]), 2) if s_stats["mean"] is not None and h_stats["mean"] is not None else None,
                "p50_speedup_ratio_single_over_hedge": _ratio(s_stats["p50"], h_stats["p50"]),
                "mean_speedup_ratio_single_over_hedge": _ratio(s_stats["mean"], h_stats["mean"]),
                "median_single_over_hedge_ratio": round(statistics.median(ratios_valid), 3) if ratios_valid else None,
                "p50_reduction_pct": round((s_stats["p50"] - h_stats["p50"]) / s_stats["p50"] * 100.0, 1) if s_stats["p50"] else None,
                "p95_reduction_pct": round((s_stats["p95"] - h_stats["p95"]) / s_stats["p95"] * 100.0, 1) if s_stats["p95"] else None,
                "mean_reduction_pct": round((s_stats["mean"] - h_stats["mean"]) / s_stats["mean"] * 100.0, 1) if s_stats["mean"] else None,
            },
            "hedge_internals": {
                "winner_api_latency_ms": lat_stats(winner_apis),
                "loser_api_latency_ms": lat_stats(loser_apis),
                "loser_done_after_return_ms": lat_stats(loser_lags),
                "within_target_loser_minus_winner_api_ms": lat_stats(gains_if_waited),
                "winner_index_counts": {str(i): int(winner_counts.get(str(i), 0)) for i in range(2)},
                "loser_ok_count": loser_ok_count,
                "loser_hit_count": loser_hit_count,
                "targets_with_both_attempts_recorded": sum(1 for r in hedges if r.get("attempts_recorded") == 2),
            },
        },
        "outcomes": {
            "n_targets": n,
            "single": {
                "ok": single_ok,
                "failures": n - single_ok,
                "hits": single_hit,
                "hit_rate": round(single_hit / n, 4) if n else None,
                "misses": n - single_hit,
            },
            "hedge2": {
                "ok": hedge_ok,
                "failures": n - hedge_ok,
                "hits": hedge_hit,
                "hit_rate": round(hedge_hit / n, 4) if n else None,
                "misses": n - hedge_hit,
            },
            "comparison": {
                "both_hit": both_hit,
                "single_only_hit": single_only,
                "hedge_only_hit": hedge_only,
                "neither_hit": neither,
                "hit_delta_count": hedge_hit - single_hit,
                "hit_rate_delta": round((hedge_hit - single_hit) / n, 4) if n else None,
            },
        },
        "tokens": {
            "single": s_tokens,
            "hedge2": h_tokens,
            "ratio_hedge_over_single": {
                "total_tokens": _ratio(h_tokens["total_tokens"], s_tokens["total_tokens"]),
                "prompt_tokens": _ratio(h_tokens["prompt_tokens"], s_tokens["prompt_tokens"]),
                "completion_tokens": _ratio(h_tokens["completion_tokens"], s_tokens["completion_tokens"]),
                "est_cost_cny": _ratio(h_tokens["est_cost_cny"], s_tokens["est_cost_cny"]),
                "calls": _ratio(h_tokens["calls"], s_tokens["calls"]),
            },
        },
    }


def build_recommendation(summary: dict[str, Any]) -> dict[str, Any]:
    """根据实测数字给出是否默认启用的建议（阈值见 rationale，便于复核/改写）。"""
    lat = summary["latency_ms"]
    out = summary["outcomes"]
    tok = summary["tokens"]
    s_all = lat["single"]["all_calls"]
    h_all = lat["hedge2"]["all_calls"]
    s_p50, h_p50 = s_all.get("p50"), h_all.get("p50")
    s_p95, h_p95 = s_all.get("p95"), h_all.get("p95")
    s_mean, h_mean = s_all.get("mean"), h_all.get("mean")
    n = out["n_targets"]
    faster = lat["paired"]["hedge_faster_targets"]
    slower = lat["paired"]["hedge_slower_targets"]
    hit_s = out["single"]["hits"]
    hit_h = out["hedge2"]["hits"]
    token_ratio = tok["ratio_hedge_over_single"].get("total_tokens")
    if not n or s_p50 is None or h_p50 is None:
        return {
            "enable_by_default": False,
            "verdict": "insufficient_data",
            "rationale": "没有可用的配对数据，无法判断；保持默认关闭。",
        }
    p50_pct = round((s_p50 - h_p50) / s_p50 * 100.0, 1) if s_p50 else None
    p95_pct = round((s_p95 - h_p95) / s_p95 * 100.0, 1) if s_p95 else None
    mean_pct = round((s_mean - h_mean) / s_mean * 100.0, 1) if s_mean else None
    hit_delta = hit_h - hit_s
    # 判定“并发有实际收益”的门槛：p50 至少降 8% 且 > 30ms，且 hedge 更快的目标数多于更慢的；
    # 同时 hit 不能变差、p95 不能明显变差（>5%）。
    latency_benefit = (s_p50 - h_p50) >= max(30.0, 0.08 * s_p50) and faster > slower
    hit_ok = hit_delta >= 0
    tail_ok = (s_p95 - h_p95) >= -0.05 * s_p95 if s_p95 else True
    # 默认策略：即使观察到延迟收益，也因 ~2x token 成本 / 账号限流风险 / 小样本，
    # 只建议作为 opt-in 实验开关，不建议默认开启（engine 默认不包装）。
    if latency_benefit and hit_ok and tail_ok:
        verdict = "latency_benefit_observed_opt_in"
        enable = False
        rationale = (
            f"本基准观察到并发收益：hedge2 的 p50 比 single 低 {p50_pct}%（{s_p50:.0f}→{h_p50:.0f}ms），"
            f"p95 低 {p95_pct}%（{s_p95:.0f}→{h_p95:.0f}ms），"
            f"{faster}/{n} 个目标更快、{slower}/{n} 个更慢；hit 变化 {hit_delta:+d}。"
            f"但总 token 约为 {token_ratio}x、样本仅 {n} 个且为合成界面，故建议保持默认关闭（LUOZI_HEDGE=0），"
            "作为延迟敏感场景的 opt-in 实验开关（LUOZI_HEDGE=1）；待更大样本/独立时段复核收益稳定后再考虑默认开启。"
        )
    else:
        verdict = "no_clear_benefit" if not latency_benefit else "hit_or_tail_regression"
        enable = False
        rationale = (
            f"未观察到稳定的并发收益：p50 变化 {p50_pct}%（single {s_p50:.0f}→hedge {h_p50:.0f}ms），"
            f"p95 变化 {p95_pct}%（single {s_p95:.0f}→hedge {h_p95:.0f}ms），{faster}/{n} 个目标更快、{slower}/{n} 个更慢，"
            f"hit 变化 {hit_delta:+d}，而总 token 约为 {token_ratio}x。"
            "可能原因：同一账号/服务端排队使并发请求串行化，或网络抖动大于并发收益。"
            "建议不启用（默认关闭，LUOZI_HEDGE 保持 0）；如服务端并发/账号配额变化后可复测，再决定是否作为 opt-in 试验。"
        )
    return {
        "enable_by_default": bool(enable),
        "verdict": verdict,
        "p50_reduction_pct": p50_pct,
        "p95_reduction_pct": p95_pct,
        "mean_reduction_pct": mean_pct,
        "hedge_faster_targets": faster,
        "hedge_slower_targets": slower,
        "hit_delta_count": hit_delta,
        "token_ratio_total": token_ratio,
        "criteria": {
            "latency_benefit": "(single_p50 - hedge_p50) >= max(30ms, 8% of single_p50) 且 faster > slower",
            "hit_ok": "hedge_hits >= single_hits",
            "tail_ok": "(single_p95 - hedge_p95) >= -5% of single_p95",
            "default_policy": "默认关闭（LUOZI_HEDGE=0）。即使观察到 latency 收益，也仅建议 opt-in：控制 ~2x token 成本与账号限流风险；无收益则不启用。",
        },
        "rationale": rationale,
    }


# ---------------------------------------------------------------------------
# 数据加载 / 主流程
# ---------------------------------------------------------------------------
def load_image(cache: dict[str, Image.Image], name: str) -> Image.Image:
    if name not in cache:
        cache[name] = Image.open(DATASET / name).convert("RGB")
    return cache[name]


def make_grounder(args: argparse.Namespace, key: str) -> ApiGrounder:
    return ApiGrounder(
        model=args.model,
        max_width=args.max_width,
        api_key=key,
        timeout=args.timeout,
        cache_enabled=False,
        roi_enabled=False,
        warmup_connection=False,
        keepalive=True,
    )


def _flag_snapshot(g: ApiGrounder) -> dict[str, Any]:
    return {
        "model": g.model,
        "max_width": g.max_width,
        "keepalive": bool(g.keepalive),
        "cache_enabled": bool(g.cache_enabled),
        "roi_enabled": bool(g.roi_enabled),
        "warmup_connection": bool(g.warmup_connection),
        "timeout_s": g.timeout,
    }


def _records_for(records: list[dict], lock: threading.Lock, request_id: str) -> list[dict]:
    with lock:
        return [dict(r) for r in records if r.get("request_id") == request_id]


def _wait_for_hedge_attempts(
    records: list[dict],
    lock: threading.Lock,
    active: list[int],
    tag: str,
    expected: int = 2,
    timeout: float = 30.0,
) -> int:
    """等该 tag 的 expected 路请求都结束；若败者在开始前被取消（active==0）则提前返回。"""
    t0 = time.perf_counter()
    while True:
        with lock:
            done = sum(
                1 for r in records
                if r.get("request_id") == tag and r.get("finished_at") is not None
            )
            running = int(active[0])
        if done >= expected:
            return done
        elapsed = time.perf_counter() - t0
        if running == 0 and elapsed > 0.3:
            return done
        if elapsed >= timeout:
            return done
        time.sleep(0.01)


def _wait_all_idle(records: list[dict], lock: threading.Lock, active: list[int], timeout: float = 20.0) -> bool:
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        with lock:
            running = int(active[0])
        if running == 0:
            return True
        time.sleep(0.05)
    with lock:
        return int(active[0]) == 0


def run_probe(args: argparse.Namespace) -> int:
    global _SECRET_KEY
    gt, by_id = load_gt()
    total_available = len(SAMPLE_IDS)
    limit = max(1, min(int(args.limit), total_available))
    ids = SAMPLE_IDS[:limit]
    missing = [tid for tid in ids if tid not in by_id]
    if missing:
        raise SystemExit(f"dataset missing sample ids: {missing}")
    if WARMUP_ID not in by_id:
        raise SystemExit(f"dataset missing warmup id: {WARMUP_ID}")
    targets = [by_id[tid] for tid in ids]
    coverage = {
        "images": dict(sorted(Counter(t["image"] for t in targets).items())),
        "kinds": dict(sorted(Counter(str(t.get("kind")) for t in targets).items())),
        "languages": dict(sorted(Counter(str(t.get("language")) for t in targets).items())),
    }

    if args.dry_run:
        print(f"dry-run: {len(targets)} targets selected (of {total_available} curated)")
        for t in targets:
            print(f"  {t['id']} | {t.get('kind')} | {t.get('language')}")
        print("coverage:", json.dumps(coverage, ensure_ascii=True))
        return 0

    key = load_api_key()
    if not key:
        raise SystemExit("DASHSCOPE_API_KEY / LUOZI_GROUNDER_API_KEY not available (value not printed)")
    _SECRET_KEY = key
    try:
        return _run_with_key(args, gt, by_id, targets, coverage, key)
    finally:
        _SECRET_KEY = ""


def _run_with_key(
    args: argparse.Namespace,
    gt: dict[str, Any],
    by_id: dict[str, dict[str, Any]],
    targets: list[dict[str, Any]],
    coverage: dict[str, Any],
    key: str,
) -> int:
    out_path = Path(args.out)
    report_path = Path(args.report)
    started_wall = now_iso()
    run_t0 = time.perf_counter()

    single_grounder = make_grounder(args, key)
    hedge_a_grounder = make_grounder(args, key)
    hedge_b_grounder = make_grounder(args, key)
    grounders = {
        "single": single_grounder,
        "hedge_a": hedge_a_grounder,
        "hedge_b": hedge_b_grounder,
    }
    flags = {label: _flag_snapshot(g) for label, g in grounders.items()}
    # 各自独立 Session（requests.Session 实例互不相同）；不在结果里保存对象/凭据。
    sessions = [g._get_session() for g in grounders.values()]  # noqa: SLF001 - 仅研究脚本核验
    sessions_distinct = len({id(s) for s in sessions}) == len(sessions)

    records: list[dict] = []
    lock = threading.Lock()
    active = [0]
    single_rec = RecordingGrounder(single_grounder, "single", records, lock, active)
    rec_a = RecordingGrounder(hedge_a_grounder, "hedge_a", records, lock, active)
    rec_b = RecordingGrounder(hedge_b_grounder, "hedge_b", records, lock, active)
    labels = (rec_a.label, rec_b.label)
    hedged = HedgedGrounder([rec_a, rec_b], hedge_n=2)

    image_cache: dict[str, Image.Image] = {}

    # ---- 预调用（不计入统计、token 单列）：每个实例 1 次，样本外目标 ----
    prewarm_target = by_id[WARMUP_ID]
    warm_img = load_image(image_cache, prewarm_target["image"])
    prewarm_calls: list[dict[str, Any]] = []
    for label, rec in (("single", single_rec), ("hedge_a", rec_a), ("hedge_b", rec_b)):
        tag = f"hedge-probe-prewarm-{label}"
        t0 = time.perf_counter()
        try:
            res = rec.locate(warm_img, prewarm_target["instruction"], request_id=tag)
            err = None if getattr(res, "ok", False) else redact(getattr(res, "error", None))
            ok = bool(getattr(res, "ok", False))
        except Exception as exc:  # noqa: BLE001
            err = redact(f"{type(exc).__name__}: {exc}")
            ok = False
        wall = round((time.perf_counter() - t0) * 1000.0, 2)
        _wait_all_idle(records, lock, active, timeout=10.0)
        recs = _records_for(records, lock, tag)
        usage = recs[0].get("usage") if recs else None
        prewarm_calls.append(
            {
                "label": label,
                "ok": ok,
                "wall_ms": wall,
                "error": err,
                "usage": usage,
                "tokens": usage_sum([usage]) if recs else usage_sum([]),
            }
        )
    prewarm_tokens = aggregate_tokens(prewarm_calls)
    prewarm_tokens["est_cost_cny"] = est_cost_cny(prewarm_tokens, args.model)

    # ---- 元数据（不含 key） ----
    meta: dict[str, Any] = {
        "schema_version": "1.0",
        "experiment": "luozi_v2.2_p2_hedge2_vs_single",
        "product_version": (ROOT / "VERSION").read_text(encoding="utf-8").strip(),
        "started_at": started_wall,
        "host": {"platform": sys.platform, "python": sys.version.split()[0]},
        "source_snapshot": {
            "hedge_py_sha256": sha256_file(ROOT / "grounding" / "hedge.py"),
            "api_grounder_py_sha256": sha256_file(ROOT / "grounding" / "api_grounder.py"),
            "probe_py_sha256": sha256_file(Path(__file__).resolve()),
            "note": "运行进程启动时 import 的代码版本；sha256 于脚本启动时计算。",
        },
        "dataset": {
            "path": "datasets/synth_grounding",
            "image_size": [1024, 640],
            "n_targets_total": len(gt["targets"]),
            "note": "合成基准（Pillow 绘制），非真实桌面截图；本样本为确定性分层选取（非随机）。",
        },
        "selection": {
            "method": "确定性分层选择（非随机，沿用 api_ab_probe.py 的 28 目标样本）：6 张图、9 种 kind、4 个英文指令、明/暗主题；不代表全量 76 个目标的总体无偏估计",
            "ids": [t["id"] for t in targets],
            "actual_n": len(targets),
            "curated_n": len(SAMPLE_IDS),
            "coverage": coverage,
        },
        "protocol": {
            "endpoint": f"{single_grounder.base_url}/chat/completions",
            "api": "grounding.api_grounder.ApiGrounder(model, max_width, api_key=server.load_api_key(), cache_enabled=False, roi_enabled=False, warmup_connection=False, keepalive=True)",
            "model": args.model,
            "max_width": args.max_width,
            "timeout_s": args.timeout,
            "grounder_flags": flags,
            "sessions": {
                "instances": 3,
                "distinct_session_objects": bool(sessions_distinct),
                "note": "single / hedge_a / hedge_b 各自一个 ApiGrounder 实例、各自一个 requests.Session 与独立连接池；无共享 Session。",
            },
            "conditions": {
                "single": "1 个独立 ApiGrounder；每次 1 个真实 HTTP 请求；RecordingGrounder 计时。",
                "hedge2": "HedgedGrounder([hedge_a, hedge_b], hedge_n=2)；每次并发 2 个真实 HTTP 请求，第一个 ok=True 立即返回；晚到败者丢弃；RecordingGrounder 计时。",
            },
            "warmup_protocol": "ApiGrounder 内置连接预热关闭（warmup_connection=False，未调用 .warmup()）；统计前三个实例各自对样本外目标做 1 次真实预调用，用于吸收 TCP/TLS/模型冷启动；预调用不计入目标统计，其 token 单列于 prewarm_tokens。",
            "order": "逐目标交替：偶数下标先 single 后 hedge2；奇数下标先 hedge2 后 single。每次 hedge2 返回后先等该次两路请求都结束并记账 token，再进入下一条件；drain 等待不计入 latency。",
            "latency_ms": "调用方墙钟（perf_counter）：single=RecordingGrounder.locate 外层；hedge2=HedgedGrounder.locate 外层（含线程池派发、等待首个成功、结果拷贝）；均不含 drain 等待。p50/p95 用线性插值分位数。主口径为 all_calls（失败也计入耗时）；另给 ok_only。",
            "hit": "result.ok=True 且预测点 (x,y) 落在 ground_truth.bbox_xyxy 内（闭区间）即 hit；失败（ok=False）计为 miss。center_error_px=预测点到 GT bbox 中心的欧氏距离（仅 ok=True 时有值）。",
            "tokens": "每次真实 HTTP 响应 usage 的 prompt_tokens/completion_tokens/total_tokens；hedge2 为两路实际调用之和（含败者），drain 后记账；失败若带 usage 也计入。calls=实际记录到的底层调用数（若败者在开始前被取消则 <2）。",
            "pricing": "qwen3-vl-plus 公开目录价：输入 1 元/M、输出 10 元/M；仅作相对量级估算（未扣缓存/免费额度）。",
            "retry": "不重试：每次调用最多 1 次 HTTP 请求（ROI 关闭→仅 full 帧；ApiGrounder 无内建重试）；失败如实计入，不剔除、不补跑。",
            "hedge_fields": "hedge_elapsed_ms=包装器自报耗时；winner_api_latency_ms=胜者底层调用耗时；loser_api_latency_ms=败者底层调用耗时；loser_done_after_return_ms=败者完成时刻晚于调用方拿到结果的时间（>0 表示确实未等待败者）。",
            "key_handling": {
                "source": "server.load_api_key()（环境变量或 Windows 用户环境变量）",
                "printed": False,
                "persisted": False,
                "note": "仅存于进程内 ApiGrounder 实例与运行期脱敏替换表；结果/报告/日志不含 key。",
            },
        },
        "pricing": PRICING,
        "prewarm_calls": prewarm_calls,
        "prewarm_tokens": prewarm_tokens,
        "rows": [],
    }

    def _save(stage: str, rows: list[dict[str, Any]], stopped_early: bool, drain_timeouts: list[dict[str, Any]]) -> dict[str, Any]:
        summary = summarize(rows, args.model)
        recommendation = build_recommendation(summary)
        doc = dict(meta)
        doc.update(
            {
                "stage": stage,
                "finished_at": now_iso(),
                "duration_s": round(time.perf_counter() - run_t0, 2),
                "stopped_early": bool(stopped_early),
                "rows": rows,
                "drain_timeouts": list(drain_timeouts),
                "summary": summary,
                "recommendation": recommendation,
                "hedge_snapshot": hedged.snapshot(),
                "artifacts": {
                    "results_json": str(out_path.name),
                    "report_md": str(report_path.name),
                    "probe": "research/latency/hedge_probe.py",
                    "hedge_module": "grounding/hedge.py",
                    "tests": "tests/test_hedge.py",
                },
            }
        )
        return doc

    rows: list[dict[str, Any]] = []
    drain_timeouts: list[dict[str, Any]] = []
    stopped_early = False

    for idx, target in enumerate(targets):
        if time.perf_counter() - run_t0 > args.max_seconds:
            stopped_early = True
            break
        tid = target["id"]
        img = load_image(image_cache, target["image"])
        box = gt_box(target)
        order = ["single", "hedge"] if idx % 2 == 0 else ["hedge", "single"]
        entry: dict[str, Any] = {
            "i": idx,
            "target_id": tid,
            "image": target["image"],
            "kind": target.get("kind"),
            "language": target.get("language"),
            "instruction": target["instruction"],
            "gt_bbox_xyxy": [round(v, 2) for v in box],
            "gt_center": target.get("center"),
            "order": order,
        }
        for kind in order:
            if kind == "single":
                tag = f"hedge-probe-single-{idx:02d}"
                t0 = time.perf_counter()
                res: Any = None
                err: str | None = None
                try:
                    res = single_rec.locate(img, target["instruction"], request_id=tag)
                    err = None if getattr(res, "ok", False) else redact(getattr(res, "error", None))
                except Exception as exc:  # noqa: BLE001
                    err = redact(f"{type(exc).__name__}: {exc}")
                wall = (time.perf_counter() - t0) * 1000.0
                recs = _records_for(records, lock, tag)
                rec = recs[0] if recs else None
                entry["single"] = build_single_row(target, res, rec, wall, err, box)
            else:
                tag = f"hedge-probe-hedge-{idx:02d}"
                t0 = time.perf_counter()
                res = None
                err = None
                try:
                    res = hedged.locate(img, target["instruction"], request_id=tag)
                    err = None if getattr(res, "ok", False) else redact(getattr(res, "error", None))
                except Exception as exc:  # noqa: BLE001
                    err = redact(f"{type(exc).__name__}: {exc}")
                wall = (time.perf_counter() - t0) * 1000.0
                returned_at = time.perf_counter()
                recorded = _wait_for_hedge_attempts(records, lock, active, tag, expected=2, timeout=args.drain_timeout)
                if recorded < 2:
                    drain_timeouts.append({"tag": tag, "recorded": recorded})
                time.sleep(0.05)
                attempts = _records_for(records, lock, tag)
                entry["hedge"] = build_hedge_row(target, res, attempts, wall, returned_at, err, box, labels)
                entry["hedge"]["attempts_recorded_after_drain"] = recorded
        rows.append(entry)
        # 每个目标落盘一次，防止中断丢数据
        doc = _save("partial" if idx + 1 < len(targets) else "complete", rows, stopped_early, drain_timeouts)
        out_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")

    _wait_all_idle(records, lock, active, timeout=20.0)
    stage = "complete" if (not stopped_early and len(rows) == len(targets)) else "partial"
    doc = _save(stage, rows, stopped_early, drain_timeouts)
    out_path.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    report_path.write_text(render_report(doc), encoding="utf-8")

    # 控制台只输出不含凭据的摘要
    summary = doc["summary"]
    print(f"stage={stage} n={summary['n_targets']} duration_s={doc['duration_s']}")
    print("latency single:", json.dumps(summary["latency_ms"]["single"]["all_calls"], ensure_ascii=True))
    print("latency hedge2:", json.dumps(summary["latency_ms"]["hedge2"]["all_calls"], ensure_ascii=True))
    print("paired:", json.dumps(summary["latency_ms"]["paired"], ensure_ascii=True))
    print("outcomes:", json.dumps(summary["outcomes"], ensure_ascii=True))
    print("tokens ratio:", json.dumps(summary["tokens"]["ratio_hedge_over_single"], ensure_ascii=True))
    print("recommendation:", json.dumps({k: v for k, v in doc["recommendation"].items() if k != "criteria"}, ensure_ascii=True))
    print(f"wrote {out_path}")
    print(f"wrote {report_path}")
    return 0


# ---------------------------------------------------------------------------
# Markdown 报告渲染（仅从 JSON 数据生成；--render-only 可重渲染）
# ---------------------------------------------------------------------------
def _fmt(value: Any, ndigits: int = 1) -> str:
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:.{ndigits}f}"
    return str(value)


def _lat_table(summary: dict[str, Any]) -> list[str]:
    lat = summary["latency_ms"]
    lines = [
        "| 指标 | single（单请求） | hedge2（并发 2 路） | 变化（hedge − single） |",
        "|---|---:|---:|---:|",
    ]
    for key, label in (
        ("all_calls", "全部调用 latency"),
        ("ok_only", "仅 ok=True latency"),
    ):
        s = lat["single"][key]
        h = lat["hedge2"][key]
        lines.append(
            f"| {label} · n | {s['count']} | {h['count']} | — |"
        )
        for stat, name in (("mean", "mean"), ("p50", "p50"), ("p95", "p95"), ("min", "min"), ("max", "max")):
            diff = None
            if s.get(stat) is not None and h.get(stat) is not None:
                diff = round(h[stat] - s[stat], 2)
            lines.append(
                f"| {label} · {name} (ms) | {_fmt(s.get(stat))} | {_fmt(h.get(stat))} | {_fmt(diff)} |"
            )
    return lines


def render_report(doc: dict[str, Any]) -> str:
    s = doc.get("summary") or {}
    lat = s.get("latency_ms") or {}
    out = s.get("outcomes") or {}
    tok = s.get("tokens") or {}
    rec = doc.get("recommendation") or {}
    rows = doc.get("rows") or []
    proto = doc.get("protocol") or {}
    lines: list[str] = []
    lines.append("# Luozi v2.2 P2：HedgedGrounder 单请求 vs hedge2 真实 API 基准")
    lines.append("")
    lines.append(f"- 生成时间：{doc.get('finished_at') or doc.get('generated_at')}（Asia/Shanghai）")
    lines.append(f"- 产品版本：`{doc.get('product_version')}`；实验阶段：`{doc.get('stage')}`；耗时：{_fmt(doc.get('duration_s'))} s")
    lines.append(f"- 模型：`{proto.get('model')}` @ max_width={proto.get('max_width')}；目标数：{s.get('n_targets')}；数据集：`{((doc.get('dataset') or {}).get('path'))}`（合成基准）")
    lines.append("- API key 仅由 `server.load_api_key()` 读入内存，未打印、未写入任何产物。")
    lines.append("")

    # ---- 结论 ----
    lines.append("## 1. 结论摘要")
    lines.append("")
    lines.append(f"**建议：{'默认开启' if rec.get('enable_by_default') else '不默认启用'}**（verdict=`{rec.get('verdict')}`）")
    lines.append("")
    lines.append(rec.get("rationale") or "（无）")
    lines.append("")
    if rows:
        lines.append("| 维度 | single | hedge2 | 说明 |")
        lines.append("|---|---:|---:|---|")
        lines.append(f"| hit（命中数 / {s.get('n_targets')}） | {out.get('single', {}).get('hits')} | {out.get('hedge2', {}).get('hits')} | 预测点落入 GT bbox 即命中 |")
        lines.append(f"| ok 成功数 / 失败数 | {out.get('single', {}).get('ok')} / {out.get('single', {}).get('failures')} | {out.get('hedge2', {}).get('ok')} / {out.get('hedge2', {}).get('failures')} | 失败计为 miss |")
        lines.append(f"| latency mean (ms) | {_fmt(lat.get('single', {}).get('all_calls', {}).get('mean'))} | {_fmt(lat.get('hedge2', {}).get('all_calls', {}).get('mean'))} | 调用方墙钟，全部调用 |")
        lines.append(f"| latency p50 (ms) | {_fmt(lat.get('single', {}).get('all_calls', {}).get('p50'))} | {_fmt(lat.get('hedge2', {}).get('all_calls', {}).get('p50'))} | 线性插值分位数 |")
        lines.append(f"| latency p95 (ms) | {_fmt(lat.get('single', {}).get('all_calls', {}).get('p95'))} | {_fmt(lat.get('hedge2', {}).get('all_calls', {}).get('p95'))} | 同上 |")
        r = tok.get("ratio_hedge_over_single") or {}
        st = tok.get("single") or {}
        ht = tok.get("hedge2") or {}
        lines.append(f"| total tokens | {st.get('total_tokens')} | {ht.get('total_tokens')} | hedge/single = {_fmt(r.get('total_tokens'), 2)}x |")
        lines.append(f"| 估算成本 (CNY) | {_fmt(st.get('est_cost_cny'), 4)} | {_fmt(ht.get('est_cost_cny'), 4)} | 标价估算，非账单 |")
        lines.append("")
    if rows:
        paired = lat.get("paired") or {}
        lines.append(
            f"- 配对对比：**{paired.get('hedge_faster_targets')}** 个目标 hedge2 更快、"
            f"**{paired.get('hedge_slower_targets')}** 个更慢、{paired.get('tie_targets')} 个持平（共 {paired.get('n_pairs')} 对）。"
        )
        lines.append(
            f"- 配对 delta（single − hedge，正=hedge 更快）：mean {_fmt(paired.get('mean_delta_ms_single_minus_hedge'))} ms，"
            f"median {_fmt(paired.get('median_delta_ms_single_minus_hedge'))} ms；"
            f"p50 变化 {_fmt(paired.get('p50_reduction_ms'))} ms（{_fmt(paired.get('p50_reduction_pct'))}%），"
            f"p95 变化 {_fmt(paired.get('p95_reduction_ms'))} ms（{_fmt(paired.get('p95_reduction_pct'))}%）。"
        )
        comp = out.get("comparison") or {}
        lines.append(
            f"- 命中差异：both hit {comp.get('both_hit')}；single only {comp.get('single_only_hit')}；"
            f"hedge only {comp.get('hedge_only_hit')}；neither {comp.get('neither_hit')}。"
        )
        lines.append("")

    # ---- 协议 ----
    lines.append("## 2. 口径与协议")
    lines.append("")
    lines.append(f"- **条件**：`single` = 1 个独立 ApiGrounder、每次 1 个真实 HTTP 请求；`hedge2` = `HedgedGrounder([hedge_a, hedge_b], hedge_n=2)`，两个互相独立的 ApiGrounder（各自 `requests.Session`/连接池），每次并发 2 个 HTTP 请求，第一个 `ok=True` 立即返回、晚到败者丢弃。")
    lines.append(f"- **关闭干扰项**：三个实例均 `cache_enabled=False, roi_enabled=False, warmup_connection=False, keepalive=True`（`warmup_connection=False` 表示不调用 ApiGrounder 内置连接预热）；实测 flags：`{json.dumps(proto.get('grounder_flags'), ensure_ascii=False)}`；独立 Session：`{json.dumps(proto.get('sessions'), ensure_ascii=False)}`。")
    lines.append(f"- **预调用**：{proto.get('warmup_protocol')}")
    lines.append(f"- **顺序**：{proto.get('order')}")
    lines.append(f"- **latency**：{proto.get('latency_ms')}")
    lines.append(f"- **hit**：{proto.get('hit')}")
    lines.append(f"- **tokens**：{proto.get('tokens')}")
    lines.append(f"- **定价**：{proto.get('pricing')}")
    lines.append(f"- **重试**：{proto.get('retry')}")
    lines.append(f"- **样本**：{((doc.get('selection') or {}).get('method'))}；实际 {((doc.get('selection') or {}).get('actual_n'))} 个：`{', '.join((doc.get('selection') or {}).get('ids') or [])}`。")
    lines.append(f"- **覆盖**：`{json.dumps((doc.get('selection') or {}).get('coverage'), ensure_ascii=False)}`。")
    lines.append("")

    # ---- 逐目标 ----
    if rows:
        lines.append("## 3. 逐目标结果")
        lines.append("")
        lines.append("| # | 目标 id | single ms / hit / x,y | hedge2 ms / hit / 胜者 / x,y | 胜者底层 ms | 败者底层 ms | 败者晚于返回 ms | single tokens | hedge2 tokens |")
        lines.append("|---:|---|---|---|---:|---:|---:|---:|---:|")
        for r in rows:
            sr = r.get("single") or {}
            hr = r.get("hedge") or {}
            s_xy = f"{_fmt(sr.get('x'), 0)},{_fmt(sr.get('y'), 0)}" if sr.get("ok") else "—"
            h_xy = f"{_fmt(hr.get('x'), 0)},{_fmt(hr.get('y'), 0)}" if hr.get("ok") else "—"
            winner = hr.get("winner_label") or "—"
            s_hit = "✅" if sr.get("hit") else ("❌" if sr.get("ok") else "fail")
            h_hit = "✅" if hr.get("hit") else ("❌" if hr.get("ok") else "fail")
            lines.append(
                f"| {r.get('i')} | `{r.get('target_id')}` | {_fmt(sr.get('latency_ms'))} / {s_hit} / {s_xy} | "
                f"{_fmt(hr.get('latency_ms'))} / {h_hit} / {winner} / {h_xy} | "
                f"{_fmt(hr.get('winner_api_latency_ms'))} | {_fmt(hr.get('loser_api_latency_ms'))} | "
                f"{_fmt(hr.get('loser_done_after_return_ms'))} | "
                f"{(sr.get('tokens') or {}).get('total_tokens')} | {(hr.get('tokens') or {}).get('total_tokens')} |"
            )
        lines.append("")
        lines.append("> `single ms` / `hedge2 ms` 为调用方墙钟（hedge2 不含败者 drain）；`胜者/败者底层 ms` 为两路各自 `ApiGrounder.locate` 的真实耗时；`败者晚于返回 ms` 为败者完成时刻减调用方拿到结果的时刻（>0 表示包装器确实未等待败者）。")
        lines.append("")

    # ---- 延迟汇总 ----
    if rows:
        lines.append("## 4. 延迟分布与配对统计")
        lines.append("")
        lines.extend(_lat_table(s))
        lines.append("")
        paired = lat.get("paired") or {}
        lines.append("| 配对指标 | 值 |")
        lines.append("|---|---:|")
        for key, label, nd in (
            ("n_pairs", "配对数", 0),
            ("hedge_faster_targets", "hedge2 更快目标数", 0),
            ("hedge_slower_targets", "hedge2 更慢目标数", 0),
            ("tie_targets", "持平目标数", 0),
            ("mean_delta_ms_single_minus_hedge", "mean(single − hedge) ms", 2),
            ("median_delta_ms_single_minus_hedge", "median(single − hedge) ms", 2),
            ("mean_reduction_ms", "mean 降低 ms", 2),
            ("p50_reduction_ms", "p50 降低 ms", 2),
            ("p95_reduction_ms", "p95 降低 ms", 2),
            ("mean_reduction_pct", "mean 降低 %", 1),
            ("p50_reduction_pct", "p50 降低 %", 1),
            ("p95_reduction_pct", "p95 降低 %", 1),
            ("mean_speedup_ratio_single_over_hedge", "mean 加速比 single/hedge", 3),
            ("p50_speedup_ratio_single_over_hedge", "p50 加速比 single/hedge", 3),
            ("median_single_over_hedge_ratio", "逐目标 single/hedge 比值中位数", 3),
        ):
            lines.append(f"| {label} | {_fmt(paired.get(key), nd)} |")
        lines.append("")
        internals = lat.get("hedge_internals") or {}
        lines.append("hedge2 内部拆解：")
        lines.append("")
        lines.append("| 内部指标 | 值 |")
        lines.append("|---|---:|")
        lines.append(f"| 胜者底层耗时 mean / p50 / p95 (ms) | {_fmt(internals.get('winner_api_latency_ms', {}).get('mean'))} / {_fmt(internals.get('winner_api_latency_ms', {}).get('p50'))} / {_fmt(internals.get('winner_api_latency_ms', {}).get('p95'))} |")
        lines.append(f"| 败者底层耗时 mean / p50 / p95 (ms) | {_fmt(internals.get('loser_api_latency_ms', {}).get('mean'))} / {_fmt(internals.get('loser_api_latency_ms', {}).get('p50'))} / {_fmt(internals.get('loser_api_latency_ms', {}).get('p95'))} |")
        lines.append(f"| 败者晚于返回 mean / p50 / p95 (ms) | {_fmt(internals.get('loser_done_after_return_ms', {}).get('mean'))} / {_fmt(internals.get('loser_done_after_return_ms', {}).get('p50'))} / {_fmt(internals.get('loser_done_after_return_ms', {}).get('p95'))} |")
        lines.append(f"| 同目标 败者−胜者 底层耗时 mean / p50 (ms) | {_fmt(internals.get('within_target_loser_minus_winner_api_ms', {}).get('mean'))} / {_fmt(internals.get('within_target_loser_minus_winner_api_ms', {}).get('p50'))} |")
        lines.append(f"| 胜者下标计数 | {json.dumps(internals.get('winner_index_counts'), ensure_ascii=False)} |")
        lines.append(f"| 败者 ok / hit 次数 | {internals.get('loser_ok_count')} / {internals.get('loser_hit_count')} |")
        lines.append(f"| 两路调用均记录到的目标数 | {internals.get('targets_with_both_attempts_recorded')} / {s.get('n_targets')} |")
        lines.append("")
        timeouts = doc.get("drain_timeouts") or []
        if timeouts:
            lines.append(f"- ⚠️ drain 超时/未记录到两路的目标：{len(timeouts)} 个（`{json.dumps(timeouts, ensure_ascii=False)}`）。")
            lines.append("")

    # ---- 命中/失败 ----
    if rows:
        lines.append("## 5. 命中、失败与一致性")
        lines.append("")
        lines.append("| 指标 | single | hedge2 |")
        lines.append("|---|---:|---:|")
        lines.append(f"| ok 成功数 | {out.get('single', {}).get('ok')} | {out.get('hedge2', {}).get('ok')} |")
        lines.append(f"| 失败数（HTTP/解析/异常） | {out.get('single', {}).get('failures')} | {out.get('hedge2', {}).get('failures')} |")
        lines.append(f"| hit 数 | {out.get('single', {}).get('hits')} | {out.get('hedge2', {}).get('hits')} |")
        lines.append(f"| hit rate | {_fmt((out.get('single', {}).get('hit_rate') or 0) * 100) if out.get('single', {}).get('hit_rate') is not None else '—'}% | {_fmt((out.get('hedge2', {}).get('hit_rate') or 0) * 100) if out.get('hedge2', {}).get('hit_rate') is not None else '—'}% |")
        lines.append(f"| miss 数 | {out.get('single', {}).get('misses')} | {out.get('hedge2', {}).get('misses')} |")
        lines.append("")
        comp = out.get("comparison") or {}
        lines.append(f"- 一致性：both hit **{comp.get('both_hit')}**；single only **{comp.get('single_only_hit')}**；hedge only **{comp.get('hedge_only_hit')}**；neither **{comp.get('neither_hit')}**。hit 差（hedge − single）= **{comp.get('hit_delta_count'):+d}**。")
        lines.append("- 失败未重试、未剔除；`hedge2` 只要有一路成功且命中 GT 即计 hit（另一路失败不影响）；两路都失败才计为失败/miss。")
        lines.append("")

    # ---- tokens ----
    if rows:
        lines.append("## 6. Token 与成本")
        lines.append("")
        st = tok.get("single") or {}
        ht = tok.get("hedge2") or {}
        r = tok.get("ratio_hedge_over_single") or {}
        lines.append("| 指标 | single | hedge2 | hedge/single |")
        lines.append("|---|---:|---:|---:|")
        for key, label in (
            ("calls", "记录到的底层调用数"),
            ("calls_with_usage", "带 usage 的调用数"),
            ("prompt_tokens", "prompt_tokens"),
            ("completion_tokens", "completion_tokens"),
            ("total_tokens", "total_tokens"),
            ("est_cost_cny", "估算成本 CNY"),
        ):
            ratio_txt = f"{_fmt(r.get(key), 3)}x" if r.get(key) is not None else "—"
            lines.append(f"| {label} | {_fmt(st.get(key), 4) if key == 'est_cost_cny' else st.get(key)} | {_fmt(ht.get(key), 4) if key == 'est_cost_cny' else ht.get(key)} | {ratio_txt} |")
        lines.append("")
        pw = doc.get("prewarm_tokens") or {}
        lines.append(f"- 预调用（3 次，不计入上表）：calls={pw.get('calls')}，total_tokens={pw.get('total_tokens')}，估算成本 {_fmt(pw.get('est_cost_cny'), 5)} CNY。")
        lines.append(f"- 包含预调用的总消耗：total_tokens = {(st.get('total_tokens') or 0) + (ht.get('total_tokens') or 0) + (pw.get('total_tokens') or 0)}。")
        lines.append("- hedge2 的 token 为两路实际调用之和（含败者）；因此并发省的是调用方等待时间，不是 token/费用。")
        lines.append("")

    # ---- 风险 ----
    lines.append("## 7. 风险、限制与未覆盖项")
    lines.append("")
    n_targets = int(s.get("n_targets") or 0)
    one_hit_pct = round(100.0 / n_targets, 1) if n_targets else 0.0
    lines.append(f"- **样本小且非随机**：{n_targets} 个 synth 目标（Pillow 合成界面，非真实桌面）；p95 只基于 {n_targets} 个点，受单次抖动影响大；hit 差 1 个目标即 {one_hit_pct} 个百分点，不能外推为通用 hit 提升。")
    lines.append("- **同一账号/服务端排队**：两路并发共享同一 API key 与配额；若服务端串行排队或限流，p50/p95 可能不降反升（本结果见上表，以实测为准）。")
    lines.append("- **成本近似 2 倍**：每目标发 2 个完整请求（图像+prompt），token/费用与账号并发压力约 2 倍；败者通常也会跑完并计费（本实验为记账等其结束；生产里即使不等也不退费）。")
    lines.append("- **胜者选择只看 ok 不看置信度**：HedgedGrounder 不做置信度/坐标一致性仲裁；胜者可能与 single 结果不同（见逐目标表 hit 差异）。若需要稳定性，应在更高层加置信度门控/复核（本任务不改 vision_policy/engine）。")
    lines.append("- **败者线程不取消**：`ThreadPoolExecutor.shutdown(wait=False, cancel_futures=True)` 只取消尚未开始的任务；已在运行的败者请求会跑完并在后台丢弃结果（Python 线程池线程非 daemon，进程退出会等它们结束；单请求超时仍生效）。")
    lines.append("- **单实例非并发安全假设**：每个 grounder 实例每次 locate 只由一路线程调用；若多线程同时调用同一个 HedgedGrounder，则由底层 ApiGrounder 的 Session 承受并发（本基准按顺序逐目标执行，未压测高并发）。")
    lines.append("- **顺序交替而非随机**：按目标下标交替 single/hedge 顺序，减少时间漂移，但无法完全排除时段性网络抖动/服务端冷热变化。")
    lines.append("- **未接入 engine**：本任务只交付 `grounding/hedge.py` 包装器 + 单测 + 基准；是否/何时在 engine 里包装由 engine 侧决定（env `LUOZI_HEDGE` 为 opt-in 开关，默认关闭）。")
    lines.append("")

    # ---- 建议/启用 ----
    lines.append("## 8. 建议与启用方式")
    lines.append("")
    lines.append(f"- **默认策略**：{'默认开启' if rec.get('enable_by_default') else '默认关闭'}；`LUOZI_HEDGE` 默认 `0`（`is_hedge_enabled()` 返回 False，engine 不自动包装）。")
    lines.append("- **建议**：" + (rec.get("rationale") or ""))
    lines.append(f"- **阈值口径**：{json.dumps(rec.get('criteria'), ensure_ascii=False)}")
    lines.append("- **启用方式（待 engine 集成，本任务未改 engine）**：`LUOZI_HEDGE=1`（可选 `LUOZI_HEDGE_N=2`，`LUOZI_HEDGE_WARMUP_ALL=1`）；构造 N 个**独立** ApiGrounder 实例（各自 Session/连接池，避免共享 Session），再用 `HedgedGrounder(grounders, hedge_n=2)` 包装；`locate` 返回副本的 `extra` 带 `hedged / hedge_n / hedge_winner_index / hedge_elapsed_ms / hedge_winner_latency_ms` 等字段，便于 telemetry 统计胜者与收益。")
    lines.append("- **关闭/回退**：`LUOZI_HEDGE=0` 或 `HedgedGrounder(..., enabled=False)` 或 `hedge_n<=1` 时透明代理，只调用第一个 grounder、不加 hedge 标注；也可直接不包装。")
    lines.append("- **更稳妥的灰度**：仅在 API 模式、延迟敏感且非高频场景开启；观察 `extra.hedged` 调用占比、胜者下标分布与实际 token 账单后再决定是否扩大。")
    lines.append("")

    # ---- 复现 ----
    lines.append("## 9. 复现与产物")
    lines.append("")
    lines.append("```powershell")
    lines.append("cd D:\\APP\\deepseek\\许愿池\\luozi")
    lines.append(".\\.venv\\Scripts\\python.exe -m unittest tests.test_hedge -v   # 20 个离线单测")
    lines.append(".\\.venv\\Scripts\\python.exe research\\latency\\hedge_probe.py --dry-run")
    lines.append(f".\\.venv\\Scripts\\python.exe research\\latency\\hedge_probe.py   # {len(SAMPLE_IDS)} 目标真实 API（约 1.5–3 分钟）")
    lines.append(".\\.venv\\Scripts\\python.exe research\\latency\\hedge_probe.py --render-only   # 仅由 JSON 重渲染本报告")
    lines.append("```")
    lines.append("")
    src = doc.get("source_snapshot") or {}
    lines.append(f"- 结果 JSON：`research/latency/hedge_results.json`（rows={len(rows)}，stage=`{doc.get('stage')}`，duration={_fmt(doc.get('duration_s'))}s）")
    lines.append(f"- 报告：`research/latency/hedge_report.md`；探针：`research/latency/hedge_probe.py`")
    lines.append(f"- 源码指纹：hedge.py sha256=`{src.get('hedge_py_sha256')}`；api_grounder.py sha256=`{src.get('api_grounder_py_sha256')}`；probe sha256=`{src.get('probe_py_sha256')}`")
    lines.append(f"- 占位/空值：`—` 表示无数据；`drain_timeouts`={len(doc.get('drain_timeouts') or [])}，`stopped_early`={doc.get('stopped_early')}。")
    lines.append("")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Luozi P2 hedge2 vs single 真实 API 基准")
    parser.add_argument("--limit", type=int, default=len(SAMPLE_IDS), help=f"目标数（1..{len(SAMPLE_IDS)}，默认全部）")
    parser.add_argument("--model", default=MODEL)
    parser.add_argument("--max-width", type=int, default=MAX_WIDTH)
    parser.add_argument("--timeout", type=float, default=40.0, help="单次 ApiGrounder HTTP 超时（秒）")
    parser.add_argument("--max-seconds", type=float, default=540.0, help="真实调用总预算（秒），超时后停止并保留部分结果")
    parser.add_argument("--drain-timeout", type=float, default=30.0, help="hedge2 返回后等败者记账的最长秒数")
    parser.add_argument("--out", default=str(RESULTS_PATH))
    parser.add_argument("--report", default=str(REPORT_PATH))
    parser.add_argument("--dry-run", action="store_true", help="仅打印样本选择/覆盖，不读 key、不调用 API")
    parser.add_argument("--render-only", action="store_true", help="仅从已有 JSON 重渲染报告，不调用 API")
    args = parser.parse_args(argv)
    if args.render_only:
        doc = json.loads(Path(args.out).read_text(encoding="utf-8"))
        # 仅重渲染：用当前 build_recommendation 规则刷新建议（不改 rows/summary）
        if doc.get("summary"):
            doc["recommendation"] = build_recommendation(doc["summary"])
            Path(args.out).write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        Path(args.report).write_text(render_report(doc), encoding="utf-8")
        print(f"rendered {args.report} from {args.out} (no API calls)")
        return 0
    return run_probe(args)


if __name__ == "__main__":
    raise SystemExit(main())

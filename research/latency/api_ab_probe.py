#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Luozi v2.0.3-dev P0 基准 A：API 快眼 grounder 模型/分辨率 A/B（真实在线 API）。

只读产品代码，不修改产品源码；只写研究目录。API key 仅从 server.load_api_key()
或环境变量读取，绝不打印/写入任何结果/日志。

用法（在 luozi/ 根目录）：
    python research/latency/api_ab_probe.py --pilot-only     # 每条件 1 次 warmup（用于确认模型可用）
    python research/latency/api_ab_probe.py                 # 复用已有 warmup，跑 28 目标 × 5 条件
    python research/latency/api_ab_probe.py --limit 4       # 调试用

口径：
* 模型/分辨率：qwen3-vl-plus@1024/@768/@640，qwen3.8-omni-flash@1024/@768。
* 使用 grounding.api_grounder.ApiGrounder 默认 API_PROMPT（bbox_2d, norm_1000）、
  temperature=0、max_tokens=96、JPEG quality=85；源图 1024x640。
* hit / center_error：沿用 research/grounding/run_grounding_eval.py 口径——
  解析出的点（= 预测 bbox 中心）落在 GT bbox 内即 hit；center_error 为该点到 GT
  bbox 中心的欧氏距离（px）；IoU 为预测 bbox 与 GT bbox 的 IoU。
* 失败调用计为 miss（hit=False, IoU 不参与均值）；latency p50/p95 主口径为成功调用，
  同时给出全部调用口径。usage 来自响应 usage 字段；成本按公开标价估算。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import statistics
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from grounding.api_grounder import API_PROMPT, ApiGrounder  # noqa: E402
from grounding.base import make_request  # noqa: E402
from server import load_api_key  # noqa: E402

TZ = timezone(timedelta(hours=8))
DATASET = ROOT / "datasets" / "synth_grounding"
OUT_DIR = HERE
RESULTS_PATH = OUT_DIR / "api_ab_results.json"
CALLS_LOG = OUT_DIR / "api_ab_calls.jsonl"

# ---------------------------------------------------------------------------
# 条件 / 样本
# ---------------------------------------------------------------------------
CONDITIONS: list[dict[str, Any]] = [
    {"condition": "qwen3-vl-plus@1024", "model": "qwen3-vl-plus", "max_width": 1024, "price": "qwen3-vl-plus"},
    {"condition": "qwen3-vl-plus@768", "model": "qwen3-vl-plus", "max_width": 768, "price": "qwen3-vl-plus"},
    {"condition": "qwen3.8-omni-flash@1024", "model": "qwen3.8-omni-flash", "max_width": 1024, "price": "qwen3.8-omni-flash"},
    {"condition": "qwen3.8-omni-flash@768", "model": "qwen3.8-omni-flash", "max_width": 768, "price": "qwen3.8-omni-flash"},
    {"condition": "qwen3-vl-plus@640", "model": "qwen3-vl-plus", "max_width": 640, "price": "qwen3-vl-plus"},
]
CORE_CONDITIONS = [c["condition"] for c in CONDITIONS[:4]]
ALL_CONDITIONS = [c["condition"] for c in CONDITIONS]

# 28 个目标：按图分层配额（article 5 / console 5 / desktop 5 / settings 5 / login 4 /
# modal 4 = 28），确定性选取（非随机），覆盖：全部 9 种 kind、has_text True/False、
# 无文字图标 8 个、最小控件（34–46px）、宽 text_link 4 个（>=128px）、
# 宽控件/按钮、输入框、toggle/dropdown/checkbox、4 个英文指令（与全量一致）、明/暗主题。
SAMPLE_IDS: list[str] = [
    # light_web_article (5)
    "light_web_article__nav_finance",       # text_link, 56x30, 小文字链接
    "light_web_article__search_button",     # icon_only, 38x38, 无文字小图标
    "light_web_article__inline_link",       # text_link, 138x32, 正文内链接
    "light_web_article__hot_workplace",     # text_link, 208x36, 宽链接
    "light_web_article__action_star",       # icon_label, 100x44, 图标+文字
    # dark_web_console (5)
    "dark_web_console__rail_settings",      # icon_only, 44x44, 英文指令
    "dark_web_console__refresh_button",     # icon_only, 38x38, 英文指令, 小图标
    "dark_web_console__search_input",       # input, 248x38
    "dark_web_console__tab_alerts",         # tab, 74x38
    "dark_web_console__export_button",      # button, 110x38, 英文指令
    # light_desktop_files (5)
    "light_desktop_files__desktop_projects",  # icon_label, 98x96
    "light_desktop_files__task_browser",      # icon_only, 40x40, 任务栏小图标
    "light_desktop_files__title_search",      # icon_only, 34x34, 全样本最小
    "light_desktop_files__new_folder_button", # button, 152x36, 宽按钮
    "light_desktop_files__side_docs",         # text_link, 128x38, 宽链接
    # dark_web_settings (5)
    "dark_web_settings__back_button",       # icon_only, 40x40
    "dark_web_settings__nav_general",       # text_link, 202x42, 宽链接
    "dark_web_settings__display_name_input",  # input, 340x44
    "dark_web_settings__auto_update_toggle",  # toggle, 54x30, 无文字
    "dark_web_settings__language_dropdown",   # dropdown, 340x44, 英文指令
    # light_web_login (4)
    "light_web_login__account_input",       # input, 314x46
    "light_web_login__password_eye",        # icon_only, 40x42, 无文字
    "light_web_login__remember_checkbox",   # checkbox, 92x28
    "light_web_login__login_button",        # button, 362x48, 宽按钮
    # dark_web_modal (4, 该图全部目标)
    "dark_web_modal__modal_close",          # icon_only, 36x36
    "dark_web_modal__plan_details_link",    # text_link, 98x30
    "dark_web_modal__modal_cancel",         # button, 190x46
    "dark_web_modal__modal_confirm",        # button, 190x46
]
WARMUP_ID = "dark_web_settings__logout_button"  # 不在样本内，仅用于每条件 1 次冷启动

# 公开标价（阿里云百炼“模型调用价格”，中国内地/全球同价档，2026-12-17 抓取，仅作相对量级估算）：
#   qwen3-vl-plus（非思考模式，输入<=32K）：输入 1 元/M，输出 10 元/M
#   qwen3.8-omni-flash：输入 0.8 元/M，输出 2.7 元/M
# 未计缓存折扣/免费额度/阶梯价；仅按 prompt_tokens/completion_tokens 估算。
PRICING = {
    "source_url": "https://help.aliyun.com/zh/model-studio/model-pricing",
    "retrieved": "2026-12-17",
    "currency": "CNY",
    "note": "公开目录标价（元/百万 Token）；估算未扣免费额度/缓存折扣，也未计 region 差异；仅用于相对成本比较。",
    "models": {
        "qwen3-vl-plus": {"input_cny_per_m": 1.0, "output_cny_per_m": 10.0, "tier": "非思考模式, 0<Token<=32K"},
        "qwen3.8-omni-flash": {"input_cny_per_m": 0.8, "output_cny_per_m": 2.7, "tier": "中国内地/全球"},
    },
}
MAX_RETRIES_DEFAULT = 5


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    vals = sorted(values)
    if len(vals) == 1:
        return float(vals[0])
    k = (len(vals) - 1) * p
    f = int(math.floor(k))
    c = min(f + 1, len(vals) - 1)
    return float(vals[f] + (vals[c] - vals[f]) * (k - f))


def lat_summary(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0, "mean": None, "min": None, "p50": None, "p95": None, "max": None}
    return {
        "count": len(values),
        "mean": round(statistics.fmean(values), 2),
        "min": round(min(values), 2),
        "p50": round(pct(values, 0.50) or 0.0, 2),
        "p95": round(pct(values, 0.95) or 0.0, 2),
        "max": round(max(values), 2),
    }


def iou_xyxy(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    iw, ih = max(0.0, ix1 - ix0), max(0.0, iy1 - iy0)
    inter = iw * ih
    ua = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    ub = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    denom = ua + ub - inter
    return inter / denom if denom > 0 else 0.0


def normalize_usage(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    pt = raw.get("prompt_tokens", raw.get("input_tokens"))
    ct = raw.get("completion_tokens", raw.get("output_tokens"))
    tt = raw.get("total_tokens")
    try:
        pt_i = int(pt) if pt is not None else None
        ct_i = int(ct) if ct is not None else None
        tt_i = int(tt) if tt is not None else None
    except (TypeError, ValueError):
        pt_i = ct_i = tt_i = None
    return {
        "prompt_tokens": pt_i,
        "completion_tokens": ct_i,
        "total_tokens": tt_i,
        "prompt_tokens_details": raw.get("prompt_tokens_details"),
        "completion_tokens_details": raw.get("completion_tokens_details"),
    }


def est_cost_cny(model: str, usage: dict[str, Any] | None) -> float | None:
    if not usage or usage.get("prompt_tokens") is None or usage.get("completion_tokens") is None:
        return None
    price = PRICING["models"].get(model)
    if not price:
        return None
    return round(
        (usage["prompt_tokens"] * price["input_cny_per_m"] + usage["completion_tokens"] * price["output_cny_per_m"]) / 1e6,
        8,
    )


def is_transient(error: str | None) -> bool:
    if not error:
        return False
    e = error.lower()
    for code in ("api http 429", "api http 500", "api http 502", "api http 503", "api http 504", "api http 520"):
        if code in e:
            return True
    if "api request failed" in e or "api response parse error" in e:
        return True
    if "parse failed" in e or "no coordinates could be parsed" in e:
        return True
    return False


# ---------------------------------------------------------------------------
# 单次调用
# ---------------------------------------------------------------------------
def run_call(grounder: ApiGrounder, cond: dict[str, Any], t: dict[str, Any], image: Image.Image,
             phase: str) -> dict[str, Any]:
    """执行一次 ground() 并返回可落盘记录（不含任何凭据）。"""
    x0, y0, x1, y1 = (float(v) for v in t["bbox_xyxy"])
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    req = make_request(image, t["instruction"], request_id=t["id"])
    res = grounder.ground(req)
    ok = bool(res.ok and res.x is not None and res.y is not None)
    hit = bool(ok and x0 <= float(res.x) <= x1 and y0 <= float(res.y) <= y1)
    iou = iou_xyxy(tuple(float(v) for v in res.bbox), (x0, y0, x1, y1)) if (ok and res.bbox) else None
    center_err = math.hypot(float(res.x) - cx, float(res.y) - cy) if ok else None
    extra = res.extra if isinstance(res.extra, dict) else {}
    usage = normalize_usage(extra.get("usage"))
    return {
        "phase": phase,
        "condition": cond["condition"],
        "model": cond["model"],
        "max_width": cond["max_width"],
        "target_id": t["id"],
        "image": t["image"],
        "image_id": t.get("image_id"),
        "kind": t.get("kind"),
        "has_text": t.get("has_text"),
        "instruction": t["instruction"],
        "gt_bbox_xyxy": [x0, y0, x1, y1],
        "gt_center": [cx, cy],
        "gt_bbox_wh": [x1 - x0, y1 - y0],
        "ok": ok,
        "x": round(float(res.x), 2) if res.x is not None else None,
        "y": round(float(res.y), 2) if res.y is not None else None,
        "bbox": [round(float(v), 2) for v in res.bbox] if res.bbox else None,
        "raw": res.raw,
        "error": res.error,
        "hit": hit,
        "iou": round(iou, 4) if iou is not None else None,
        "iou_ge_0.5": bool(iou is not None and iou >= 0.5),
        "center_error_px": round(center_err, 2) if center_err is not None else None,
        "api_latency_ms": round(float(res.latency_ms), 2),
        "resized_frame": extra.get("resized_frame"),
        "frame_scale": extra.get("frame_scale"),
        "usage": usage,
        "cost_cny_est": est_cost_cny(cond["model"], usage),
        "attempt": 1,
    }


def run_with_retry(grounder: ApiGrounder, cond: dict[str, Any], t: dict[str, Any], image: Image.Image,
                   phase: str, retries_left: list[int], log: list[dict[str, Any]], target_order: int,
                   trial_order: int) -> dict[str, Any]:
    attempts: list[dict[str, Any]] = []
    max_attempts = 2
    for attempt in range(1, max_attempts + 1):
        started = time.perf_counter()
        try:
            row = run_call(grounder, cond, t, image, phase)
        except Exception as exc:  # noqa: BLE001 - 防御性：网络/库异常统一记为失败行
            row = {
                "phase": phase, "condition": cond["condition"], "model": cond["model"],
                "max_width": cond["max_width"], "target_id": t["id"], "image": t["image"],
                "image_id": t.get("image_id"), "kind": t.get("kind"), "has_text": t.get("has_text"),
                "instruction": t["instruction"],
                "gt_bbox_xyxy": [float(v) for v in t["bbox_xyxy"]],
                "gt_center": [(float(t["bbox_xyxy"][0]) + float(t["bbox_xyxy"][2])) / 2.0,
                              (float(t["bbox_xyxy"][1]) + float(t["bbox_xyxy"][3])) / 2.0],
                "gt_bbox_wh": [float(t["bbox_xyxy"][2]) - float(t["bbox_xyxy"][0]),
                               float(t["bbox_xyxy"][3]) - float(t["bbox_xyxy"][1])],
                "ok": False, "x": None, "y": None, "bbox": None, "raw": None,
                "error": f"{type(exc).__name__}: {exc}", "hit": False, "iou": None,
                "iou_ge_0.5": False, "center_error_px": None,
                "api_latency_ms": round((time.perf_counter() - started) * 1000.0, 2),
                "resized_frame": None, "frame_scale": None, "usage": None, "cost_cny_est": None,
            }
        row["attempt"] = attempt
        row["calls"] = []
        attempts.append(row)
        # 审计日志：每次 HTTP 调用一行（绝不写 key / Authorization）
        log_entry = {
            "ts": now_iso(), "phase": phase, "condition": cond["condition"], "target_id": t["id"],
            "attempt": attempt, "ok": row["ok"], "latency_ms": row["api_latency_ms"],
            "error": (row.get("error") or "")[:240],
        }
        log.append(log_entry)
        with CALLS_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(log_entry, ensure_ascii=False) + "\n")
        if row["ok"] or not is_transient(row.get("error")):
            break
        if attempt < max_attempts and retries_left[0] > 0:
            retries_left[0] -= 1
            time.sleep(1.5)
            continue
        break
    final = attempts[-1]
    final["attempts"] = len(attempts)
    final["prior_attempt_errors"] = [a.get("error") for a in attempts[:-1]]
    final["order_in_target"] = trial_order
    final["target_order"] = target_order
    return final


# ---------------------------------------------------------------------------
# 汇总
# ---------------------------------------------------------------------------
def aggregate(rows: list[dict[str, Any]], n_targets: int) -> dict[str, Any]:
    n = len(rows)
    ok_rows = [r for r in rows if r["ok"]]
    hit_rows = [r for r in rows if r["hit"]]
    parsed = [r for r in rows if r["iou"] is not None]
    ious = [r["iou"] for r in parsed]
    iou_ge = [r for r in parsed if r["iou"] >= 0.5]
    center = [r["center_error_px"] for r in ok_rows if r["center_error_px"] is not None]
    lat_ok = [r["api_latency_ms"] for r in ok_rows]
    lat_all = [r["api_latency_ms"] for r in rows]
    usage_rows = [r for r in rows if r.get("usage")]
    pt = [r["usage"]["prompt_tokens"] for r in usage_rows if r["usage"].get("prompt_tokens") is not None]
    ct = [r["usage"]["completion_tokens"] for r in usage_rows if r["usage"].get("completion_tokens") is not None]
    tt = [r["usage"]["total_tokens"] for r in usage_rows if r["usage"].get("total_tokens") is not None]
    img_tok: list[int] = []
    txt_tok: list[int] = []
    cached_tok: list[int] = []
    for r in usage_rows:
        det = (r["usage"] or {}).get("prompt_tokens_details") or {}
        if det.get("image_tokens") is not None:
            img_tok.append(int(det["image_tokens"]))
        if det.get("text_tokens") is not None:
            txt_tok.append(int(det["text_tokens"]))
        if det.get("cached_tokens") is not None:
            cached_tok.append(int(det["cached_tokens"]))
    costs = [r["cost_cny_est"] for r in rows if r.get("cost_cny_est") is not None]

    def by(key: str, pred=lambda r: True) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for val in sorted({r[key] for r in rows if r[key] is not None}, key=str):
            sub = [r for r in rows if r[key] == val and pred(r)]
            if sub:
                out[str(val)] = {
                    "n": len(sub), "hit": sum(r["hit"] for r in sub),
                    "hit_rate": round(sum(r["hit"] for r in sub) / len(sub), 4),
                }
        return out

    errors = Counter((r.get("error") or "")[:160] for r in rows if not r["ok"])
    return {
        "n_calls": n,
        "n_targets": n_targets,
        "ok": len(ok_rows),
        "failures": n - len(ok_rows),
        "retried_rows": sum(1 for r in rows if r.get("attempts", 1) > 1),
        "hit": len(hit_rows),
        "hit_rate": round(len(hit_rows) / n, 4) if n else None,
        "iou": {
            "parsed": len(parsed),
            "mean": round(statistics.fmean(ious), 4) if ious else None,
            "median": round(pct(ious, 0.5) or 0.0, 4) if ious else None,
            "min": round(min(ious), 4) if ious else None,
            "max": round(max(ious), 4) if ious else None,
            "iou_ge_0.5_count": len(iou_ge),
            "iou_ge_0.5_rate_all": round(len(iou_ge) / n, 4) if n else None,
            "iou_ge_0.5_rate_parsed": round(len(iou_ge) / len(parsed), 4) if parsed else None,
        },
        "center_error_px": {
            "count": len(center),
            "mean": round(statistics.fmean(center), 2) if center else None,
            "p50": round(pct(center, 0.50) or 0.0, 2) if center else None,
            "p95": round(pct(center, 0.95) or 0.0, 2) if center else None,
            "max": round(max(center), 2) if center else None,
        },
        "api_latency_ms_ok": lat_summary(lat_ok),
        "api_latency_ms_all": lat_summary(lat_all),
        "usage": {
            "calls_with_usage": len(usage_rows),
            "prompt_tokens_sum": sum(pt) if pt else None,
            "prompt_tokens_mean": round(statistics.fmean(pt), 1) if pt else None,
            "completion_tokens_sum": sum(ct) if ct else None,
            "completion_tokens_mean": round(statistics.fmean(ct), 1) if ct else None,
            "total_tokens_sum": sum(tt) if tt else None,
            "total_tokens_mean": round(statistics.fmean(tt), 1) if tt else None,
            "prompt_tokens_per_ok_call": round(sum(pt) / len(ok_rows), 1) if pt and ok_rows else None,
            "completion_tokens_per_ok_call": round(sum(ct) / len(ok_rows), 1) if ct and ok_rows else None,
            "image_tokens_mean": round(statistics.fmean(img_tok), 1) if img_tok else None,
            "input_text_tokens_mean": round(statistics.fmean(txt_tok), 1) if txt_tok else None,
            "cached_tokens_sum": sum(cached_tok) if cached_tok else None,
        },
        "cost_cny_est": {
            "calls_with_cost": len(costs),
            "sum": round(sum(costs), 6) if costs else None,
            "mean_per_call": round(statistics.fmean(costs), 8) if costs else None,
        },
        "by_kind": by("kind"),
        "by_image": by("image_id"),
        "by_has_text": by("has_text"),
        "errors": dict(errors),
    }


def build_overview(rows: list[dict[str, Any]], conditions: list[str], n_targets: int) -> dict[str, Any]:
    summary = {c: aggregate([r for r in rows if r["condition"] == c], n_targets) for c in conditions}
    # 跨条件配对：每个 target 被哪些条件命中
    by_target: dict[str, dict[str, bool]] = defaultdict(dict)
    for r in rows:
        by_target[r["target_id"]][r["condition"]] = bool(r["hit"])
    only: dict[str, list[str]] = {}
    for c in conditions:
        only[c] = [tid for tid, m in by_target.items() if m.get(c) and not any(m.get(o) for o in conditions if o != c)]
    # 排序：准确率优先（hit_rate 高者先），其次 latency p50 低者先，再次成本低者先
    def sort_key(c: str):
        s = summary[c]
        return (
            -(s["hit_rate"] or 0.0),
            s["api_latency_ms_ok"]["p50"] if s["api_latency_ms_ok"]["p50"] is not None else 1e9,
            s["cost_cny_est"]["mean_per_call"] if s["cost_cny_est"]["mean_per_call"] is not None else 1e9,
        )
    ranking = sorted([c for c in conditions if summary[c]["n_calls"] > 0], key=sort_key)
    return {
        "summary": summary,
        "ranking_accuracy_first": ranking,
        "targets_hit_only_by": {c: v for c, v in only.items() if v},
        "paired_hit_matrix": by_target,
    }


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def load_gt() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    gt = json.loads((DATASET / "ground_truth.json").read_text(encoding="utf-8"))
    by_id = {t["id"]: t for t in gt["targets"]}
    missing = [x for x in SAMPLE_IDS + [WARMUP_ID] if x not in by_id]
    if missing:
        raise SystemExit(f"targets missing from ground truth: {missing}")
    if len(set(SAMPLE_IDS)) != len(SAMPLE_IDS):
        raise SystemExit("duplicate SAMPLE_IDS")
    return gt, by_id


def verify_sample(by_id: dict[str, dict[str, Any]]) -> dict[str, Any]:
    rows = [by_id[i] for i in SAMPLE_IDS]
    kinds = Counter(t["kind"] for t in rows)
    images = Counter(t["image_id"] for t in rows)
    has_text = Counter(bool(t.get("has_text")) for t in rows)
    small = [t["id"] for t in rows if min(float(t["bbox_xyxy"][2]) - float(t["bbox_xyxy"][0]),
                                          float(t["bbox_xyxy"][3]) - float(t["bbox_xyxy"][1])) <= 40]
    wide_links = [t["id"] for t in rows if t["kind"] == "text_link" and
                  (float(t["bbox_xyxy"][2]) - float(t["bbox_xyxy"][0])) >= 128]
    english = [t["id"] for t in rows if str(t.get("language", "")).lower() == "en"]
    return {
        "n": len(rows),
        "images": dict(images),
        "kinds": dict(kinds),
        "has_text": {"true": has_text.get(True, 0), "false": has_text.get(False, 0)},
        "icon_only_ids": [t["id"] for t in rows if t["kind"] == "icon_only"],
        "small_controls_min_dim_le_40px": small,
        "wide_text_links_width_ge_128px": wide_links,
        "english_instruction_ids": english,
        "themes": {img: ("dark" if img.startswith("dark") else "light") for img in sorted(images)},
    }


def make_grounders(conditions: list[str]) -> dict[str, ApiGrounder]:
    key = load_api_key()
    if not key:
        raise SystemExit("DASHSCOPE_API_KEY / LUOZI_GROUNDER_API_KEY not available")
    out: dict[str, ApiGrounder] = {}
    for c in CONDITIONS:
        if c["condition"] not in conditions:
            continue
        try:
            out[c["condition"]] = ApiGrounder(model=c["model"], max_width=c["max_width"], api_key=key)
        except Exception as exc:  # noqa: BLE001
            print(f"[construct-fail] {c['condition']}: {type(exc).__name__}: {exc}", flush=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--pilot-only", action="store_true")
    ap.add_argument("--conditions", default="", help="comma separated subset of conditions")
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--max-retries", type=int, default=MAX_RETRIES_DEFAULT)
    ap.add_argument("--skip-existing", action="store_true", default=True)
    args = ap.parse_args()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    gt, by_id = load_gt()
    sample = verify_sample(by_id)
    wanted = [s.strip() for s in args.conditions.split(",") if s.strip()] or ALL_CONDITIONS
    unknown = [w for w in wanted if w not in ALL_CONDITIONS]
    if unknown:
        raise SystemExit(f"unknown conditions: {unknown}")
    target_ids = SAMPLE_IDS[: args.limit] if args.limit else SAMPLE_IDS
    warm_target = by_id[WARMUP_ID]
    images = {t["image"]: Image.open(DATASET / t["image"]).convert("RGB") for t in [warm_target] + [by_id[i] for i in target_ids]}

    # 读取已有结果（支持 pilot → 全量续跑；也支持中断续跑）
    doc: dict[str, Any] = {}
    if RESULTS_PATH.exists():
        try:
            doc = json.loads(RESULTS_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            doc = {}
    existing_rows: list[dict[str, Any]] = list(doc.get("rows") or [])
    warmup_by_cond: dict[str, dict[str, Any]] = {
        w["condition"]: w for w in (doc.get("warmup_calls") or []) if w.get("condition")
    }
    calls_log: list[dict[str, Any]] = list(doc.get("calls_log") or [])
    retries_left = [int(args.max_retries)]
    # 续跑/重聚合时保留首次运行实际加载的源码哈希作为 provenance，避免把旧数据误标成新代码结果。
    source_sha_before = (
        (doc.get("source_snapshot") or {}).get("api_grounder_sha256_before")
        or sha256_file(ROOT / "grounding" / "api_grounder.py")
    )
    prompt_sha = hashlib.sha256(API_PROMPT.encode("utf-8")).hexdigest()
    started_at = doc.get("started_at") or now_iso()

    def save(stage: str) -> None:
        conditions_done = sorted({r["condition"] for r in existing_rows})
        overview = build_overview(existing_rows, [c["condition"] for c in CONDITIONS], len(SAMPLE_IDS))
        sha_after = sha256_file(ROOT / "grounding" / "api_grounder.py")
        source_changed = sha_after != source_sha_before
        observed_resized: dict[str, list[list[int]]] = {}
        for c in CONDITIONS:
            vals = sorted({tuple(r["resized_frame"]) for r in existing_rows
                           if r["condition"] == c["condition"] and r.get("resized_frame")})
            if vals:
                observed_resized[c["condition"]] = [list(v) for v in vals]
        doc_out = {
            "schema_version": "1.0",
            "experiment": "luozi_p0_api_grounder_ab",
            "product_version": (ROOT / "VERSION").read_text(encoding="utf-8").strip(),
            "stage": stage,
            "started_at": started_at,
            "updated_at": now_iso(),
            "host": {"platform": sys.platform, "python": sys.version.split()[0]},
            "dataset": {
                "path": "datasets/synth_grounding",
                "image_size": [1024, 640],
                "n_targets_total": len(gt["targets"]),
                "note": "合成基准（Pillow 绘制），非真实桌面截图；本样本为确定性分层选取（非随机）。",
            },
            "source_snapshot": {
                "api_grounder_path": "grounding/api_grounder.py",
                "api_grounder_sha256_before": source_sha_before,
                "api_grounder_sha256_after": sha_after,
                "source_changed_during_run": source_changed,
                "effective_code_version": (
                    "sha256=" + source_sha_before + "（进程启动时 import 的版本；本次全部调用均使用该内存版本）"
                ),
                "source_change_note": (
                    "运行期间另一任务（task-9 / api-fasteye）修改了 grounding/api_grounder.py："
                    "旧 sha 6cca21af… 为本实验实际加载并执行的版本；新 sha " + sha_after[:12] + "… 在进程启动后才落盘，"
                    "未参与任何一次调用。新版本的 keep-alive / 预热 / 缓存 / ROI 默认开启；本 A/B 的全部 145 次调用"
                    "均在旧版“整帧上传 + 一次性 requests.post + 无缓存”协议下完成（每行 resized_frame 与模型原始回包可核）。"
                    "因此本结果用于比较 model × max_width，不代表新版本 ROI/keep-alive/缓存后的绝对延迟；"
                    "在新代码上复现旧协议可设 LUOZI_GROUNDER_API_ROI=0 LUOZI_GROUNDER_API_CACHE=0。"
                    if source_changed else "运行期间 grounding/api_grounder.py 未变化；全部调用使用 sha256=" + source_sha_before + "。"
                ),
                "api_prompt_sha256": prompt_sha,
                "prompt_note": "实际使用 API_PROMPT 默认模板；脚本启动时加载的源码即本次实测版本。",
            },
            "protocol": {
                "endpoint": "https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions",
                "api_grounder": "grounding.api_grounder.ApiGrounder(model=..., max_width=..., api_key=load_api_key())",
                "prompt": API_PROMPT,
                "temperature": 0,
                "max_tokens": 96,
                "stream": False,
                "omni_extra_payload": {"enable_thinking": False, "reasoning_effort": "none"},
                "jpeg_quality": 85,
                "source_frame": "1024x640 RGB -> max_width resize (only if width > max_width) -> JPEG -> data URL; parser maps back to 1024x640",
                "order": "每个目标内按条件轮转顺序（target_index % n_conditions）依次调用，减少时间漂移；warmup 单独先跑且不计入统计",
                "warmup_target": WARMUP_ID,
                "warmup_note": "每条件 1 次，不在样本内；用于排除模型冷启动/TLS 首连影响；统计不含 warmup。",
                "effective_transport_flags": {
                    "keepalive": "off（旧代码每次 requests.post 新建连接）",
                    "api_warmup": "off（本实验手动跑 1 次 warmup 调用，非 ApiGrounder.warmup()）",
                    "cache": "off（旧代码无缓存；本实验每行图片+指令互不重复）",
                    "roi": "off（旧代码整帧上传；@768/@640 仅按 max_width 等比缩小整帧）",
                },
                "observed_resized_frames": observed_resized,
                "retry": "仅对 429/5xx/网络异常/解析失败重试 1 次（间隔 1.5s）；全局重试预算见 max_retries；失败计为 miss。",
                "max_retries_budget": args.max_retries,
                "expected_calls": {"eval": len(target_ids) * len(wanted), "warmup": len(wanted)},
            },
            "selection": {
                "method": "确定性分层配额（非随机）：按 6 张图配额 + 覆盖全部 kind / has_text / 小控件 / 宽链接 / 宽控件 / 英文指令 / 明暗主题；按图片与控件类型人工挑选代表性目标。",
                "ids": SAMPLE_IDS,
                "coverage": sample,
                "caveat": "非随机抽样，覆盖率与命中率仅代表该 28 个代表性目标，不能直接外推为全部 76 个目标的无偏估计；合成图也不代表真实桌面。",
            },
            "conditions": [
                {k: c[k] for k in ("condition", "model", "max_width", "price")} | {
                    "resized_upload_size": [min(1024, c["max_width"]), int(round(640 * min(1024, c["max_width"]) / 1024))],
                } for c in CONDITIONS
            ],
            "pricing_assumptions": PRICING,
            "summary": overview["summary"],
            "ranking_accuracy_first": overview["ranking_accuracy_first"],
            "targets_hit_only_by": overview["targets_hit_only_by"],
            "paired_hit_matrix": overview["paired_hit_matrix"],
            "warmup_calls": [warmup_by_cond[c] for c in ALL_CONDITIONS if c in warmup_by_cond],
            "rows": existing_rows,
            "calls_log": calls_log,
            "call_counts": {
                "total_ground_calls_logged": len(calls_log),
                "by_phase": dict(Counter(e.get("phase") for e in calls_log)),
                "by_condition": dict(Counter(e.get("condition") for e in calls_log)),
            },
            "finished_at": doc.get("finished_at") if stage == "complete" else None,
        }
        tmp = RESULTS_PATH.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(doc_out, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(RESULTS_PATH)

    grounders = make_grounders(wanted)
    print(f"[init] api_grounder_sha256={source_sha_before} conditions={list(grounders)} sample={len(target_ids)}", flush=True)

    # 1) warmup / pilot：每条件 1 次，结果单独保存且不计入统计
    for ci, cond_name in enumerate([c["condition"] for c in CONDITIONS if c["condition"] in grounders]):
        if cond_name in warmup_by_cond:
            w = warmup_by_cond[cond_name]
            print(f"[warmup-cached] {cond_name} ok={w['ok']} lat={w['api_latency_ms']}ms err={w.get('error')}", flush=True)
            continue
        cond = next(c for c in CONDITIONS if c["condition"] == cond_name)
        g = grounders[cond_name]
        w = run_with_retry(g, cond, warm_target, images[warm_target["image"]], "warmup", retries_left, calls_log,
                           target_order=-1, trial_order=ci)
        warmup_by_cond[cond_name] = w
        print(f"[warmup] {cond_name} ok={w['ok']} hit={w['hit']} lat={w['api_latency_ms']}ms "
              f"usage={json.dumps(w.get('usage'), ensure_ascii=False)} err={(w.get('error') or '')[:180]} "
              f"raw={(w.get('raw') or '')[:100]!r}", flush=True)
        save("pilot")
    save("pilot")

    if args.pilot_only:
        print(f"[pilot-only] wrote {RESULTS_PATH}; total calls logged={len(calls_log)}", flush=True)
        return 0

    # 2) 主评测：按目标轮转条件；支持续跑跳过已完成 (target, condition)
    done_keys = {(r["target_id"], r["condition"]) for r in existing_rows}
    eval_conds = [c["condition"] for c in CONDITIONS if c["condition"] in grounders]
    for ti, tid in enumerate(target_ids):
        t = by_id[tid]
        image = images[t["image"]]
        order = eval_conds[ti % len(eval_conds):] + eval_conds[: ti % len(eval_conds)]
        for oi, cond_name in enumerate(order):
            if (tid, cond_name) in done_keys:
                continue
            cond = next(c for c in CONDITIONS if c["condition"] == cond_name)
            g = grounders[cond_name]
            row = run_with_retry(g, cond, t, image, "eval", retries_left, calls_log,
                                 target_order=ti, trial_order=oi)
            existing_rows.append(row)
            done_keys.add((tid, cond_name))
            raw_short = (row.get("raw") or row.get("error") or "").replace("\n", " ")[:80]
            print(f"[{len(existing_rows):3d}/{len(target_ids) * len(eval_conds)}] {row['condition']:27s} {tid:38s} "
                  f"ok={str(row['ok']):5s} hit={str(row['hit']):5s} iou={row['iou']} "
                  f"cerr={row['center_error_px']} lat={row['api_latency_ms']:.0f}ms "
                  f"tok={row['usage']['total_tokens'] if row.get('usage') else None} raw={raw_short!r}", flush=True)
            save("running")

    doc["finished_at"] = now_iso()
    save("complete")
    print("[done]", json.dumps({c: {"n": s["n_calls"], "hit_rate": s["hit_rate"],
                                     "iou_mean": s["iou"]["mean"],
                                     "lat_p50": s["api_latency_ms_ok"]["p50"],
                                     "lat_p95": s["api_latency_ms_ok"]["p95"],
                                     "tokens_mean": s["usage"]["total_tokens_mean"]}
                                 for c, s in doc["summary"].items()}, ensure_ascii=False, indent=1), flush=True)
    print(f"wrote {RESULTS_PATH}; total calls logged={len(calls_log)}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

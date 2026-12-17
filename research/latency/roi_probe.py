#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Luozi v2.0.3-dev P0/P1 追加：最终版 ApiGrounder 的 ROI on/off 实测（qwen3-vl-plus@1024）。

背景：API A/B（api_ab_probe.py）跑在旧版 api_grounder.py（sha 6cca21af…，整帧/无缓存/无预热）。
本脚本在最终版（sha f7273be1…，ROI/缓存/keepalive 已落盘）上，仅保留 qwen3-vl-plus@1024，
对比 ROI 开/关；用显式构造参数固定传输层：keepalive=True、warmup_connection=True、
cache_enabled=False，唯一变量为 roi_enabled=True/False。每条件先调用一次 warmup()（token-less
GET /models）再评测，模拟引擎启动预热；cache 关闭保证同一 (image,instruction) 不会被缓存命中。
条件顺序按目标交替（偶数 ROI_ON 先、奇数 ROI_OFF 先）以平衡时间漂移。

用法（在 luozi/ 根目录）：
    python research/latency/roi_probe.py            # 28 目标 × 2 条件 = 56 次 chat 调用
    python research/latency/roi_probe.py --limit 4  # 调试
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from grounding.api_grounder import API_PROMPT, ApiGrounder, derive_roi, roi_box_px  # noqa: E402
from grounding.base import make_request  # noqa: E402
from server import load_api_key  # noqa: E402

import api_ab_probe as ab  # noqa: E402

TZ = timezone(timedelta(hours=8))
OUT_PATH = HERE / "roi_results.json"
RAW_LOG = HERE / "roi_calls.jsonl"
DATASET = ROOT / "datasets" / "synth_grounding"
EXPECTED_SHA = "f7273be11f1a8e8a3c3e4ccb7fb117228c701361c2a68161d2ed59c7f13a0c42"
CONDITIONS: list[dict[str, Any]] = [
    {"condition": "roi_on", "roi_enabled": True},
    {"condition": "roi_off", "roi_enabled": False},
]
MAX_RETRIES = 4


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def sha256_file(p: Path) -> str:
    return ab.sha256_file(p)


def offline_roi_coverage(by_id: dict[str, dict[str, Any]], ids: list[str]) -> dict[str, Any]:
    """纯离线：derive_roi 在 28 个指令上的裁剪覆盖率、GT 是否被裁出、面积占比。"""
    n = len(ids)
    requested = 0
    center_in = 0
    bbox_overlap = 0
    area_fracs: list[float] = []
    rows: list[dict[str, Any]] = []
    for tid in ids:
        t = by_id[tid]
        spec = derive_roi(t["instruction"])
        rec: dict[str, Any] = {"target_id": tid, "roi_requested": spec is not None}
        if spec is not None:
            requested += 1
            x0, y0, x1, y1 = roi_box_px(spec.rect, 1024, 640)
            w, h = x1 - x0, y1 - y0
            frac = (w * h) / (1024.0 * 640.0)
            area_fracs.append(frac)
            gx0, gy0, gx1, gy1 = (float(v) for v in t["bbox_xyxy"])
            cx, cy = (gx0 + gx1) / 2.0, (gy0 + gy1) / 2.0
            cin = x0 <= cx <= x1 and y0 <= cy <= y1
            ov = max(0.0, min(x1, gx1) - max(x0, gx0)) > 0 and max(0.0, min(y1, gy1) - max(y0, gy0)) > 0
            center_in += int(cin)
            bbox_overlap += int(ov)
            rec.update({"hits": list(spec.hits), "box_px": [x0, y0, x1, y1], "upload_wh": [w, h],
                        "area_frac": round(frac, 4), "gt_center_in_roi": cin, "gt_bbox_overlaps_roi": ov})
        rows.append(rec)
    return {
        "n_targets": n,
        "roi_requested": requested,
        "roi_requested_rate": round(requested / n, 4) if n else None,
        "gt_center_inside_roi": center_in,
        "gt_bbox_overlaps_roi": bbox_overlap,
        "gt_fully_cropped_out": requested - bbox_overlap,
        "mean_area_fraction_of_frame_on_requested": round(statistics.fmean(area_fracs), 4) if area_fracs else None,
        "mean_area_fraction_of_frame_all": round(sum(area_fracs) / n, 4) if n else None,
        "rows": rows,
    }


def offline_roi_coverage_all(gt: dict[str, Any]) -> dict[str, Any]:
    ids = [t["id"] for t in gt["targets"]]
    by_id = {t["id"]: t for t in gt["targets"]}
    return offline_roi_coverage(by_id, ids)


def run_call(g: ApiGrounder, cond: dict[str, Any], t: dict[str, Any], image: Image.Image) -> dict[str, Any]:
    x0, y0, x1, y1 = (float(v) for v in t["bbox_xyxy"])
    cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
    res = g.ground(make_request(image, t["instruction"], request_id=t["id"]))
    extra = res.extra if isinstance(res.extra, dict) else {}
    ok = bool(res.ok and res.x is not None and res.y is not None)
    hit = bool(ok and x0 <= float(res.x) <= x1 and y0 <= float(res.y) <= y1)
    iou = ab.iou_xyxy(tuple(float(v) for v in res.bbox), (x0, y0, x1, y1)) if (ok and res.bbox) else None
    cerr = __import__("math").hypot(float(res.x) - cx, float(res.y) - cy) if ok else None
    usage = ab.normalize_usage(extra.get("usage"))
    roi = extra.get("roi") or {}
    atts = extra.get("attempts") or []
    return {
        "condition": cond["condition"],
        "roi_enabled": cond["roi_enabled"],
        "model": g.model,
        "max_width": g.max_width,
        "target_id": t["id"], "image": t["image"], "image_id": t.get("image_id"),
        "kind": t.get("kind"), "has_text": t.get("has_text"), "instruction": t["instruction"],
        "gt_bbox_xyxy": [x0, y0, x1, y1], "gt_center": [cx, cy], "gt_bbox_wh": [x1 - x0, y1 - y0],
        "ok": ok, "x": round(float(res.x), 2) if res.x is not None else None,
        "y": round(float(res.y), 2) if res.y is not None else None,
        "bbox": [round(float(v), 2) for v in res.bbox] if res.bbox else None,
        "raw": res.raw, "error": res.error,
        "hit": hit, "iou": round(iou, 4) if iou is not None else None,
        "iou_ge_0.5": bool(iou is not None and iou >= 0.5),
        "center_error_px": round(cerr, 2) if cerr is not None else None,
        "api_latency_ms": round(float(res.latency_ms), 2),
        "usage": usage, "cost_cny_est": ab.est_cost_cny(g.model, usage),
        "frame_scale": extra.get("frame_scale"),
        "resized_frame": extra.get("resized_frame"),
        "upload_frame": extra.get("upload_frame"),
        "cached": bool(extra.get("cached")),
        "roi": {
            "enabled": bool(roi.get("enabled")),
            "requested": bool(roi.get("requested")),
            "applied": bool(roi.get("applied")),
            "fallback_full": bool(roi.get("fallback_full")),
            "fallback_reason": roi.get("fallback_reason"),
            "hits": roi.get("hits"),
            "box_px": roi.get("box_px"),
            "upload_frame": roi.get("upload_frame"),
        },
        "roi_attempts": atts,
        "api_attempts": len(atts),
        "http_post_calls": len(atts),
    }


def summarize(rows: list[dict[str, Any]], n_targets: int) -> dict[str, Any]:
    agg = ab.aggregate(rows, n_targets)
    ok = [r for r in rows if r["ok"]]
    agg["roi"] = {
        "calls": len(rows),
        "roi_requested": sum(1 for r in rows if r["roi"]["requested"]),
        "roi_applied": sum(1 for r in rows if r["roi"]["applied"]),
        "roi_fallback_full": sum(1 for r in rows if r["roi"]["fallback_full"]),
        "roi_fallback_reasons": dict(Counter((r["roi"].get("fallback_reason") or "")[:120]
                                             for r in rows if r["roi"]["fallback_full"])),
        "cache_hits": sum(1 for r in rows if r.get("cached")),
        "http_post_calls": sum(int(r.get("http_post_calls") or 0) for r in rows),
        "upload_frame_mean_wh": (
            [round(statistics.fmean(r["upload_frame"][0] for r in ok), 1),
             round(statistics.fmean(r["upload_frame"][1] for r in ok), 1)] if ok and all(r.get("upload_frame") for r in ok) else None),
    }
    return agg


def save(stage: str, rows: list[dict[str, Any]], warmups: list[dict[str, Any]], started_at: str,
         calls_log: list[dict[str, Any]], by_id: dict[str, dict[str, Any]], sample_ids: list[str],
         gt: dict[str, Any], args: argparse.Namespace, finished: bool) -> None:
    sha_now = sha256_file(ROOT / "grounding" / "api_grounder.py")
    summary = {c["condition"]: summarize([r for r in rows if r["condition"] == c["condition"]], len(sample_ids))
               for c in CONDITIONS}
    # 配对对比
    paired: dict[str, Any] = {}
    by_target: dict[str, dict[str, dict[str, Any]]] = {}
    for r in rows:
        by_target.setdefault(r["target_id"], {})[r["condition"]] = r
    if all("roi_on" in m and "roi_off" in m for m in by_target.values()) and by_target:
        both = [m for m in by_target.values() if "roi_on" in m and "roi_off" in m]
        paired = {
            "n_paired": len(both),
            "roi_on_only_hit": [m["roi_on"]["target_id"] for m in both if m["roi_on"]["hit"] and not m["roi_off"]["hit"]],
            "roi_off_only_hit": [m["roi_off"]["target_id"] for m in both if m["roi_off"]["hit"] and not m["roi_on"]["hit"]],
            "iou_improved": sum(1 for m in both if (m["roi_on"]["iou"] or 0) > (m["roi_off"]["iou"] or 0)),
            "iou_worsened": sum(1 for m in both if (m["roi_on"]["iou"] or 0) < (m["roi_off"]["iou"] or 0)),
            "tokens_lower_on": sum(1 for m in both if (m["roi_on"]["usage"] or {}).get("prompt_tokens", 1e9) <
                                   (m["roi_off"]["usage"] or {}).get("prompt_tokens", -1)),
            "latency_lower_on": sum(1 for m in both if m["roi_on"]["api_latency_ms"] < m["roi_off"]["api_latency_ms"]),
            "mean_latency_delta_ms_on_minus_off": round(statistics.fmean(
                m["roi_on"]["api_latency_ms"] - m["roi_off"]["api_latency_ms"] for m in both), 2),
            "mean_prompt_tokens_delta_on_minus_off": round(statistics.fmean(
                (m["roi_on"]["usage"] or {}).get("prompt_tokens", 0) - (m["roi_off"]["usage"] or {}).get("prompt_tokens", 0)
                for m in both), 1),
            "targets": {tid: {"roi_on": {k: by_target[tid]["roi_on"][k] for k in ("hit", "iou", "center_error_px", "api_latency_ms", "usage")},
                              "roi_off": {k: by_target[tid]["roi_off"][k] for k in ("hit", "iou", "center_error_px", "api_latency_ms", "usage")}}
                        for tid in sorted(by_target) if "roi_on" in by_target[tid] and "roi_off" in by_target[tid]},
        }
    out = {
        "schema_version": "1.0",
        "experiment": "luozi_p0_p1_api_roi_ab",
        "product_version": (ROOT / "VERSION").read_text(encoding="utf-8").strip(),
        "stage": stage,
        "started_at": started_at,
        "updated_at": now_iso(),
        "finished_at": now_iso() if finished else None,
        "question": "最终版 ApiGrounder（ROI 默认开）上，qwen3-vl-plus@1024 的 ROI on/off 准确率/延迟/token 对比；是否建议默认 ROI=1。",
        "source_snapshot": {
            "api_grounder_path": "grounding/api_grounder.py",
            "api_grounder_sha256": sha_now,
            "api_grounder_sha256_expected_final": EXPECTED_SHA,
            "matches_expected_final": sha_now == EXPECTED_SHA,
            "api_prompt_sha256": __import__("hashlib").sha256(API_PROMPT.encode("utf-8")).hexdigest(),
            "note": "本实验是唯一在最终版（含 ROI/keep-alive/cache）上跑的真实 API A/B；"
                    "api_ab_results.json 的 145 次调用对应旧版 sha 6cca21af…（全帧、无缓存/预热），两者不可混用。",
        },
        "protocol": {
            "model": "qwen3-vl-plus", "max_width": 1024, "source_frame": "1024x640",
            "conditions": [
                {"condition": "roi_off", "roi_enabled": False, "desc": "整帧 1024x640（旧行为）"},
                {"condition": "roi_on", "roi_enabled": True, "desc": "ROI 开启（默认行为；从自然语言空间词推导裁剪区域，失败回退整帧）"},
            ],
            "transport_fixed_for_both": {
                "keepalive": True, "warmup_connection": True, "cache_enabled": False,
                "cache_ttl": None, "cache_size": None, "max_retries": args.max_retries,
            },
            "constructor": "ApiGrounder(model='qwen3-vl-plus', max_width=1024, keepalive=True, warmup_connection=True, cache_enabled=False, roi_enabled=<cond>)",
            "warmup": "每个条件在评测前调用一次 grounder.warmup()（token-less GET /models，不产生 token）；结果单独记录，不计入评测行。",
            "order": "逐目标交替条件顺序：目标序号偶数时 roi_on→roi_off，奇数时 roi_off→roi_on；减少时间漂移。",
            "retry": "transient 错误（429/5xx/网络/解析）重试 1 次；失败计 miss；单次 ground() 内 ROI 失败会自动回退整帧（内部 2 次 POST，计入 http_post_calls）。",
            "sample_ids": sample_ids,
            "selection": "与 api_ab A/B 完全相同的 28 个确定性分层目标（覆盖 6 图、9 kinds、8 个无文字图标、4 个宽链接、小控件、4 个英文指令、明暗主题）。",
            "pricing_assumptions": ab.PRICING,
            "latency_note": "latency 为 ApiGrounder.ground() 端到端耗时（含本地 JPEG 编码、HTTP、解析、ROI 映射）；两个条件均 keep-alive 且先 warmup，cache 关闭。",
        },
        "sample_coverage": ab.verify_sample(by_id),
        "offline_roi_coverage": {
            "sample_28": offline_roi_coverage(by_id, sample_ids),
            "all_76": offline_roi_coverage_all(gt),
        },
        "summary": summary,
        "paired": paired,
        "warmups": warmups,
        "rows": rows,
        "calls_log": calls_log,
        "call_counts": {
            "chat_post_calls": sum(len(r.get("roi_attempts") or []) for r in rows),
            "ground_calls": len(rows),
            "warmup_get_calls": len(warmups),
            "by_condition": dict(Counter(r["condition"] for r in rows)),
            "by_phase": dict(Counter(e.get("phase") for e in calls_log)),
        },
    }
    tmp = OUT_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(OUT_PATH)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0)
    ap.add_argument("--max-retries", type=int, default=MAX_RETRIES)
    args = ap.parse_args()
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    key = load_api_key()
    if not key:
        raise SystemExit("API key unavailable")
    gt = json.loads((DATASET / "ground_truth.json").read_text(encoding="utf-8"))
    by_id = {t["id"]: t for t in gt["targets"]}
    sample_ids = ab.SAMPLE_IDS[: args.limit] if args.limit else ab.SAMPLE_IDS
    images = {t["image"]: Image.open(DATASET / t["image"]).convert("RGB")
              for t in [by_id[i] for i in sample_ids]}
    started_at = now_iso()
    sha_start = sha256_file(ROOT / "grounding" / "api_grounder.py")
    print(f"[init] api_grounder_sha256={sha_start} expected_final={sha_start == EXPECTED_SHA} "
          f"targets={len(sample_ids)}", flush=True)
    if args.limit:
        print("[warn] --limit is for debugging only; full run uses all 28 targets", flush=True)

    # 两个条件各自一个 ApiGrounder 实例：唯一差别 roi_enabled；keepalive + warmup 相同，cache 关闭
    grounders = {
        c["condition"]: ApiGrounder(model="qwen3-vl-plus", max_width=1024, api_key=key,
                                    keepalive=True, warmup_connection=True, cache_enabled=False,
                                    roi_enabled=c["roi_enabled"])
        for c in CONDITIONS
    }
    warmups: list[dict[str, Any]] = []
    for c in CONDITIONS:
        g = grounders[c["condition"]]
        t0 = time.perf_counter()
        w = g.warmup()
        wm = {"condition": c["condition"], "ok": bool(w.ok), "latency_ms": round(float(w.latency_ms), 2),
              "wall_ms": round((time.perf_counter() - t0) * 1000, 2),
              "extra": {k: v for k, v in (w.extra or {}).items() if k in ("warmup", "warmup_ms", "warmup_status", "warmup_error")}}
        warmups.append(wm)
        print(f"[warmup] {c['condition']} {json.dumps(wm, ensure_ascii=False)}", flush=True)

    rows: list[dict[str, Any]] = []
    calls_log: list[dict[str, Any]] = []
    retries_left = [args.max_retries]
    for ti, tid in enumerate(sample_ids):
        t = by_id[tid]
        image = images[t["image"]]
        order = CONDITIONS if ti % 2 == 0 else list(reversed(CONDITIONS))
        for cond in order:
            g = grounders[cond["condition"]]
            attempt_no = 1
            row: dict[str, Any] | None = None
            while True:
                try:
                    row = run_call(g, cond, t, image)
                except Exception as exc:  # noqa: BLE001
                    row = {"condition": cond["condition"], "roi_enabled": cond["roi_enabled"], "model": g.model,
                           "max_width": g.max_width, "target_id": tid, "image": t["image"],
                           "image_id": t.get("image_id"), "kind": t.get("kind"), "has_text": t.get("has_text"),
                           "instruction": t["instruction"],
                           "gt_bbox_xyxy": [float(v) for v in t["bbox_xyxy"]],
                           "gt_center": [(float(t["bbox_xyxy"][0]) + float(t["bbox_xyxy"][2])) / 2.0,
                                         (float(t["bbox_xyxy"][1]) + float(t["bbox_xyxy"][3])) / 2.0],
                           "gt_bbox_wh": [float(t["bbox_xyxy"][2]) - float(t["bbox_xyxy"][0]),
                                          float(t["bbox_xyxy"][3]) - float(t["bbox_xyxy"][1])],
                           "ok": False, "x": None, "y": None, "bbox": None, "raw": None,
                           "error": f"{type(exc).__name__}: {exc}", "hit": False, "iou": None,
                           "iou_ge_0.5": False, "center_error_px": None, "api_latency_ms": 0.0,
                           "usage": None, "cost_cny_est": None, "frame_scale": None, "resized_frame": None,
                           "upload_frame": None, "cached": False,
                           "roi": {"enabled": cond["roi_enabled"], "requested": False, "applied": False,
                                   "fallback_full": False, "fallback_reason": None, "hits": None,
                                   "box_px": None, "upload_frame": None},
                           "roi_attempts": [], "api_attempts": 0, "http_post_calls": 0}
                # 审计日志（每次 ground() 一行；记录内部 ROI/整帧 POST 次数）
                calls_log.append({"ts": now_iso(), "condition": cond["condition"], "target_id": tid,
                                  "attempt": attempt_no, "ok": row["ok"],
                                  "api_attempts": row.get("api_attempts"),
                                  "latency_ms": row["api_latency_ms"],
                                  "error": (row.get("error") or "")[:200]})
                with RAW_LOG.open("a", encoding="utf-8") as fh:
                    for e in calls_log[-1:]:
                        fh.write(json.dumps(e, ensure_ascii=False) + "\n")
                if row["ok"] or not ab.is_transient(row.get("error")) or retries_left[0] <= 0 or attempt_no >= 2:
                    break
                retries_left[0] -= 1
                attempt_no += 1
                time.sleep(1.5)
            row["attempts"] = attempt_no
            rows.append(row)
            raw_short = (row.get("raw") or row.get("error") or "").replace("\n", " ")[:70]
            print(f"[{len(rows):2d}/{len(sample_ids) * 2}] {cond['condition']:7s} {tid:38s} "
                  f"ok={str(row['ok']):5s} hit={str(row['hit']):5s} iou={row['iou']} cerr={row['center_error_px']} "
                  f"lat={row['api_latency_ms']:7.0f}ms prompt={row['usage']['prompt_tokens'] if row.get('usage') else None} "
                  f"roi={json.dumps(row['roi'], ensure_ascii=False)[:110]} raw={raw_short!r}", flush=True)
            if len(rows) % 4 == 0 or len(rows) == len(sample_ids) * 2:
                save("running", rows, warmups, started_at, calls_log, by_id, sample_ids, gt, args, False)

    save("complete", rows, warmups, started_at, calls_log, by_id, sample_ids, gt, args, True)
    doc = json.loads(OUT_PATH.read_text(encoding="utf-8"))
    print("[done] summary:", json.dumps({c: {k: s[k] for k in ("n_calls", "ok", "hit_rate")} | {
        "iou_mean": s["iou"]["mean"], "iou_ge_0.5_all": s["iou"]["iou_ge_0.5_rate_all"],
        "center_mean": s["center_error_px"]["mean"], "lat_p50": s["api_latency_ms_ok"]["p50"],
        "lat_p95": s["api_latency_ms_ok"]["p95"], "prompt_mean": s["usage"]["prompt_tokens_mean"],
        "image_tokens_mean": s["usage"]["image_tokens_mean"], "cost_sum": s["cost_cny_est"]["sum"],
        "roi": s["roi"]} for c, s in doc["summary"].items()}, ensure_ascii=False, indent=1), flush=True)
    print("[paired]", json.dumps({k: v for k, v in doc["paired"].items() if k != "targets"}, ensure_ascii=False), flush=True)
    print("wrote", OUT_PATH, "chat_post_calls", doc["call_counts"]["chat_post_calls"], flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

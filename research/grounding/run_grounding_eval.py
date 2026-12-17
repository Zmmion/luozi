#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在合成基准 datasets/synth_grounding 上真实运行 HFGrounder 并产出可评分预测。

诚实性：
* 本脚本记录的是**真实本地 VLM 推理**结果（raw 输出、逐目标延迟、错误均落盘）。
* 合成基准 100% 由 Pillow 绘制，不代表真实桌面准确率；仅用于离线对比与回归。
* 预测格式兼容 ``eval/score_grounding.py``（顶层 ``predictions`` 列表，point 像素）。

用法（在 luozi/ 根目录）::

    python research/grounding/run_grounding_eval.py \
        --model-path research/grounding/models/Qwen3-VL-2B-Instruct \
        --dataset datasets/synth_grounding \
        --out-dir research/grounding/results --tag qwen3vl2b_4bit

    # 快速抽样：每张图 1 个目标，共 6 个
    python research/grounding/run_grounding_eval.py --per-image 1 --limit 6

    # 评分（eval-harness 提供）
    python eval/score_grounding.py \
        --predictions research/grounding/results/predictions_<tag>.json \
        --ground-truth datasets/synth_grounding/ground_truth.json \
        --out research/grounding/results/score_<tag>.json
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from grounding.base import make_request  # noqa: E402
from grounding.hf_grounder import BBOX_ONLY_PROMPT, TINY_PROMPT, HFGrounder  # noqa: E402

try:
    from PIL import Image, ImageDraw
except Exception as exc:  # pragma: no cover
    raise SystemExit(f"Pillow required: {exc}")


def _gt_xyxy(t: dict[str, Any]) -> tuple[float, float, float, float]:
    if t.get("bbox_xyxy") is not None:
        x0, y0, x1, y1 = (float(v) for v in t["bbox_xyxy"])
    else:
        x, y, w, h = (float(v) for v in t["bbox"])
        x0, y0, x1, y1 = x, y, x + w, y + h
    return x0, y0, x1, y1


def _iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix0, iy0 = max(a[0], b[0]), max(a[1], b[1])
    ix1, iy1 = min(a[2], b[2]), min(a[3], b[3])
    iw, ih = max(0.0, ix1 - ix0), max(0.0, iy1 - iy0)
    inter = iw * ih
    ua = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    ub = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    denom = ua + ub - inter
    return inter / denom if denom > 0 else 0.0


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    vals = sorted(values)
    if len(vals) == 1:
        return float(vals[0])
    k = (len(vals) - 1) * p
    f = int(math.floor(k))
    c = min(f + 1, len(vals) - 1)
    return float(vals[f] + (vals[c] - vals[f]) * (k - f))


def _lat_summary(values: list[float]) -> dict[str, Any]:
    if not values:
        return {"count": 0}
    return {
        "count": len(values),
        "mean": round(statistics.fmean(values), 2),
        "min": round(min(values), 2),
        "p50": round(_pct(values, 0.50) or 0.0, 2),
        "p95": round(_pct(values, 0.95) or 0.0, 2),
        "max": round(max(values), 2),
    }


def gpu_memory(grounder: HFGrounder) -> dict[str, Any] | None:
    """读取 torch/CUDA 实际显存占用（用于报告里的 VRAM 证据）。"""
    torch = getattr(grounder, "_torch", None)
    if torch is None:
        return None
    try:
        if not torch.cuda.is_available():
            return None
        free, total = torch.cuda.mem_get_info()
        return {
            "device": torch.cuda.get_device_name(0),
            "total_mib": round(total / 2**20),
            "free_mib_at_sample": round(free / 2**20),
            "torch_allocated_mib": round(torch.cuda.memory_allocated() / 2**20),
            "torch_reserved_mib": round(torch.cuda.memory_reserved() / 2**20),
            "torch_max_allocated_mib": round(torch.cuda.max_memory_allocated() / 2**20),
        }
    except Exception:  # noqa: BLE001
        return None


def select_targets(gt: dict[str, Any], args: argparse.Namespace) -> list[dict[str, Any]]:
    targets: list[dict[str, Any]] = list(gt["targets"])
    if args.targets:
        wanted = [s.strip() for s in args.targets.split(",") if s.strip()]
        by_id = {t["id"]: t for t in targets}
        missing = [w for w in wanted if w not in by_id]
        if missing:
            raise SystemExit(f"unknown target ids: {missing}")
        return [by_id[w] for w in wanted]
    if args.per_image and args.per_image > 0:
        groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for t in targets:
            groups[t["image_id"]].append(t)
        out: list[dict[str, Any]] = []
        for k in range(args.per_image):
            for img_id in groups:
                if k < len(groups[img_id]):
                    out.append(groups[img_id][k])
        targets = out
    if args.limit and args.limit > 0:
        targets = targets[: args.limit]
    return targets


def draw_overlay(image_path: Path, targets: list[dict[str, Any]], results: dict[str, dict[str, Any]],
                 out_path: Path) -> None:
    im = Image.open(image_path).convert("RGB")
    draw = ImageDraw.Draw(im)
    for t in targets:
        r = results.get(t["id"])
        if not r:
            continue
        x0, y0, x1, y1 = _gt_xyxy(t)
        # GT: 绿色框；预测 bbox：蓝色框；预测点：红色十字 + 圆
        draw.rectangle([x0, y0, x1, y1], outline=(0, 190, 80), width=2)
        pb = r.get("bbox")
        if pb:
            draw.rectangle([float(pb[0]), float(pb[1]), float(pb[2]), float(pb[3])],
                           outline=(70, 130, 255), width=1)
        if r.get("ok") and r.get("x") is not None:
            px, py = float(r["x"]), float(r["y"])
            color = (255, 40, 40) if r["hit"] else (255, 140, 0)
            draw.line([px - 7, py, px + 7, py], fill=color, width=2)
            draw.line([px, py - 7, px, py + 7], fill=color, width=2)
            draw.ellipse([px - 4, py - 4, px + 4, py + 4], outline=color, width=2)
        label = str(t["id"]).split("__")[-1][:22]
        draw.text((max(0.0, x0 + 2), max(0.0, y0 - 11)), label, fill=(0, 120, 50))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    im.save(out_path)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--model-path", default=str(HERE / "models" / "Qwen3-VL-2B-Instruct"))
    ap.add_argument("--family", default=None)
    ap.add_argument("--dataset", default=str(ROOT / "datasets" / "synth_grounding"))
    ap.add_argument("--out-dir", default=str(HERE / "results"))
    ap.add_argument("--tag", default="qwen3vl2b")
    ap.add_argument("--quantization", default="4bit", choices=["auto", "4bit", "8bit", "none"])
    ap.add_argument("--device", default="auto")
    ap.add_argument("--dtype", default="auto")
    ap.add_argument("--coord-space", default="auto")
    ap.add_argument("--max-new-tokens", type=int, default=64)
    ap.add_argument("--prompt", default=None, help="自定义 prompt 模板（{instruction} 占位）")
    ap.add_argument("--prompt-variant", default="label", choices=["label", "bbox_only", "tiny"],
                    help="label=默认(含 label)；bbox_only=低延迟短 prompt(需 --max-new-tokens>=32)；tiny=极简")
    ap.add_argument("--limit", type=int, default=0, help="最多评测几个目标（0=全部）")
    ap.add_argument("--per-image", type=int, default=0, help="每张图取前 N 个目标（round-robin）")
    ap.add_argument("--targets", default=None, help="逗号分隔的 target id")
    ap.add_argument("--overlay", action="store_true", help="保存 GT/预测叠加图")
    ap.add_argument("--no-logprob-confidence", action="store_true")
    ap.add_argument("--keep-raw", action="store_true", default=True)
    args = ap.parse_args()
    if args.prompt is None:
        if args.prompt_variant == "bbox_only":
            args.prompt = BBOX_ONLY_PROMPT
        elif args.prompt_variant == "tiny":
            args.prompt = TINY_PROMPT

    ds = Path(args.dataset)
    gt = json.loads((ds / "ground_truth.json").read_text(encoding="utf-8"))
    targets = select_targets(gt, args)
    outdir = Path(args.out_dir)
    outdir.mkdir(parents=True, exist_ok=True)
    tag = args.tag
    pred_path = outdir / f"predictions_{tag}.json"
    report_path = outdir / f"eval_{tag}.json"

    grounder = HFGrounder(
        model_path=args.model_path,
        family=args.family,
        device=args.device,
        quantization=args.quantization,
        dtype=args.dtype,
        coord_space=args.coord_space,
        max_new_tokens=args.max_new_tokens,
        prompt_template=args.prompt,
        prompt_variant=args.prompt_variant,
        use_logprob_confidence=not args.no_logprob_confidence,
    )
    started = datetime.now().isoformat(timespec="seconds")
    print(f"[{tag}] model={grounder.model_path} family={grounder.family} targets={len(targets)}", flush=True)
    warm = grounder.warmup()
    load_info = grounder.describe()
    print(f"[{tag}] warmup ok={warm.ok} latency_ms={warm.latency_ms:.1f} error={warm.error}", flush=True)
    if not warm.ok:
        report = {"tag": tag, "started": started, "model": grounder.describe(), "warmup": warm.to_dict(),
                  "fatal": "model warmup failed", "targets": [], "n": 0}
        report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("WARMUP FAILED:", warm.error, flush=True)
        print(json.dumps(load_info, ensure_ascii=False, indent=2), flush=True)
        return 2

    gpu_after_load = gpu_memory(grounder)
    print(f"[{tag}] gpu_after_load={gpu_after_load}", flush=True)
    try:
        if getattr(grounder, "_torch", None) is not None and grounder._torch.cuda.is_available():
            grounder._torch.cuda.reset_peak_memory_stats()
    except Exception:  # noqa: BLE001
        pass

    rows: list[dict[str, Any]] = []
    preds: list[dict[str, Any]] = []
    results_by_id: dict[str, dict[str, Any]] = {}
    image_cache: dict[str, Any] = {}
    latencies: list[float] = []
    infer_latencies: list[float] = []
    t_all = time.perf_counter()

    for i, t in enumerate(targets, 1):
        image_path = ds / t["image"]
        key = t["image"]
        if key not in image_cache:
            image_cache[key] = Image.open(image_path).convert("RGB")
        image = image_cache[key]
        x0, y0, x1, y1 = _gt_xyxy(t)
        cx, cy = (x0 + x1) / 2.0, (y0 + y1) / 2.0
        req = make_request(image, t["instruction"], request_id=t["id"])
        res = grounder.ground(req)
        ok = bool(res.ok and res.x is not None and res.y is not None)
        hit = bool(ok and x0 <= res.x <= x1 and y0 <= res.y <= y1)
        dist = math.hypot(res.x - cx, res.y - cy) if ok else None
        center_hit = bool(dist is not None and dist <= 16.0)
        bbox_iou = _iou(res.bbox, (x0, y0, x1, y1)) if (ok and res.bbox) else None
        lat = float(res.latency_ms)
        latencies.append(lat)
        infer_ms = res.extra.get("infer_ms") if isinstance(res.extra, dict) else None
        if isinstance(infer_ms, (int, float)):
            infer_latencies.append(float(infer_ms))
        row = {
            "id": t["id"],
            "image": t["image"],
            "kind": t["kind"],
            "has_text": t.get("has_text"),
            "instruction": t["instruction"],
            "gt_bbox_xyxy": [x0, y0, x1, y1],
            "gt_center": [cx, cy],
            "ok": ok,
            "x": res.x,
            "y": res.y,
            "bbox": list(res.bbox) if res.bbox else None,
            "confidence": res.confidence,
            "raw": res.raw,
            "error": res.error,
            "latency_ms": round(lat, 2),
            "infer_ms": round(float(infer_ms), 2) if isinstance(infer_ms, (int, float)) else None,
            "hit": hit,
            "center_hit": center_hit,
            "center_distance": round(dist, 2) if dist is not None else None,
            "iou": round(bbox_iou, 4) if bbox_iou is not None else None,
            "extra": {k: v for k, v in (res.extra or {}).items() if k not in ("raw",)},
        }
        rows.append(row)
        results_by_id[t["id"]] = row
        pred: dict[str, Any] = {
            "target_id": t["id"],
            "latency_ms": round(lat, 2),
            "confidence": res.confidence,
        }
        if ok:
            pred["point"] = [round(float(res.x), 2), round(float(res.y), 2)]
        if ok and res.bbox:
            pred["bbox"] = [round(float(v), 2) for v in res.bbox]
            pred["bbox_format"] = "xyxy"
        preds.append(pred)
        raw_short = (res.raw or res.error or "").replace("\n", " ")[:110]
        print(f"[{i}/{len(targets)}] {t['id']} ok={ok} hit={hit} center={center_hit} "
              f"d={row['center_distance']} iou={row['iou']} conf={res.confidence} "
              f"lat={lat:.0f}ms infer={row['infer_ms']}ms raw={raw_short}", flush=True)
        # 增量落盘，防止中途失败丢结果
        summary_partial = {"n": len(rows), "hit_rate": sum(r["hit"] for r in rows) / len(rows)}
        report_partial = {
            "tag": tag, "started": started, "model": grounder.describe(), "warmup": warm.to_dict(),
            "dataset": str(ds), "n": len(rows), "rows": rows, "partial_summary": summary_partial,
        }
        report_path.write_text(json.dumps(report_partial, ensure_ascii=False, indent=2), encoding="utf-8")
        pred_doc = {
            "schema_version": "1.0",
            "model": res.backend or grounder.backend,
            "kind": "model",
            "latency_source": "measured",
            "bbox_format": "xyxy",
            "prompt_variant": args.prompt_variant,
            "predictions": preds,
        }
        pred_path.write_text(json.dumps(pred_doc, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---------------- 汇总 ----------------
    n = len(rows)
    n_ok = sum(r["ok"] for r in rows)
    n_hit = sum(r["hit"] for r in rows)
    n_center = sum(r["center_hit"] for r in rows)
    ious = [r["iou"] for r in rows if r["iou"] is not None]
    dists = [r["center_distance"] for r in rows if r["center_distance"] is not None]
    by_kind: dict[str, dict[str, Any]] = {}
    for kind in sorted({r["kind"] for r in rows}):
        sub = [r for r in rows if r["kind"] == kind]
        by_kind[kind] = {"n": len(sub), "hit": sum(r["hit"] for r in sub),
                         "hit_rate": round(sum(r["hit"] for r in sub) / len(sub), 4)}
    by_text: dict[str, dict[str, Any]] = {}
    for flag in (True, False):
        sub = [r for r in rows if bool(r["has_text"]) is flag]
        if sub:
            by_text["with_text" if flag else "no_text"] = {
                "n": len(sub), "hit": sum(r["hit"] for r in sub),
                "hit_rate": round(sum(r["hit"] for r in sub) / len(sub), 4)}
    by_image: dict[str, dict[str, Any]] = {}
    for img in sorted({r["image"] for r in rows}):
        sub = [r for r in rows if r["image"] == img]
        by_image[img] = {"n": len(sub), "hit": sum(r["hit"] for r in sub),
                         "hit_rate": round(sum(r["hit"] for r in sub) / len(sub), 4)}
    errors = Counter((r["error"] or "")[:160] for r in rows if not r["ok"])
    warm_lat = latencies[1:] if len(latencies) > 1 else []
    summary = {
        "n": n,
        "ok": n_ok,
        "parse_or_infer_failures": n - n_ok,
        "hit": n_hit,
        "hit_rate": round(n_hit / n, 4) if n else 0.0,
        "center_hit": n_center,
        "center_hit_rate": round(n_center / n, 4) if n else 0.0,
        "center_hit_radius_px": 16.0,
        "center_distance_px": {
            "count": len(dists),
            "mean": round(statistics.fmean(dists), 2) if dists else None,
            "p50": round(_pct(dists, 0.5) or 0.0, 2) if dists else None,
            "p95": round(_pct(dists, 0.95) or 0.0, 2) if dists else None,
            "max": round(max(dists), 2) if dists else None,
        },
        "iou": {
            "evaluated": len(ious),
            "mean": round(statistics.fmean(ious), 4) if ious else None,
            "iou_ge_0.5": sum(1 for v in ious if v >= 0.5),
            "iou_hit_rate": round(sum(1 for v in ious if v >= 0.5) / len(ious), 4) if ious else None,
        },
        "latency_ms_all_calls": _lat_summary(latencies),
        "latency_ms_warm_excl_first": _lat_summary(warm_lat),
        "infer_ms_only": _lat_summary(infer_latencies),
        "by_kind": by_kind,
        "by_text_group": by_text,
        "by_image": by_image,
        "errors": dict(errors),
        "avg_confidence": round(statistics.fmean([r["confidence"] for r in rows if r["confidence"] is not None]), 4)
        if any(r["confidence"] is not None for r in rows) else None,
        "checkpoint": "Qwen3-VL-2B-Instruct + infer 权重 bf16 → 4bit NF4；单次 greedy；合成基准，非真实桌面",
        "total_wall_s": round(time.perf_counter() - t_all, 1),
    }
    report = {
        "tag": tag,
        "started": started,
        "finished": datetime.now().isoformat(timespec="seconds"),
        "model": grounder.describe(),
        "warmup": warm.to_dict(),
        "gpu_after_load": gpu_after_load,
        "gpu_after_eval": gpu_memory(grounder),
        "dataset": str(ds),
        "n": n,
        "summary": summary,
        "rows": rows,
    }
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if args.overlay:
        for img_id in sorted({t["image_id"] for t in targets}):
            img_path = ds / next(t["image"] for t in targets if t["image_id"] == img_id)
            draw_overlay(img_path, [t for t in targets if t["image_id"] == img_id],
                         results_by_id, outdir / "overlays" / f"{tag}_{img_id}.png")

    print("\n===== SUMMARY =====", flush=True)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)
    print(f"\nreport: {report_path}\npredictions: {pred_path}", flush=True)
    grounder.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

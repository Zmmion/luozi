#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成确定性的 **MOCK / ORACLE** 预测文件，用于验证 grounding 评分管线与演示非零指标。

!!! 诚实性声明 !!!
    本脚本产出的是 **合成基线（mock / oracle）**，不是任何 AI 模型在真实任务上的预测：

    * ``oracle_predictions.json``：直接把 GT 的 center / bbox 当作预测（理论上限 100%，仅用于
      验证评分器“全对时 = 100%”以及坐标约定是否正确）。
    * ``mock_predictions.json``：按固定 seed 对 GT 做几何抖动（中心附近 / bbox 内偏离中心 /
      擦边未命中 / 随机远点 / 故意漏报），并附带**合成的** latency_ms（lognormal，仅用于演示
      p50/p95 统计管线，**不是测得的模型延迟**）。文件里明确标注 ``kind="mock"``、
      ``latency_source="mock_synthetic (NOT measured)"``。

    不要把这些数字写进“模型成绩”。真实成绩应由 gui-grounder / vision-policy 用真实模型
    推理产生的预测文件经 ``eval/score_grounding.py`` 计算。

用法（在 luozi/ 目录下）::

    python eval/make_mock_predictions.py
    python eval/make_mock_predictions.py --ground-truth datasets/synth_grounding/ground_truth.json --out-dir eval/examples --seed 7

产物：``oracle_predictions.json``、``mock_predictions.json``（默认写入 ``eval/examples/``）。
"""

from __future__ import annotations

import argparse
import json
import math
import random
import sys
from pathlib import Path
from typing import Any, Mapping

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_GT = ROOT / "datasets" / "synth_grounding" / "ground_truth.json"
DEFAULT_OUT_DIR = Path(__file__).resolve().parent / "examples"
CANVAS_W, CANVAS_H = 1024, 640

MOCK_WEIGHTS = {"center": 0.36, "inside": 0.24, "near_miss": 0.20, "miss": 0.08}


def _gt_bbox_xyxy(t: Mapping[str, Any]) -> list[float]:
    if t.get("bbox_xyxy") is not None:
        return [float(v) for v in t["bbox_xyxy"]]
    x, y, w, h = (float(v) for v in t["bbox"])
    return [x, y, x + w, y + h]


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _jitter_bbox(rng: random.Random, xyxy: list[float], lo: int, hi: int) -> list[int]:
    """对 GT bbox 四条边做独立随机扰动，返回合法 xyxy（整数，夹在画布内）。"""
    x0, y0, x1, y1 = xyxy
    for _ in range(20):
        nx0 = _clamp(x0 + rng.randint(lo, hi), 0, CANVAS_W - 10)
        ny0 = _clamp(y0 + rng.randint(lo, hi), 0, CANVAS_H - 10)
        nx1 = _clamp(x1 - rng.randint(lo, hi), 10, CANVAS_W)
        ny1 = _clamp(y1 - rng.randint(lo, hi), 10, CANVAS_H)
        if nx1 - nx0 >= 10 and ny1 - ny0 >= 10:
            return [int(nx0), int(ny0), int(nx1), int(ny1)]
    return [int(x0), int(y0), int(x1), int(y1)]


def _xywh(xyxy: list[float]) -> list[int]:
    x0, y0, x1, y1 = (int(round(v)) for v in xyxy)
    return [x0, y0, max(1, x1 - x0), max(1, y1 - y0)]


def build_oracle_predictions(gt: Mapping[str, Any]) -> dict[str, Any]:
    """ORACLE：预测点 = GT center，预测 bbox = GT bbox；不带延迟（未测量）。"""
    preds: list[dict[str, Any]] = []
    for t in gt["targets"]:
        cx, cy = (float(v) for v in t["center"])
        preds.append({
            "target_id": t["id"],
            "point": [round(cx, 2), round(cy, 2)],
            "bbox": [int(v) for v in t["bbox"]],
        })
    return {
        "schema_version": "1.0",
        "name": "oracle_predictions",
        "kind": "oracle",
        "model": "ORACLE — ground-truth centers/bboxes (synthetic upper-bound baseline, NOT a model)",
        "latency_source": "not_measured",
        "note": "Oracle baseline generated from ground_truth.json. Only validates the scorer; NOT a model result.",
        "bbox_format": "xywh",
        "predictions": preds,
    }


def build_mock_predictions(gt: Mapping[str, Any], seed: int = 7) -> dict[str, Any]:
    """MOCK：确定性几何抖动 + 合成延迟（非模型成绩）。返回预测文件字典。"""
    rng = random.Random(seed)
    targets = list(gt["targets"])
    n = len(targets)
    n_omit = min(2, max(1, n // 25)) if n >= 2 else 0
    omitted_idx = set(rng.sample(range(n), n_omit))
    omitted_ids = [targets[i]["id"] for i in sorted(omitted_idx)]

    mode_names = list(MOCK_WEIGHTS)
    weights = [MOCK_WEIGHTS[m] for m in mode_names]
    mode_counts: dict[str, int] = {m: 0 for m in mode_names}
    preds: list[dict[str, Any]] = []
    multi_count = 0

    for i, t in enumerate(targets):
        if i in omitted_idx:
            continue
        x0, y0, x1, y1 = _gt_bbox_xyxy(t)
        w, h = x1 - x0, y1 - y0
        cx, cy = (float(v) for v in t.get("center", [(x0 + x1) / 2, (y0 + y1) / 2]))
        mode = rng.choices(mode_names, weights=weights, k=1)[0]
        mode_counts[mode] += 1

        # ---- 预测点 ----
        if mode == "center":
            ang = rng.uniform(0.0, 2 * math.pi)
            rad = rng.uniform(0.0, min(5.0, max(2.0, 0.12 * min(w, h))))
            px = _clamp(cx + rad * math.cos(ang), x0 + 0.5, x1 - 0.5)
            py = _clamp(cy + rad * math.sin(ang), y0 + 0.5, y1 - 0.5)
            bbox = _jitter_bbox(rng, [x0, y0, x1, y1], 1, 6)
        elif mode == "inside":
            px, py = cx, cy
            for _ in range(60):
                tx, ty = rng.uniform(x0 + 3.0, x1 - 3.0), rng.uniform(y0 + 3.0, y1 - 3.0)
                if math.hypot(tx - cx, ty - cy) > 20.0:
                    px, py = tx, ty
                    break
            bbox = _jitter_bbox(rng, [x0, y0, x1, y1], 4, 14)
        elif mode == "near_miss":
            side = rng.choice(["left", "right", "top", "bottom"])
            off = rng.uniform(10.0, 28.0)
            if side == "left":
                px, py = x0 - off, rng.uniform(y0, y1)
            elif side == "right":
                px, py = x1 + off, rng.uniform(y0, y1)
            elif side == "top":
                px, py = rng.uniform(x0, x1), y0 - off
            else:
                px, py = rng.uniform(x0, x1), y1 + off
            px = _clamp(px, 0.0, CANVAS_W - 1.0)
            py = _clamp(py, 0.0, CANVAS_H - 1.0)
            if x0 <= px <= x1 and y0 <= py <= y1:  # 极端情况下夹回 bbox 内，改成远一点
                px = _clamp(x0 - 16.0, 0.0, CANVAS_W - 1.0) if x0 > 16 else _clamp(x1 + 16.0, 0.0, CANVAS_W - 1.0)
            bbox = _jitter_bbox(rng, [x0, y0, x1, y1], 8, 22)
        else:  # miss
            px, py = 0.0, 0.0
            for _ in range(60):
                tx, ty = rng.uniform(0, CANVAS_W), rng.uniform(0, CANVAS_H)
                if math.hypot(tx - cx, ty - cy) >= 120.0 and not (x0 <= tx <= x1 and y0 <= ty <= y1):
                    px, py = tx, ty
                    break
            bbox = _jitter_bbox(rng, [x0, y0, x1, y1], 18, 40)

        # 合成延迟（仅演示用；明确标注 mock_synthetic）
        latency = round(min(900.0, max(80.0, rng.lognormvariate(math.log(230.0), 0.33))), 1)

        # 约 25% 记录用候选列表写法（top-1 + 2 个干扰候选），用于演示 top-k 与两种 schema
        use_candidates = rng.random() < 0.25
        if use_candidates:
            multi_count += 1
            alt1: list[float]
            if rng.random() < 0.65:
                a_ang = rng.uniform(0, 2 * math.pi)
                a_rad = rng.uniform(0.0, 0.6 * max(w, h))
                alt1 = [round(_clamp(cx + a_rad * math.cos(a_ang), 0, CANVAS_W - 1), 1),
                        round(_clamp(cy + a_rad * math.sin(a_ang), 0, CANVAS_H - 1), 1)]
            else:
                alt1 = [round(rng.uniform(0, CANVAS_W - 1), 1), round(rng.uniform(0, CANVAS_H - 1), 1)]
            alt2 = [round(rng.uniform(0, CANVAS_W - 1), 1), round(rng.uniform(0, CANVAS_H - 1), 1)]
            candidates = [
                {"point": [round(px, 1), round(py, 1)], "bbox": _xywh(bbox), "latency_ms": latency,
                 "score": round(rng.uniform(0.60, 0.99), 2)},
                {"point": alt1, "latency_ms": round(latency + rng.uniform(8.0, 40.0), 1),
                 "score": round(rng.uniform(0.02, 0.35), 2)},
                {"point": alt2, "latency_ms": round(latency + rng.uniform(8.0, 40.0), 1),
                 "score": round(rng.uniform(0.01, 0.10), 2)},
            ]
            preds.append({"target_id": t["id"], "predictions": candidates, "mock_mode": mode})
        else:
            preds.append({
                "target_id": t["id"],
                "point": [round(px, 1), round(py, 1)],
                "bbox": _xywh(bbox),
                "latency_ms": latency,
                "confidence": round(rng.uniform(0.5, 0.99), 2),
                "mock_mode": mode,
            })

    return {
        "schema_version": "1.0",
        "name": "mock_predictions",
        "kind": "mock",
        "model": "MOCK — deterministic geometric jitter baseline (synthetic, NOT an AI model)",
        "latency_source": "mock_synthetic (NOT measured; lognormal synthetic latency for pipeline demo only)",
        "seed": seed,
        "note": ("Synthetic mock predictions derived from ground truth (center/inside/near_miss/miss + omitted targets); "
                 "latency_ms is synthetic and NOT a model measurement. Do NOT report as model performance."),
        "bbox_format": "xywh",
        "mock_mode_counts": mode_counts,
        "mock_weights": MOCK_WEIGHTS,
        "multi_candidate_records": multi_count,
        "omitted_target_ids": omitted_ids,
        "predictions": preds,
    }


def write_example_predictions(gt_path: str | Path = DEFAULT_GT, out_dir: str | Path = DEFAULT_OUT_DIR,
                              seed: int = 7) -> dict[str, Path]:
    """读取 GT，写出 oracle/mock 两个预测 JSON，返回路径字典。"""
    gt = json.loads(Path(gt_path).read_text(encoding="utf-8"))
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    oracle = build_oracle_predictions(gt)
    mock = build_mock_predictions(gt, seed=seed)
    oracle_path = out / "oracle_predictions.json"
    mock_path = out / "mock_predictions.json"
    oracle_path.write_text(json.dumps(oracle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    mock_path.write_text(json.dumps(mock, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"oracle": oracle_path, "mock": mock_path}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="生成 MOCK / ORACLE 预测文件（合成基线，非模型结果），用于验证 grounding 评分管线。",
    )
    parser.add_argument("--ground-truth", default=str(DEFAULT_GT), help="ground_truth.json 路径")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR), help="输出目录（默认 eval/examples）")
    parser.add_argument("--seed", type=int, default=7, help="mock 随机种子（默认 7）")
    args = parser.parse_args(argv)

    gt = json.loads(Path(args.ground_truth).read_text(encoding="utf-8"))
    paths = write_example_predictions(args.ground_truth, args.out_dir, seed=args.seed)
    mock = json.loads(Path(paths["mock"]).read_text(encoding="utf-8"))
    oracle = json.loads(Path(paths["oracle"]).read_text(encoding="utf-8"))
    print("[mock_predictions] 注意：这是合成 MOCK/ORACLE 基线，不是模型预测，不能当作模型成绩。")
    print(f"  oracle -> {paths['oracle']}  ({len(oracle['predictions'])} records, exact GT centers; no latency)")
    print(f"  mock   -> {paths['mock']}  ({len(mock['predictions'])} records, {len(mock['omitted_target_ids'])} omitted; "
          f"modes={json.dumps(mock['mock_mode_counts'], ensure_ascii=False)}; "
          f"multi_candidate={mock['multi_candidate_records']})")
    print(f"  targets in GT: {len(gt['targets'])}; seed: {args.seed}; latency_source: {mock['latency_source']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

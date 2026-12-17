#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""落子 v2.0 离线 GUI grounding 评分器（输入预测 JSON + ground_truth.json，输出逐目标与汇总指标）。

预测 JSON schema（本工具定义，v1.0）
------------------------------------
支持三种等价写法（都归一化成同一种记录）：

1. 标准写法（推荐）——顶层 dict，带 ``predictions`` 列表::

    {
      "schema_version": "1.0",
      "model": "qwen3.8-omni-flash-realtime",   // 可选，仅用于报告标注
      "kind": "model",                          // 可选：model | mock | oracle | human ...
      "latency_source": "measured",             // 可选：measured | mock_synthetic | not_measured
      "bbox_format": "xywh",                    // 可选，默认 xywh
      "predictions": [
        {"target_id": "light_web_login__login_button",
         "point": [513.0, 378.0],               // 预测点击点（像素，1024x640 坐标系）
         "bbox": [332, 354, 362, 48],           // 可选：预测 bbox（默认 xywh；有则算 IoU）
         "latency_ms": 186.4,                   // 可选：本次 grounding 延迟
         "confidence": 0.93},                   // 可选，透传忽略
        { ... }
      ]
    }

2. **候选列表写法**（top-k）：一条记录用 ``predictions`` 数组给出排序后的候选：:

    {"target_id": "...", "predictions": [
        {"point": [x, y], "bbox": [x, y, w, h], "latency_ms": 180.0},   // top-1
        {"point": [x2, y2]}, ...                                          // top-2, top-3, ...
    ]}

   top-1 用于 top-1 hit / center hit / center distance / IoU / 延迟；另额外计算
   “任意候选点落入 GT bbox”的 ``candidates.any_hit_rate``（k = 候选个数，不固定）。

3. **target_id 映射写法**：``{"target_id": [x, y]}``（点）、``{"target_id": {"point": [...], "bbox": [...]}}``、
   ``{"target_id": [{"point": ...}, ...]}``（候选列表）。也可直接给记录列表（每条含 ``target_id``）。

字段约定
--------
* ``point``：``[x, y]`` 浮点像素坐标，原点左上，x 向右、y 向下，画布 1024×640。
* ``bbox``：默认 ``[x, y, w, h]``；可在顶层/单条记录写 ``"bbox_format": "xyxy"``，或用
  ``--pred-bbox-format xyxy`` 全局指定；也接受 ``bbox_xyxy`` 字段（始终按 xyxy 解析）。
* 只有 ``bbox`` 没有 ``point`` 时：用预测 bbox 中心作为 point（``point_derived=true``）。
* 只有 ``point`` 没有 ``bbox`` 时：不计算 IoU（``iou=null``，不计入 IoU 分母）。
* ``latency_ms``：可选；缺失不计入延迟统计（不补 0）。候选列表时取 top-1 候选的 latency_ms，
  若候选里没有则回退记录级 latency_ms。
* 一个 ``target_id`` 只取第一条记录；重复记录计入 ``duplicate_records`` 并忽略；未知 target_id 忽略并计数。
* 缺少预测的 GT 目标：视为 miss（hit=false, center_hit=false），distance 不参与统计，并计入 ``missing``。

评分规则
--------
* **top-1 hit**（``hit`` / ``top1_hit_rate``）：预测点落在 GT bbox 内（闭区间，含边界），
  ``x0 <= px <= x1 and y0 <= py <= y1``。分母 = 全部 GT 目标数（缺失按 miss）。
* **center hit**（``center_hit`` / ``center_hit_rate``）：预测点到 GT center 的欧氏距离
  ``<= center_hit_radius_px``（默认 16.0 px；闭区间）。分母 = 全部 GT 目标数（缺失按 miss）。
* **center distance**：逐目标欧氏距离（px），汇总只统计有预测点的目标（n=predicted）。
* **IoU**：预测 bbox 与 GT bbox 的 IoU（0..1）；``iou_hit`` = IoU >= ``iou_threshold``（默认 0.5）。
  ``iou.evaluated`` = 提供有效预测 bbox 的目标数；``iou.iou_hit_rate`` 分母为 evaluated；
  ``iou_hit_rate_all_targets`` 分母为全部 GT 目标数。
* **延迟**：对预测记录中提供的 ``latency_ms`` 求 count / mean / median / p50 / p95 / min / max。
* 分桶：``by_kind``（目标类型）、``by_image``、``by_text_group``（with_text / no_text）、``by_container``。

CLI::

    python eval/score_grounding.py ^
        --predictions eval/examples/mock_predictions.json ^
        --ground-truth datasets/synth_grounding/ground_truth.json ^
        --out eval/results/score_mock.json

    python eval/score_grounding.py --predictions eval/examples/oracle_predictions.json ^
        --ground-truth datasets/synth_grounding/ground_truth.json --out eval/results/score_oracle.json

退出码：0 成功；2 输入/参数错误。
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

try:  # 包导入
    from ._stats import percentile, rate, summarize
except ImportError:  # 直接运行脚本
    from _stats import percentile, rate, summarize  # type: ignore[no-redef]

SCHEMA_VERSION = "1.0"
DEFAULT_CENTER_RADIUS = 16.0
DEFAULT_IOU_THRESHOLD = 0.5
VALID_BBOX_FORMATS = ("xywh", "xyxy")

__all__ = [
    "SCHEMA_VERSION",
    "DEFAULT_CENTER_RADIUS",
    "DEFAULT_IOU_THRESHOLD",
    "load_ground_truth",
    "normalize_ground_truth",
    "normalize_prediction_records",
    "point_in_bbox",
    "center_distance",
    "bbox_iou",
    "score_grounding",
    "format_score_summary",
    "main",
]


# ---------------------------------------------------------------------------
# 基础几何
# ---------------------------------------------------------------------------
def _finite(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _parse_point(v: Any) -> tuple[float, float] | None:
    """接受 ``[x, y]`` / ``(x, y)`` / ``{"x": x, "y": y}``；无效返回 None。"""
    if v is None:
        return None
    if isinstance(v, Mapping):
        if "x" in v and "y" in v:
            x, y = _finite(v.get("x")), _finite(v.get("y"))
            if x is not None and y is not None:
                return (x, y)
        return None
    if isinstance(v, (list, tuple)) and len(v) == 2:
        x, y = _finite(v[0]), _finite(v[1])
        if x is not None and y is not None:
            return (x, y)
    return None


def _format_bbox_format(fmt: Any) -> str:
    s = str(fmt).strip().lower() if fmt is not None else "xywh"
    if s not in VALID_BBOX_FORMATS:
        raise ValueError(f"unsupported bbox_format {fmt!r}; expected one of {VALID_BBOX_FORMATS}")
    return s


def _bbox_xyxy(bbox: Any, fmt: str = "xywh") -> list[float]:
    """把 bbox 转成 ``[x0, y0, x1, y1]``（浮点）；非法抛 ValueError。"""
    fmt = _format_bbox_format(fmt)
    if not isinstance(bbox, (list, tuple)) or len(bbox) != 4:
        raise ValueError(f"bbox must be a list of 4 numbers, got {bbox!r}")
    vals = [_finite(v) for v in bbox]
    if any(v is None for v in vals):
        raise ValueError(f"bbox contains non-numeric values: {bbox!r}")
    x, y, a, b = vals  # type: ignore[misc]
    if fmt == "xywh":
        if a <= 0 or b <= 0:
            raise ValueError(f"bbox width/height must be > 0 (xywh): {bbox!r}")
        return [x, y, x + a, y + b]
    x0, y0, x1, y1 = x, y, a, b
    if x1 <= x0 or y1 <= y0:
        raise ValueError(f"bbox x1>x0 and y1>y0 required (xyxy): {bbox!r}")
    return [x0, y0, x1, y1]


def point_in_bbox(point: Sequence[float], bbox_xyxy: Sequence[float], *, eps: float = 1e-9) -> bool:
    """点是否在 bbox 内（闭区间，含边界）。``bbox_xyxy`` 为 ``[x0,y0,x1,y1]``。"""
    px, py = float(point[0]), float(point[1])
    x0, y0, x1, y1 = (float(v) for v in bbox_xyxy)
    return (x0 - eps) <= px <= (x1 + eps) and (y0 - eps) <= py <= (y1 + eps)


def center_distance(point: Sequence[float], center: Sequence[float]) -> float:
    """预测点到 GT center 的欧氏距离（px）。"""
    return math.hypot(float(point[0]) - float(center[0]), float(point[1]) - float(center[1]))


def bbox_iou(a_xyxy: Sequence[float], b_xyxy: Sequence[float]) -> float:
    """两个 ``[x0,y0,x1,y1]`` bbox 的 IoU（0..1）。"""
    ax0, ay0, ax1, ay1 = (float(v) for v in a_xyxy)
    bx0, by0, bx1, by1 = (float(v) for v in b_xyxy)
    iw = min(ax1, bx1) - max(ax0, bx0)
    ih = min(ay1, by1) - max(ay0, by0)
    if iw <= 0 or ih <= 0:
        return 0.0
    inter = iw * ih
    area_a = max(0.0, ax1 - ax0) * max(0.0, ay1 - ay0)
    area_b = max(0.0, bx1 - bx0) * max(0.0, by1 - by0)
    union = area_a + area_b - inter
    if union <= 0:
        return 0.0
    return max(0.0, min(1.0, inter / union))


# ---------------------------------------------------------------------------
# 读取与归一化
# ---------------------------------------------------------------------------
def _load_json_obj(source: Mapping[str, Any] | str | Path) -> tuple[Mapping[str, Any], str | None]:
    """接受 dict（原样）或 JSON 文件路径；返回 ``(obj, path_for_report)``。"""
    if isinstance(source, Mapping):
        return source, None
    if isinstance(source, (str, Path)):
        p = Path(source)
        raw = p.read_text(encoding="utf-8")
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{p}: invalid JSON ({exc.msg} at line {exc.lineno})") from None
        if not isinstance(obj, Mapping):
            raise ValueError(f"{p}: top-level JSON must be an object")
        return obj, str(source)
    raise TypeError(f"expected dict or path, got {type(source).__name__}")


def load_ground_truth(path: str | Path) -> dict[str, Any]:
    """读取 ground_truth.json（只读校验）。"""
    obj, _ = _load_json_obj(path)
    _targets, _meta = normalize_ground_truth(obj)
    return dict(obj)


def normalize_ground_truth(gt_data: Mapping[str, Any]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """把 GT 归一化成内部目标列表（bbox 统一 xyxy）。校验 id 唯一、bbox 合法。"""
    targets_raw = gt_data.get("targets")
    if not isinstance(targets_raw, list) or not targets_raw:
        raise ValueError("ground truth must contain a non-empty 'targets' list")
    default_fmt = gt_data.get("bbox_format", "xywh")
    targets: list[dict[str, Any]] = []
    seen: set[str] = set()
    images = gt_data.get("images") if isinstance(gt_data.get("images"), list) else []
    for i, t in enumerate(targets_raw):
        if not isinstance(t, Mapping):
            raise ValueError(f"ground truth target #{i} must be an object")
        tid_raw = t.get("id", t.get("target_id"))
        if tid_raw is None or str(tid_raw).strip() == "":
            raise ValueError(f"ground truth target #{i} missing id")
        tid = str(tid_raw)
        if tid in seen:
            raise ValueError(f"duplicate ground truth target id: {tid}")
        seen.add(tid)
        fmt = _format_bbox_format(t.get("bbox_format", default_fmt))
        try:
            if t.get("bbox_xyxy") is not None:
                xyxy = _bbox_xyxy(t["bbox_xyxy"], "xyxy")
            else:
                xyxy = _bbox_xyxy(t.get("bbox"), fmt)
        except ValueError as exc:
            raise ValueError(f"ground truth target {tid!r}: {exc}") from None
        center = _parse_point(t.get("center"))
        if center is None:
            center = ((xyxy[0] + xyxy[2]) / 2.0, (xyxy[1] + xyxy[3]) / 2.0)
        targets.append({
            "id": tid,
            "image": t.get("image") or t.get("image_id"),
            "image_id": t.get("image_id") or t.get("image"),
            "instruction": t.get("instruction"),
            "target": t.get("target"),
            "kind": t.get("kind") if t.get("kind") is not None else "unknown",
            "has_text": bool(t.get("has_text", t.get("text") is not None)),
            "container": t.get("container"),
            "gt_bbox_xyxy": [round(v, 6) for v in xyxy],
            "gt_center": [round(center[0], 6), round(center[1], 6)],
        })
    meta = {
        "name": gt_data.get("name"),
        "seed": gt_data.get("seed"),
        "bbox_format": default_fmt,
        "images": len(images),
        "targets": len(targets),
    }
    return targets, meta


def _resolve_record_list(pred_data: Mapping[str, Any] | list[Any]) -> tuple[list[Any], dict[str, Any]]:
    """把三种预测写法统一成 ``(原始记录列表, 元数据)``。"""
    meta_keys = ("schema_version", "model", "kind", "latency_source", "seed", "note", "name", "bbox_format")
    if isinstance(pred_data, list):
        return list(pred_data), {}
    if not isinstance(pred_data, Mapping):
        raise ValueError("predictions must be an object or a list")
    if "predictions" in pred_data:
        recs = pred_data.get("predictions")
        if recs is None:
            recs = []
        if not isinstance(recs, list):
            raise ValueError("'predictions' must be a list")
        meta = {k: pred_data.get(k) for k in meta_keys if k in pred_data}
        return list(recs), meta
    # target_id -> payload 映射写法
    recs: list[Any] = []
    for tid, payload in pred_data.items():
        if payload is None:
            continue
        if isinstance(payload, Mapping):
            rec = dict(payload)
            rec.setdefault("target_id", tid)
            recs.append(rec)
        elif isinstance(payload, (list, tuple)):
            if len(payload) == 2 and _parse_point(payload) is not None:
                recs.append({"target_id": tid, "point": list(payload)})
            elif payload and all(isinstance(x, Mapping) for x in payload):
                recs.append({"target_id": tid, "predictions": list(payload)})
            elif payload and all(isinstance(x, (list, tuple)) and _parse_point(x) is not None for x in payload):
                recs.append({"target_id": tid, "predictions": [{"point": list(x)} for x in payload]})
            else:
                raise ValueError(f"cannot interpret prediction mapping value for target_id={tid!r}: {payload!r}")
        else:
            raise ValueError(f"cannot interpret prediction mapping value for target_id={tid!r}: {payload!r}")
    return recs, {}


def _norm_candidate(c: Any, fmt: str) -> dict[str, Any] | None:
    """归一化单个候选；既无有效 point 也无有效 bbox 时返回 None（忽略）。"""
    if not isinstance(c, Mapping):
        raise ValueError(f"candidate must be an object, got {type(c).__name__}")
    c_fmt = _format_bbox_format(c.get("bbox_format", fmt))
    raw_point = c.get("point")
    point = _parse_point(raw_point)
    if raw_point is not None and point is None:
        raise ValueError(f"candidate has invalid point: {raw_point!r} (expected [x, y] numbers)")
    bbox: list[float] | None = None
    if c.get("bbox_xyxy") is not None:
        bbox = _bbox_xyxy(c["bbox_xyxy"], "xyxy")
    elif c.get("bbox") is not None:
        bbox = _bbox_xyxy(c["bbox"], c_fmt)
    if point is None and bbox is not None:
        point = ((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0)
    if point is None and bbox is None:
        return None
    return {"point": point, "bbox_xyxy": bbox, "latency_ms": _finite(c.get("latency_ms"))}


def normalize_prediction_records(pred_data: Mapping[str, Any] | list[Any], *,
                                 bbox_format: str | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """归一化预测记录（point 缺失时可由 bbox 中心推导）。

    返回 ``(records, meta)``。``records`` 中每条含 ``target_id / point / point_derived /
    bbox_xyxy / latency_ms / had_candidates / candidate_points / candidate_count``。
    ``bbox_format`` 参数（来自 CLI）优先级最高；否则用记录/顶层声明的 ``bbox_format``，默认 xywh。
    非法 bbox/候选结构抛 ``ValueError``。
    """
    if isinstance(pred_data, Mapping) or isinstance(pred_data, list):
        raw_records, meta = _resolve_record_list(pred_data)
    else:
        raise ValueError("predictions must be an object or a list")
    data_fmt = _format_bbox_format(meta.get("bbox_format") or "xywh")
    forced = _format_bbox_format(bbox_format) if bbox_format else None
    records: list[dict[str, Any]] = []
    for idx, raw in enumerate(raw_records):
        if not isinstance(raw, Mapping):
            raise ValueError(f"prediction record #{idx} must be an object, got {type(raw).__name__}")
        tid_raw = raw.get("target_id", raw.get("id"))
        if tid_raw is None or str(tid_raw).strip() == "":
            raise ValueError(f"prediction record #{idx} missing target_id")
        tid = str(tid_raw)
        rec_fmt = forced or _format_bbox_format(raw.get("bbox_format", data_fmt))

        raw_point = raw.get("point")
        point = _parse_point(raw_point)
        if raw_point is not None and point is None:
            raise ValueError(f"prediction {tid!r}: invalid point {raw_point!r} (expected [x, y] numbers)")
        bbox: list[float] | None = None
        if raw.get("bbox_xyxy") is not None:
            bbox = _bbox_xyxy(raw["bbox_xyxy"], "xyxy")
        elif raw.get("bbox") is not None:
            bbox = _bbox_xyxy(raw["bbox"], rec_fmt)

        candidates_raw = raw.get("predictions", raw.get("candidates"))
        had_candidates = candidates_raw is not None
        candidate_points: list[tuple[float, float]] = []
        top_candidate: dict[str, Any] | None = None
        if had_candidates:
            if not isinstance(candidates_raw, list):
                raise ValueError(f"prediction {tid!r}: 'predictions' candidates must be a list")
            for c_raw in candidates_raw:
                c = _norm_candidate(c_raw, rec_fmt)
                if c is None:
                    continue
                candidate_points.append(c["point"])
                if top_candidate is None:
                    top_candidate = c
            if point is None and top_candidate is not None:
                point = top_candidate["point"]
            if bbox is None and top_candidate is not None:
                bbox = top_candidate["bbox_xyxy"]

        derived = False
        if point is None and bbox is not None:
            point = ((bbox[0] + bbox[2]) / 2.0, (bbox[1] + bbox[3]) / 2.0)
            derived = True

        latency = _finite(raw.get("latency_ms"))
        if latency is None and top_candidate is not None:
            latency = top_candidate["latency_ms"]

        records.append({
            "target_id": tid,
            "point": point,
            "point_derived": derived,
            "bbox_xyxy": bbox,
            "latency_ms": latency,
            "had_candidates": had_candidates,
            "candidate_points": candidate_points,
            "candidate_count": len(candidate_points),
            "raw_index": idx,
        })
    meta = dict(meta)
    meta["bbox_format_used"] = forced or data_fmt
    return records, meta


# ---------------------------------------------------------------------------
# 评分
# ---------------------------------------------------------------------------
def _new_bucket() -> dict[str, Any]:
    return {"targets": 0, "predicted": 0, "top1_hits": 0, "center_hits": 0,
            "distances": [], "ious": []}


def _finish_bucket(b: dict[str, Any]) -> dict[str, Any]:
    dists = b["distances"]
    ious = b["ious"]
    return {
        "targets": b["targets"],
        "predicted": b["predicted"],
        "top1_hits": b["top1_hits"],
        "top1_hit_rate": rate(b["top1_hits"], b["targets"]),
        "center_hits": b["center_hits"],
        "center_hit_rate": rate(b["center_hits"], b["targets"]),
        "mean_center_distance_px": round(sum(dists) / len(dists), 3) if dists else None,
        "mean_iou": round(sum(ious) / len(ious), 3) if ious else None,
    }


def score_grounding(ground_truth: Mapping[str, Any] | str | Path,
                    predictions: Mapping[str, Any] | list[Any] | str | Path, *,
                    center_radius: float = DEFAULT_CENTER_RADIUS,
                    iou_threshold: float = DEFAULT_IOU_THRESHOLD,
                    pred_bbox_format: str | None = None,
                    include_per_target: bool = True) -> dict[str, Any]:
    """对预测与 GT 评分，返回完整结果字典（可 JSON 序列化、确定性）。

    参数
    ----
    ground_truth:
        GT 字典或 ``ground_truth.json`` 路径。
    predictions:
        预测字典/列表或预测 JSON 路径（schema 见模块 docstring）。
    center_radius:
        center hit 半径（px，默认 16.0）。
    iou_threshold:
        IoU 命中阈值（默认 0.5）。
    pred_bbox_format:
        覆盖预测 bbox 格式（``"xywh"`` / ``"xyxy"``）；None 时用预测文件里声明的格式，默认 xywh。
    include_per_target:
        是否输出 ``per_target`` 逐目标明细。
    """
    center_radius = float(center_radius)
    iou_threshold = float(iou_threshold)
    if not math.isfinite(center_radius) or center_radius < 0:
        raise ValueError(f"center_radius must be a finite number >= 0, got {center_radius!r}")
    if not (0.0 <= iou_threshold <= 1.0):
        raise ValueError(f"iou_threshold must be in [0, 1], got {iou_threshold!r}")

    gt_obj, gt_path = _load_json_obj(ground_truth)
    pred_obj, pred_path = _load_json_obj(predictions)
    gt_targets, gt_meta = normalize_ground_truth(gt_obj)
    records, pred_meta = normalize_prediction_records(pred_obj, bbox_format=pred_bbox_format)
    gt_ids = {t["id"] for t in gt_targets}

    by_id: dict[str, dict[str, Any]] = {}
    duplicate_records = 0
    unknown_ids: list[str] = []
    invalid_point_records = 0
    for rec in records:
        tid = rec["target_id"]
        if tid not in gt_ids:
            unknown_ids.append(tid)
            continue
        if rec["point"] is None:
            invalid_point_records += 1
            continue
        if tid in by_id:
            duplicate_records += 1
            continue
        by_id[tid] = rec

    total = len(gt_targets)
    hits = 0
    center_hits = 0
    distances: list[float] = []
    ious: list[float] = []
    iou_hits = 0
    latencies: list[float] = []
    cand_evaluated = 0
    cand_hits = 0
    per_target: list[dict[str, Any]] = []
    buckets: dict[str, dict[str, dict[str, Any]]] = {
        "by_kind": {}, "by_image": {}, "by_text_group": {}, "by_container": {},
    }

    def bucket(name: str, key: str) -> dict[str, Any]:
        b = buckets[name].get(key)
        if b is None:
            b = _new_bucket()
            buckets[name][key] = b
        return b

    for t in gt_targets:
        gt_xyxy = t["gt_bbox_xyxy"]
        gt_center = t["gt_center"]
        rec = by_id.get(t["id"])
        keys = {
            "by_kind": str(t["kind"]),
            "by_image": str(t["image"]) if t["image"] is not None else "unknown",
            "by_text_group": "with_text" if t["has_text"] else "no_text",
            "by_container": str(t["container"]) if t["container"] is not None else "unknown",
        }
        bmap = {name: bucket(name, key) for name, key in keys.items()}
        base_row: dict[str, Any] = {
            "target_id": t["id"],
            "image": t["image"],
            "instruction": t["instruction"],
            "kind": t["kind"],
            "has_text": t["has_text"],
            "container": t["container"],
            "gt_bbox_xyxy": gt_xyxy,
            "gt_center": gt_center,
        }
        if rec is None:
            row = {
                **base_row,
                "predicted": False,
                "predicted_by": "none",
                "point": None,
                "point_derived": False,
                "pred_bbox_xyxy": None,
                "hit": False,
                "center_distance_px": None,
                "center_hit": False,
                "iou": None,
                "iou_hit": None,
                "candidate_count": 0,
                "any_candidate_hit": None,
                "latency_ms": None,
            }
            per_target.append(row)
            for b in bmap.values():
                b["targets"] += 1
            continue

        point = rec["point"]
        assert point is not None
        hit = point_in_bbox(point, gt_xyxy)
        dist = center_distance(point, gt_center)
        center_hit = dist <= center_radius + 1e-9
        iou: float | None = None
        iou_hit: bool | None = None
        if rec["bbox_xyxy"] is not None:
            iou = round(bbox_iou(rec["bbox_xyxy"], gt_xyxy), 6)
            iou_hit = iou >= iou_threshold - 1e-9
            ious.append(iou)
            if iou_hit:
                iou_hits += 1
        any_cand: bool | None = None
        if rec["had_candidates"]:
            cand_evaluated += 1
            any_cand = any(point_in_bbox(p, gt_xyxy) for p in rec["candidate_points"])
            if any_cand:
                cand_hits += 1
        lat = rec["latency_ms"]
        if lat is not None:
            lat = max(0.0, float(lat))
            latencies.append(lat)

        if hit:
            hits += 1
        if center_hit:
            center_hits += 1
        distances.append(dist)

        row = {
            **base_row,
            "predicted": True,
            "predicted_by": "top1_candidates" if rec["had_candidates"] else "direct",
            "point": [round(point[0], 3), round(point[1], 3)],
            "point_derived": bool(rec["point_derived"]),
            "pred_bbox_xyxy": [round(v, 3) for v in rec["bbox_xyxy"]] if rec["bbox_xyxy"] is not None else None,
            "hit": bool(hit),
            "center_distance_px": round(dist, 3),
            "center_hit": bool(center_hit),
            "iou": iou,
            "iou_hit": iou_hit,
            "candidate_count": rec["candidate_count"],
            "any_candidate_hit": any_cand,
            "latency_ms": round(lat, 3) if lat is not None else None,
        }
        per_target.append(row)

        for b in bmap.values():
            b["targets"] += 1
            b["predicted"] += 1
            if hit:
                b["top1_hits"] += 1
            if center_hit:
                b["center_hits"] += 1
            b["distances"].append(dist)
            if iou is not None:
                b["ious"].append(iou)

    matched = len(by_id)
    missing = total - matched
    iou_stats = summarize(ious)
    summary: dict[str, Any] = {
        "targets": total,
        "predicted": matched,
        "missing": missing,
        "top1_hits": hits,
        "top1_hit_rate": rate(hits, total),
        "center_hits": center_hits,
        "center_hit_rate": rate(center_hits, total),
        "center_distance_px": summarize(distances, suffix="_px"),
        "iou": {
            "evaluated": len(ious),
            "coverage": rate(len(ious), total),
            "mean": iou_stats["mean"],
            "median": iou_stats["median"],
            "p50": iou_stats["p50"],
            "p95": iou_stats["p95"],
            "min": iou_stats["min"],
            "max": iou_stats["max"],
            "iou_hit_count": iou_hits,
            "iou_hit_rate": rate(iou_hits, len(ious)),
            "iou_hit_rate_all_targets": rate(iou_hits, total),
        },
        "latency_ms": summarize(latencies, suffix="_ms"),
        "candidates": {
            "evaluated": cand_evaluated,
            "any_hit": cand_hits,
            "any_hit_rate": rate(cand_hits, cand_evaluated),
        },
        "by_kind": {k: _finish_bucket(buckets["by_kind"][k]) for k in sorted(buckets["by_kind"])},
        "by_image": {k: _finish_bucket(buckets["by_image"][k]) for k in sorted(buckets["by_image"])},
        "by_text_group": {k: _finish_bucket(buckets["by_text_group"][k]) for k in sorted(buckets["by_text_group"])},
        "by_container": {k: _finish_bucket(buckets["by_container"][k]) for k in sorted(buckets["by_container"])},
    }

    result: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_by": "eval/score_grounding.py",
        "ground_truth": {
            "path": gt_path,
            "name": gt_meta.get("name"),
            "seed": gt_meta.get("seed"),
            "images": gt_meta.get("images"),
            "targets": total,
            "bbox_format": gt_meta.get("bbox_format"),
        },
        "predictions": {
            "path": pred_path,
            "model": pred_meta.get("model"),
            "kind": pred_meta.get("kind"),
            "latency_source": pred_meta.get("latency_source"),
            "seed": pred_meta.get("seed"),
            "note": pred_meta.get("note"),
            "name": pred_meta.get("name"),
            "records": len(records),
            "matched": matched,
            "unknown_target_ids": sorted(set(unknown_ids)),
            "unknown_count": len(unknown_ids),
            "duplicate_records": duplicate_records,
            "invalid_point_records": invalid_point_records,
        },
        "config": {
            "center_hit_radius_px": center_radius,
            "iou_threshold": iou_threshold,
            "pred_bbox_format": pred_meta.get("bbox_format_used", "xywh"),
        },
        "summary": summary,
    }
    if include_per_target:
        result["per_target"] = per_target
    return result


# ---------------------------------------------------------------------------
# 人类可读输出
# ---------------------------------------------------------------------------
def _pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x * 100:.2f}%"


def _n(x: float | None, nd: int = 2) -> str:
    return "n/a" if x is None else f"{x:.{nd}f}"


def _honesty_banner(result: Mapping[str, Any]) -> str | None:
    p = result.get("predictions", {})
    kind = str(p.get("kind") or "").lower()
    model = str(p.get("model") or "")
    low = f"{kind} {model}".lower()
    if "mock" in low or "oracle" in low or "synthetic" in low or "baseline" in low:
        return ("[注意] 本结果来自 MOCK/ORACLE 合成预测基线（非真实模型输出），仅用于验证评分管线；"
                "不可当作任何模型的真实 grounding 成绩。")
    return None


def format_score_summary(result: Mapping[str, Any], *, show_targets: bool = False) -> str:
    """格式化评分结果为多行中文摘要。"""
    s = result["summary"]
    p = result["predictions"]
    gt = result["ground_truth"]
    cfg = result["config"]
    dist = s["center_distance_px"]
    iou = s["iou"]
    lat = s["latency_ms"]
    lines: list[str] = []
    banner = _honesty_banner(result)
    if banner:
        lines.append(banner)
    lines.append("== Grounding 评分结果（eval/score_grounding.py） ==")
    lines.append(
        f"GT: {gt['targets']} 目标 / {gt['images']} 图"
        + (f"（name={gt['name']}, seed={gt['seed']}）" if gt.get("name") or gt.get("seed") is not None else "")
    )
    lines.append(
        f"预测: kind={p.get('kind') or 'unspecified'} | model={p.get('model') or 'unspecified'} | "
        f"latency_source={p.get('latency_source') or 'unspecified'} | 记录 {p['records']} 条"
    )
    lines.append(
        f"top-1 hit (point-in-bbox): {s['top1_hits']}/{s['targets']} = {_pct(s['top1_hit_rate'])}"
        f"   |   center hit (<= {cfg['center_hit_radius_px']:.1f}px): {s['center_hits']}/{s['targets']} = {_pct(s['center_hit_rate'])}"
    )
    lines.append(
        f"center distance(px): n={dist['count']} | mean {_n(dist['mean_px'])} | median {_n(dist['median_px'])} | "
        f"p50 {_n(dist['p50_px'])} | p95 {_n(dist['p95_px'])} | max {_n(dist['max_px'])}"
    )
    lines.append(
        f"IoU: evaluated {iou['evaluated']}/{s['targets']} (coverage {_pct(iou['coverage'])}) | mean {_n(iou['mean'], 3)} | "
        f"median {_n(iou['median'], 3)} | p50 {_n(iou['p50'], 3)} | p95 {_n(iou['p95'], 3)} | "
        f"IoU>={cfg['iou_threshold']:.2f}: {iou['iou_hit_count']}/{iou['evaluated']} = {_pct(iou['iou_hit_rate'])}"
    )
    lines.append(
        f"延迟(ms): n={lat['count']} | mean {_n(lat['mean_ms'], 1)} | median {_n(lat['median_ms'], 1)} | "
        f"p50 {_n(lat['p50_ms'], 1)} | p95 {_n(lat['p95_ms'], 1)} | min {_n(lat['min_ms'], 1)} | max {_n(lat['max_ms'], 1)}"
    )
    lines.append(
        f"覆盖: predicted {s['predicted']}/{s['targets']} | missing {s['missing']} | "
        f"unknown {p['unknown_count']} | duplicate {p['duplicate_records']} | invalid_point {p['invalid_point_records']}"
    )
    if s["candidates"]["evaluated"]:
        lines.append(
            f"候选列表(any-candidate hit): {s['candidates']['any_hit']}/{s['candidates']['evaluated']} = "
            f"{_pct(s['candidates']['any_hit_rate'])}（k 为各记录候选数，不固定）"
        )
    if s["by_kind"]:
        lines.append("按目标类型:")
        for k, v in s["by_kind"].items():
            lines.append(
                f"  {k:<11} n={v['targets']:<3} top1 {v['top1_hits']}/{v['targets']} ({_pct(v['top1_hit_rate'])})"
                f"  center {v['center_hits']}/{v['targets']} ({_pct(v['center_hit_rate'])})"
                f"  mean_dist {_n(v['mean_center_distance_px'])}px  mean_iou {_n(v['mean_iou'], 3)}"
            )
    if s["by_text_group"]:
        lines.append("按是否含文字:")
        for k, v in s["by_text_group"].items():
            lines.append(
                f"  {k:<11} n={v['targets']:<3} top1 {v['top1_hits']}/{v['targets']} ({_pct(v['top1_hit_rate'])})"
                f"  center {v['center_hits']}/{v['targets']} ({_pct(v['center_hit_rate'])})"
                f"  mean_dist {_n(v['mean_center_distance_px'])}px  mean_iou {_n(v['mean_iou'], 3)}"
            )
    if show_targets and result.get("per_target"):
        lines.append("")
        lines.append("逐目标（✓=hit, ✗=miss；dist=center_distance_px；IoU=n/a 表示未给 bbox）:")
        lines.append(f"  {'hit':<4} {'target_id':<44} {'kind':<10} {'dist':>8} {'iou':>7} {'lat_ms':>8}")
        for r in result["per_target"]:
            hit_mark = "✓" if r["hit"] else "✗"
            iou_s = "-" if r["iou"] is None else f"{r['iou']:.3f}"
            dist_s = "-" if r["center_distance_px"] is None else f"{r['center_distance_px']:.1f}"
            lat_s = "-" if r["latency_ms"] is None else f"{r['latency_ms']:.1f}"
            lines.append(f"  {hit_mark:<4} {r['target_id']:<44} {str(r['kind']):<10} {dist_s:>8} {iou_s:>7} {lat_s:>8}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def _build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="eval/score_grounding.py",
        description="落子离线 GUI grounding 评分：point-in-bbox、center hit/distance、IoU、延迟分位数。",
    )
    p.add_argument("--predictions", required=True, help="预测 JSON 文件（schema 见脚本 docstring）")
    p.add_argument("--ground-truth", required=True, help="ground_truth.json 路径")
    p.add_argument("--out", "--json-out", dest="out", default=None, help="将完整评分 JSON 写入该路径")
    p.add_argument("--center-radius", type=float, default=DEFAULT_CENTER_RADIUS,
                   help=f"center hit 半径（px，默认 {DEFAULT_CENTER_RADIUS}）")
    p.add_argument("--iou-threshold", type=float, default=DEFAULT_IOU_THRESHOLD,
                   help=f"IoU 命中阈值（默认 {DEFAULT_IOU_THRESHOLD}）")
    p.add_argument("--pred-bbox-format", choices=VALID_BBOX_FORMATS, default=None,
                   help="预测 bbox 格式（覆盖预测文件里的 bbox_format；默认 xywh）")
    p.add_argument("--show-targets", action="store_true", help="stdout 追加逐目标表格")
    p.add_argument("--print-json", action="store_true", help="stdout 只打印 JSON")
    p.add_argument("--no-per-target", action="store_true", help="JSON 中省略 per_target 明细")
    p.add_argument("--quiet", action="store_true", help="不打印摘要（仅写 --out）")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    try:
        result = score_grounding(
            args.ground_truth,
            args.predictions,
            center_radius=args.center_radius,
            iou_threshold=args.iou_threshold,
            pred_bbox_format=args.pred_bbox_format,
            include_per_target=not args.no_per_target,
        )
    except (FileNotFoundError, ValueError, TypeError, OSError) as exc:
        print(f"[score_grounding] 错误: {exc}", file=sys.stderr)
        return 2

    if args.out:
        out_path = Path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    if args.print_json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif not args.quiet:
        print(format_score_summary(result, show_targets=args.show_targets))
        if args.out:
            print(f"\n[score_grounding] 完整 JSON 已写入: {Path(args.out).resolve()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""快眼性能消融：在相同 6 个合成目标上比较 prompt / max_new_tokens / 置信度 / 输入分辨率 / 量化。

测量口径：
* 每个配置依次对相同的 6 个目标（6 张图各 1 个）调用 ``HFGrounder.ground``，greedy，单请求串行；
* ``latency`` = ``GroundingResult.latency_ms``（端到端 ground()，模型已预热，不含加载）；
* 同一配置内首个目标含 CUDA 首次推理开销，另单列 ``first``；``hit`` 用 synth 基准 GT bbox 闭区间；
* 每个配置新建 HFGrounder 并 ``warmup()``（加载时间单独记录）；4bit 模型同进程复用实例；
* 非量化 bf16 配置单独加载（可能 OOM，失败则如实记录 error，不参与成绩）。

用法（在 luozi 根目录）::

    python research/grounding/run_ablation.py --out research/grounding/results/ablation.json
"""
from __future__ import annotations

import argparse
import json
import math
import statistics
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from grounding.base import make_request  # noqa: E402
from grounding.hf_grounder import BBOX_ONLY_PROMPT, QWEN3VL_PROMPT, TINY_PROMPT, HFGrounder  # noqa: E402
from PIL import Image  # noqa: E402

# 6 个目标：与 pilot 相同（每张图第 1 个），覆盖浅色/深色、文字/纯图标/输入框/链接/图标导航
TARGET_IDS = [
    "light_web_article__nav_finance",
    "dark_web_console__rail_home",
    "light_desktop_files__desktop_projects",
    "dark_web_settings__back_button",
    "light_web_login__account_input",
    "dark_web_modal__modal_close",
]

def pct(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    v = sorted(vals)
    if len(v) == 1:
        return float(v[0])
    k = (len(v) - 1) * p
    f = int(math.floor(k))
    c = min(f + 1, len(v) - 1)
    return float(v[f] + (v[c] - v[f]) * (k - f))


def summarize(vals: list[float]) -> dict[str, Any]:
    if not vals:
        return {"n": 0}
    return {"n": len(vals), "mean": round(statistics.fmean(vals), 1), "min": round(min(vals), 1),
            "p50": round(pct(vals, 0.5) or 0.0, 1), "p95": round(pct(vals, 0.95) or 0.0, 1),
            "max": round(max(vals), 1)}


def gpu_mem(g: HFGrounder) -> dict[str, Any] | None:
    t = getattr(g, "_torch", None)
    try:
        if t is None or not t.cuda.is_available():
            return None
        free, total = t.cuda.mem_get_info()
        return {"total_mib": round(total / 2**20), "free_mib": round(free / 2**20),
                "allocated_mib": round(t.cuda.memory_allocated() / 2**20),
                "reserved_mib": round(t.cuda.memory_reserved() / 2**20),
                "max_allocated_mib": round(t.cuda.max_memory_allocated() / 2**20)}
    except Exception:  # noqa: BLE001
        return None


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default=str(ROOT / "datasets" / "synth_grounding"))
    ap.add_argument("--model-path", default=str(HERE / "models" / "Qwen3-VL-2B-Instruct"))
    ap.add_argument("--out", default=str(HERE / "results" / "ablation.json"))
    args = ap.parse_args()
    ds = Path(args.dataset)
    gt = json.loads((ds / "ground_truth.json").read_text(encoding="utf-8"))
    by_id = {t["id"]: t for t in gt["targets"]}
    targets = []
    for tid in TARGET_IDS:
        t = by_id[tid]
        t = dict(t)
        t["_image"] = Image.open(ds / t["image"]).convert("RGB")
        targets.append(t)
    size = int(gt.get("image_size", [1024, 640])[0]), int(gt.get("image_size", [1024, 640])[1])

    # 每个配置: (name, resized (w,h) or None, prompt or None, max_new_tokens, logprob, quantization, dtype)
    configs: list[dict[str, Any]] = [
        {"name": "A_4bit_labelprompt_64toks_logprob", "resize": None, "prompt": QWEN3VL_PROMPT, "max_new": 64,
         "logprob": True, "quant": "4bit", "dtype": "bfloat16"},
        {"name": "B_4bit_labelprompt_64toks_nologprob", "resize": None, "prompt": QWEN3VL_PROMPT, "max_new": 64,
         "logprob": False, "quant": "4bit", "dtype": "bfloat16"},
        {"name": "C_4bit_bboxonly_64toks_logprob", "resize": None, "prompt": BBOX_ONLY_PROMPT, "max_new": 64,
         "logprob": True, "quant": "4bit", "dtype": "bfloat16"},
        {"name": "D_4bit_bboxonly_32toks_logprob", "resize": None, "prompt": BBOX_ONLY_PROMPT, "max_new": 32,
         "logprob": True, "quant": "4bit", "dtype": "bfloat16"},
        {"name": "E_4bit_bboxonly_24toks_logprob", "resize": None, "prompt": BBOX_ONLY_PROMPT, "max_new": 24,
         "logprob": True, "quant": "4bit", "dtype": "bfloat16"},
        {"name": "F_4bit_bboxonly_32toks_nologprob", "resize": None, "prompt": BBOX_ONLY_PROMPT, "max_new": 32,
         "logprob": False, "quant": "4bit", "dtype": "bfloat16"},
        {"name": "G_4bit_bboxonly_32toks_768x480", "resize": (768, 480), "prompt": BBOX_ONLY_PROMPT, "max_new": 32,
         "logprob": True, "quant": "4bit", "dtype": "bfloat16"},
        {"name": "H_4bit_bboxonly_32toks_640x400", "resize": (640, 400), "prompt": BBOX_ONLY_PROMPT, "max_new": 32,
         "logprob": True, "quant": "4bit", "dtype": "bfloat16"},
        {"name": "I_4bit_bboxonly_32toks_512x320", "resize": (512, 320), "prompt": BBOX_ONLY_PROMPT, "max_new": 32,
         "logprob": True, "quant": "4bit", "dtype": "bfloat16"},
        {"name": "J_4bit_bboxonly_24toks_768x480_nologprob", "resize": (768, 480), "prompt": BBOX_ONLY_PROMPT,
         "max_new": 24, "logprob": False, "quant": "4bit", "dtype": "bfloat16"},
        {"name": "K_4bit_tinyprompt_32toks", "resize": None, "prompt": TINY_PROMPT, "max_new": 32,
         "logprob": True, "quant": "4bit", "dtype": "bfloat16"},
        {"name": "L_bf16_none_bboxonly_32toks", "resize": None, "prompt": BBOX_ONLY_PROMPT, "max_new": 32,
         "logprob": True, "quant": "none", "dtype": "bfloat16"},
    ]
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {"started": datetime.now().isoformat(timespec="seconds"),
                              "targets": TARGET_IDS, "configs": []}
    print(f"targets: {TARGET_IDS}", flush=True)

    # 4bit 配置复用同一个 grounder；量化切换时重载（同进程）
    loaded_key = None
    g: HFGrounder | None = None
    for cfg in configs:
        key = (cfg["quant"], cfg["dtype"])
        entry: dict[str, Any] = {"name": cfg["name"], "config": {k: v for k, v in cfg.items() if k != "name"},
                                 "prompt_kind": ("label" if cfg["prompt"] == QWEN3VL_PROMPT else
                                                 ("bbox_only" if cfg["prompt"] == BBOX_ONLY_PROMPT else "tiny")),
                                 "prompt_chars": None}
        try:
            if key != loaded_key:
                if g is not None:
                    g.close()
                    g = None
                    import gc
                    gc.collect()
                    time.sleep(2)
                g = HFGrounder(args.model_path, device="cuda", quantization=cfg["quant"],
                               dtype=cfg["dtype"], max_new_tokens=cfg["max_new"],
                               use_logprob_confidence=cfg["logprob"],
                               prompt_template=cfg["prompt"])
                w = g.warmup()
                entry["load_ok"] = w.ok
                entry["load_ms"] = round(w.latency_ms, 1)
                entry["load_error"] = w.error
                entry["gpu_after_load"] = gpu_mem(g)
                if not w.ok:
                    raise RuntimeError(w.error or "warmup failed")
                entry["describe"] = g.describe()
                loaded_key = key
            else:
                entry["load_ok"] = True
                entry["load_ms"] = 0.0  # 复用同进程已加载的权重
                entry["load_reused"] = True
                entry["gpu_after_load"] = gpu_mem(g)
            # 同一已加载实例上切换解码/置信度/prompt 参数（单线程消融，无并发）。
            g.max_new_tokens = cfg["max_new"]
            g.use_logprob_confidence = cfg["logprob"]
            g.prompt_template = cfg["prompt"]
            rows: list[dict[str, Any]] = []
            for t in targets:
                img = t["_image"]
                scale = (1.0, 1.0)
                if cfg["resize"] is not None:
                    rw, rh = cfg["resize"]
                    img = t["_image"].resize((rw, rh), Image.BICUBIC)
                    scale = (size[0] / rw, size[1] / rh)
                req = make_request(img, t["instruction"], frame_scale=scale,
                                   request_id=t["id"])
                res = g.ground(req)
                entry["prompt_chars"] = len(g.last_prompt or "")
                x0, y0, x1, y1 = (float(v) for v in t["bbox_xyxy"])
                ok = bool(res.ok and res.x is not None and res.y is not None)
                hit = bool(ok and x0 <= res.x <= x1 and y0 <= res.y <= y1)
                cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
                dist = round(math.hypot(res.x - cx, res.y - cy), 2) if ok else None
                rows.append({"id": t["id"], "ok": ok, "hit": hit, "x": res.x, "y": res.y,
                             "bbox": list(res.bbox) if res.bbox else None, "confidence": res.confidence,
                             "latency_ms": round(res.latency_ms, 1),
                             "infer_ms": round(float(res.extra.get("infer_ms") or 0.0), 1),
                             "generated_tokens": res.extra.get("generated_tokens"),
                             "mean_token_prob": res.extra.get("mean_token_prob"),
                             "confidence_source": res.extra.get("confidence_source"),
                             "parsed_coord_space": res.extra.get("parsed_coord_space"),
                             "coord_source": res.extra.get("coord_source"),
                             "center_distance": dist, "raw": res.raw, "error": res.error})
                print(f"  {cfg['name']}: {t['id']} ok={ok} hit={hit} d={dist} "
                      f"lat={res.latency_ms:.0f}ms gen={res.extra.get('generated_tokens')} "
                      f"conf={res.confidence if res.confidence is None else round(res.confidence,3)}", flush=True)
            entry["rows"] = rows
            entry["hit"] = sum(r["hit"] for r in rows)
            entry["hit_rate"] = round(entry["hit"] / len(rows), 4)
            entry["ok"] = sum(r["ok"] for r in rows)
            dists = [r["center_distance"] for r in rows if r["center_distance"] is not None]
            entry["mean_center_distance"] = round(statistics.fmean(dists), 2) if dists else None
            entry["latency_ms"] = summarize([r["latency_ms"] for r in rows])
            entry["latency_ms_excl_first"] = summarize([r["latency_ms"] for r in rows[1:]])
            entry["generated_tokens"] = summarize(
                [float(r["generated_tokens"]) for r in rows if r["generated_tokens"] is not None])
            entry["confidence_not_none"] = sum(r["confidence"] is not None for r in rows)
            entry["confidence_source"] = sorted({str(r["confidence_source"]) for r in rows})
            entry["errors"] = [r["error"] for r in rows if r["error"]]
            entry["gpu_after"] = gpu_mem(g)
        except Exception as exc:  # noqa: BLE001
            entry["fatal_error"] = f"{type(exc).__name__}: {exc}"
            entry["hit"] = None
            entry["rows"] = entry.get("rows", [])
            print(f"  {cfg['name']}: FATAL {entry['fatal_error']}", flush=True)
            # OOM 后清空显存/重建，避免污染后续配置
            try:
                if g is not None:
                    g.close()
            except Exception:  # noqa: BLE001
                pass
            g = None
            loaded_key = None
            try:
                import torch  # type: ignore
                if torch.cuda.is_available():
                    torch.cuda.empty_cache()
                    torch.cuda.synchronize()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(2)
        report["configs"].append(entry)
        out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    report["finished"] = datetime.now().isoformat(timespec="seconds")
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n===== ABLATION TABLE =====", flush=True)
    print(f"{'config':48s} {'hit':>5s} {'ok':>3s} {'lat_mean':>9s} {'lat_p50':>8s} {'lat_p95':>8s} {'gen_tok':>8s} {'conf':>5s}", flush=True)
    for e in report["configs"]:
        lat = e.get("latency_ms", {})
        gen = e.get("generated_tokens", {})
        print(f"{e['name']:48s} {str(e.get('hit')):>5s} {str(e.get('ok')):>3s} "
              f"{str(lat.get('mean')):>9s} {str(lat.get('p50')):>8s} {str(lat.get('p95')):>8s} "
              f"{str(gen.get('mean')):>8s} {str(e.get('confidence_not_none')):>5s}", flush=True)
    try:
        if g is not None:
            g.close()
    except Exception:  # noqa: BLE001
        pass
    print("report:", out_path, flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())

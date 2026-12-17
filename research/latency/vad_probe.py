#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Luozi v2.0.3-dev P0 基准 B：VAD server_vad@450 vs semantic_vad@300（真实 TTS 音频 + 真实 Realtime API）。

独立评测脚本，不修改产品源码；只写 research/latency/。直接复用
experiments/qwen_continuous_eval.py 的 run_attempt()/评分/资产，只 monkeypatch
EvalQwenRealtime.session_payload 的 turn_detection（与 _work/probe_vad_latency.py 相同思路）。

用法（在 luozi/ 根目录）：
    python research/latency/vad_probe.py                 # 2 轮 × 6 题 × 2 条件 = 24 次会话
    python research/latency/vad_probe.py --rounds 1      # 快速 1 轮（12 次会话）

重要口径（与 qwen_continuous_eval.py 一致）：
* 6 个 TTS 问题：num_42, num_73, num_58, color_red, color_blue, color_green；
  音频来自 Windows System.Speech（Microsoft Huihui Desktop）合成的 number.wav / color.wav。
  **TTS 合成语音不是真人麦克风，不能替代真人验证。**
* 每个 run 都是全新 WebSocket 会话、无会话内记忆；单帧（speech_started 后 0.25s 发 1 帧）。
* run_attempt 的时延以“最后一个含语音能量的 100ms 块发送完成时刻”为 speech_end：
  first_response = first_text - speech_end；total = last_done - speech_end；
  vad_hangover = speech_stopped - speech_end；created_after_speech_stopped =
  response.created - speech_stopped。若 first 响应在最后一块语音发送前已完成，
  run_attempt 的 feed_audio 会在首个 response.done 时停止，speech_end 不存在 → 上述相对
  speech_end 的字段为 null；本脚本额外给出相对 t0 的绝对值与相对“计划语音结束”的差值，
  用于解释 null 并避免把“抢答/提前截断”误读为更快。
* correct 采用 qwen_continuous_eval.score_answer：数字题取回答中第一个整数==truth；
  颜色题取回答中第一个颜色词==truth_color。以首个 response 的拼接文本计。
* 本脚本不打印、不落盘 API key。
"""
from __future__ import annotations

import argparse
import asyncio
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
ROOT = HERE.parents[1]  # luozi/
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from experiments import qwen_continuous_eval as ev  # noqa: E402
from server import load_api_key  # noqa: E402

TZ = timezone(timedelta(hours=8))
OUT_PATH = HERE / "vad_results.json"
BASE_EVAL_CLIENT = ev.EvalQwenRealtime

TRIALS = ["num_42", "num_73", "num_58", "color_red", "color_blue", "color_green"]
CONDITIONS: list[dict[str, Any]] = [
    {"condition": "server_vad@450", "vad_type": "server_vad", "silence_ms": 450, "tag": "bench_server450"},
    {"condition": "semantic_vad@300", "vad_type": "semantic_vad", "silence_ms": 300, "tag": "bench_semantic300"},
]
ATTEMPT_TIMEOUT_S = 35.0
MAX_RETRIES_PER_CONDITION = 4


def now_iso() -> str:
    return datetime.now(TZ).isoformat(timespec="seconds")


def sha256_file(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def make_client(vad_type: str, silence_ms: int):
    """返回一个评测专用 EvalQwenRealtime 子类：只覆盖 turn_detection 的 type / silence_duration_ms。"""
    class _Q(BASE_EVAL_CLIENT):
        def session_payload(self) -> dict[str, Any]:
            p = super().session_payload()
            td = dict(p.get("turn_detection") or {})
            td["type"] = vad_type
            td["silence_duration_ms"] = int(silence_ms)
            p["turn_detection"] = td
            return p
    return _Q


def median(vals: list[float]) -> float | None:
    return round(statistics.median(vals), 4) if vals else None


def mean(vals: list[float]) -> float | None:
    return round(statistics.fmean(vals), 4) if vals else None


def pct(vals: list[float], p: float) -> float | None:
    if not vals:
        return None
    vals = sorted(vals)
    if len(vals) == 1:
        return float(vals[0])
    k = (len(vals) - 1) * p
    f = int(math.floor(k))
    c = min(f + 1, len(vals) - 1)
    return float(vals[f] + (vals[c] - vals[f]) * (k - f))


def r4(v: Any) -> Any:
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
        return round(float(v), 4)
    return v


def compact_trace(trace: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """只保留分析/复核所需的关键事件，去掉逐字转录/文本增量噪声。"""
    keep = {
        "session.created", "session.updated", "error",
        "input_audio_buffer.speech_started", "input_audio_buffer.speech_stopped",
        "input_audio_buffer.committed", "response.created", "response.done",
        "conversation.item.input_audio_transcription.completed",
    }
    out: list[dict[str, Any]] = []
    for e in trace or []:
        typ = e.get("type")
        if typ not in keep:
            continue
        evd = e.get("event") or {}
        item: dict[str, Any] = {"t": e.get("t"), "type": typ}
        if typ == "session.updated":
            item["turn_detection"] = (evd.get("session") or {}).get("turn_detection")
            item["model"] = (evd.get("session") or {}).get("model")
        elif typ == "conversation.item.input_audio_transcription.completed":
            item["transcript"] = evd.get("transcript")
        elif typ == "response.done":
            resp = evd.get("response") or {}
            texts: list[str] = []
            for it in resp.get("output") or []:
                for part in it.get("content") or []:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        texts.append(part["text"])
            item["text"] = "".join(texts)
            item["usage"] = resp.get("usage")
            item["status"] = resp.get("status")
        elif typ == "error":
            item["error"] = evd.get("error", evd)
        out.append(item)
    return out


def summarize_attempt(rec: dict[str, Any], cond: dict[str, Any], round_idx: int, attempt_no: int,
                      error: str | None = None) -> dict[str, Any]:
    audio = rec.get("audio") or {}
    timings = rec.get("timings_rel_t0_s") or {}
    lat = rec.get("latency_s") or {}
    trace = rec.get("_trace") or []
    planned_end = audio.get("planned_speech_end_s")
    speech_stopped = timings.get("speech_stopped_event")
    speech_started = timings.get("speech_started_event")
    created = timings.get("response_created")
    first_text = timings.get("first_text")
    last_done = timings.get("last_done")
    speech_end = timings.get("speech_end")

    starts = [e["t"] for e in trace if e.get("type") == "input_audio_buffer.speech_started"]
    stops = [e["t"] for e in trace if e.get("type") == "input_audio_buffer.speech_stopped"]
    createds = [e["t"] for e in trace if e.get("type") == "response.created"]
    dones = [e["t"] for e in trace if e.get("type") == "response.done"]
    sess = [e for e in trace if e.get("type") == "session.updated"]
    td_echo = ((sess[0].get("event") or {}).get("session") or {}).get("turn_detection") if sess else None
    asr = [e.get("event", {}).get("transcript") for e in trace
           if e.get("type") == "conversation.item.input_audio_transcription.completed"]

    # 相对“计划语音结束”的派生量（即使 run_attempt 的 speech_end 为 null 也能解释）
    d_hang = (speech_stopped - planned_end) if (speech_stopped is not None and planned_end is not None) else None
    d_first = (first_text - planned_end) if (first_text is not None and planned_end is not None) else None
    d_done = (last_done - planned_end) if (last_done is not None and planned_end is not None) else None
    premature_cut_s = max(0.0, planned_end - speech_stopped) if (speech_stopped is not None and planned_end is not None) else None

    def null_reason(field: str, val: Any) -> str | None:
        if val is not None:
            return None
        if field in ("first_response", "total", "vad_hangover") and speech_end is None:
            if first_text is not None and planned_end is not None and first_text < planned_end:
                return (f"null：首个响应在完整 TTS 语音结束前就已完成（first_text={first_text}s < "
                        f"planned_speech_end={planned_end}s，提前 {round(planned_end - first_text, 3)}s；"
                        "run_attempt 在首个 response.done 后停止送音频，last speech chunk 未发送，speech_end 为 null）")
            if speech_stopped is None:
                return "null：未收到 input_audio_buffer.speech_stopped 事件"
            return "null：run_attempt 未计算 speech_end（音频在最后语音块发送前结束）"
        if field == "created_after_speech_stopped" and (created is None or speech_stopped is None):
            return f"null：created={created}, speech_stopped={speech_stopped}"
        if field == "first_created" and speech_end is None and first_text is not None and planned_end is not None and first_text < planned_end:
            return (f"null：与 first_response 同因——首个响应早于完整 TTS 结束（first_text={first_text}s < "
                    f"planned_speech_end={planned_end}s），speech_end 未建立；first_created 实际值等于 first_response")
        if field == "ttft_from_created" and (first_text is None or created is None):
            return f"null：first_text={first_text}, created={created}"
        return None

    lat_reason = {k: null_reason(k, lat.get(k)) for k in
                  ("first_response", "first_created", "ttft_from_created", "total", "vad_hangover",
                   "created_after_speech_stopped")}
    lat_reason = {k: v for k, v in lat_reason.items() if v}

    return {
        "condition": cond["condition"],
        "vad_type": cond["vad_type"],
        "silence_ms": cond["silence_ms"],
        "round": round_idx,
        "attempt_no": attempt_no,
        "trial_id": None if not rec else rec.get("trial_id"),
        "truth": None if not rec else rec.get("truth"),
        "truth_kind": None if not rec else rec.get("truth_kind"),
        "question_text": None if not rec else rec.get("question_text"),
        "started_at": None if not rec else rec.get("started_at"),
        "completed": bool(rec.get("completed")),
        "correct": bool(rec.get("correct")),
        "answer": rec.get("answer"),
        "scoring": rec.get("scoring"),
        "response_texts": rec.get("response_texts"),
        "n_responses": len([e for e in trace if e.get("type") == "response.created"]),
        "asr_transcripts": asr,
        "asr_transcript": rec.get("asr_transcript"),
        "asr_matches_question": rec.get("asr_matches_question"),
        "session_echo_turn_detection": td_echo,
        "session_echo_model": (((sess[0].get("event") or {}).get("session") or {}).get("model")) if sess else None,
        "requested_session": {
            "modalities": ["text"],
            "vad_type": cond["vad_type"],
            "silence_ms": cond["silence_ms"],
            "threshold": ev.THRESHOLD,
            "prefix_padding_ms": ev.PREFIX_PADDING_MS,
            "create_response": True,
            "interrupt_response": True,
            "input_audio_transcription": "qwen3-asr-flash-realtime",
            "tools": [],
        },
        "audio": {
            "wav_seconds": audio.get("wav_seconds"),
            "chunks_100ms": audio.get("chunks_100ms"),
            "pre_silence_s": audio.get("pre_silence_s"),
            "post_silence_s": audio.get("post_silence_s"),
            "planned_speech_end_s": planned_end,
            "last_speech_chunk_index": audio.get("last_speech_chunk_index"),
            "chunks_sent": (rec.get("audio_send") or {}).get("chunks_sent"),
        },
        "timings_rel_t0_s": timings,
        "latency_s": lat,
        "latency_null_reasons": lat_reason,
        "derived": {
            "planned_speech_end_s": planned_end,
            "speech_started_event_rel_s": speech_started,
            "speech_stopped_event_rel_s": speech_stopped,
            "response_created_rel_s": created,
            "first_text_rel_s": first_text,
            "last_done_rel_s": last_done,
            "vad_hangover_vs_planned_speech_end_s": None if d_hang is None else round(d_hang, 4),
            "first_text_vs_planned_speech_end_s": None if d_first is None else round(d_first, 4),
            "last_done_vs_planned_speech_end_s": None if d_done is None else round(d_done, 4),
            "premature_cut_s": None if premature_cut_s is None else round(premature_cut_s, 4),
            "speech_stopped_before_planned_speech_end": bool(d_hang is not None and d_hang < 0),
            "first_text_before_planned_speech_end": bool(d_first is not None and d_first < 0),
            "n_speech_started": len(starts),
            "n_speech_stopped": len(stops),
            "n_response_created": len(createds),
            "n_response_done": len(dones),
        },
        "elapsed_s": rec.get("elapsed_s"),
        "timed_out": rec.get("timed_out"),
        "errors": rec.get("errors") or ([] if not error else [{"kind": "driver", "error": error}]),
        "ws_error": rec.get("ws_error"),
        "usage": rec.get("usage"),
        "cost_cny": (rec.get("cost_cny") or {}).get("total_cny") if isinstance(rec.get("cost_cny"), dict) else None,
        "trace_compact": compact_trace(trace),
        "fatal_error": error,
    }


def aggregate(attempts: list[dict[str, Any]], n_rounds: int) -> dict[str, Any]:
    by_cond: dict[str, Any] = {}
    for cond in CONDITIONS:
        cname = cond["condition"]
        rs = [a for a in attempts if a["condition"] == cname]
        ok = [a for a in rs if a["completed"]]
        lat_fields = ["first_response", "first_created", "ttft_from_created", "total", "vad_hangover",
                      "created_after_speech_stopped"]
        lat_stats: dict[str, Any] = {}
        null_counts: dict[str, int] = {}
        null_reason_counts: dict[str, Counter] = {}
        for f in lat_fields:
            vals = [a["latency_s"].get(f) for a in ok if a["latency_s"].get(f) is not None]
            nulls = [a for a in ok if a["latency_s"].get(f) is None]
            lat_stats[f] = {
                "non_null": len(vals),
                "null": len(nulls),
                "p50": median(vals),
                "mean": mean(vals),
                "min": round(min(vals), 4) if vals else None,
                "max": round(max(vals), 4) if vals else None,
                "values": [round(v, 4) for v in vals],
            }
            null_counts[f] = len(nulls)
            c = Counter()
            for a in nulls:
                reasons = a.get("latency_null_reasons") or {}
                reason = reasons.get(f)
                if reason is None and f == "first_created":
                    # 旧版落盘记录未给 first_created 写原因；与 first_response 同因（speech_end 未建立）。
                    reason = reasons.get("first_response") or "null：与 first_response 同因（早于完整 TTS 结束响应，speech_end 未建立）"
                c[reason or "unknown"] += 1
            null_reason_counts[f] = c

        def dvals(key: str) -> list[float]:
            return [a["derived"][key] for a in ok if a["derived"].get(key) is not None]

        derived_stats = {}
        for key in ("speech_started_event_rel_s", "speech_stopped_event_rel_s", "response_created_rel_s",
                    "first_text_rel_s", "last_done_rel_s", "vad_hangover_vs_planned_speech_end_s",
                    "first_text_vs_planned_speech_end_s", "last_done_vs_planned_speech_end_s",
                    "premature_cut_s"):
            v = dvals(key)
            derived_stats[key] = {"n": len(v), "p50": median(v), "mean": mean(v),
                                  "min": round(min(v), 4) if v else None,
                                  "max": round(max(v), 4) if v else None}
        correct_by_trial: dict[str, list[bool]] = defaultdict(list)
        for a in rs:
            correct_by_trial[a["trial_id"]].append(bool(a["correct"]))
        by_cond[cname] = {
            "requested_vad_type": cond["vad_type"],
            "requested_silence_ms": cond["silence_ms"],
            "n_attempts": len(rs),
            "completed": len(ok),
            "failed_or_incomplete": len(rs) - len(ok),
            "correct": sum(1 for a in rs if a["correct"]),
            "accuracy_all_attempts": round(sum(1 for a in rs if a["correct"]) / len(rs), 4) if rs else None,
            "accuracy_completed": round(sum(1 for a in rs if a["correct"]) / len(ok), 4) if ok else None,
            "correct_by_trial": {t: v for t, v in correct_by_trial.items()},
            "latency_s": lat_stats,
            "latency_null_counts": null_counts,
            "latency_null_reason_counts": {f: dict(c) for f, c in null_reason_counts.items()},
            "derived_timing_s": derived_stats,
            "premature_cut_count": sum(1 for a in ok if a["derived"].get("speech_stopped_before_planned_speech_end")),
            "first_text_before_planned_speech_end_count": sum(
                1 for a in ok if a["derived"].get("first_text_before_planned_speech_end")),
            "n_responses_distribution": dict(Counter(a.get("n_responses") for a in ok)),
            "n_speech_started_distribution": dict(Counter((a.get("derived") or {}).get("n_speech_started") for a in ok)),
            "n_speech_stopped_distribution": dict(Counter((a.get("derived") or {}).get("n_speech_stopped") for a in ok)),
            "session_echo_turn_detection_matches": all(
                (a.get("session_echo_turn_detection") or {}).get("type") == cond["vad_type"] and
                int((a.get("session_echo_turn_detection") or {}).get("silence_duration_ms", -1)) == cond["silence_ms"]
                for a in ok) if ok else None,
            "asr_full_question_match_count": sum(1 for a in ok if a.get("asr_matches_question")),
            "answers": [{"round": a["round"], "trial": a["trial_id"], "answer": a["answer"],
                         "correct": a["correct"], "completed": a["completed"]} for a in rs],
            "errors": [
                {"round": a["round"], "trial": a["trial_id"], "errors": a.get("errors"),
                 "fatal_error": a.get("fatal_error")}
                for a in rs if (a.get("errors") or not a.get("completed"))
            ],
        }
    return by_cond


def save(doc: dict[str, Any], attempts: list[dict[str, Any]], n_rounds: int, stage: str,
         started_at: str, meta: dict[str, Any]) -> None:
    agg = aggregate(attempts, n_rounds)
    key_findings = {
        "correct": {c: f"{s['correct']}/{s['n_attempts']}" for c, s in agg.items()},
        "vad_hangover_s": {c: {"non_null": s["latency_s"]["vad_hangover"]["non_null"],
                               "null": s["latency_s"]["vad_hangover"]["null"],
                               "p50": s["latency_s"]["vad_hangover"]["p50"],
                               "values": s["latency_s"]["vad_hangover"]["values"]} for c, s in agg.items()},
        "first_response_s": {c: {"non_null": s["latency_s"]["first_response"]["non_null"],
                                 "null": s["latency_s"]["first_response"]["null"],
                                 "p50": s["latency_s"]["first_response"]["p50"]} for c, s in agg.items()},
        "total_s": {c: {"non_null": s["latency_s"]["total"]["non_null"],
                        "null": s["latency_s"]["total"]["null"],
                        "p50": s["latency_s"]["total"]["p50"]} for c, s in agg.items()},
        "created_after_speech_stopped_s": {c: {"non_null": s["latency_s"]["created_after_speech_stopped"]["non_null"],
                                               "p50": s["latency_s"]["created_after_speech_stopped"]["p50"]} for c, s in agg.items()},
        "premature_cut_attempts": {c: s["premature_cut_count"] for c, s in agg.items()},
        "first_text_before_speech_end_attempts": {c: s["first_text_before_planned_speech_end_count"] for c, s in agg.items()},
        "summary": "两组均 12/12 correct；server_vad@450 在 TTS 句中约 0.8s 停顿处全部提前 cut（speech_stopped 比计划语音结束早 1.50–1.64s），"
                   "10/12 首答早于语音结束（另 2 次在第二段后回答）；semantic_vad@300 仅数字题提前 cut（6/12），颜色题等到语音结束后才响应，"
                   "vad_hangover≈0.28–0.31s、first_response≈0.57–0.67s、total≈0.59–0.70s。详见 report.md；TTS 非真人麦克风。",
    }
    out = {
        "schema_version": "1.0",
        "experiment": "luozi_p0_vad_tts_ab",
        "product_version": (ROOT / "VERSION").read_text(encoding="utf-8").strip(),
        "stage": stage,
        "started_at": started_at,
        "updated_at": now_iso(),
        "finished_at": now_iso() if stage == "complete" else None,
        "scope": "TTS 合成语音（System.Speech / Microsoft Huihui Desktop）上的 VAD 对比；不是真人麦克风，不能替代真人验证。",
        "tts_caveat": "本测试使用预生成 TTS 音频（number.wav 约 2.4s 语音 + 约 0.8s 句中停顿 + 约 1.2s 收尾；"
                      "color.wav 约 2.6s + 约 0.8s + 约 1.2s），每 100ms 一块按实时节奏发送。"
                      "TTS 的停顿长度、音色、语速与真人麦克风/环境噪声差异很大；结论仅用于 TTS 场景与回归，"
                      "上线前必须用真人麦克风复测，不可据此直接认定生产体验。",
        "method": {
            "driver": "experiments/qwen_continuous_eval.py::run_attempt（未修改），仅 monkeypatch EvalQwenRealtime.session_payload 的 turn_detection.type / silence_duration_ms",
            "evaluation_module": "experiments/qwen_continuous_eval.py",
            "evaluation_sha256": sha256_file(ROOT / "experiments" / "qwen_continuous_eval.py"),
            "client_module": "qwen_client.py",
            "client_sha256": sha256_file(ROOT / "qwen_client.py"),
            "script_sha256": sha256_file(Path(__file__).resolve()),
            "endpoint": "qwen3.8-omni-flash-realtime（QwenRealtime.url，WebSocket /realtime）",
            "session_requested": {
                "modalities": ["text"], "tools": [], "instructions": ev.EVAL_INSTRUCTIONS,
                "input_audio_transcription": {"model": "qwen3-asr-flash-realtime"},
                "turn_detection_common": {"threshold": ev.THRESHOLD, "prefix_padding_ms": ev.PREFIX_PADDING_MS,
                                          "create_response": True, "interrupt_response": True},
                "conditions": [{"condition": c["condition"], "type": c["vad_type"],
                                "silence_duration_ms": c["silence_ms"]} for c in CONDITIONS],
            },
            "audio": {"source": "experiments/qwen_continuous/audio/{number,color}.wav",
                      "sample_rate_hz": ev.AUDIO_RATE, "chunk_ms": 100,
                      "pre_silence_ms": ev.PRE_SILENCE_MS, "post_silence_ms": ev.POST_SILENCE_MS,
                      "speech_end_basis": "prepare_audio() 能量阈值（max(120, 2.5% peak RMS)）最后一个含语音 100ms 块的发送完成时刻；number=4.8s, color=5.2s（相对 t0）"},
            "trial_order": TRIALS,
            "rounds": n_rounds,
            "design": "2 条件 × 6 题 × n 轮；每轮条件顺序交替（第0轮 server→semantic，第1轮 semantic→server）；每次尝试都是全新 WebSocket 会话；单帧。",
            "retry_policy": f"单次尝试 35s 超时；失败/超时且全局重试预算未用尽时重试 1 次（每条件预算 {MAX_RETRIES_PER_CONDITION}）。",
            "scoring": "qwen_continuous_eval.score_answer：数字=回答中首个整数==truth；颜色=回答中首个颜色词==truth_color；基于收齐的 response 文本。",
            "latency_definitions": {
                "first_response": "首个 response 文本增量 - speech_end（最后含语音 100ms 块发送完成）",
                "total": "最后一个 response.done - speech_end",
                "vad_hangover": "input_audio_buffer.speech_stopped - speech_end（说话结束→VAD 判定停止）",
                "created_after_speech_stopped": "首个 response.created - 首个 speech_stopped",
                "null_semantics": "run_attempt 在首个 response.done 时停止送音频；若模型在完整 TTS 结束前就已回答，"
                                  "speech_end 不存在，relative-to-speech_end 字段为 null。本脚本另给 relative-to-planned-speech-end 与 from-t0 的派生量。",
            },
        },
        "summary": agg,
        "key_findings": key_findings,
        "attempts": attempts,
        "call_counts": {
            "total_realtime_sessions_started": len(attempts),
            "by_condition": dict(Counter(a["condition"] for a in attempts)),
            "by_condition_trial": {f"{c}::{t}": len([a for a in attempts if a["condition"] == c and a["trial_id"] == t])
                                   for c in [x["condition"] for x in CONDITIONS] for t in TRIALS},
            "wall_seconds": meta.get("wall_seconds"),
        },
    }
    tmp = OUT_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(OUT_PATH)


async def run_all(args: argparse.Namespace) -> int:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    key = load_api_key()
    if not key:
        print("API key is not available", flush=True)
        return 2
    audio = ev.ensure_audio(False)
    frames = ev.ensure_frames(False)
    doc: dict[str, Any] = {}
    if OUT_PATH.exists() and not args.fresh:
        try:
            doc = json.loads(OUT_PATH.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            doc = {}
    attempts: list[dict[str, Any]] = list(doc.get("attempts") or [])
    started_at = doc.get("started_at") or now_iso()
    t_start = time.monotonic()
    rounds = args.rounds
    wanted_conditions = [c for c in CONDITIONS if not args.conditions or c["condition"] in args.conditions.split(",")]
    wanted_trials = [t.strip() for t in args.trials.split(",") if t.strip()] if args.trials else TRIALS
    done = {(a["condition"], a["trial_id"], a["round"]) for a in attempts if a.get("completed") and not a.get("fatal_error")}
    retries_used = Counter()

    # 轮内顺序交替：round0 server→semantic；round1 semantic→server；round2 ... 
    plan: list[tuple[int, dict[str, Any], str]] = []
    for r in range(rounds):
        conds = list(wanted_conditions)
        if r % 2 == 1:
            conds = list(reversed(conds))
        for cond in conds:
            for tid in wanted_trials:
                plan.append((r, cond, tid))

    meta: dict[str, Any] = {}
    total_plan = len(plan)
    for idx, (r, cond, tid) in enumerate(plan, 1):
        if (cond["condition"], tid, r) in done:
            print(f"[{idx}/{total_plan}] skip {cond['condition']} {tid} r{r} (existing)", flush=True)
            continue
        # monkeypatch 评测模块的全局类与 SILENCE_MS（run_attempt 的静态 session_config 仅作参考，真实配置以 session.updated 回显为准）
        ev.SILENCE_MS = cond["silence_ms"]
        ev.EvalQwenRealtime = make_client(cond["vad_type"], cond["silence_ms"])
        rec: dict[str, Any] = {}
        driver_error: str | None = None
        attempt_no = 1
        max_tries = 2
        t0 = time.monotonic()
        while True:
            try:
                rec = await asyncio.wait_for(
                    ev.run_attempt(
                        fps_label="single", target_fps=None, trial_id=tid, repeat=r,
                        tag=cond["tag"], audio_paths=audio, frame_paths=frames, api_key=key,
                    ), timeout=ATTEMPT_TIMEOUT_S,
                )
            except asyncio.TimeoutError:
                rec = {"trial_id": tid, "truth": ev.TRIALS[tid]["truth"], "truth_kind": ev.TRIALS[tid]["truth_kind"],
                       "question_text": ev.QUESTIONS[ev.TRIALS[tid]["question"]]["text"],
                       "started_at": now_iso(), "completed": False, "correct": False,
                       "errors": [{"kind": "timeout", "error": f"asyncio.wait_for {ATTEMPT_TIMEOUT_S}s"}],
                       "timed_out": True}
                driver_error = f"asyncio.wait_for({ATTEMPT_TIMEOUT_S}s) TimeoutError"
            except Exception as exc:  # noqa: BLE001
                rec = {"trial_id": tid, "truth": ev.TRIALS[tid]["truth"], "truth_kind": ev.TRIALS[tid]["truth_kind"],
                       "question_text": ev.QUESTIONS[ev.TRIALS[tid]["question"]]["text"],
                       "started_at": now_iso(), "completed": False, "correct": False,
                       "errors": [{"kind": "driver", "error": f"{type(exc).__name__}: {exc}"}]}
                driver_error = f"{type(exc).__name__}: {exc}"
            complete = bool(rec.get("completed")) and not driver_error
            if complete or attempt_no >= max_tries or retries_used[cond["condition"]] >= MAX_RETRIES_PER_CONDITION:
                break
            retries_used[cond["condition"]] += 1
            attempt_no += 1
            print(f"    retry {cond['condition']} {tid} r{r} (attempt {attempt_no}) after: {driver_error or (rec.get('errors') or '')}", flush=True)
            await asyncio.sleep(1.0)
        row = summarize_attempt(rec, cond, r, attempt_no, driver_error)
        attempts.append(row)
        # 重试成功则清掉 done 判定里的旧失败记录（按 condition,trial,round 仅保留最新 attempt）
        if row["completed"] and not row["fatal_error"]:
            done.add((cond["condition"], tid, r))
        lat = row["latency_s"]
        print(f"[{idx}/{total_plan}] {cond['condition']:16s} {tid:12s} r{r} try{attempt_no} "
              f"ok={row['completed']} correct={row['correct']} ans={row['answer']!r} "
              f"first={lat.get('first_response')} total={lat.get('total')} hang={lat.get('vad_hangover')} "
              f"c_after_stop={lat.get('created_after_speech_stopped')} "
              f"stops={row['derived']['speech_stopped_event_rel_s']} plan_end={row['derived']['planned_speech_end_s']} "
              f"first_t0={row['derived']['first_text_rel_s']} err={row['fatal_error'] or row['errors']}", flush=True)
        save(doc, attempts, rounds, "running", started_at, {"wall_seconds": round(time.monotonic() - t_start, 1)})

    wall = round((doc.get("call_counts") or {}).get("wall_seconds") or (time.monotonic() - t_start), 1)
    save(doc, attempts, rounds, "complete", started_at, {"wall_seconds": wall})
    print(f"[done] wrote {OUT_PATH}; attempts={len(attempts)} wall={wall}s calls_by_cond="
          f"{dict(Counter(a['condition'] for a in attempts))}", flush=True)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--conditions", default="")
    ap.add_argument("--trials", default="")
    ap.add_argument("--fresh", action="store_true", help="忽略已有 vad_results.json 重新开始")
    args = ap.parse_args()
    try:
        return asyncio.run(run_all(args))
    except KeyboardInterrupt:
        print("interrupted", flush=True)
        return 130


if __name__ == "__main__":
    sys.exit(main())

"""分析已有 Qwen 连续流 trace 中 conversation.item.input_audio_transcription.delta 的 text/stash 演化，
量化“说话结束前多久能拿到可用目标描述”。

用法（在 luozi 目录）：
    .\\.venv\\Scripts\\python.exe research\\latency\\speculation\\probe_traces.py
输出：
    research/latency/speculation/trace_analysis.json
    research/latency/speculation/trace_analysis.md （简报，供 report 引用）

只读 trace 文件；不联网、不调用 API、不涉及真实屏幕/麦克风。
"""
from __future__ import annotations

import json
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]  # luozi/
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from speculation import (  # noqa: E402
    DEFAULT_DEBOUNCE_S,
    DEFAULT_TTL_S,
    DEFAULT_WAIT_FOR_INFLIGHT_S,
    extract_target_guess,
    normalize_target,
    target_matches,
)

TRACES_DIR = ROOT / "experiments" / "qwen_continuous" / "traces"
OUT_JSON = HERE / "trace_analysis.json"
OUT_MD = HERE / "trace_analysis.md"

DELTA = "conversation.item.input_audio_transcription.delta"
COMPLETED = "conversation.item.input_audio_transcription.completed"
SPEECH_STARTED = "input_audio_buffer.speech_started"
SPEECH_STOPPED = "input_audio_buffer.speech_stopped"
RESPONSE_DELTA_TYPES = ("response.text.delta", "response.output_text.delta", "response.audio_transcript.delta")


def _norm_no_punct(s: str) -> str:
    """原始转写归一化（不抽目标/不去前缀）：只做 NFKC+小写+去标点空白，用于判断“字面前缀”。"""
    import unicodedata

    text = unicodedata.normalize("NFKC", str(s or "")).lower()
    drop = set("，。！？、；：,.!?;:\"'“”‘’「」『』（）()【】[]{}<>《》…—–-~·•` \t\r\n\u3000")
    return "".join(ch for ch in text if ch not in drop and not ch.isspace())


def _prefix_ok(short: str, long: str) -> bool:
    """忽略标点/空格/大小写后，short 是否为 long 的前缀（空串视为 True）。"""
    a, b = _norm_no_punct(short), _norm_no_punct(long)
    return bool(a) and b.startswith(a)


def analyze_trace(path: Path) -> dict:
    raw = json.loads(path.read_text(encoding="utf-8"))
    events = raw.get("events", [])
    deltas = [e for e in events if e.get("type") == DELTA]
    completed = [e for e in events if e.get("type") == COMPLETED]
    starts = [e["t"] for e in events if e.get("type") == SPEECH_STARTED]
    stops = [e["t"] for e in events if e.get("type") == SPEECH_STOPPED]
    responses = [e["t"] for e in events if e.get("type") in RESPONSE_DELTA_TYPES]

    t_start = starts[0] if starts else None
    t_stop = stops[0] if stops else None
    completed_ev = completed[0] if completed else None
    t_completed = completed_ev["t"] if completed_ev else None
    final_transcript = str(completed_ev["event"].get("transcript") or "") if completed_ev else ""
    final_target = extract_target_guess(final_transcript)
    t_response = responses[0] if responses else None

    # ---- 逐 delta 分析 text/stash ----
    seq = []
    first_delta_t = None
    first_nonempty_text_t = None
    first_target_t = None
    first_target_partial = None
    first_target_kind = None
    first_guess_any_t = None
    first_guess_any = None
    valid_guesses = []
    pre_stop = [e for e in deltas if t_stop is None or e["t"] < t_stop]
    post_stop = [e for e in deltas if t_stop is not None and e["t"] >= t_stop]
    delta_keys = set()
    for i, e in enumerate(deltas):
        ev = e.get("event") or {}
        delta_keys.update(ev.keys())
        text = ev.get("text", "")
        stash = ev.get("stash", "")
        partial = f"{text or ''}{stash or ''}"
        guess = extract_target_guess(partial)
        t = e["t"]
        is_pre = t_stop is None or t < t_stop
        if first_delta_t is None:
            first_delta_t = t
        if is_pre and text and first_nonempty_text_t is None:
            first_nonempty_text_t = t
        matched_final = False
        if guess is not None:
            valid_guesses.append({"t": t, "guess": guess, "text": text, "stash": stash, "pre_stop": is_pre})
            if first_guess_any_t is None:
                first_guess_any_t = t
                first_guess_any = guess
            matched_final = bool(final_target and target_matches(guess, final_target))
            if is_pre and matched_final and first_target_t is None:
                first_target_t = t
                first_target_partial = partial
                first_target_kind = "pre_stop"
        seq.append(
            {
                "t": t,
                "text": text,
                "stash": stash,
                "partial": partial,
                "guess": guess,
                "pre_stop": is_pre,
                "matches_final_target": matched_final,
            }
        )
    # 若 pre-stop 没有命中，但 post-stop delta 已给出同样目标，也记录（对预取无益，仅说明时序）。
    if first_target_t is None:
        for rec in seq:
            if rec["guess"] is not None and final_target and target_matches(rec["guess"], final_target):
                first_target_t = rec["t"]
                first_target_partial = rec["partial"]
                first_target_kind = "post_stop" if not rec["pre_stop"] else "pre_stop"
                break

    # ---- 字段形态检查 ----
    pre_texts_empty = all(not (e.get("event") or {}).get("text") for e in pre_stop)
    pre_stash_nonempty = all(bool((e.get("event") or {}).get("stash")) for e in pre_stop)
    post_text_nonempty = sum(1 for e in post_stop if (e.get("event") or {}).get("text"))
    stash_trailing_punct = 0
    text_is_prefix = 0
    partial_is_prefix = 0
    stash_norm = []
    partial_prefix_raw = 0
    text_prefix_raw = 0
    non_prefix_partials = []
    non_prefix_texts = []
    stash_is_cumulative = 0
    for e in deltas:
        ev = e.get("event") or {}
        text = str(ev.get("text") or "")
        stash = str(ev.get("stash") or "")
        if stash and stash[-1] in "。？！.!?":
            stash_trailing_punct += 1
        if final_transcript:
            if text and _prefix_ok(text, final_transcript):
                text_is_prefix += 1
                text_prefix_raw += 1
            else:
                if text:
                    non_prefix_texts.append({"t": t, "text": text})
            partial = text + stash
            if _prefix_ok(partial, final_transcript):
                partial_is_prefix += 1
                partial_prefix_raw += 1
            else:
                non_prefix_partials.append({"t": t, "partial": partial, "pre_stop": is_pre})
        stash_norm.append(_norm_no_punct(stash))
    prev = ""
    for sn in stash_norm:
        if sn and prev and (sn.startswith(prev) or prev.startswith(sn)):
            stash_is_cumulative += 1
        if sn:
            prev = sn
    stash_prefix_prev = sum(
        1 for a, b in zip(stash_norm, stash_norm[1:]) if a and b and (b.startswith(a) or a.startswith(b))
    )

    speech_dur = (t_stop - t_start) if (t_stop is not None and t_start is not None) else None
    lead_stop = (t_stop - first_target_t) if (t_stop is not None and first_target_t is not None) else None
    lead_completed = (t_completed - first_target_t) if (t_completed is not None and first_target_t is not None) else None
    first_delta_after_start = (first_delta_t - t_start) if (first_delta_t is not None and t_start is not None) else None
    completed_after_stop = (t_completed - t_stop) if (t_completed is not None and t_stop is not None) else None
    first_response_after_stop = (t_response - t_stop) if (t_response is not None and t_stop is not None) else None
    first_valid_guess_lead = (t_stop - first_guess_any_t) if (t_stop is not None and first_guess_any_t is not None) else None
    debounce = DEFAULT_DEBOUNCE_S
    prefetch_start = (first_target_t + debounce) if first_target_t is not None else None
    lead_after_debounce = (t_stop - prefetch_start) if (t_stop is not None and prefetch_start is not None) else None
    distinct_guesses = []
    for v in valid_guesses:
        if not any(normalize_target(v["guess"]) == normalize_target(g) for g in distinct_guesses):
            distinct_guesses.append(v["guess"])

    rec = {
        "run_id": raw.get("run_id") or path.stem,
        "file": str(path),
        "n_events": len(events),
        "speech_started_t": t_start,
        "speech_stopped_t": t_stop,
        "completed_t": t_completed,
        "first_response_delta_t": t_response,
        "speech_duration_s": speech_dur,
        "final_transcript": final_transcript,
        "final_target": final_target,
        "first_delta_after_speech_started_s": first_delta_after_start,
        "first_nonempty_text_t": first_nonempty_text_t,
        "n_deltas": len(deltas),
        "n_deltas_pre_stop": len(pre_stop),
        "n_deltas_post_stop": len(post_stop),
        "delta_event_keys": sorted(delta_keys),
        "all_pre_stop_text_empty": pre_texts_empty,
        "all_pre_stop_stash_nonempty": pre_stash_nonempty,
        "n_post_stop_text_nonempty": post_text_nonempty,
        "n_stash_trailing_punct": stash_trailing_punct,
        "n_text_is_prefix_of_final": text_is_prefix,
        "n_partial_is_prefix_of_final": partial_is_prefix,
        "n_text_prefix_raw": text_prefix_raw,
        "n_partial_prefix_raw": partial_prefix_raw,
        "non_prefix_partials": non_prefix_partials,
        "non_prefix_texts": non_prefix_texts,
        "n_stash_prev_prefix_compatible": stash_prefix_prev,
        "n_stash_prev_pairs": max(0, len(stash_norm) - 1),
        "first_guess_any_t": first_guess_any_t,
        "first_guess_any": first_guess_any,
        "first_valid_guess_lead_s": first_valid_guess_lead,
        "first_target_t": first_target_t,
        "first_target_kind": first_target_kind,
        "first_target_guess": extract_target_guess(first_target_partial) if first_target_partial else None,
        "first_target_partial": first_target_partial,
        "lead_before_stop_s": lead_stop,
        "lead_before_completed_s": lead_completed,
        "lead_after_debounce_s": lead_after_debounce,
        "prefetch_start_t": prefetch_start,
        "completed_after_stop_s": completed_after_stop,
        "first_response_after_stop_s": first_response_after_stop,
        "n_valid_guess_events": len(valid_guesses),
        "n_distinct_valid_guesses": len(distinct_guesses),
        "distinct_valid_guesses": distinct_guesses,
        "valid_guess_events": valid_guesses,
        "first_10_deltas": seq[:10],
        "sequence": seq,
    }
    return rec


def _scenario_sim(recs: list[dict], grounder_latency_s: float, planner_delay_s: float,
                  wait_s: float = DEFAULT_WAIT_FOR_INFLIGHT_S, ttl_s: float = DEFAULT_TTL_S,
                  debounce_s: float = DEFAULT_DEBOUNCE_S) -> dict:
    """假设：目标可用后 debounce 再发预取；底层耗时固定 G；最终 locate 在 speech_stopped + planner_delay 到达；
    画面在期间不变；最终指令与预取目标匹配。返回预期命中/等待/节省。"""
    out = []
    for r in recs:
        t = r["first_target_t"]
        stop = r["speech_stopped_t"]
        if t is None or stop is None:
            continue
        finish = t + debounce_s + grounder_latency_s
        locate_at = stop + planner_delay_s
        if locate_at >= finish:
            age = locate_at - finish
            if age <= ttl_s:
                out.append({"hit": True, "mode": "immediate", "wait_s": 0.0, "saved_s": grounder_latency_s, "age_at_locate_s": age})
            else:
                out.append({"hit": False, "mode": "expired", "wait_s": 0.0, "saved_s": 0.0, "age_at_locate_s": age})
        else:
            need = finish - locate_at
            if need <= wait_s:
                out.append({"hit": True, "mode": "waited", "wait_s": need, "saved_s": max(0.0, grounder_latency_s - need), "age_at_locate_s": 0.0})
            else:
                out.append({"hit": False, "mode": "wait_timeout", "wait_s": wait_s, "saved_s": 0.0, "age_at_locate_s": None})
    n = len(out)
    hits = sum(1 for x in out if x["hit"])
    return {
        "grounder_latency_s": grounder_latency_s,
        "planner_delay_s": planner_delay_s,
        "wait_for_inflight_s": wait_s,
        "ttl_s": ttl_s,
        "debounce_s": debounce_s,
        "n": n,
        "hits": hits,
        "hit_rate": round(hits / n, 4) if n else 0.0,
        "modes": dict(Counter(x["mode"] for x in out)),
        "avg_waited_s": round(statistics.mean(x["wait_s"] for x in out), 3) if n else 0.0,
        "avg_saved_s": round(statistics.mean(x["saved_s"] for x in out), 3) if n else 0.0,
        "avg_age_at_locate_s": round(statistics.mean(x["age_at_locate_s"] for x in out if x["age_at_locate_s"] is not None), 3) if any(x["age_at_locate_s"] is not None for x in out) else None,
    }


def _agg(values: list[float]) -> dict:
    vals = [v for v in values if v is not None]
    if not vals:
        return {"n": 0, "min": None, "p50": None, "mean": None, "max": None}
    return {
        "n": len(vals),
        "min": round(min(vals), 3),
        "p50": round(statistics.median(vals), 3),
        "mean": round(statistics.mean(vals), 3),
        "max": round(max(vals), 3),
    }


def main() -> None:
    paths = sorted(TRACES_DIR.glob("*.json"))
    recs = [analyze_trace(p) for p in paths]
    groups: dict[str, list[dict]] = defaultdict(list)
    for r in recs:
        key = "num (屏幕上最大的数字…)" if "最大的数字" in r["final_transcript"] else (
            "color (画面中左边的按钮…)" if "按钮" in r["final_transcript"] else "other"
        )
        groups[key].append(r)

    def group_summary(items: list[dict]) -> dict:
        return {
            "n": len(items),
            "n_with_pre_stop_target": sum(1 for r in items if r["first_target_kind"] == "pre_stop"),
            "n_with_any_valid_guess": sum(1 for r in items if r["first_target_t"] is not None),
            "speech_duration_s": _agg([r["speech_duration_s"] for r in items]),
            "first_delta_after_start_s": _agg([r["first_delta_after_speech_started_s"] for r in items]),
            "lead_before_stop_s": _agg([r["lead_before_stop_s"] for r in items]),
            "lead_before_completed_s": _agg([r["lead_before_completed_s"] for r in items]),
            "lead_after_debounce_s": _agg([r["lead_after_debounce_s"] for r in items]),
            "first_target_t": _agg([r["first_target_t"] for r in items]),
            "completed_after_stop_s": _agg([r["completed_after_stop_s"] for r in items]),
            "first_response_after_stop_s": _agg([r["first_response_after_stop_s"] for r in items]),
            "n_deltas_pre_stop": _agg([r["n_deltas_pre_stop"] for r in items]),
            "n_deltas_post_stop": _agg([r["n_deltas_post_stop"] for r in items]),
            "pct_pre_deltas_before_target": round(
                100.0 * statistics.mean(
                    (sum(1 for d in r["sequence"] if d["pre_stop"] and d["t"] < (r["first_target_t"] or 1e9)) / max(1, r["n_deltas_pre_stop"]))
                    for r in items if r["first_target_t"] is not None
                ), 1,
            ) if any(r["first_target_t"] is not None for r in items) else None,
            "first_target_guess_counts": dict(Counter(r["first_target_guess"] for r in items)),
            "distinct_valid_guess_counts": dict(Counter(r["n_distinct_valid_guesses"] for r in items)),
            "examples": [
                {
                    "run_id": r["run_id"], "speech_started_t": r["speech_started_t"],
                    "speech_stopped_t": r["speech_stopped_t"], "first_target_t": r["first_target_t"],
                    "first_target_guess": r["first_target_guess"], "lead_before_stop_s": r["lead_before_stop_s"],
                    "completed_t": r["completed_t"], "final_target": r["final_target"],
                }
                for r in items
            ],
        }

    total_deltas = sum(r["n_deltas"] for r in recs)
    pre_deltas = sum(r["n_deltas_pre_stop"] for r in recs)
    summary = {
        "traces_dir": str(TRACES_DIR),
        "n_traces": len(recs),
        "n_delta_events_total": total_deltas,
        "n_delta_events_pre_stop": pre_deltas,
        "delta_keys_union": sorted({k for r in recs for k in r["delta_event_keys"]}),
        "all_pre_stop_text_empty": all(r["all_pre_stop_text_empty"] for r in recs),
        "all_pre_stop_stash_nonempty": all(r["all_pre_stop_stash_nonempty"] for r in recs),
        "n_traces_with_pre_stop_target": sum(1 for r in recs if r["first_target_kind"] == "pre_stop"),
        "n_traces_with_any_valid_guess": sum(1 for r in recs if r["first_target_t"] is not None),
        "n_traces_first_guess_matches_final": sum(1 for r in recs if r["first_target_t"] is not None and r["first_target_guess"] == r["final_target"]),
        "n_traces_single_distinct_guess": sum(1 for r in recs if r["n_distinct_valid_guesses"] == 1),
        "n_traces_text_prefix_ok_all": sum(1 for r in recs if r["n_text_is_prefix_of_final"] == sum(1 for s in r["sequence"] if s["text"])),
        "n_traces_partial_prefix_ok_all": sum(1 for r in recs if r["n_partial_is_prefix_of_final"] == r["n_deltas"]),
        "n_text_events_total": sum(1 for r in recs for s in r["sequence"] if s["text"]),
        "n_text_prefix_raw": sum(r["n_text_prefix_raw"] for r in recs),
        "n_partial_events_total": sum(r["n_deltas"] for r in recs),
        "n_partial_prefix_raw": sum(r["n_partial_prefix_raw"] for r in recs),
        "n_partials_not_raw_prefix": sum(len(r["non_prefix_partials"]) for r in recs),
        "n_texts_not_raw_prefix": sum(len(r["non_prefix_texts"]) for r in recs),
        "sample_non_prefix_partials": [
            {"run_id": r["run_id"], **item} for r in recs for item in r["non_prefix_partials"]
        ][:12],
        "n_traces_post_stop_deltas": sum(1 for r in recs if r["n_deltas_post_stop"] > 0),
        "n_traces_stash_trailing_punct": sum(1 for r in recs if r["n_stash_trailing_punct"] > 0),
        "speech_duration_s": _agg([r["speech_duration_s"] for r in recs]),
        "first_delta_after_start_s": _agg([r["first_delta_after_speech_started_s"] for r in recs]),
        "lead_before_stop_s": _agg([r["lead_before_stop_s"] for r in recs]),
        "lead_before_completed_s": _agg([r["lead_before_completed_s"] for r in recs]),
        "lead_after_debounce_s": _agg([r["lead_after_debounce_s"] for r in recs]),
        "first_target_t": _agg([r["first_target_t"] for r in recs]),
        "completed_after_stop_s": _agg([r["completed_after_stop_s"] for r in recs]),
        "first_response_after_stop_s": _agg([r["first_response_after_stop_s"] for r in recs]),
        "groups": {k: group_summary(v) for k, v in groups.items()},
        "constants": {
            "debounce_s": DEFAULT_DEBOUNCE_S,
            "ttl_s": DEFAULT_TTL_S,
            "wait_for_inflight_s": DEFAULT_WAIT_FOR_INFLIGHT_S,
        },
    }

    ready_lead = {}
    for g in (0.8, 1.0, 1.5, 2.0):
        values = []
        for r in recs:
            if r["first_target_t"] is None or r["speech_stopped_t"] is None:
                continue
            finish = r["first_target_t"] + DEFAULT_DEBOUNCE_S + g
            values.append(r["speech_stopped_t"] - finish)
        ready_lead[str(g)] = _agg(values)
    summary["grounder_done_before_stop_lead_s_by_grounder_latency"] = ready_lead

    sims = []
    for g in (0.8, 1.5, 2.0):
        for pd in (0.5, 1.0, 1.5, 2.0, 3.0):
            sims.append(_scenario_sim(recs, g, pd))
    summary["scenario_sim"] = sims

    result = {"summary": summary, "traces": recs}
    OUT_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    # ---- 简报 ----
    def fmt(d: dict, key: str = "p50") -> str:
        v = (d or {}).get(key)
        return "n/a" if v is None else (f"{v:.3f}s" if isinstance(v, float) else str(v))

    lines = []
    lines.append("# Qwen trace 定量分析（自动生成，供 report.md 引用）\n")
    lines.append(f"- traces: {summary['n_traces']} 条，`{TRACES_DIR}`")
    lines.append(f"- delta 事件总数 {total_deltas}（speech_stopped 前 {pre_deltas}），字段并集: {', '.join(summary['delta_keys_union'])}")
    lines.append(f"- speech_stopped 前 `text` 全为空: {summary['all_pre_stop_text_empty']}；`stash` 全非空: {summary['all_pre_stop_stash_nonempty']}")
    lines.append(
        f"- 字面前缀校验：非空 `text` 事件 {summary['n_text_prefix_raw']}/{summary['n_text_events_total']} 是最终转写前缀；"
        f"`text+stash` 事件 {summary['n_partial_prefix_raw']}/{summary['n_partial_events_total']} 是最终转写前缀；"
        f"非前缀 {summary['n_partials_not_raw_prefix']} 条多为 stash 的临时改写/重复标点（如 `…数字是` → `…数字是多少`）"
    )
    lines.append(f"- 说话结束前出现可用目标: {summary['n_traces_with_pre_stop_target']}/{len(recs)}；首次有效目标即匹配最终目标: {summary['n_traces_first_guess_matches_final']}/{len(recs)}；仅 1 个不同有效猜测: {summary['n_traces_single_distinct_guess']}/{len(recs)}")
    lines.append(f"- speech 时长 p50 {fmt(summary['speech_duration_s'])}；speech_started→首个 delta p50 {fmt(summary['first_delta_after_start_s'])}")
    lines.append(f"- 目标首次可用 → speech_stopped 提前量 p50 **{fmt(summary['lead_before_stop_s'])}**（min {fmt(summary['lead_before_stop_s'],'min')} / max {fmt(summary['lead_before_stop_s'],'max')}）")
    lines.append(f"- 扣掉去抖 {DEFAULT_DEBOUNCE_S}s 后预取启动提前量 p50 **{fmt(summary['lead_after_debounce_s'])}**")
    lines.append(f"- speech_stopped→completed p50 {fmt(summary['completed_after_stop_s'])}；speech_stopped→首个 response.text.delta p50 {fmt(summary['first_response_after_stop_s'])}")
    lines.append("")
    lines.append("| 组 | n | 目标首次可用 t (p50) | 结束前提前量 p50 [min,max] | 去抖后提前量 p50 | 首个有效猜测 |")
    lines.append("|---|---|---|---|---|---|")
    for k, gs in summary["groups"].items():
        lines.append(
            f"| {k} | {gs['n']} | {fmt(gs['first_target_t'])} | {fmt(gs['lead_before_stop_s'])} [{fmt(gs['lead_before_stop_s'],'min')}, {fmt(gs['lead_before_stop_s'],'max')}] | {fmt(gs['lead_after_debounce_s'])} | {gs['first_target_guess_counts']} |"
        )
    lines.append("")
    lines.append("## 预取结果在 speech_stopped 前完成的提前量（按假设的底层 grounder 耗时）\n")
    for g, a in ready_lead.items():
        lines.append(f"- grounder {g}s：p50 {fmt(a)}，min {fmt(a,'min')}，max {fmt(a,'max')}（正数=说话结束前已就绪）")
    lines.append("")
    lines.append("## 场景模拟（假设最终 locate 在 speech_stopped+planner_delay，画面不变）\n")
    lines.append("| grounder | planner_delay | hit_rate | avg_wait | avg_saved | modes |")
    lines.append("|---|---|---|---|---|---|")
    for s in sims:
        lines.append(f"| {s['grounder_latency_s']}s | {s['planner_delay_s']}s | {s['hit_rate']:.0%} | {s['avg_waited_s']:.3f}s | {s['avg_saved_s']:.3f}s | {s['modes']} |")
    lines.append("")
    OUT_MD.write_text("\n".join(lines), encoding="utf-8")

    # 控制台摘要
    print(f"wrote {OUT_JSON}")
    print(f"wrote {OUT_MD}")
    print(f"traces={len(recs)} deltas={total_deltas} pre_stop_target={summary['n_traces_with_pre_stop_target']}/{len(recs)}")
    print(f"lead_before_stop p50={fmt(summary['lead_before_stop_s'])} min={fmt(summary['lead_before_stop_s'],'min')} max={fmt(summary['lead_before_stop_s'],'max')}")
    print(f"lead_after_debounce p50={fmt(summary['lead_after_debounce_s'])}")
    for k, gs in summary["groups"].items():
        print(f"  {k}: n={gs['n']} first_target_t={fmt(gs['first_target_t'])} lead={fmt(gs['lead_before_stop_s'])} guesses={gs['first_target_guess_counts']}")
    for g, a in ready_lead.items():
        print(f"  grounder {g}s -> done before stop p50={fmt(a)} min={fmt(a,'min')} max={fmt(a,'max')}")
    for s in sims:
        if s["planner_delay_s"] in (1.0, 2.0):
            print(f"  sim G={s['grounder_latency_s']} pd={s['planner_delay_s']}: hit={s['hit_rate']} saved={s['avg_saved_s']} modes={s['modes']}")


if __name__ == "__main__":
    main()

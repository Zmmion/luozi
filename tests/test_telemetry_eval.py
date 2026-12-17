#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""落子 v2.0 遥测 / 指标 / 合成 grounding 基准 / 评分器 的单元与集成测试。

运行（在 luozi/ 目录下，使用项目 venv 的 Python；不需要 pytest）::

    python -m unittest discover -s tests -p "test_telemetry_eval.py" -v
    # 或
    python tests/test_telemetry_eval.py -v

覆盖：
    1) telemetry.TelemetryRecorder：默认 no-op、append、字段 schema、task/root 上下文、同步/异步
       timer 与装饰器、异常记录并 re-raise、线程/协程隔离、密钥与音频脱敏、写失败不致命、模块级
       configure/环境变量。
    2) eval.metrics：分位数/摘要、任务成功率、false-success 细分、grounding top-1/center hit、
       延迟 by_kind/by_stage/by_action、claim/verify 覆盖、非法行与目录加载、CLI、样例 traces 回归。
    3) 合成基准：完整性（6 图×1024×640、76 目标、27 个无文字图标、bbox 两两不重叠、坐标自洽、
       裁剪区确有可见内容）、固定 seed 逐字节复现、数据集/README 与生成器同步。
    4) eval.score_grounding：point-in-bbox 边界、center hit 半径边界、IoU、bbox-only 推导、
       xyxy 格式、候选列表 top-k、映射写法、缺失/重复/未知、CLI、oracle=100%、mock 非零且非满分、
       提交的 examples/results 与当前代码一致。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import telemetry  # noqa: E402
from telemetry import TelemetryRecorder, TimerHandle, sanitize  # noqa: E402
from eval import metrics as metrics_mod  # noqa: E402
from eval import score_grounding as sg  # noqa: E402
from eval._stats import percentile, rate, summarize  # noqa: E402
from eval.make_mock_predictions import build_mock_predictions, build_oracle_predictions  # noqa: E402
from experiments import make_synth_benchmark as bench  # noqa: E402
from PIL import Image, ImageStat  # noqa: E402

DATASET_DIR = ROOT / "datasets" / "synth_grounding"
GT_PATH = DATASET_DIR / "ground_truth.json"
EXAMPLES_DIR = ROOT / "eval" / "examples"
RESULTS_DIR = ROOT / "eval" / "results"
SAMPLE_TRACES = EXAMPLES_DIR / "sample_traces.jsonl"


# ---------------------------------------------------------------------------
# 通用测试工具
# ---------------------------------------------------------------------------
class FakeClock:
    """按顺序返回预设时间戳的假时钟（用完后重复最后一个值）。"""

    def __init__(self, *values: float) -> None:
        self.values = list(values)
        self.i = 0

    def __call__(self) -> float:
        if not self.values:
            return 0.0
        if self.i < len(self.values):
            v = self.values[self.i]
            self.i += 1
            return v
        return self.values[-1]


def read_jsonl(path: Path) -> list[dict]:
    rows = []
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def run_cli(args: list, *, timeout: int = 180) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    return subprocess.run(
        [sys.executable, *[str(a) for a in args]],
        cwd=str(ROOT), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout,
    )


class TempDirMixin:
    def setUp(self) -> None:
        super().setUp()  # type: ignore[misc]
        self._tmp = tempfile.mkdtemp(prefix="luozi_eval_test_")
        self.tmp = Path(self._tmp)

    def tearDown(self) -> None:
        shutil.rmtree(self._tmp, ignore_errors=True)
        super().tearDown()  # type: ignore[misc]


# ===========================================================================
# 1) telemetry
# ===========================================================================
class TestTelemetryRecorder(TempDirMixin, unittest.TestCase):
    def test_01_default_module_recorder_is_disabled_noop(self) -> None:
        telemetry.reset_recorder()
        rec = telemetry.get_recorder()
        self.assertFalse(rec.enabled)
        self.assertIsNone(rec.path)
        self.assertFalse(telemetry.emit("task_start", task_id="t1"))
        with telemetry.timer("ground", stage="locate") as h:
            h.extra["target_id"] = "x"
            h.mark_failure("ignored in no-op mode")
        self.assertFalse(telemetry.emit("task_end", task_id="t1", success=True, latency_ms=12.5))
        self.assertEqual(rec.stats["written"], 0)
        self.assertEqual(rec.stats["errors"], 0)
        self.assertFalse(rec.emit("x"))
        self.assertIsInstance(h, TimerHandle)

    def test_02_default_constructor_disabled_and_explicit_false_creates_nothing(self) -> None:
        rec = TelemetryRecorder()
        self.assertFalse(rec.enabled)
        self.assertFalse(rec.emit("event", task_id="t"))
        with rec.timer("ground", stage="locate"):
            pass
        self.assertEqual(rec.stats["written"], 0)

        path = self.tmp / "never" / "trace.jsonl"
        rec2 = TelemetryRecorder(path, enabled=False)
        self.assertFalse(rec2.enabled)
        self.assertFalse(rec2.emit("event", task_id="t"))
        self.assertFalse(path.exists())
        self.assertFalse(path.parent.exists())

        with self.assertRaises(ValueError):
            TelemetryRecorder(None, enabled=True)

    def test_03_emit_schema_append_and_rounding(self) -> None:
        path = self.tmp / "nested" / "deep" / "trace.jsonl"
        rec = TelemetryRecorder(path)
        self.assertTrue(rec.enabled)
        self.assertTrue(rec.emit("task_start", task_id="t1", stage="intake", route="local", success=True,
                                 extra={"n": 1}))
        self.assertTrue(rec.emit("action", task_id="t1", root="root-1", stage="execute", action="click",
                                 route="vision", success=True, latency_ms=12.3456, error=None,
                                 extra={"target_id": "btn", "ok": True}))
        self.assertTrue(rec.emit("task_end", task_id="t1", success=True))
        rows = read_jsonl(path)
        self.assertEqual(len(rows), 3)
        self.assertEqual([r["seq"] for r in rows], [1, 2, 3])
        for r in rows:
            for field in telemetry.CORE_FIELDS:
                self.assertIn(field, r, f"missing core field {field}")
            self.assertEqual(r["schema_version"], "1.0")
            self.assertRegex(r["ts"], r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$")
            self.assertIsInstance(r["ts_ms"], int)
            self.assertIsInstance(r["extra"], dict)
        first, second, third = rows
        self.assertEqual(first["kind"], "task_start")
        self.assertEqual(first["stage"], "intake")
        self.assertEqual(first["route"], "local")
        self.assertIs(first["success"], True)
        self.assertIsNone(first["latency_ms"])
        self.assertIsNone(first["error"])
        self.assertEqual(first["extra"], {"n": 1})
        self.assertEqual(first["root"], "t1")
        self.assertEqual(third["root"], "t1")
        self.assertEqual(second["kind"], "action")
        self.assertEqual(second["root"], "root-1")
        self.assertEqual(second["action"], "click")
        self.assertEqual(second["latency_ms"], 12.346)
        self.assertEqual(second["extra"], {"target_id": "btn", "ok": True})
        self.assertIsNone(third["latency_ms"])

        # 新 recorder 追加写入同一路径：不覆盖旧内容，seq 从 1 重新开始
        rec2 = TelemetryRecorder(path)
        rec2.emit("task_end", task_id="t2", success=True)
        rows2 = read_jsonl(path)
        self.assertEqual(len(rows2), 4)
        self.assertEqual(rows2[:3], rows)
        self.assertEqual(rows2[3]["task_id"], "t2")
        self.assertEqual(rows2[3]["seq"], 1)
        self.assertEqual(rec.stats["written"], 3)
        self.assertEqual(rec2.stats["written"], 1)

    def test_04_task_scope_root_nesting_and_explicit_override(self) -> None:
        path = self.tmp / "trace.jsonl"
        rec = TelemetryRecorder(path)
        rec.emit("orphan")  # 无 task scope：task_id/root = null
        with rec.task_scope("t1", root="root-A"):
            self.assertEqual(telemetry.current_task_id(), "t1")
            self.assertEqual(telemetry.current_root_id(), "root-A")
            rec.emit("task_start", stage="intake")
            with rec.task_scope("t1-sub"):
                self.assertEqual(telemetry.current_task_id(), "t1-sub")
                rec.emit("sub_step", stage="plan")
            rec.emit("task_end", task_id="explicit-task", root="root-B", success=True)
        self.assertIsNone(telemetry.current_task_id())
        rec.emit("after_scope")
        rows = read_jsonl(path)
        self.assertEqual([(r["task_id"], r["root"]) for r in rows], [
            (None, None),
            ("t1", "root-A"),
            ("t1-sub", "root-A"),
            ("explicit-task", "root-B"),
            (None, None),
        ])

    def test_05_timer_sync_measures_latency_and_merges_extra(self) -> None:
        path = self.tmp / "trace.jsonl"
        clock = FakeClock(10.0, 10.25)
        rec = TelemetryRecorder(path, clock=clock)
        with rec.task_scope("t-timer"):
            with rec.timer("ground", stage="locate", action="click", route="vision",
                           extra={"static": 1}) as h:
                h.extra["target_id"] = "light_web_article__search_button"
                h.extra["center_hit"] = True
                self.assertIsNone(h.latency_ms)
        self.assertEqual(h.latency_ms, 250.0)
        rows = read_jsonl(path)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["kind"], "ground")
        self.assertEqual(r["task_id"], "t-timer")
        self.assertEqual(r["root"], "t-timer")
        self.assertEqual(r["stage"], "locate")
        self.assertEqual(r["action"], "click")
        self.assertEqual(r["route"], "vision")
        self.assertIs(r["success"], True)
        self.assertEqual(r["latency_ms"], 250.0)
        self.assertIsNone(r["error"])
        self.assertEqual(r["extra"], {"static": 1, "target_id": "light_web_article__search_button",
                                      "center_hit": True})

    def test_06_timer_handle_can_mark_failure_without_exception(self) -> None:
        path = self.tmp / "trace.jsonl"
        rec = TelemetryRecorder(path, clock=FakeClock(5.0, 5.1, 7.0, 7.05))
        with rec.timer("action", stage="execute") as h:
            h.success = False
            h.error = "element not found"
        with rec.timer("ground", stage="locate") as h2:
            h2.mark_failure("low confidence")
        rows = read_jsonl(path)
        self.assertEqual(len(rows), 2)
        self.assertIs(rows[0]["success"], False)
        self.assertEqual(rows[0]["error"], "element not found")
        self.assertEqual(rows[0]["latency_ms"], 100.0)
        self.assertIs(rows[1]["success"], False)
        self.assertEqual(rows[1]["error"], "low confidence")
        self.assertEqual(rows[1]["latency_ms"], 50.0)

    def test_07_timer_records_exception_redacts_and_reraises(self) -> None:
        path = self.tmp / "trace.jsonl"
        rec = TelemetryRecorder(path, clock=FakeClock(1.0, 1.05))
        secret = "sk-abcdef1234567890"
        with self.assertRaises(RuntimeError) as ctx:
            with rec.timer("action", stage="execute", action="click") as h:
                raise RuntimeError(f"boom api_key={secret}")
        self.assertIn("boom", str(ctx.exception))
        self.assertIn(secret, str(ctx.exception))  # 调用方拿到的原始异常不被改写
        rows = read_jsonl(path)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertIs(r["success"], False)
        self.assertEqual(r["latency_ms"], 50.0)
        self.assertIn("RuntimeError: boom", r["error"])
        self.assertIn("[REDACTED]", r["error"])
        raw = path.read_text(encoding="utf-8")
        self.assertNotIn(secret, raw)
        self.assertEqual(h.latency_ms, 50.0)

    def test_08_timed_decorator_sync_async_and_exceptions(self) -> None:
        path = self.tmp / "trace.jsonl"
        clock = FakeClock(0.0, 0.02, 0.1, 0.11, 1.0, 1.005, 2.0, 2.05)
        rec = TelemetryRecorder(path, clock=clock)

        @rec.timed("model_call", stage="plan", action="propose_plan", route="realtime")
        def sync_ok(x: int) -> int:
            """sync doc"""
            return x * 2

        @rec.timed("model_call", stage="plan", action="propose_plan", route="realtime")
        async def async_ok(x: int) -> int:
            await asyncio.sleep(0)
            return x + 1

        @rec.timed("action", stage="execute", action="click")
        def sync_fail() -> None:
            raise ValueError("bad click")

        @rec.timed("action", stage="execute", action="click")
        async def async_fail() -> None:
            await asyncio.sleep(0)
            raise KeyError("missing")

        self.assertEqual(sync_ok(21), 42)
        self.assertEqual(sync_ok.__name__, "sync_ok")
        self.assertEqual(sync_ok.__doc__, "sync doc")
        self.assertEqual(asyncio.run(async_ok(41)), 42)
        self.assertEqual(async_ok.__name__, "async_ok")
        with self.assertRaises(ValueError):
            sync_fail()
        with self.assertRaises(KeyError):
            asyncio.run(async_fail())

        rows = read_jsonl(path)
        self.assertEqual(len(rows), 4)
        self.assertEqual([(r["kind"], r["stage"], r["action"]) for r in rows], [
            ("model_call", "plan", "propose_plan"),
            ("model_call", "plan", "propose_plan"),
            ("action", "execute", "click"),
            ("action", "execute", "click"),
        ])
        self.assertEqual([r["latency_ms"] for r in rows], [20.0, 10.0, 5.0, 50.0])
        self.assertEqual([r["success"] for r in rows], [True, True, False, False])
        self.assertEqual(rows[0]["route"], "realtime")
        self.assertIn("ValueError: bad click", rows[2]["error"])
        self.assertIn("KeyError: 'missing'", rows[3]["error"])
        self.assertTrue(all(r["task_id"] is None for r in rows))

    def test_09_async_task_scope_isolation_and_atimer(self) -> None:
        path = self.tmp / "trace.jsonl"
        rec = TelemetryRecorder(path)

        async def worker(name: str, delay: float) -> None:
            with rec.task_scope(name):
                await asyncio.sleep(delay)
                rec.emit("tick", stage="async", route="vision")
                async with rec.timer("ground", stage="locate", action="click", route="vision") as h:
                    h.extra["target_id"] = f"target-{name}"
                    await asyncio.sleep(0.005)

        async def main() -> None:
            await asyncio.gather(worker("A", 0.005), worker("B", 0.01), worker("C", 0.001))

        asyncio.run(main())
        rows = read_jsonl(path)
        self.assertEqual(len(rows), 6)
        ticks = [r for r in rows if r["kind"] == "tick"]
        grounds = [r for r in rows if r["kind"] == "ground"]
        self.assertEqual(sorted(r["task_id"] for r in ticks), ["A", "B", "C"])
        self.assertEqual(sorted(r["task_id"] for r in grounds), ["A", "B", "C"])
        for r in grounds:
            self.assertEqual(r["extra"]["target_id"], f"target-{r['task_id']}")
            self.assertIs(r["success"], True)
            self.assertGreater(r["latency_ms"], 0.0)
            self.assertLess(r["latency_ms"], 5000.0)

    def test_10_thread_safety_and_per_thread_task_scope(self) -> None:
        path = self.tmp / "trace.jsonl"
        rec = TelemetryRecorder(path)
        n_threads, n_each = 8, 25
        errors: list[BaseException] = []

        def worker(tid: int) -> None:
            try:
                with rec.task_scope(f"thread-{tid}"):
                    for j in range(n_each):
                        ok = rec.emit("step", stage="execute", action="click", route="vision",
                                      success=(j % 2 == 0), latency_ms=float(tid * 100 + j),
                                      extra={"tid": tid, "j": j})
                        if not ok:
                            raise RuntimeError("emit returned False")
            except BaseException as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(n_threads)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertFalse(any(t.is_alive() for t in threads))
        self.assertEqual(errors, [])
        rows = read_jsonl(path)
        self.assertEqual(len(rows), n_threads * n_each)
        self.assertEqual(sorted(r["seq"] for r in rows), list(range(1, n_threads * n_each + 1)))
        self.assertEqual(rec.stats["written"], n_threads * n_each)
        self.assertEqual(rec.stats["errors"], 0)
        by_task: dict[str, list[dict]] = {}
        for r in rows:
            by_task.setdefault(r["task_id"], []).append(r)
        self.assertEqual(set(by_task), {f"thread-{i}" for i in range(n_threads)})
        for tid, rs in by_task.items():
            self.assertEqual(len(rs), n_each)
            self.assertTrue(all(r["extra"]["tid"] == int(tid.split("-")[1]) for r in rs))
            self.assertEqual({r["extra"]["j"] for r in rs}, set(range(n_each)))

    def test_11_redaction_of_secrets_and_audio(self) -> None:
        path = self.tmp / "trace.jsonl"
        rec = TelemetryRecorder(path)
        secret_extra = {
            "api_key": "sk-rawsecret123456",
            "headers": {"Authorization": "Bearer tok-abcdefghijkl", "X-Api-Key": "key-123456789"},
            "password": "hunter2",
            "token": "tkn-123456",
            "audio_b64": "QUJDREVGR0g=",
            "pcm_data": [1, 2, 3],
            "nested": {"audio": {"bytes": "AAAA"}, "ok": "visible"},
            "blob": b"\x00\x01" * 500,
            "long_text": "A" * 1000,
            "prompt": "hello",
        }
        rec.emit("model_call", task_id="t-redact", stage="plan", route="realtime", success=True,
                 error="Authorization: Bearer abcdefghijklmnop api_key=sk-live-1234567890 end",
                 extra=secret_extra)
        raw = path.read_text(encoding="utf-8")
        rows = read_jsonl(path)
        self.assertEqual(len(rows), 1)
        r = rows[0]
        extra = r["extra"]
        # 1) 原 secret / 音频内容绝不落盘
        for secret in ["sk-rawsecret123456", "tok-abcdefghijkl", "key-123456789", "hunter2",
                       "tkn-123456", "QUJDREVGR0g=", "sk-live-1234567890", "abcdefghijklmnop",
                       "Bearer abcdefghijklmnop"]:
            self.assertNotIn(secret, raw, f"secret leaked to trace: {secret}")
        self.assertNotIn("A" * 600, raw)
        # 2) 占位符
        self.assertEqual(extra["api_key"], "[REDACTED]")
        self.assertEqual(extra["headers"]["Authorization"], "[REDACTED]")
        self.assertEqual(extra["headers"]["X-Api-Key"], "[REDACTED]")
        self.assertEqual(extra["password"], "[REDACTED]")
        self.assertEqual(extra["token"], "[REDACTED]")
        self.assertEqual(extra["audio_b64"], "[AUDIO_REDACTED]")
        self.assertEqual(extra["pcm_data"], "[AUDIO_REDACTED]")
        self.assertEqual(extra["nested"]["audio"], "[AUDIO_REDACTED]")
        self.assertEqual(extra["nested"]["ok"], "visible")
        self.assertEqual(extra["blob"], "<bytes:1000>")
        self.assertEqual(extra["prompt"], "hello")
        self.assertIn("…[truncated:", extra["long_text"])
        self.assertLess(len(extra["long_text"]), 500)
        # 3) error 字段脱敏
        self.assertIn("[REDACTED]", r["error"])
        self.assertIn("end", r["error"])
        # 4) 不修改调用方对象
        self.assertEqual(secret_extra["api_key"], "sk-rawsecret123456")
        self.assertEqual(secret_extra["headers"]["Authorization"], "Bearer tok-abcdefghijkl")
        self.assertEqual(secret_extra["long_text"], "A" * 1000)
        # 5) 返回值可 JSON 序列化
        json.dumps(r, ensure_ascii=False)

    def test_12_sanitize_depth_cycles_and_odd_types(self) -> None:
        deep: dict = {"leaf": 1}
        for key in ["e", "d", "c", "b", "a"]:
            deep = {key: deep}
        clean = sanitize(deep)
        node = clean
        for key in ["a", "b", "c", "d"]:
            node = node[key]
        self.assertIsInstance(node["e"] if isinstance(node, dict) and "e" in node else node, (str, dict))
        self.assertTrue(isinstance(node, dict) and isinstance(node.get("e"), str) and "depth_limit" in node["e"])
        json.dumps(clean)

        cyclic: dict = {"name": "x"}
        cyclic["self"] = cyclic
        cleaned = sanitize(cyclic)
        self.assertEqual(cleaned["name"], "x")
        self.assertEqual(cleaned["self"], "<recursive>")
        json.dumps(cleaned)

        odd = sanitize({"bytes": b"abc", "bytearray": bytearray(b"abcd"), "set": {3, 1, 2},
                        "nan": float("nan"), "obj": object()})
        self.assertEqual(odd["bytes"], "<bytes:3>")
        self.assertEqual(odd["bytearray"], "<bytes:4>")
        self.assertEqual(sorted(odd["set"]), [1, 2, 3])
        self.assertEqual(odd["nan"], "nan")
        self.assertIsInstance(odd["obj"], str)
        json.dumps(odd)

    def test_13_write_failure_nonfatal_and_strict_mode(self) -> None:
        bad_path = self.tmp / "trace.jsonl"
        bad_path.mkdir()  # 路径是目录 -> 追加写入失败
        rec = TelemetryRecorder(bad_path)
        self.assertFalse(rec.emit("event", task_id="t"))
        stats = rec.stats
        self.assertEqual(stats["errors"], 1)
        self.assertEqual(stats["written"], 0)
        self.assertIsNotNone(stats["last_error"])

        strict = TelemetryRecorder(bad_path, raise_on_error=True)
        with self.assertRaises(OSError):
            strict.emit("event", task_id="t")
        self.assertEqual(strict.stats["errors"], 1)

    def test_14_close_makes_emit_noop(self) -> None:
        path = self.tmp / "trace.jsonl"
        rec = TelemetryRecorder(path)
        self.assertTrue(rec.emit("a", task_id="t"))
        rec.close()
        self.assertTrue(rec.closed)
        self.assertFalse(rec.emit("b", task_id="t"))
        with rec.timer("c", stage="x"):
            pass
        self.assertEqual(len(read_jsonl(path)), 1)
        self.assertEqual(rec.stats["written"], 1)

        with TelemetryRecorder(self.tmp / "ctx.jsonl") as rec2:
            self.assertTrue(rec2.emit("a"))
        self.assertFalse(rec2.emit("b"))

    def test_15_configure_module_helpers_and_env(self) -> None:
        try:
            p = self.tmp / "global.jsonl"
            rec = telemetry.configure(p)
            self.assertIs(telemetry.get_recorder(), rec)
            self.assertTrue(telemetry.emit("task_start", task_id="t1", stage="intake"))
            with telemetry.task_scope("t1"):
                with telemetry.timer("ground", stage="locate", action="click", route="vision") as h:
                    h.extra["target_id"] = "x"
                telemetry.emit("verify", stage="verify", success=True, extra={"verified": True})
            rows = read_jsonl(p)
            self.assertEqual(len(rows), 3)
            self.assertEqual(rows[1]["task_id"], "t1")
            self.assertEqual(rows[1]["kind"], "ground")
            self.assertIsNotNone(rows[1]["latency_ms"])

            # 环境变量：有路径 -> 启用；强制 0 -> 关闭；无变量 -> no-op
            p2 = self.tmp / "env.jsonl"
            rec2 = telemetry.configure_from_env({"LUOZI_TELEMETRY_PATH": str(p2)})
            self.assertTrue(rec2.enabled)
            telemetry.emit("tick", task_id="env")
            self.assertEqual(len(read_jsonl(p2)), 1)

            p3 = self.tmp / "env_off.jsonl"
            rec3 = telemetry.configure_from_env({"LUOZI_TELEMETRY_PATH": str(p3), "LUOZI_TELEMETRY": "0"})
            self.assertFalse(rec3.enabled)
            self.assertFalse(telemetry.emit("tick", task_id="env"))
            self.assertFalse(p3.exists())

            rec4 = telemetry.configure_from_env({})
            self.assertFalse(rec4.enabled)
            self.assertFalse(rec4.emit("tick"))

            rec5 = telemetry.configure_from_env({"LUOZI_TELEMETRY": "1"})
            self.assertFalse(rec5.enabled)  # 要求启用但无路径 -> 保持关闭而非抛错
            self.assertFalse(telemetry.emit("tick"))
        finally:
            telemetry.reset_recorder()
            self.assertFalse(telemetry.get_recorder().enabled)

    def test_16_read_events_skips_invalid_and_can_raise(self) -> None:
        path = self.tmp / "mixed.jsonl"
        path.write_text('{"a":1}\n\nnot-json\n[1,2]\n{"b":2}\n', encoding="utf-8")
        self.assertEqual(telemetry.read_events(path), [{"a": 1}, {"b": 2}])
        with self.assertRaises(ValueError):
            telemetry.read_events(path, skip_invalid=False)


# ===========================================================================
# 2) metrics
# ===========================================================================
class TestStatsHelpers(unittest.TestCase):
    def test_percentile_linear_interpolation_and_edges(self) -> None:
        vals = [10, 20, 30, 40]
        self.assertEqual(percentile(vals, 0), 10.0)
        self.assertEqual(percentile(vals, 50), 25.0)
        self.assertEqual(percentile(vals, 100), 40.0)
        self.assertAlmostEqual(percentile(vals, 95), 38.5)
        self.assertEqual(percentile([7], 95), 7.0)
        self.assertIsNone(percentile([], 95))
        self.assertIsNone(percentile([None, float("nan"), "x", True], 50))  # type: ignore[list-item]
        with self.assertRaises(ValueError):
            percentile([1, 2], 101)
        with self.assertRaises(ValueError):
            percentile([1, 2], -1)

    def test_summarize_keys_and_values(self) -> None:
        s = summarize([100, 200, 300, 400, 500], suffix="_ms")
        self.assertEqual(s["count"], 5)
        self.assertEqual(s["mean_ms"], 300.0)
        self.assertEqual(s["median_ms"], 300.0)
        self.assertEqual(s["p50_ms"], 300.0)
        self.assertEqual(s["p95_ms"], 480.0)
        self.assertEqual(s["min_ms"], 100.0)
        self.assertEqual(s["max_ms"], 500.0)
        empty = summarize([], suffix="_px")
        self.assertEqual(empty["count"], 0)
        self.assertIsNone(empty["mean_px"])
        self.assertIsNone(empty["p95_px"])

    def test_rate(self) -> None:
        self.assertEqual(rate(2, 4), 0.5)
        self.assertIsNone(rate(0, 0))
        self.assertIsNone(rate(1, None))
        self.assertEqual(rate(1, 3), 0.333333)


def _ev(task_id, kind, **kw):
    row = {"task_id": task_id, "kind": kind, "success": None, "extra": {}}
    row.update(kw)
    return row


class TestMetrics(TempDirMixin, unittest.TestCase):
    def _events(self) -> list[dict]:
        ev = [
            # a: 成功（ground 命中且中心命中；verify true；claim true）
            _ev("a", "task_start", stage="intake", success=True),
            _ev("a", "ground", stage="locate", action="click", route="vision", success=True, latency_ms=100.0,
                extra={"center_hit": True, "distance_px": 4.0, "kind": "button"}),
            _ev("a", "action", stage="execute", action="click_here", route="vision", success=True, latency_ms=50.0),
            _ev("a", "verify", stage="verify", action="verify", route="local", success=True, latency_ms=200.0,
                extra={"verified": True}),
            _ev("a", "task_end", stage="finish", success=True, extra={"claimed_success": True}),
            # b: verifier 失败但自述成功 -> false_success(verified_failed)
            _ev("b", "task_start", stage="intake", success=True),
            _ev("b", "ground", stage="locate", action="click", route="vision", success=False, latency_ms=300.0,
                extra={"center_hit": False, "distance_px": 60.0, "kind": "icon_only"}),
            _ev("b", "action", stage="execute", action="click_here", route="vision", success=True, latency_ms=40.0),
            _ev("b", "verify", stage="verify", success=False, latency_ms=220.0, error="wrong page",
                extra={"verified": True}),
            _ev("b", "task_end", stage="finish", success=True, extra={"claimed_success": True}),
            # c: 未验证但自述成功 -> false_success(unverified)
            _ev("c", "task_start", stage="intake", success=True),
            _ev("c", "ground", stage="locate", action="click", route="vision", success=True, latency_ms=200.0,
                extra={"center_hit": False, "distance_px": 30.0, "kind": "icon_only"}),
            _ev("c", "task_end", stage="finish", success=True, extra={"claimed_success": True}),
            # d: 无 claim 无 verify -> unverified_no_claim
            _ev("d", "task_start", stage="intake", success=True),
            _ev("d", "action", stage="execute", action="click_here", route="vision", success=True, latency_ms=60.0),
            # e: verify 成功、claim 成功；无 grounding
            _ev("e", "task_start", stage="intake", success=True),
            _ev("e", "verify", stage="verify", success=True, latency_ms=180.0, extra={"verified": True}),
            _ev("e", "task_end", stage="finish", success=True, extra={"claimed_success": True}),
        ]
        return ev

    def test_task_outcomes_false_success_and_rates(self) -> None:
        res = metrics_mod.compute_metrics(self._events())
        t = res["tasks"]
        self.assertEqual(t["total"], 5)
        self.assertEqual(t["verified"], 3)  # a, b, e 有有效 verifier；c、d 未验证
        self.assertEqual(t["success"], 2)   # 仅 a、e（未验证不算成功）
        self.assertEqual(t["claimed_success"], 4)  # a, b, c, e；d 未 claim
        self.assertEqual(t["verified_failed"], 1)  # b
        self.assertEqual(t["task_success_rate"], 0.666667)   # 2/3（已验证口径）
        self.assertEqual(t["overall_success_rate"], 0.4)     # 2/5（全部任务口径）
        self.assertEqual(t["verified_coverage"], 0.6)        # 3/5
        self.assertEqual(t["claimed_success_rate"], 0.8)     # 4/5
        fs = t["false_success"]
        self.assertEqual(fs["count"], 2)
        self.assertEqual(fs["rate_among_claimed"], 0.5)
        self.assertEqual(fs["rate_among_tasks"], 0.4)
        self.assertEqual(fs["unverified_count"], 1)
        self.assertEqual(fs["verified_failed_count"], 1)
        self.assertEqual(t["unverified_no_claim"], 1)
        by_id = {r["task_id"]: r for r in t["per_task"]}
        self.assertEqual(by_id["a"]["status"], "success")
        self.assertEqual(by_id["b"]["status"], "false_success_verified_failed")
        self.assertEqual(by_id["c"]["status"], "false_success_unverified")
        self.assertEqual(by_id["d"]["status"], "unverified_no_claim")
        self.assertEqual(by_id["e"]["status"], "success")
        self.assertTrue(by_id["b"]["false_success"] and by_id["c"]["false_success"])
        self.assertFalse(by_id["a"]["false_success"] or by_id["d"]["false_success"] or by_id["e"]["false_success"])
        self.assertTrue(by_id["b"]["verified"] and not by_id["b"]["verify_success"])
        self.assertFalse(by_id["c"]["verified"])
        s = res["summary"]
        self.assertEqual(s["false_success_count"], 2)
        self.assertEqual(s["false_success_rate"], 0.5)
        self.assertEqual(s["task_success_rate"], 0.666667)
        self.assertEqual(s["overall_success_rate"], 0.4)

    def test_grounding_hit_rates_and_target_kind_buckets(self) -> None:
        res = metrics_mod.compute_metrics(self._events())
        g = res["grounding"]
        self.assertEqual(g["total"], 3)
        self.assertEqual(g["top1_evaluated"], 3)
        self.assertEqual(g["top1_hits"], 2)
        self.assertEqual(g["top1_hit_rate"], 0.666667)
        self.assertEqual(g["center_evaluated"], 3)
        self.assertEqual(g["center_hits"], 1)
        self.assertEqual(g["center_hit_rate"], 0.333333)
        self.assertEqual(g["center_distance_px"]["count"], 3)
        self.assertEqual(g["center_distance_px"]["mean_px"], 31.333)
        self.assertEqual(g["center_distance_px"]["median_px"], 30.0)
        self.assertEqual(g["center_distance_px"]["p95_px"], 57.0)  # [4,30,60]: 30 + 0.9*30
        by_kind = g["by_target_kind"]
        self.assertEqual(by_kind["button"]["top1_hits"], 1)
        self.assertEqual(by_kind["button"]["top1_hit_rate"], 1.0)
        self.assertEqual(by_kind["button"]["center_hit_rate"], 1.0)
        self.assertEqual(by_kind["icon_only"]["total"], 2)
        self.assertEqual(by_kind["icon_only"]["top1_hits"], 1)
        self.assertEqual(by_kind["icon_only"]["top1_hit_rate"], 0.5)
        self.assertEqual(by_kind["icon_only"]["center_hits"], 0)
        self.assertEqual(by_kind["icon_only"]["center_hit_rate"], 0.0)

    def test_latency_overall_and_groupings(self) -> None:
        res = metrics_mod.compute_metrics(self._events())
        lat = res["latency_ms"]
        overall = lat["overall"]
        self.assertEqual(overall["count"], 9)
        self.assertEqual(overall["mean_ms"], 150.0)
        self.assertEqual(overall["median_ms"], 180.0)
        self.assertEqual(overall["p50_ms"], 180.0)
        self.assertEqual(overall["p95_ms"], 268.0)
        self.assertEqual(overall["min_ms"], 40.0)
        self.assertEqual(overall["max_ms"], 300.0)
        self.assertEqual(lat["by_kind"]["ground"]["count"], 3)
        self.assertEqual(lat["by_kind"]["ground"]["mean_ms"], 200.0)
        self.assertEqual(lat["by_kind"]["action"]["count"], 3)
        self.assertEqual(lat["by_kind"]["action"]["mean_ms"], 50.0)
        self.assertEqual(lat["by_kind"]["verify"]["count"], 3)
        self.assertEqual(lat["by_kind"]["verify"]["mean_ms"], 200.0)
        self.assertEqual(lat["by_stage"]["locate"]["count"], 3)
        self.assertEqual(lat["by_action"]["click_here"]["count"], 3)
        self.assertEqual(lat["by_action"]["click_here"]["mean_ms"], 50.0)
        self.assertEqual(lat["by_route"]["vision"]["count"], 6)
        self.assertNotIn("task_start", lat["by_kind"])  # 无 latency 的事件不补 0
        s = res["summary"]
        self.assertEqual(s["latency_mean_ms"], 150.0)
        self.assertEqual(s["latency_median_ms"], 180.0)
        self.assertEqual(s["latency_p95_ms"], 268.0)
        self.assertEqual(s["latency_count"], 9)

    def test_claim_and_verify_precedence_and_ignored_markers(self) -> None:
        ev = [
            # 最后一次 claim 生效：先自述成功、后自述失败 -> claimed False
            _ev("x", "verify", success=True, extra={"verified": True}),
            _ev("x", "task_end", success=True),
            _ev("x", "finish", success=False),
            # verify 先失败后成功：最后一次有效 verify 生效 -> success True
            _ev("y", "verify", success=False, extra={"verified": True}),
            _ev("y", "verify", success=True, extra={"verified": True}),
            _ev("y", "task_end", success=False),
            # extra.verified=false 的 verify 不算验证；非 bool success 也不算
            _ev("z", "verify", success=True, extra={"verified": False}),
            _ev("z", "verify", success="yes"),
            _ev("z", "task_end", success=True),
            # finish 也可作为 claim
            _ev("w", "finish", success=True),
        ]
        res = metrics_mod.compute_metrics(ev)
        by_id = {r["task_id"]: r for r in res["tasks"]["per_task"]}
        self.assertFalse(by_id["x"]["claimed_success"])
        self.assertTrue(by_id["x"]["success"])
        self.assertFalse(by_id["x"]["false_success"])
        self.assertTrue(by_id["y"]["success"])
        self.assertFalse(by_id["y"]["claimed_success"])
        self.assertFalse(by_id["z"]["verified"])
        self.assertTrue(by_id["z"]["claimed_success"])
        self.assertTrue(by_id["z"]["false_success"])
        self.assertTrue(by_id["w"]["claimed_success"])
        self.assertTrue(by_id["w"]["false_success"])
        self.assertEqual(res["event_counts"]["ignored_verify_events"], 2)
        t = res["tasks"]
        self.assertEqual((t["total"], t["verified"], t["success"], t["claimed_success"]), (4, 2, 2, 2))
        self.assertEqual(t["task_success_rate"], 1.0)
        self.assertEqual(t["overall_success_rate"], 0.5)

    def test_grounding_top1_override_and_unscored_fields(self) -> None:
        ev = [
            # extra.top1_hit 优先于 success；distance 可缺省；center_hit 非 bool 不计入
            _ev("g", "ground", success=False, extra={"top1_hit": True, "center_hit": True, "kind": "button"}),
            _ev("g", "ground", success=True, extra={"top1_hit": False, "kind": "button"}),
            _ev("g", "ground", success=None, extra={"kind": "input"}),  # 不可评分
            _ev("g", "grounding", success=True, extra={"center_hit": "yes", "distance_px": 12.0}),
            _ev("g", "task_end", success=True),
        ]
        res = metrics_mod.compute_metrics(ev)
        g = res["grounding"]
        self.assertEqual(g["total"], 4)
        self.assertEqual(g["top1_evaluated"], 3)
        self.assertEqual(g["top1_hits"], 2)
        self.assertEqual(g["top1_unscored"], 1)
        self.assertEqual(g["top1_hit_rate"], 0.666667)
        self.assertEqual(g["center_evaluated"], 1)
        self.assertEqual(g["center_hits"], 1)
        self.assertEqual(g["center_hit_rate"], 1.0)
        self.assertEqual(g["center_distance_px"]["count"], 1)
        self.assertEqual(g["center_distance_px"]["mean_px"], 12.0)
        self.assertEqual(g["by_target_kind"]["button"]["top1_hit_rate"], 0.5)
        self.assertEqual(g["by_target_kind"]["input"]["top1_evaluated"], 0)
        self.assertIsNone(g["by_target_kind"]["input"]["top1_hit_rate"])

    def test_custom_kinds_and_empty_events(self) -> None:
        ev = [
            _ev("k", "tool_result", success=True, latency_ms=10.0),
            _ev("k", "verifier_result", success=False, latency_ms=20.0),
            _ev("k", "finish_task", success=True),
        ]
        res = metrics_mod.compute_metrics(ev, claim_kinds=["finish_task"], verify_kinds=["verifier_result"],
                                          ground_kinds=["locate"])
        row = res["tasks"]["per_task"][0]
        self.assertTrue(row["claimed_success"])
        self.assertTrue(row["verified"])
        self.assertFalse(row["success"])
        self.assertTrue(row["false_success"])
        self.assertEqual(row["status"], "false_success_verified_failed")

        empty = metrics_mod.compute_metrics([])
        self.assertEqual(empty["summary"]["events"], 0)
        self.assertEqual(empty["summary"]["tasks"], 0)
        self.assertIsNone(empty["summary"]["task_success_rate"])
        self.assertIsNone(empty["summary"]["false_success_rate"])
        self.assertIsNone(empty["summary"]["grounding_top1_hit_rate"])
        self.assertIsNone(empty["summary"]["latency_mean_ms"])
        self.assertEqual(empty["tasks"]["per_task"], [])
        self.assertEqual(empty["grounding"]["total"], 0)
        self.assertEqual(empty["latency_ms"]["overall"]["count"], 0)

    def test_per_task_aggregates(self) -> None:
        res = metrics_mod.compute_metrics(self._events())
        by_id = {r["task_id"]: r for r in res["tasks"]["per_task"]}
        self.assertEqual(by_id["a"]["events"], 5)
        self.assertEqual(by_id["a"]["ground_events"], 1)
        self.assertEqual(by_id["a"]["ground_top1_hits"], 1)
        self.assertEqual(by_id["a"]["latency_ms_sum"], 350.0)  # 100+50+200
        self.assertEqual(by_id["b"]["ground_events"], 1)
        self.assertEqual(by_id["b"]["ground_top1_hits"], 0)
        self.assertEqual(by_id["c"]["ground_center_evaluated"], 1)
        self.assertEqual(by_id["c"]["ground_center_hits"], 0)
        self.assertEqual(by_id["e"]["latency_ms_sum"], 180.0)
        self.assertIsNone(by_id["d"]["verify_success"])

    def test_load_events_invalid_lines_directory_and_missing(self) -> None:
        d = Path(tempfile.mkdtemp(prefix="luozi_metrics_"))
        try:
            f1 = d / "a.jsonl"
            f2 = d / "b.jsonl"
            f1.write_text('{"kind":"task_start","task_id":"t1"}\n\nnot-json\n[1,2]\n{"kind":"task_end","task_id":"t1","success":true}\n',
                          encoding="utf-8")
            f2.write_text('{"kind":"verify","task_id":"t1","success":true,"extra":{"verified":true}}\n', encoding="utf-8")
            events, info = metrics_mod.load_events_with_info(d)
            self.assertEqual(len(events), 3)
            self.assertEqual(info["invalid_lines"], 2)
            self.assertEqual(info["blank_lines"], 1)
            self.assertEqual(info["lines"], 5)
            self.assertEqual(len(info["files"]), 2)
            res = metrics_mod.compute_metrics(events, source_info=info)
            self.assertEqual(res["tasks"]["total"], 1)
            self.assertEqual(res["tasks"]["task_success_rate"], 1.0)
            self.assertEqual(res["sources"]["invalid_lines"], 2)
            rows = metrics_mod.load_events(f1)
            self.assertEqual([r["kind"] for r in rows], ["task_start", "task_end"])
            with self.assertRaises(ValueError):
                metrics_mod.load_events_with_info(d, skip_invalid=False)
            with self.assertRaises(FileNotFoundError):
                metrics_mod.load_events_with_info(d / "missing.jsonl")
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_cli_and_sample_trace_regression(self) -> None:
        out = self.tmp / "metrics_sample.json"
        proc = run_cli(["eval/metrics.py", str(SAMPLE_TRACES), "--out", str(out)])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("false-success", proc.stdout)
        self.assertIn("50.00%", proc.stdout)
        self.assertIn("Grounding", proc.stdout)
        self.assertTrue(out.is_file())
        cli_res = json.loads(out.read_text(encoding="utf-8"))
        events = metrics_mod.load_events(SAMPLE_TRACES)
        api_res = metrics_mod.compute_metrics(events)
        self.assertEqual(cli_res["summary"], api_res["summary"])
        self.assertEqual(cli_res["tasks"], api_res["tasks"])
        self.assertEqual(cli_res["grounding"], api_res["grounding"])
        self.assertEqual(cli_res["latency_ms"], api_res["latency_ms"])
        self.assertEqual(cli_res["event_counts"], api_res["event_counts"])

        # 样例 traces 的精确回归值（见 docs/EVAL_HARNESS.md）
        s = api_res["summary"]
        self.assertEqual(s["events"], 41)
        self.assertEqual(s["events_without_task_id"], 1)
        self.assertEqual(s["tasks"], 6)
        self.assertEqual(s["tasks_verified"], 4)
        self.assertEqual(s["task_success_count"], 2)
        self.assertEqual(s["task_success_rate"], 0.5)
        self.assertEqual(s["overall_success_rate"], 0.333333)
        self.assertEqual(s["verified_coverage"], 0.666667)
        self.assertEqual(s["claimed_success_count"], 5)
        self.assertEqual(s["false_success_count"], 3)
        self.assertEqual(s["false_success_rate"], 0.6)
        self.assertEqual(s["false_success_rate_all_tasks"], 0.5)
        self.assertEqual(s["false_success_unverified_count"], 1)
        self.assertEqual(s["false_success_verified_failed_count"], 2)
        self.assertEqual(s["grounding_total"], 13)
        self.assertEqual(s["grounding_top1_hits"], 11)
        self.assertEqual(s["grounding_top1_hit_rate"], 0.846154)
        self.assertEqual(s["grounding_center_hits"], 9)
        self.assertEqual(s["grounding_center_hit_rate"], 0.692308)
        self.assertEqual(s["latency_count"], 29)
        self.assertEqual(s["latency_mean_ms"], 129.948)
        self.assertEqual(s["latency_median_ms"], 142.5)
        self.assertEqual(s["latency_p95_ms"], 236.0)
        statuses = {r["task_id"]: r["status"] for r in api_res["tasks"]["per_task"]}
        self.assertEqual(statuses, {
            "t-001": "success", "t-002": "false_success_verified_failed", "t-003": "false_success_unverified",
            "t-004": "unverified_no_claim", "t-005": "success", "t-006": "false_success_verified_failed",
        })
        self.assertEqual(api_res["latency_ms"]["by_kind"]["ground"]["count"], 13)
        self.assertEqual(api_res["latency_ms"]["by_kind"]["action"]["count"], 12)
        self.assertEqual(api_res["latency_ms"]["by_kind"]["verify"]["count"], 4)

    def test_cli_print_json_and_no_per_task(self) -> None:
        proc = run_cli(["eval/metrics.py", str(SAMPLE_TRACES), "--print-json", "--no-per-task"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        res = json.loads(proc.stdout)
        self.assertNotIn("per_task", res["tasks"])
        self.assertEqual(res["summary"]["tasks"], 6)
        proc_missing = run_cli(["eval/metrics.py", str(self.tmp / "nope.jsonl")])
        self.assertEqual(proc_missing.returncode, 2)
        self.assertIn("读取 traces 失败", proc_missing.stderr)


# ===========================================================================
# 3) 合成基准数据集
# ===========================================================================
class TestSynthBenchmark(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.gt = json.loads(GT_PATH.read_text(encoding="utf-8"))
        cls.images = {im["id"]: im for im in cls.gt["images"]}
        cls.targets = cls.gt["targets"]
        cls.readme = (DATASET_DIR / "README.md").read_text(encoding="utf-8")

    def test_dataset_shape_and_coverage(self) -> None:
        gt = self.gt
        self.assertEqual(gt["name"], "luozi_synth_grounding")
        self.assertEqual(gt["schema_version"], "1.0")
        self.assertEqual(gt["seed"], bench.DEFAULT_SEED)
        self.assertEqual(gt["image_size"], [1024, 640])
        self.assertEqual(gt["bbox_format"], "xywh")
        self.assertFalse(gt["contains_real_screenshots"])
        self.assertGreaterEqual(len(gt["images"]), 4)
        self.assertEqual(len(gt["images"]), 6)
        self.assertGreaterEqual(len(self.targets), 30)
        self.assertEqual(len(self.targets), 76)
        self.assertEqual({im["theme"] for im in gt["images"]}, {"light", "dark"})
        self.assertEqual(sum(1 for im in gt["images"] if im["theme"] == "light"), 3)
        self.assertEqual(sum(1 for im in gt["images"] if im["theme"] == "dark"), 3)
        self.assertEqual(len({im["style"] for im in gt["images"]}), 6)
        self.assertEqual(self.images.keys(), {t["image_id"] for t in self.targets})

    def test_images_are_1024x640_png_and_hashes_match(self) -> None:
        for im in self.gt["images"]:
            path = DATASET_DIR / im["file"]
            self.assertTrue(path.is_file(), im["file"])
            raw = path.read_bytes()
            self.assertEqual(hashlib.sha256(raw).hexdigest(), im["sha256"])
            with Image.open(path) as img:
                self.assertEqual(img.size, (1024, 640))
                self.assertEqual(img.format, "PNG")
                stat = ImageStat.Stat(img.convert("RGB"))
                self.assertGreater(sum(stat.stddev) / 3, 15.0)  # 不是纯色/空图

    def test_target_fields_and_coordinate_consistency(self) -> None:
        ids: set[str] = set()
        instructions: set[str] = set()
        for t in self.targets:
            tid = t["id"]
            self.assertNotIn(tid, ids)
            ids.add(tid)
            self.assertNotIn(t["instruction"], instructions)
            instructions.add(t["instruction"])
            self.assertEqual(t["image_id"], t["id"].split("__")[0])
            self.assertIn(t["image_id"], self.images)
            self.assertEqual(t["image"], self.images[t["image_id"]]["file"])
            self.assertIn(t["kind"], bench.KINDS)
            self.assertTrue(t["instruction"].strip())
            self.assertTrue(t["target"].strip())
            self.assertIn(t["language"], ("zh", "en"))
            self.assertTrue(t["container"])
            x, y, w, h = t["bbox"]
            for v in (x, y, w, h):
                self.assertIsInstance(v, int)
            self.assertGreaterEqual(w, 24)
            self.assertGreaterEqual(h, 24)
            self.assertGreaterEqual(x, 0)
            self.assertGreaterEqual(y, 0)
            self.assertLessEqual(x + w, 1024)
            self.assertLessEqual(y + h, 640)
            self.assertEqual(t["bbox_xyxy"], [x, y, x + w, y + h])
            self.assertEqual(t["center"], [round(x + w / 2.0, 2), round(y + h / 2.0, 2)])
            cx, cy = t["center"]
            self.assertTrue(x < cx < x + w)
            self.assertTrue(y < cy < y + h)
            self.assertIsInstance(t["has_text"], bool)
            self.assertIsInstance(t["aliases"], list)
            self.assertGreaterEqual(len(t["aliases"]), 1)
            if t["kind"] == "icon_only":
                self.assertFalse(t["has_text"])
                self.assertIsNone(t["text"])
                self.assertTrue(t["icon"])
            if t["has_text"]:
                self.assertTrue(isinstance(t["text"], str) and t["text"].strip())
            else:
                self.assertIsNone(t["text"])

    def test_distribution_requirements(self) -> None:
        kinds: dict[str, int] = {}
        for t in self.targets:
            kinds[t["kind"]] = kinds.get(t["kind"], 0) + 1
        self.assertEqual(kinds, {
            "button": 9, "text_link": 22, "icon_label": 7, "input": 5, "icon_only": 27,
            "tab": 2, "toggle": 2, "checkbox": 1, "dropdown": 1,
        })
        icon_only = [t for t in self.targets if t["kind"] == "icon_only"]
        self.assertEqual(len(icon_only), 27)
        self.assertGreaterEqual(len(icon_only), 8)
        self.assertEqual(sum(1 for t in self.targets if not t["has_text"]), 29)
        # 覆盖多种类型/主题/容器与图标
        self.assertGreaterEqual(len({t["icon"] for t in self.targets if t["icon"]}), 20)
        self.assertGreaterEqual(len({t["container"] for t in self.targets}), 15)
        self.assertTrue({"zh", "en"} <= {t["language"] for t in self.targets})
        # 每张图至少有 1 个目标，前五张 >= 10；弹窗图只标注前景
        per_image = {im["id"]: im["target_count"] for im in self.gt["images"]}
        self.assertEqual(per_image, {
            "light_web_article": 17, "dark_web_console": 14, "light_desktop_files": 17,
            "dark_web_settings": 14, "light_web_login": 10, "dark_web_modal": 4,
        })
        self.assertEqual(self.gt["stats"]["targets"], 76)
        self.assertEqual(self.gt["stats"]["icon_only"], 27)
        self.assertEqual(self.gt["stats"]["has_text_false"], 29)
        self.assertEqual(self.gt["stats"]["kinds"], kinds)

    def test_no_overlapping_target_boxes(self) -> None:
        by_image: dict[str, list[dict]] = {}
        for t in self.targets:
            by_image.setdefault(t["image_id"], []).append(t)
        for image_id, ts in by_image.items():
            for i in range(len(ts)):
                ax, ay, aw, ah = ts[i]["bbox"]
                for j in range(i + 1, len(ts)):
                    bx, by, bw, bh = ts[j]["bbox"]
                    overlap_w = min(ax + aw, bx + bw) - max(ax, bx)
                    overlap_h = min(ay + ah, by + bh) - max(ay, by)
                    self.assertFalse(overlap_w > 0 and overlap_h > 0,
                                     f"{image_id}: {ts[i]['id']} overlaps {ts[j]['id']}")

    def test_target_crops_contain_visible_content(self) -> None:
        cache: dict[str, Image.Image] = {}
        for t in self.targets:
            img = cache.get(t["image"])
            if img is None:
                img = Image.open(DATASET_DIR / t["image"]).convert("RGB")
                cache[t["image"]] = img
            x, y, w, h = t["bbox"]
            crop = img.crop((x, y, x + w, y + h))
            sd = sum(ImageStat.Stat(crop).stddev) / 3.0
            self.assertGreaterEqual(sd, 8.0, f"target crop looks empty/flat: {t['id']} (stddev={sd:.2f})")

    def test_readme_documents_data_and_usage(self) -> None:
        for needle in ["76", "27", "icon_only", "xywh", "ground_truth.json", "1024×640", "score_grounding.py",
                       "dark_web_modal.png", "不含任何真实截图"]:
            self.assertIn(needle, self.readme, f"README missing: {needle!r}")
        for im in self.gt["images"]:
            self.assertIn(im["file"], self.readme)

    def test_generator_is_deterministic_and_dataset_in_sync(self) -> None:
        tmp = Path(tempfile.mkdtemp(prefix="luozi_bench_regen_"))
        try:
            proc = run_cli(["experiments/make_synth_benchmark.py", "--out", str(tmp), "--seed", "20261217", "--quiet"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            # ground_truth.json / README.md 逐字节一致（无时间戳等非确定字段）
            self.assertEqual((tmp / "ground_truth.json").read_bytes(), (DATASET_DIR / "ground_truth.json").read_bytes())
            self.assertEqual((tmp / "README.md").read_bytes(), (DATASET_DIR / "README.md").read_bytes())
            for im in self.gt["images"]:
                new_bytes = (tmp / im["file"]).read_bytes()
                self.assertEqual(hashlib.sha256(new_bytes).hexdigest(), im["sha256"], im["file"])
            self.assertEqual(sorted(p.name for p in tmp.glob("*.png")),
                             sorted(im["file"] for im in self.gt["images"]))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


# ===========================================================================
# 4) score_grounding
# ===========================================================================
def _tiny_gt() -> dict:
    return {
        "schema_version": "1.0",
        "name": "tiny_fixture",
        "seed": 1,
        "bbox_format": "xywh",
        "images": [{"id": "img1"}],
        "targets": [
            {"id": "t_btn", "image": "img1.png", "image_id": "img1", "instruction": "点击按钮 A",
             "target": "A", "kind": "button", "has_text": True, "container": "page",
             "bbox": [10, 20, 100, 40], "center": [60, 40]},
            {"id": "t_icon", "image": "img1.png", "image_id": "img1", "instruction": "点击图标 B",
             "target": "B 图标", "kind": "icon_only", "has_text": False, "text": None, "container": "toolbar",
             "bbox": [200, 100, 40, 40], "center": [220, 120]},
            {"id": "t_link", "image": "img1.png", "image_id": "img1", "instruction": "点击链接 C",
             "target": "C", "kind": "text_link", "has_text": True, "container": "page",
             "bbox": [400, 300, 80, 30], "center": [440, 315]},
        ],
    }


class TestGeometry(unittest.TestCase):
    def test_point_in_bbox_inclusive_edges(self) -> None:
        bbox = [10, 20, 110, 70]
        self.assertTrue(sg.point_in_bbox((10, 20), bbox))
        self.assertTrue(sg.point_in_bbox((110, 70), bbox))
        self.assertTrue(sg.point_in_bbox((60, 40), bbox))
        self.assertFalse(sg.point_in_bbox((9.99, 40), bbox))
        self.assertFalse(sg.point_in_bbox((60, 70.01), bbox))
        self.assertFalse(sg.point_in_bbox((110.01, 70), bbox))

    def test_center_distance(self) -> None:
        self.assertEqual(sg.center_distance((0, 0), (3, 4)), 5.0)
        self.assertEqual(sg.center_distance((10, 10), (10, 10)), 0.0)
        self.assertAlmostEqual(sg.center_distance((0, 0), (1, 1)), math.sqrt(2))

    def test_bbox_iou(self) -> None:
        self.assertEqual(sg.bbox_iou([0, 0, 10, 10], [0, 0, 10, 10]), 1.0)
        self.assertAlmostEqual(sg.bbox_iou([0, 0, 10, 10], [5, 0, 15, 10]), 1 / 3, places=9)
        self.assertEqual(sg.bbox_iou([0, 0, 10, 10], [20, 20, 30, 30]), 0.0)
        self.assertAlmostEqual(sg.bbox_iou([0, 0, 10, 10], [2, 2, 8, 8]), 0.36, places=9)
        # 仅边界接触 -> 0
        self.assertEqual(sg.bbox_iou([0, 0, 10, 10], [10, 0, 20, 10]), 0.0)


class TestScoreGrounding(unittest.TestCase):
    def test_basic_scoring_and_summary(self) -> None:
        gt = _tiny_gt()
        pred = {"kind": "model", "model": "unit-test", "bbox_format": "xywh", "predictions": [
            {"target_id": "t_btn", "point": [60, 40], "bbox": [10, 20, 100, 40], "latency_ms": 100.0},
            {"target_id": "t_icon", "point": [239, 119], "bbox": [200, 100, 40, 40], "latency_ms": 200.0},
            # t_link 缺失；另有一个未知 target
            {"target_id": "zzz_unknown", "point": [1, 1]},
        ]}
        res = sg.score_grounding(gt, pred)

        # -- 结构 --
        self.assertEqual(res["ground_truth"]["targets"], 3)
        self.assertEqual(res["ground_truth"]["images"], 1)
        self.assertEqual(res["predictions"]["kind"], "model")
        self.assertEqual(res["predictions"]["model"], "unit-test")
        self.assertEqual(res["predictions"]["records"], 3)
        self.assertEqual(res["predictions"]["matched"], 2)
        self.assertEqual(res["predictions"]["unknown_target_ids"], ["zzz_unknown"])
        self.assertEqual(res["predictions"]["unknown_count"], 1)
        self.assertEqual(res["config"]["center_hit_radius_px"], 16.0)
        self.assertEqual(res["config"]["iou_threshold"], 0.5)
        self.assertEqual(res["config"]["pred_bbox_format"], "xywh")

        rows = {r["target_id"]: r for r in res["per_target"]}
        self.assertEqual(set(rows), {"t_btn", "t_icon", "t_link"})
        btn, icon, link = rows["t_btn"], rows["t_icon"], rows["t_link"]
        self.assertTrue(btn["predicted"] and btn["hit"] and btn["center_hit"])
        self.assertEqual(btn["center_distance_px"], 0.0)
        self.assertEqual(btn["iou"], 1.0)
        self.assertTrue(btn["iou_hit"])
        self.assertEqual(btn["latency_ms"], 100.0)
        self.assertEqual(btn["predicted_by"], "direct")
        self.assertEqual(btn["pred_bbox_xyxy"], [10.0, 20.0, 110.0, 60.0])

        self.assertTrue(icon["predicted"] and icon["hit"])
        self.assertFalse(icon["center_hit"])
        self.assertAlmostEqual(icon["center_distance_px"], math.hypot(19.0, 1.0), places=3)
        self.assertEqual(icon["iou"], 1.0)
        self.assertTrue(icon["iou_hit"])
        self.assertEqual(icon["latency_ms"], 200.0)

        self.assertFalse(link["predicted"])
        self.assertFalse(link["hit"])
        self.assertFalse(link["center_hit"])
        self.assertIsNone(link["center_distance_px"])
        self.assertIsNone(link["iou"])
        self.assertIsNone(link["latency_ms"])

        s = res["summary"]
        self.assertEqual(s["targets"], 3)
        self.assertEqual(s["predicted"], 2)
        self.assertEqual(s["missing"], 1)
        self.assertEqual(s["top1_hits"], 2)
        self.assertEqual(s["top1_hit_rate"], 0.666667)
        self.assertEqual(s["center_hits"], 1)
        self.assertEqual(s["center_hit_rate"], 0.333333)
        d = s["center_distance_px"]
        self.assertEqual(d["count"], 2)
        expected_d = math.hypot(19.0, 1.0)
        self.assertEqual(d["mean_px"], round(expected_d / 2.0, 3))
        self.assertEqual(d["median_px"], round(expected_d / 2.0, 3))
        self.assertEqual(d["p95_px"], round(0.95 * expected_d, 3))
        self.assertEqual(d["max_px"], round(expected_d, 3))
        iou = s["iou"]
        self.assertEqual(iou["evaluated"], 2)
        self.assertEqual(iou["coverage"], 0.666667)
        self.assertEqual(iou["mean"], 1.0)
        self.assertEqual(iou["median"], 1.0)
        self.assertEqual(iou["p95"], 1.0)
        self.assertEqual(iou["iou_hit_count"], 2)
        self.assertEqual(iou["iou_hit_rate"], 1.0)
        self.assertEqual(iou["iou_hit_rate_all_targets"], 0.666667)
        lat = s["latency_ms"]
        self.assertEqual(lat["count"], 2)
        self.assertEqual(lat["mean_ms"], 150.0)
        self.assertEqual(lat["median_ms"], 150.0)
        self.assertEqual(lat["p95_ms"], 195.0)
        self.assertEqual(lat["min_ms"], 100.0)
        self.assertEqual(lat["max_ms"], 200.0)
        self.assertEqual(s["candidates"], {"evaluated": 0, "any_hit": 0, "any_hit_rate": None})
        # 分桶
        self.assertEqual(s["by_kind"]["button"]["top1_hit_rate"], 1.0)
        self.assertEqual(s["by_kind"]["button"]["mean_iou"], 1.0)
        self.assertEqual(s["by_kind"]["icon_only"]["top1_hits"], 1)
        self.assertEqual(s["by_kind"]["icon_only"]["center_hits"], 0)
        self.assertEqual(s["by_kind"]["text_link"]["top1_hits"], 0)
        self.assertEqual(s["by_kind"]["text_link"]["mean_center_distance_px"], None)
        self.assertEqual(s["by_text_group"]["with_text"]["targets"], 2)
        self.assertEqual(s["by_text_group"]["with_text"]["top1_hits"], 1)
        self.assertEqual(s["by_text_group"]["no_text"]["targets"], 1)
        self.assertEqual(s["by_text_group"]["no_text"]["top1_hits"], 1)
        self.assertEqual(s["by_image"]["img1.png"]["targets"], 3)
        self.assertEqual(s["by_image"]["img1.png"]["top1_hits"], 2)
        self.assertEqual(s["by_container"]["toolbar"]["targets"], 1)

    def test_center_hit_radius_boundary(self) -> None:
        gt = _tiny_gt()
        # t_btn center (60,40)；t_icon center (220,120)
        pred = {"predictions": [
            {"target_id": "t_btn", "point": [76, 40]},      # dist 16 -> center_hit True (闭区间)
            {"target_id": "t_icon", "point": [236.5, 120]},  # dist 16.5 -> center_hit False, 仍在 bbox 内
            {"target_id": "t_link", "point": [440, 315]},    # dist 0
        ]}
        res = sg.score_grounding(gt, pred, center_radius=16.0)
        rows = {r["target_id"]: r for r in res["per_target"]}
        self.assertEqual(rows["t_btn"]["center_distance_px"], 16.0)
        self.assertTrue(rows["t_btn"]["center_hit"])
        self.assertTrue(rows["t_btn"]["hit"])
        self.assertEqual(rows["t_icon"]["center_distance_px"], 16.5)
        self.assertFalse(rows["t_icon"]["center_hit"])
        self.assertTrue(rows["t_icon"]["hit"])
        self.assertEqual(res["summary"]["center_hits"], 2)
        self.assertEqual(res["summary"]["top1_hits"], 3)
        # 改半径为 20 -> 三个都命中
        res2 = sg.score_grounding(gt, pred, center_radius=20.0)
        self.assertEqual(res2["summary"]["center_hits"], 3)
        self.assertEqual(res2["config"]["center_hit_radius_px"], 20.0)

    def test_bbox_only_prediction_derives_point_and_iou(self) -> None:
        gt = _tiny_gt()
        pred = {"predictions": [
            {"target_id": "t_btn", "bbox": [10, 20, 100, 40]},  # center = GT center -> hit/center
            {"target_id": "t_icon", "bbox": [220, 100, 40, 40]},  # 右移 20：中心 (240,120) 在 GT bbox 边界上
            {"target_id": "t_link", "bbox": [400, 300, 80, 30]},
        ]}
        res = sg.score_grounding(gt, pred)
        rows = {r["target_id"]: r for r in res["per_target"]}
        self.assertTrue(rows["t_btn"]["point_derived"])
        self.assertEqual(rows["t_btn"]["point"], [60.0, 40.0])
        self.assertTrue(rows["t_btn"]["hit"] and rows["t_btn"]["center_hit"])
        self.assertEqual(rows["t_icon"]["point"], [240.0, 120.0])
        self.assertTrue(rows["t_icon"]["hit"])  # 在 bbox 右边界上（闭区间）
        self.assertFalse(rows["t_icon"]["center_hit"])  # 距中心 20 > 16
        # GT bbox [200,100,240,140] vs 预测 [220,100,260,140]：重叠 800，并集 2400 -> 1/3
        self.assertAlmostEqual(rows["t_icon"]["iou"], 1 / 3, places=6)
        self.assertFalse(rows["t_icon"]["iou_hit"])
        self.assertEqual(res["summary"]["iou"]["evaluated"], 3)

    def test_gui_grounder_style_xyxy_predictions_and_failed_records(self) -> None:
        """对齐 research/grounding/run_grounding_eval.py 的真实预测写法（集成契约）：
        顶层 ``bbox_format="xyxy"`` + 每条记录 ``bbox_format="xyxy"``；模型解析失败的目标只有
        ``latency_ms`` 没有 point/bbox -> 计为 invalid_point/missing（不报错、不算命中、不计延迟）。
        """
        gt = _tiny_gt()
        pred = {
            "schema_version": "1.0",
            "model": "Qwen3-VL-2B-Instruct",
            "kind": "model",
            "latency_source": "measured",
            "bbox_format": "xyxy",
            "predictions": [
                {"target_id": "t_btn", "point": [60, 40], "bbox": [10, 20, 110, 60],
                 "bbox_format": "xyxy", "latency_ms": 123.45, "confidence": 0.8},
                {"target_id": "t_icon", "point": [220, 120], "latency_ms": 234.56, "confidence": 0.9},
                {"target_id": "t_link", "latency_ms": 345.67, "confidence": 0.0},  # 解析失败：无 point/bbox
            ],
        }
        res = sg.score_grounding(gt, pred)
        self.assertEqual(res["predictions"]["kind"], "model")
        self.assertEqual(res["predictions"]["latency_source"], "measured")
        self.assertEqual(res["predictions"]["invalid_point_records"], 1)
        self.assertEqual(res["config"]["pred_bbox_format"], "xyxy")
        rows = {r["target_id"]: r for r in res["per_target"]}
        self.assertEqual(rows["t_btn"]["iou"], 1.0)
        self.assertTrue(rows["t_btn"]["hit"] and rows["t_btn"]["center_hit"])
        self.assertEqual(rows["t_btn"]["point"], [60.0, 40.0])
        self.assertTrue(rows["t_icon"]["hit"] and rows["t_icon"]["center_hit"])
        self.assertIsNone(rows["t_icon"]["iou"])
        self.assertFalse(rows["t_icon"]["point_derived"])
        self.assertFalse(rows["t_link"]["predicted"])
        self.assertIsNone(rows["t_link"]["point"])
        self.assertIsNone(rows["t_link"]["latency_ms"])
        s = res["summary"]
        self.assertEqual((s["targets"], s["predicted"], s["missing"]), (3, 2, 1))
        self.assertEqual(s["top1_hits"], 2)
        self.assertEqual(s["latency_ms"]["count"], 2)  # 仅已匹配预测计入延迟
        self.assertEqual(s["latency_ms"]["mean_ms"], 179.005)
        self.assertEqual(s["iou"]["evaluated"], 1)
        self.assertEqual(s["iou"]["mean"], 1.0)
        # 真实模型 kind=model/latency_source=measured 不触发 MOCK/ORACLE 诚实性提示
        self.assertNotIn("MOCK/ORACLE", sg.format_score_summary(res))

    def test_iou_threshold_and_xyxy_formats(self) -> None:
        gt = _tiny_gt()
        # 预测 bbox 右移 35px: [45,20,145,60] vs GT [10,20,110,60] -> inter=65*40=2600, union=5400 -> 0.481481
        pred_xyxy = {"bbox_format": "xyxy", "predictions": [
            {"target_id": "t_btn", "point": [60, 40], "bbox": [45, 20, 145, 60]},
            {"target_id": "t_icon", "point": [220, 120], "bbox": [200, 100, 240, 140]},
            {"target_id": "t_link", "point": [440, 315], "bbox": [400, 300, 480, 330]},
        ]}
        res = sg.score_grounding(gt, pred_xyxy)
        rows = {r["target_id"]: r for r in res["per_target"]}
        self.assertAlmostEqual(rows["t_btn"]["iou"], 2600 / 5400, places=5)
        self.assertFalse(rows["t_btn"]["iou_hit"])  # 0.4815 < 0.5
        self.assertTrue(rows["t_icon"]["iou_hit"])
        self.assertEqual(res["config"]["pred_bbox_format"], "xyxy")
        self.assertEqual(res["summary"]["iou"]["iou_hit_count"], 2)
        self.assertEqual(res["summary"]["iou"]["iou_hit_rate"], 0.666667)
        # 降低阈值后 t_btn 也命中
        res2 = sg.score_grounding(gt, pred_xyxy, iou_threshold=0.4)
        self.assertEqual(res2["summary"]["iou"]["iou_hit_count"], 3)
        # 单条记录覆盖 bbox_format=xyxy（无全局声明，默认 xywh 也不影响它）
        pred_mixed = {"predictions": [
            {"target_id": "t_btn", "point": [60, 40], "bbox": [10, 20, 110, 60], "bbox_format": "xyxy"},
            {"target_id": "t_icon", "point": [220, 120], "bbox": [200, 100, 40, 40], "bbox_format": "xywh"},
        ]}
        res3 = sg.score_grounding(gt, pred_mixed)
        rows3 = {r["target_id"]: r for r in res3["per_target"]}
        self.assertEqual(rows3["t_btn"]["iou"], 1.0)
        self.assertEqual(rows3["t_icon"]["iou"], 1.0)
        # 用 bbox_xyxy 字段（始终按 xyxy 解析）
        pred_alt = {"predictions": [
            {"target_id": "t_btn", "bbox_xyxy": [10, 20, 110, 60]},
        ]}
        res4 = sg.score_grounding(gt, pred_alt)
        self.assertEqual({r["target_id"]: r for r in res4["per_target"]}["t_btn"]["iou"], 1.0)
        self.assertTrue({r["target_id"]: r for r in res4["per_target"]}["t_btn"]["hit"])
        # CLI 级覆盖：bbox 按 xyxy 解析
        res5 = sg.score_grounding(gt, {"predictions": [
            {"target_id": "t_btn", "point": [60, 40], "bbox": [10, 20, 110, 60]}]}, pred_bbox_format="xyxy")
        self.assertEqual({r["target_id"]: r for r in res5["per_target"]}["t_btn"]["iou"], 1.0)

    def test_candidate_list_topk_and_latency(self) -> None:
        gt = _tiny_gt()
        pred = {"predictions": [
            {"target_id": "t_btn", "predictions": [
                {"point": [5, 5], "latency_ms": 123.0},           # top-1 未命中
                {"point": [60, 40], "latency_ms": 150.0},         # top-2 命中
                {"point": [70, 45], "latency_ms": 160.0},
            ]},
            {"target_id": "t_icon", "predictions": [
                {"bbox": [200, 100, 40, 40], "latency_ms": 88.0},  # 只有 bbox -> 中心点命中
                {"point": [220, 120]},
            ]},
            {"target_id": "t_link", "predictions": [
                {"point": [0, 0], "latency_ms": 50.0},
            ]},
        ]}
        res = sg.score_grounding(gt, pred)
        rows = {r["target_id"]: r for r in res["per_target"]}
        btn = rows["t_btn"]
        self.assertFalse(btn["hit"])
        self.assertFalse(btn["center_hit"])
        self.assertEqual(btn["candidate_count"], 3)
        self.assertTrue(btn["any_candidate_hit"])
        self.assertEqual(btn["predicted_by"], "top1_candidates")
        self.assertEqual(btn["latency_ms"], 123.0)
        icon = rows["t_icon"]
        self.assertTrue(icon["hit"])
        self.assertTrue(icon["center_hit"])
        self.assertEqual(icon["point"], [220.0, 120.0])
        self.assertEqual(icon["candidate_count"], 2)
        self.assertEqual(icon["latency_ms"], 88.0)
        self.assertFalse(rows["t_link"]["any_candidate_hit"])
        self.assertEqual(rows["t_link"]["latency_ms"], 50.0)
        s = res["summary"]
        self.assertEqual(s["candidates"]["evaluated"], 3)
        self.assertEqual(s["candidates"]["any_hit"], 2)
        self.assertEqual(s["candidates"]["any_hit_rate"], 0.666667)
        self.assertEqual(s["top1_hits"], 1)       # 仅 t_icon
        self.assertEqual(s["center_hits"], 1)
        self.assertEqual(s["latency_ms"]["count"], 3)
        self.assertEqual(s["latency_ms"]["mean_ms"], 87.0)  # (123+88+50)/3

    def test_mapping_schema(self) -> None:
        gt = _tiny_gt()
        pred = {
            "t_btn": [60, 40],
            "t_icon": {"point": [220, 120], "bbox": [200, 100, 40, 40], "latency_ms": 12.0},
            "t_link": [[0, 0], [440, 315]],
        }
        res = sg.score_grounding(gt, pred)
        rows = {r["target_id"]: r for r in res["per_target"]}
        self.assertTrue(rows["t_btn"]["hit"] and rows["t_btn"]["center_hit"])
        self.assertTrue(rows["t_icon"]["hit"] and rows["t_icon"]["center_hit"])
        self.assertEqual(rows["t_icon"]["iou"], 1.0)
        self.assertFalse(rows["t_link"]["hit"])
        self.assertTrue(rows["t_link"]["any_candidate_hit"])
        self.assertEqual(rows["t_link"]["candidate_count"], 2)
        self.assertEqual(res["summary"]["top1_hits"], 2)
        self.assertEqual(res["summary"]["candidates"]["evaluated"], 1)
        self.assertEqual(res["summary"]["latency_ms"]["count"], 1)

    def test_missing_duplicate_unknown_and_invalid_records(self) -> None:
        gt = _tiny_gt()
        pred = {"predictions": [
            {"target_id": "zzz", "point": [0, 0]},                    # 未知 -> 忽略
            {"target_id": "t_btn", "point": [10, 20]},                # 第一条生效（边界命中）
            {"target_id": "t_btn", "point": [60, 40], "latency_ms": 99.0},  # 重复 -> 忽略
            {"target_id": "t_icon", "predictions": []},               # 空候选 -> invalid / 视为 missing
            {"target_id": "t_link", "bbox": [400, 300, 80, 30]},      # bbox-only -> 预测中心命中
        ]}
        res = sg.score_grounding(gt, pred)
        p = res["predictions"]
        self.assertEqual(p["unknown_target_ids"], ["zzz"])
        self.assertEqual(p["unknown_count"], 1)
        self.assertEqual(p["duplicate_records"], 1)
        self.assertEqual(p["invalid_point_records"], 1)
        self.assertEqual(p["records"], 5)
        self.assertEqual(p["matched"], 2)
        rows = {r["target_id"]: r for r in res["per_target"]}
        self.assertTrue(rows["t_btn"]["hit"])
        self.assertEqual(rows["t_btn"]["point"], [10.0, 20.0])
        self.assertIsNone(rows["t_btn"]["latency_ms"])
        self.assertFalse(rows["t_icon"]["predicted"])
        self.assertTrue(rows["t_link"]["hit"] and rows["t_link"]["center_hit"])
        s = res["summary"]
        self.assertEqual((s["targets"], s["predicted"], s["missing"]), (3, 2, 1))
        self.assertEqual(s["top1_hits"], 2)

    def test_empty_predictions_and_invalid_inputs(self) -> None:
        gt = _tiny_gt()
        res = sg.score_grounding(gt, {"predictions": []})
        self.assertEqual(res["summary"]["predicted"], 0)
        self.assertEqual(res["summary"]["missing"], 3)
        self.assertEqual(res["summary"]["top1_hit_rate"], 0.0)
        self.assertEqual(res["summary"]["center_hit_rate"], 0.0)
        self.assertEqual(res["summary"]["iou"]["evaluated"], 0)
        self.assertIsNone(res["summary"]["iou"]["iou_hit_rate"])
        self.assertIsNone(res["summary"]["latency_ms"]["mean_ms"])

        with self.assertRaises(ValueError):
            sg.score_grounding(gt, {"predictions": [{"point": [1, 2]}]})  # 缺 target_id
        with self.assertRaises(ValueError):
            sg.score_grounding(gt, {"predictions": [{"target_id": "t_btn", "bbox": [0, 0, 0, 10]}]})
        with self.assertRaises(ValueError):
            sg.score_grounding(gt, {"predictions": [{"target_id": "t_btn", "bbox": [10, 20, 100, 40],
                                                     "bbox_format": "foo"}]})
        with self.assertRaises(ValueError):
            sg.score_grounding(gt, {"predictions": [{"target_id": "t_btn", "point": [1, "x"]}]})
        with self.assertRaises(ValueError):
            sg.score_grounding(gt, {"predictions": [{"target_id": "t_btn", "point": [1, 2]}]},
                               center_radius=-1)
        with self.assertRaises(ValueError):
            sg.score_grounding(gt, {"predictions": []}, iou_threshold=1.5)
        with self.assertRaises(ValueError):
            sg.score_grounding({"targets": []}, {"predictions": []})
        bad_gt = _tiny_gt()
        bad_gt["targets"].append(dict(bad_gt["targets"][0]))
        with self.assertRaises(ValueError):
            sg.score_grounding(bad_gt, {"predictions": []})

    def test_paths_are_accepted_and_recorded(self) -> None:
        gt_path = self.tmp_gt_path()
        try:
            pred_path = gt_path.parent / "pred.json"
            pred_path.write_text(json.dumps({"kind": "model", "predictions": [
                {"target_id": "t_btn", "point": [60, 40]}]}), encoding="utf-8")
            res = sg.score_grounding(gt_path, pred_path)
            self.assertEqual(res["ground_truth"]["path"], str(gt_path))
            self.assertEqual(res["predictions"]["path"], str(pred_path))
            self.assertEqual(res["summary"]["top1_hits"], 1)
        finally:
            shutil.rmtree(gt_path.parent, ignore_errors=True)

    def tmp_gt_path(self) -> Path:
        d = Path(tempfile.mkdtemp(prefix="luozi_sg_paths_"))
        p = d / "gt.json"
        p.write_text(json.dumps(_tiny_gt(), ensure_ascii=False), encoding="utf-8")
        return p


# ===========================================================================
# 5) 提交的 examples / results 产物与端到端 CLI
# ===========================================================================
class TestCommittedArtifacts(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.gt = json.loads(GT_PATH.read_text(encoding="utf-8"))
        cls.oracle = json.loads((EXAMPLES_DIR / "oracle_predictions.json").read_text(encoding="utf-8"))
        cls.mock = json.loads((EXAMPLES_DIR / "mock_predictions.json").read_text(encoding="utf-8"))

    def test_examples_match_deterministic_generator(self) -> None:
        self.assertEqual(self.oracle, build_oracle_predictions(self.gt))
        self.assertEqual(self.mock, build_mock_predictions(self.gt, seed=7))
        self.assertEqual(self.mock["kind"], "mock")
        self.assertEqual(self.oracle["kind"], "oracle")
        self.assertIn("NOT a model", self.mock["model"] + " " + self.oracle["model"])
        self.assertIn("mock_synthetic", self.mock["latency_source"])
        self.assertIn("NOT", self.mock["note"])
        self.assertTrue(all("latency_ms" not in p for p in self.oracle["predictions"]))
        self.assertTrue(all("mock_mode" in p for p in self.mock["predictions"]))
        self.assertEqual(self.mock["omitted_target_ids"], self.mock["omitted_target_ids"][:2])
        self.assertEqual(len(self.mock["omitted_target_ids"]), 2)

    def test_oracle_scores_100_percent(self) -> None:
        res = sg.score_grounding(self.gt, self.oracle)
        s = res["summary"]
        self.assertEqual(s["targets"], len(self.gt["targets"]))
        self.assertEqual(s["predicted"], len(self.gt["targets"]))
        self.assertEqual(s["missing"], 0)
        self.assertEqual(s["top1_hits"], len(self.gt["targets"]))
        self.assertEqual(s["top1_hit_rate"], 1.0)
        self.assertEqual(s["center_hits"], len(self.gt["targets"]))
        self.assertEqual(s["center_hit_rate"], 1.0)
        self.assertEqual(s["center_distance_px"]["mean_px"], 0.0)
        self.assertEqual(s["center_distance_px"]["max_px"], 0.0)
        self.assertEqual(s["iou"]["mean"], 1.0)
        self.assertEqual(s["iou"]["iou_hit_rate"], 1.0)
        self.assertEqual(s["latency_ms"]["count"], 0)  # oracle 不带延迟
        self.assertIsNone(s["latency_ms"]["mean_ms"])
        self.assertEqual(res["predictions"]["kind"], "oracle")

    def test_mock_scores_partial_nonzero_and_consistent(self) -> None:
        res = sg.score_grounding(self.gt, self.mock)
        s = res["summary"]
        self.assertEqual(res["predictions"]["kind"], "mock")
        self.assertEqual(s["targets"], 76)
        self.assertEqual(s["predicted"], 74)
        self.assertEqual(s["missing"], 2)
        self.assertGreater(s["top1_hits"], 0)
        self.assertLess(s["top1_hits"], s["targets"])
        self.assertGreater(s["top1_hit_rate"], 0.0)
        self.assertLess(s["top1_hit_rate"], 1.0)
        self.assertGreater(s["center_hits"], 0)
        self.assertLess(s["center_hit_rate"], s["top1_hit_rate"])
        self.assertGreaterEqual(s["center_hits"], 1)
        self.assertGreater(s["center_distance_px"]["mean_px"], 0.0)
        self.assertEqual(s["center_distance_px"]["count"], 74)
        self.assertGreater(s["iou"]["evaluated"], 0)
        self.assertGreater(s["iou"]["mean"], 0.0)
        self.assertLess(s["iou"]["mean"], 1.0)
        self.assertGreater(s["latency_ms"]["count"], 0)
        self.assertGreater(s["latency_ms"]["p95_ms"], s["latency_ms"]["p50_ms"])
        self.assertGreater(s["candidates"]["evaluated"], 0)
        self.assertGreater(s["candidates"]["any_hit_rate"], 0.0)
        self.assertLess(s["candidates"]["any_hit_rate"], 1.0)
        # 与逐目标明细一致
        rows = res["per_target"]
        self.assertEqual(len(rows), 76)
        self.assertEqual(sum(1 for r in rows if r["hit"]), s["top1_hits"])
        self.assertEqual(sum(1 for r in rows if r["center_hit"]), s["center_hits"])
        self.assertEqual(sum(1 for r in rows if r["predicted"]), s["predicted"])
        self.assertEqual(sum(1 for r in rows if r["predicted"] and r["iou"] is not None), s["iou"]["evaluated"])
        self.assertEqual(sum(1 for r in rows if r["any_candidate_hit"] is True), s["candidates"]["any_hit"])
        self.assertEqual(len({r["target_id"] for r in rows}), 76)
        # mock 的 4 种模式都实际出现（确定性 seed=7）
        counts = self.mock["mock_mode_counts"]
        self.assertGreater(counts["center"], 0)
        self.assertGreater(counts["inside"], 0)
        self.assertGreater(counts["near_miss"], 0)
        self.assertGreater(counts["miss"], 0)
        self.assertEqual(sum(counts.values()), 74)
        self.assertEqual(self.mock["multi_candidate_records"], 22)

    def test_committed_result_files_are_current(self) -> None:
        oracle_res = json.loads((RESULTS_DIR / "score_oracle.json").read_text(encoding="utf-8"))
        mock_res = json.loads((RESULTS_DIR / "score_mock.json").read_text(encoding="utf-8"))
        fresh_oracle = sg.score_grounding(self.gt, self.oracle)
        fresh_mock = sg.score_grounding(self.gt, self.mock)
        self.assertEqual(oracle_res["summary"], fresh_oracle["summary"])
        self.assertEqual(oracle_res["per_target"], fresh_oracle["per_target"])
        self.assertEqual(mock_res["summary"], fresh_mock["summary"])
        self.assertEqual(mock_res["per_target"], fresh_mock["per_target"])
        self.assertEqual(mock_res["config"], fresh_mock["config"])
        self.assertEqual(mock_res["predictions"]["kind"], "mock")
        self.assertEqual(oracle_res["predictions"]["kind"], "oracle")

        metrics_res = json.loads((RESULTS_DIR / "metrics_sample.json").read_text(encoding="utf-8"))
        events = metrics_mod.load_events(SAMPLE_TRACES)
        fresh_metrics = metrics_mod.compute_metrics(events)
        self.assertEqual(metrics_res["summary"], fresh_metrics["summary"])
        self.assertEqual(metrics_res["tasks"], fresh_metrics["tasks"])
        self.assertEqual(metrics_res["grounding"], fresh_metrics["grounding"])
        self.assertEqual(metrics_res["latency_ms"], fresh_metrics["latency_ms"])
        self.assertEqual(metrics_res["event_counts"], fresh_metrics["event_counts"])

    def test_cli_score_oracle_mock_and_show_targets(self) -> None:
        d = Path(tempfile.mkdtemp(prefix="luozi_sg_cli_"))
        try:
            oracle_out = d / "oracle.json"
            proc = run_cli(["eval/score_grounding.py", "--predictions", str(EXAMPLES_DIR / "oracle_predictions.json"),
                            "--ground-truth", str(GT_PATH), "--out", str(oracle_out)])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("top-1 hit (point-in-bbox): 76/76 = 100.00%", proc.stdout)
            self.assertIn("MOCK/ORACLE", proc.stdout)  # oracle 也会打诚实性提示
            self.assertTrue(oracle_out.is_file())
            o = json.loads(oracle_out.read_text(encoding="utf-8"))
            self.assertEqual(o["summary"]["top1_hit_rate"], 1.0)

            mock_out = d / "mock.json"
            proc2 = run_cli(["eval/score_grounding.py", "--predictions", str(EXAMPLES_DIR / "mock_predictions.json"),
                             "--ground-truth", str(GT_PATH), "--out", str(mock_out), "--show-targets",
                             "--center-radius", "16", "--iou-threshold", "0.5"])
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertIn("MOCK/ORACLE", proc2.stdout)
            self.assertIn("不可当作任何模型的真实 grounding 成绩", proc2.stdout)
            self.assertIn("逐目标", proc2.stdout)
            self.assertIn("light_web_login__login_button", proc2.stdout)
            self.assertIn("延迟(ms): n=74", proc2.stdout)
            self.assertIn("top-1 hit (point-in-bbox): 57/76 = 75.00%", proc2.stdout)
            m = json.loads(mock_out.read_text(encoding="utf-8"))
            self.assertEqual(m["summary"]["top1_hits"], 57)
            self.assertEqual(m["summary"]["center_hits"], 34)

            err = run_cli(["eval/score_grounding.py", "--predictions", str(d / "missing.json"),
                           "--ground-truth", str(GT_PATH)])
            self.assertEqual(err.returncode, 2)
            self.assertIn("错误", err.stderr)
            err2 = run_cli(["eval/score_grounding.py", "--predictions", str(EXAMPLES_DIR / "oracle_predictions.json"),
                            "--ground-truth", str(d / "no_gt.json")])
            self.assertEqual(err2.returncode, 2)
        finally:
            shutil.rmtree(d, ignore_errors=True)

    def test_cli_print_json_matches_committed_mock(self) -> None:
        proc = run_cli(["eval/score_grounding.py", "--predictions", str(EXAMPLES_DIR / "mock_predictions.json"),
                        "--ground-truth", str(GT_PATH), "--print-json"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        fresh = json.loads(proc.stdout)
        mock_res = json.loads((RESULTS_DIR / "score_mock.json").read_text(encoding="utf-8"))
        self.assertEqual(fresh["summary"], mock_res["summary"])
        self.assertEqual(fresh["per_target"], mock_res["per_target"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""HedgedGrounder 单测（全部离线 fake，不调用真实 API / GUI）。

运行（在 luozi 目录）：
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_hedge -v
或：
    .\\.venv\\Scripts\\python.exe tests\\test_hedge.py
"""
from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402

from grounding.base import GroundingRequest, GroundingResult  # noqa: E402
from grounding.hedge import (  # noqa: E402
    DEFAULT_HEDGE_N,
    ENV_HEDGE,
    ENV_HEDGE_N,
    ENV_HEDGE_WARMUP_ALL,
    HedgedGrounder,
    default_hedge_n,
    is_hedge_enabled,
)

_ENV_KEYS = (ENV_HEDGE, ENV_HEDGE_N, ENV_HEDGE_WARMUP_ALL)


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------
def make_ok(
    x: float = 100.0,
    y: float = 200.0,
    *,
    backend: str = "fake",
    latency_ms: float = 12.5,
    extra: dict | None = None,
) -> GroundingResult:
    return GroundingResult(
        ok=True,
        x=x,
        y=y,
        bbox=(x - 5.0, y - 5.0, x + 5.0, y + 5.0),
        confidence=0.9,
        raw="raw",
        backend=backend,
        latency_ms=latency_ms,
        target="target",
        request_id="rid",
        extra=dict(extra) if extra is not None else {"src": "orig"},
    )


def make_fail(error: str, *, backend: str = "fake", latency_ms: float = 0.0) -> GroundingResult:
    return GroundingResult.failure(
        error,
        backend=backend,
        latency_ms=latency_ms,
        raw="raw-error",
        target="target",
        request_id="rid",
        extra={"src": "orig"},
    )


class FakeGrounder:
    """可配置延迟/门闩/异常的伪 grounder；``locate`` 接受任意 kwargs。"""

    def __init__(
        self,
        name: str = "fake",
        *,
        result=None,
        delay: float = 0.0,
        error: BaseException | None = None,
        gate: threading.Event | None = None,
        started_event: threading.Event | None = None,
        done_event: threading.Event | None = None,
        result_factory=None,
        warmup_delay: float = 0.0,
        warmup_error: BaseException | None = None,
        warmup_barrier: threading.Barrier | None = None,
        close_error: BaseException | None = None,
    ) -> None:
        self.name = name
        self.backend = name
        self.result = result
        self.delay = float(delay)
        self.error = error
        self.gate = gate
        self.started_event = started_event
        self.done_event = done_event
        self.result_factory = result_factory
        self.warmup_delay = float(warmup_delay)
        self.warmup_error = warmup_error
        self.warmup_barrier = warmup_barrier
        self.close_error = close_error
        self.calls: list[dict] = []
        self.warmups: list[dict] = []
        self.close_calls = 0
        self._lock = threading.Lock()

    def locate(self, frame, instruction, **kwargs):
        with self._lock:
            self.calls.append({"frame": frame, "instruction": instruction, "kwargs": dict(kwargs)})
        if self.started_event is not None:
            self.started_event.set()
        if self.gate is not None:
            self.gate.wait(timeout=5.0)
        if self.delay:
            time.sleep(self.delay)
        try:
            if self.error is not None:
                raise self.error
            if self.result_factory is not None:
                return self.result_factory(frame, instruction, **kwargs)
            return self.result
        finally:
            if self.done_event is not None:
                self.done_event.set()

    def warmup(self, run_inference: bool = False):
        with self._lock:
            self.warmups.append({"run_inference": run_inference})
        if self.warmup_barrier is not None:
            self.warmup_barrier.wait(timeout=2.0)
        if self.warmup_delay:
            time.sleep(self.warmup_delay)
        if self.warmup_error is not None:
            raise self.warmup_error
        return GroundingResult(ok=True, backend=self.name)

    def close(self) -> None:
        with self._lock:
            self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error


class StrictLocateGrounder:
    """只有 ``locate(frame, instruction)``：不接受任何额外 kwargs。"""

    def __init__(
        self,
        name: str,
        result,
        *,
        gate: threading.Event | None = None,
        started_event: threading.Event | None = None,
        done_event: threading.Event | None = None,
    ) -> None:
        self.name = name
        self.backend = name
        self.result = result
        self.gate = gate
        self.started_event = started_event
        self.done_event = done_event
        self.calls: list[tuple] = []

    def locate(self, frame, instruction):
        self.calls.append((frame, instruction))
        if self.started_event is not None:
            self.started_event.set()
        if self.gate is not None:
            self.gate.wait(timeout=5.0)
        try:
            return self.result
        finally:
            if self.done_event is not None:
                self.done_event.set()


class GroundOnlyFake:
    """只有 ``ground(request)`` 的 grounder（走 vision_policy 宽容适配）。"""

    def __init__(self, name: str = "groundonly", result=None) -> None:
        self.name = name
        self.backend = name
        self.result = result
        self.requests: list = []

    def ground(self, request):
        self.requests.append(request)
        return self.result


def wait_until(predicate, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return bool(predicate())


# ---------------------------------------------------------------------------
# 测试
# ---------------------------------------------------------------------------
class HedgeTests(unittest.TestCase):
    maxDiff = None

    def setUp(self) -> None:
        self._saved_env = {k: os.environ.pop(k, None) for k in _ENV_KEYS}

    def tearDown(self) -> None:
        for key, value in self._saved_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

    # -- 1 ----------------------------------------------------------------
    def test_slow_and_fast_returns_fast_winner(self):
        slow_started = threading.Event()
        slow_done = threading.Event()
        slow = FakeGrounder(
            "slow",
            result=make_ok(1.0, 1.0, backend="slow"),
            delay=0.55,
            started_event=slow_started,
            done_event=slow_done,
        )
        # fast 等 slow 真正开始后再返回，确保慢请求一定已发出、只是尚未完成。
        fast = FakeGrounder(
            "fast",
            result=make_ok(2.0, 2.0, backend="fast", latency_ms=15.0),
            delay=0.02,
            gate=slow_started,
        )
        hedge = HedgedGrounder([slow, fast])
        self.assertEqual(hedge.hedge_n, 2)
        self.assertEqual(hedge.backend, hedge.name)
        self.assertIn("hedge2", hedge.name)

        t0 = time.perf_counter()
        res = hedge.locate(object(), "点击保存按钮", request_id="req-1", screen_size=(1920, 1080))
        wall_ms = (time.perf_counter() - t0) * 1000.0

        self.assertTrue(res.ok)
        self.assertEqual((res.x, res.y), (2.0, 2.0))
        self.assertEqual(res.backend, "fast")
        ex = res.extra
        self.assertIs(ex["hedged"], True)
        self.assertEqual(ex["hedge_outcome"], "ok")
        self.assertEqual(ex["hedge_n"], 2)
        self.assertEqual(ex["hedge_winner_index"], 1)
        self.assertEqual(ex["hedge_winner_backend"], "fast")
        self.assertAlmostEqual(ex["hedge_winner_latency_ms"], 15.0, places=3)
        self.assertEqual(ex["src"], "orig")
        self.assertGreater(ex["hedge_elapsed_ms"], 0.0)
        self.assertEqual(res.latency_ms, ex["hedge_elapsed_ms"])
        self.assertLess(wall_ms, 350.0, f"第一个成功应立刻返回，实际 {wall_ms:.1f}ms")
        self.assertFalse(slow_done.is_set(), "winner 返回时慢请求应尚未结束")

        self.assertTrue(slow_done.wait(2.0))
        self.assertEqual(len(slow.calls), 1)
        self.assertEqual(len(fast.calls), 1)
        self.assertEqual(slow.calls[0]["kwargs"].get("request_id"), "req-1")
        self.assertEqual(slow.calls[0]["kwargs"].get("screen_size"), (1920, 1080))

    # -- 2 ----------------------------------------------------------------
    def test_returns_before_blocked_slow_grounder_finishes(self):
        gate = threading.Event()
        slow_done = threading.Event()
        slow = FakeGrounder(
            "slow", result=make_ok(1.0, 1.0, backend="slow"), gate=gate, done_event=slow_done
        )
        fast = FakeGrounder("fast", result=make_ok(7.0, 8.0, backend="fast"))
        hedge = HedgedGrounder([slow, fast])
        t0 = time.perf_counter()
        res = hedge.locate(None, "点击确定")
        wall_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(res.ok)
        self.assertEqual(res.x, 7.0)
        self.assertEqual(res.y, 8.0)
        self.assertEqual(res.extra["hedge_winner_index"], 1)
        self.assertLess(wall_ms, 600.0, "不应等待被门闩阻塞的慢请求")
        self.assertFalse(slow_done.is_set(), "返回时慢请求仍被阻塞")
        gate.set()
        self.assertTrue(slow_done.wait(2.0))

    # -- 3 ----------------------------------------------------------------
    def test_first_fails_second_succeeds(self):
        first = FakeGrounder("first", result=make_fail("first failed", backend="first"), delay=0.01)
        second = FakeGrounder("second", result=make_ok(42.0, 43.0, backend="second"), delay=0.08)
        hedge = HedgedGrounder([first, second])
        res = hedge.locate(None, "打开设置")
        self.assertTrue(res.ok)
        self.assertEqual((res.x, res.y), (42.0, 43.0))
        ex = res.extra
        self.assertIs(ex["hedged"], True)
        self.assertEqual(ex["hedge_outcome"], "ok")
        self.assertEqual(ex["hedge_winner_index"], 1)
        self.assertEqual(ex["hedge_winner_backend"], "second")
        self.assertIsNone(res.error)
        self.assertEqual(len(first.calls), 1)
        self.assertEqual(len(second.calls), 1)

    # -- 4 ----------------------------------------------------------------
    def test_first_ok_does_not_wait_for_late_failing_second(self):
        slow_started = threading.Event()
        slow_done = threading.Event()
        slow = FakeGrounder(
            "slow",
            error=RuntimeError("late boom"),
            delay=0.5,
            started_event=slow_started,
            done_event=slow_done,
        )
        fast = FakeGrounder(
            "fast", result=make_ok(5.0, 6.0, backend="fast"), delay=0.02, gate=slow_started
        )
        hedge = HedgedGrounder([fast, slow])
        t0 = time.perf_counter()
        res = hedge.locate(None, "点击取消")
        wall_ms = (time.perf_counter() - t0) * 1000.0
        self.assertTrue(res.ok)
        self.assertEqual((res.x, res.y), (5.0, 6.0))
        self.assertEqual(res.extra["hedge_winner_index"], 0)
        self.assertLess(wall_ms, 350.0)
        self.assertFalse(slow_done.is_set())
        self.assertTrue(slow_done.wait(2.0))
        self.assertEqual(len(slow.calls), 1)

    # -- 5 ----------------------------------------------------------------
    def test_all_fail_returns_one_failure_with_attempts(self):
        orig_a = make_fail("alpha failed", backend="a")
        orig_b = make_fail("beta failed", backend="b")
        a = FakeGrounder("a", result=orig_a, delay=0.01)
        b = FakeGrounder("b", result=orig_b, delay=0.06)
        hedge = HedgedGrounder([a, b])
        res = hedge.locate(None, "点击保存")
        self.assertIsInstance(res, GroundingResult)
        self.assertFalse(res.ok)
        self.assertIsNone(res.x)
        self.assertIsNone(res.y)
        self.assertIn("all 2 hedged grounders failed", res.error or "")
        self.assertIn("[0] alpha failed", res.error or "")
        self.assertIn("[1] beta failed", res.error or "")
        ex = res.extra
        self.assertIs(ex["hedged"], True)
        self.assertEqual(ex["hedge_outcome"], "all_failed")
        self.assertEqual(ex["hedge_n"], 2)
        self.assertIsNone(ex["hedge_winner_index"])
        attempts = ex["hedge_attempts"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual([item["index"] for item in attempts], [0, 1])
        self.assertEqual([item["ok"] for item in attempts], [False, False])
        self.assertEqual([item["backend"] for item in attempts], ["a", "b"])
        self.assertIn("alpha failed", attempts[0]["error"])
        self.assertIn("beta failed", attempts[1]["error"])
        self.assertGreaterEqual(attempts[1]["latency_ms"], 30.0)
        self.assertEqual(res.latency_ms, ex["hedge_elapsed_ms"])

        # 原对象不被污染
        self.assertIsNot(res, orig_a)
        self.assertEqual(orig_a.error, "alpha failed")
        self.assertEqual(orig_a.extra, {"src": "orig"})
        self.assertEqual(orig_a.latency_ms, 0.0)

        snap = hedge.snapshot()
        self.assertEqual(snap["stats"]["calls_hedged"], 1)
        self.assertEqual(snap["stats"]["all_failed"], 1)
        self.assertEqual(snap["stats"]["wins_by_index"], [0, 0])
        self.assertEqual(snap["stats"]["inflight"], 0)

    # -- 6 ----------------------------------------------------------------
    def test_all_raise_is_converted_to_failure_result(self):
        a = FakeGrounder("a", error=ValueError("boom-a"))
        b = FakeGrounder("b", error=RuntimeError("boom-b"), delay=0.03)
        hedge = HedgedGrounder([a, b])
        res = hedge.locate(None, "打开设置")  # 不抛异常
        self.assertIsInstance(res, GroundingResult)
        self.assertFalse(res.ok)
        self.assertIn("all 2 hedged grounders failed", res.error or "")
        self.assertIn("ValueError: boom-a", res.error or "")
        self.assertIn("RuntimeError: boom-b", res.error or "")
        attempts = res.extra["hedge_attempts"]
        self.assertEqual(len(attempts), 2)
        self.assertEqual(res.extra["hedge_outcome"], "all_failed")
        self.assertIsNone(res.extra["hedge_winner_index"])

    # -- 7 ----------------------------------------------------------------
    def test_one_path_raises_other_succeeds(self):
        a = FakeGrounder("a", error=RuntimeError("kaboom"))
        b = FakeGrounder("b", result=make_ok(9.0, 9.0, backend="b"), delay=0.05)
        hedge = HedgedGrounder([a, b])
        res = hedge.locate(None, "点击登录")
        self.assertTrue(res.ok)
        self.assertEqual((res.x, res.y), (9.0, 9.0))
        self.assertEqual(res.extra["hedge_winner_index"], 1)
        self.assertEqual(res.extra["hedge_winner_backend"], "b")
        self.assertIsNone(res.error)

    # -- 8 ----------------------------------------------------------------
    def test_grounder_returning_none_counts_as_failure(self):
        a = FakeGrounder("a", result=None)
        b = FakeGrounder("b", result=make_ok(3.0, 4.0, backend="b"), delay=0.05)
        res = HedgedGrounder([a, b]).locate(None, "go")
        self.assertTrue(res.ok)
        self.assertEqual((res.x, res.y), (3.0, 4.0))
        self.assertEqual(res.extra["hedge_winner_index"], 1)

        c = FakeGrounder("c", result=None)
        d = FakeGrounder("d", result=None, delay=0.02)
        res2 = HedgedGrounder([c, d]).locate(None, "go")
        self.assertFalse(res2.ok)
        self.assertIn("all 2 hedged grounders failed", res2.error or "")
        self.assertIn("grounder returned None", res2.extra["hedge_attempts"][0]["error"])
        self.assertIn("grounder returned None", res2.extra["hedge_attempts"][1]["error"])

    # -- 9 ----------------------------------------------------------------
    def test_transparent_for_hedge_n_at_most_one(self):
        for n in (1, 0, -2):
            with self.subTest(hedge_n=n):
                a = FakeGrounder(
                    f"a{n}",
                    result=make_ok(1.0, 2.0, backend=f"a{n}", latency_ms=77.0, extra={"orig": 1}),
                )
                b = FakeGrounder(f"b{n}", result=make_ok(9.0, 9.0, backend=f"b{n}"))
                hedge = HedgedGrounder([a, b], hedge_n=n)
                self.assertEqual(hedge.hedge_n, 1)
                self.assertEqual(hedge.name, a.name)
                self.assertEqual(hedge.backend, a.name)
                res = hedge.locate(object(), "go", request_id="r")
                self.assertTrue(res.ok)
                self.assertEqual((res.x, res.y), (1.0, 2.0))
                self.assertEqual(len(a.calls), 1)
                self.assertEqual(b.calls, [], "透明模式不得调用第二个 grounder")
                self.assertNotIn("hedged", res.extra)
                self.assertEqual(res.extra, {"orig": 1})
                self.assertEqual(res.latency_ms, 77.0, "透明模式保持底层 latency_ms")
                self.assertIsNot(res, a.result)
                self.assertIsNot(res.extra, a.result.extra)
                snap = hedge.snapshot()
                self.assertEqual(snap["stats"]["calls_total"], 1)
                self.assertEqual(snap["stats"]["calls_transparent"], 1)
                self.assertEqual(snap["stats"]["calls_hedged"], 0)
                self.assertEqual(snap["stats"]["wins_by_index"], [1, 0])

    # -- 10 ---------------------------------------------------------------
    def test_single_grounder_and_default_hedge_n(self):
        only = FakeGrounder("only", result=make_ok(4.0, 5.0, backend="only"))
        hedge = HedgedGrounder([only])
        self.assertEqual(DEFAULT_HEDGE_N, 2)
        self.assertEqual(hedge.hedge_n, 1)
        self.assertEqual(hedge.name, "only")
        res = hedge.locate(None, "go")
        self.assertTrue(res.ok)
        self.assertEqual((res.x, res.y), (4.0, 5.0))
        self.assertNotIn("hedged", res.extra)
        self.assertEqual(len(only.calls), 1)

    # -- 11 ---------------------------------------------------------------
    def test_env_gating_and_helpers(self):
        self.assertFalse(is_hedge_enabled(), "engine 自动包装默认关闭（opt-in）")
        with mock.patch.dict(os.environ, {ENV_HEDGE: "1"}, clear=False):
            self.assertTrue(is_hedge_enabled())
        with mock.patch.dict(os.environ, {ENV_HEDGE: "off"}, clear=False):
            self.assertFalse(is_hedge_enabled())

        self.assertEqual(default_hedge_n(), 2)
        with mock.patch.dict(os.environ, {ENV_HEDGE_N: "3"}, clear=False):
            self.assertEqual(default_hedge_n(), 3)
        with mock.patch.dict(os.environ, {ENV_HEDGE_N: "nope"}, clear=False):
            self.assertEqual(default_hedge_n(), 2)
        with mock.patch.dict(os.environ, {ENV_HEDGE_N: "0"}, clear=False):
            self.assertEqual(default_hedge_n(), 1)
        with mock.patch.dict(os.environ, {ENV_HEDGE_N: "99"}, clear=False):
            self.assertEqual(default_hedge_n(), 8)

        # env 显式关闭：即便显式构造也透明（只调第一个）
        a = FakeGrounder("a", result=make_ok(1.0, 1.0, backend="a"))
        b = FakeGrounder("b", result=make_ok(2.0, 2.0, backend="b"))
        with mock.patch.dict(os.environ, {ENV_HEDGE: "0"}, clear=False):
            hedge = HedgedGrounder([a, b], hedge_n=2)
            self.assertFalse(hedge.enabled)
            self.assertEqual(hedge.hedge_n, 1)
            res = hedge.locate(None, "go")
            self.assertTrue(res.ok)
            self.assertEqual(res.x, 1.0)
            self.assertEqual(b.calls, [])
            self.assertNotIn("hedged", res.extra)

        # 显式 enabled=False 同理
        c = FakeGrounder("c", result=make_ok(3.0, 3.0, backend="c"))
        d = FakeGrounder("d", result=make_ok(4.0, 4.0, backend="d"))
        hedge2 = HedgedGrounder([c, d], hedge_n=2, enabled=False)
        res2 = hedge2.locate(None, "go")
        self.assertTrue(res2.ok)
        self.assertEqual(res2.x, 3.0)
        self.assertEqual(d.calls, [])
        self.assertNotIn("hedged", res2.extra)

        # env 未设置且 enabled=None：显式构造默认开启
        e = FakeGrounder("e", result=make_ok(5.0, 5.0, backend="e"))
        f = FakeGrounder("f", result=make_ok(6.0, 6.0, backend="f"), delay=0.1)
        hedge3 = HedgedGrounder([e, f], hedge_n=2)
        self.assertTrue(hedge3.enabled)
        self.assertEqual(hedge3.hedge_n, 2)
        res3 = hedge3.locate(None, "go")
        self.assertIs(res3.extra["hedged"], True)
        self.assertEqual(res3.extra["hedge_n"], 2)

        # hedge_n=None 时读取 LUOZI_HEDGE_N
        gs = [FakeGrounder(f"g{i}", result=make_ok(float(i), 0.0, backend=f"g{i}")) for i in range(3)]
        with mock.patch.dict(os.environ, {ENV_HEDGE_N: "3"}, clear=False):
            hedge4 = HedgedGrounder(gs, hedge_n=None)
            self.assertEqual(hedge4.hedge_n, 3)
            res4 = hedge4.locate(None, "go")
            self.assertEqual(res4.extra["hedge_n"], 3)
            self.assertTrue(wait_until(lambda: all(len(g.calls) == 1 for g in gs)))

    # -- 12 ---------------------------------------------------------------
    def test_result_copy_does_not_mutate_original(self):
        orig = make_ok(11.0, 12.0, backend="a", latency_ms=12.5, extra={"orig": "keep"})
        slow_started = threading.Event()
        slow_done = threading.Event()
        a = FakeGrounder("a", result=orig, delay=0.01, gate=slow_started)
        b = FakeGrounder(
            "b",
            result=make_ok(99.0, 99.0, backend="b"),
            delay=0.35,
            started_event=slow_started,
            done_event=slow_done,
        )
        res = HedgedGrounder([a, b]).locate(None, "go")
        self.assertTrue(res.ok)
        self.assertIsNot(res, orig)
        self.assertIsNot(res.extra, orig.extra)
        self.assertEqual(orig.extra, {"orig": "keep"})
        self.assertEqual(orig.latency_ms, 12.5)
        self.assertEqual(res.extra["orig"], "keep")
        self.assertIs(res.extra["hedged"], True)
        res.extra["mutated"] = 1
        self.assertNotIn("mutated", orig.extra)
        self.assertTrue(slow_done.wait(2.0))

        # dict 形态结果同样克隆/标注，不改原 dict
        original_dict = {
            "ok": True,
            "x": 3.0,
            "y": 4.0,
            "latency_ms": 9.0,
            "extra": {"k": "v"},
        }
        dict_slow_started = threading.Event()
        dict_done = threading.Event()
        d = FakeGrounder("dict", result=original_dict, delay=0.01, gate=dict_slow_started)
        slow = FakeGrounder(
            "slow",
            result=make_ok(1.0, 1.0),
            delay=0.35,
            started_event=dict_slow_started,
            done_event=dict_done,
        )
        res2 = HedgedGrounder([d, slow]).locate(None, "go")
        self.assertIsInstance(res2, dict)
        self.assertIsNot(res2, original_dict)
        self.assertEqual(res2["x"], 3.0)
        self.assertIs(res2["extra"]["hedged"], True)
        self.assertEqual(res2["extra"]["k"], "v")
        self.assertEqual(res2["latency_ms"], res2["extra"]["hedge_elapsed_ms"])
        self.assertEqual(original_dict["extra"], {"k": "v"})
        self.assertEqual(original_dict["latency_ms"], 9.0)
        self.assertTrue(dict_done.wait(2.0))

    # -- 13 ---------------------------------------------------------------
    def test_dict_failure_is_annotated_without_mutation(self):
        d1 = {"ok": False, "error": "dict-alpha", "latency_ms": 5.0, "extra": {"src": "d1"}}
        d2 = {"ok": False, "error": "dict-beta", "latency_ms": 7.0, "extra": {"src": "d2"}}
        a = FakeGrounder("a", result=d1, delay=0.01)
        b = FakeGrounder("b", result=d2, delay=0.05)
        res = HedgedGrounder([a, b]).locate(None, "go")
        self.assertIsInstance(res, dict)
        self.assertFalse(res["ok"])
        self.assertIn("all 2 hedged grounders failed", res["error"])
        self.assertIn("dict-alpha", res["error"])
        self.assertIn("dict-beta", res["error"])
        ex = res["extra"]
        self.assertIs(ex["hedged"], True)
        self.assertEqual(ex["hedge_outcome"], "all_failed")
        self.assertEqual(len(ex["hedge_attempts"]), 2)
        self.assertEqual(res["latency_ms"], ex["hedge_elapsed_ms"])
        self.assertEqual(d1, {"ok": False, "error": "dict-alpha", "latency_ms": 5.0, "extra": {"src": "d1"}})
        self.assertEqual(d1["extra"], {"src": "d1"})
        self.assertIsNot(res, d1)

    # -- 14 ---------------------------------------------------------------
    def test_hedge_n_clamped_to_available_grounders(self):
        done = [threading.Event() for _ in range(3)]
        started = [threading.Event() for _ in range(3)]
        gs = [
            FakeGrounder(
                f"g{i}",
                result=make_ok(float(i + 1), 0.0, backend=f"g{i}"),
                delay=0.02 * (i + 1),
                done_event=done[i],
                started_event=started[i],
            )
            for i in range(3)
        ]
        hedge = HedgedGrounder(gs, hedge_n=5)
        self.assertEqual(hedge.hedge_n, 3)
        self.assertEqual(hedge.configured_hedge_n, 5)
        self.assertIn("hedge3", hedge.name)
        res = hedge.locate(None, "go")
        self.assertTrue(res.ok)
        self.assertEqual(res.extra["hedge_n"], 3)
        self.assertIn(res.extra["hedge_winner_index"], (0, 1, 2))
        for i in range(3):
            self.assertTrue(started[i].wait(2.0), f"g{i} 应被并发发出")
            self.assertTrue(done[i].wait(2.0))
            self.assertEqual(len(gs[i].calls), 1)

        # 默认 hedge_n=2：第三个不打
        events_a = [threading.Event() for _ in range(2)]
        events_b = [threading.Event() for _ in range(2)]
        gs2 = [
            FakeGrounder(
                f"h{i}",
                result=make_ok(float(i + 1), 0.0, backend=f"h{i}"),
                delay=0.02,
                started_event=events_a[i],
                done_event=events_b[i],
            )
            for i in range(2)
        ]
        extra_one = FakeGrounder("unused", result=make_ok(99.0, 99.0))
        hedge2 = HedgedGrounder(gs2 + [extra_one])
        self.assertEqual(hedge2.hedge_n, 2)
        res2 = hedge2.locate(None, "go")
        self.assertTrue(res2.ok)
        self.assertEqual(res2.extra["hedge_n"], 2)
        for i in range(2):
            self.assertTrue(events_a[i].wait(2.0))
            self.assertTrue(events_b[i].wait(2.0))
        time.sleep(0.05)
        self.assertEqual(extra_one.calls, [], "超出 hedge_n 的 grounder 不应被调用")

    # -- 15 ---------------------------------------------------------------
    def test_strict_signature_and_kwargs_forwarding(self):
        img = Image.new("RGB", (32, 24), (1, 2, 3))
        capture_started = threading.Event()
        capture_done = threading.Event()
        # strict 等 capture 真正开始后再返回，保证两路都已发出且 capture 收到 kwargs。
        strict = StrictLocateGrounder(
            "strict",
            make_ok(1.0, 2.0, backend="strict"),
            gate=capture_started,
        )
        capture = FakeGrounder(
            "capture",
            result=make_ok(8.0, 9.0, backend="capture"),
            delay=0.08,
            started_event=capture_started,
            done_event=capture_done,
        )
        hedge = HedgedGrounder([strict, capture])
        res = hedge.locate(
            img,
            "点击确定",
            request_id="rid-1",
            screen_origin=(10, 20),
            screen_size=(1920, 1080),
            frame_scale=(2.0, 1.5),
            max_new_tokens=32,
        )
        self.assertTrue(res.ok)
        self.assertTrue(capture_done.wait(2.0))
        self.assertEqual(len(strict.calls), 1)
        self.assertEqual(strict.calls[0], (img, "点击确定"), "仅两参 locate 不应收到额外 kwargs")
        self.assertEqual(
            capture.calls[0]["kwargs"],
            {
                "request_id": "rid-1",
                "screen_origin": (10, 20),
                "screen_size": (1920, 1080),
                "frame_scale": (2.0, 1.5),
                "max_new_tokens": 32,
            },
        )

        # 只有严格两参 locate 的透明代理也能工作
        res2 = HedgedGrounder([strict], hedge_n=2).locate(img, "go", request_id="r2")
        self.assertTrue(res2.ok)
        self.assertEqual(len(strict.calls), 2)
        self.assertEqual(strict.calls[1], (img, "go"))
        self.assertNotIn("hedged", res2.extra)

        # None 值不转发（保持底层默认）
        res3 = HedgedGrounder([capture], hedge_n=1).locate(
            img, "go3", request_id=None, screen_origin=None, screen_size=None, frame_scale=None
        )
        self.assertTrue(res3.ok)
        self.assertEqual(capture.calls[-1]["kwargs"], {})

    # -- 16 ---------------------------------------------------------------
    def test_ground_only_grounder_supported(self):
        img = Image.new("RGB", (20, 10), (0, 0, 0))
        g = GroundOnlyFake("groundonly", result=make_ok(5.0, 6.0, backend="groundonly"))
        hedge = HedgedGrounder([g])
        self.assertEqual(hedge.hedge_n, 1)
        res = hedge.locate(
            img,
            "打开设置",
            request_id="rg-1",
            screen_origin=(5, 6),
            screen_size=(800, 600),
            frame_scale=(2.0, 2.0),
        )
        self.assertTrue(res.ok)
        self.assertEqual((res.x, res.y), (5.0, 6.0))
        self.assertNotIn("hedged", res.extra)
        self.assertEqual(len(g.requests), 1)
        request = g.requests[0]
        self.assertIsInstance(request, GroundingRequest)
        self.assertEqual(request.instruction, "打开设置")
        self.assertEqual(request.request_id, "rg-1")
        self.assertEqual(request.screen_origin, (5, 6))
        self.assertEqual(request.screen_size, (800, 600))
        self.assertEqual(request.frame_scale, (2.0, 2.0))
        self.assertEqual(request.screenshot.size, (20, 10))

    # -- 17 ---------------------------------------------------------------
    def test_warmup_all_concurrent_and_close_idempotent(self):
        barrier = threading.Barrier(2)
        a = FakeGrounder("a", result=make_ok(1.0, 1.0), warmup_barrier=barrier)
        b = FakeGrounder("b", result=make_ok(2.0, 2.0), warmup_barrier=barrier)
        hedge = HedgedGrounder([a, b])
        r = hedge.warmup(True)
        self.assertTrue(r.ok, r.error)
        self.assertEqual(a.warmups, [{"run_inference": True}], "两路必须并发预热（Barrier 证明）")
        self.assertEqual(b.warmups, [{"run_inference": True}])
        ex = r.extra
        self.assertEqual(ex["hedge_warmup_mode"], "all")
        self.assertEqual([item["backend"] for item in ex["hedge_warmup"]], ["a", "b"])
        self.assertTrue(all(item["ok"] for item in ex["hedge_warmup"]))

        # warm_all=False：只预热第一个，且 run_inference 透传
        c = FakeGrounder("c", result=make_ok(1.0, 1.0))
        d = FakeGrounder("d", result=make_ok(2.0, 2.0))
        r2 = HedgedGrounder([c, d]).warmup(False, warm_all=False)
        self.assertTrue(r2.ok)
        self.assertEqual(c.warmups, [{"run_inference": False}])
        self.assertEqual(d.warmups, [])
        self.assertEqual(r2.extra["hedge_warmup_mode"], "first")

        # 透明模式只预热第一个
        e = FakeGrounder("e", result=make_ok(1.0, 1.0))
        f = FakeGrounder("f", result=make_ok(2.0, 2.0))
        r3 = HedgedGrounder([e, f], hedge_n=1).warmup(True)
        self.assertTrue(r3.ok)
        self.assertEqual(len(e.warmups), 1)
        self.assertEqual(f.warmups, [])
        self.assertEqual(r3.extra["hedge_warmup_mode"], "first")

        # 没有 warmup 方法的 grounder：跳过但不失败
        strict = StrictLocateGrounder("strict", make_ok(1.0, 1.0))
        r4 = HedgedGrounder([strict]).warmup(True)
        self.assertTrue(r4.ok)
        self.assertTrue(r4.extra["hedge_warmup"][0]["skipped"])

        # close：关闭所有、幂等、之后 locate/warmup 返回失败且不调用底层
        hedge.close()
        self.assertEqual(a.close_calls, 1)
        self.assertEqual(b.close_calls, 1)
        self.assertTrue(hedge.closed)
        hedge.close()
        self.assertEqual(a.close_calls, 1)
        self.assertEqual(b.close_calls, 1)
        closed_res = hedge.locate(None, "go")
        self.assertFalse(closed_res.ok)
        self.assertIn("closed", closed_res.error or "")
        self.assertEqual(a.calls, [])
        self.assertEqual(b.calls, [])
        closed_warm = hedge.warmup(True)
        self.assertFalse(closed_warm.ok)
        self.assertIn("closed", closed_warm.error or "")

        # 个别 close 抛异常不影响其它 grounder，也不外抛
        g = FakeGrounder("g", close_error=RuntimeError("close boom"))
        k = FakeGrounder("k")
        hedge2 = HedgedGrounder([g, k])
        hedge2.close()
        self.assertEqual(g.close_calls, 1)
        self.assertEqual(k.close_calls, 1)
        self.assertTrue(hedge2.closed)

    # -- 18 ---------------------------------------------------------------
    def test_thread_safe_concurrent_locate_calls(self):
        def echo(frame, instruction, **kwargs):
            return GroundingResult(
                ok=True,
                x=float(len(instruction)),
                y=1.0,
                backend="echo",
                latency_ms=0.2,
                target=instruction,
                request_id=kwargs.get("request_id"),
                extra={},
            )

        a = FakeGrounder("a", result_factory=echo, delay=0.005)
        b = FakeGrounder("b", result_factory=echo, delay=0.01)
        hedge = HedgedGrounder([a, b])
        n = 8
        barrier = threading.Barrier(n)

        def call(i: int):
            barrier.wait(timeout=3.0)
            res = hedge.locate(object(), f"目标{i}", request_id=f"r{i}")
            return i, res

        with ThreadPoolExecutor(max_workers=n) as pool:
            results = list(pool.map(call, range(n)))

        for i, res in results:
            self.assertTrue(res.ok, f"call {i} failed: {res.error}")
            self.assertEqual(res.target, f"目标{i}")
            self.assertEqual(res.request_id, f"r{i}")
            self.assertEqual(res.x, float(len(f"目标{i}")))
            self.assertIs(res.extra["hedged"], True)
            self.assertIn(res.extra["hedge_winner_index"], (0, 1))
        self.assertTrue(wait_until(lambda: len(a.calls) == n and len(b.calls) == n, 3.0))
        snap = hedge.snapshot()
        stats = snap["stats"]
        self.assertEqual(stats["calls_total"], n)
        self.assertEqual(stats["calls_hedged"], n)
        self.assertEqual(stats["calls_transparent"], 0)
        self.assertEqual(stats["inflight"], 0)
        self.assertEqual(stats["all_failed"], 0)
        self.assertEqual(sum(stats["wins_by_index"]), n)
        self.assertEqual(stats["wins_by_index"][0] + stats["wins_by_index"][1], n)
        self.assertEqual(snap["hedge_n"], 2)

    # -- 19 ---------------------------------------------------------------
    def test_empty_and_incapable_grounders_never_raise(self):
        hedge = HedgedGrounder([])
        self.assertEqual(hedge.name, "hedge0")
        self.assertEqual(hedge.hedge_n, 0)
        res = hedge.locate(None, "go")
        self.assertFalse(res.ok)
        self.assertIn("no grounders", res.error or "")
        self.assertIs(res.extra["hedged"], False)
        self.assertEqual(res.extra["hedge_outcome"], "no_grounders")
        rw = hedge.warmup()
        self.assertTrue(rw.ok)
        self.assertEqual(rw.extra["hedge_warmup_mode"], "none")
        self.assertEqual(rw.extra["hedge_warmup"], [])
        hedge.close()
        hedge.close()

        # 没有 locate/ground 的对象：透明模式下变成失败结果，不抛
        bad = object()
        rb = HedgedGrounder([bad]).locate(object(), "go")
        self.assertFalse(rb.ok)
        self.assertIn("grounder must implement", rb.error or "")

        # 对冲时一路坏、一路好 → 好者胜出
        good = FakeGrounder("good", result=make_ok(3.0, 3.0, backend="good"), delay=0.05)
        rc = HedgedGrounder([bad, good]).locate(object(), "go")
        self.assertTrue(rc.ok)
        self.assertEqual(rc.extra["hedge_winner_index"], 1)

        # 两路都坏 → 汇总失败，不抛
        rd = HedgedGrounder([object(), object()]).locate(object(), "go")
        self.assertFalse(rd.ok)
        self.assertEqual(len(rd.extra["hedge_attempts"]), 2)
        self.assertIn("grounder must implement", rd.error or "")

        # 全是对象但缺少能力 + close 缺失：close 不抛
        h2 = HedgedGrounder([object(), object()])
        h2.close()
        self.assertTrue(h2.closed)

    # -- 20 ---------------------------------------------------------------
    def test_warmup_failure_is_reported_not_raised(self):
        a = FakeGrounder("a", result=make_ok())
        b = FakeGrounder("b", result=make_ok(), warmup_error=RuntimeError("warm boom"))
        r = HedgedGrounder([a, b]).warmup(True)
        self.assertFalse(r.ok)
        self.assertIn("warm boom", r.error or "")
        per = r.extra["hedge_warmup"]
        self.assertEqual([item["ok"] for item in per], [True, False])
        self.assertIn("warm boom", per[1]["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

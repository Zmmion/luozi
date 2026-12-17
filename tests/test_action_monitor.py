"""Offline unit tests for ``luozi/action_monitor.py`` (v0.7 self-correction monitor).

The tests are written against the *current* module semantics (lead's compact
implementation): per-turn ``reflections`` vs cumulative ``total_*`` counters,
``ignored`` bookkeeping tools, evidence-gated recovery, and the engine
``recovery_exhausted`` gate.  No network, no engine import, no real GUI.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import unittest
from dataclasses import fields
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from action_monitor import (  # noqa: E402
    DEFAULT_MAX_REFLECTIONS,
    ENV_MAX_REFLECTIONS,
    ActionMonitor,
    MonitorDecision,
)


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def visual_entry(
    *,
    name: str = "visual_click",
    verified=True,
    evidence_relevant=True,
    expect_change=True,
    ok=True,
) -> dict:
    """Mimic ``engine.actions[-1]`` for a pure-vision action."""
    return {
        "name": name,
        "ok": ok,
        "detail": f"fake {name}",
        "ts": 0.0,
        "vision": True,
        "evidence_relevant": evidence_relevant,
        "verified": verified,
        "expect_change": expect_change,
    }


def fail(m: ActionMonitor, name: str = "press_key", error: str = "simulated failure"):
    """Feed one hard-failed action and return the decision."""
    if name == "press_key":
        args = {"key": "win"}
    elif name == "wait":
        args = {"seconds": 1}
    else:
        args = {"target": "保存按钮"}
    return m.observe(name, args, {"ok": False, "error": error})


def unverified_click(m: ActionMonitor, *, target: str = "保存按钮", user_text: str = "点击保存按钮"):
    return m.observe(
        "visual_click",
        {"target": target, "clicks": 1},
        {"ok": True, "executed": True, "verified": False, "reason": "planner_point_clicked_no_change"},
        visual_entry(verified=False, evidence_relevant=True, expect_change=True),
        user_text=user_text,
    )


def recovered_click(m: ActionMonitor, *, target: str = "保存按钮"):
    return m.observe(
        "visual_click",
        {"target": target, "clicks": 1},
        {"ok": True, "executed": True, "verified": True, "reason": "planner_point_verified"},
        visual_entry(verified=True, evidence_relevant=True, expect_change=True),
    )


@contextlib.contextmanager
def recovery_env(value):
    """Temporarily set/remove LUOZI_RECOVERY_MAX and always restore it."""
    old = os.environ.get(ENV_MAX_REFLECTIONS)
    if value is None:
        os.environ.pop(ENV_MAX_REFLECTIONS, None)
    else:
        os.environ[ENV_MAX_REFLECTIONS] = value
    try:
        yield
    finally:
        if old is None:
            os.environ.pop(ENV_MAX_REFLECTIONS, None)
        else:
            os.environ[ENV_MAX_REFLECTIONS] = old


# ---------------------------------------------------------------------------
# MonitorDecision
# ---------------------------------------------------------------------------


class MonitorDecisionTests(unittest.TestCase):
    def test_decision_has_required_fields_and_defaults(self):
        names = {f.name for f in fields(MonitorDecision)}
        required = {
            "status",
            "should_reflect",
            "escalate",
            "reason",
            "diagnosis",
            "prompt",
            "attempt",
            "max_attempts",
            "action_name",
            "pending",
            "resolved",
            "message",
        }
        self.assertTrue(required.issubset(names), f"missing fields: {required - names}")
        d = MonitorDecision()
        self.assertEqual(d.status, "ok")
        self.assertFalse(d.should_reflect)
        self.assertFalse(d.escalate)
        self.assertEqual(d.reason, "")
        self.assertEqual(d.diagnosis, "")
        self.assertEqual(d.prompt, "")
        self.assertEqual(d.attempt, 0)
        self.assertEqual(d.max_attempts, DEFAULT_MAX_REFLECTIONS)
        self.assertEqual(d.action_name, "")
        self.assertFalse(d.pending)
        self.assertFalse(d.resolved)
        self.assertEqual(d.message, "")
        self.assertIsInstance(d.timestamp, float)
        self.assertGreater(d.timestamp, 0.0)

    def test_to_event_is_json_safe_and_carries_short_event_fields(self):
        d = MonitorDecision(
            status="exhausted",
            should_reflect=True,
            escalate=True,
            reason="click_failed",
            diagnosis="连续失败，重试耗尽。",
            prompt="一段不应进入短事件的提示",
            attempt=3,
            max_attempts=2,
            action_name="visual_click",
            pending=True,
            resolved=False,
            message="请停止并询问用户。",
            timestamp=123.5,
        )
        event = d.to_event()
        self.assertEqual(event["type"], "reflection")
        self.assertEqual(event["status"], "exhausted")
        self.assertTrue(event["should_reflect"])
        self.assertTrue(event["escalate"])
        self.assertEqual(event["reason"], "click_failed")
        self.assertEqual(event["diagnosis"], "连续失败，重试耗尽。")
        self.assertEqual(event["attempt"], 3)
        self.assertEqual(event["max_attempts"], 2)
        self.assertEqual(event["action_name"], "visual_click")
        self.assertTrue(event["pending"])
        self.assertFalse(event["resolved"])
        self.assertEqual(event["message"], "请停止并询问用户。")
        self.assertEqual(event["ts"], 123.5)
        # short event: the long prompt is injected separately by the engine.
        self.assertNotIn("prompt", event)
        encoded = json.dumps(event, ensure_ascii=False, allow_nan=False)
        self.assertEqual(json.loads(encoded), event)

    def test_observe_decision_to_event_roundtrips_through_json(self):
        m = ActionMonitor(max_reflections=2)
        d = unverified_click(m, user_text="点击保存按钮")
        event = d.to_event()
        self.assertEqual(event["status"], "unverified")
        self.assertEqual(event["action_name"], "visual_click")
        self.assertEqual(event["attempt"], 1)
        self.assertEqual(event["max_attempts"], 2)
        self.assertTrue(event["pending"])
        self.assertTrue(event["should_reflect"])
        self.assertEqual(event["ts"], d.timestamp)
        self.assertEqual(json.loads(json.dumps(event, ensure_ascii=False, allow_nan=False)), event)


# ---------------------------------------------------------------------------
# healthy path / bookkeeping tools / press_key non-false-positive
# ---------------------------------------------------------------------------


class HealthyAndBookkeepingTests(unittest.TestCase):
    def test_ok_action_has_no_reflection(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "visual_click",
            {"target": "保存按钮", "clicks": 1},
            {"ok": True, "executed": True, "verified": True, "reason": "planner_point_verified"},
            visual_entry(verified=True),
            user_text="点击保存按钮",
        )
        self.assertEqual(d.status, "ok")
        self.assertEqual(d.reason, "ok")
        self.assertFalse(d.should_reflect)
        self.assertFalse(d.escalate)
        self.assertFalse(d.pending)
        self.assertFalse(d.resolved)
        self.assertEqual(d.attempt, 0)
        self.assertEqual(d.max_attempts, 2)
        self.assertEqual(d.action_name, "visual_click")
        self.assertEqual(d.prompt, "")
        self.assertEqual(d.message, "")
        self.assertEqual(d.diagnosis, "动作已正常返回。")
        self.assertFalse(m.pending)
        self.assertFalse(m.exhausted)
        self.assertEqual(m.attempt, 0)
        self.assertEqual(m.reflections, 0)
        self.assertEqual(m.total_reflections, 0)
        self.assertEqual(m.total_failures, 0)
        self.assertEqual(m.finish_gate(), (True, None))
        self.assertEqual(m.planner_guidance(), "")
        self.assertEqual(m.status()["last_status"], "ok")

    def test_unknown_tool_success_ok_and_failure_failed(self):
        m = ActionMonitor()
        d = m.observe("future_tool", {"x": 1}, {"ok": True, "detail": "done"})
        self.assertEqual(d.status, "ok")
        self.assertFalse(d.should_reflect)
        self.assertFalse(m.pending)
        self.assertEqual(m.finish_gate(), (True, None))

        m2 = ActionMonitor()
        d2 = m2.observe("future_tool", {"x": 1}, {"ok": False, "error": "future tool exploded"})
        self.assertEqual(d2.status, "failed")
        self.assertTrue(d2.should_reflect)
        self.assertTrue(m2.pending)
        self.assertEqual(d2.attempt, 1)
        self.assertIn("future tool exploded", d2.diagnosis)

    def test_press_key_type_text_without_verified_are_not_unverified(self):
        cases = [
            ("press_key", {"ok": True, "detail": "按键 win"}, None),
            (
                "press_key",
                {"ok": True, "verified": False, "detail": "按键 enter"},
                visual_entry(name="press_key", verified=False, evidence_relevant=True, expect_change=True),
            ),
            (
                "type_text",
                {"ok": True, "verified": False, "detail": "输入 落子"},
                visual_entry(name="type_text", verified=False, evidence_relevant=True, expect_change=True),
            ),
        ]
        for name, result, entry in cases:
            with self.subTest(name=name, entry=entry is not None):
                m = ActionMonitor()
                d = m.observe(name, {"key": "win", "text": "落子"}, result, entry, user_text="打开搜索")
                self.assertEqual(d.status, "ok")
                self.assertFalse(d.should_reflect)
                self.assertFalse(d.escalate)
                self.assertFalse(m.pending)
                self.assertFalse(m.exhausted)
                self.assertEqual(d.attempt, 0)
                self.assertEqual(m.reflections, 0)
                self.assertEqual(d.prompt, "")
                self.assertEqual(m.finish_gate(), (True, None))

    def test_visual_move_preview_is_not_unverified(self):
        # visual_move only moves the reticle; no change is expected.
        m = ActionMonitor()
        d = m.observe(
            "visual_move",
            {"target": "红色方块"},
            {"ok": True, "executed": True, "verified": False, "reason": "ok"},
            {"name": "visual_move", "ok": True, "vision": True, "evidence_relevant": False,
             "verified": False, "expect_change": True},
        )
        self.assertEqual(d.status, "ok")
        self.assertFalse(d.should_reflect)
        self.assertFalse(m.pending)
        self.assertEqual(m.reflections, 0)

    def test_bookkeeping_tools_do_not_reflect(self):
        cases = [
            ("propose_plan", {"goal": "打开微信", "steps": ["点击图标"]}, {"ok": True, "shown": True, "steps": 1}),
            ("predict_next", {"action": "visual_click", "target": "微信图标"}, {"ok": True, "shown": True}),
            ("wait", {"seconds": 0.2}, {"ok": True}),
        ]
        for name, args, result in cases:
            with self.subTest(name=name):
                m = ActionMonitor()
                d = m.observe(name, args, result, user_text="打开微信")
                self.assertEqual(d.status, "ignored")
                self.assertEqual(d.reason, "bookkeeping_tool")
                self.assertFalse(d.should_reflect)
                self.assertFalse(d.escalate)
                self.assertFalse(d.pending)
                self.assertEqual(d.attempt, 0)
                self.assertEqual(d.prompt, "")
                self.assertEqual(m.reflections, 0)
                self.assertEqual(m.finish_gate(), (True, None))

    def test_plan_failures_are_ignored_but_wait_failure_is_reflected(self):
        # Current semantics: propose_plan / predict_next are always ignored;
        # a failed wait is treated like a normal action failure.
        m = ActionMonitor(max_reflections=2)
        d = m.observe("propose_plan", {"goal": "", "steps": []}, {"ok": False, "error": "propose_plan needs goal"})
        self.assertEqual(d.status, "ignored")
        self.assertFalse(d.should_reflect)
        self.assertFalse(m.pending)
        d = m.observe("predict_next", {}, {"ok": False, "error": "predict_next needs an action"})
        self.assertEqual(d.status, "ignored")
        self.assertFalse(d.should_reflect)
        self.assertFalse(m.pending)
        self.assertEqual(m.reflections, 0)

        d = m.observe("wait", {"seconds": 0.5}, {"ok": False, "error": "wait failed"})
        self.assertEqual(d.status, "failed")
        self.assertTrue(d.should_reflect)
        self.assertTrue(m.pending)
        self.assertEqual(d.attempt, 1)
        self.assertEqual(d.reason, "wait failed")
        self.assertIn("wait failed", d.diagnosis)
        self.assertEqual(m.reflections, 1)
        self.assertEqual(m.total_failures, 1)


# ---------------------------------------------------------------------------
# unverified / blocked
# ---------------------------------------------------------------------------


class UnverifiedTests(unittest.TestCase):
    def test_visual_click_unverified_with_entry(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "visual_click",
            {"target": "保存按钮", "clicks": 1},
            {"ok": True, "executed": True, "verified": False,
             "reason": "planner_point_clicked_no_change", "hint": "不要立即重复点击"},
            visual_entry(verified=False, evidence_relevant=True, expect_change=True),
            user_text="点击保存按钮",
        )
        self.assertEqual(d.status, "unverified")
        self.assertEqual(d.reason, "planner_point_clicked_no_change")
        self.assertTrue(d.should_reflect)
        self.assertFalse(d.escalate)
        self.assertTrue(d.pending)
        self.assertFalse(d.resolved)
        self.assertEqual(d.attempt, 1)
        self.assertEqual(d.max_attempts, 2)
        self.assertEqual(d.action_name, "visual_click")
        self.assertIn("没有观察到预期的画面变化", d.diagnosis)
        self.assertIn("planner_point_clicked_no_change", d.diagnosis)
        self.assertIn("第 1/3 次自检", d.prompt)
        self.assertIn("状态：unverified", d.prompt)
        self.assertEqual(m.reflections, 1)
        self.assertEqual(m.total_failures, 1)
        self.assertTrue(m.pending)
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)
        self.assertEqual(info["error"], "finish_rejected_unresolved_error")
        self.assertEqual(info["attempt"], 1)
        self.assertEqual(info["max_attempts"], 2)

    def test_drag_unverified_without_entry(self):
        # No entry: a visual evidence tool is relevant by name and uses result.verified.
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "drag",
            {"from_x": 10, "from_y": 20, "to_x": 100, "to_y": 200},
            {"ok": True, "executed": True, "verified": False, "detail": " dragged "},
        )
        self.assertEqual(d.status, "unverified")
        self.assertEqual(d.reason, "unverified_action")
        self.assertTrue(d.should_reflect)
        self.assertTrue(d.pending)
        self.assertEqual(d.attempt, 1)
        self.assertTrue(m.pending)
        self.assertIn("drag", d.prompt)
        self.assertIn("上一步动作：drag", d.prompt)
        self.assertIn("没有观察到预期的画面变化", d.diagnosis)
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)
        self.assertEqual(info["attempt"], 1)

    def test_scroll_unverified_with_entry(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "scroll",
            {"x": 500, "y": 500, "amount": 3},
            {"ok": True, "verified": False, "reason": "planner_point_and_grounder_unverified"},
            visual_entry(name="scroll", verified=False, evidence_relevant=True, expect_change=True),
        )
        self.assertEqual(d.status, "unverified")
        self.assertEqual(d.reason, "planner_point_and_grounder_unverified")
        self.assertTrue(d.should_reflect)
        self.assertTrue(m.pending)
        self.assertEqual(d.attempt, 1)
        self.assertIn("上一步动作：scroll", d.prompt)
        self.assertEqual(m.reflections, 1)

    def test_unverified_from_suspect_reason_without_verified_field(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "visual_click",
            {"target": "保存按钮"},
            {"ok": True, "reason": "planner_point_clicked_no_change"},
            None,
        )
        self.assertEqual(d.status, "unverified")
        self.assertEqual(d.reason, "planner_point_clicked_no_change")
        self.assertTrue(d.should_reflect)
        self.assertTrue(m.pending)
        self.assertEqual(d.attempt, 1)

    def test_duplicate_click_blocked_is_blocked_when_result_is_ok(self):
        # The monitor maps a suspect duplicate result to "blocked".  (Engine's
        # real duplicate_click_blocked result has ok=False and lands in the
        # hard-failure branch first; see the precedence test below.)
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "visual_click",
            {"target": "保存按钮"},
            {"ok": True, "reason": "duplicate_click_blocked", "error": "duplicate_click_blocked"},
            None,
        )
        self.assertEqual(d.status, "blocked")
        self.assertEqual(d.reason, "duplicate_click_blocked")
        self.assertTrue(d.should_reflect)
        self.assertTrue(m.pending)
        self.assertEqual(d.attempt, 1)
        self.assertIn("重复点击保护", d.diagnosis)
        self.assertIn("状态：blocked", d.prompt)

    def test_ok_false_results_use_hard_failure_before_visual_reason_codes(self):
        # Current ordering in _observe(): `if not ok: status="failed"` runs
        # before the wrong_app / unverified branches.  Engine-shaped results for
        # duplicate_click_blocked and click_failed have ok=False, so they are
        # classified as "failed" (still reflected and still counted).  If the
        # ordering is ever changed to surface "blocked"/"unverified" for these,
        # update this test together with action_monitor.py.
        cases = [
            (
                "duplicate",
                {"ok": False, "error": "duplicate_click_blocked", "reason": "duplicate_click_blocked",
                 "verified": False, "needs_clarification": True},
            ),
            (
                "click_failed",
                {"ok": False, "error": "click failed: boom", "reason": "click_failed", "verified": False},
            ),
        ]
        for label, result in cases:
            with self.subTest(label=label):
                m = ActionMonitor(max_reflections=2)
                d = m.observe("visual_click", {"target": "保存按钮"}, result, visual_entry(verified=False, ok=False))
                self.assertEqual(d.status, "failed")
                self.assertTrue(d.should_reflect)
                self.assertTrue(m.pending)
                self.assertEqual(d.attempt, 1)
                self.assertTrue(m.exhausted is False)

    def test_expect_change_false_suppresses_unverified(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "visual_click",
            {"target": "已经是焦点的输入框", "expect_change": False},
            {"ok": True, "verified": False, "expect_change": False,
             "reason": "planner_point_no_change_expected"},
            visual_entry(verified=False, evidence_relevant=True, expect_change=False),
        )
        self.assertEqual(d.status, "ok")
        self.assertFalse(d.should_reflect)
        self.assertFalse(m.pending)
        self.assertEqual(m.reflections, 0)
        self.assertEqual(m.finish_gate(), (True, None))

    def test_expect_change_false_in_entry_alone_also_suppresses(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "visual_click",
            {"target": "已经是焦点的输入框"},
            {"ok": True, "verified": False},
            visual_entry(verified=False, evidence_relevant=True, expect_change=False),
        )
        self.assertEqual(d.status, "ok")
        self.assertFalse(d.should_reflect)
        self.assertFalse(m.pending)

    def test_missing_verified_is_not_treated_as_false(self):
        cases = [
            ("no-entry", None),
            ("entry-without-verified", {"name": "visual_click", "ok": True, "evidence_relevant": True,
                                        "expect_change": True}),
        ]
        for label, entry in cases:
            with self.subTest(label=label):
                m = ActionMonitor(max_reflections=2)
                d = m.observe(
                    "visual_click",
                    {"target": "保存按钮"},
                    {"ok": True, "executed": True, "detail": "clicked"},
                    entry,
                )
                self.assertEqual(d.status, "ok")
                self.assertFalse(d.should_reflect)
                self.assertFalse(m.pending)
                self.assertEqual(m.reflections, 0)
                self.assertEqual(m.finish_gate(), (True, None))


# ---------------------------------------------------------------------------
# wrong app
# ---------------------------------------------------------------------------


class WrongAppTests(unittest.TestCase):
    def test_wrong_app_from_engine_shaped_result(self):
        m = ActionMonitor(max_reflections=2)
        result = {
            "ok": True,
            "executed": True,
            "verified": False,
            "needs_clarification": True,
            "reason": "app_launch_window_mismatch",
            "wrong_app": True,
            "wrong_app_title": "WPS Office",
            "expected_app": "微信",
            "window_title": "WPS Office",
            "foregroundWindow": "WPS Office",
            "expectedApp": "微信",
            "hint": "不要声称目标应用已打开。请重新观察画面：找到文字/图标真正匹配的快捷方式。",
        }
        d = m.observe(
            "visual_click",
            {"target": "桌面上微信图标"},
            result,
            visual_entry(verified=False, evidence_relevant=True, expect_change=True),
            user_text="打开微信",
        )
        self.assertEqual(d.status, "wrong_app")
        self.assertEqual(d.reason, "app_launch_window_mismatch")
        self.assertTrue(d.should_reflect)
        self.assertFalse(d.escalate)
        self.assertTrue(d.pending)
        self.assertFalse(d.resolved)
        self.assertEqual(d.attempt, 1)
        self.assertIn("WPS Office", d.diagnosis)
        self.assertIn("微信", d.diagnosis)
        self.assertIn("wrong_app", d.prompt)
        self.assertIn("WPS Office", d.prompt)
        self.assertIn("微信", d.prompt)
        self.assertIn("app_launch_window_mismatch", d.prompt)
        self.assertIn("系统提示：不要声称目标应用已打开", d.prompt)
        self.assertIn("状态：wrong_app", d.prompt)
        self.assertEqual(m.reflections, 1)
        self.assertEqual(m.total_failures, 1)
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)
        self.assertEqual(info["error"], "finish_rejected_unresolved_error")

    def test_wrong_app_detected_from_error_text_and_uses_foreground_expected(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "visual_click",
            {"target": "桌面上微信图标"},
            {"ok": True, "error": "app_launch_window_mismatch",
             "foregroundWindow": "WPS Office", "expectedApp": "微信"},
            None,
        )
        self.assertEqual(d.status, "wrong_app")
        self.assertEqual(d.reason, "wrong_app")
        self.assertTrue(d.should_reflect)
        self.assertTrue(m.pending)
        self.assertEqual(d.attempt, 1)
        self.assertIn("WPS Office", d.diagnosis)
        self.assertIn("微信", d.diagnosis)
        self.assertIn("app_launch_window_mismatch", d.prompt)

    def test_wrong_app_message_is_used_as_diagnosis(self):
        m = ActionMonitor(max_reflections=2)
        message = "前台窗口是“WPS Office”，不是目标应用“微信”，不能判定为已打开目标应用。"
        d = m.observe(
            "visual_click",
            {"target": "桌面上微信图标"},
            {"ok": True, "verified": False, "wrong_app": True, "reason": "app_launch_window_mismatch",
             "message": message, "hint": "重新找真正匹配的图标"},
            visual_entry(verified=False, evidence_relevant=True, expect_change=True),
            user_text="打开微信",
        )
        self.assertEqual(d.status, "wrong_app")
        self.assertEqual(d.diagnosis, message)
        self.assertIn(message, d.prompt)
        self.assertIn("重新找真正匹配的图标", d.prompt)

    def test_wrong_app_flag_without_reason_text_uses_wrong_app_reason(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "visual_click",
            {"target": "微信图标"},
            {"ok": True, "wrong_app": True, "foregroundWindow": "WPS Office", "expectedApp": "微信"},
            visual_entry(verified=False, evidence_relevant=True, expect_change=True),
        )
        self.assertEqual(d.status, "wrong_app")
        self.assertEqual(d.reason, "wrong_app")
        self.assertIn("WPS Office", d.diagnosis)
        self.assertIn("微信", d.diagnosis)


# ---------------------------------------------------------------------------
# hard failures, attempts, exhaustion
# ---------------------------------------------------------------------------


class FailureAndExhaustionTests(unittest.TestCase):
    def test_failed_action_reflects_and_blocks_finish(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "visual_click",
            {"target": "保存按钮", "clicks": 1},
            {"ok": False, "error": "fake executor failure"},
            {"name": "visual_click", "ok": False, "vision": True, "evidence_relevant": True,
             "verified": False, "expect_change": True},
            user_text="点击保存按钮",
            context="记事本窗口，尚未保存",
        )
        self.assertEqual(d.status, "failed")
        self.assertEqual(d.reason, "fake executor failure")
        self.assertTrue(d.should_reflect)
        self.assertFalse(d.escalate)
        self.assertTrue(d.pending)
        self.assertFalse(d.resolved)
        self.assertEqual(d.attempt, 1)
        self.assertEqual(d.max_attempts, 2)
        self.assertEqual(d.action_name, "visual_click")
        self.assertIn("fake executor failure", d.diagnosis)
        self.assertEqual(d.message, d.diagnosis)
        self.assertIn("fake executor failure", d.prompt)
        self.assertIn("点击保存按钮", d.prompt)
        self.assertIn("记事本窗口，尚未保存", d.prompt)
        self.assertEqual(m.reflections, 1)
        self.assertEqual(m.total_reflections, 1)
        self.assertEqual(m.total_failures, 1)
        self.assertEqual(m.total_recoveries, 0)
        self.assertTrue(m.pending)
        self.assertFalse(m.exhausted)
        self.assertEqual(m.attempt, 1)
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)
        self.assertEqual(info["error"], "finish_rejected_unresolved_error")
        self.assertEqual(info["attempt"], 1)
        self.assertEqual(info["max_attempts"], 2)
        self.assertIn("fake executor failure", info["message"])
        self.assertIn("尚不能判定任务成功", info["message"])
        self.assertIn("ask_user", info["hint"])
        self.assertIn("finish(success=false)", info["hint"])
        self.assertTrue(m.planner_guidance())

    def test_failed_action_diagnosis_mentions_error_and_reason(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "press_key",
            {"key": "enter"},
            {"ok": False, "error": "executor exploded", "reason": "exec_failed", "hint": "检查焦点窗口"},
        )
        self.assertEqual(d.status, "failed")
        self.assertEqual(d.reason, "exec_failed")
        self.assertIn("executor exploded", d.diagnosis)
        self.assertIn("exec_failed", d.diagnosis)
        self.assertIn("系统提示：检查焦点窗口", d.prompt)
        self.assertIn("executor exploded", d.prompt)
        self.assertIn("exec_failed", d.prompt)

    def test_attempt_increments_across_categories_and_exhausts_on_third(self):
        m = ActionMonitor(max_reflections=2)

        d1 = fail(m, "press_key", "key press failed")
        self.assertEqual(d1.status, "failed")
        self.assertEqual(d1.attempt, 1)
        self.assertFalse(d1.escalate)
        self.assertTrue(d1.should_reflect)
        self.assertTrue(m.pending)
        self.assertFalse(m.exhausted)
        self.assertEqual(m.reflections, 1)

        d2 = unverified_click(m)
        self.assertEqual(d2.status, "unverified")
        self.assertEqual(d2.attempt, 2)
        self.assertFalse(d2.escalate)
        self.assertTrue(d2.should_reflect)
        self.assertTrue(m.pending)
        self.assertFalse(m.exhausted)
        self.assertEqual(m.reflections, 2)

        d3 = m.observe(
            "visual_click",
            {"target": "桌面上微信图标"},
            {"ok": True, "verified": False, "wrong_app": True, "reason": "app_launch_window_mismatch",
             "wrong_app_title": "WPS Office", "expected_app": "微信"},
            visual_entry(verified=False, evidence_relevant=True, expect_change=True),
            user_text="打开微信",
        )
        self.assertEqual(d3.status, "exhausted")
        self.assertTrue(d3.escalate)
        self.assertTrue(d3.should_reflect)
        self.assertTrue(d3.pending)
        self.assertFalse(d3.resolved)
        self.assertEqual(d3.attempt, 3)
        self.assertEqual(d3.max_attempts, 2)
        self.assertEqual(d3.reason, "app_launch_window_mismatch")
        self.assertIn("已连续 3 次未通过自检", d3.diagnosis)
        self.assertIn("超过上限 2", d3.diagnosis)
        self.assertIn("停止原计划，向用户确认或如实结束", d3.diagnosis)
        self.assertEqual(d3.message, d3.diagnosis)
        self.assertTrue(m.pending)
        self.assertTrue(m.exhausted)
        self.assertEqual(m.attempt, 3)
        self.assertEqual(m.reflections, 3)
        self.assertEqual(m.total_reflections, 3)
        self.assertEqual(m.total_failures, 3)
        self.assertEqual(m.total_recoveries, 0)
        self.assertEqual(m.status()["last_status"], "exhausted")
        self.assertEqual(m.status()["attempt"], 3)
        self.assertEqual(m.status()["reflections"], 3)
        self.assertEqual(m.status()["max_reflections"], 2)

    def test_further_anomaly_after_exhaustion_keeps_incrementing(self):
        m = ActionMonitor(max_reflections=2)
        for _ in range(3):
            fail(m, "press_key", "key press failed")
        self.assertTrue(m.exhausted)
        d = fail(m, "press_key", "still failing")
        self.assertEqual(d.status, "exhausted")
        self.assertTrue(d.escalate)
        self.assertTrue(d.should_reflect)
        self.assertTrue(d.pending)
        self.assertEqual(d.attempt, 4)
        self.assertIn("已连续 4 次未通过自检", d.diagnosis)
        self.assertEqual(m.reflections, 4)
        self.assertEqual(m.total_failures, 4)
        self.assertTrue(m.exhausted)
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)
        self.assertEqual(info["attempt"], 4)
        self.assertEqual(info["max_attempts"], 2)

    def test_finish_rejection_counts_toward_exhaustion(self):
        m = ActionMonitor(max_reflections=2)
        result = {
            "ok": False,
            "error": "finish_rejected_unverified",
            "message": "最近一步动作没有在新截图中观察到预期变化，不能仅凭自述判定完成。",
            "hint": "请检查最新画面；若目标状态确已达成，请用新的画面证据核实后再 finish。",
        }
        d1 = m.observe("finish", {"summary": "已经完成", "success": True}, result, None)
        self.assertEqual(d1.status, "finish_rejected")
        self.assertEqual(d1.attempt, 1)
        self.assertFalse(d1.escalate)
        self.assertTrue(d1.should_reflect)
        self.assertEqual(m.reflections, 1)

        d2 = m.observe("finish", {"summary": "已经完成", "success": True}, result, None)
        self.assertEqual(d2.status, "finish_rejected")
        self.assertEqual(d2.attempt, 2)
        self.assertFalse(d2.escalate)
        self.assertTrue(d2.should_reflect)

        d3 = m.observe("finish", {"summary": "已经完成", "success": True}, result, None)
        self.assertEqual(d3.status, "exhausted")
        self.assertTrue(d3.escalate)
        self.assertTrue(d3.should_reflect)
        self.assertTrue(d3.pending)
        self.assertEqual(d3.attempt, 3)
        self.assertEqual(d3.reason, "finish_rejected_unverified")
        self.assertIn("finish_rejected_unverified", d3.prompt)
        self.assertIn("系统提示：请检查最新画面", d3.prompt)
        self.assertIn("【必须停止原计划】", d3.prompt)
        self.assertTrue(m.exhausted)
        self.assertTrue(m.pending)
        self.assertEqual(m.reflections, 3)
        self.assertEqual(m.total_failures, 3)
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)
        self.assertEqual(info["attempt"], 3)
        self.assertEqual(info["max_attempts"], 2)
        self.assertIn("超过上限 2", info["message"])
        self.assertIn("纠正预算已用尽", m.planner_guidance())

    def test_exhausted_engine_gated_action_does_not_recount(self):
        # After exhaustion the engine's action gate returns error=recovery_exhausted
        # instead of running the tool.  The monitor recognizes that sentinel:
        # status=exhausted/escalate=True, no new reflection prompt, and no attempt
        # or history counters are incremented again.
        m = ActionMonitor(max_reflections=2)
        for _ in range(3):
            fail(m, "press_key", "key press failed")
        self.assertTrue(m.exhausted)
        before_history = list(m._history)
        before_status = m.status()
        d = m.observe(
            "visual_click",
            {"target": "保存按钮"},
            {"ok": False, "error": "recovery_exhausted", "reason": "recovery_exhausted",
             "message": "已连续自我纠正仍未通过验证，不能再继续盲目执行。",
             "hint": "请调用 ask_user 向用户说明当前情况并询问下一步，或如实 finish(success=false) 结束。"},
            None,
        )
        self.assertEqual(d.status, "exhausted")
        self.assertFalse(d.should_reflect)
        self.assertTrue(d.escalate)
        self.assertEqual(d.reason, "recovery_exhausted")
        self.assertEqual(d.diagnosis, "纠正预算已用尽，动作已被阻止。")
        self.assertEqual(d.attempt, 3)
        self.assertEqual(d.max_attempts, 2)
        self.assertTrue(d.pending)
        self.assertEqual(d.prompt, "")
        self.assertEqual(d.message, "已连续自我纠正仍未通过验证，不能再继续盲目执行。")
        # No recount / no new history record.
        self.assertEqual(m.attempt, 3)
        self.assertEqual(m.reflections, 3)
        self.assertEqual(m.total_reflections, 3)
        self.assertEqual(m.total_failures, 3)
        self.assertEqual(m._history, before_history)
        self.assertTrue(m.pending)
        self.assertTrue(m.exhausted)
        self.assertEqual(m.status()["last_status"], before_status["last_status"])
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)
        self.assertEqual(info["attempt"], 3)
        self.assertEqual(info["max_attempts"], 2)
        self.assertIn("纠正预算已用尽", m.planner_guidance())


# ---------------------------------------------------------------------------
# recovery
# ---------------------------------------------------------------------------


class RecoveryTests(unittest.TestCase):
    def test_recovered_after_verified_visual_success_clears_pending(self):
        m = ActionMonitor(max_reflections=2)
        d1 = fail(m, "press_key", "key press failed")
        self.assertEqual(d1.status, "failed")
        self.assertTrue(m.pending)
        self.assertEqual(m.attempt, 1)
        self.assertEqual(m.reflections, 1)

        d2 = recovered_click(m, target="保存按钮")
        self.assertEqual(d2.status, "recovered")
        self.assertEqual(d2.reason, "verified_after_reflection")
        self.assertTrue(d2.resolved)
        self.assertFalse(d2.should_reflect)
        self.assertFalse(d2.escalate)
        self.assertFalse(d2.pending)
        self.assertEqual(d2.attempt, 0)
        self.assertEqual(d2.max_attempts, 2)
        self.assertEqual(d2.action_name, "visual_click")
        self.assertEqual(d2.prompt, "")
        self.assertEqual(d2.message, "修正后的动作已通过验证。")
        self.assertIn("修正后的动作已被画面变化验证", d2.diagnosis)
        self.assertFalse(m.pending)
        self.assertFalse(m.exhausted)
        self.assertEqual(m.attempt, 0)
        self.assertEqual(m.reflections, 1)  # per-turn reflection counter is not reset by recovery
        self.assertEqual(m.total_recoveries, 1)
        self.assertEqual(m.total_failures, 1)
        self.assertEqual(m.finish_gate(), (True, None))
        self.assertEqual(m.planner_guidance(), "")
        self.assertEqual(m.status()["last_status"], "recovered")

        # A new anomaly after recovery starts a fresh attempt counter.
        d3 = fail(m, "press_key", "another failure")
        self.assertEqual(d3.status, "failed")
        self.assertEqual(d3.attempt, 1)
        self.assertFalse(d3.escalate)
        self.assertTrue(m.pending)
        self.assertEqual(m.reflections, 2)
        self.assertEqual(m.total_reflections, 2)
        self.assertEqual(m.total_failures, 2)
        self.assertEqual(m.total_recoveries, 1)

    def test_pending_requires_verified_visual_evidence_to_recover(self):
        m = ActionMonitor(max_reflections=2)
        fail(m, "press_key", "first failed")
        self.assertTrue(m.pending)

        # A successful keyboard action has no visual evidence -> still pending.
        d = m.observe(
            "press_key",
            {"key": "enter"},
            {"ok": True, "verified": False},
            visual_entry(name="press_key", verified=False, evidence_relevant=True, expect_change=True),
        )
        self.assertEqual(d.status, "pending")
        self.assertEqual(d.reason, "pending_no_evidence")
        self.assertFalse(d.should_reflect)
        self.assertFalse(d.escalate)
        self.assertTrue(d.pending)
        self.assertFalse(d.resolved)
        self.assertEqual(d.attempt, 1)
        self.assertEqual(d.prompt, "")
        self.assertIn("上一步异常仍未通过画面验证", d.diagnosis)
        self.assertTrue(m.pending)
        self.assertEqual(m.attempt, 1)
        self.assertEqual(m.reflections, 1)  # no extra reflection spent
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)
        self.assertEqual(info["attempt"], 1)

        # Bookkeeping tools do not recover either.
        d_wait = m.observe("wait", {"seconds": 0.2}, {"ok": True})
        self.assertEqual(d_wait.status, "ignored")
        self.assertTrue(m.pending)
        self.assertEqual(m.attempt, 1)
        self.assertEqual(m.reflections, 1)

        # Now a verified visual action recovers and clears pending.
        d_rec = recovered_click(m)
        self.assertEqual(d_rec.status, "recovered")
        self.assertTrue(d_rec.resolved)
        self.assertFalse(m.pending)
        self.assertEqual(m.attempt, 0)
        self.assertEqual(m.finish_gate(), (True, None))

    def test_recovery_without_entry_uses_visual_result_verified(self):
        m = ActionMonitor(max_reflections=2)
        fail(m, "press_key", "first failed")
        self.assertTrue(m.pending)
        d = m.observe(
            "visual_click",
            {"target": "保存按钮"},
            {"ok": True, "executed": True, "verified": True, "reason": "planner_point_verified"},
            None,
        )
        self.assertEqual(d.status, "recovered")
        self.assertTrue(d.resolved)
        self.assertFalse(m.pending)
        self.assertEqual(m.attempt, 0)
        self.assertEqual(m.finish_gate(), (True, None))


# ---------------------------------------------------------------------------
# ask_user pause
# ---------------------------------------------------------------------------


class AskUserTests(unittest.TestCase):
    def test_ask_user_paused_preserves_pending_and_does_not_reflect(self):
        m = ActionMonitor(max_reflections=2)
        fail(m, "press_key", "first failed")
        d = m.observe(
            "ask_user",
            {"question": "要打开哪一个微信？"},
            {"ok": True, "asked": True, "question": "要打开哪一个微信？",
             "hint": "问题将显示给用户；在用户回答之前不要执行旧计划的动作。",
             "message": "正在等待用户回答"},
            None,
            user_text="打开微信",
        )
        self.assertEqual(d.status, "paused")
        self.assertEqual(d.reason, "asked_user")
        self.assertFalse(d.should_reflect)
        self.assertFalse(d.escalate)
        self.assertFalse(d.resolved)
        self.assertTrue(d.pending)  # pending is retained
        self.assertEqual(d.attempt, 1)  # unchanged
        self.assertEqual(d.max_attempts, 2)
        self.assertEqual(d.prompt, "")
        self.assertEqual(d.diagnosis, "已向用户提问，等待用户回答。")
        self.assertEqual(d.message, "正在等待用户回答")
        self.assertTrue(m.pending)
        self.assertFalse(m.exhausted)
        self.assertEqual(m.attempt, 1)
        self.assertEqual(m.reflections, 1)  # unchanged
        self.assertEqual(m.total_failures, 1)
        self.assertEqual(m.total_reflections, 1)
        self.assertEqual(m.status()["last_status"], "paused")
        self.assertEqual(m.status()["last_diagnosis"], "已向用户提问，等待用户回答。")
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)
        self.assertEqual(info["attempt"], 1)
        self.assertIn("已向用户提问", info["message"])

        # New user turn clears the paused/pending state.
        m.reset_turn()
        self.assertFalse(m.pending)
        self.assertFalse(m.exhausted)
        self.assertEqual(m.attempt, 0)
        self.assertEqual(m.reflections, 0)
        self.assertEqual(m.status()["last_status"], "ok")
        self.assertEqual(m.status()["last_diagnosis"], "")
        self.assertEqual(m.status()["last_action"], "")
        self.assertEqual(m._history, [])
        self.assertEqual(m.planner_guidance(), "")
        self.assertEqual(m.finish_gate(), (True, None))
        # Cumulative statistics survive reset_turn.
        self.assertEqual(m.total_reflections, 1)
        self.assertEqual(m.total_failures, 1)
        self.assertEqual(m.total_recoveries, 0)

    def test_ask_user_when_healthy_is_paused_without_pending(self):
        m = ActionMonitor()
        d = m.observe(
            "ask_user",
            {"question": "你想打开哪个应用？"},
            {"ok": True, "asked": True, "question": "你想打开哪个应用？"},
            None,
        )
        self.assertEqual(d.status, "paused")
        self.assertFalse(d.should_reflect)
        self.assertFalse(d.escalate)
        self.assertFalse(d.pending)
        self.assertFalse(m.pending)
        self.assertEqual(d.attempt, 0)
        self.assertEqual(m.reflections, 0)
        self.assertEqual(d.prompt, "")
        self.assertEqual(m.status()["last_status"], "paused")
        # The gate only blocks on pending/exhausted.
        self.assertEqual(m.finish_gate(), (True, None))
        m.reset_turn()
        self.assertEqual(m.status()["last_status"], "ok")
        self.assertEqual(m.planner_guidance(), "")

    def test_ask_user_after_exhaustion_keeps_exhausted_until_reset(self):
        m = ActionMonitor(max_reflections=2)
        for _ in range(3):
            fail(m, "press_key", "key press failed")
        self.assertTrue(m.exhausted)
        d = m.observe(
            "ask_user",
            {"question": "连续几次都没点中，要改用搜索打开吗？"},
            {"ok": True, "asked": True, "question": "连续几次都没点中，要改用搜索打开吗？"},
            None,
        )
        self.assertEqual(d.status, "paused")
        self.assertFalse(d.should_reflect)
        self.assertFalse(d.escalate)
        self.assertTrue(d.pending)
        self.assertEqual(d.attempt, 3)
        self.assertEqual(d.prompt, "")
        self.assertTrue(m.pending)
        self.assertTrue(m.exhausted)
        self.assertEqual(m.attempt, 3)
        self.assertEqual(m.reflections, 3)
        self.assertIn("纠正预算已用尽", m.planner_guidance())
        self.assertIn("ask_user", m.planner_guidance())
        self.assertIn("finish(success=false)", m.planner_guidance())
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)
        self.assertEqual(info["attempt"], 3)
        self.assertEqual(info["max_attempts"], 2)

        # Only a new user turn clears the exhausted state.
        m.reset_turn()
        self.assertFalse(m.pending)
        self.assertFalse(m.exhausted)
        self.assertEqual(m.attempt, 0)
        self.assertEqual(m.reflections, 0)
        self.assertEqual(m.total_reflections, 3)
        self.assertEqual(m.total_failures, 3)
        self.assertEqual(m.finish_gate(), (True, None))
        self.assertEqual(m.planner_guidance(), "")


# ---------------------------------------------------------------------------
# finish / finish_gate
# ---------------------------------------------------------------------------


class FinishAndGateTests(unittest.TestCase):
    def test_finish_accepted_when_healthy(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "finish",
            {"summary": "已打开微信", "success": True},
            {"ok": True, "finished": True, "message": "任务已结束"},
            None,
            user_text="打开微信",
        )
        self.assertEqual(d.status, "ok")
        self.assertEqual(d.reason, "finish_accepted")
        self.assertFalse(d.should_reflect)
        self.assertFalse(d.escalate)
        self.assertFalse(d.pending)
        self.assertFalse(d.resolved)
        self.assertEqual(d.attempt, 0)
        self.assertEqual(d.max_attempts, 2)
        self.assertEqual(d.action_name, "finish")
        self.assertEqual(d.diagnosis, "任务已由模型结束。")
        self.assertEqual(d.prompt, "")
        self.assertEqual(d.message, "")
        self.assertEqual(m.total_recoveries, 0)
        self.assertEqual(m.finish_gate(), (True, None))
        self.assertEqual(m.planner_guidance(), "")
        self.assertEqual(m.status()["last_status"], "ok")
        self.assertEqual(m.status()["last_action"], "finish")

    def test_finish_ok_without_finished_field_is_accepted(self):
        # Current semantics: a clean ok=True finish with no error is accepted
        # even if the `finished` flag is absent.
        m = ActionMonitor()
        d = m.observe("finish", {"summary": "完成", "success": True}, {"ok": True}, None)
        self.assertEqual(d.status, "ok")
        self.assertEqual(d.reason, "finish_accepted")
        self.assertFalse(d.should_reflect)
        self.assertEqual(m.finish_gate(), (True, None))

    def test_finish_accepted_after_failed_action_clears_pending(self):
        m = ActionMonitor(max_reflections=2)
        fail(m, "press_key", "first failed")
        self.assertTrue(m.pending)
        self.assertEqual(m.attempt, 1)
        d = m.observe(
            "finish",
            {"summary": "未能完成，找不到目标", "success": False},
            {"ok": True, "finished": True, "message": "任务未完成"},
            None,
        )
        self.assertEqual(d.status, "ok")
        self.assertEqual(d.reason, "finish_accepted")
        self.assertTrue(d.resolved)
        self.assertFalse(d.pending)
        self.assertFalse(d.should_reflect)
        self.assertFalse(d.escalate)
        self.assertEqual(d.attempt, 0)
        self.assertFalse(m.pending)
        self.assertFalse(m.exhausted)
        self.assertEqual(m.attempt, 0)
        self.assertEqual(m.total_recoveries, 1)
        self.assertEqual(m.finish_gate(), (True, None))
        self.assertEqual(m.planner_guidance(), "")
        self.assertEqual(m.status()["last_status"], "ok")
        self.assertEqual(m.status()["last_diagnosis"], "")
        self.assertEqual(m.status()["pending"], False)
        self.assertEqual(m.status()["exhausted"], False)

    def test_finish_accepted_after_rejection_clears_pending(self):
        m = ActionMonitor(max_reflections=2)
        rejected = m.observe(
            "finish",
            {"summary": "已经完成", "success": True},
            {"ok": False, "error": "finish_rejected_unverified",
             "message": "最近一步动作没有在新截图中观察到预期变化，不能仅凭自述判定完成。",
             "hint": "请用新的画面证据核实后再 finish。"},
            None,
        )
        self.assertEqual(rejected.status, "finish_rejected")
        self.assertTrue(m.pending)
        d = m.observe(
            "finish",
            {"summary": "已确认完成", "success": True},
            {"ok": True, "finished": True, "message": "任务已结束"},
            None,
        )
        self.assertEqual(d.status, "ok")
        self.assertTrue(d.resolved)
        self.assertFalse(m.pending)
        self.assertFalse(m.exhausted)
        self.assertEqual(m.attempt, 0)
        self.assertEqual(m.total_recoveries, 1)
        self.assertEqual(m.total_failures, 1)
        self.assertEqual(m.finish_gate(), (True, None))
        self.assertEqual(m.planner_guidance(), "")

    def test_finish_accepted_clears_exhausted_state(self):
        m = ActionMonitor(max_reflections=2)
        for _ in range(3):
            fail(m, "press_key", "key press failed")
        self.assertTrue(m.exhausted)
        self.assertTrue(m.pending)
        self.assertEqual(m.attempt, 3)
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)
        self.assertEqual(info["attempt"], 3)

        d = m.observe(
            "finish",
            {"summary": "重试耗尽，未能完成", "success": False},
            {"ok": True, "finished": True, "message": "任务未完成"},
            None,
        )
        self.assertEqual(d.status, "ok")
        self.assertEqual(d.reason, "finish_accepted")
        self.assertTrue(d.resolved)
        self.assertFalse(d.pending)
        self.assertFalse(m.pending)
        self.assertFalse(m.exhausted)
        self.assertEqual(m.attempt, 0)
        self.assertEqual(m.total_recoveries, 1)
        self.assertEqual(m.finish_gate(), (True, None))
        self.assertEqual(m.planner_guidance(), "")
        self.assertFalse(m.status()["pending"])
        self.assertFalse(m.status()["exhausted"])
        self.assertEqual(m.status()["last_status"], "ok")

    def test_finish_rejected_diagnosis_and_prompt_reinforce_hint(self):
        m = ActionMonitor(max_reflections=2)
        message = "最近一步动作没有在新截图中观察到预期变化，不能仅凭自述判定完成。"
        hint = "请检查最新画面；若目标状态确已达成，请用新的画面证据核实后再 finish；若无法确认，请 ask_user 或如实 finish(success=false)。"
        d = m.observe(
            "finish",
            {"summary": "已经点好了", "success": True},
            {"ok": False, "error": "finish_rejected_unverified", "message": message, "hint": hint},
            None,
            user_text="点击保存按钮",
        )
        self.assertEqual(d.status, "finish_rejected")
        self.assertEqual(d.reason, "finish_rejected_unverified")
        self.assertTrue(d.should_reflect)
        self.assertFalse(d.escalate)
        self.assertTrue(d.pending)
        self.assertFalse(d.resolved)
        self.assertEqual(d.attempt, 1)
        self.assertEqual(d.max_attempts, 2)
        self.assertEqual(d.action_name, "finish")
        self.assertEqual(d.diagnosis, message)
        self.assertEqual(d.message, message)
        self.assertIn("finish_rejected_unverified", d.prompt)
        self.assertIn(message, d.prompt)
        self.assertIn("系统提示：" + hint, d.prompt)
        self.assertIn("状态：finish_rejected", d.prompt)
        self.assertIn("第 1/3 次自检", d.prompt)
        self.assertIn("不要原样重复", d.prompt)
        self.assertIn("先复核最新截图", d.prompt)
        self.assertNotIn("【必须停止原计划】", d.prompt)
        self.assertGreaterEqual(len(d.prompt), 300)
        self.assertLessEqual(len(d.prompt), 2200)
        self.assertTrue(m.pending)
        self.assertEqual(m.reflections, 1)
        self.assertEqual(m.total_failures, 1)
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)
        self.assertEqual(info["error"], "finish_rejected_unresolved_error")
        self.assertIn(message, info["message"])
        self.assertEqual(info["attempt"], 1)
        self.assertEqual(info["max_attempts"], 2)

    def test_finish_rejected_wrong_app_stays_finish_rejected(self):
        m = ActionMonitor(max_reflections=2)
        message = "前台窗口是“WPS Office”，不是目标应用“微信”，不能判定为已打开目标应用。"
        hint = "不要声称目标应用已打开。请重新观察画面：找到文字/图标真正匹配的快捷方式。"
        d = m.observe(
            "finish",
            {"summary": "已打开微信", "success": True},
            {"ok": False, "error": "finish_rejected_wrong_app", "message": message, "hint": hint,
             "foregroundWindow": "WPS Office", "expectedApp": "微信"},
            None,
            user_text="打开微信",
        )
        self.assertEqual(d.status, "finish_rejected")
        self.assertEqual(d.reason, "finish_rejected_wrong_app")
        self.assertTrue(d.should_reflect)
        self.assertTrue(d.pending)
        self.assertEqual(d.diagnosis, message)
        self.assertIn("WPS Office", d.prompt)
        self.assertIn("微信", d.prompt)
        self.assertIn("系统提示：" + hint, d.prompt)
        self.assertEqual(m.reflections, 1)

    def test_finish_failure_without_rejected_prefix_is_failed(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "finish",
            {"success": True, "summary": "完成"},
            {"ok": False, "error": "invalid arguments JSON"},
            None,
        )
        self.assertEqual(d.status, "failed")
        self.assertEqual(d.reason, "invalid arguments JSON")
        self.assertTrue(d.should_reflect)
        self.assertTrue(d.pending)
        self.assertEqual(d.attempt, 1)
        self.assertIn("invalid arguments JSON", d.diagnosis)
        self.assertIn("invalid arguments JSON", d.prompt)

    def test_finish_rejected_missing_message_falls_back_to_hint_or_error(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "finish",
            {"summary": "完成", "success": True},
            {"ok": False, "error": "finish_rejected_no_evidence", "hint": "先完成动作并确认新截图变化。"},
            None,
        )
        self.assertEqual(d.status, "finish_rejected")
        self.assertEqual(d.reason, "finish_rejected_no_evidence")
        self.assertEqual(d.diagnosis, "先完成动作并确认新截图变化。")
        self.assertIn("系统提示：先完成动作并确认新截图变化。", d.prompt)

    def test_finish_gate_allows_when_clean_and_is_read_only(self):
        m = ActionMonitor(max_reflections=2)
        self.assertEqual(m.finish_gate(), (True, None))
        self.assertEqual(m.finish_gate(), (True, None))

        fail(m, "press_key", "first failed")
        before = m.status()
        history_before = list(m._history)
        allowed1, info1 = m.finish_gate()
        allowed2, info2 = m.finish_gate()
        self.assertFalse(allowed1)
        self.assertFalse(allowed2)
        self.assertEqual(info1, info2)
        self.assertEqual(set(info1.keys()), {"error", "message", "hint", "attempt", "max_attempts"})
        self.assertEqual(info1["error"], "finish_rejected_unresolved_error")
        self.assertEqual(info1["attempt"], 1)
        self.assertEqual(info1["max_attempts"], 2)
        self.assertIsInstance(info1["message"], str)
        self.assertIsInstance(info1["hint"], str)
        self.assertIn("尚不能判定任务成功", info1["message"])
        self.assertIn("重新观察画面", info1["hint"])
        self.assertIn("finish(success=true)", info1["hint"])
        self.assertIn("ask_user", info1["hint"])
        self.assertIn("finish(success=false)", info1["hint"])
        # Read-only: state, history and cumulative counters unchanged.
        self.assertEqual(m.status(), before)
        self.assertEqual(m._history, history_before)
        self.assertTrue(m.pending)

        recovered_click(m)
        self.assertEqual(m.finish_gate(), (True, None))

        fail(m, "press_key", "another failure")
        m.reset_turn()
        self.assertEqual(m.finish_gate(), (True, None))

    def test_finish_gate_after_exhausted_reports_attempt_and_limit(self):
        m = ActionMonitor(max_reflections=2)
        for _ in range(3):
            fail(m, "press_key", "key press failed")
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)
        self.assertEqual(set(info.keys()), {"error", "message", "hint", "attempt", "max_attempts"})
        self.assertEqual(info["error"], "finish_rejected_unresolved_error")
        self.assertEqual(info["attempt"], 3)
        self.assertEqual(info["max_attempts"], 2)
        self.assertIn("超过上限 2", info["message"])
        self.assertIn("尚不能判定任务成功", info["message"])
        self.assertIn("ask_user", info["hint"])
        self.assertIn("finish(success=false)", info["hint"])
        # Still read-only while exhausted.
        self.assertTrue(m.pending)
        self.assertTrue(m.exhausted)
        self.assertEqual(m.attempt, 3)
        self.assertEqual(m.reflections, 3)


# ---------------------------------------------------------------------------
# reset_turn / status / env / max_reflections
# ---------------------------------------------------------------------------


class ResetTurnAndStatusTests(unittest.TestCase):
    def test_initial_status_is_json_safe(self):
        m = ActionMonitor()
        st = m.status()
        self.assertFalse(st["pending"])
        self.assertFalse(st["exhausted"])
        self.assertEqual(st["attempt"], 0)
        self.assertEqual(st["max_reflections"], DEFAULT_MAX_REFLECTIONS)
        self.assertEqual(st["reflections"], 0)
        self.assertEqual(st["total_reflections"], 0)
        self.assertEqual(st["total_recoveries"], 0)
        self.assertEqual(st["total_failures"], 0)
        self.assertEqual(st["last_status"], "ok")
        self.assertEqual(st["last_diagnosis"], "")
        self.assertEqual(st["last_action"], "")
        self.assertEqual(json.loads(json.dumps(st, ensure_ascii=False, allow_nan=False)), st)

    def test_status_and_properties_reflect_latest_observation(self):
        m = ActionMonitor(max_reflections=2)
        d = unverified_click(m, user_text="点击保存按钮")
        st = m.status()
        self.assertTrue(st["pending"])
        self.assertFalse(st["exhausted"])
        self.assertEqual(st["attempt"], 1)
        self.assertEqual(st["max_reflections"], 2)
        self.assertEqual(st["reflections"], 1)
        self.assertEqual(st["total_reflections"], 1)
        self.assertEqual(st["total_failures"], 1)
        self.assertEqual(st["total_recoveries"], 0)
        self.assertEqual(st["last_status"], "unverified")
        self.assertEqual(st["last_diagnosis"], d.diagnosis)
        self.assertEqual(st["last_action"], "visual_click")
        self.assertEqual(json.loads(json.dumps(st, ensure_ascii=False, allow_nan=False)), st)
        self.assertTrue(m.pending)
        self.assertFalse(m.exhausted)
        self.assertEqual(m.attempt, 1)
        self.assertEqual(m.reflections, 1)
        self.assertEqual(m.max_reflections, 2)

    def test_reset_turn_clears_pending_attempts_reflections_and_history(self):
        m = ActionMonitor(max_reflections=2)
        fail(m, "press_key", "first failed")
        d2 = fail(m, "press_key", "second failed")
        self.assertEqual(d2.attempt, 2)
        self.assertTrue(m.pending)
        self.assertEqual(m.attempt, 2)
        self.assertEqual(m.reflections, 2)
        self.assertEqual(m.total_reflections, 2)
        self.assertEqual(m.total_failures, 2)
        self.assertGreater(len(m._history), 0)
        self.assertTrue(m.planner_guidance())

        m.reset_turn()
        st = m.status()
        self.assertFalse(m.pending)
        self.assertFalse(m.exhausted)
        self.assertFalse(st["pending"])
        self.assertFalse(st["exhausted"])
        self.assertEqual(m.attempt, 0)
        self.assertEqual(m.reflections, 0)
        self.assertEqual(st["attempt"], 0)
        self.assertEqual(st["reflections"], 0)
        self.assertEqual(st["last_status"], "ok")
        self.assertEqual(st["last_diagnosis"], "")
        self.assertEqual(st["last_action"], "")
        self.assertEqual(m._history, [])
        self.assertEqual(m.planner_guidance(), "")
        self.assertEqual(m.finish_gate(), (True, None))
        # Cumulative statistics survive reset_turn.
        self.assertEqual(st["total_reflections"], 2)
        self.assertEqual(st["total_failures"], 2)
        self.assertEqual(st["total_recoveries"], 0)
        self.assertEqual(st["max_reflections"], 2)
        # A new episode starts from attempt=1 again.
        d3 = fail(m, "press_key", "third failed")
        self.assertEqual(d3.status, "failed")
        self.assertEqual(d3.attempt, 1)
        self.assertFalse(d3.escalate)
        self.assertEqual(m.reflections, 1)
        self.assertEqual(m.total_reflections, 3)
        self.assertEqual(m.total_failures, 3)

    def test_reset_turn_clears_exhausted_state_and_history(self):
        m = ActionMonitor(max_reflections=2)
        for _ in range(3):
            fail(m, "press_key", "key press failed")
        self.assertTrue(m.pending)
        self.assertTrue(m.exhausted)
        self.assertEqual(m.attempt, 3)
        self.assertEqual(m.reflections, 3)
        self.assertEqual(m.total_reflections, 3)
        self.assertEqual(m.total_failures, 3)
        self.assertGreater(len(m._history), 0)
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)

        m.reset_turn()
        st = m.status()
        self.assertFalse(m.pending)
        self.assertFalse(m.exhausted)
        self.assertEqual(m.attempt, 0)
        self.assertEqual(m.reflections, 0)
        self.assertEqual(st["last_status"], "ok")
        self.assertEqual(st["last_diagnosis"], "")
        self.assertEqual(st["last_action"], "")
        self.assertEqual(m._history, [])
        self.assertEqual(m.planner_guidance(), "")
        self.assertEqual(m.finish_gate(), (True, None))
        # Cumulative stats kept.
        self.assertEqual(st["total_reflections"], 3)
        self.assertEqual(st["total_failures"], 3)
        self.assertEqual(st["total_recoveries"], 0)
        # New turn: first anomaly is attempt 1 and not escalated.
        d = fail(m, "press_key", "fresh turn failure")
        self.assertEqual(d.status, "failed")
        self.assertEqual(d.attempt, 1)
        self.assertFalse(d.escalate)
        self.assertFalse(m.exhausted)
        self.assertTrue(m.pending)
        self.assertEqual(m.total_failures, 4)
        self.assertEqual(m.total_reflections, 4)

    def test_reset_turn_preserves_recovery_total(self):
        m = ActionMonitor(max_reflections=2)
        fail(m, "press_key", "first failed")
        recovered_click(m)
        self.assertEqual(m.total_recoveries, 1)
        m.reset_turn()
        st = m.status()
        self.assertEqual(st["total_recoveries"], 1)
        self.assertEqual(st["total_failures"], 1)
        self.assertEqual(st["total_reflections"], 1)
        self.assertEqual(st["reflections"], 0)
        self.assertEqual(st["last_status"], "ok")


class EnvAndMaxTests(unittest.TestCase):
    def test_env_max_zero_escalates_on_first_failure(self):
        with recovery_env("0"):
            m = ActionMonitor()
            self.assertEqual(m.max_reflections, 0)
            d = fail(m, "press_key", "key press failed")
            self.assertEqual(d.status, "exhausted")
            self.assertTrue(d.escalate)
            self.assertTrue(d.should_reflect)
            self.assertTrue(d.pending)
            self.assertFalse(d.resolved)
            self.assertEqual(d.attempt, 1)
            self.assertEqual(d.max_attempts, 0)
            self.assertIn("已连续 1 次未通过自检", d.diagnosis)
            self.assertIn("超过上限 0", d.diagnosis)
            self.assertIn("【必须停止原计划】", d.prompt)
            self.assertIn("第 1/1 次自检", d.prompt)
            self.assertTrue(m.pending)
            self.assertTrue(m.exhausted)
            self.assertEqual(m.attempt, 1)
            self.assertEqual(m.reflections, 1)
            self.assertEqual(m.total_failures, 1)
            self.assertEqual(m.status()["max_reflections"], 0)
            allowed, info = m.finish_gate()
            self.assertFalse(allowed)
            self.assertEqual(info["attempt"], 1)
            self.assertEqual(info["max_attempts"], 0)
            self.assertIn("超过上限 0", info["message"])
            guidance = m.planner_guidance()
            self.assertIn("纠正预算已用尽", guidance)
            self.assertIn("上限 0", guidance)
            self.assertIn("ask_user", guidance)
            self.assertIn("finish(success=false)", guidance)

    def test_env_max_parsing_and_invalid_fallback(self):
        cases = [
            (None, 2),  # unset -> default
            ("0", 0),
            ("3", 3),
            (" 4 ", 4),
            ("abc", 2),
            ("", 2),
            ("2.5", 2),
            ("-1", 0),
            ("99", 8),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                with recovery_env(raw):
                    self.assertEqual(ActionMonitor().max_reflections, expected)
        # Explicit constructor argument wins over env.
        with recovery_env("0"):
            self.assertEqual(ActionMonitor(max_reflections=2).max_reflections, 2)
            self.assertEqual(ActionMonitor(max_reflections=0).max_reflections, 0)
        with recovery_env("5"):
            self.assertEqual(ActionMonitor(max_reflections="3").max_reflections, 3)
            self.assertEqual(ActionMonitor(max_reflections="bad").max_reflections, 2)
            self.assertEqual(ActionMonitor(max_reflections=-4).max_reflections, 0)
            self.assertEqual(ActionMonitor(max_reflections=10).max_reflections, 8)
        self.assertEqual(DEFAULT_MAX_REFLECTIONS, 2)

    def test_max_reflections_one_exhausts_on_second_failure(self):
        m = ActionMonitor(max_reflections=1)
        d1 = fail(m, "press_key", "first")
        self.assertEqual(d1.status, "failed")
        self.assertEqual(d1.attempt, 1)
        self.assertFalse(d1.escalate)
        self.assertFalse(m.exhausted)
        self.assertEqual(d1.max_attempts, 1)

        d2 = fail(m, "press_key", "second")
        self.assertEqual(d2.status, "exhausted")
        self.assertTrue(d2.escalate)
        self.assertTrue(m.exhausted)
        self.assertEqual(d2.attempt, 2)
        self.assertEqual(d2.max_attempts, 1)
        self.assertIn("超过上限 1", d2.diagnosis)
        self.assertIn("第 2/2 次自检", d2.prompt)
        allowed, info = m.finish_gate()
        self.assertFalse(allowed)
        self.assertEqual(info["attempt"], 2)
        self.assertEqual(info["max_attempts"], 1)


# ---------------------------------------------------------------------------
# prompt / planner_guidance
# ---------------------------------------------------------------------------


class PromptAndGuidanceTests(unittest.TestCase):
    def test_prompt_contains_hard_constraints_goal_action_outcome_and_context(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "visual_click",
            {"target": "微信图标", "approx_point": [100, 200], "clicks": 1},
            {"ok": False, "error": "click_failed", "reason": "click_failed", "hint": "请换一个更可靠的位置"},
            None,
            user_text="打开微信并发送消息",
            context="当前在微信聊天窗口",
        )
        prompt = d.prompt
        # System-monitor framing (not a new user instruction).
        self.assertIn("【自检监控提示｜系统消息，不是用户的新指令】", prompt)
        self.assertIn("系统消息", prompt)
        self.assertIn("不是用户的新指令", prompt)
        # Goal / previous action / args / outcome digest / diagnosis / attempts.
        self.assertIn("用户目标：打开微信并发送消息", prompt)
        self.assertIn("上一步动作：visual_click", prompt)
        self.assertIn('"target": "微信图标"', prompt)
        self.assertIn('"approx_point": [100, 200]', prompt)
        self.assertIn("执行结果：", prompt)
        self.assertIn('"ok": false', prompt)
        self.assertIn('"error": "click_failed"', prompt)
        self.assertIn('"reason": "click_failed"', prompt)
        self.assertIn('"verified": null', prompt)
        self.assertIn('"wrong_app": false', prompt)
        self.assertIn("监控判断：上一步动作执行失败：click_failed", prompt)
        self.assertIn("状态：failed", prompt)
        self.assertIn("第 1/3 次自检", prompt)
        self.assertIn("最近上下文：当前在微信聊天窗口", prompt)
        self.assertIn("系统提示：请换一个更可靠的位置", prompt)
        # Hard constraints.
        self.assertIn("不要继续原计划硬做", prompt)
        self.assertIn("先复核最新截图", prompt)
        self.assertIn("错在哪里", prompt)
        self.assertIn("不要原样重复", prompt)
        self.assertIn("同一个动作/目标/坐标", prompt)
        self.assertIn("重试必须换策略", prompt)
        self.assertIn("每次只做一个动作", prompt)
        self.assertIn("核对新画面是否真正朝用户目标前进", prompt)
        self.assertIn("ask_user", prompt)
        self.assertIn("finish(success=false)", prompt)
        self.assertIn("绝不能把未达成说成成功", prompt)
        self.assertIn("只有观察到目标状态确已达成", prompt)
        self.assertIn("finish(success=true)", prompt)
        self.assertNotIn("【必须停止原计划】", prompt)
        self.assertGreaterEqual(len(prompt), 300)
        self.assertLessEqual(len(prompt), 2200)

    def test_escalated_prompt_requires_stop_and_honest_finish(self):
        m = ActionMonitor(max_reflections=2)
        for _ in range(3):
            d = fail(m, "press_key", "key press failed")
        prompt = d.prompt
        self.assertEqual(d.status, "exhausted")
        self.assertIn("【必须停止原计划】", prompt)
        self.assertIn("连续自我纠正仍未通过验证，不能再重复旧动作或继续盲点", prompt)
        self.assertIn("现在只能：调用 ask_user", prompt)
        self.assertIn("finish(success=false)", prompt)
        self.assertIn("如实结束", prompt)
        self.assertIn("不得调用其他动作工具", prompt)
        self.assertIn("不得宣称任务成功", prompt)
        self.assertIn("状态：exhausted", prompt)
        self.assertIn("第 3/3 次自检", prompt)
        self.assertIn("停止原计划，向用户确认或如实结束", prompt)
        self.assertIn("key press failed", prompt)
        self.assertNotIn("【现在请先自检，再决定下一步】", prompt)
        # The exhausted prompt is still a system-monitor message, not a user order.
        self.assertIn("不是用户的新指令", prompt)
        self.assertLessEqual(len(prompt), 2200)

    def test_guidance_and_prompt_include_user_goal_when_passed_each_time(self):
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "visual_click",
            {"target": "保存按钮"},
            {"ok": True, "verified": False},
            visual_entry(verified=False),
            user_text="把文档保存下来",
            context="Excel 表格未保存",
        )
        self.assertIn("用户目标：把文档保存下来", d.prompt)
        self.assertIn("最近上下文：Excel 表格未保存", d.prompt)
        self.assertGreaterEqual(len(d.prompt), 300)

    def test_prompt_is_bounded_for_huge_inputs(self):
        m = ActionMonitor(max_reflections=2)
        huge_args = {"target": "目" * 5000, "text": "文" * 5000, "nested": {"blob": "x" * 5000}}
        d = m.observe(
            "type_text",
            huge_args,
            {"ok": False, "error": "错" * 1000, "reason": "reason_" + "r" * 300,
             "message": "信" * 1000, "hint": "提" * 1000},
            None,
            user_text="目" * 5000,
            context="上" * 5000,
        )
        self.assertEqual(d.status, "failed")
        self.assertTrue(d.prompt.startswith("【自检监控提示｜系统消息，不是用户的新指令】"))
        self.assertLessEqual(len(d.prompt), 2200)
        self.assertGreater(len(d.prompt), 0)
        event = d.to_event()
        self.assertEqual(json.loads(json.dumps(event, ensure_ascii=False, allow_nan=False)), event)

    def test_planner_guidance_pending_recovered_and_exhausted(self):
        m = ActionMonitor(max_reflections=2)
        self.assertEqual(m.planner_guidance(), "")  # healthy
        d1 = unverified_click(m, user_text="点击保存按钮")
        guidance = m.planner_guidance()
        self.assertIn("【自检监控纠错指导｜系统消息】", guidance)
        self.assertIn("之前动作异常：", guidance)
        self.assertIn("没有观察到预期的画面变化", guidance)
        self.assertIn("已自检 1 次（上限 2）。", guidance)
        self.assertIn("不要原样重复", guidance)
        self.assertIn("重新观察截图", guidance)
        self.assertIn("ask_user", guidance)
        self.assertNotIn("纠正预算已用尽", guidance)

        recovered_click(m)
        self.assertEqual(m.planner_guidance(), "")

        # Exhausted guidance again after three anomalies in a fresh episode.
        for _ in range(3):
            d_last = fail(m, "press_key", "key failed")
        self.assertEqual(d_last.status, "exhausted")
        guidance = m.planner_guidance()
        self.assertIn("【自检监控纠错指导｜系统消息】", guidance)
        self.assertIn("已自检 3 次（上限 2）。", guidance)
        self.assertIn("纠正预算已用尽", guidance)
        self.assertIn("ask_user", guidance)
        self.assertIn("finish(success=false)", guidance)
        self.assertNotIn("不要原样重复", guidance)

        # finish(false) clears the guidance.
        m.observe("finish", {"summary": "未完成", "success": False},
                  {"ok": True, "finished": True, "message": "任务未完成"}, None)
        self.assertEqual(m.planner_guidance(), "")

    def test_planner_guidance_uses_latest_anomaly_details(self):
        m = ActionMonitor(max_reflections=2)
        m.observe(
            "visual_click",
            {"target": "桌面上微信图标"},
            {"ok": True, "verified": False, "wrong_app": True, "reason": "app_launch_window_mismatch",
             "wrong_app_title": "WPS Office", "expected_app": "微信"},
            visual_entry(verified=False, evidence_relevant=True, expect_change=True),
            user_text="打开微信",
        )
        guidance = m.planner_guidance()
        self.assertIn("打开微信", guidance)
        self.assertIn("wrong_app", guidance)
        self.assertIn("WPS Office", guidance)
        self.assertIn("微信", guidance)
        self.assertIn("已自检 1 次（上限 2）。", guidance)


# ---------------------------------------------------------------------------
# malformed / hostile input tolerance
# ---------------------------------------------------------------------------


class RobustnessTests(unittest.TestCase):
    def test_observe_tolerates_none_and_non_dict_inputs(self):
        cases = [
            (None, None, None),
            ("bad args", ["bad result"], "bad entry"),
            ({"target": "x"}, "bad result", 123),
        ]
        for args, result, entry in cases:
            with self.subTest(args=args, result=result, entry=entry):
                m = ActionMonitor(max_reflections=2)
                d = m.observe("visual_click", args, result, entry)
                self.assertIsInstance(d, MonitorDecision)
                self.assertEqual(d.status, "failed")
                self.assertTrue(d.should_reflect)
                self.assertTrue(d.pending)
                self.assertEqual(d.attempt, 1)
                self.assertFalse(d.escalate)
                self.assertTrue(m.pending)
                event = d.to_event()
                self.assertEqual(event["status"], "failed")
                self.assertEqual(json.loads(json.dumps(event, ensure_ascii=False, allow_nan=False)), event)

    def test_observe_tolerates_circular_and_unserializable_args(self):
        circular: dict = {}
        circular["self"] = circular
        circular["target"] = "保存按钮"
        m = ActionMonitor(max_reflections=2)
        d = m.observe(
            "visual_click",
            circular,
            {"ok": True, "verified": False, "reason": "planner_point_clicked_no_change"},
            None,
        )
        self.assertEqual(d.status, "unverified")
        self.assertEqual(d.attempt, 1)
        self.assertTrue(d.prompt)
        self.assertLessEqual(len(d.prompt), 2200)
        event = d.to_event()
        self.assertEqual(json.loads(json.dumps(event, ensure_ascii=False, allow_nan=False)), event)

        # An object whose str() explodes inside json.dumps(default=str).
        class Unprintable:
            def __str__(self):
                raise RuntimeError("cannot stringify")

            def __repr__(self):
                raise RuntimeError("cannot repr")

        m2 = ActionMonitor()
        d2 = m2.observe("visual_click", {"target": "保存按钮", "weird": Unprintable()},
                        {"ok": True, "verified": False}, None)
        self.assertEqual(d2.status, "unverified")
        self.assertIsInstance(d2.prompt, str)
        self.assertLessEqual(len(d2.prompt), 2200)
        self.assertEqual(json.loads(json.dumps(d2.to_event(), ensure_ascii=False, allow_nan=False)), d2.to_event())

    def test_observe_fail_open_on_hostile_name_or_broken_result(self):
        class BadName:
            def __str__(self):
                raise RuntimeError("boom")

            def __bool__(self):
                return True

        m = ActionMonitor(max_reflections=2)
        d = m.observe(BadName(), {"x": object()}, {"ok": True})
        self.assertEqual(d.status, "monitor_error")
        self.assertEqual(d.reason, "RuntimeError: boom")
        self.assertEqual(d.action_name, "")
        self.assertFalse(d.should_reflect)
        self.assertFalse(d.escalate)
        self.assertFalse(d.pending)
        self.assertEqual(d.attempt, 0)
        self.assertEqual(d.prompt, "")
        self.assertIn("fail-open", d.diagnosis)
        self.assertFalse(m.pending)
        self.assertEqual(m.attempt, 0)
        self.assertEqual(m.reflections, 0)
        self.assertEqual(m.status()["last_status"], "monitor_error")
        event = d.to_event()
        self.assertEqual(event["status"], "monitor_error")
        self.assertEqual(json.loads(json.dumps(event, ensure_ascii=False, allow_nan=False)), event)
        # The monitor remains usable after a fail-open event.
        ok = m.observe("press_key", {"key": "win"}, {"ok": True})
        self.assertEqual(ok.status, "ok")
        self.assertEqual(m.finish_gate(), (True, None))

        class BrokenDict(dict):
            def get(self, *args, **kwargs):
                raise RuntimeError("bad get")

        m2 = ActionMonitor(max_reflections=2)
        d2 = m2.observe("visual_click", {"target": "保存按钮"}, BrokenDict())
        self.assertEqual(d2.status, "monitor_error")
        self.assertIn("RuntimeError: bad get", d2.reason)
        self.assertFalse(d2.should_reflect)
        self.assertFalse(m2.pending)
        self.assertEqual(m2.attempt, 0)
        self.assertEqual(m2.reflections, 0)
        self.assertFalse(m2.exhausted)
        self.assertEqual(m2.finish_gate(), (True, None))
        self.assertEqual(json.loads(json.dumps(d2.to_event(), ensure_ascii=False, allow_nan=False)), d2.to_event())

    def test_observe_never_raises_for_odd_scalar_arguments(self):
        m = ActionMonitor()
        cases = [
            ("finish", {}, "not-a-dict", None),
            (123, None, {"ok": True}, None),
            (b"visual_click", {}, {"ok": True}, []),
            ("visual_click", [], {"ok": True, "verified": False}, ()),
        ]
        for name, args, result, entry in cases:
            with self.subTest(name=name):
                d = m.observe(name, args, result, entry)
                self.assertIsInstance(d, MonitorDecision)
                self.assertIn(d.status, {"ok", "failed", "unverified", "ignored", "paused", "pending", "exhausted", "monitor_error"})
                self.assertIsInstance(d.prompt, str)
                event = d.to_event()
                self.assertEqual(json.loads(json.dumps(event, ensure_ascii=False, allow_nan=False)), event)


if __name__ == "__main__":
    unittest.main()

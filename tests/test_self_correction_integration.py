"""v0.7 self-correction integration tests (offline, no network, no real API key).

Covers: failed/unverified action -> reflection prompt injected instead of
letting the realtime model continue blindly; verified corrective action ->
recovered; exhausted budget blocks further tools and false success finish;
finish rejection triggers reflection; semantic ActionCritic "wrong" verdict
triggers reflection; fallback planner note + guidance include monitor output.
"""

from __future__ import annotations

import base64
import os
import time
import unittest
from unittest.mock import patch

from action_monitor import ActionMonitor


class FakeQwen:
    def __init__(self) -> None:
        self.tools = None
        self.tool_results: list[tuple[str, str, dict]] = []
        self.texts: list[str] = []
        self.responses = 0

    async def send_tool_result(self, call_id: str, name: str, result: dict) -> None:
        self.tool_results.append((call_id, name, result))

    async def send_text(self, text: str) -> None:
        self.texts.append(text)

    async def request_response(self) -> None:
        self.responses += 1


class FakeClient:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def send_text(self, data: str) -> None:
        import json

        self.events.append(json.loads(data))


class FakeCritic:
    def __init__(self, review: dict) -> None:
        self.result = review
        self.calls: list[tuple[tuple, dict]] = []

    def review(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.result


def _entry(name: str = "visual_click", *, ok: bool = True, verified: bool = True, evidence: bool = True) -> dict:
    return {
        "name": name,
        "ok": ok,
        "detail": "visual action",
        "ts": time.time(),
        "vision": True,
        "evidence_relevant": evidence,
        "verified": verified,
        "expect_change": True,
    }


class SelfCorrectionIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        from engine import RealtimeDeckEngine

        self._old_fallback = os.environ.get("LUOZI_FALLBACK_PLANNER")
        self._old_critic = os.environ.get("LUOZI_ACTION_CRITIC")
        os.environ["LUOZI_FALLBACK_PLANNER"] = "0"
        self.engine = RealtimeDeckEngine("sk-test-selfcheck-only")
        self.engine._action_monitor = ActionMonitor(max_reflections=2)
        self.engine._action_critic = None
        self.engine.qwen = FakeQwen()
        self.engine._running = True
        self.client = FakeClient()
        self.engine.clients.add(self.client)

    def tearDown(self) -> None:
        if self._old_fallback is None:
            os.environ.pop("LUOZI_FALLBACK_PLANNER", None)
        else:
            os.environ["LUOZI_FALLBACK_PLANNER"] = self._old_fallback
        if self._old_critic is None:
            os.environ.pop("LUOZI_ACTION_CRITIC", None)
        else:
            os.environ["LUOZI_ACTION_CRITIC"] = self._old_critic

    def _fake_apply(self, name: str, result: dict, *, entry: dict | None = None, calls: list | None = None):
        async def fake(name_: str, args: dict):
            if calls is not None:
                calls.append((name_, args))
            self.engine.actions.append(entry or _entry(name_, ok=bool(result.get("ok")), verified=bool(result.get("verified"))))
            return result

        return fake

    async def test_failed_action_injects_reflection_prompt_instead_of_continuing(self):
        q = self.engine.qwen
        fake = self._fake_apply(
            "visual_click",
            {"ok": False, "error": "click_failed", "reason": "click_failed", "hint": "请重新定位保存按钮", "verified": False},
        )
        self.engine._apply_tool = fake
        await self.engine._handle_tool_calls([{"call_id": "c1", "name": "visual_click", "args": {"target": "保存按钮"}}])
        self.assertEqual(len(q.tool_results), 1)
        # The realtime model must receive the monitor prompt, NOT a plain
        # request to continue its original plan.
        self.assertEqual(q.responses, 0)
        self.assertEqual(len(q.texts), 1)
        prompt = q.texts[0]
        self.assertIn("自检监控", prompt)
        self.assertIn("不是用户的新指令", prompt)
        self.assertIn("保存按钮", prompt)
        self.assertIn("不要原样重复", prompt)
        self.assertIn("ask_user", prompt)
        self.assertIn("finish(success=false)", prompt)
        st = self.engine._action_monitor.status()
        self.assertTrue(st["pending"])
        self.assertEqual(st["attempt"], 1)
        types = [e.get("type") for e in self.client.events]
        self.assertIn("reflection", types)
        self.assertIn("transcript", types)
        self.assertTrue(any(e.get("type") == "action" and e.get("action", {}).get("name") == "self_check" for e in self.client.events))

    async def test_verified_success_after_reflection_recovers(self):
        q = self.engine.qwen
        self.engine._apply_tool = self._fake_apply(
            "visual_click", {"ok": False, "error": "click_failed", "reason": "click_failed", "verified": False}
        )
        await self.engine._handle_tool_calls([{"call_id": "c1", "name": "visual_click", "args": {"target": "保存"}}])
        self.assertTrue(self.engine._action_monitor.pending)
        self.engine._apply_tool = self._fake_apply(
            "visual_click", {"ok": True, "verified": True, "reason": "changed"}, entry=_entry(verified=True)
        )
        await self.engine._handle_tool_calls([{"call_id": "c2", "name": "visual_click", "args": {"target": "保存"}}])
        self.assertFalse(self.engine._action_monitor.pending)
        self.assertEqual(self.engine._action_monitor.status()["total_recoveries"], 1)
        # Second call used normal request_response (no new reflection prompt).
        self.assertEqual(q.responses, 1)
        self.assertEqual(len(q.texts), 1)
        self.assertTrue(any(e.get("type") == "reflection" and e.get("active") is False and e.get("resolved") for e in self.client.events))

    async def test_wrong_app_result_triggers_reflection(self):
        q = self.engine.qwen
        result = {
            "ok": True,
            "verified": False,
            "wrong_app": True,
            "error": "app_launch_window_mismatch",
            "reason": "app_launch_window_mismatch",
            "foregroundWindow": "WPS Office",
            "expectedApp": "微信",
            "message": "前台窗口是 WPS Office，不是目标应用 微信。",
            "hint": "不要声称微信已打开。",
        }
        self.engine._apply_tool = self._fake_apply("visual_click", result, entry=_entry(ok=True, verified=False))
        await self.engine._handle_tool_calls([{"call_id": "c1", "name": "visual_click", "args": {"target": "微信图标"}}])
        self.assertTrue(self.engine._action_monitor.pending)
        self.assertEqual(len(q.texts), 1)
        self.assertIn("WPS Office", q.texts[0])
        self.assertIn("微信", q.texts[0])
        self.assertIn("不要原样重复", q.texts[0])

    async def test_finish_rejection_triggers_reflection(self):
        q = self.engine.qwen
        result = {
            "ok": False,
            "error": "finish_rejected_unverified",
            "message": "最近一步动作没有在新截图中观察到预期变化，不能仅凭自述判定完成。",
            "hint": "请检查最新画面；若确已达成，请用新的画面证据核实后再 finish。",
        }
        self.engine._apply_tool = self._fake_apply("finish", result, entry={"name": "finish", "ok": False, "ts": time.time()})
        await self.engine._handle_tool_calls([{"call_id": "c1", "name": "finish", "args": {"summary": "完成了", "success": True}}])
        st = self.engine._action_monitor.status()
        self.assertEqual(st["last_status"], "finish_rejected")
        self.assertTrue(st["pending"])
        self.assertEqual(len(q.texts), 1)
        self.assertIn("最近一步动作没有", q.texts[0])
        self.assertIn("finish(success=true)", q.texts[0])

    async def test_exhausted_monitor_blocks_blind_tools_and_false_finish_but_allows_honest_finish(self):
        eng = self.engine
        # A previous verified click gives the existing finish evidence gate
        # something to pass; the monitor gate must still reject false success.
        eng.actions.append(_entry(verified=True))
        for i in range(3):
            eng._action_monitor.observe(
                "visual_click", {"target": "x"},
                {"ok": False, "error": "click_failed", "reason": "click_failed", "verified": False},
                _entry(ok=False, verified=False), user_text="帮我保存文件",
            )
        self.assertTrue(eng._action_monitor.exhausted)
        blocked = await eng._apply_tool("visual_click", {"target": "再次点击"})
        self.assertFalse(blocked["ok"])
        self.assertEqual(blocked["error"], "recovery_exhausted")
        self.assertIn("ask_user", blocked["hint"])
        rejected = await eng._apply_tool("finish", {"summary": "已经保存好了", "success": True})
        self.assertFalse(rejected["ok"])
        self.assertEqual(rejected["error"], "finish_rejected_unresolved_error")
        self.assertIsNone(eng.finish_summary)
        # Honest failure finish is accepted, clears the monitor, and ends the task.
        await eng._handle_tool_calls([{"call_id": "f1", "name": "finish", "args": {"summary": "未能保存，已停止", "success": False}}])
        self.assertEqual(eng.finish_summary, "未能保存，已停止")
        self.assertFalse(eng._action_monitor.exhausted)
        self.assertFalse(eng._action_monitor.pending)
        self.assertIn("任务未完成", str(eng.executor.last_action))

    async def test_orchestrator_gate_blocks_when_monitor_exhausted_but_allows_ask_user(self):
        eng = self.engine
        for i in range(3):
            eng._action_monitor.observe(
                "visual_click", {"target": "x"},
                {"ok": False, "error": "click_failed", "verified": False}, _entry(ok=False, verified=False),
            )
        self.assertTrue(eng._action_monitor.exhausted)
        blocked = await eng._apply_tool("visual_click", {"target": "x"})
        self.assertEqual(blocked["error"], "recovery_exhausted")
        # ask_user is explicitly allowed even when the action budget is gone.
        # (Use the real ask_user path; it only sets phase/broadcasts.)
        asked = await eng._apply_tool("ask_user", {"question": "保存时失败了，要我怎么处理？"})
        self.assertTrue(asked.get("ok"))
        self.assertTrue(asked.get("asked"))
        self.assertTrue(eng._action_monitor.exhausted)  # sticky until user turn/finish

    async def test_semantic_critic_wrong_triggers_reflection(self):
        eng = self.engine
        q = eng.qwen
        critic = FakeCritic({
            "reviewed": True,
            "verdict": "wrong",
            "diagnosis": "本应点击保存，却点到了取消按钮",
            "correction": "重新打开对话框并点击保存按钮，不要点取消",
            "confidence": 0.93,
            "latency_ms": 50,
            "model": "fake-critic",
            "error": None,
        })
        eng._action_critic = critic
        eng.last_frame_b64 = base64.b64encode(b"after-jpeg-bytes").decode("ascii")
        eng.transcripts["u"] = {"role": "user", "text": "帮我保存文件", "final": True, "ts": time.time()}
        eng._apply_tool = self._fake_apply("visual_click", {"ok": True, "verified": True, "reason": "changed"}, entry=_entry(verified=True))
        await eng._handle_tool_calls([{"call_id": "c1", "name": "visual_click", "args": {"target": "保存按钮"}}])
        self.assertEqual(len(critic.calls), 1)
        args, kwargs = critic.calls[0]
        self.assertEqual(kwargs.get("after_jpeg"), b"after-jpeg-bytes")
        self.assertEqual(kwargs.get("before_jpeg"), b"after-jpeg-bytes")
        self.assertIn("保存", args[0])
        self.assertEqual(args[1], "visual_click")
        self.assertTrue(eng._action_monitor.pending)
        self.assertEqual(len(q.texts), 1)
        prompt = q.texts[0]
        self.assertIn("语义审查", prompt)
        self.assertIn("取消", prompt)
        self.assertIn("不要点取消", prompt)
        self.assertIn("不要原样重复", prompt)
        # Critic decision is surfaced in the reflection event for UI/logs.
        reflection_events = [e for e in self.client.events if e.get("type") == "reflection" and e.get("active")]
        self.assertTrue(reflection_events)
        self.assertEqual(reflection_events[-1]["decision"].get("status"), "unverified")

    async def test_semantic_critic_ok_does_not_reflect(self):
        eng = self.engine
        q = eng.qwen
        critic = FakeCritic({
            "reviewed": True, "verdict": "ok", "diagnosis": "保存成功", "correction": "",
            "confidence": 0.9, "latency_ms": 10, "model": "fake-critic", "error": None,
        })
        eng._action_critic = critic
        eng.last_frame_b64 = base64.b64encode(b"after").decode("ascii")
        eng._apply_tool = self._fake_apply("visual_click", {"ok": True, "verified": True, "reason": "changed"}, entry=_entry(verified=True))
        await eng._handle_tool_calls([{"call_id": "c1", "name": "visual_click", "args": {"target": "保存按钮"}}])
        self.assertEqual(len(critic.calls), 1)
        self.assertFalse(eng._action_monitor.pending)
        self.assertEqual(q.texts, [])
        self.assertEqual(q.responses, 1)

    async def test_semantic_critic_skipped_or_error_is_fail_open(self):
        eng = self.engine
        q = eng.qwen
        for verdict in ("skipped", "error"):
            eng._action_monitor.reset_turn()
            critic = FakeCritic({
                "reviewed": False, "verdict": verdict, "diagnosis": "", "correction": "",
                "confidence": 0.0, "latency_ms": 5, "model": "fake-critic", "error": "timeout" if verdict == "error" else None,
            })
            eng._action_critic = critic
            eng.last_frame_b64 = base64.b64encode(b"after").decode("ascii")
            eng._apply_tool = self._fake_apply("visual_click", {"ok": True, "verified": True, "reason": "changed"}, entry=_entry(verified=True))
            q.texts.clear(); q.responses = 0
            await eng._handle_tool_calls([{"call_id": f"c-{verdict}", "name": "visual_click", "args": {"target": "保存"}}])
            self.assertFalse(eng._action_monitor.pending)
            self.assertEqual(q.texts, [])
            self.assertEqual(q.responses, 1)

    async def test_fallback_note_includes_reflection_prompt_after_failed_action(self):
        eng = self.engine
        q = eng.qwen
        os.environ["LUOZI_FALLBACK_PLANNER"] = "1"
        now = time.time()
        eng.transcripts["u"] = {"role": "user", "text": "帮我把文件保存一下。", "final": True, "ts": now}
        eng.transcripts["a"] = {"role": "assistant", "text": "好的，开始。我现在就去点保存。", "final": True, "ts": now}
        eng._turn_started_at = now - 0.1
        eng._response_tool_calls = 0
        eng._fallback_steps = 0
        eng._run_fallback_planner_sync = lambda u, c, j: {"name": "visual_click", "args": {"target": "保存按钮"}, "latency_ms": 5}
        eng._fallback_frame_jpeg = lambda: b"jpeg"
        eng._apply_tool = self._fake_apply("visual_click", {"ok": False, "error": "click_failed", "reason": "click_failed", "verified": False})
        await eng._handle_event({"type": "response.done", "response": {"id": "r1", "usage": {}}})
        self.assertEqual(len(q.texts), 1)
        note = q.texts[0]
        self.assertIn("系统已执行强制动作", note)
        self.assertIn("自检监控", note)
        self.assertIn("不要原样重复", note)
        self.assertTrue(eng._action_monitor.pending)

    async def test_planner_guidance_is_appended_to_fallback_context(self):
        eng = self.engine
        eng._action_monitor.observe(
            "visual_click", {"target": "保存"},
            {"ok": False, "error": "click_failed", "reason": "click_failed", "verified": False},
            _entry(ok=False, verified=False), user_text="帮我保存文件",
        )
        captured = {}

        def fake_plan(user_text, context, jpeg, tools, api_key, **kwargs):
            captured["context"] = context
            captured["user_text"] = user_text
            return None

        with patch("action_planner.plan_action", side_effect=fake_plan):
            eng._run_fallback_planner_sync("帮我保存文件", "最近动作：click failed", b"jpeg")
        self.assertIn("自检监控纠错指导", captured["context"])
        self.assertIn("不要原样重复", captured["context"])
        self.assertEqual(captured["user_text"], "帮我保存文件")

    async def test_new_user_turn_resets_pending_monitor_state(self):
        eng = self.engine
        eng._action_monitor.observe(
            "visual_click", {"target": "x"},
            {"ok": False, "error": "click_failed", "verified": False}, _entry(ok=False, verified=False), user_text="旧任务",
        )
        self.assertTrue(eng._action_monitor.pending)
        # No realtime session: send_user_text still resets the previous turn
        # before reporting that listening must be started.
        await eng.send_user_text("新任务：打开记事本")
        self.assertFalse(eng._action_monitor.pending)
        self.assertEqual(eng._action_monitor.attempt, 0)


if __name__ == "__main__":
    unittest.main()

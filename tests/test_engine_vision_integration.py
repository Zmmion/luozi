"""Integration-level tests for the v2.0 pure-vision route in ``engine.py``.

Uses fake grounder/frame/executor so no real mouse/keyboard/GPU/network is
touched. These tests pin the gate between FastVisualPointer and the realtime
planner: planner-visible observations must never contain pixel coordinates.
"""
from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image, ImageDraw

from engine import RealtimeDeckEngine
from vision_policy import FastVisualPointer


class FakeGrounder:
    def __init__(self, result):
        self.result = result
        self.calls = []

    def ground(self, req):
        self.calls.append(req)
        return self.result


class FakeExecutor:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail
        self.actions_done = 0
        self.last_action = ""

    def run(self, name, args, abort=None):
        self.calls.append((name, dict(args)))
        if self.fail:
            return {"ok": False, "error": "fake executor failure"}
        return {"ok": True, "detail": f"fake {name}", "elapsed_ms": 1}


class FakeNudgeQwen:
    def __init__(self):
        self.texts = []

    async def send_text(self, text):
        self.texts.append(text)


def make_frame(color: str = "white", marker=False) -> Image.Image:
    img = Image.new("RGB", (400, 300), color)
    if marker:
        ImageDraw.Draw(img).rectangle((120, 100, 180, 140), fill=(255, 0, 0))
    return img


class EngineVisionIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._old_fastpath_env = os.environ.get("LUOZI_PLANNER_FASTPATH")
        self._old_fallback_env = os.environ.get("LUOZI_FALLBACK_PLANNER")
        os.environ["LUOZI_PLANNER_FASTPATH"] = "1"
        os.environ["LUOZI_FALLBACK_PLANNER"] = "0"
        self.engine = RealtimeDeckEngine("test-key-not-real")
        self.engine._running = True
        self.engine.qwen = object()  # only checked for non-None; no network calls
        self.engine.last_frame_w = 400
        self.engine.last_frame_h = 300
        self.frames = [make_frame(), make_frame("lightgreen", marker=True)]
        self.frame_i = 0

        def frame_provider():
            i = min(self.frame_i, len(self.frames) - 1)
            return self.frames[i]

        self.grounder = FakeGrounder(
            {
                "ok": True,
                "center": [150, 120],
                "bbox": [120, 100, 180, 140],
                "confidence": 0.93,
            }
        )
        self.executor = FakeExecutor()
        self.engine.executor = self.executor
        self.engine._capture_native_frame = frame_provider
        self.pointer = FastVisualPointer(
            self.grounder,
            self.executor,
            frame_provider=frame_provider,
            confidence_threshold=0.55,
            preview=False,
            confirm_preview=False,
            verify="change",
            settle_delay=0,
        )
        self.engine._vision_pointer = self.pointer
        # Never launch real apps from unit tests; individual launcher tests
        # stub these methods explicitly.
        self.engine._find_start_menu_app_shortcut = lambda aliases: None
        # The thread body calls the captured native frame before the pointer's
        # own provider; advance to the second frame only after the click.
        original_run = self.executor.run

        def run_and_advance(name, args, abort=None):
            out = original_run(name, args, abort)
            if name in {"click", "type_text", "press_key"}:
                self.frame_i = 1
            return out

        self.executor.run = run_and_advance

        async def no_push():
            return None

        self.engine._push_fresh_frame = no_push
        self.engine.broadcast = self._capture_broadcast
        self.events = []

    async def _capture_broadcast(self, event):
        self.events.append(event)

    async def asyncTearDown(self):
        self.engine._running = False
        if self._old_fastpath_env is None:
            os.environ.pop("LUOZI_PLANNER_FASTPATH", None)
        else:
            os.environ["LUOZI_PLANNER_FASTPATH"] = self._old_fastpath_env
        if self._old_fallback_env is None:
            os.environ.pop("LUOZI_FALLBACK_PLANNER", None)
        else:
            os.environ["LUOZI_FALLBACK_PLANNER"] = self._old_fallback_env

    async def test_visual_click_hit_is_clicked_verified_and_hides_coordinates(self):
        obs = await self.engine._apply_vision_tool(
            "visual_click", {"target": "左上角的红色方块按钮", "clicks": 1}
        )
        self.assertTrue(obs["ok"])
        self.assertTrue(obs["executed"])
        self.assertTrue(obs["verified"])
        self.assertEqual([c[0] for c in self.executor.calls], ["click"])
        name, args = self.executor.calls[0]
        self.assertAlmostEqual(args["x"], 375.0, places=2)
        self.assertAlmostEqual(args["y"], 400.0, places=2)
        self.assertEqual(obs["confidence"], 0.93)
        self.assertNotIn("center", obs)
        self.assertNotIn("bbox", obs)
        self.assertNotIn("x", obs)
        self.assertNotIn("y", obs)
        self.assertEqual(len(self.engine.actions), 1)
        self.assertTrue(self.engine.actions[0]["ok"])
        self.assertEqual(self.engine.actions[0]["name"], "visual_click")
        point_events = [e for e in self.events if e.get("type") == "vision_point"]
        self.assertEqual(len(point_events), 1)
        self.assertEqual(point_events[0]["center"], [150, 120])
        self.assertAlmostEqual(self.engine._pointer_pixel[0], 150.0, places=2)

    async def test_low_confidence_never_clicks_and_reports_clarification(self):
        self.grounder.result = {
            "ok": True,
            "center": [150, 120],
            "confidence": 0.2,
        }
        obs = await self.engine._apply_vision_tool(
            "visual_click", {"target": "可能的目标", "clicks": 1}
        )
        self.assertFalse(obs["ok"])
        self.assertTrue(obs["needs_clarification"])
        self.assertFalse(any(c[0] == "click" for c in self.executor.calls))
        # preview=False in engine -> even low confidence does not move the mouse
        self.assertEqual(self.executor.calls, [])
        self.assertFalse(self.engine.actions[0]["ok"])

    async def test_clicked_without_visible_change_is_not_reported_as_verified(self):
        # Both frames identical -> change verification must be False.
        self.frames = [make_frame(), make_frame()]
        obs = await self.engine._apply_vision_tool(
            "visual_click", {"target": "不会改变画面的按钮"}
        )
        self.assertTrue(obs["ok"])  # click was dispatched
        self.assertTrue(obs["executed"])
        self.assertFalse(obs["verified"])  # but not falsely claimed as verified
        self.assertEqual([c[0] for c in self.executor.calls], ["click"])

    async def test_expect_change_false_skips_change_claim(self):
        self.frames = [make_frame(), make_frame()]
        obs = await self.engine._apply_vision_tool(
            "visual_click", {"target": "已聚焦的输入框", "expect_change": False}
        )
        self.assertTrue(obs["ok"])
        self.assertTrue(obs["executed"])
        self.assertFalse(obs["verified"])
        self.assertEqual([c[0] for c in self.executor.calls], ["click"])

    async def test_visual_move_only_moves_pointer(self):
        obs = await self.engine._apply_vision_tool(
            "visual_move", {"target": "红色方块"}
        )
        self.assertTrue(obs["ok"])
        self.assertTrue(obs["executed"])
        names = [c[0] for c in self.executor.calls]
        self.assertIn("mouse_move", names)
        self.assertNotIn("click", names)

    async def test_ask_user_is_not_a_mouse_action(self):
        obs = await self.engine._apply_vision_tool(
            "ask_user", {"question": "你要打开哪一个应用？"}
        )
        self.assertTrue(obs["ok"])
        self.assertTrue(obs["asked"])
        self.assertEqual(self.executor.calls, [])

    async def test_finish_rejected_after_unverified_click(self):
        self.frames = [make_frame(), make_frame()]
        await self.engine._apply_vision_tool(
            "visual_click", {"target": "点了但画面没变化的按钮"}
        )
        res = await self.engine._apply_tool("finish", {"summary": "已经点好了", "success": True})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "finish_rejected_unverified")
        self.assertIsNone(self.engine.finish_summary)

    async def test_finish_rejected_for_expect_change_false_click_without_other_evidence(self):
        self.frames = [make_frame(), make_frame()]
        await self.engine._apply_vision_tool(
            "visual_click", {"target": "已经是焦点的输入框", "expect_change": False}
        )
        res = await self.engine._apply_tool("finish", {"summary": "聚焦完成", "success": True})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "finish_rejected_unverified")
        self.assertIsNone(self.engine.finish_summary)

    async def test_finish_rejected_with_no_action_evidence(self):
        await self.engine._apply_tool("wait", {"seconds": 0.01})
        res = await self.engine._apply_tool("finish", {"summary": "等完了", "success": True})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "finish_rejected_no_evidence")
        self.assertIsNone(self.engine.finish_summary)

    async def test_finish_allowed_after_verified_generic_type_text(self):
        self.frames = [make_frame(), make_frame("lightgreen", marker=True)]
        res_text = await self.engine._apply_tool("type_text", {"text": "落子"})
        self.assertTrue(res_text["ok"])
        self.assertTrue(res_text.get("verified"))
        self.assertIn("已确认画面变化", res_text["detail"])
        res_finish = await self.engine._apply_tool("finish", {"summary": "已输入落子", "success": True})
        self.assertTrue(res_finish["ok"])
        self.assertEqual(self.engine.finish_summary, "已输入落子")

    async def test_duplicate_click_blocked_after_unverified_click(self):
        self.frames = [make_frame(), make_frame()]
        first = await self.engine._apply_vision_tool("visual_click", {"target": "保存按钮"})
        self.assertTrue(first["ok"])
        self.assertFalse(first["verified"])
        self.assertEqual([c[0] for c in self.executor.calls], ["click"])

        second = await self.engine._apply_vision_tool(
            "visual_click", {"target": "写着保存的按钮"}
        )
        self.assertFalse(second["ok"])
        self.assertTrue(second["needs_clarification"])
        self.assertEqual(second["reason"], "duplicate_click_blocked")
        self.assertIn("hint", second)
        # The second attempt did NOT dispatch another physical click.
        self.assertEqual([c[0] for c in self.executor.calls], ["click"])

    async def test_retry_after_unverified_click_allowed_at_different_location(self):
        self.frames = [make_frame(), make_frame()]
        await self.engine._apply_vision_tool("visual_click", {"target": "第一个按钮"})
        self.assertEqual([c[0] for c in self.executor.calls], ["click"])
        # The next grounding lands somewhere else: a retry is allowed.
        self.grounder.result = {
            "ok": True,
            "center": [350, 250],
            "bbox": [320, 220, 380, 280],
            "confidence": 0.93,
        }
        second = await self.engine._apply_vision_tool("visual_click", {"target": "另一个按钮"})
        self.assertTrue(second["ok"])
        self.assertEqual([c[0] for c in self.executor.calls], ["click", "click"])

    async def test_new_user_text_clears_duplicate_guard(self):
        self.frames = [make_frame(), make_frame()]
        await self.engine._apply_vision_tool("visual_click", {"target": "保存按钮"})
        self.assertIsNotNone(self.engine._last_unverified_click)
        # send_user_text requires running qwen; we set a tiny fake that accepts send.
        class _Q:
            async def send_text(self, text):
                return None

        self.engine.qwen = _Q()
        await self.engine.send_user_text("再点一次保存")
        self.assertIsNone(self.engine._last_unverified_click)

    async def test_planner_point_fastpath_clicks_immediately_and_verifies(self):
        # approx_point is 0..1000; (375,400) maps to frame (150,120), matching the target.
        obs = await self.engine._apply_vision_tool(
            "visual_click",
            {"target": "保存按钮", "approx_point": [375, 400], "approx_confidence": "high"},
        )
        self.assertTrue(obs["ok"])
        self.assertTrue(obs["executed"])
        self.assertTrue(obs["verified"])
        self.assertEqual(obs["reason"], "planner_point_verified")
        self.assertEqual([c[0] for c in self.executor.calls], ["click"])
        self.assertAlmostEqual(self.executor.calls[0][1]["x"], 375.0, places=2)
        self.assertAlmostEqual(self.executor.calls[0][1]["y"], 400.0, places=2)
        self.assertEqual(self.engine._fastpath_stats["used"], 1)
        self.assertEqual(self.engine._fastpath_stats["verified"], 1)
        self.assertTrue(self.engine.actions[-1]["verified"])

    async def test_planner_point_low_confidence_uses_normal_grounder(self):
        obs = await self.engine._apply_vision_tool(
            "visual_click",
            {"target": "保存按钮", "approx_point": [375, 400], "approx_confidence": "low"},
        )
        self.assertTrue(obs["ok"])
        self.assertTrue(obs["verified"])
        self.assertEqual(obs["reason"], "ok")
        self.assertEqual(self.engine._fastpath_stats["used"], 0)
        # normal path clicked at the fake grounder center (150,120 frame -> 375,400)
        self.assertAlmostEqual(self.executor.calls[0][1]["x"], 375.0, places=2)

    async def test_planner_point_unverified_uses_background_grounder_correction(self):
        # First planner-point click does not change the screen; background
        # grounder returns a different center (300,200 frame -> 750,666.7 norm);
        # the corrective click then changes the screen and verifies.
        self.frames = [make_frame(), make_frame("lightgreen", marker=True)]
        self.frame_i = 0
        self.grounder.result = {
            "ok": True, "center": [300, 200], "bbox": [280, 180, 320, 220], "confidence": 0.93,
        }
        # Use the underlying FakeExecutor.run (asyncSetUp replaced the
        # instance attribute with a run_and_advance closure that always
        # advances after the first click).
        base_run = type(self.executor).run.__get__(self.executor)
        clicks = {"n": 0}

        def run_and_change_on_second(name, args, abort=None):
            out = base_run(name, args, abort)
            if name == "click":
                clicks["n"] += 1
                if clicks["n"] >= 2:
                    self.frame_i = 1
            return out

        self.executor.run = run_and_change_on_second
        obs = await self.engine._apply_vision_tool(
            "visual_click",
            {"target": "保存按钮", "approx_point": [375, 400], "approx_confidence": "high"},
        )
        self.assertTrue(obs["ok"])
        self.assertTrue(obs["verified"])
        self.assertEqual(obs["reason"], "planner_point_corrected_by_grounder")
        self.assertEqual([c[0] for c in self.executor.calls], ["click", "click"])
        self.assertAlmostEqual(self.executor.calls[0][1]["x"], 375.0, places=2)
        self.assertAlmostEqual(self.executor.calls[1][1]["x"], 750.0, places=1)
        self.assertEqual(self.engine._fastpath_stats["corrected"], 1)
        self.assertEqual(self.engine._fastpath_stats["corrected_verified"], 1)
        self.assertIsNone(self.engine._last_unverified_click)

    async def test_planner_point_unverified_grounder_agrees_does_not_double_click(self):
        self.frames = [make_frame(), make_frame()]  # no visible change
        self.grounder.result = {
            "ok": True, "center": [150, 120], "bbox": [120, 100, 180, 140], "confidence": 0.93,
        }
        obs = await self.engine._apply_vision_tool(
            "visual_click",
            {"target": "保存按钮", "approx_point": [375, 400], "approx_confidence": "high"},
        )
        self.assertTrue(obs["ok"])
        self.assertFalse(obs["verified"])
        self.assertTrue(obs["needs_clarification"])
        self.assertEqual(obs["reason"], "planner_point_unverified_grounder_agrees")
        self.assertEqual([c[0] for c in self.executor.calls], ["click"])
        self.assertIsNotNone(self.engine._last_unverified_click)
        # A repeat at the same point is blocked by the duplicate guard without a click.
        again = await self.engine._apply_vision_tool(
            "visual_click",
            {"target": "保存按钮", "approx_point": [375, 400], "approx_confidence": "high"},
        )
        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "duplicate_click_blocked")
        self.assertEqual([c[0] for c in self.executor.calls], ["click"])

    async def test_app_launch_wrong_window_is_not_verified_and_blocks_repeat(self):
        # Repro of the WeChat→WPS bug: pixel change is real (WPS opened), but
        # foreground window is WPS Office instead of the requested app.
        self.engine._get_foreground_window_title = lambda: "WPS Office"
        self.engine._wait_expected_app_title = lambda expected: ("WPS Office", False)
        obs = await self.engine._apply_vision_tool("visual_click", {"target": "桌面上微信图标"})
        self.assertTrue(obs["ok"])
        self.assertFalse(obs["verified"])
        self.assertTrue(obs["needs_clarification"])
        self.assertEqual(obs["reason"], "app_launch_window_mismatch")
        self.assertEqual(obs["foregroundWindow"], "WPS Office")
        self.assertEqual(obs["expectedApp"], "微信")
        self.assertIn("WPS Office", obs["hint"])
        self.assertIn("微信", obs["hint"])
        self.assertEqual([c[0] for c in self.executor.calls], ["click"])
        guard = self.engine._last_unverified_click
        self.assertIsNotNone(guard)
        self.assertTrue(guard["wrong_app"])
        self.assertEqual(guard["wrong_app_title"], "WPS Office")

        res = await self.engine._apply_tool("finish", {"summary": "已打开微信", "success": True})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "finish_rejected_unverified")

        # A new user utterance (e.g. "微信。") must NOT clear a wrong-app guard.
        await self.engine._handle_event({"type": "input_audio_buffer.speech_started"})
        self.assertIsNotNone(self.engine._last_unverified_click)
        again = await self.engine._apply_vision_tool("visual_click", {"target": "桌面上微信图标"})
        self.assertFalse(again["ok"])
        self.assertEqual(again["reason"], "duplicate_click_blocked")
        self.assertIn("WPS Office", again["hint"])
        self.assertIn("微信", again["hint"])
        self.assertEqual([c[0] for c in self.executor.calls], ["click"])

    async def test_app_launch_matching_window_is_verified_and_finish_allowed(self):
        self.engine._get_foreground_window_title = lambda: "微信"
        self.engine._wait_expected_app_title = lambda expected: ("微信", True)
        obs = await self.engine._apply_vision_tool("visual_click", {"target": "桌面上微信图标"})
        self.assertTrue(obs["ok"])
        self.assertTrue(obs["verified"])
        self.assertEqual(obs["reason"], "app_launch_window_verified")
        self.assertEqual(obs["foregroundWindow"], "微信")
        self.assertEqual(obs["expectedApp"], "微信")
        self.assertTrue(obs["appWindowVerified"])
        res = await self.engine._apply_tool("finish", {"summary": "已打开微信", "success": True})
        self.assertTrue(res["ok"])

    async def test_finish_rejected_when_foreground_app_mismatch(self):
        self.engine.actions = [
            {"name": "visual_click", "ok": True, "verified": True, "evidence_relevant": True,
             "detail": "已打开微信", "ts": time.time()},
        ]
        self.engine._last_click_app_guard = {
            "app": "微信", "aliases": ["微信", "wechat"], "target": "桌面上微信图标",
            "ts": time.time(), "wrong": False,
        }
        self.engine._get_foreground_window_title = lambda: "WPS Office"
        res = await self.engine._apply_tool("finish", {"summary": "已打开微信", "success": True})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "finish_rejected_wrong_app")
        self.assertIn("WPS Office", res["message"])
        self.assertIn("微信", res["message"])

    async def test_expected_launch_app_heuristics(self):
        self.engine.transcripts.clear()
        # In-app close button of another app is not a launch intent.
        self.assertIsNone(self.engine._expected_launch_app("WPS Office 窗口右上角的关闭按钮"))
        self.assertEqual(self.engine._expected_launch_app("桌面上微信图标")["app"], "微信")
        self.engine.transcripts["u"] = {"role": "user", "text": "打开微信。", "ts": 1.0}
        self.assertEqual(self.engine._expected_launch_app("那个绿色图标")["app"], "微信")
        self.assertEqual(self.engine._expected_launch_app("微信")["app"], "微信")
        self.assertEqual(self.engine._expected_launch_app("桌面第一行第五个 DeepSeek 图标")["app"], "DeepSeek")
        self.assertIsNone(self.engine._expected_launch_app("WPS Office 窗口右上角的关闭按钮"))
        self.assertTrue(self.engine._title_matches_app("WPS Office", ("wps",)))
        self.assertFalse(self.engine._title_matches_app("WPS Office", ("微信", "wechat")))
        self.engine.transcripts["u"] = {"role": "user", "text": "打开Deep Sleep。", "ts": 2.0}
        self.assertIsNone(self.engine._expected_launch_app(
            "屏幕右上角深色弹窗底部左侧的红色按钮，文字为“停止/关闭”类提示，位于弹窗底栏最左边"
        ))
        self.assertEqual(self.engine._expected_launch_app("那个绿色图标")["app"], "DeepSeek")
        self.assertTrue(self.engine._is_overlay_control_target(
            "屏幕右上角深色弹窗底部左侧的红色按钮，文字为“停止/关闭”类提示，位于弹窗底栏最左边"
        ))
        self.assertFalse(self.engine._is_overlay_control_target("DeepSeek 窗口右上角的关闭按钮"))

    async def test_system_app_launcher_opens_wechat_without_visual_click(self):
        self.engine._find_start_menu_app_shortcut = lambda aliases: r"C:\fake\Start Menu\微信.lnk"
        launched = {"path": None}
        self.engine._launch_app_path = lambda path: launched.update(path=path) or True
        self.engine._wait_expected_app_title = lambda expected, timeout=None: ("微信", True)
        self.engine._get_foreground_window_title = lambda: "微信"
        obs = await self.engine._apply_vision_tool("visual_click", {"target": "桌面上微信图标"})
        self.assertTrue(obs["ok"])
        self.assertTrue(obs["verified"])
        self.assertEqual(obs["reason"], "app_launched_via_system")
        self.assertEqual(obs["foregroundWindow"], "微信")
        self.assertEqual(obs["expectedApp"], "微信")
        self.assertTrue(obs["appWindowVerified"])
        self.assertIn("系统启动器", obs["hint"])
        self.assertEqual(launched["path"], r"C:\fake\Start Menu\微信.lnk")
        # No physical click / grounding was needed for a known installed app.
        self.assertEqual(self.executor.calls, [])
        self.assertEqual(self.engine._fastpath_stats["used"], 0)
        res = await self.engine._apply_tool("finish", {"summary": "已打开微信", "success": True})
        self.assertTrue(res["ok"])

    async def test_finish_rejected_for_keyboard_launch_when_wrong_app_foreground(self):
        self.engine.transcripts["u"] = {"role": "user", "text": "打开微信。", "ts": time.time()}
        self.engine.actions = [
            {"name": "press_key", "ok": True, "verified": True, "evidence_relevant": True,
             "detail": "按键 win", "ts": time.time()},
            {"name": "type_text", "ok": True, "verified": True, "evidence_relevant": True,
             "detail": "输入 微信", "ts": time.time()},
            {"name": "press_key", "ok": True, "verified": True, "evidence_relevant": True,
             "detail": "按键 enter", "ts": time.time()},
        ]
        self.engine._get_foreground_window_title = lambda: "WPS Office"
        res = await self.engine._apply_tool("finish", {"summary": "微信已打开", "success": True})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "finish_rejected_wrong_app")
        self.assertIn("WPS Office", res["message"])
        self.assertIn("微信", res["message"])

    async def test_text_only_promise_runs_forced_fallback_action(self):
        q = FakeNudgeQwen()
        self.engine.qwen = q
        os.environ["LUOZI_FALLBACK_PLANNER"] = "1"
        now = time.time()
        self.engine.transcripts["u"] = {"role": "user", "text": "帮我下载Git仓库。", "final": True, "ts": now}
        self.engine.transcripts["a"] = {
            "role": "assistant", "text": "好的，开始。我现在就去打开浏览器去 GitHub 仓库页面。",
            "final": True, "ts": now,
        }
        self.engine._turn_started_at = now - 0.1
        self.engine._response_tool_calls = 0
        self.engine._fallback_steps = 0
        self.engine._fallback_stats = {"used": 0, "ok": 0, "failed": 0, "last": None}
        plan_calls = []

        def fake_plan(user_text, context, jpeg):
            plan_calls.append((user_text, context, jpeg))
            return {"name": "press_key", "args": {"key": "win"}, "latency_ms": 12, "model": "fake-omni"}

        self.engine._run_fallback_planner_sync = fake_plan
        self.engine._fallback_frame_jpeg = lambda: b"fake-jpeg"
        await self.engine._handle_event({"type": "response.done", "response": {"id": "r1", "usage": {}}})
        self.assertEqual(len(plan_calls), 1)
        self.assertEqual(plan_calls[0][0], "帮我下载Git仓库。")
        self.assertEqual(plan_calls[0][2], b"fake-jpeg")
        # The fallback tool call was actually executed, not just promised.
        self.assertTrue(any(c[0] == "press_key" and c[1].get("key") == "win" for c in self.executor.calls))
        self.assertEqual(self.engine._fallback_stats["used"], 1)
        self.assertEqual(self.engine._fallback_stats["ok"], 1)
        self.assertEqual(self.engine._fallback_stats["last"]["name"], "press_key")
        # Realtime model is told the real execution result.
        self.assertEqual(len(q.texts), 1)
        self.assertIn("系统已执行强制动作", q.texts[0])
        self.assertIn("press_key", q.texts[0])

    async def test_location_hint_triggers_fallback_action(self):
        q = FakeNudgeQwen()
        self.engine.qwen = q
        os.environ["LUOZI_FALLBACK_PLANNER"] = "1"
        now = time.time()
        self.engine.transcripts["u"] = {
            "role": "user", "text": "deep six 在桌面第一行第五个。", "final": True, "ts": now,
        }
        self.engine.transcripts["a"] = {
            "role": "assistant",
            "text": "明白了，DeepSeek 在桌面第一行第五个。\n\n我这就去点那个图标打开它。",
            "final": True, "ts": now,
        }
        self.engine._turn_started_at = now - 0.1
        self.engine._response_tool_calls = 0
        self.engine._fallback_steps = 0
        called = []
        self.engine._run_fallback_planner_sync = lambda u, c, j: (
            called.append((u, c)) or {"name": "press_key", "args": {"key": "enter"}, "latency_ms": 9}
        )
        self.engine._fallback_frame_jpeg = lambda: b"jpeg"
        await self.engine._handle_event({"type": "response.done", "response": {"id": "r5", "usage": {}}})
        self.assertEqual(len(called), 1)
        self.assertIn("deep six", called[0][0])
        self.assertTrue(any(c[0] == "press_key" and c[1].get("key") == "enter" for c in self.executor.calls))
        self.assertEqual(len(q.texts), 1)

    async def test_fallback_not_used_for_chat_or_question(self):
        q = FakeNudgeQwen()
        self.engine.qwen = q
        os.environ["LUOZI_FALLBACK_PLANNER"] = "1"
        now = time.time()
        cases = [
            ("谢谢。", "不客气，有问题再叫我。"),
            ("帮我打开微信。", "你想打开微信还是企业微信？"),
            ("你好。", "你好，我能帮你操作电脑。"),
            ("你好。", "好的。"),
            ("先不要动手，只告诉我你打算怎么打开DeepSeek。", "好的，我这就去点桌面第一行第五个图标。"),
        ]
        called = []
        self.engine._run_fallback_planner_sync = lambda u, c, j: called.append((u, c)) or None
        self.engine._fallback_frame_jpeg = lambda: b"jpeg"
        for i, (u, a) in enumerate(cases):
            self.engine.transcripts.clear()
            self.engine.transcripts["u"] = {"role": "user", "text": u, "final": True, "ts": now + i}
            self.engine.transcripts["a"] = {"role": "assistant", "text": a, "final": True, "ts": now + i}
            self.engine._turn_started_at = now + i - 0.1
            self.engine._response_tool_calls = 0
            self.engine._fallback_steps = 0
            await self.engine._handle_event({"type": "response.done", "response": {"id": f"rq{i}", "usage": {}}})
        self.assertEqual(called, [])
        self.assertEqual(q.texts, [])

    async def test_fallback_skipped_when_response_called_tools_or_steps_exhausted(self):
        q = FakeNudgeQwen()
        self.engine.qwen = q
        os.environ["LUOZI_FALLBACK_PLANNER"] = "1"
        now = time.time()
        self.engine.transcripts["u"] = {"role": "user", "text": "帮我打开微信。", "final": True, "ts": now}
        self.engine.transcripts["a"] = {
            "role": "assistant", "text": "好的，我现在就去打开微信。", "final": True, "ts": now,
        }
        self.engine._turn_started_at = now - 0.1
        self.engine._run_fallback_planner_sync = lambda u, c, j: None
        self.engine._fallback_frame_jpeg = lambda: b"jpeg"
        self.engine._response_tool_calls = 1
        self.engine._fallback_steps = 0
        await self.engine._handle_event({"type": "response.done", "response": {"id": "r3", "usage": {}}})
        self.assertEqual(self.engine._fallback_stats["used"], 0)
        self.engine._response_tool_calls = 0
        self.engine._fallback_steps = 4
        await self.engine._handle_event({"type": "response.done", "response": {"id": "r4", "usage": {}}})
        self.assertEqual(self.engine._fallback_stats["used"], 0)
        self.assertEqual(q.texts, [])

    async def test_bare_ack_after_action_command_triggers_fallback(self):
        q = FakeNudgeQwen()
        self.engine.qwen = q
        os.environ["LUOZI_FALLBACK_PLANNER"] = "1"
        now = time.time()
        self.engine.transcripts["u"] = {"role": "user", "text": "帮我打开微信。", "final": True, "ts": now}
        self.engine.transcripts["a"] = {"role": "assistant", "text": "好的。", "final": True, "ts": now}
        self.engine._turn_started_at = now - 0.1
        self.engine._response_tool_calls = 0
        self.engine._fallback_steps = 0
        called = []
        self.engine._run_fallback_planner_sync = lambda u, c, j: (
            called.append(u) or {"name": "press_key", "args": {"key": "win"}, "latency_ms": 5}
        )
        self.engine._fallback_frame_jpeg = lambda: b"jpeg"
        await self.engine._handle_event({"type": "response.done", "response": {"id": "r6", "usage": {}}})
        self.assertEqual(len(called), 1)
        self.assertTrue(any(c[0] == "press_key" for c in self.executor.calls))

    async def test_fallback_refuses_planner_targeting_luozi_overlay(self):
        q = FakeNudgeQwen()
        self.engine.qwen = q
        os.environ["LUOZI_FALLBACK_PLANNER"] = "1"
        now = time.time()
        self.engine.transcripts["u"] = {"role": "user", "text": "打开Deep Sleep。", "final": True, "ts": now}
        self.engine.transcripts["a"] = {
            "role": "assistant", "text": "DeepSeek 已经打开了。", "final": True, "ts": now,
        }
        self.engine._turn_started_at = now - 0.1
        self.engine._response_tool_calls = 0
        self.engine._fallback_steps = 0
        self.engine._fallback_stats = {"used": 0, "ok": 0, "failed": 0, "last": None}
        self.engine._fallback_frame_jpeg = lambda: b"jpeg"
        self.engine._run_fallback_planner_sync = lambda u, c, j: {
            "name": "visual_click",
            "args": {"target": "屏幕右上角深色弹窗底部左侧的红色按钮，文字为“停止/关闭”类提示"},
            "latency_ms": 10,
        }
        await self.engine._handle_event({"type": "response.done", "response": {"id": "ro", "usage": {}}})
        self.assertEqual(self.engine._fallback_stats["failed"], 1)
        self.assertIn("悬浮窗", self.engine.last_error)
        self.assertEqual(self.executor.calls, [])
        self.assertEqual(q.texts, [])


if __name__ == "__main__":
    unittest.main()

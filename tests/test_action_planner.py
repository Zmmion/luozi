"""Tests for the v2.3 forced-tool fallback planner (no real network)."""
from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import action_planner


TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "visual_click",
            "description": "click a target",
            "parameters": {
                "type": "object",
                "properties": {"target": {"type": "string"}},
                "required": ["target"],
            },
        },
    }
]


class FakeTransport:
    def __init__(self, response=None, exc=None):
        self.calls = []
        self.response = response
        self.exc = exc

    def __call__(self, url, headers, payload, timeout):
        self.calls.append({"url": url, "headers": headers, "payload": payload, "timeout": timeout})
        if self.exc is not None:
            raise self.exc
        return self.response


class ActionPlannerTests(unittest.TestCase):
    def _response(self, calls):
        return {"choices": [{"message": {"role": "assistant", "content": "", "tool_calls": calls}}]}

    def test_forced_tool_call_payload_and_parse(self):
        t = FakeTransport(self._response([{
            "id": "call_x",
            "type": "function",
            "function": {
                "name": "visual_click",
                "arguments": json.dumps({"target": "桌面第一行第五个 DeepSeek 图标"}, ensure_ascii=False),
            },
        }]))
        image = b"\xff\xd8fake-jpeg"
        plan = action_planner.plan_action(
            "deep six 在桌面第一行第五个。",
            "用户：打开DeepSeek。\n助手：DeepSeek 已经打开了。",
            image,
            TOOLS,
            "test-key",
            transport=t,
        )
        self.assertIsNotNone(plan)
        self.assertEqual(plan["name"], "visual_click")
        self.assertEqual(plan["args"]["target"], "桌面第一行第五个 DeepSeek 图标")
        self.assertEqual(plan["model"], "qwen3.8-omni-flash")
        self.assertIsInstance(plan["latency_ms"], int)
        call = t.calls[0]
        self.assertTrue(call["url"].endswith("/chat/completions"))
        self.assertEqual(call["headers"]["Authorization"], "Bearer test-key")
        payload = call["payload"]
        self.assertEqual(payload["tool_choice"], "required")
        self.assertFalse(payload["enable_thinking"])
        self.assertEqual(payload["tools"], TOOLS)
        self.assertEqual(payload["model"], "qwen3.8-omni-flash")
        # Context + latest user text in the prompt, image as data URL.
        user_content = payload["messages"][1]["content"]
        self.assertIn("当前最新用户话语：deep six 在桌面第一行第五个。", user_content[0]["text"])
        self.assertIn("最近对话与动作", user_content[0]["text"])
        self.assertTrue(user_content[1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        decoded = base64.b64decode(user_content[1]["image_url"]["url"].split(",", 1)[1])
        self.assertEqual(decoded, image)

    def test_text_only_without_image_is_supported(self):
        t = FakeTransport(self._response([{
            "function": {"name": "press_key", "arguments": "{\"key\":\"win\"}"},
        }]))
        plan = action_planner.plan_action("开始。", "", None, TOOLS, "k", transport=t)
        self.assertEqual(plan["name"], "press_key")
        self.assertEqual(plan["args"], {"key": "win"})
        content = t.calls[0]["payload"]["messages"][1]["content"]
        self.assertEqual(len(content), 1)

    def test_realtime_flat_tools_are_normalized_for_chat_completions(self):
        flat = [{
            "type": "function",
            "name": "visual_click",
            "description": "click a target",
            "parameters": {
                "type": "object",
                "properties": {"target": {"type": "string"}},
                "required": ["target"],
            },
        }, {
            "type": "function",
            "name": "press_key",
            "description": "press",
            "parameters": {"type": "object", "properties": {"key": {"type": "string"}}},
        }]
        nested = action_planner.normalize_tools(flat)
        self.assertEqual(len(nested), 2)
        for t in nested:
            self.assertEqual(t["type"], "function")
            self.assertIsInstance(t["function"], dict)
            self.assertIn("name", t["function"])
            self.assertIn("parameters", t["function"])
        self.assertEqual(nested[0]["function"]["name"], "visual_click")
        self.assertEqual(nested[1]["function"]["name"], "press_key")
        t = FakeTransport(self._response([{"function": {"name": "press_key", "arguments": "{\"key\":\"win\"}"}}]))
        plan = action_planner.plan_action("开始。", "", None, flat, "k", transport=t)
        self.assertEqual(plan["name"], "press_key")
        sent_tools = t.calls[0]["payload"]["tools"]
        self.assertEqual(sent_tools, nested)
        # Already-nested schemas remain unchanged (not double wrapped).
        self.assertEqual(action_planner.normalize_tools(TOOLS), TOOLS)

    def test_malformed_arguments_become_empty_dict(self):
        t = FakeTransport(self._response([{"function": {"name": "press_key", "arguments": "{bad json"}}]))
        plan = action_planner.plan_action("开始。", "", None, TOOLS, "k", transport=t)
        self.assertEqual(plan["name"], "press_key")
        self.assertEqual(plan["args"], {})

    def test_no_tool_call_returns_none(self):
        t = FakeTransport({"choices": [{"message": {"role": "assistant", "content": "好的，我这就去。"}}]})
        self.assertIsNone(action_planner.plan_action("帮我下载。", "", None, TOOLS, "k", transport=t))

    def test_missing_key_or_tools_skips_request(self):
        t = FakeTransport({})
        self.assertIsNone(action_planner.plan_action("帮我打开微信。", "", None, TOOLS, "", transport=t))
        self.assertIsNone(action_planner.plan_action("帮我打开微信。", "", None, [], "k", transport=t))
        self.assertEqual(t.calls, [])

    def test_transport_error_wrapped(self):
        t = FakeTransport(exc=TimeoutError("boom"))
        with self.assertRaises(RuntimeError):
            action_planner.plan_action("开始。", "", None, TOOLS, "k", transport=t)

    def test_env_model_and_base_override(self):
        t = FakeTransport(self._response([{"function": {"name": "press_key", "arguments": "{}"}}]))
        old_model = action_planner.os.environ.get("LUOZI_FALLBACK_PLANNER_MODEL")
        old_base = action_planner.os.environ.get("LUOZI_FALLBACK_PLANNER_BASE")
        try:
            action_planner.os.environ["LUOZI_FALLBACK_PLANNER_MODEL"] = "custom-model"
            action_planner.os.environ["LUOZI_FALLBACK_PLANNER_BASE"] = "https://example.test/v1/"
            action_planner.plan_action("开始。", "", None, TOOLS, "k", transport=t)
        finally:
            if old_model is None:
                action_planner.os.environ.pop("LUOZI_FALLBACK_PLANNER_MODEL", None)
            else:
                action_planner.os.environ["LUOZI_FALLBACK_PLANNER_MODEL"] = old_model
            if old_base is None:
                action_planner.os.environ.pop("LUOZI_FALLBACK_PLANNER_BASE", None)
            else:
                action_planner.os.environ["LUOZI_FALLBACK_PLANNER_BASE"] = old_base
        self.assertEqual(t.calls[0]["url"], "https://example.test/v1/chat/completions")
        self.assertEqual(t.calls[0]["payload"]["model"], "custom-model")


if __name__ == "__main__":
    unittest.main()

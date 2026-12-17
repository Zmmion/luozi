"""v0.6 integration tests: chat endpoints, structured endpoints, engine routing.

All tests are offline: the real text model is replaced by fake generators and
system/UIA/clipboard/executor calls are mocked. No API key is used.
"""

from __future__ import annotations

import asyncio
import json
import os
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("LUOZI_CHAT_HISTORY", "0")

try:
    from fastapi.testclient import TestClient
except Exception:  # pragma: no cover - httpx is only needed for these tests
    TestClient = None  # type: ignore[assignment,misc]


class _FakeClient:
    def __init__(self) -> None:
        self.events: list[dict] = []

    async def send_text(self, data: str) -> None:
        self.events.append(json.loads(data))


@unittest.skipIf(TestClient is None, "fastapi TestClient/httpx not installed")
class ChatEndpointTests(unittest.TestCase):
    def _make(self, key: str = "sk-test-v06-only"):
        import server

        with patch("server.load_api_key", return_value=key):
            app = server.create_app(chat_history_path="")
        return app, TestClient(app)

    def test_get_chat_state_empty_independent_of_voice(self):
        app, client = self._make()
        try:
            r = client.get("/api/chat")
            self.assertEqual(r.status_code, 200)
            data = r.json()
            self.assertEqual(data["messages"], [])
            self.assertEqual(data["model"], "qwen3.8-omni-flash")
            self.assertFalse(data["busy"])
            self.assertTrue(data["has_key"])
            self.assertGreaterEqual(data["max_tokens"], 4096)
        finally:
            client.close()

    def test_chat_stream_ndjson_deltas_and_done(self):
        app, client = self._make()
        try:
            chat = app.state.chat

            def fake_iter(text: str):
                yield "这是第一段。"
                yield "这是第二段，"
                yield "完整长文本回答。"
                chat.history.extend(
                    [
                        {"role": "user", "content": text},
                        {"role": "assistant", "content": "这是第一段。这是第二段，完整长文本回答。"},
                    ]
                )

            with patch.object(chat, "iter_reply", side_effect=fake_iter):
                with client.stream("POST", "/api/chat", json={"text": "写一段长文"}) as r:
                    self.assertEqual(r.status_code, 200)
                    self.assertIn("application/x-ndjson", r.headers["content-type"])
                    events = [json.loads(line) for line in r.iter_lines() if line.strip()]
            self.assertEqual(events[0]["type"], "start")
            deltas = [e["text"] for e in events if e["type"] == "delta"]
            self.assertEqual("".join(deltas), "这是第一段。这是第二段，完整长文本回答。")
            done = [e for e in events if e["type"] == "done"][-1]
            self.assertEqual(done["message"]["role"], "assistant")
            self.assertEqual(done["message"]["content"], "这是第一段。这是第二段，完整长文本回答。")
            self.assertEqual(done["history_len"], 2)
            state = client.get("/api/chat").json()
            self.assertEqual(len(state["messages"]), 2)
            self.assertFalse(state["busy"])
        finally:
            client.close()

    def test_chat_missing_key_returns_503(self):
        app, client = self._make(key="")
        try:
            r = client.post("/api/chat", json={"text": "你好"})
            self.assertEqual(r.status_code, 503)
            self.assertIn("DASHSCOPE_API_KEY", r.json()["error"])
            self.assertFalse(client.get("/api/chat").json()["has_key"])
        finally:
            client.close()

    def test_chat_validation_empty_and_too_long(self):
        app, client = self._make()
        try:
            self.assertEqual(client.post("/api/chat", json={"text": "   "}).status_code, 400)
            self.assertEqual(client.post("/api/chat", json={"text": "x" * 60001}).status_code, 413)
        finally:
            client.close()

    def test_chat_stream_error_emits_error_and_releases_lock(self):
        from chat_brain import ChatTransportError

        app, client = self._make()
        try:
            chat = app.state.chat

            def broken_iter(text: str):
                yield "部分内容"
                raise ChatTransportError("network down")

            with patch.object(chat, "iter_reply", side_effect=broken_iter):
                with client.stream("POST", "/api/chat", json={"text": "你好"}) as r:
                    events = [json.loads(line) for line in r.iter_lines() if line.strip()]
            types = [e["type"] for e in events]
            self.assertIn("delta", types)
            self.assertIn("error", types)
            self.assertNotIn("done", types)
            err = [e for e in events if e["type"] == "error"][-1]
            self.assertIn("无法连接", err["message"])
            self.assertNotIn("sk-test", err["message"])
            # The failed turn did not commit history and the turn lock is free.
            self.assertEqual(chat.get_history(), [])
            with patch.object(chat, "iter_reply", return_value=iter(["恢复了"])):
                with client.stream("POST", "/api/chat", json={"text": "再试一次"}) as r2:
                    events2 = [json.loads(line) for line in r2.iter_lines() if line.strip()]
            self.assertIn("done", [e["type"] for e in events2])
        finally:
            client.close()

    def test_chat_reset_endpoint(self):
        app, client = self._make()
        try:
            chat = app.state.chat
            chat.history.extend([{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}])
            r = client.post("/api/chat/reset")
            self.assertEqual(r.status_code, 200)
            self.assertEqual(r.json(), {"ok": True, "messages": []})
            self.assertEqual(chat.get_history(), [])
            self.assertEqual(client.get("/api/chat").json()["messages"], [])
        finally:
            client.close()

    def test_chat_insert_calls_engine_with_default_delay(self):
        app, client = self._make()
        try:
            engine = app.state.engine
            with patch.object(engine, "insert_text_to_active", new=AsyncMock(return_value={"ok": True})) as m:
                r = client.post("/api/chat/insert", json={"text": "一段长文本"})
            self.assertEqual(r.status_code, 200)
            self.assertTrue(r.json()["ok"])
            self.assertEqual(r.json()["chars"], 5)
            m.assert_awaited_once()
            args, kwargs = m.call_args
            self.assertEqual(args[0], "一段长文本")
            self.assertAlmostEqual(kwargs["delay"], 2.5)
        finally:
            client.close()

    def test_chat_insert_rejects_empty(self):
        app, client = self._make()
        try:
            r = client.post("/api/chat/insert", json={"text": "  "})
            self.assertEqual(r.status_code, 400)
            self.assertFalse(r.json()["ok"])
        finally:
            client.close()


@unittest.skipIf(TestClient is None, "fastapi TestClient/httpx not installed")
class SystemEndpointTests(unittest.TestCase):
    def _make(self):
        import server

        with patch("server.load_api_key", return_value="sk-test-v06-only"):
            app = server.create_app(chat_history_path="")
        return app, TestClient(app)

    def test_clipboard_get_and_post_dispatch(self):
        app, client = self._make()
        try:
            with patch("system_tools.dispatch", return_value={"ok": True, "text": "剪贴板内容"}) as d:
                r = client.get("/api/system/clipboard")
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["text"], "剪贴板内容")
                self.assertEqual(d.call_args.args[0], "read_clipboard")
            with patch("system_tools.dispatch", return_value={"ok": True, "length": 3}) as d:
                r = client.post("/api/system/clipboard", json={"text": "abc"})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(d.call_args.args, ("write_clipboard", {"text": "abc"}))
        finally:
            client.close()

    def test_windows_focus_read_window_open_url(self):
        app, client = self._make()
        try:
            windows = [{"hwnd": 1, "title": "记事本", "pid": 2, "is_foreground": True}]
            with patch("system_tools.dispatch", return_value={"ok": True, "windows": windows}) as d:
                r = client.get("/api/system/windows")
                self.assertEqual(r.status_code, 200)
                self.assertEqual(r.json()["windows"], windows)
                self.assertEqual(d.call_args.args, ("get_windows", {"include_own": True}))
            with patch("system_tools.dispatch", return_value={"ok": True, "window": {"title": "记事本"}}) as d:
                r = client.post("/api/system/focus", json={"target": "记事本"})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(d.call_args.args, ("focus_window", {"target": "记事本"}))
            with patch("system_tools.dispatch", return_value={"ok": True, "title": "记事本", "text": "正文", "source": "uia"}) as d:
                r = client.post("/api/system/read-window", json={"target": "记事本", "max_chars": 500})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(d.call_args.args, ("read_window", {"target": "记事本", "max_chars": 500}))
            with patch("system_tools.dispatch", return_value={"ok": True, "url": "https://example.com"}) as d:
                r = client.post("/api/system/open-url", json={"url": "https://example.com"})
                self.assertEqual(r.status_code, 200)
                self.assertEqual(d.call_args.args, ("open_url", {"url": "https://example.com"}))
        finally:
            client.close()

    def test_dispatch_failure_returns_400(self):
        app, client = self._make()
        try:
            with patch("system_tools.dispatch", return_value={"ok": False, "error": "窗口不存在"}):
                r = client.post("/api/system/focus", json={"target": "不存在"})
            self.assertEqual(r.status_code, 400)
            self.assertEqual(r.json()["error"], "窗口不存在")
        finally:
            client.close()


class EngineStructuredTests(unittest.IsolatedAsyncioTestCase):
    def _engine(self):
        from engine import RealtimeDeckEngine

        return RealtimeDeckEngine("sk-test-v06-only")

    async def test_structured_command_runs_without_realtime_session(self):
        engine = self._engine()
        client = _FakeClient()
        engine.clients.add(client)
        routed = {"name": "read_clipboard", "args": {}, "result": {"ok": True, "text": "你好，世界"}}
        with patch("system_tools.try_structured_command", return_value=routed):
            handled = await engine._try_structured_text("读一下剪贴板")
        self.assertTrue(handled)
        self.assertFalse(engine._running)
        transcript_events = [e for e in client.events if e.get("type") == "transcript"]
        self.assertEqual([e["role"] for e in transcript_events], ["user", "assistant"])
        self.assertIn("你好，世界", transcript_events[-1]["text"])
        self.assertTrue(any(e.get("type") == "action" and e.get("action", {}).get("source") == "structured" for e in client.events))

    async def test_send_user_text_uses_structured_before_missing_session_error(self):
        engine = self._engine()
        client = _FakeClient()
        engine.clients.add(client)
        routed = {"name": "get_windows", "args": {}, "result": {"ok": True, "windows": [{"title": "记事本", "is_foreground": True}]}}
        with patch("system_tools.try_structured_command", return_value=routed):
            await engine.send_user_text("列出当前窗口")
        self.assertFalse(any(e.get("type") == "error" for e in client.events))
        self.assertTrue(any("记事本" in str(e.get("text", "")) for e in client.events))

    async def test_non_structured_text_still_requires_realtime_session(self):
        engine = self._engine()
        client = _FakeClient()
        engine.clients.add(client)
        with patch("system_tools.try_structured_command", return_value=None):
            await engine.send_user_text("帮我写一篇年终总结")
        errs = [e for e in client.events if e.get("type") == "error"]
        self.assertEqual(len(errs), 1)
        self.assertIn("开始实时监听", errs[0]["message"])

    async def test_insert_text_to_active_uses_executor_and_records_action(self):
        engine = self._engine()
        client = _FakeClient()
        engine.clients.add(client)
        with patch.object(engine.executor, "run", return_value={"ok": True}) as run:
            result = await engine.insert_text_to_active("一段很长的文本" * 20, delay=0)
        self.assertTrue(result["ok"])
        self.assertEqual(result["chars"], len("一段很长的文本" * 20))
        run.assert_called_once()
        self.assertEqual(run.call_args.args[0], "type_text")
        self.assertTrue(any(e.get("type") == "action" and e.get("action", {}).get("source") == "chat_insert" for e in client.events))

    async def test_insert_text_rejects_empty_and_failure(self):
        engine = self._engine()
        self.assertFalse((await engine.insert_text_to_active("  "))["ok"])
        with patch.object(engine.executor, "run", return_value={"ok": False, "error": "paste failed"}):
            result = await engine.insert_text_to_active("abc", delay=0)
        self.assertFalse(result["ok"])
        self.assertIn("paste failed", result["error"])

    async def test_structured_result_text_shapes(self):
        from engine import RealtimeDeckEngine

        text = await asyncio.to_thread(RealtimeDeckEngine._structured_result_text, "get_windows", {"ok": True, "windows": [{"title": "A"}, {"title": "B", "is_foreground": True}]})
        self.assertIn("A", text)
        self.assertIn("（前台）", text)
        self.assertIn("空", RealtimeDeckEngine._structured_result_text("read_clipboard", {"ok": True, "text": ""}))
        self.assertIn("3 字", RealtimeDeckEngine._structured_result_text("write_clipboard", {"ok": True, "length": 3}))
        self.assertIn("未完成", RealtimeDeckEngine._structured_result_text("focus_window", {"ok": False, "error": "没有找到窗口"}))


if __name__ == "__main__":
    unittest.main()

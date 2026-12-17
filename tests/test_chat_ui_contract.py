"""Static contract tests for the v0.6 long-form chat panel UI.

Scope (front-end only, no server/network/Node required):

* index.html keeps every pre-v0.6 element id and wires ``/static/chat.js`` after
  ``/static/app.js``;
* chat.js is native, dependency-free, writes user/model text via ``textContent``
  only, and implements the documented ``/api/chat`` NDJSON history / streaming /
  reset / copy / insert flows;
* style.css keeps long answers readable (pre-wrap, scrollable message area,
  no line clamp) and responsive;
* when Node is available (``LUOZI_NODE`` env var or ``node`` on PATH) the chat
  script is additionally syntax-checked with ``node --check``.

Real streaming/error/stop behaviour is exercised end-to-end against a mock
backend in the task's manual verification, not here (no browser dependency).
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import unittest
from collections import Counter
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"
INDEX = STATIC / "index.html"
CHAT_JS = STATIC / "chat.js"
STYLE = STATIC / "style.css"
APP_JS = STATIC / "app.js"

# Every id that existed in index.html before the chat panel was added.
ORIGINAL_IDS = [
    "statusPill", "statusText", "goalText", "startBtn", "startBtnLabel", "muteBtn",
    "stopBtn", "micBadge", "waveBars", "activityDot", "voiceStateText", "livePhrase",
    "transcriptCount", "transcriptList", "textForm", "textInput", "sendBtn",
    "planRevBadge", "planEmpty", "planContent", "planGoalText", "planNote", "planSteps",
    "predictionCard", "confidenceWrap", "confidenceValue", "confidenceBar",
    "predictionAction", "predictionTarget", "predictionReason", "frameBadge",
    "screenFrame", "screenImg", "screenPlaceholder", "liveRibbon", "frameMeta",
    "frameSentMeta", "latencyValue", "tokensValue", "audioSecValue", "framesValue",
    "privacyState", "eventLog", "toast",
]

CHAT_IDS = [
    "chatPanel", "chatTitle", "chatModel", "chatStatus", "chatStatusText",
    "chatMessages", "chatThread", "chatEmpty", "chatScrollBtn",
    "chatNotice", "chatNoticeIcon", "chatNoticeText", "chatNoticeRetry", "chatNoticeClose",
    "chatForm", "chatInput", "chatCount", "chatSendBtn", "chatResetBtn", "chatStopBtn",
    "chatJumpBtn",
]

PLACEHOLDER = "写长文、问问题、总结资料… Ctrl+Enter 发送"

VOID_ELEMENTS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta",
    "param", "source", "track", "wbr",
}


def _read_utf8(path: Path) -> str:
    raw = path.read_bytes()
    if raw.startswith(b"\xef\xbb\xbf"):
        raise AssertionError(f"{path.name} must be UTF-8 without BOM")
    return raw.decode("utf-8")


def _ids(html: str) -> list[str]:
    return re.findall(r'\bid="([^"]+)"', html)


class _BalanceParser(HTMLParser):
    """Small tag-balance checker for the hand-written index.html."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.stack: list[tuple[str, tuple[int, int]]] = []
        self.errors: list[str] = []

    def handle_starttag(self, tag, attrs):  # noqa: D401 - HTMLParser API
        if tag not in VOID_ELEMENTS:
            self.stack.append((tag, self.getpos()))

    def handle_startendtag(self, tag, attrs):
        return

    def handle_endtag(self, tag):
        if tag in VOID_ELEMENTS:
            return
        if not self.stack:
            self.errors.append(f"unexpected </{tag}> at {self.getpos()}")
            return
        if self.stack[-1][0] != tag:
            self.errors.append(
                f"</{tag}> at {self.getpos()} does not match open <{self.stack[-1][0]}> at {self.stack[-1][1]}"
            )
            for i in range(len(self.stack) - 1, -1, -1):
                if self.stack[i][0] == tag:
                    del self.stack[i:]
                    return
            return
        self.stack.pop()


class ChatUiContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        for path in (INDEX, APP_JS, CHAT_JS, STYLE):
            if not path.is_file():
                raise AssertionError(f"missing static file: {path}")
        cls.index = _read_utf8(INDEX)
        cls.chat_js = _read_utf8(CHAT_JS)
        cls.style = _read_utf8(STYLE)
        cls.app_js = _read_utf8(APP_JS)
        cls.ids = _ids(cls.index)

    # ------------------------------------------------------------ files / html
    def test_static_files_are_clean_utf8(self):
        for path, text in ((INDEX, self.index), (CHAT_JS, self.chat_js), (STYLE, self.style)):
            with self.subTest(file=path.name):
                self.assertNotIn("\ufffd", text, f"{path.name} contains U+FFFD replacement characters")
                self.assertTrue(text.strip(), f"{path.name} must not be empty")

    def test_all_original_dom_ids_still_present_and_ids_are_unique(self):
        self.assertEqual([k for k, v in Counter(self.ids).items() if v > 1], [], "duplicate element ids in index.html")
        missing = [i for i in ORIGINAL_IDS if i not in self.ids]
        self.assertEqual(missing, [], f"pre-existing element ids were removed: {missing}")

    def test_app_js_is_untouched_and_still_drives_realtime_websocket(self):
        # chat.js must be additive: the realtime controller remains the existing app.js.
        self.assertIn("new WebSocket(", self.app_js)
        self.assertIn("handleMessage", self.app_js)
        self.assertNotIn("chatPanel", self.app_js, "app.js should not need changes for the chat panel")
        self.assertNotIn("chatSendBtn", self.app_js)
        self.assertLess(self.index.index('src="/static/app.js"'), self.index.index('src="/static/chat.js"'))

    def test_chat_dom_contract(self):
        for cid in CHAT_IDS:
            with self.subTest(id=cid):
                self.assertEqual(self.ids.count(cid), 1, f"missing or duplicated #{cid}")
        self.assertIn('id="chatTitle">长文本对话</span>', self.index)
        self.assertIn('id="chatInput"', self.index)
        self.assertIn(f'placeholder="{PLACEHOLDER}"', self.index)
        textarea = re.search(r"<textarea\b[^>]*\bid=\"chatInput\"[^>]*>", self.index, re.S)
        self.assertIsNotNone(textarea, "chatInput must be a textarea")
        self.assertIn('type="button"', self.index)  # reset/stop/scroll are non-submit buttons
        self.assertIn('id="chatForm"', self.index)
        self.assertIn('id="chatSendBtn"', self.index)
        self.assertIn('id="chatResetBtn"', self.index)
        self.assertIn('id="chatCount"', self.index)
        self.assertIn('id="chatStopBtn"', self.index)
        # Panel is placed as a full-width section after the realtime deckGrid, before the event footer.
        main_close = self.index.index("</main>")
        footer = self.index.index('<footer class="bottomBar">')
        self.assertIn('id="chatPanel"', self.index)
        self.assertLess(main_close, self.index.index('id="chatPanel"'))
        self.assertLess(self.index.index('id="chatPanel"'), footer)
        # Page-scoped class that switches the app to vertical scrolling with the chat panel present.
        self.assertRegex(self.index, r'<body\b[^>]*\bclass="[^"]*\bchat-enabled\b')
        # Quick jump entry point lives in the top bar (before the realtime status pill).
        top_meta = self.index.index('<div class="topMeta">')
        status_pill = self.index.index('id="statusPill"')
        jump = self.index.index('id="chatJumpBtn"')
        self.assertLess(top_meta, jump)
        self.assertLess(jump, status_pill)

    def test_index_html_tags_are_balanced(self):
        parser = _BalanceParser()
        parser.feed(self.index)
        parser.close()
        self.assertEqual(parser.errors, [])
        self.assertEqual(parser.stack, [], f"unclosed tags: {parser.stack}")

    def test_no_external_cdn_or_libraries_in_static_frontend(self):
        # No remote scripts/styles/fonts; native JS/CSS only.
        self.assertIsNone(re.search(r'(?:src|href)\s*=\s*["\']https?://', self.index))
        self.assertNotIn("@import", self.style)
        self.assertNotIn('<link', self.index.replace('<link rel="stylesheet" href="/static/style.css">', ""))
        self.assertEqual(re.findall(r"<script\b[^>]*\bsrc=\"([^\"]+)\"", self.index), ["/static/app.js", "/static/chat.js"])
        self.assertIsNone(re.search(r"https?://", self.chat_js), "chat.js must not reference external URLs")
        self.assertIsNone(re.search(r"^\s*import\s", self.chat_js, re.M), "no ES-module imports")
        self.assertNotIn("require(", self.chat_js)
        self.assertNotIn("cdn", self.chat_js.lower())

    # ---------------------------------------------------------------- chat.js
    def test_chat_js_writes_text_safely_only_with_textcontent(self):
        forbidden = ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write(", "eval(", "new Function")
        for token in forbidden:
            with self.subTest(token=token):
                self.assertNotIn(token, self.chat_js, f"unsafe DOM/HTML sink used: {token}")
        self.assertIn("document.createElement(", self.chat_js)
        self.assertIn("textContent", self.chat_js)
        self.assertIn("body.textContent", self.chat_js)
        self.assertIn("els.noticeText.textContent", self.chat_js)
        # Only comments may mention HTML tags; model/user content is never parsed as markup.
        self.assertNotIn("DOMParser", self.chat_js)
        self.assertNotIn("createContextualFragment", self.chat_js)

    def test_chat_js_independent_of_realtime_voice_session(self):
        # chat.js must not call app.js internals, touch realtime controls, or open a WebSocket.
        self.assertNotIn("WebSocket", self.chat_js)
        self.assertNotIn("/ws", self.chat_js)
        self.assertNotIn('src="/static/app.js"', self.chat_js)
        for realtime_id in ("startBtn", "stopBtn", "muteBtn", "textForm", "textInput", "sendBtn", "transcriptList"):
            with self.subTest(id=realtime_id):
                self.assertIsNone(
                    re.search(r'(?:\$|getElementById)\(\s*["\']' + re.escape(realtime_id) + r'["\']\s*\)', self.chat_js),
                    f"chat.js must not depend on realtime element #{realtime_id}",
                )

    def test_chat_js_referenced_element_ids_exist(self):
        refs = set(re.findall(r'\$\(\s*"([^"]+)"\s*\)', self.chat_js))
        refs |= set(re.findall(r'getElementById\(\s*"([^"]+)"\s*\)', self.chat_js))
        self.assertTrue(refs, "expected chat.js to resolve its DOM nodes by id")
        missing = sorted(ref for ref in refs if ref not in self.ids)
        self.assertEqual(missing, [], f"chat.js references ids absent from index.html: {missing}")

    def test_chat_js_implements_documented_endpoints_and_methods(self):
        for endpoint in ('"/api/chat"', '"/api/chat/reset"', '"/api/chat/insert"'):
            with self.subTest(endpoint=endpoint):
                self.assertIn(endpoint, self.chat_js)
        self.assertEqual(len(re.findall(r'method:\s*"GET"', self.chat_js)), 2, "history load + busy poll GETs")
        self.assertGreaterEqual(len(re.findall(r'method:\s*"POST"', self.chat_js)), 3, "chat/reset/insert POSTs")
        self.assertIn('JSON.stringify({ text })', self.chat_js)
        self.assertIn('JSON.stringify({ text: msg.content })', self.chat_js)
        self.assertIn('"Content-Type": "application/json"', self.chat_js)
        self.assertIn('Accept', self.chat_js)
        # GET /api/chat response shape.
        for field in ("data.messages", "data.model", "data.busy", "data.max_tokens"):
            with self.subTest(field=field):
                self.assertIn(field, self.chat_js)
        # reset response ok:true / ok:false handling.
        self.assertIn("data.ok === false", self.chat_js)
        # insert result shape: {ok:true,message?} / {ok:false,error?}.
        self.assertIn("data.ok === false", self.chat_js)
        self.assertIn("data.message", self.chat_js)
        self.assertIn("data.error", self.chat_js)

    def test_chat_js_streams_ndjson_with_cross_chunk_buffering(self):
        # fetch + ReadableStream reader + streaming UTF-8 decoder.
        self.assertIn("const reader = res.body.getReader()", self.chat_js)
        self.assertIn('new TextDecoder("utf-8")', self.chat_js)
        self.assertIn("{ stream: true }", self.chat_js)
        self.assertIn("decoder.decode()", self.chat_js, "must flush the decoder at end of stream")
        # line buffer persists partial lines across chunks and flushes a final unterminated line.
        self.assertIn('buffer.indexOf("\\n")', self.chat_js)
        self.assertIn("buffer = buffer.slice(nl + 1)", self.chat_js)
        self.assertIn("buffer.trim()", self.chat_js)
        self.assertIn("releaseLock", self.chat_js)
        # Handles a final line without trailing newline and CRLF.
        self.assertIn('replace(/\\r$/, "")', self.chat_js)
        # Stream event grammar per backend contract.
        self.assertIn('type === "start"', self.chat_js)
        self.assertIn('type === "delta"', self.chat_js)
        self.assertIn('type === "done"', self.chat_js)
        self.assertIn('type === "error"', self.chat_js)
        for field in ("raw.model", "raw.text", "raw.message", "raw.history_len", "raw.ts"):
            with self.subTest(field=field):
                self.assertIn(field, self.chat_js)
        # fallback when ReadableStream / TextDecoder is unavailable.
        self.assertIn("typeof res.body.getReader !== \"function\"", self.chat_js)
        self.assertIn("res.text()", self.chat_js)

    def test_chat_js_handles_http_and_non_stream_json_errors(self):
        self.assertIn("!res.ok", self.chat_js)
        self.assertIn("readErrorResponse", self.chat_js)
        self.assertIn("res.status", self.chat_js)
        for status_marker in ("status === 401", "status === 404", "status === 409", "status === 429", "status >= 500"):
            with self.subTest(status=status_marker):
                self.assertIn(status_marker, self.chat_js)
        self.assertIn("未配置有效的 API Key 或鉴权失败（401）", self.chat_js)
        self.assertIn("后端未提供该接口（404）", self.chat_js)
        self.assertIn("后端服务暂时不可用", self.chat_js)
        # Non-streaming JSON responses: parse whole body, single event / event array / error object.
        self.assertIn('contentType.includes("json")', self.chat_js)
        self.assertIn("application/x-ndjson", self.chat_js)
        self.assertIn("Array.isArray(data)", self.chat_js)
        self.assertIn("JSON.parse", self.chat_js)
        # Network failure / timeout / abort produce readable messages and AbortError is handled.
        self.assertIn("AbortController", self.chat_js)
        self.assertIn('err.name === "AbortError"', self.chat_js)
        self.assertIn("无法连接后端服务（网络错误）", self.chat_js)
        self.assertIn("请求超时", self.chat_js)

    def test_chat_js_implements_streaming_ui_states_and_actions(self):
        # thinking / streaming placeholders and live status.
        self.assertIn("思考中…", self.chat_js)
        self.assertIn("正在生成…", self.chat_js)
        self.assertIn("is-thinking", self.chat_js)
        self.assertIn("is-streaming", self.chat_js)
        self.assertIn("is-interrupted", self.chat_js)
        self.assertIn("is-empty", self.chat_js)
        # Copy feedback + clipboard fallback for non-secure contexts.
        self.assertIn("navigator.clipboard", self.chat_js)
        self.assertIn('execCommand("copy")', self.chat_js)
        self.assertIn("已复制 ✓", self.chat_js)
        self.assertIn("复制失败", self.chat_js)
        # Insert feedback + POST /api/chat/insert.
        self.assertIn("已插入 ✓", self.chat_js)
        self.assertIn("插入当前窗口失败", self.chat_js)
        self.assertIn("插入失败", self.chat_js)
        self.assertIn("重试插入", self.chat_js)
        # Reset arms first and clears only on the second click; busy generation disables controls.
        self.assertIn("确认清空？", self.chat_js)
        self.assertIn("resetArmed", self.chat_js)
        self.assertIn("清空 / 新对话", self.chat_js)
        self.assertIn("els.sendBtn.disabled", self.chat_js)
        self.assertIn("els.resetBtn.disabled", self.chat_js)
        self.assertIn("停止生成", self.chat_js)
        # Keyboard: Ctrl/Cmd+Enter sends, IME composition is ignored.
        self.assertIn('e.key !== "Enter"', self.chat_js)
        self.assertIn("e.ctrlKey || e.metaKey", self.chat_js)
        self.assertIn("e.isComposing", self.chat_js)
        # Retry actions and long-answer scroll affordance.
        self.assertIn("retryLabel", self.chat_js)
        self.assertIn("回到底部", self.chat_js)
        self.assertIn("lastAutoTop", self.chat_js)
        self.assertIn("scrollToBottom", self.chat_js)

    def test_chat_js_secrets_are_redacted_from_error_details(self):
        self.assertIn("function redact(", self.chat_js)
        self.assertIn("sk-***", self.chat_js)
        self.assertIn("Bearer", self.chat_js)

    # ------------------------------------------------------------------- css
    def test_css_keeps_chat_readable_and_original_design(self):
        for selector in (
            "body.chat-enabled", ".chatPanel", ".chatMessages", ".chatMsgBody", ".chatMsg.user",
            ".chatMsg.assistant", ".chatMsgActions", ".chatNotice", ".chatScrollBtn", ".chatInput",
            ".chatComposer", ".chatStatus", ".chatEmpty", ".chatJumpChip",
        ):
            with self.subTest(selector=selector):
                self.assertIn(selector, self.style)
        # Existing dashboard styles remain in place.
        for selector in (".deckGrid", ".statusPill", ".voicePanel", ".planPanel", ".screenPanel", ".bottomBar", ".toast"):
            with self.subTest(existing=selector):
                self.assertIn(selector, self.style)
        # Long text: wrapped on screen, never ellipsized/truncated, controls pre-wrap and break long tokens.
        body_block = re.search(r"\.chatMsgBody\s*\{([^}]*)\}", self.style, re.S)
        self.assertIsNotNone(body_block)
        block = body_block.group(1)
        self.assertIn("white-space: pre-wrap", block)
        self.assertIn("overflow-wrap: anywhere", block)
        self.assertNotIn("text-overflow", block)
        self.assertNotIn("line-clamp", self.style)
        self.assertNotIn("max-height", block)
        self.assertNotIn("overflow: hidden", block)
        # Message list is the (only) scroll container for long answers.
        messages_block = re.search(r"\.chatMessages\s*\{([^}]*)\}", self.style, re.S)
        self.assertIsNotNone(messages_block)
        self.assertIn("overflow-y: auto", messages_block.group(1))
        self.assertIn("height: 100%", messages_block.group(1))
        # Panel height is bounded so the composer stays visible.
        panel_block = re.search(r"\.chatPanel\s*\{([^}]*)\}", self.style, re.S)
        self.assertIsNotNone(panel_block)
        self.assertRegex(panel_block.group(1), r"height:\s*clamp\(")
        self.assertIn("display: flex", panel_block.group(1))
        self.assertIn("flex-direction: column", panel_block.group(1))

    def test_css_has_responsive_and_reduced_motion_rules(self):
        self.assertRegex(self.style, r"@media\s*\(min-width:\s*1181px\)")
        self.assertRegex(self.style, r"@media\s*\(max-width:\s*1180px\)")
        self.assertRegex(self.style, r"@media\s*\(max-width:\s*760px\)")
        self.assertIn("@media (prefers-reduced-motion: reduce)", self.style)
        # When the chat panel is present the page becomes vertically scrollable; the deck keeps a usable height.
        self.assertRegex(self.style, r"body\.chat-enabled\s*\{[^}]*overflow-y:\s*auto")
        self.assertRegex(self.style, r"body\.chat-enabled\s+\.app\s*\{[^}]*height:\s*auto")
        self.assertRegex(self.style, r"body\.chat-enabled\s+\.deckGrid\s*\{[^}]*min-height:\s*560px")
        # Mobile: message buttons have a 44px-ish touch-friendly height and the input avoids iOS zoom (<16px).
        mobile = self.style[self.style.index("@media (max-width: 760px)"):]
        self.assertIn("font-size: 16px", mobile)
        self.assertIn(".chatMsgBtn", mobile)

    # ------------------------------------------------------------------ node
    def test_node_syntax_check_when_node_is_available(self):
        node = os.environ.get("LUOZI_NODE") or shutil.which("node") or shutil.which("node.exe")
        if not node:
            self.skipTest("Node.js not found (set LUOZI_NODE or put node on PATH); skipping `node --check`")
        for script in (CHAT_JS, APP_JS):
            with self.subTest(script=script.name):
                proc = subprocess.run(
                    [node, "--check", str(script)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
                )
                self.assertEqual(proc.returncode, 0, f"node --check failed for {script.name}:\n{proc.stderr or proc.stdout}")


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""Offline tests for the v0.6 long-form chat backend (``chat_brain.ChatBrain``).

Everything here uses a fake transport and fake SSE responses; no real network
request is made and only an obviously fake API key is ever passed around.
"""

from __future__ import annotations

import json
import logging
import os
import sys
import tempfile
import threading
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

import requests

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from chat_brain import (  # noqa: E402
    DEFAULT_BASE_URL,
    DEFAULT_HISTORY_CHARS,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MODEL,
    DEFAULT_TEMPERATURE,
    DEFAULT_TIMEOUT,
    SYSTEM_PROMPT,
    ChatAuthError,
    ChatBrain,
    ChatBrainError,
    ChatConfigError,
    ChatEmptyReplyError,
    ChatHTTPError,
    ChatInputError,
    ChatRateLimitError,
    ChatStreamError,
    ChatTransportError,
)

# Keep expected warning logs out of the test output; assertLogs still sees them.
logging.getLogger("chat_brain").addHandler(logging.NullHandler())

# Clearly fake credentials. NEVER use a real key in tests.
KEY = "sk-test-DO-NOT-USE-0123456789abcdef"
OTHER_SECRET = "sk-other-LEAK-TOKEN-999999"
BEARER_SECRET = "tok-abc.123-secret"

ENV_KEYS = (
    "LUOZI_CHAT_MODEL",
    "LUOZI_CHAT_BASE",
    "LUOZI_CHAT_MAX_TOKENS",
    "LUOZI_CHAT_HISTORY_CHARS",
    "DASHSCOPE_API_KEY",
)


@contextmanager
def env_override(**values):
    """Run with LUOZI_CHAT_* (and any real DASHSCOPE key) cleared, then set values."""
    with mock.patch.dict(os.environ, {}, clear=False):
        for name in ENV_KEYS:
            os.environ.pop(name, None)
        for name, value in values.items():
            os.environ[name] = str(value)
        yield


# --------------------------------------------------------------------------- #
# Fake SSE / transport building blocks
# --------------------------------------------------------------------------- #
def delta_event(content=None, *, role=None, finish_reason=None):
    """One OpenAI-compatible streaming chunk payload."""
    delta = {}
    if role is not None:
        delta["role"] = role
    if content is not None:
        delta["content"] = content
    return {"choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}]}


def finish_event(reason="stop"):
    return {"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]}


def usage_event():
    return {
        "choices": [],
        "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14},
    }


def sse_bytes(payloads=(), *, done=True, eol="\n"):
    """Encode dict payloads (or raw ``data`` strings) as an SSE byte stream."""
    parts = []
    for payload in payloads:
        if isinstance(payload, str):
            data = payload
        else:
            data = json.dumps(payload, ensure_ascii=False)
        parts.append(f"data: {data}{eol}{eol}")
    if done:
        parts.append(f"data: [DONE]{eol}{eol}")
    return "".join(parts).encode("utf-8")


class FakeResponse:
    """Minimal requests.Response-like object backed by a list of byte chunks."""

    def __init__(self, chunks=(), *, status_code=200, text="", content=b""):
        self.chunks = list(chunks)
        self.status_code = status_code
        self._text = text
        self.content = content
        self.closed = False
        self.chunks_yielded = 0

    @property
    def text(self):
        return self._text

    def json(self):
        return json.loads(self._text)

    def iter_content(self, chunk_size=512):
        for chunk in self.chunks:
            self.chunks_yielded += 1
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk

    def close(self):
        self.closed = True


class LinesOnlyResponse:
    """Response exposing only ``iter_lines()`` (no ``iter_content``/``__iter__``)."""

    def __init__(self, pieces, *, status_code=200):
        self.pieces = list(pieces)
        self.status_code = status_code
        self.closed = False
        self.yielded = 0

    def iter_lines(self, decode_unicode=False):
        for piece in self.pieces:
            self.yielded += 1
            if isinstance(piece, BaseException):
                raise piece
            yield piece

    def close(self):
        self.closed = True


class FakeTransport:
    """Records each call; serves queued responses (or raises queued exceptions)."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, url, **kwargs):
        self.calls.append((url, kwargs))
        if not self.responses:
            raise AssertionError("FakeTransport: unexpected extra request")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(url, **kwargs)
        return item

    @property
    def urls(self):
        return [url for url, _ in self.calls]

    @property
    def payloads(self):
        return [kwargs["json"] for _, kwargs in self.calls]


class SessionLikeTransport:
    """Session-like object: non-callable, exposes ``post()``."""

    def __init__(self, *responses):
        self._inner = FakeTransport(*responses)

    @property
    def calls(self):
        return self._inner.calls

    def post(self, url, **kwargs):
        return self._inner(url, **kwargs)


# --------------------------------------------------------------------------- #
# Shared test base
# --------------------------------------------------------------------------- #
class ChatTestCase(unittest.TestCase):
    def setUp(self):
        self._saved_env = {}
        for name in ENV_KEYS:
            if name in os.environ:
                self._saved_env[name] = os.environ.pop(name)
        self._tmp = tempfile.TemporaryDirectory(prefix="luozi-chat-test-")
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        self._tmp.cleanup()
        for name, value in self._saved_env.items():
            os.environ[name] = value

    @property
    def tmp_path(self) -> Path:
        return Path(self._tmp.name)

    def make_brain(self, transport=None, **kwargs) -> ChatBrain:
        return ChatBrain(KEY, transport=transport, **kwargs)

    def request_contents(self, transport, index):
        return [message["content"] for message in transport.payloads[index]["messages"]]

    def request_roles(self, transport, index):
        return [message["role"] for message in transport.payloads[index]["messages"]]


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
class ConfigTests(ChatTestCase):
    def test_default_configuration(self):
        brain = ChatBrain(KEY)
        self.assertEqual(DEFAULT_MODEL, "qwen3.8-omni-flash")
        self.assertEqual(DEFAULT_BASE_URL, "https://maas.qianwenaiapi.com/compatible-mode/v1")
        self.assertEqual(DEFAULT_MAX_TOKENS, 4096)
        self.assertEqual(DEFAULT_HISTORY_CHARS, 60000)
        self.assertEqual(brain.model, "qwen3.8-omni-flash")
        self.assertEqual(brain.base_url, "https://maas.qianwenaiapi.com/compatible-mode/v1")
        self.assertEqual(brain.endpoint, brain.base_url + "/chat/completions")
        self.assertEqual(brain.max_tokens, 4096)
        self.assertEqual(brain.timeout, 90.0)
        self.assertEqual(brain.temperature, 0.7)
        self.assertIs(brain.enable_thinking, False)
        self.assertEqual(brain.history, [])
        self.assertEqual(brain.history_char_limit, 60000)
        self.assertIsNone(brain.history_path)
        self.assertIsNone(brain.transport)
        self.assertIsNone(brain.last_persist_error)
        self.assertTrue(brain.has_api_key)
        self.assertFalse(brain.busy)

    def test_env_overrides_defaults(self):
        with env_override(
            LUOZI_CHAT_MODEL="env-model",
            LUOZI_CHAT_BASE="https://env.example.test/v2/",
            LUOZI_CHAT_MAX_TOKENS="8192",
            LUOZI_CHAT_HISTORY_CHARS="5000",
        ):
            brain = ChatBrain(KEY)
        self.assertEqual(brain.model, "env-model")
        self.assertEqual(brain.base_url, "https://env.example.test/v2")
        self.assertEqual(brain.endpoint, "https://env.example.test/v2/chat/completions")
        self.assertEqual(brain.max_tokens, 8192)
        self.assertEqual(brain.history_char_limit, 5000)
        self.assertEqual(brain.temperature, 0.7)
        self.assertIs(brain.enable_thinking, False)

    def test_explicit_arguments_beat_env(self):
        with env_override(
            LUOZI_CHAT_MODEL="env-model",
            LUOZI_CHAT_BASE="https://env.example.test/v2",
            LUOZI_CHAT_MAX_TOKENS="8192",
            LUOZI_CHAT_HISTORY_CHARS="5000",
        ):
            brain = ChatBrain(
                KEY,
                model="explicit-model",
                base_url="https://explicit.example.test/v9/",
                max_tokens=1234,
                timeout=5.5,
            )
        self.assertEqual(brain.model, "explicit-model")
        self.assertEqual(brain.base_url, "https://explicit.example.test/v9")
        self.assertEqual(brain.endpoint, "https://explicit.example.test/v9/chat/completions")
        self.assertEqual(brain.max_tokens, 1234)
        self.assertEqual(brain.timeout, 5.5)

    def test_invalid_env_numbers_fall_back_to_defaults(self):
        for value in ("abc", "0", "-10", "12.5", "   "):
            with self.subTest(max_tokens=value):
                with env_override(LUOZI_CHAT_MAX_TOKENS=value, LUOZI_CHAT_HISTORY_CHARS=value):
                    brain = ChatBrain(KEY)
                self.assertEqual(brain.max_tokens, 4096)
                self.assertEqual(brain.history_char_limit, 60000)

    def test_invalid_explicit_max_tokens_rejected(self):
        for value in (0, -5, "abc"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    ChatBrain(KEY, max_tokens=value)

    def test_full_endpoint_base_url_not_doubled(self):
        brain = ChatBrain(KEY, base_url="https://example.test/v1/chat/completions")
        self.assertEqual(brain.endpoint, "https://example.test/v1/chat/completions")

    def test_default_model_constant_matches_env_name(self):
        self.assertEqual(DEFAULT_TIMEOUT, 90.0)
        self.assertEqual(DEFAULT_TEMPERATURE, 0.7)


# --------------------------------------------------------------------------- #
# Request contract, payload and streaming
# --------------------------------------------------------------------------- #
class RequestContractTests(ChatTestCase):
    def test_request_contract_and_stream_concatenation(self):
        response = FakeResponse(
            [
                sse_bytes(
                    [
                        delta_event(role="assistant"),
                        delta_event("你好，"),
                        delta_event("这是"),
                        delta_event("长回答。"),
                        finish_event(),
                        usage_event(),
                    ]
                )
            ]
        )
        transport = FakeTransport(response)
        brain = self.make_brain(transport)

        reply = brain.collect_reply("请写一篇长文")

        self.assertEqual(reply, "你好，这是长回答。")
        self.assertEqual(len(transport.calls), 1)
        url, kwargs = transport.calls[0]
        self.assertEqual(url, "https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions")
        self.assertEqual(set(kwargs), {"headers", "json", "timeout", "stream"})
        self.assertIs(kwargs["stream"], True)
        self.assertEqual(kwargs["timeout"], 90.0)
        self.assertEqual(
            kwargs["headers"],
            {
                "Authorization": f"Bearer {KEY}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
            },
        )
        payload = kwargs["json"]
        self.assertEqual(
            set(payload),
            {"model", "messages", "stream", "max_tokens", "temperature", "enable_thinking"},
        )
        self.assertEqual(payload["model"], "qwen3.8-omni-flash")
        self.assertIs(payload["stream"], True)
        self.assertEqual(payload["max_tokens"], 4096)
        self.assertEqual(payload["temperature"], 0.7)
        self.assertIs(payload["enable_thinking"], False)
        # The body must be plain JSON-serialisable (no requests-specific objects).
        json.dumps(payload, ensure_ascii=False)
        messages = payload["messages"]
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        self.assertEqual(messages[0]["content"], SYSTEM_PROMPT)
        self.assertEqual(messages[1]["content"], "请写一篇长文")
        self.assertTrue(response.closed)
        self.assertEqual(
            brain.history,
            [
                {"role": "user", "content": "请写一篇长文"},
                {"role": "assistant", "content": "你好，这是长回答。"},
            ],
        )
        self.assertFalse(brain.busy)
        self.assertEqual(
            brain.history_chars,
            len("请写一篇长文") + len("你好，这是长回答。"),
        )

    def test_system_prompt_requests_long_form_chinese_output(self):
        for needle in ("长文", "分点", "报告", "代码", "Markdown", "语音", "不要照搬", "完整"):
            self.assertIn(needle, SYSTEM_PROMPT)
        self.assertGreater(len(SYSTEM_PROMPT), 150)
        # Chinese by default, not the short spoken realtime-assistant style.
        self.assertIn("中文", SYSTEM_PROMPT)
        self.assertIn("不要刻意压缩篇幅", SYSTEM_PROMPT)

    def test_custom_max_tokens_and_timeout_are_forwarded(self):
        transport = FakeTransport(FakeResponse([sse_bytes([delta_event("ok")])]))
        brain = self.make_brain(transport, max_tokens=8192, timeout=12.5)
        self.assertEqual(brain.collect_reply("hi"), "ok")
        _, kwargs = transport.calls[0]
        self.assertEqual(kwargs["json"]["max_tokens"], 8192)
        self.assertEqual(kwargs["timeout"], 12.5)
        self.assertIs(kwargs["stream"], True)

    def test_streaming_is_incremental_and_busy_flag_tracks_generation(self):
        response = FakeResponse(
            [
                sse_bytes([delta_event(role="assistant"), delta_event("第一段")], done=False),
                sse_bytes([delta_event("第二段")], done=False),
                sse_bytes([delta_event("第三段")]),
            ]
        )
        brain = self.make_brain(FakeTransport(response))

        generator = brain.iter_reply("讲个长故事")
        self.assertFalse(brain.busy)  # not started yet
        first = next(generator)
        self.assertEqual(first, "第一段")
        self.assertEqual(response.chunks_yielded, 1)  # lazily pulled only the first chunk
        self.assertTrue(brain.busy)
        self.assertEqual(brain.history, [])  # not committed mid-stream

        rest = list(generator)
        self.assertEqual(rest, ["第二段", "第三段"])
        self.assertFalse(brain.busy)
        self.assertTrue(response.closed)
        self.assertEqual(
            brain.history,
            [
                {"role": "user", "content": "讲个长故事"},
                {"role": "assistant", "content": "第一段第二段第三段"},
            ],
        )

    def test_closing_generator_early_discards_partial_reply(self):
        first = FakeResponse(
            [
                sse_bytes([delta_event("已显示的部分")], done=False),
                sse_bytes([delta_event("不应提交")]),
            ]
        )
        second = FakeResponse([sse_bytes([delta_event("重新回答")])])
        transport = FakeTransport(first, second)
        brain = self.make_brain(transport)

        generator = brain.iter_reply("问题")
        self.assertEqual(next(generator), "已显示的部分")
        self.assertTrue(brain.busy)
        generator.close()
        self.assertFalse(brain.busy)
        self.assertTrue(first.closed)
        self.assertEqual(brain.history, [])

        self.assertEqual(brain.collect_reply("再问一次"), "重新回答")
        self.assertEqual(
            brain.history,
            [
                {"role": "user", "content": "再问一次"},
                {"role": "assistant", "content": "重新回答"},
            ],
        )

    def test_session_like_transport_with_post_method(self):
        session = SessionLikeTransport(FakeResponse([sse_bytes([delta_event("来自 session")])]))
        brain = self.make_brain(session)
        self.assertEqual(brain.collect_reply("hello"), "来自 session")
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0][0], brain.endpoint)
        self.assertIs(session.calls[0][1]["stream"], True)

    def test_default_transport_uses_requests_post(self):
        response = FakeResponse([sse_bytes([delta_event("来自 requests")])])
        calls = []

        def fake_post(url, **kwargs):
            calls.append((url, kwargs))
            return response

        brain = ChatBrain(KEY, base_url="https://fake.invalid/v1")  # transport=None
        with mock.patch.object(requests, "post", fake_post):
            reply = brain.collect_reply("你好")
        self.assertEqual(reply, "来自 requests")
        self.assertEqual(len(calls), 1)
        url, kwargs = calls[0]
        self.assertEqual(url, "https://fake.invalid/v1/chat/completions")
        self.assertIs(kwargs["stream"], True)
        self.assertEqual(kwargs["timeout"], 90.0)
        self.assertEqual(kwargs["headers"]["Authorization"], f"Bearer {KEY}")
        self.assertEqual(kwargs["json"]["model"], "qwen3.8-omni-flash")
        self.assertTrue(response.closed)

    def test_unusable_transport_raises_config_error(self):
        brain = ChatBrain(KEY, transport=object())
        with self.assertRaises(ChatConfigError):
            brain.collect_reply("hi")
        self.assertEqual(brain.history, [])


# --------------------------------------------------------------------------- #
# SSE framing / chunk boundaries
# --------------------------------------------------------------------------- #
class SSEBoundaryTests(ChatTestCase):
    def test_every_byte_split_produces_same_reply(self):
        events = [
            delta_event("第一段：中文、标点，还有 emoji 😀。"),
            delta_event("\n第二段 `code` 与 “引号”。\n"),
            delta_event("结尾"),
        ]
        expected = "第一段：中文、标点，还有 emoji 😀。\n第二段 `code` 与 “引号”。\n结尾"
        full = sse_bytes(events)

        one_shot = self.make_brain(FakeTransport(FakeResponse([full])))
        self.assertEqual(one_shot.collect_reply("写长文"), expected)

        # Split the same byte stream at every possible position.
        for cut in range(1, len(full)):
            with self.subTest(cut=cut):
                transport = FakeTransport(FakeResponse([full[:cut], full[cut:]]))
                brain = self.make_brain(transport)
                self.assertEqual(brain.collect_reply("写长文"), expected)

        # Worst case: one byte per chunk (UTF-8 characters split mid-sequence).
        byte_chunks = [full[i : i + 1] for i in range(len(full))]
        transport = FakeTransport(FakeResponse(byte_chunks))
        brain = self.make_brain(transport)
        self.assertEqual(brain.collect_reply("写长文"), expected)

    def test_crlf_and_bare_cr_line_endings(self):
        events = [delta_event("甲"), delta_event("乙\n丙")]
        expected = "甲乙\n丙"
        for eol in ("\r\n", "\r"):
            with self.subTest(eol=repr(eol)):
                full = sse_bytes(events, eol=eol)
                one_shot = self.make_brain(FakeTransport(FakeResponse([full])))
                self.assertEqual(one_shot.collect_reply("hi"), expected)
                # CR/LF split across chunks must be reassembled correctly.
                for cut in range(1, len(full)):
                    with self.subTest(cut=cut):
                        transport = FakeTransport(FakeResponse([full[:cut], full[cut:]]))
                        brain = self.make_brain(transport)
                        self.assertEqual(brain.collect_reply("hi"), expected)

    def test_stream_without_done_or_trailing_newline(self):
        event = json.dumps(delta_event("没有 DONE 也能结束"), ensure_ascii=False).encode("utf-8")
        variants = {
            "blank line terminated": b"data: " + event + b"\n\n",
            "no trailing newline": b"data: " + event,
            "crlf terminated": b"data: " + event + b"\r\n\r\n",
            "done without blank line": b"data: " + event + b"\n\ndata: [DONE]",
            "done directly after one newline": b"data: " + event + b"\r\ndata: [DONE]",
            "no blank separator between events": (
                b"data: "
                + json.dumps(delta_event("没有"), ensure_ascii=False).encode("utf-8")
                + b"\ndata: "
                + json.dumps(delta_event("分隔"), ensure_ascii=False).encode("utf-8")
                + b"\ndata: [DONE]\n"
            ),
        }
        expected = {
            "no blank separator between events": "没有分隔",
        }
        for name, raw in variants.items():
            with self.subTest(variant=name):
                transport = FakeTransport(FakeResponse([raw]))
                brain = self.make_brain(transport)
                self.assertEqual(brain.collect_reply("hi"), expected.get(name, "没有 DONE 也能结束"))

    def test_multiline_data_event_comments_and_event_fields(self):
        pretty = json.dumps(delta_event("多行 data 事件"), ensure_ascii=False, indent=2).splitlines()
        raw = (
            "event: message\n"
            + "".join(f"data: {line}\n" for line in pretty)
            + "\n"
            + ": keep-alive comment\n\n"
            + "data: [DONE]\n\n"
        ).encode("utf-8")
        response = FakeResponse([raw])
        brain = self.make_brain(FakeTransport(response))
        self.assertEqual(brain.collect_reply("hi"), "多行 data 事件")
        self.assertTrue(response.closed)

    def test_iter_lines_only_response(self):
        first = sse_bytes([delta_event("来自 iter_lines")], done=False)
        pieces = [
            first[:15],
            first[15:],
            b"data: [DO",
            "NE]\n\n",
        ]
        response = LinesOnlyResponse(pieces)
        brain = self.make_brain(FakeTransport(response))
        self.assertEqual(brain.collect_reply("hi"), "来自 iter_lines")
        self.assertTrue(response.closed)

    def test_bare_iterable_response(self):
        full = sse_bytes([delta_event("裸可迭代响应")])
        chunks = [full[:9], full[9:37], full[37:]]
        transport = FakeTransport(chunks)  # a plain list, no status_code/iter_content
        brain = self.make_brain(transport)
        self.assertEqual(brain.collect_reply("hi"), "裸可迭代响应")

        single = FakeTransport(full)  # even a single bytes object works
        brain2 = self.make_brain(single)
        self.assertEqual(brain2.collect_reply("hi"), "裸可迭代响应")

    def test_done_stops_reading_and_ignores_trailing_chunks(self):
        response = FakeResponse(
            [
                sse_bytes([delta_event("甲")], done=False),
                sse_bytes([delta_event("乙")], done=True),
                sse_bytes([delta_event("不应出现")]),
                RuntimeError("[DONE] 之后不应再读取响应"),
            ]
        )
        brain = self.make_brain(FakeTransport(response))
        self.assertEqual(brain.collect_reply("hi"), "甲乙")
        self.assertEqual(response.chunks_yielded, 2)
        self.assertTrue(response.closed)
        self.assertEqual(brain.history[-1]["content"], "甲乙")

    def test_done_within_same_chunk_ignores_following_payload(self):
        chunk = sse_bytes([delta_event("甲")], done=False) + b"data: [DONE]\n\n" + sse_bytes(
            [delta_event("同一块里 DONE 之后")], done=False
        )
        response = FakeResponse([chunk])
        brain = self.make_brain(FakeTransport(response))
        self.assertEqual(brain.collect_reply("hi"), "甲")
        self.assertTrue(response.closed)


# --------------------------------------------------------------------------- #
# Errors
# --------------------------------------------------------------------------- #
class ErrorTests(ChatTestCase):
    def test_http_401_is_auth_error_and_redacts_secrets(self):
        body = json.dumps(
            {
                "error": {
                    "message": (
                        f"Incorrect API key provided: {KEY}; header was "
                        f"Authorization: Bearer {BEARER_SECRET}; stray {OTHER_SECRET}"
                    )
                }
            },
            ensure_ascii=False,
        )
        response = FakeResponse([], status_code=401, text=body)
        transport = FakeTransport(response)
        brain = self.make_brain(transport)

        with self.assertRaises(ChatAuthError) as caught:
            brain.collect_reply("你好")

        message = str(caught.exception)
        self.assertIsInstance(caught.exception, ChatHTTPError)
        self.assertIsInstance(caught.exception, ChatBrainError)
        self.assertEqual(caught.exception.status_code, 401)
        self.assertIn("401", message)
        self.assertIn("鉴权", message)
        self.assertIn("Incorrect API key", message)  # useful detail is kept
        self.assertNotIn(KEY, message)
        self.assertNotIn(OTHER_SECRET, message)
        self.assertNotIn(BEARER_SECRET, message)
        self.assertNotIn("sk-test", message)
        self.assertEqual(response.chunks_yielded, 0)  # error body is never streamed
        self.assertTrue(response.closed)
        self.assertEqual(brain.history, [])
        self.assertFalse(brain.busy)
        self.assertEqual(len(transport.calls), 1)

    def test_http_403_is_auth_error(self):
        response = FakeResponse([], status_code=403, text='{"error": {"message": "forbidden"}}')
        brain = self.make_brain(FakeTransport(response))
        with self.assertRaises(ChatAuthError) as caught:
            brain.collect_reply("hi")
        self.assertEqual(caught.exception.status_code, 403)
        self.assertIn("403", str(caught.exception))
        self.assertTrue(response.closed)
        self.assertEqual(brain.history, [])

    def test_http_500_is_generic_http_error_with_body_snippet(self):
        response = FakeResponse([], status_code=500, text="upstream exploded")
        brain = self.make_brain(FakeTransport(response))
        with self.assertRaises(ChatHTTPError) as caught:
            brain.collect_reply("hi")
        self.assertNotIsInstance(caught.exception, ChatAuthError)
        self.assertEqual(caught.exception.status_code, 500)
        message = str(caught.exception)
        self.assertIn("500", message)
        self.assertIn("upstream exploded", message)
        self.assertTrue(response.closed)
        self.assertEqual(brain.history, [])

    def test_http_404_and_400_extract_json_error_message(self):
        body = json.dumps(
            {"error": {"message": "model not found", "code": "invalid_model"}}, ensure_ascii=False
        )
        for status in (404, 400):
            with self.subTest(status=status):
                response = FakeResponse([], status_code=status, text=body)
                brain = self.make_brain(FakeTransport(response))
                with self.assertRaises(ChatHTTPError) as caught:
                    brain.collect_reply("hi")
                self.assertNotIsInstance(caught.exception, ChatAuthError)
                self.assertEqual(caught.exception.status_code, status)
                message = str(caught.exception)
                self.assertIn(str(status), message)
                self.assertIn("invalid_model", message)
                self.assertIn("model not found", message)
                self.assertTrue(response.closed)

    def test_http_429_is_rate_limit_error(self):
        response = FakeResponse([], status_code=429, text='{"error": {"message": "too many requests"}}')
        brain = self.make_brain(FakeTransport(response))
        with self.assertRaises(ChatRateLimitError) as caught:
            brain.collect_reply("hi")
        self.assertIsInstance(caught.exception, ChatHTTPError)
        self.assertEqual(caught.exception.status_code, 429)
        self.assertIn("429", str(caught.exception))
        self.assertIn("too many requests", str(caught.exception))
        self.assertTrue(response.closed)

    def test_http_error_body_from_content_bytes_or_json(self):
        # Some transports expose only `.content` bytes, others only `.json()`.
        class ContentResponse:
            status_code = 502

            def __init__(self):
                self.content = b'{"error": {"message": "bad gateway from content"}}'
                self.closed = False

            def close(self):
                self.closed = True

        class JsonOnlyResponse:
            status_code = 400

            def __init__(self):
                self.closed = False

            def json(self):
                return {"error": {"message": "bad request from json"}}

            def close(self):
                self.closed = True

        for response, needle in (
            (ContentResponse(), "bad gateway from content"),
            (JsonOnlyResponse(), "bad request from json"),
        ):
            with self.subTest(needle=needle):
                brain = self.make_brain(FakeTransport(response))
                with self.assertRaises(ChatHTTPError) as caught:
                    brain.collect_reply("hi")
                self.assertIn(needle, str(caught.exception))
                self.assertTrue(response.closed)

    def test_transport_exception_becomes_redacted_transport_error(self):
        boom = ConnectionError(
            f"connect failed; key={KEY}; header was Authorization: Bearer {BEARER_SECRET}"
        )
        brain = self.make_brain(FakeTransport(boom))
        with self.assertRaises(ChatTransportError) as caught:
            brain.collect_reply("hi")
        exc = caught.exception
        message = str(exc)
        self.assertIn("无法连接聊天模型", message)
        self.assertNotIn(KEY, message)
        self.assertNotIn(BEARER_SECRET, message)
        self.assertIsNone(exc.__cause__)
        self.assertTrue(exc.__suppress_context__)
        self.assertFalse(brain.busy)
        self.assertEqual(brain.history, [])

    def test_midstream_read_error_discards_history_and_releases_lock(self):
        response = FakeResponse(
            [
                sse_bytes([delta_event("已输出一半")], done=False),
                ConnectionResetError(f"reset during stream, key {KEY}"),
            ]
        )
        brain = self.make_brain(FakeTransport(response))
        generator = brain.iter_reply("hi")
        self.assertEqual(next(generator), "已输出一半")
        with self.assertRaises(ChatTransportError) as caught:
            next(generator)
        message = str(caught.exception)
        self.assertIn("聊天响应流读取失败", message)
        self.assertNotIn(KEY, message)
        self.assertIsNone(caught.exception.__cause__)
        self.assertTrue(response.closed)
        self.assertEqual(brain.history, [])
        self.assertFalse(brain.busy)
        with self.assertRaises(StopIteration):
            next(generator)

    def test_stream_error_payload_raises_stream_error_and_redacts(self):
        error_payload = {"error": {"message": f"quota exceeded for key {KEY} and {OTHER_SECRET}"}}
        response = FakeResponse(
            [
                sse_bytes([delta_event("先到的部分")], done=False),
                sse_bytes([error_payload], done=False),
                sse_bytes([delta_event("不会到达")]),
            ]
        )
        brain = self.make_brain(FakeTransport(response))
        generator = brain.iter_reply("hi")
        self.assertEqual(next(generator), "先到的部分")
        with self.assertRaises(ChatStreamError) as caught:
            next(generator)
        message = str(caught.exception)
        self.assertIn("quota exceeded", message)
        self.assertNotIn(KEY, message)
        self.assertNotIn(OTHER_SECRET, message)
        self.assertTrue(response.closed)
        self.assertEqual(brain.history, [])
        self.assertFalse(brain.busy)

    def test_stream_error_payload_as_string(self):
        response = FakeResponse([sse_bytes(['{"error": "plain string failure"}'], done=False)])
        brain = self.make_brain(FakeTransport(response))
        with self.assertRaises(ChatStreamError) as caught:
            brain.collect_reply("hi")
        self.assertIn("plain string failure", str(caught.exception))
        self.assertEqual(brain.history, [])

    def test_empty_and_whitespace_streams_raise_empty_reply_error(self):
        cases = {
            "no chunks": [],
            "done only": [sse_bytes([], done=True)],
            "role only": [sse_bytes([delta_event(role="assistant"), finish_event()])],
            "empty content": [sse_bytes([delta_event(""), finish_event()])],
            "whitespace only": [sse_bytes([delta_event("  \n\t "), finish_event()])],
            "comment only": [b": keep-alive\n\n", b"data: [DONE]\n\n"],
            "non-SSE body": [b"<html>gateway error page</html>\n"],
            "invalid json only": [b"data: {not json}\n\ndata: [DONE]\n\n"],
            "usage only": [sse_bytes([usage_event()])],
        }
        for name, chunks in cases.items():
            with self.subTest(case=name):
                response = FakeResponse(chunks)
                brain = self.make_brain(FakeTransport(response))
                with self.assertRaises(ChatEmptyReplyError) as caught:
                    brain.collect_reply("hi")
                self.assertIsInstance(caught.exception, ChatBrainError)
                self.assertTrue(response.closed)
                self.assertEqual(brain.history, [])
                self.assertFalse(brain.busy)

    def test_malformed_frames_are_skipped_when_valid_content_follows(self):
        chunks = [
            b": ping\n\n",
            b"data: {broken json\n\n",
            b"data: 123\n\n",
            sse_bytes([delta_event("有效内容")]),
        ]
        brain = self.make_brain(FakeTransport(FakeResponse(chunks)))
        self.assertEqual(brain.collect_reply("hi"), "有效内容")

    def test_missing_key_raises_eagerly_without_calling_transport(self):
        transport = FakeTransport()
        brain = ChatBrain("", transport=transport)
        self.assertFalse(brain.has_api_key)
        with self.assertRaises(ChatAuthError) as caught:
            brain.iter_reply("你好")  # eager: no iteration needed
        self.assertIn("API Key", str(caught.exception))
        self.assertIsNone(caught.exception.status_code)
        self.assertEqual(transport.calls, [])
        with self.assertRaises(ChatAuthError):
            brain.collect_reply("你好")
        self.assertEqual(transport.calls, [])

        blank = ChatBrain("   ", transport=FakeTransport())
        with self.assertRaises(ChatAuthError):
            blank.collect_reply("你好")

    def test_empty_or_non_string_text_rejected_eagerly(self):
        transport = FakeTransport()
        brain = self.make_brain(transport)
        for bad in ("", "   \n\t", "\u3000"):
            with self.subTest(text=repr(bad)):
                with self.assertRaises(ChatInputError):
                    brain.iter_reply(bad)
                with self.assertRaises(ValueError):
                    brain.iter_reply(bad)
                with self.assertRaises(ChatBrainError):
                    brain.iter_reply(bad)
        for bad in (None, 123, ["text"]):
            with self.subTest(text=repr(bad)):
                with self.assertRaises(TypeError):
                    brain.iter_reply(bad)
        self.assertEqual(transport.calls, [])

    def test_error_then_retry_works_and_busy_is_released(self):
        transport = FakeTransport(
            FakeResponse([], status_code=503, text="temporarily unavailable"),
            FakeResponse([sse_bytes([delta_event("恢复")])]),
        )
        brain = self.make_brain(transport)
        with self.assertRaises(ChatHTTPError):
            brain.collect_reply("第一次")
        self.assertFalse(brain.busy)
        self.assertEqual(brain.history, [])
        self.assertEqual(brain.collect_reply("第二次"), "恢复")
        self.assertEqual(
            brain.history,
            [
                {"role": "user", "content": "第二次"},
                {"role": "assistant", "content": "恢复"},
            ],
        )


# --------------------------------------------------------------------------- #
# History trimming
# --------------------------------------------------------------------------- #
class HistoryTrimTests(ChatTestCase):
    def test_oldest_pairs_trimmed_under_small_limit(self):
        users = ["U1" + "a" * 28, "U2" + "b" * 28, "U3" + "c" * 28, "U4" + "d" * 28]
        replies = ["A1" + "w" * 28, "A2" + "x" * 28, "A3" + "y" * 28, "A4" + "z" * 28]
        with env_override(LUOZI_CHAT_HISTORY_CHARS="120"):
            transport = FakeTransport(
                *[FakeResponse([sse_bytes([delta_event(reply)])]) for reply in replies]
            )
            brain = self.make_brain(transport)
            self.assertEqual(brain.history_char_limit, 120)
            for index, (user_text, reply) in enumerate(zip(users, replies)):
                with self.subTest(turn=index):
                    self.assertEqual(brain.collect_reply(user_text), reply)
                    self.assertEqual(self.request_roles(transport, index)[0], "system")
                    self.assertEqual(self.request_contents(transport, index)[0], SYSTEM_PROMPT)
                    self.assertEqual(self.request_contents(transport, index)[-1], user_text)
                    self.assertLessEqual(brain.history_chars, 120)

        self.assertEqual(
            brain.history,
            [
                {"role": "user", "content": users[2]},
                {"role": "assistant", "content": replies[2]},
                {"role": "user", "content": users[3]},
                {"role": "assistant", "content": replies[3]},
            ],
        )
        self.assertEqual(brain.history_chars, 120)

        # Request 1: history [u1,a1] + new u2.
        self.assertEqual(
            self.request_contents(transport, 1),
            [SYSTEM_PROMPT, users[0], replies[0], users[1]],
        )
        # Request 3: pair 1 was trimmed after turn 3; history is [u2,a2,u3,a3].
        self.assertEqual(
            self.request_contents(transport, 3),
            [SYSTEM_PROMPT, users[1], replies[1], users[2], replies[2], users[3]],
        )
        # The oldest pair is dropped whole, never one orphaned message.
        for index in range(4):
            contents = self.request_contents(transport, index)
            self.assertNotIn(replies[0], contents[:1])
            self.assertTrue(all(isinstance(value, str) for value in contents))

    def test_default_60000_limit_trims_oldest_pair_and_keeps_long_text(self):
        self.assertEqual(DEFAULT_HISTORY_CHARS, 60000)
        u1 = "U1" + "甲" * 19998
        a1 = "A1" + "乙" * 19998
        u2 = "U2" + "丙" * 19998
        a2 = "A2" + "丁" * 19998
        u3 = "U3" + "戊" * 19998
        a3 = "A3" + "己" * 19998
        for text in (u1, a1, u2, a2, u3, a3):
            self.assertEqual(len(text), 20000)

        transport = FakeTransport(
            *[FakeResponse([sse_bytes([delta_event(reply)])]) for reply in (a1, a2, a3)]
        )
        brain = self.make_brain(transport)
        self.assertEqual(brain.history_char_limit, 60000)

        self.assertEqual(brain.collect_reply(u1), a1)
        self.assertEqual([m["content"] for m in brain.history], [u1, a1])
        self.assertEqual(brain.history_chars, 40000)

        # Turn 2: the whole first pair is still in context before trimming.
        self.assertEqual(brain.collect_reply(u2), a2)
        self.assertEqual(
            self.request_contents(transport, 1), [SYSTEM_PROMPT, u1, a1, u2]
        )
        self.assertEqual([m["content"] for m in brain.history], [u2, a2])
        self.assertEqual(brain.history_chars, 40000)

        # Turn 3: pair 2 stays in context; pair 1 is gone; long text is intact.
        self.assertEqual(brain.collect_reply(u3), a3)
        self.assertEqual(
            self.request_contents(transport, 2), [SYSTEM_PROMPT, u2, a2, u3]
        )
        self.assertEqual([m["content"] for m in brain.history], [u3, a3])
        self.assertEqual(len(brain.history[0]["content"]), 20000)
        self.assertEqual(len(brain.history[1]["content"]), 20000)
        self.assertLessEqual(brain.history_chars, 60000)
        self.assertEqual(brain.history_chars, 40000)

    def test_newest_long_pair_is_kept_even_when_it_exceeds_limit(self):
        with env_override(LUOZI_CHAT_HISTORY_CHARS="100"):
            short_user, short_reply = "短问", "短答"
            long_user = "长" * 80
            long_reply = "答" * 80
            final_reply = "好"
            transport = FakeTransport(
                FakeResponse([sse_bytes([delta_event(short_reply)])]),
                FakeResponse([sse_bytes([delta_event(long_reply)])]),
                FakeResponse([sse_bytes([delta_event(final_reply)])]),
            )
            brain = self.make_brain(transport)
            self.assertEqual(brain.collect_reply(short_user), short_reply)
            self.assertEqual(brain.history_chars, 4)

            self.assertEqual(brain.collect_reply(long_user), long_reply)
            # The old short pair is dropped, but the over-limit newest pair stays.
            self.assertEqual(
                brain.history,
                [
                    {"role": "user", "content": long_user},
                    {"role": "assistant", "content": long_reply},
                ],
            )
            self.assertEqual(brain.history_chars, 160)
            self.assertGreater(brain.history_chars, brain.history_char_limit)

            # The long pair is still sent in full on the next turn.
            self.assertEqual(brain.collect_reply("继续"), final_reply)
            self.assertEqual(
                self.request_contents(transport, 2),
                [SYSTEM_PROMPT, long_user, long_reply, "继续"],
            )
            # Only now, with a newer pair present, is the old long pair dropped.
            self.assertEqual(
                brain.history,
                [
                    {"role": "user", "content": "继续"},
                    {"role": "assistant", "content": final_reply},
                ],
            )
            self.assertLessEqual(brain.history_chars, 100)

    def test_incoming_long_message_never_truncated(self):
        with env_override(LUOZI_CHAT_HISTORY_CHARS="60"):
            huge = "需" * 500
            transport = FakeTransport(
                FakeResponse([sse_bytes([delta_event("收到")])]),
                FakeResponse([sse_bytes([delta_event("回复")])]),
            )
            brain = self.make_brain(transport)
            self.assertEqual(brain.collect_reply(huge), "收到")
            self.assertEqual(transport.payloads[0]["messages"][-1]["content"], huge)
            self.assertEqual(
                brain.history,
                [
                    {"role": "user", "content": huge},
                    {"role": "assistant", "content": "收到"},
                ],
            )
            self.assertGreater(brain.history_chars, 60)

            # Even when history is over the limit, the newest pair goes out whole.
            self.assertEqual(brain.collect_reply("短"), "回复")
            self.assertEqual(
                self.request_contents(transport, 1),
                [SYSTEM_PROMPT, huge, "收到", "短"],
            )
            self.assertEqual(
                brain.history,
                [
                    {"role": "user", "content": "短"},
                    {"role": "assistant", "content": "回复"},
                ],
            )

    def test_history_snapshots_and_request_payloads_are_defensive_copies(self):
        transport = FakeTransport(FakeResponse([sse_bytes([delta_event("答案")])]))
        brain = self.make_brain(transport)
        brain.collect_reply("问题")

        snapshot = brain.get_history()
        snapshot[0]["content"] = "被篡改"
        snapshot.append({"role": "user", "content": "伪造"})
        self.assertEqual(brain.history[0]["content"], "问题")
        self.assertEqual(len(brain.history), 2)

        # Mutating the dict handed to the transport must not mutate history.
        transport.payloads[0]["messages"][1]["content"] = "被传输层修改"
        self.assertEqual(brain.history[0]["content"], "问题")

    def test_history_roles_alternate_after_each_trim(self):
        with env_override(LUOZI_CHAT_HISTORY_CHARS="50"):
            transport = FakeTransport(
                *[
                    FakeResponse([sse_bytes([delta_event("答" * 15)])])
                    for _ in range(6)
                ]
            )
            brain = self.make_brain(transport)
            for index in range(6):
                brain.collect_reply(f"问{index}" + "问" * 12)
                roles = [m["role"] for m in brain.history]
                self.assertEqual(roles, ["user", "assistant"] * (len(roles) // 2))
                self.assertIn(roles, (["user", "assistant"], ["user", "assistant", "user", "assistant"]))
                self.assertEqual(brain.history[-2]["role"], "user")
                self.assertEqual(brain.history[-1]["role"], "assistant")
                self.assertEqual(brain.history[-2]["content"], f"问{index}" + "问" * 12)
                self.assertEqual(brain.history[-1]["content"], "答" * 15)


# --------------------------------------------------------------------------- #
# Reset
# --------------------------------------------------------------------------- #
class ResetTests(ChatTestCase):
    def test_reset_clears_memory_and_persisted_history(self):
        path = self.tmp_path / "history.json"
        transport = FakeTransport(
            FakeResponse([sse_bytes([delta_event("第一答")])]),
            FakeResponse([sse_bytes([delta_event("第二答")])]),
            FakeResponse([sse_bytes([delta_event("新对话的答")])]),
        )
        brain = self.make_brain(transport, history_path=path)
        brain.collect_reply("第一问")
        brain.collect_reply("第二问")
        self.assertEqual(len(brain.history), 4)
        self.assertEqual(len(json.loads(path.read_text(encoding="utf-8"))), 4)

        self.assertIsNone(brain.reset())

        self.assertEqual(brain.history, [])
        self.assertEqual(brain.get_history(), [])
        self.assertEqual(brain.history_chars, 0)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), [])
        self.assertFalse(brain.busy)

        # Next turn has only system + the new user message in its context.
        self.assertEqual(brain.collect_reply("新对话"), "新对话的答")
        self.assertEqual(
            self.request_contents(transport, 2),
            [SYSTEM_PROMPT, "新对话"],
        )
        self.assertEqual(self.request_roles(transport, 2), ["system", "user"])

        reloaded = self.make_brain(history_path=path)
        self.assertEqual(
            reloaded.history,
            [
                {"role": "user", "content": "新对话"},
                {"role": "assistant", "content": "新对话的答"},
            ],
        )

    def test_reset_without_persistence(self):
        transport = FakeTransport(FakeResponse([sse_bytes([delta_event("答")])]))
        brain = self.make_brain(transport)
        brain.collect_reply("问")
        self.assertFalse(brain.reset() is False)  # None / falsy is fine; just must not raise
        self.assertEqual(brain.history, [])
        self.assertIsNone(brain.history_path)


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #
class PersistenceTests(ChatTestCase):
    def test_missing_history_file_and_parent_dirs_are_created(self):
        path = self.tmp_path / "nested" / "deeper" / "chat_history.json"
        self.assertFalse(path.exists())
        brain = self.make_brain(history_path=path)
        self.assertTrue(path.exists())
        self.assertEqual(json.loads(path.read_text(encoding="utf-8")), [])
        self.assertEqual(brain.history, [])
        self.assertEqual(brain.history_path, path)
        self.assertIsNone(brain.last_persist_error)

        str_path = self.tmp_path / "str-history.json"
        brain2 = self.make_brain(history_path=str(str_path))
        self.assertTrue(str_path.exists())
        self.assertEqual(brain2.history_path, str_path)
        self.assertEqual(json.loads(str_path.read_text(encoding="utf-8")), [])

    def test_history_persists_and_reloads_across_instances(self):
        path = self.tmp_path / "history.json"
        first_transport = FakeTransport(
            FakeResponse([sse_bytes([delta_event("第一答")])]),
            FakeResponse([sse_bytes([delta_event("第二答")])]),
        )
        brain1 = self.make_brain(first_transport, history_path=path)
        brain1.collect_reply("第一问")
        brain1.collect_reply("第二问")

        expected = [
            {"role": "user", "content": "第一问"},
            {"role": "assistant", "content": "第一答"},
            {"role": "user", "content": "第二问"},
            {"role": "assistant", "content": "第二答"},
        ]
        self.assertEqual(brain1.history, expected)
        raw = path.read_text(encoding="utf-8")
        self.assertIn("第一问", raw)  # ensure_ascii=False keeps Chinese readable
        self.assertNotIn("\\u7b2c", raw)
        self.assertNotIn(KEY, raw)
        self.assertEqual(json.loads(raw), expected)

        second_transport = FakeTransport(FakeResponse([sse_bytes([delta_event("第三答")])]))
        brain2 = self.make_brain(second_transport, history_path=path)
        self.assertEqual(brain2.history, expected)
        self.assertEqual(brain2.collect_reply("第三问"), "第三答")
        self.assertEqual(
            self.request_contents(second_transport, 0),
            [SYSTEM_PROMPT, "第一问", "第一答", "第二问", "第二答", "第三问"],
        )
        on_disk = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(on_disk, expected + [
            {"role": "user", "content": "第三问"},
            {"role": "assistant", "content": "第三答"},
        ])
        self.assertNotIn(KEY, path.read_text(encoding="utf-8"))

    def test_corrupt_history_files_are_tolerated_and_healed(self):
        cases = [
            ("invalid json", "not json {{{", []),
            ("empty file", "", []),
            ("json scalar", "123", []),
            (
                "wrong history type",
                '{"history": "nope"}',
                [],
            ),
            (
                "mixed invalid entries",
                json.dumps(
                    [
                        {"role": "system", "content": "x"},
                        "junk",
                        {"role": "user", "content": "旧问"},
                        {"role": "assistant", "content": 5},
                        {"role": "assistant", "content": "旧答"},
                        {"role": "user", "content": ""},
                        {"role": "tool", "content": "忽略"},
                    ],
                    ensure_ascii=False,
                ),
                [
                    {"role": "user", "content": "旧问"},
                    {"role": "assistant", "content": "旧答"},
                ],
            ),
        ]
        for index, (name, raw, expected_history) in enumerate(cases):
            with self.subTest(case=name):
                path = self.tmp_path / f"corrupt-{index}.json"
                path.write_text(raw, encoding="utf-8")
                response = FakeResponse([sse_bytes([delta_event("新答")])])
                brain = self.make_brain(FakeTransport(response), history_path=path)
                self.assertEqual(brain.history, expected_history)
                self.assertEqual(brain.collect_reply("新问"), "新答")
                on_disk = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(
                    on_disk,
                    expected_history
                    + [
                        {"role": "user", "content": "新问"},
                        {"role": "assistant", "content": "新答"},
                    ],
                )
                self.assertIsNone(brain.last_persist_error)

    def test_object_history_formats_accepted(self):
        for key in ("history", "messages"):
            with self.subTest(key=key):
                path = self.tmp_path / f"object-{key}.json"
                path.write_text(
                    json.dumps(
                        {
                            key: [
                                {"role": "user", "content": "先前的问题"},
                                {"role": "assistant", "content": "先前的回答"},
                            ]
                        },
                        ensure_ascii=False,
                    ),
                    encoding="utf-8",
                )
                brain = self.make_brain(history_path=path)
                self.assertEqual(
                    brain.history,
                    [
                        {"role": "user", "content": "先前的问题"},
                        {"role": "assistant", "content": "先前的回答"},
                    ],
                )

    def test_non_utf8_history_file_is_tolerated_and_healed(self):
        # Undecodable bytes are a form of corruption: never crash construction.
        path = self.tmp_path / "binary-history.json"
        path.write_bytes(b"\xff\xfe\x00\x80 not utf-8 \xc3\x28")
        with self.assertLogs("chat_brain", level="WARNING") as logs:
            brain = self.make_brain(
                FakeTransport(FakeResponse([sse_bytes([delta_event("新答")])])),
                history_path=path,
            )
            self.assertEqual(brain.history, [])
            self.assertEqual(brain.collect_reply("新问"), "新答")
        self.assertEqual(
            json.loads(path.read_text(encoding="utf-8")),
            [
                {"role": "user", "content": "新问"},
                {"role": "assistant", "content": "新答"},
            ],
        )
        self.assertNotIn(KEY, "\n".join(logs.output))
        self.assertIsNone(brain.last_persist_error)

    def test_utf8_bom_history_file_accepted(self):
        path = self.tmp_path / "bom-history.json"
        payload = [
            {"role": "user", "content": "带 BOM 的历史"},
            {"role": "assistant", "content": "读取正常"},
        ]
        path.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        brain = self.make_brain(history_path=path)
        self.assertEqual(brain.history, payload)

    def test_corrupt_file_scalar_history_raises_no_error_and_logs_warning(self):
        path = self.tmp_path / "corrupt-log.json"
        path.write_text("{not json", encoding="utf-8")
        with self.assertLogs("chat_brain", level="WARNING") as logs:
            brain = self.make_brain(history_path=path)
        self.assertEqual(brain.history, [])
        self.assertTrue(any("损坏" in line for line in logs.output), logs.output)
        self.assertNotIn(KEY, "\n".join(logs.output))

    def test_persistence_failure_is_tolerated_and_redacted(self):
        blocker = self.tmp_path / "blocker"
        blocker.write_text("i am a file, not a directory", encoding="utf-8")
        path = blocker / "history.json"  # parent is a file -> cannot be created
        response = FakeResponse([sse_bytes([delta_event("仍然能回答")])])
        with self.assertLogs("chat_brain", level="WARNING") as logs:
            brain = self.make_brain(FakeTransport(response), history_path=path)
            self.assertEqual(brain.history, [])
            reply = brain.collect_reply("磁盘不可写时也要能聊天")
        self.assertEqual(reply, "仍然能回答")
        self.assertEqual(
            brain.history,
            [
                {"role": "user", "content": "磁盘不可写时也要能聊天"},
                {"role": "assistant", "content": "仍然能回答"},
            ],
        )
        self.assertTrue(brain.last_persist_error)
        self.assertNotIn(KEY, brain.last_persist_error or "")
        self.assertNotIn(KEY, "\n".join(logs.output))
        self.assertFalse(path.exists())
        self.assertTrue(blocker.is_file())

    def test_stored_history_respects_limit_when_reloaded(self):
        path = self.tmp_path / "limit-history.json"
        entries = []
        for index in range(6):
            entries.append({"role": "user", "content": f"问{index}" + "a" * 28})
            entries.append({"role": "assistant", "content": f"答{index}" + "b" * 28})
        path.write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
        with env_override(LUOZI_CHAT_HISTORY_CHARS="120"):
            brain = self.make_brain(history_path=path)
        self.assertEqual(brain.history_char_limit, 120)
        self.assertLessEqual(brain.history_chars, 120)
        self.assertEqual(len(brain.history), 4)
        # 6 pairs of 60 chars -> the oldest 4 pairs are dropped; pairs 4 and 5 remain.
        self.assertEqual(brain.history[0]["content"], entries[8]["content"])
        self.assertEqual(brain.history[-1]["content"], entries[-1]["content"])
        # The in-memory trim keeps the request bounded as well.
        transport = FakeTransport(FakeResponse([sse_bytes([delta_event("新答")])]))
        brain.transport = transport
        brain.collect_reply("新问")
        self.assertEqual(
            self.request_contents(transport, 0),
            [
                SYSTEM_PROMPT,
                entries[8]["content"],
                entries[9]["content"],
                entries[10]["content"],
                entries[11]["content"],
                "新问",
            ],
        )


# --------------------------------------------------------------------------- #
# Secrets, diagnostics, threading
# --------------------------------------------------------------------------- #
class SafetyAndThreadingTests(ChatTestCase):
    def test_repr_and_status_never_include_key(self):
        transport = FakeTransport(FakeResponse([sse_bytes([delta_event("答")])]))
        brain = self.make_brain(transport, history_path=self.tmp_path / "h.json")
        brain.collect_reply("问")

        text = repr(brain)
        self.assertNotIn(KEY, text)
        self.assertIn("ChatBrain", text)
        status = brain.status()
        dumped = json.dumps(status, ensure_ascii=False)
        self.assertNotIn(KEY, dumped)
        self.assertEqual(status["model"], "qwen3.8-omni-flash")
        self.assertEqual(status["history_len"], 2)
        self.assertEqual(status["history_chars"], 2)
        self.assertFalse(status["busy"])
        self.assertTrue(status["has_api_key"])
        self.assertEqual(status["max_tokens"], 4096)
        self.assertNotIn(KEY, (self.tmp_path / "h.json").read_text(encoding="utf-8"))

    def test_turns_are_serialized_across_threads(self):
        calls = []
        calls_lock = threading.Lock()
        second_called = threading.Event()
        responses = [
            FakeResponse(
                [
                    sse_bytes([delta_event("第一段")], done=False),
                    sse_bytes([delta_event("第二段")]),
                ]
            ),
            FakeResponse([sse_bytes([delta_event("第二答")])]),
        ]

        def transport(url, **kwargs):
            with calls_lock:
                calls.append((url, kwargs))
                index = len(calls) - 1
            if index == 1:
                second_called.set()
            return responses[index]

        brain = ChatBrain(KEY, transport=transport)
        generator = brain.iter_reply("第一问")
        self.assertEqual(next(generator), "第一段")
        self.assertTrue(brain.busy)

        outcome = {}

        def worker():
            try:
                outcome["reply"] = brain.collect_reply("第二问")
            except BaseException as exc:  # pragma: no cover - surfaced by assertions
                outcome["error"] = exc

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        # The second turn must wait while the first generator still owns the lock.
        self.assertFalse(second_called.wait(0.2), "second request was sent before the first turn finished")
        self.assertTrue(thread.is_alive())

        self.assertEqual(next(generator), "第二段")
        with self.assertRaises(StopIteration):
            next(generator)

        thread.join(timeout=5.0)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", outcome)
        self.assertEqual(outcome.get("reply"), "第二答")
        self.assertEqual(
            [message["content"] for message in brain.history],
            ["第一问", "第一段第二段", "第二问", "第二答"],
        )
        self.assertEqual(len(calls), 2)
        self.assertFalse(brain.busy)


if __name__ == "__main__":
    unittest.main()

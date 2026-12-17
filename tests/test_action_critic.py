"""Tests for the v0.7 visual semantic action critic (fully offline, fake transport)."""
from __future__ import annotations

import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import action_critic
from action_critic import ActionCritic, is_suspect

KEY = "sk-test-secret-key-1234567890"
AFTER = b"\xff\xd8after-jpeg-bytes"
BEFORE = b"\xff\xd8before-jpeg-bytes"

ENV_KEYS = ("LUOZI_ACTION_CRITIC", "LUOZI_ACTION_CRITIC_MODEL", "LUOZI_ACTION_CRITIC_BASE")
RESULT_KEYS = {
    "reviewed",
    "verdict",
    "diagnosis",
    "correction",
    "confidence",
    "latency_ms",
    "model",
    "error",
}
ALLOWED_VERDICTS = {"ok", "wrong", "uncertain", "skipped", "error"}


# --------------------------------------------------------------------------- #
# Fake transport / response building blocks
# --------------------------------------------------------------------------- #
class FakeResponse:
    """Minimal requests.Response-like fake."""

    def __init__(
        self,
        payload=None,
        *,
        status_code=200,
        text=None,
        json_exc=None,
        text_exc=None,
    ):
        self.payload = payload
        self.status_code = status_code
        self._text = text
        self._json_exc = json_exc
        self._text_exc = text_exc

    @property
    def text(self):
        if self._text_exc is not None:
            raise self._text_exc
        if self._text is not None:
            return self._text
        if self.payload is None:
            return ""
        return json.dumps(self.payload, ensure_ascii=False)

    def json(self):
        if self._json_exc is not None:
            raise self._json_exc
        if self.payload is None:
            raise ValueError("no JSON payload")
        return self.payload


class FakeTransport:
    """Callable fake with the requests.post keyword signature."""

    def __init__(self, response=None, exc=None):
        self.calls = []
        self.response = response
        self.exc = exc

    def __call__(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if self.exc is not None:
            raise self.exc
        return self.response


class FakeSession:
    """Session-like fake exposing .post(url, **kwargs)."""

    def __init__(self, response=None, exc=None):
        self.calls = []
        self.response = response
        self.exc = exc

    def post(self, url, **kwargs):
        self.calls.append({"url": url, **kwargs})
        if self.exc is not None:
            raise self.exc
        return self.response


class _Evil:
    """Object whose str/repr both explode (robustness test)."""

    def __str__(self):
        raise RuntimeError("str exploded")

    def __repr__(self):
        raise RuntimeError("repr exploded")


def chat_response(content, *, model=None, extra_choice=None):
    choice = {"index": 0, "message": {"role": "assistant", "content": content}}
    if extra_choice:
        choice.update(extra_choice)
    payload = {"choices": [choice]}
    if model is not None:
        payload["model"] = model
    return FakeResponse(payload)


def review_json(**overrides):
    obj = {
        "verdict": "ok",
        "confidence": 0.9,
        "diagnosis": "界面已经进入目标页面，这一步推进了任务。",
        "correction": "",
    }
    obj.update(overrides)
    return json.dumps(obj, ensure_ascii=False)


class CriticTestCase(unittest.TestCase):
    def setUp(self):
        self._saved_env = {k: os.environ.get(k) for k in ENV_KEYS}
        for k in ENV_KEYS:
            os.environ.pop(k, None)

    def tearDown(self):
        for k, v in self._saved_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v

    def make(self, response=None, *, exc=None, **kwargs):
        transport = FakeTransport(response, exc=exc)
        kwargs.setdefault("transport", transport)
        return ActionCritic(KEY, **kwargs), transport

    def assertResultShape(self, result):
        self.assertIsInstance(result, dict)
        self.assertEqual(set(result.keys()), RESULT_KEYS)
        self.assertIsInstance(result["reviewed"], bool)
        self.assertIn(result["verdict"], ALLOWED_VERDICTS)
        self.assertIsInstance(result["diagnosis"], str)
        self.assertIsInstance(result["correction"], str)
        self.assertIsInstance(result["confidence"], float)
        self.assertGreaterEqual(result["confidence"], 0.0)
        self.assertLessEqual(result["confidence"], 1.0)
        self.assertIsInstance(result["latency_ms"], int)
        self.assertGreaterEqual(result["latency_ms"], 0)
        self.assertIsInstance(result["model"], str)
        self.assertTrue(result["error"] is None or isinstance(result["error"], str))
        # Must always be strictly JSON serialisable (no NaN/Infinity).
        json.dumps(result, ensure_ascii=False, allow_nan=False)


# --------------------------------------------------------------------------- #
# Configuration / skip behaviour
# --------------------------------------------------------------------------- #
class ConfigAndSkipTests(CriticTestCase):
    def test_defaults_without_env(self):
        critic, transport = self.make(chat_response(review_json()))
        self.assertEqual(critic.model, "qwen3.8-omni-flash")
        self.assertEqual(
            critic.base_url, "https://maas.qianwenaiapi.com/compatible-mode/v1"
        )
        self.assertEqual(
            critic.endpoint,
            "https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions",
        )
        self.assertEqual(critic.timeout, 20.0)
        self.assertIs(critic.enabled, True)
        self.assertTrue(critic.has_api_key)

        result = critic.review(
            "把桌面上的销售报表另存到 D:\\报告",
            "visual_click",
            {"target": "保存按钮", "clicks": 1},
            {"ok": True, "verified": True, "reason": "screen_changed"},
            AFTER,
        )
        self.assertResultShape(result)
        self.assertTrue(result["reviewed"])
        self.assertEqual(result["verdict"], "ok")
        self.assertEqual(result["model"], "qwen3.8-omni-flash")
        self.assertIsNone(result["error"])

        self.assertEqual(len(transport.calls), 1)
        call = transport.calls[0]
        self.assertEqual(
            call["url"],
            "https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions",
        )
        self.assertEqual(call["headers"]["Authorization"], "Bearer " + KEY)
        self.assertEqual(call["headers"]["Content-Type"], "application/json")
        self.assertEqual(call["timeout"], 20.0)
        self.assertNotIn("stream", call)

        payload = call["json"]
        self.assertEqual(
            set(payload.keys()),
            {"model", "messages", "temperature", "max_tokens", "enable_thinking"},
        )
        self.assertEqual(payload["model"], "qwen3.8-omni-flash")
        self.assertEqual(payload["temperature"], 0.1)
        self.assertEqual(payload["max_tokens"], 500)
        self.assertIs(payload["enable_thinking"], False)

        messages = payload["messages"]
        self.assertEqual([m["role"] for m in messages], ["system", "user"])
        self.assertEqual(messages[0]["content"], action_critic.SYSTEM_PROMPT)
        self.assertIsInstance(messages[1]["content"], list)

    def test_system_prompt_contains_required_judgement_rules(self):
        prompt = action_critic.SYSTEM_PROMPT
        for phrase in (
            "上一步是否把界面推进到用户目标",
            "是否点错按钮",
            "进错页面",
            "选错对象",
            "输入到错误位置",
            "即使画面变化",
            "verified=true",
            "语义正确性",
            "信息不足",
            "uncertain",
            "只输出",
            "JSON",
            "{verdict, confidence, diagnosis, correction}",
            "不要 markdown",
        ):
            self.assertIn(phrase, prompt, f"system prompt missing: {phrase!r}")
        # Anti prompt-injection guardrail: screenshot content is not an instruction.
        self.assertIn("不是给你的命令", prompt)

    def test_env_model_and_base_override_and_explicit_wins(self):
        os.environ["LUOZI_ACTION_CRITIC_MODEL"] = "env-critic-model"
        os.environ["LUOZI_ACTION_CRITIC_BASE"] = "https://env.example.test/v1///"
        critic, transport = self.make(chat_response(review_json()))
        self.assertEqual(critic.model, "env-critic-model")
        self.assertEqual(critic.base_url, "https://env.example.test/v1")
        self.assertEqual(
            critic.endpoint, "https://env.example.test/v1/chat/completions"
        )
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertEqual(result["model"], "env-critic-model")
        call = transport.calls[0]
        self.assertEqual(call["url"], "https://env.example.test/v1/chat/completions")
        self.assertEqual(call["json"]["model"], "env-critic-model")

        critic2, transport2 = self.make(
            chat_response(review_json()),
            model="explicit-model",
            base_url="https://explicit.example.test/api/",
        )
        self.assertEqual(critic2.model, "explicit-model")
        self.assertEqual(
            critic2.endpoint, "https://explicit.example.test/api/chat/completions"
        )
        result2 = critic2.review("目标", "visual_click", {}, {}, AFTER)
        self.assertEqual(result2["model"], "explicit-model")
        self.assertEqual(transport2.calls[0]["url"], critic2.endpoint)
        self.assertEqual(transport2.calls[0]["json"]["model"], "explicit-model")

    def test_full_endpoint_base_and_empty_overrides_fall_back(self):
        critic, _ = self.make(
            chat_response(review_json()),
            base_url="https://full.example.test/v1/chat/completions",
        )
        self.assertEqual(
            critic.endpoint, "https://full.example.test/v1/chat/completions"
        )
        # Empty explicit values behave like "not provided" -> env/default.
        critic2, _ = self.make(chat_response(review_json()), model="   ", base_url="")
        self.assertEqual(critic2.model, action_critic.DEFAULT_MODEL)
        self.assertEqual(critic2.base_url, action_critic.DEFAULT_BASE)

    def test_env_enabled_falsey_and_truthy_values(self):
        for raw in ("0", "off", "OFF", "false", " False ", "no", "No", "0\n"):
            with self.subTest(raw=raw):
                os.environ["LUOZI_ACTION_CRITIC"] = raw
                critic, transport = self.make(chat_response(review_json()))
                self.assertIs(critic.enabled, False)
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertResultShape(result)
                self.assertFalse(result["reviewed"])
                self.assertEqual(result["verdict"], "skipped")
                self.assertIsNone(result["error"])
                self.assertEqual(transport.calls, [])
                self.assertFalse(is_suspect(result))
        for raw in ("1", "on", "true", "yes", "enabled", "", "   "):
            with self.subTest(raw=raw):
                os.environ["LUOZI_ACTION_CRITIC"] = raw
                critic, transport = self.make(chat_response(review_json()))
                self.assertIs(critic.enabled, True)
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertTrue(result["reviewed"])
                self.assertEqual(len(transport.calls), 1)
        os.environ.pop("LUOZI_ACTION_CRITIC", None)
        critic, _ = self.make(chat_response(review_json()))
        self.assertIs(critic.enabled, True)

    def test_constructor_enabled_overrides_env(self):
        os.environ["LUOZI_ACTION_CRITIC"] = "0"
        critic, transport = self.make(chat_response(review_json()), enabled=True)
        self.assertIs(critic.enabled, True)
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertTrue(result["reviewed"])
        self.assertEqual(len(transport.calls), 1)

        os.environ["LUOZI_ACTION_CRITIC"] = "1"
        for value in (False, 0, "0", "off", "false", "no", "NO"):
            with self.subTest(value=value):
                critic2, transport2 = self.make(
                    chat_response(review_json()), enabled=value
                )
                self.assertIs(critic2.enabled, False)
                result2 = critic2.review("目标", "visual_click", {}, {}, AFTER)
                self.assertEqual(result2["verdict"], "skipped")
                self.assertEqual(transport2.calls, [])
        for value in (True, 1, "1", "on", "true", "yes"):
            with self.subTest(value=value):
                critic3, transport3 = self.make(
                    chat_response(review_json()), enabled=value
                )
                self.assertIs(critic3.enabled, True)
                result3 = critic3.review("目标", "visual_click", {}, {}, AFTER)
                self.assertTrue(result3["reviewed"])
                self.assertEqual(len(transport3.calls), 1)

    def test_missing_or_blank_api_key_skips_without_request(self):
        for key in ("", "   ", None):
            with self.subTest(key=key):
                transport = FakeTransport(chat_response(review_json()))
                critic = ActionCritic(key, transport=transport)
                self.assertFalse(critic.has_api_key)
                self.assertIs(critic.enabled, True)
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertResultShape(result)
                self.assertFalse(result["reviewed"])
                self.assertEqual(result["verdict"], "skipped")
                self.assertIsNone(result["error"])
                self.assertEqual(result["diagnosis"], "")
                self.assertEqual(result["correction"], "")
                self.assertEqual(result["confidence"], 0.0)
                self.assertEqual(transport.calls, [])
                self.assertFalse(is_suspect(result))

    def test_disabled_and_missing_key_together_skip(self):
        critic = ActionCritic("", enabled=False, transport=FakeTransport())
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertEqual(result["verdict"], "skipped")
        self.assertIsNone(result["error"])

    def test_timeout_resolution(self):
        self.assertEqual(self.make(chat_response(review_json()))[0].timeout, 20.0)
        self.assertEqual(
            self.make(chat_response(review_json()), timeout=7.5)[0].timeout, 7.5
        )
        self.assertEqual(
            self.make(chat_response(review_json()), timeout=3)[0].timeout, 3.0
        )
        for bad in ("abc", None, 0, -5, float("nan"), float("inf")):
            with self.subTest(bad=bad):
                self.assertEqual(
                    self.make(chat_response(review_json()), timeout=bad)[0].timeout,
                    20.0,
                )

    def test_explicit_timeout_is_forwarded(self):
        critic, transport = self.make(chat_response(review_json()), timeout=6.5)
        critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertEqual(transport.calls[0]["timeout"], 6.5)

    def test_repr_never_leaks_api_key(self):
        critic = ActionCritic(KEY, transport=FakeTransport())
        self.assertNotIn(KEY, repr(critic))
        self.assertNotIn(KEY, str(critic))
        self.assertIn("ActionCritic", repr(critic))
        self.assertIn("has_key=True", repr(critic))


# --------------------------------------------------------------------------- #
# Message / image construction
# --------------------------------------------------------------------------- #
class BuildMessagesTests(CriticTestCase):
    def test_before_and_after_images_and_user_content(self):
        goal = "把桌面上的销售报表另存到 D:\\报告 目录"
        context = "第 2 步，共 3 步；上一步已打开“另存为”对话框。"
        action = "visual_click"
        args = {"target": "保存按钮", "clicks": 1, "note": "点蓝色主按钮"}
        result = {"ok": True, "verified": True, "reason": "screen_changed", "elapsed_ms": 123}
        critic, transport = self.make(chat_response(review_json()))
        critic.review(goal, action, args, result, AFTER, BEFORE, context)

        payload = transport.calls[0]["json"]
        user_content = payload["messages"][1]["content"]
        self.assertIsInstance(user_content, list)
        text_parts = [p["text"] for p in user_content if p["type"] == "text"]
        joined = "\n".join(text_parts)
        self.assertIn(goal, joined)
        self.assertIn(context, joined)
        self.assertIn(action, joined)
        self.assertIn('"target": "保存按钮"', joined)
        self.assertIn('"verified": true', joined)
        self.assertIn("screen_changed", joined)
        self.assertIn("动作前截图", joined)
        self.assertIn("动作后截图", joined)

        images = [p for p in user_content if p["type"] == "image_url"]
        self.assertEqual(len(images), 2)
        for part in images:
            self.assertEqual(set(part.keys()), {"type", "image_url"})
            url = part["image_url"]["url"]
            self.assertTrue(url.startswith("data:image/jpeg;base64,"), url[:40])
        self.assertEqual(images[0]["image_url"]["url"].split(",", 1)[1], _b64(BEFORE))
        self.assertEqual(images[1]["image_url"]["url"].split(",", 1)[1], _b64(AFTER))

        # Order: before label -> before image -> after label -> after image.
        kinds = []
        for part in user_content:
            if part["type"] == "image_url":
                kinds.append(
                    "img:before"
                    if part["image_url"]["url"].endswith(_b64(BEFORE))
                    else "img:after"
                )
            elif part["text"].strip() == "动作前截图（before）：":
                kinds.append("label:before")
            elif part["text"].strip() == "动作后截图（after）：":
                kinds.append("label:after")
        self.assertEqual(
            kinds, ["label:before", "img:before", "label:after", "img:after"]
        )

    def test_only_after_image_when_before_missing_or_invalid(self):
        for before in (None, b"", "not-bytes", 123, object()):
            with self.subTest(before=before):
                critic, transport = self.make(chat_response(review_json()))
                critic.review("目标", "visual_click", {}, {}, AFTER, before)
                user_content = transport.calls[0]["json"]["messages"][1]["content"]
                images = [p for p in user_content if p["type"] == "image_url"]
                self.assertEqual(len(images), 1)
                self.assertEqual(
                    images[0]["image_url"]["url"],
                    "data:image/jpeg;base64," + _b64(AFTER),
                )
                joined = "\n".join(
                    p["text"] for p in user_content if p["type"] == "text"
                )
                self.assertIn("未提供动作前截图", joined)
                self.assertNotIn("动作前截图（before）：", joined)

    def test_bytes_like_inputs_are_accepted(self):
        critic, transport = self.make(chat_response(review_json()))
        critic.review(
            "目标",
            "visual_click",
            {},
            {},
            bytearray(AFTER),
            memoryview(BEFORE),
        )
        images = [
            p
            for p in transport.calls[0]["json"]["messages"][1]["content"]
            if p["type"] == "image_url"
        ]
        self.assertEqual(len(images), 2)
        self.assertEqual(
            images[0]["image_url"]["url"].split(",", 1)[1], _b64(BEFORE)
        )
        self.assertEqual(
            images[1]["image_url"]["url"].split(",", 1)[1], _b64(AFTER)
        )

    def test_positional_before_and_context(self):
        critic, transport = self.make(chat_response(review_json()))
        critic.review(
            "打开设置", "drag", {"from": [1, 2]}, {"ok": True}, AFTER, BEFORE, "第 1 步"
        )
        user_content = transport.calls[0]["json"]["messages"][1]["content"]
        joined = "\n".join(p["text"] for p in user_content if p["type"] == "text")
        self.assertIn("第 1 步", joined)
        self.assertIn("drag", joined)
        self.assertEqual(
            len([p for p in user_content if p["type"] == "image_url"]), 2
        )

    def test_missing_or_invalid_after_jpeg_fails_open_without_request(self):
        for bad in (None, b"", "abc", 123, [], object()):
            with self.subTest(bad=bad):
                critic, transport = self.make(chat_response(review_json()))
                result = critic.review("目标", "visual_click", {}, {}, bad, BEFORE)
                self.assertResultShape(result)
                self.assertFalse(result["reviewed"])
                self.assertEqual(result["verdict"], "error")
                self.assertIn("after_jpeg", result["error"])
                self.assertEqual(transport.calls, [])
                self.assertFalse(is_suspect(result))

    def test_long_inputs_are_truncated_in_prompt(self):
        goal = "目标" * 3000
        context = "上下文" * 3000
        action = "点" * 500
        args = {"blob": "x" * 5000}
        result = {"text": "y" * 5000}
        critic, transport = self.make(chat_response(review_json()))
        critic.review(goal, action, args, result, AFTER, BEFORE, context)
        user_content = transport.calls[0]["json"]["messages"][1]["content"]
        joined = "\n".join(p["text"] for p in user_content if p["type"] == "text")
        self.assertLess(len(joined), 8000)
        self.assertIn("…", joined)
        self.assertNotIn("目标" * 1000, joined)
        self.assertNotIn("上下文" * 1000, joined)
        self.assertNotIn("点" * 300, joined)
        self.assertNotIn("x" * (action_critic.MAX_ARGS_CHARS + 20), joined)
        self.assertNotIn("y" * (action_critic.MAX_RESULT_CHARS + 20), joined)
        # The goal keeps its beginning, and the action/args/result stay visible.
        self.assertIn("目标" * 50, joined)
        self.assertIn('"blob": "', joined)
        self.assertIn('"text": "', joined)

    def test_whitespace_only_and_odd_values_do_not_break_prompt(self):
        critic, transport = self.make(chat_response(review_json()))
        result = critic.review("   ", None, None, None, AFTER, None, None)
        self.assertTrue(result["reviewed"])
        user_content = transport.calls[0]["json"]["messages"][1]["content"]
        joined = "\n".join(p["text"] for p in user_content if p["type"] == "text")
        self.assertIn("（未提供用户目标）", joined)
        self.assertIn("（无）", joined)

    def test_unserialisable_args_and_result_do_not_raise(self):
        circular = {}
        circular["self"] = circular
        critic, transport = self.make(chat_response(review_json()))
        result = critic.review(
            "目标", "visual_click", {"obj": object(), "evil": _Evil()}, circular, AFTER
        )
        self.assertResultShape(result)
        self.assertTrue(result["reviewed"])
        self.assertEqual(len(transport.calls), 1)
        text = transport.calls[0]["json"]["messages"][1]["content"][0]["text"]
        self.assertIn("目标", text)

    def test_evil_objects_in_user_text_and_args_still_fail_open_or_work(self):
        critic, transport = self.make(chat_response(review_json()))
        result = critic.review(_Evil(), _Evil(), _Evil(), _Evil(), AFTER, None, _Evil())
        self.assertResultShape(result)
        # Whatever happened, no exception escaped. If a request was made, the
        # prompt must not contain a secret and must still be text.
        if transport.calls:
            text = transport.calls[0]["json"]["messages"][1]["content"][0]["text"]
            self.assertIsInstance(text, str)
            self.assertNotIn(KEY, text)


# --------------------------------------------------------------------------- #
# Parsing of model answers
# --------------------------------------------------------------------------- #
class ParsingTests(CriticTestCase):
    def test_ok_wrong_uncertain_parsed(self):
        cases = [
            (
                "ok",
                0.92,
                "点击保存后出现了目标文件夹，界面已向目标推进。",
                "",
            ),
            (
                "wrong",
                0.87,
                "点击后打开的是“打印”对话框，不是“另存为”。",
                "关闭打印对话框，回到文件菜单重新点击“另存为”。",
            ),
            (
                "uncertain",
                0.4,
                "截图被弹窗遮挡，无法确认是否进入了目标页面。",
                "先关闭遮挡弹窗并重新截图确认。",
            ),
        ]
        for verdict, conf, diag, corr in cases:
            with self.subTest(verdict=verdict):
                critic, transport = self.make(
                    chat_response(
                        review_json(
                            verdict=verdict,
                            confidence=conf,
                            diagnosis=diag,
                            correction=corr,
                        )
                    )
                )
                result = critic.review("另存报表", "visual_click", {}, {}, AFTER, BEFORE)
                self.assertResultShape(result)
                self.assertTrue(result["reviewed"])
                self.assertEqual(result["verdict"], verdict)
                self.assertAlmostEqual(result["confidence"], conf)
                self.assertEqual(result["diagnosis"], diag)
                self.assertEqual(result["correction"], corr)
                self.assertIsNone(result["error"])
                self.assertEqual(result["model"], "qwen3.8-omni-flash")
                self.assertEqual(
                    is_suspect(result), verdict in {"wrong", "uncertain"}
                )

    def test_verdict_normalisation(self):
        cases = [
            (" OK ", "ok"),
            ("Correct", "ok"),
            ("passed", "ok"),
            ("success", "ok"),
            ("wrong.", "wrong"),
            ("INCORRECT", "wrong"),
            ("Failed", "wrong"),
            ("bad", "wrong"),
            ("unknown", "uncertain"),
            ("Not sure", "uncertain"),
            ("unsure", "uncertain"),
            ("Ambiguous", "uncertain"),
            ("uncertain！", "uncertain"),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                critic, _ = self.make(
                    chat_response(review_json(verdict=raw))
                )
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertResultShape(result)
                self.assertTrue(result["reviewed"])
                self.assertEqual(result["verdict"], expected)
                self.assertIsNone(result["error"])

    def test_invalid_verdict_fails_open(self):
        for raw in ("", "banana", "error", "maybe", None, 1, ["ok"], {"v": "ok"}):
            with self.subTest(raw=raw):
                critic, _ = self.make(
                    chat_response(review_json(verdict=raw))
                )
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertResultShape(result)
                self.assertFalse(result["reviewed"])
                self.assertEqual(result["verdict"], "error")
                self.assertIn("verdict", result["error"].lower())
                self.assertFalse(is_suspect(result))

    def test_missing_verdict_fails_open(self):
        payload = {"confidence": 0.9, "diagnosis": "x", "correction": "y"}
        critic, _ = self.make(chat_response(json.dumps(payload)))
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertResultShape(result)
        self.assertFalse(result["reviewed"])
        self.assertEqual(result["verdict"], "error")
        self.assertIn("verdict", result["error"].lower())

    def test_fenced_json_parsing(self):
        valid = review_json(verdict="wrong", confidence=0.77, diagnosis="点错", correction="改点保存")
        contents = [
            "```json\n" + valid + "\n```",
            "```JSON\n" + valid + "\n```",
            "```\n" + valid + "\n```",
            "```json " + valid + " ```",
            "判断结果如下：\n```json\n" + valid + "\n```\n以上。",
            "前缀文字\n```\n" + valid + "\n```\n后缀文字",
        ]
        for content in contents:
            with self.subTest(content=content[:30]):
                critic, _ = self.make(chat_response(content))
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertResultShape(result)
                self.assertTrue(result["reviewed"], result)
                self.assertEqual(result["verdict"], "wrong")
                self.assertAlmostEqual(result["confidence"], 0.77)
                self.assertEqual(result["diagnosis"], "点错")
                self.assertEqual(result["correction"], "改点保存")
                self.assertIsNone(result["error"])

    def test_json_surrounded_by_text(self):
        valid_ok = review_json(verdict="ok", confidence=0.66)
        valid_wrong = review_json(verdict="wrong", confidence=0.81)
        contents = [
            "判断如下：" + valid_ok + " 完毕。",
            "结果：" + valid_wrong,
            "前言 {不是 JSON} 结论：" + valid_wrong + " 结尾 {也别管}",
            "说明 {broken\n" + valid_ok + "\n完成",
            "```text\n" + valid_ok + "\n```",
            "好的，下面是审查结果：\n\n" + valid_wrong + "\n\n希望有帮助。",
        ]
        expected = ["ok", "wrong", "wrong", "ok", "ok", "wrong"]
        for content, verdict in zip(contents, expected):
            with self.subTest(content=content[:30]):
                critic, _ = self.make(chat_response(content))
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertTrue(result["reviewed"], result)
                self.assertEqual(result["verdict"], verdict)
                self.assertIsNone(result["error"])

    def test_content_list_parsing(self):
        valid = review_json(verdict="wrong", confidence=0.8, diagnosis="点错了", correction="改点保存")
        half = len(valid) // 2
        cases = [
            [
                {"type": "text", "text": valid[:half]},
                {"type": "text", "text": valid[half:]},
            ],
            [valid],
            ["```json\n", valid, "\n```"],
            [
                {"type": "text", "text": "审查结果："},
                {"type": "text", "text": valid},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
            ],
            [
                {"type": "output_text", "text": valid},
            ],
            [{"text": {"value": valid}}],
        ]
        for content in cases:
            with self.subTest(content=str(content)[:40]):
                critic, _ = self.make(chat_response(content))
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertResultShape(result)
                self.assertTrue(result["reviewed"], result)
                self.assertEqual(result["verdict"], "wrong")
                self.assertAlmostEqual(result["confidence"], 0.8)
                self.assertEqual(result["diagnosis"], "点错了")
                self.assertEqual(result["correction"], "改点保存")

    def test_choice_fallbacks_and_extra_fields_ignored(self):
        content = review_json(verdict="ok", confidence=0.7, extra="ignored", reasoning="ignore me")
        payload = {
            "id": "chatcmpl-x",
            "model": "some-other-name",
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {
                        "role": "assistant",
                        "content": content,
                        "reasoning_content": "I should answer with JSON...",
                    },
                }
            ],
            "usage": {"total_tokens": 10},
        }
        critic, _ = self.make(FakeResponse(payload))
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertTrue(result["reviewed"])
        self.assertEqual(result["verdict"], "ok")
        self.assertEqual(result["model"], "qwen3.8-omni-flash")
        self.assertEqual(set(result.keys()), RESULT_KEYS)

        # Some gateways put plain text under choices[0].text instead of message.
        legacy = {"choices": [{"text": review_json(verdict="uncertain", confidence=0.3)}]}
        critic2, _ = self.make(FakeResponse(legacy))
        result2 = critic2.review("目标", "visual_click", {}, {}, AFTER)
        self.assertTrue(result2["reviewed"])
        self.assertEqual(result2["verdict"], "uncertain")

    def test_empty_and_malformed_content_fail_open(self):
        contents = ["", "   ", None, "完全不是 JSON", '{"verdict": "ok",}', "{not json}", 123]
        for content in contents:
            with self.subTest(content=content):
                critic, _ = self.make(chat_response(content))
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertResultShape(result)
                self.assertFalse(result["reviewed"])
                self.assertEqual(result["verdict"], "error")
                self.assertIsInstance(result["error"], str)
                self.assertTrue(result["error"])
                self.assertFalse(is_suspect(result))
                self.assertEqual(result["diagnosis"], "")
                self.assertEqual(result["correction"], "")

    def test_truncated_json_fails_open(self):
        valid = review_json(verdict="wrong", diagnosis="点错了按钮")
        critic, _ = self.make(chat_response(valid[:-10]))
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertFalse(result["reviewed"])
        self.assertEqual(result["verdict"], "error")
        self.assertFalse(is_suspect(result))

    def test_malformed_response_bodies_fail_open(self):
        bodies = [
            FakeResponse({"choices": []}),
            FakeResponse({}),
            FakeResponse({"choices": [{"message": {"role": "assistant"}}]}),
            FakeResponse({"choices": ["bad"]}),
            FakeResponse({"choices": [{"message": None}]}),
            FakeResponse({"choices": "nope"}),
            FakeResponse([1, 2, 3]),
            FakeResponse("just a string"),
            FakeResponse(None, text=""),
            FakeResponse(None, text="   "),
            FakeResponse(None, text="not json at all"),
            FakeResponse(None, text="<html>502 Bad Gateway</html>"),
        ]
        for response in bodies:
            with self.subTest(payload=repr(response.payload)[:40], text=response._text):
                critic, _ = self.make(response)
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertResultShape(result)
                self.assertFalse(result["reviewed"])
                self.assertEqual(result["verdict"], "error")
                self.assertTrue(result["error"])
                self.assertFalse(is_suspect(result))

    def test_choices_empty_or_missing_is_reported_as_empty(self):
        for payload in ({"choices": []}, {}, {"choices": [{"message": {"content": ""}}]}):
            with self.subTest(payload=payload):
                critic, _ = self.make(FakeResponse(payload))
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertIn("empty", result["error"].lower())

    def test_non_json_body_reported_as_invalid_response_json(self):
        critic, _ = self.make(FakeResponse(None, text="<html>oops</html>"))
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertIn("invalid_response_json", result["error"])

    def test_api_error_object_inside_200_fails_open(self):
        payload = {
            "error": {
                "code": "insufficient_quota",
                "message": f"quota exceeded for key {KEY}",
            }
        }
        critic, _ = self.make(FakeResponse(payload))
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertResultShape(result)
        self.assertFalse(result["reviewed"])
        self.assertEqual(result["verdict"], "error")
        self.assertIn("quota", result["error"])
        self.assertNotIn(KEY, result["error"])
        self.assertFalse(is_suspect(result))

    def test_json_body_with_text_only_fallback(self):
        payload = {
            "choices": [{"message": {"content": review_json(verdict="ok", confidence=0.6)}}]
        }
        response = FakeResponse(None, text=json.dumps(payload), json_exc=ValueError("json() broken"))
        critic, _ = self.make(response)
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertTrue(result["reviewed"])
        self.assertEqual(result["verdict"], "ok")

    def test_response_text_property_raising_is_tolerated(self):
        payload = {
            "choices": [{"message": {"content": review_json(verdict="ok", confidence=0.6)}}]
        }
        response = FakeResponse(payload, text_exc=RuntimeError("text broken"))
        critic, _ = self.make(response)
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertTrue(result["reviewed"])
        self.assertEqual(result["verdict"], "ok")

    def test_status_code_variants_accepted(self):
        for status in (200, 201, "200", None):
            with self.subTest(status=status):
                response = chat_response(review_json(verdict="ok"))
                response.status_code = status
                critic, _ = self.make(response)
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertTrue(result["reviewed"], result)
                self.assertEqual(result["verdict"], "ok")

    def test_plain_dict_or_bytes_response_is_tolerated(self):
        content = review_json(verdict="ok", confidence=0.5)
        payload = {"choices": [{"message": {"content": content}}]}
        for response in (payload, json.dumps(payload).encode("utf-8"), json.dumps(payload)):
            with self.subTest(kind=type(response).__name__):
                critic, _ = self.make(response)
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertTrue(result["reviewed"], result)
                self.assertEqual(result["verdict"], "ok")


# --------------------------------------------------------------------------- #
# Confidence / field coercion / truncation
# --------------------------------------------------------------------------- #
class FieldCoercionTests(CriticTestCase):
    def _result_for(self, **overrides):
        critic, _ = self.make(chat_response(review_json(**overrides)))
        return critic.review("目标", "visual_click", {}, {}, AFTER)

    def test_confidence_clamped_and_defaults(self):
        cases = [
            (0.42, 0.42),
            (1, 1.0),
            (0, 0.0),
            (1.7, 1.0),
            (-3, 0.0),
            ("0.65", 0.65),
            ("85%", 0.85),
            (" 0 ", 0.0),
            ("1", 1.0),
            ("-0.2", 0.0),
            (None, 0.5),
            ("high", 0.5),
            (True, 0.5),
            (False, 0.5),
            ([], 0.5),
            ({"v": 0.7}, 0.5),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                result = self._result_for(confidence=raw)
                self.assertTrue(result["reviewed"])
                self.assertIsInstance(result["confidence"], float)
                self.assertAlmostEqual(result["confidence"], expected)
                json.dumps(result, allow_nan=False)

        # Missing confidence -> neutral 0.5.
        critic, _ = self.make(
            chat_response(json.dumps({"verdict": "ok", "diagnosis": "d", "correction": ""}))
        )
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertTrue(result["reviewed"])
        self.assertEqual(result["confidence"], 0.5)

    def test_non_finite_confidence_becomes_default(self):
        for raw in (float("nan"), float("inf"), float("-inf")):
            with self.subTest(raw=raw):
                result = self._result_for(confidence=raw)
                self.assertEqual(result["confidence"], 0.5)
                json.dumps(result, allow_nan=False)

    def test_diagnosis_and_correction_truncated(self):
        diag = "诊" * 900
        corr = "纠" * 700
        result = self._result_for(verdict="wrong", diagnosis=diag, correction=corr)
        self.assertTrue(result["reviewed"])
        self.assertEqual(len(result["diagnosis"]), action_critic.MAX_FIELD_CHARS)
        self.assertEqual(len(result["correction"]), action_critic.MAX_FIELD_CHARS)
        self.assertEqual(action_critic.MAX_FIELD_CHARS, 500)
        self.assertTrue(result["diagnosis"].endswith("…"))
        self.assertTrue(result["correction"].endswith("…"))
        self.assertTrue(result["diagnosis"].startswith("诊诊诊"))
        self.assertTrue(result["correction"].startswith("纠纠纠"))
        json.dumps(result, ensure_ascii=False, allow_nan=False)

    def test_short_fields_are_not_truncated(self):
        result = self._result_for(
            verdict="wrong", diagnosis="点错了", correction="应点击保存按钮"
        )
        self.assertEqual(result["diagnosis"], "点错了")
        self.assertEqual(result["correction"], "应点击保存按钮")

    def test_non_string_fields_are_coerced_to_strings(self):
        result = self._result_for(
            verdict="wrong",
            diagnosis={"what": "点了打印", "why": "应为另存为"},
            correction=["关闭打印", "重新点另存为"],
        )
        self.assertTrue(result["reviewed"])
        self.assertIsInstance(result["diagnosis"], str)
        self.assertIsInstance(result["correction"], str)
        self.assertIn("点了打印", result["diagnosis"])
        self.assertIn("关闭打印", result["correction"])

        critic, _ = self.make(
            chat_response(
                json.dumps({"verdict": "ok", "confidence": 0.8, "diagnosis": None, "correction": 123})
            )
        )
        result2 = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertTrue(result2["reviewed"])
        self.assertEqual(result2["diagnosis"], "")
        self.assertEqual(result2["correction"], "123")

    def test_latency_is_non_negative_int_and_result_is_json_safe(self):
        critic, _ = self.make(chat_response(review_json()))
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertIsInstance(result["latency_ms"], int)
        self.assertGreaterEqual(result["latency_ms"], 0)
        json.dumps(result, ensure_ascii=False, allow_nan=False)


# --------------------------------------------------------------------------- #
# Fail-open transport / HTTP error handling
# --------------------------------------------------------------------------- #
class FailOpenTests(CriticTestCase):
    def test_http_non_2xx_fail_open_and_redacted(self):
        body = (
            "upstream exploded: Authorization: Bearer " + KEY + "; api_key=" + KEY
        )
        for status in (400, 401, 403, 429, 500, 502, 503):
            with self.subTest(status=status):
                response = FakeResponse(None, status_code=status, text=body)
                critic, _ = self.make(response)
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertResultShape(result)
                self.assertFalse(result["reviewed"])
                self.assertEqual(result["verdict"], "error")
                self.assertIn(f"HTTP {status}", result["error"])
                self.assertNotIn(KEY, result["error"])
                self.assertNotIn("Bearer sk-", result["error"])
                self.assertIn("***", result["error"])
                self.assertLessEqual(len(result["error"]), action_critic.MAX_ERROR_CHARS)
                self.assertFalse(is_suspect(result))
                self.assertEqual(result["diagnosis"], "")
                self.assertEqual(result["correction"], "")

    def test_http_error_json_body_is_flattened(self):
        payload = {"error": {"code": "rate_limit_exceeded", "message": "too many requests"}}
        response = FakeResponse(payload, status_code=429)
        critic, _ = self.make(response)
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertFalse(result["reviewed"])
        self.assertEqual(result["verdict"], "error")
        self.assertIn("HTTP 429", result["error"])
        self.assertIn("rate_limit_exceeded", result["error"])
        self.assertIn("too many requests", result["error"])

    def test_http_error_empty_body_still_reports_status(self):
        response = FakeResponse(None, status_code=500, text="")
        critic, _ = self.make(response)
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertEqual(result["verdict"], "error")
        self.assertFalse(result["reviewed"])
        self.assertIn("HTTP 500", result["error"])

    def test_timeout_exception_fails_open(self):
        for exc in (
            TimeoutError("read timed out"),
            action_critic_requests_timeout(),
            ConnectionError("connect timeout"),
            OSError("socket timeout"),
        ):
            with self.subTest(exc=type(exc).__name__):
                critic, _ = self.make(exc=exc)
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertResultShape(result)
                self.assertFalse(result["reviewed"])
                self.assertEqual(result["verdict"], "error")
                self.assertIn("timeout", result["error"].lower())
                self.assertFalse(is_suspect(result))

    def test_connection_and_unexpected_exceptions_fail_open_and_redact(self):
        class BoomError(RuntimeError):
            pass

        for exc, prefix in (
            (ConnectionError("connection reset; Authorization: Bearer " + KEY), "transport_error"),
            (BoomError("unexpected crash with key " + KEY), "transport_error"),
            (OSError("socket closed"), "transport_error"),
        ):
            with self.subTest(exc=type(exc).__name__):
                critic, _ = self.make(exc=exc)
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertResultShape(result)
                self.assertFalse(result["reviewed"])
                self.assertEqual(result["verdict"], "error")
                self.assertIn(prefix, result["error"])
                self.assertNotIn(KEY, result["error"])
                self.assertNotIn("Bearer sk-", result["error"])
                self.assertLessEqual(len(result["error"]), action_critic.MAX_ERROR_CHARS)
                self.assertFalse(is_suspect(result))

    def test_short_key_is_redacted_without_mangling_every_letter(self):
        critic = ActionCritic("k", transport=FakeTransport(exc=RuntimeError("bad key k")))
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertEqual(result["verdict"], "error")
        self.assertNotIn("key k", result["error"])
        self.assertIn("***", result["error"])
        self.assertIn("bad", result["error"])

    def test_unusable_transport_object_fails_open(self):
        critic = ActionCritic(KEY, transport=object())
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertResultShape(result)
        self.assertFalse(result["reviewed"])
        self.assertEqual(result["verdict"], "error")
        self.assertIn("invalid_transport", result["error"])
        self.assertFalse(is_suspect(result))

    def test_transport_returning_none_or_garbage_fails_open(self):
        for response in (None, 123, object()):
            with self.subTest(response=response):
                critic, _ = self.make(response)
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertResultShape(result)
                self.assertFalse(result["reviewed"])
                self.assertEqual(result["verdict"], "error")
                self.assertTrue(result["error"])

    def test_error_strings_are_bounded(self):
        long_text = "E" * 5000
        response = FakeResponse(None, status_code=500, text=long_text)
        critic, _ = self.make(response)
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertEqual(result["verdict"], "error")
        self.assertLessEqual(len(result["error"]), action_critic.MAX_ERROR_CHARS)

    def test_never_raises_across_many_bad_inputs(self):
        class BadResponse:
            @property
            def status_code(self):
                raise RuntimeError("status exploded")

            @property
            def text(self):
                raise RuntimeError("text exploded")

            def json(self):
                raise RuntimeError("json exploded")

        bad_things = [
            BadResponse(),
            FakeResponse({}, status_code=object()),
            FakeResponse({"choices": [{"message": {"content": 12345}}]}),
            FakeResponse({"choices": [{"message": {"content": ["x", {"bad": object()}]}}]}),
        ]
        for response in bad_things:
            with self.subTest(response=type(response).__name__):
                critic, _ = self.make(response)
                result = critic.review("目标", "visual_click", {}, {}, AFTER)
                self.assertResultShape(result)
                self.assertFalse(result["reviewed"])

        # Weird after_jpeg objects whose bytes()/length raises.
        class BadBytes(bytes):
            def __bytes__(self):
                raise RuntimeError("bytes exploded")

        critic, transport = self.make(chat_response(review_json()))
        result = critic.review("目标", "visual_click", {}, {}, BadBytes(b"abc"))
        self.assertResultShape(result)
        self.assertFalse(result["reviewed"])

        # Completely wrong argument types never escape as exceptions.
        for kwargs in (
            {"user_text": object(), "action_name": [], "args": 1, "result": "x"},
            {"user_text": _Evil(), "action_name": _Evil(), "args": _Evil(), "result": _Evil()},
        ):
            with self.subTest(kwargs=list(kwargs)):
                critic2, _ = self.make(chat_response(review_json()))
                result2 = critic2.review(after_jpeg=AFTER, **kwargs)
                self.assertResultShape(result2)


# --------------------------------------------------------------------------- #
# Transport injection
# --------------------------------------------------------------------------- #
class TransportTests(CriticTestCase):
    def test_callable_and_session_transports_work_identically(self):
        callable_transport = FakeTransport(chat_response(review_json(verdict="wrong", confidence=0.8)))
        session = FakeSession(chat_response(review_json(verdict="wrong", confidence=0.8)))
        for transport in (callable_transport, session):
            with self.subTest(transport=type(transport).__name__):
                critic = ActionCritic(KEY, transport=transport, timeout=4.0)
                result = critic.review("目标", "visual_click", {"target": "x"}, {"ok": True}, AFTER, BEFORE)
                self.assertTrue(result["reviewed"])
                self.assertEqual(result["verdict"], "wrong")
                self.assertEqual(len(transport.calls), 1)
                call = transport.calls[0]
                self.assertEqual(call["url"], critic.endpoint)
                self.assertEqual(call["headers"]["Authorization"], "Bearer " + KEY)
                self.assertEqual(call["timeout"], 4.0)
                self.assertEqual(call["json"]["model"], critic.model)
                self.assertIn("messages", call["json"])

    def test_session_transport_exception_fails_open(self):
        session = FakeSession(exc=TimeoutError("session timeout"))
        critic = ActionCritic(KEY, transport=session)
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertFalse(result["reviewed"])
        self.assertEqual(result["verdict"], "error")
        self.assertIn("timeout", result["error"].lower())
        self.assertEqual(len(session.calls), 1)

    def test_default_transport_uses_requests_post(self):
        response = chat_response(review_json(verdict="ok", confidence=0.9))
        with mock.patch("requests.post", return_value=response) as post:
            critic = ActionCritic(
                KEY, base_url="https://fake.invalid/v1", timeout=8.5
            )
            self.assertIsNone(critic.transport)
            result = critic.review("目标", "visual_click", {"target": "x"}, {"ok": True}, AFTER, BEFORE)
        self.assertTrue(result["reviewed"])
        self.assertEqual(result["verdict"], "ok")
        post.assert_called_once()
        args, kwargs = post.call_args
        self.assertEqual(args, ("https://fake.invalid/v1/chat/completions",))
        self.assertEqual(kwargs["timeout"], 8.5)
        self.assertEqual(kwargs["headers"]["Authorization"], "Bearer " + KEY)
        self.assertEqual(kwargs["json"]["model"], "qwen3.8-omni-flash")
        self.assertEqual(kwargs["json"]["temperature"], 0.1)
        self.assertEqual(kwargs["json"]["max_tokens"], 500)
        self.assertIs(kwargs["json"]["enable_thinking"], False)
        self.assertNotIn("stream", kwargs)

    def test_injected_transport_never_touches_requests(self):
        critic, transport = self.make(chat_response(review_json()))
        with mock.patch("requests.post", side_effect=AssertionError("real network attempted")):
            result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertTrue(result["reviewed"])
        self.assertEqual(len(transport.calls), 1)

    def test_default_transport_exception_fails_open(self):
        with mock.patch("requests.post", side_effect=ConnectionError("no network " + KEY)):
            critic = ActionCritic(KEY, base_url="https://fake.invalid/v1")
            result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertResultShape(result)
        self.assertFalse(result["reviewed"])
        self.assertEqual(result["verdict"], "error")
        self.assertNotIn(KEY, result["error"])

    def test_callable_object_with_post_is_preferred_as_callable(self):
        class Both:
            def __init__(self):
                self.called = []

            def __call__(self, url, **kwargs):
                self.called.append(("call", url))
                return chat_response(review_json())

            def post(self, url, **kwargs):
                self.called.append(("post", url))
                return chat_response(review_json())

        both = Both()
        critic = ActionCritic(KEY, transport=both)
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertTrue(result["reviewed"])
        self.assertEqual(both.called[0][0], "call")
        self.assertEqual(len(both.called), 1)

    def test_positional_payload_style_fake_transport_is_supported(self):
        """In-project fakes sometimes use (url, headers, payload, timeout)."""

        class PositionalTransport:
            def __init__(self):
                self.calls = []

            def __call__(self, url, headers, payload, timeout):
                self.calls.append(
                    {"url": url, "headers": headers, "payload": payload, "timeout": timeout}
                )
                return chat_response(review_json(verdict="wrong", confidence=0.7))

        class PayloadKeywordTransport:
            def __init__(self):
                self.calls = []

            def __call__(self, url, headers=None, payload=None, timeout=None):
                self.calls.append(
                    {"url": url, "headers": headers, "payload": payload, "timeout": timeout}
                )
                return chat_response(review_json(verdict="wrong", confidence=0.7))

        for transport in (PositionalTransport(), PayloadKeywordTransport()):
            with self.subTest(transport=type(transport).__name__):
                critic = ActionCritic(KEY, transport=transport, timeout=3.0)
                result = critic.review("目标", "visual_click", {"target": "x"}, {"ok": True}, AFTER, BEFORE)
                self.assertResultShape(result)
                self.assertTrue(result["reviewed"], result)
                self.assertEqual(result["verdict"], "wrong")
                self.assertEqual(len(transport.calls), 1)
                call = transport.calls[0]
                self.assertEqual(call["url"], critic.endpoint)
                self.assertEqual(call["headers"]["Authorization"], "Bearer " + KEY)
                self.assertIsInstance(call["payload"], dict)
                self.assertEqual(call["payload"]["model"], critic.model)
                self.assertEqual(call["payload"]["temperature"], 0.1)
                self.assertEqual(call["payload"]["max_tokens"], 500)
                self.assertIs(call["payload"]["enable_thinking"], False)
                self.assertEqual(call["timeout"], 3.0)

    def test_session_post_with_payload_style_is_supported(self):
        class PayloadSession:
            def __init__(self):
                self.calls = []

            def post(self, url, headers=None, payload=None, timeout=None):
                self.calls.append({"url": url, "payload": payload, "timeout": timeout})
                return chat_response(review_json(verdict="uncertain", confidence=0.4))

        session = PayloadSession()
        critic = ActionCritic(KEY, transport=session)
        result = critic.review("目标", "visual_click", {}, {}, AFTER)
        self.assertTrue(result["reviewed"])
        self.assertEqual(result["verdict"], "uncertain")
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(session.calls[0]["url"], critic.endpoint)
        self.assertEqual(session.calls[0]["payload"]["model"], critic.model)


# --------------------------------------------------------------------------- #
# is_suspect / result contract
# --------------------------------------------------------------------------- #
class IsSuspectTests(unittest.TestCase):
    def test_verdicts(self):
        self.assertTrue(is_suspect({"verdict": "wrong"}))
        self.assertTrue(is_suspect({"verdict": "uncertain"}))
        self.assertTrue(is_suspect({"verdict": " WRONG "}))
        self.assertTrue(is_suspect({"verdict": "Uncertain", "reviewed": False}))
        self.assertFalse(is_suspect({"verdict": "ok"}))
        self.assertFalse(is_suspect({"verdict": "skipped"}))
        self.assertFalse(is_suspect({"verdict": "error"}))
        self.assertFalse(is_suspect({"verdict": "wrongish"}))
        self.assertFalse(is_suspect({}))
        self.assertFalse(is_suspect({"verdict": None}))
        self.assertFalse(is_suspect({"verdict": 1}))
        self.assertFalse(is_suspect(None))
        self.assertFalse(is_suspect("wrong"))
        self.assertFalse(is_suspect(["wrong"]))
        self.assertFalse(is_suspect(True))

    def test_critic_static_helper_matches_module_function(self):
        for verdict in ("ok", "wrong", "uncertain", "skipped", "error", "junk", None):
            result = {"verdict": verdict}
            self.assertEqual(
                ActionCritic.is_suspect(result), is_suspect(result), verdict
            )

    def test_all_fail_open_results_are_not_suspect(self):
        transport = FakeTransport(exc=TimeoutError("boom"))
        critic = ActionCritic(KEY, transport=transport)
        self.assertFalse(is_suspect(critic.review("目标", "visual_click", {}, {}, AFTER)))
        disabled = ActionCritic(KEY, enabled=False, transport=FakeTransport())
        self.assertFalse(is_suspect(disabled.review("目标", "visual_click", {}, {}, AFTER)))
        malformed, _ = CriticTestCase.make(self, chat_response("not json"))
        self.assertFalse(is_suspect(malformed.review("目标", "visual_click", {}, {}, AFTER)))
        bad_http, _ = CriticTestCase.make(self, FakeResponse(None, status_code=500, text="boom"))
        self.assertFalse(is_suspect(bad_http.review("目标", "visual_click", {}, {}, AFTER)))


def _b64(data: bytes) -> str:
    import base64

    return base64.b64encode(data).decode("ascii")


def action_critic_requests_timeout():
    """A requests-like timeout exception (without requiring a live request)."""
    try:
        import requests

        return requests.exceptions.ReadTimeout("requests read timed out")
    except Exception:  # pragma: no cover - requests is available in the project venv
        class ReadTimeout(Exception):
            pass

        return ReadTimeout("read timed out")


if __name__ == "__main__":
    unittest.main()

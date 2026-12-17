"""SpeculativeGrounder / extract_target_guess 单测（全部离线 fake，不调用真实 API/GUI）。

运行（在 luozi 目录）：
    .\\.venv\\Scripts\\python.exe -m unittest tests.test_speculation -v
或：
    .\\.venv\\Scripts\\python.exe tests\\test_speculation.py
"""
from __future__ import annotations

import os
import sys
import threading
import time
import unittest
from pathlib import Path

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import speculation as sp  # noqa: E402
from speculation import (  # noqa: E402
    SpeculativeGrounder,
    extract_target_guess,
    is_speculation_enabled,
    normalize_target,
    target_matches,
)


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------
class FakeClock:
    """可注入的确定性时钟；sleep 会推进假时间，供后台 worker 的去抖循环使用。"""

    def __init__(self, start: float = 100.0) -> None:
        self.t = float(start)
        self._lock = threading.Lock()

    def __call__(self) -> float:
        with self._lock:
            return self.t

    def advance(self, dt: float) -> None:
        with self._lock:
            self.t += float(dt)

    def sleep(self, dt: float) -> None:
        self.advance(dt)


def make_frame(color: str = "white", size: tuple[int, int] = (320, 200)) -> Image.Image:
    return Image.new("RGB", size, color)


def wait_until(predicate, timeout: float = 3.0, interval: float = 0.004) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


class RecordingGrounder:
    """底层 grounder 替身：记录调用参数，可模拟延迟/失败/阻塞/抛异常。

    返回 dict 形态结果（与 vision_policy._parse_grounding 宽容适配兼容）。
    """

    name = "fake-grounder"
    backend = "fake-grounder"

    def __init__(
        self,
        *,
        clock=None,
        latency_s: float = 0.0,
        ok: bool = True,
        raise_exc: Exception | None = None,
        block_first: threading.Event | None = None,
    ) -> None:
        self.clock = clock
        self.latency_s = latency_s
        self.ok = ok
        self.raise_exc = raise_exc
        self.block_first = block_first
        self.calls: list[dict] = []
        self.entered = threading.Event()
        self._lock = threading.Lock()
        self.warmups: list[tuple] = []
        self.closed = 0

    def locate(
        self,
        frame,
        instruction,
        *,
        request_id=None,
        screen_origin=(0, 0),
        screen_size=None,
        frame_scale=(1.0, 1.0),
    ):
        with self._lock:
            idx = len(self.calls)
            self.calls.append(
                {
                    "frame": frame,
                    "instruction": instruction,
                    "request_id": request_id,
                    "screen_origin": tuple(screen_origin) if screen_origin is not None else None,
                    "screen_size": tuple(screen_size) if screen_size is not None else None,
                    "frame_scale": tuple(frame_scale) if frame_scale is not None else None,
                }
            )
        if idx == 0 and self.block_first is not None:
            self.entered.set()
            self.block_first.wait(5.0)
        if self.clock is not None and self.latency_s:
            self.clock.advance(self.latency_s)
        if self.raise_exc is not None:
            raise self.raise_exc
        if not self.ok:
            return {"ok": False, "error": "fake failure", "backend": self.backend, "request_id": request_id}
        return {
            "ok": True,
            "bbox": [10.0, 10.0, 50.0, 50.0],
            "center": [30.0, 30.0],
            "confidence": 0.91,
            "backend": self.backend,
            "coord_space": "frame_px",
            "latency_ms": self.latency_s * 1000.0,
            "request_id": request_id,
            "extra": {"base_marker": 1},
        }

    def warmup(self, *args, **kwargs):
        self.warmups.append((args, kwargs))
        return "warmed"

    def close(self):
        self.closed += 1


class _BaseSpecTest(unittest.TestCase):
    def setUp(self) -> None:
        # 清掉可能影响构造的 env，测试内部按需 patch。
        self._saved_env = {k: v for k, v in os.environ.items() if k.startswith("LUOZI_SPECULATION")}
        for k in list(os.environ):
            if k.startswith("LUOZI_SPECULATION"):
                os.environ.pop(k, None)

    def tearDown(self) -> None:
        for k in list(os.environ):
            if k.startswith("LUOZI_SPECULATION"):
                os.environ.pop(k, None)
        os.environ.update(self._saved_env)

    def make(
        self,
        grounder=None,
        *,
        frame=None,
        frame_provider=None,
        clock=None,
        **kwargs,
    ) -> SpeculativeGrounder:
        if grounder is None:
            grounder = RecordingGrounder(clock=clock)
        if frame_provider is None:
            latest = {"frame": frame if frame is not None else make_frame()}
            frame_provider = lambda: latest["frame"]  # noqa: E731
        if clock is not None and "sleep" not in kwargs:
            kwargs["sleep"] = clock.sleep
        if clock is None:
            # 不显式传 clock=None（那会覆盖默认 time.monotonic，worker 会因不可调用而退出）。
            wrap = SpeculativeGrounder(grounder, frame_provider=frame_provider, **kwargs)
        else:
            wrap = SpeculativeGrounder(grounder, frame_provider=frame_provider, clock=clock, **kwargs)
        self.addCleanup(self._safe_close, wrap)
        return wrap

    @staticmethod
    def _safe_close(wrap: SpeculativeGrounder) -> None:
        try:
            wrap.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 1. 提取器
# ---------------------------------------------------------------------------
class ExtractorTests(unittest.TestCase):
    def test_typical_chinese_commands(self):
        cases = {
            "请点击右侧的保存按钮": "右侧的保存按钮",
            "麻烦帮我点一下右上角的关闭按钮": "右上角的关闭按钮",
            "点击保存按钮": "保存按钮",
            "点击登录": "登录",
            "点击返回按钮": "返回按钮",
            "点击关闭按钮": "关闭按钮",
            "点击按钮": None,
            "点击那个按钮": None,
            "点击那个保存按钮": "保存按钮",
            "点击屏幕上的保存按钮": "保存按钮",
            "点击右侧的保存按钮旁边的取消按钮": "右侧的保存按钮旁边的取消按钮",
            "点击右边第二个保存按钮": "右边第二个保存按钮",
            "点击左上角的返回箭头": "左上角的返回箭头",
            "点击屏幕右上角的关闭按钮": "右上角的关闭按钮",
            "点击最左边的按钮": "最左边的按钮",
            "点击底部导航栏里的消息图标": "底部导航栏里的消息图标",
            "点击“保存”按钮": "保存按钮",
            "点一下 确认 按钮": "确认按钮",
            "帮我将右侧的保存按钮点一下": "右侧的保存按钮",
            "点击保存按钮吧": "保存按钮",
            "点击保存按钮。": "保存按钮",
            "点击保存按钮！": "保存按钮",
            "点击保存按钮？": "保存按钮",
            "点击第2个标签页": "第2个标签页",
            "点击红色的X": "红色的X",
            "点击确定": "确定",
            "点击下一步": "下一步",
            "点击切换开关": "切换开关",
            "点击最新消息": "最新消息",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(extract_target_guess(raw), expected)

    def test_too_short_or_meaningless_returns_none(self):
        for raw in [
            "",
            "   ",
            "。。。",
            "嗯",
            "嗯嗯",
            "啊",
            "那个",
            "这个",
            "的",
            "请",
            "点击",
            "点击一下",
            "点一下",
            "帮我看看",
            "好的",
            "点击它",
            "点击这里",
            "点击左边",
            "点击按钮",
            "点击那个",
            "屏幕",
            "屏幕上",
            "画面上",
            "画面中",
            "按钮",
            "数字",
            "颜色",
            "红色",
            "你好",
            "谢谢",
            "随便",
            "随意",
            "都行",
        ]:
            with self.subTest(raw=raw):
                self.assertIsNone(extract_target_guess(raw), f"{raw!r} 不应被当成目标")

    def test_incomplete_asr_fragments_are_rejected(self):
        # 来自 Qwen 连续流 trace 的真实 delta/stash 前缀：在目标名词出现前必须保持 None。
        for raw in [
            "屏",
            "屏。",
            "屏幕",
            "屏幕。",
            "屏幕上",
            "屏幕上最大",
            "屏幕上最大。",
            "屏幕上最大的",
            "画",
            "画。",
            "画面",
            "画面。",
            "画面中",
            "画面中左边",
            "画面中左边。",
            "画面中左边的",
        ]:
            with self.subTest(raw=raw):
                self.assertIsNone(extract_target_guess(raw), f"不完整片段 {raw!r} 不应触发预取")

    def test_trace_like_question_and_answer_format_tails(self):
        self.assertEqual(
            extract_target_guess("屏幕上最大的数字是多少？只回答数字。"),
            "最大的数字",
        )
        self.assertEqual(
            extract_target_guess("画面中左边的按钮是什么颜色？只回答颜色。"),
            "左边的按钮",
        )
        # 同样的目标在多次 delta 里保持稳定（句号/问句尾巴/答题格式变化不影响）。
        variants = [
            "屏幕上最大的数字",
            "屏幕上最大的数字是",
            "屏幕上最大的数字是。",
            "屏幕上最大的数字是多少",
            "屏幕上最大的数字是多少？只回答",
            "屏幕上最大的数字是多少？只回答。",
            "屏幕上最大的数字是多少？只回答数字。",
        ]
        self.assertEqual({extract_target_guess(x) for x in variants}, {"最大的数字"})
        self.assertEqual(extract_target_guess("画面上左边那个蓝色的按钮吧"), "左边那个蓝色的按钮")

    def test_closing_phrases_are_stripped(self):
        # lead 实测回归：planner 目标为 “右侧靶场窗口里的保存按钮”，收尾话术不能进 target。
        self.assertEqual(
            extract_target_guess("请点击右侧靶场窗口里的保存按钮，完成后结束。"),
            "右侧靶场窗口里的保存按钮",
        )
        self.assertEqual(
            extract_target_guess("请点击右侧靶场窗口里的保存按钮。完成后结束。"),
            "右侧靶场窗口里的保存按钮",
        )
        cases = {
            "请点击保存按钮，完成后结束": "保存按钮",
            "请点击保存按钮，完事后结束。": "保存按钮",
            "请点击保存按钮，然后结束": "保存按钮",
            "请点击保存按钮，做完后结束": "保存按钮",
            "请点击保存按钮，结束后": "保存按钮",
            "请点击保存按钮，完成后": "保存按钮",
            "请点击保存按钮，点击完成后结束。": "保存按钮",
            "请点击保存按钮，操作完成后结束。": "保存按钮",
            "请点击保存按钮，完成后点击确定。": "保存按钮",
            "请点击保存按钮，然后点击确定": "保存按钮",
            "先点击保存按钮，再点击确定": "保存按钮",
            "点击保存按钮并点击确定": "保存按钮",
            "帮我点一下右边那个绿色的确认按钮，好吗？": "右边那个绿色的确认按钮",
            "点击保存按钮，就行。": "保存按钮",
            "请点击保存按钮，完成。": "保存按钮",
            "点击保存按钮，然后": "保存按钮",
            # 不能误伤以“完成/结束/返回/关闭/打开”为标签的按钮。
            "点击完成按钮": "完成按钮",
            "点击结束按钮": "结束按钮",
            "点击完成": "完成",
            "点击结束": "结束",
            "点击返回按钮": "返回按钮",
            "点击关闭按钮": "关闭按钮",
            "点击打开按钮": "打开按钮",
            # 整句都是收尾话术 → 无目标。
            "点击完成后结束": None,
            "点击结束后": None,
            "点击完成后": None,
            "点击就行": None,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(extract_target_guess(raw), expected)

    def test_english_commands_and_questions(self):
        cases = {
            "Click the save button on the right": "save button on the right",
            "Please double-click the red button on the left.": "red button on the left",
            "Could you click the save button on the right?": "save button on the right",
            "Click on the Save button": "Save button",
            "I'd like you to click the cancel button": "cancel button",
            "Open the settings page for me": "settings page",
            "Tap the blue icon in the top right": "blue icon in the top right",
            "Where is the settings icon?": "settings icon",
            "What color is the button on the left? Only answer the color.": "button on the left",
            "What color is the button on the left": "button on the left",
            "OK, click the save button": "save button",
            "Click OK": "OK",
            "click the OK button": "OK button",
            "click finish": "finish",
            "Click Finish": "Finish",
            "click the Close button": "Close button",
            "click the save button and finish": "save button",
            "click the save button, then finish.": "save button",
            "click the save button and then click cancel": "save button",
            "click the save button, that's all": "save button",
            "click the save button when done": "save button",
            "click Save, then close it": "Save",
            "click on the link labeled Sign in": "link labeled Sign in",
            "click the button on the left": "button on the left",
            # 无具体目标/过短。
            "click on the button": None,
            "please click": None,
            "click it": None,
            "click": None,
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(extract_target_guess(raw), expected)

    def test_non_string_and_weird_inputs_are_safe(self):
        self.assertIsNone(extract_target_guess(None))
        self.assertIsNone(extract_target_guess(123))
        self.assertIsNone(extract_target_guess("..."))
        self.assertIsNone(extract_target_guess("\n\t"))
        # 不能抛异常
        for raw in ["？？？？", "的的的的的", "哈哈哈哈", "123", "!!!", "点击  ", " 点击"]:
            extract_target_guess(raw)

    def test_normalize_target_removes_generic_scene_prefix_and_actions(self):
        self.assertEqual(normalize_target("屏幕上最大的数字是多少？只回答数字。"), "最大的数字")
        self.assertEqual(normalize_target("画面中左边的按钮是什么颜色？只回答颜色。"), "左边的按钮")
        self.assertEqual(normalize_target("请点击右侧的保存按钮"), "右侧的保存按钮")
        self.assertEqual(normalize_target("click the Save button"), "savebutton")


# ---------------------------------------------------------------------------
# 2. 匹配闸门
# ---------------------------------------------------------------------------
class TargetMatchTests(unittest.TestCase):
    def test_same_or_near_targets_match(self):
        pairs = [
            ("右侧的保存按钮", "请点击右侧的保存按钮"),
            ("右侧的保存按钮", "点击右侧的保存按钮"),
            ("右侧靶场窗口里的保存按钮", "请点击右侧靶场窗口里的保存按钮，完成后结束。"),
            ("最大的数字", "屏幕上最大的数字是多少？只回答数字。"),
            ("最大的数字", "最大的数字"),
            ("左边的按钮", "左边按钮"),
            ("左边的按钮", "左侧的按钮"),
            ("右侧的保存按钮", "右边的保存按钮"),
            ("save button", "the save button"),
            ("save button", "click the save button"),
            ("save button on the right", "the save button on the right"),
            ("button on the left", "the button on the left"),
            ("左边按钮", "左边的按钮"),
            ("红色按钮", "红色的按钮"),
        ]
        for spec, final in pairs:
            with self.subTest(spec=spec, final=final):
                self.assertTrue(target_matches(spec, final))

    def test_different_targets_do_not_match(self):
        pairs = [
            ("保存按钮", "取消按钮"),
            ("保存按钮", "保存并关闭按钮"),
            ("保存按钮", "保存按钮旁边的取消按钮"),
            ("保存按钮", "保存按钮图标"),
            ("保存按钮", "点击保存按钮旁边的取消按钮"),
            ("红色按钮", "蓝色按钮"),
            ("左边的红色按钮", "右边的红色按钮"),
            ("左边的按钮", "右边的按钮"),
            ("上一步按钮", "下一步按钮"),
            ("确定按钮", "确定并关闭按钮"),
            ("下载按钮", "上传按钮"),
            ("save button", "cancel button"),
            ("save button", "save button on the right"),
            ("save button", "save button icon"),
            ("save button", "save and close button"),
            ("save button", "save button next to cancel button"),
            ("left button", "button on the left"),
            ("upload button", "download button"),
            ("delete button", "delete all button"),
            # 预取目标过短/泛化 → 不命中具体按钮。
            ("保存", "保存按钮"),
            ("保存按钮", "保存"),
        ]
        for spec, final in pairs:
            with self.subTest(spec=spec, final=final):
                self.assertFalse(target_matches(spec, final))

    def test_threshold_is_configurable(self):
        # “左侧的保存按钮” vs “右边的保存按钮”含位置冲突，任何阈值都不命中。
        self.assertFalse(target_matches("左侧的保存按钮", "右边的保存按钮", threshold=0.0))
        # 近义改写：合理阈值下命中。
        self.assertTrue(target_matches("save button on the right", "the save button on the right", threshold=0.72))
        # 完全相等永远命中（即使阈值极端）。
        self.assertTrue(target_matches("最大的数字", "最大的数字", threshold=1.5))


# ---------------------------------------------------------------------------
# 3. note_partial / 预取触发
# ---------------------------------------------------------------------------
class NotePartialTests(_BaseSpecTest):
    def test_note_partial_triggers_prefetch_before_speech_stopped(self):
        """模拟语音未结束：不完整片段不预取；目标完整后、speech_stopped 之前即已调用底层。"""
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock)
        latest = {"frame": make_frame()}
        wrap = self.make(grounder, frame_provider=lambda: latest["frame"], clock=clock, debounce_s=0.05)
        speech_stopped = {"value": False}

        # 说话前/说话中的不完整 delta（真实 trace 前缀）→ 不触发。
        for raw in ["屏", "屏幕", "屏幕上", "屏幕上最大", "屏幕上最大的"]:
            wrap.note_partial(raw)
        time.sleep(0.05)
        self.assertEqual(grounder.calls, [])
        self.assertFalse(speech_stopped["value"])
        self.assertEqual(wrap.snapshot()["attempts"], 0)

        # 目标第一次完整出现（“屏幕上最大的数字是” → “最大的数字”），此时语音尚未结束。
        self.assertTrue(wrap.note_partial("屏幕上最大的数字是"))
        self.assertTrue(
            wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1, timeout=2.0),
            "应在语音结束前就完成预取",
        )
        self.assertFalse(speech_stopped["value"], "预取发生在 speech_stopped 之前")
        self.assertEqual([c["instruction"] for c in grounder.calls], ["最大的数字"])
        # 目标之后的 delta（问句尾巴/答题格式）不应再发第二次。
        wrap.note_partial("屏幕上最大的数字是多少？只回答数字。")
        time.sleep(0.05)
        self.assertEqual(len(grounder.calls), 1)

        # 语音结束，最终指令到达 → 命中预取，底层只调用过一次。
        speech_stopped["value"] = True
        res = wrap.locate(latest["frame"], "请点击屏幕上最大的数字是多少？只回答数字。", request_id="vp-1")
        self.assertTrue(res["extra"]["speculative_hit"])
        self.assertEqual(res["extra"]["speculative_target"], "最大的数字")
        self.assertEqual(len(grounder.calls), 1)
        snap = wrap.snapshot()
        self.assertEqual((snap["attempts"], snap["hits"], snap["misses"]), (1, 1, 0))
        self.assertEqual(snap["hit_rate"], 1.0)

    def test_debounce_waits_before_prefetch(self):
        clock = FakeClock()
        gate = threading.Event()
        sleep_calls: list[float] = []

        def gated_sleep(dt: float) -> None:
            sleep_calls.append(dt)
            gate.wait(2.0)
            clock.advance(dt)

        grounder = RecordingGrounder(clock=clock)
        wrap = self.make(
            grounder,
            frame_provider=lambda: make_frame(),
            clock=clock,
            sleep=gated_sleep,
            debounce_s=0.18,
        )
        self.assertTrue(wrap.note_partial("请点击右侧的保存按钮"))
        self.assertTrue(wait_until(lambda: len(sleep_calls) > 0, timeout=1.0), "worker 应进入去抖等待")
        # 去抖时间未到：还没调用底层。
        self.assertEqual(wrap.snapshot()["attempts"], 0)
        self.assertEqual(grounder.calls, [])
        gate.set()
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1, timeout=1.5))
        self.assertEqual(len(grounder.calls), 1)
        # 单次 sleep 不超过 50ms 分片，总等待覆盖 0.18s（假时钟推进）。
        self.assertTrue(all(0 < dt <= 0.05 + 1e-9 for dt in sleep_calls))
        self.assertGreaterEqual(sum(sleep_calls), 0.18 - 1e-9)

    def test_same_target_refinement_does_not_reattempt(self):
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock)
        wrap = self.make(grounder, frame_provider=lambda: make_frame(), clock=clock, max_attempts=2)
        self.assertTrue(wrap.note_partial("请点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))
        # 同一目标的后续 delta（句号/收尾话术）→ 不新增 attempt。
        wrap.note_partial("请点击保存按钮。")
        wrap.note_partial("请点击保存按钮，完成后结束。")
        time.sleep(0.06)
        snap = wrap.snapshot()
        self.assertEqual(snap["attempts"], 1)
        self.assertEqual(snap["attempts_limited"], 0)
        self.assertEqual(snap["utterance"]["attempts"], 1)

    def test_target_change_within_utterance_can_attempt_twice(self):
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock)
        wrap = self.make(grounder, frame_provider=lambda: make_frame(), clock=clock, max_attempts=2)
        self.assertTrue(wrap.note_partial("请点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts"] == 1))
        # 同一句继续补充更具体的位置：目标变化足够大，允许第二次预取。
        self.assertTrue(wrap.note_partial("请点击保存按钮右边的取消按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts"] == 2))
        self.assertEqual(
            [c["instruction"] for c in grounder.calls],
            ["保存按钮", "保存按钮右边的取消按钮"],
        )

    def test_new_utterance_after_locate_resets_attempt_budget(self):
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock)
        latest = {"frame": make_frame()}
        wrap = self.make(grounder, frame_provider=lambda: latest["frame"], clock=clock, max_attempts=1)
        self.assertTrue(wrap.note_partial("请点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))
        res = wrap.locate(latest["frame"], "请点击保存按钮", request_id="vp-1")
        self.assertTrue(res["extra"]["speculative_hit"])
        # 新一句（不同目标）→ 新 utterance，预算重置，最多 1 次的新预算可用。
        self.assertTrue(wrap.note_partial("点击取消按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts"] == 2))
        self.assertEqual(wrap.snapshot()["utterance"]["attempts"], 1)
        res2 = wrap.locate(latest["frame"], "点击取消按钮", request_id="vp-2")
        self.assertTrue(res2["extra"]["speculative_hit"])
        self.assertEqual(res2["extra"]["speculative_target"], "取消按钮")
        self.assertEqual([c["instruction"] for c in grounder.calls], ["保存按钮", "取消按钮"])

    def test_note_partial_is_non_blocking_while_grounder_is_busy(self):
        block = threading.Event()
        grounder = RecordingGrounder(block_first=block)
        wrap = self.make(grounder, frame_provider=lambda: make_frame(), debounce_s=0.0, wait_for_inflight_s=2.0)
        try:
            started = time.perf_counter()
            self.assertTrue(wrap.note_partial("请点击保存按钮"))
            elapsed = time.perf_counter() - started
            self.assertLess(elapsed, 0.1, "note_partial 不应等待底层 grounder")
            self.assertTrue(grounder.entered.wait(2.0), "预取应进入底层 locate")
            # 第二次 note_partial 仍然不阻塞（底层正被阻塞）。
            started = time.perf_counter()
            wrap.note_partial("请点击保存按钮。")
            self.assertLess(time.perf_counter() - started, 0.1)
        finally:
            block.set()
            self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1, timeout=2.0))

    def test_reset_utterance_is_optional_explicit_boundary(self):
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock)
        wrap = self.make(grounder, frame_provider=lambda: make_frame(), clock=clock, max_attempts=1)
        self.assertTrue(wrap.note_partial("请点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))
        wrap.reset_utterance()
        snap = wrap.snapshot()
        self.assertEqual(snap["utterance"]["attempts"], 0)
        self.assertEqual(snap["cache"], [])
        self.assertTrue(wrap.note_partial("请点击保存按钮"))  # 同目标在新 utterance 可再次预取
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts"] == 2))


# ---------------------------------------------------------------------------
# 4. locate 命中 / 复用 / 回退
# ---------------------------------------------------------------------------
class LocateHitTests(_BaseSpecTest):
    def test_hit_same_and_near_instruction_reused_and_single_base_call(self):
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock, latency_s=0.4)
        latest = {"frame": make_frame()}
        wrap = self.make(grounder, frame_provider=lambda: latest["frame"], clock=clock, ttl_s=6.0, debounce_s=0.1)
        self.assertTrue(wrap.note_partial("请点击右侧的保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))
        self.assertEqual(len(grounder.calls), 1)

        # 1) 第一次最终定位（engine 的重复点击 guard locate）：相同指令 + 同一帧 → 命中。
        hit1 = wrap.locate(latest["frame"], "请点击右侧的保存按钮", request_id="vp-1")
        self.assertTrue(hit1["extra"]["speculative_hit"])
        self.assertEqual(hit1["extra"]["speculative_target"], "右侧的保存按钮")
        self.assertEqual(hit1["extra"]["speculative_reuse"], 0)
        self.assertEqual(hit1["request_id"], "vp-1")
        self.assertEqual(hit1["extra"]["speculative_request_id"], "luozi-spec-1")
        self.assertEqual(hit1["extra"]["base_marker"], 1)
        self.assertEqual(hit1["extra"]["speculative_original_latency_ms"], 400.0)
        self.assertEqual(hit1["center"], [30.0, 30.0])

        # 2) 紧接着 click 内部再次 locate（近似指令、同一帧）：复用缓存，不再调底层。
        hit2 = wrap.locate(latest["frame"], "点击右侧的保存按钮", request_id="vp-2")
        self.assertTrue(hit2["extra"]["speculative_hit"])
        self.assertEqual(hit2["extra"]["speculative_reuse"], 1)
        self.assertEqual(hit2["request_id"], "vp-2")
        self.assertIsNot(hit1, hit2)

        # 3) 再换一种近义说法，仍在 TTL/同帧 → 继续复用。
        hit3 = wrap.locate(latest["frame"], "右边的保存按钮", request_id="vp-3")
        self.assertTrue(hit3["extra"]["speculative_hit"])
        self.assertEqual(hit3["extra"]["speculative_reuse"], 2)

        self.assertEqual(len(grounder.calls), 1, "底层 grounder 只应被调用一次")
        snap = wrap.snapshot()
        self.assertEqual(snap["attempts"], 1)
        self.assertEqual(snap["hits"], 3)
        self.assertEqual(snap["reused_hits"], 2)
        self.assertEqual(snap["misses"], 0)
        self.assertEqual(snap["hit_rate"], 1.0)
        self.assertEqual(snap["used_attempts"], 1)
        self.assertEqual(snap["wasted_attempts"], 0)
        self.assertEqual(snap["base_calls_saved"], 3)
        # 第一次命中省下 400ms（假时钟模拟的底层耗时）；后两次复用也各算省下 400ms。
        self.assertEqual(snap["saved_ms_est"], 1200.0)
        # 命中后 TTL 内未过期、帧未变；locate 不会让缓存失效。
        self.assertEqual(snap["utterance"]["cached_ok"], 1)

    def test_different_instruction_falls_back(self):
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock, latency_s=0.2)
        latest = {"frame": make_frame()}
        wrap = self.make(grounder, frame_provider=lambda: latest["frame"], clock=clock)
        self.assertTrue(wrap.note_partial("请点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))

        res = wrap.locate(latest["frame"], "点击取消按钮", request_id="vp-final")
        self.assertFalse(res["extra"].get("speculative_hit", False))
        self.assertEqual(res["request_id"], "vp-final")
        self.assertEqual([c["instruction"] for c in grounder.calls], ["保存按钮", "点击取消按钮"])
        snap = wrap.snapshot()
        self.assertEqual((snap["attempts"], snap["hits"], snap["misses"]), (1, 0, 1))
        self.assertEqual(snap["hit_rate"], 0.0)
        self.assertEqual(snap["miss_reasons"], {"target_mismatch": 1})
        self.assertEqual(snap["wasted_attempts"], 1)

    def test_frame_changed_falls_back(self):
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock, latency_s=0.2)
        latest = {"frame": make_frame("white")}
        wrap = self.make(grounder, frame_provider=lambda: latest["frame"], clock=clock)
        self.assertTrue(wrap.note_partial("请点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))

        # 画面明显变化（白 → 黑）：即使目标文本相同也不能复用旧坐标。
        latest["frame"] = make_frame("black")
        res = wrap.locate(latest["frame"], "点击保存按钮", request_id="vp-final")
        self.assertFalse(res["extra"].get("speculative_hit", False))
        self.assertEqual(len(grounder.calls), 2)
        self.assertEqual(grounder.calls[1]["instruction"], "点击保存按钮")
        self.assertIs(grounder.calls[1]["frame"], latest["frame"], "回退应使用当前帧")
        snap = wrap.snapshot()
        self.assertEqual(snap["miss_reasons"], {"frame_changed": 1})
        self.assertEqual((snap["hits"], snap["misses"], snap["wasted_attempts"]), (0, 1, 1))

    def test_same_frame_different_object_still_hits(self):
        # engine 每次抓帧都是新的 PIL 对象；内容相同应视为同帧（不能靠对象身份）。
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock, latency_s=0.2)
        prefetched = make_frame("white")
        current = make_frame("white")
        wrap = self.make(grounder, frame_provider=lambda: prefetched, clock=clock)
        self.assertTrue(wrap.note_partial("点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))
        res = wrap.locate(current, "点击保存按钮")
        self.assertTrue(res["extra"]["speculative_hit"])
        self.assertEqual(len(grounder.calls), 1)

    def test_expired_result_falls_back(self):
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock, latency_s=0.2)
        latest = {"frame": make_frame()}
        wrap = self.make(grounder, frame_provider=lambda: latest["frame"], clock=clock, ttl_s=5.0)
        self.assertTrue(wrap.note_partial("点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))
        clock.advance(5.01)  # 超过 TTL；画面未变
        res = wrap.locate(latest["frame"], "点击保存按钮", request_id="vp-late")
        self.assertFalse(res["extra"].get("speculative_hit", False))
        self.assertEqual(len(grounder.calls), 2)
        self.assertEqual(wrap.snapshot()["miss_reasons"], {"expired": 1})

        # 边界：TTL 内（刚好 5s）仍可命中。
        clock2 = FakeClock()
        g2 = RecordingGrounder(clock=clock2, latency_s=0.2)
        f2 = make_frame()
        w2 = self.make(g2, frame_provider=lambda: f2, clock=clock2, ttl_s=5.0)
        w2.note_partial("点击保存按钮")
        self.assertTrue(wait_until(lambda: w2.snapshot()["attempts_ok"] == 1))
        clock2.advance(4.9)
        self.assertTrue(w2.locate(f2, "点击保存按钮")["extra"]["speculative_hit"])
        self.assertEqual(len(g2.calls), 1)

    def test_failed_result_falls_back(self):
        # 1) 底层返回 ok=False → 不缓存，回退。
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock, ok=False)
        latest = {"frame": make_frame()}
        wrap = self.make(grounder, frame_provider=lambda: latest["frame"], clock=clock)
        self.assertTrue(wrap.note_partial("点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_failed"] == 1))
        res = wrap.locate(latest["frame"], "点击保存按钮", request_id="vp-f")
        self.assertFalse(res.get("extra", {}).get("speculative_hit", False))
        self.assertEqual(len(grounder.calls), 2)
        snap = wrap.snapshot()
        self.assertEqual(snap["attempts_ok"], 0)
        self.assertEqual(snap["miss_reasons"], {"attempt_failed": 1})
        self.assertEqual(snap["cache"], [])

        # 2) 底层抛异常 → 预取失败被吞掉；最终 locate 回退并（这里 fake 仍抛）把异常交给上层。
        clock2 = FakeClock()
        g2 = RecordingGrounder(clock=clock2, raise_exc=RuntimeError("gpu oom"))
        latest2 = {"frame": make_frame()}
        w2 = self.make(g2, frame_provider=lambda: latest2["frame"], clock=clock2)
        self.assertTrue(w2.note_partial("点击保存按钮"))
        self.assertTrue(wait_until(lambda: w2.snapshot()["attempts_failed"] == 1))
        self.assertEqual(w2.snapshot()["cache"], [])
        with self.assertRaises(RuntimeError):
            w2.locate(latest2["frame"], "点击保存按钮")
        self.assertEqual(len(g2.calls), 2)

    def test_frame_provider_failure_skips_prefetch_then_falls_back(self):
        calls = {"n": 0}

        def bad_provider():
            calls["n"] += 1
            raise RuntimeError("capture failed")

        grounder = RecordingGrounder()
        wrap = self.make(grounder, frame_provider=bad_provider, debounce_s=0.0)
        self.assertTrue(wrap.note_partial("点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_skipped_no_frame"] == 1))
        snap = wrap.snapshot()
        self.assertEqual((snap["attempts"], snap["attempts_ok"], snap["attempts_failed"]), (0, 0, 0))
        self.assertEqual(grounder.calls, [], "取帧失败不应调用底层 grounder")
        res = wrap.locate(make_frame(), "点击保存按钮", request_id="vp-direct")
        self.assertFalse(res["extra"].get("speculative_hit", False))
        self.assertEqual(len(grounder.calls), 1)
        self.assertEqual(grounder.calls[0]["request_id"], "vp-direct")

    def test_no_frame_provider_never_prefetches(self):
        grounder = RecordingGrounder()
        wrap = SpeculativeGrounder(grounder, frame_provider=None, debounce_s=0.0)
        self.addCleanup(self._safe_close, wrap)
        self.assertTrue(wrap.note_partial("点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_skipped_no_frame"] == 1))
        self.assertEqual(grounder.calls, [])
        res = wrap.locate(make_frame(), "点击保存按钮")
        self.assertFalse(res["extra"].get("speculative_hit", False))
        self.assertEqual(len(grounder.calls), 1)

    def test_coordinate_kwargs_mismatch_falls_back_and_forwards(self):
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock, latency_s=0.2)
        latest = {"frame": make_frame()}
        wrap = self.make(grounder, frame_provider=lambda: latest["frame"], clock=clock)
        self.assertTrue(wrap.note_partial("点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))
        # 预取时用默认坐标元数据；最终 locate 带了不同的 screen_origin/screen_size/frame_scale。
        res = wrap.locate(
            latest["frame"],
            "点击保存按钮",
            request_id="vp-coord",
            screen_origin=(10, 20),
            screen_size=(1280, 800),
            frame_scale=(1.25, 1.25),
        )
        self.assertFalse(res["extra"].get("speculative_hit", False))
        self.assertEqual(len(grounder.calls), 2)
        final_call = grounder.calls[1]
        self.assertEqual(final_call["screen_origin"], (10, 20))
        self.assertEqual(final_call["screen_size"], (1280, 800))
        self.assertEqual(final_call["frame_scale"], (1.25, 1.25))
        self.assertEqual(final_call["request_id"], "vp-coord")
        self.assertEqual(wrap.snapshot()["miss_reasons"], {"coordinate_mismatch": 1})

    def test_prefetch_kwargs_are_forwarded_and_matching_final_hits(self):
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock, latency_s=0.2)
        latest = {"frame": make_frame(size=(640, 400))}
        wrap = self.make(
            grounder,
            frame_provider=lambda: latest["frame"],
            clock=clock,
            prefetch_kwargs={"screen_origin": (0, 0), "screen_size": (1280, 800), "frame_scale": (2.0, 2.0)},
        )
        self.assertTrue(wrap.note_partial("点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))
        pre = grounder.calls[0]
        self.assertEqual(pre["screen_origin"], (0, 0))
        self.assertEqual(pre["screen_size"], (1280, 800))
        self.assertEqual(pre["frame_scale"], (2.0, 2.0))
        res = wrap.locate(
            latest["frame"],
            "点击保存按钮",
            request_id="vp-same",
            screen_origin=(0, 0),
            screen_size=(1280, 800),
            frame_scale=(2.0, 2.0),
        )
        self.assertTrue(res["extra"]["speculative_hit"])
        self.assertEqual(len(grounder.calls), 1)


# ---------------------------------------------------------------------------
# 5. 在飞等待 / 超时
# ---------------------------------------------------------------------------
class InflightWaitTests(_BaseSpecTest):
    def test_inflight_wait_hit(self):
        block = threading.Event()
        grounder = RecordingGrounder(block_first=block)
        latest = {"frame": make_frame()}
        wrap = self.make(grounder, frame_provider=lambda: latest["frame"], debounce_s=0.0, wait_for_inflight_s=2.0)
        try:
            self.assertTrue(wrap.note_partial("请点击保存按钮"))
            self.assertTrue(grounder.entered.wait(2.0), "预取应进入底层 locate（当前被阻塞）")
            self.assertEqual(len(grounder.calls), 1)
            self.assertEqual(wrap.snapshot()["utterance"]["inflight"], 1)

            timer = threading.Timer(0.08, block.set)
            timer.start()
            t0 = time.perf_counter()
            res = wrap.locate(latest["frame"], "请点击保存按钮", request_id="vp-wait")
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            timer.join(timeout=1.0)

            self.assertTrue(res["extra"]["speculative_hit"], "等待在飞预取完成后应命中")
            self.assertEqual(res["extra"]["speculative_target"], "保存按钮")
            self.assertEqual(res["request_id"], "vp-wait")
            self.assertGreaterEqual(elapsed_ms, 40.0)
            self.assertLess(elapsed_ms, 1500.0)
            self.assertGreater(res["extra"]["speculative_waited_ms"], 0.0)
            self.assertEqual(len(grounder.calls), 1, "等待命中后不应再调底层")
            snap = wrap.snapshot()
            self.assertEqual((snap["hits"], snap["misses"], snap["waited_calls"]), (1, 0, 1))
            self.assertGreater(snap["waited_ms_est"], 0.0)
            self.assertEqual(snap["hit_rate"], 1.0)
            # 命中后缓存仍可复用（guard→click）。
            res2 = wrap.locate(latest["frame"], "点击保存按钮", request_id="vp-wait-2")
            self.assertTrue(res2["extra"]["speculative_hit"])
            self.assertEqual(res2["extra"]["speculative_reuse"], 1)
            self.assertEqual(len(grounder.calls), 1)
        finally:
            block.set()

    def test_inflight_wait_timeout_falls_back(self):
        block = threading.Event()
        grounder = RecordingGrounder(block_first=block)
        latest = {"frame": make_frame()}
        wrap = self.make(
            grounder,
            frame_provider=lambda: latest["frame"],
            debounce_s=0.0,
            wait_for_inflight_s=0.0,  # 不等待 → 立即回退
        )
        try:
            self.assertTrue(wrap.note_partial("请点击保存按钮"))
            self.assertTrue(grounder.entered.wait(2.0))
            t0 = time.perf_counter()
            res = wrap.locate(latest["frame"], "请点击保存按钮", request_id="vp-timeout")
            self.assertLess((time.perf_counter() - t0) * 1000.0, 150.0, "wait=0 应立即回退")
            self.assertFalse(res["extra"].get("speculative_hit", False))
            self.assertEqual(res["request_id"], "vp-timeout")
            # 第一次是阻塞中的预取；第二次是回退的最终定位（fake 只阻塞 idx==0，立即返回）。
            self.assertEqual(len(grounder.calls), 2)
            self.assertEqual(grounder.calls[1]["request_id"], "vp-timeout")
            snap = wrap.snapshot()
            self.assertEqual(snap["misses"], 1)
            self.assertEqual(snap["miss_reasons"], {"wait_timeout": 1})
            self.assertEqual(snap["hits"], 0)
            self.assertEqual(snap["waited_calls"], 1)
        finally:
            block.set()
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1, timeout=2.0))

    def test_inflight_target_mismatch_does_not_wait(self):
        block = threading.Event()
        grounder = RecordingGrounder(block_first=block)
        latest = {"frame": make_frame()}
        wrap = self.make(
            grounder,
            frame_provider=lambda: latest["frame"],
            debounce_s=0.0,
            wait_for_inflight_s=2.0,
        )
        try:
            self.assertTrue(wrap.note_partial("请点击保存按钮"))
            self.assertTrue(grounder.entered.wait(2.0))
            t0 = time.perf_counter()
            res = wrap.locate(latest["frame"], "点击取消按钮", request_id="vp-mismatch")
            elapsed = time.perf_counter() - t0
            self.assertLess(elapsed, 0.5, "目标不匹配的在飞预取不应被等待")
            self.assertFalse(res["extra"].get("speculative_hit", False))
            self.assertEqual(res["request_id"], "vp-mismatch")
            self.assertEqual(wrap.snapshot()["waited_calls"], 0)
            self.assertEqual(wrap.snapshot()["miss_reasons"], {"target_mismatch": 1})
            self.assertEqual(len(grounder.calls), 2)
        finally:
            block.set()
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1, timeout=2.0))


# ---------------------------------------------------------------------------
# 6. 限流 / 配置 / 关闭
# ---------------------------------------------------------------------------
class LimitsAndConfigTests(_BaseSpecTest):
    def test_max_attempts_per_utterance(self):
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock)
        wrap = self.make(grounder, frame_provider=lambda: make_frame(), clock=clock, max_attempts=2)
        # 同一 utterance（原始部分转写逐步增长），目标三次足够大地变化。
        self.assertTrue(wrap.note_partial("请点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts"] == 1))
        self.assertTrue(wrap.note_partial("请点击保存按钮右边的取消按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts"] == 2))
        third = wrap.note_partial("请点击保存按钮右边的取消按钮旁边的确定按钮")
        self.assertFalse(third, "超过 max_attempts 的新目标不应再调度")
        time.sleep(0.06)
        snap = wrap.snapshot()
        self.assertEqual(snap["attempts"], 2)
        self.assertEqual(snap["attempts_ok"], 2)
        self.assertEqual(snap["attempts_limited"], 1)
        self.assertEqual(
            [c["instruction"] for c in grounder.calls],
            ["保存按钮", "保存按钮右边的取消按钮"],
        )
        self.assertEqual(snap["params"]["max_attempts"], 2)

    def test_max_attempts_zero_disables_prefetch(self):
        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock)
        wrap = self.make(grounder, frame_provider=lambda: make_frame(), clock=clock, max_attempts=0)
        self.assertFalse(wrap.note_partial("点击保存按钮"))
        time.sleep(0.06)
        self.assertEqual(wrap.snapshot()["attempts"], 0)
        self.assertEqual(grounder.calls, [])
        res = wrap.locate(make_frame(), "点击保存按钮")
        self.assertFalse(res["extra"].get("speculative_hit", False))
        self.assertEqual(len(grounder.calls), 1)
        self.assertEqual(wrap.snapshot()["attempts_limited"], 1)

    def test_env_disabled_is_transparent_proxy_without_thread(self):
        os.environ["LUOZI_SPECULATION"] = "0"
        self.assertFalse(is_speculation_enabled())
        grounder = RecordingGrounder()
        frame = make_frame()
        wrap = SpeculativeGrounder(grounder, frame_provider=lambda: frame, debounce_s=0.0)
        self.addCleanup(self._safe_close, wrap)
        self.assertFalse(wrap.enabled)
        self.assertFalse(wrap.worker_alive, "禁用时不应启动后台线程")
        self.assertFalse(wrap.note_partial("请点击保存按钮"))
        time.sleep(0.05)
        self.assertEqual(grounder.calls, [])
        res = wrap.locate(frame, "请点击保存按钮", request_id="vp-direct", screen_origin=(0, 0), screen_size=None)
        self.assertFalse(res.get("extra", {}).get("speculative_hit", False))
        self.assertEqual(len(grounder.calls), 1)
        self.assertEqual(grounder.calls[0]["instruction"], "请点击保存按钮")
        self.assertEqual(grounder.calls[0]["request_id"], "vp-direct")
        snap = wrap.snapshot()
        self.assertFalse(snap["enabled"])
        self.assertEqual(snap["attempts"], 0)
        self.assertEqual(snap["hits"], 0)
        self.assertEqual(snap["misses"], 0)
        self.assertEqual(snap["hit_rate"], 0.0)
        self.assertEqual(snap["passthrough_calls"], 1)
        wrap.close()
        self.assertEqual(grounder.closed, 1)

    def test_explicit_disable_and_start_worker_false_are_transparent(self):
        for kwargs in ({"enabled": False}, {"start_worker": False}):
            with self.subTest(kwargs=kwargs):
                grounder = RecordingGrounder()
                frame = make_frame()
                wrap = SpeculativeGrounder(grounder, frame_provider=lambda: frame, **kwargs)
                try:
                    self.assertFalse(wrap.enabled)
                    self.assertFalse(wrap.worker_alive)
                    self.assertFalse(wrap.note_partial("请点击保存按钮"))
                    res = wrap.locate(frame, "请点击保存按钮", request_id="vp-x")
                    self.assertFalse(res.get("extra", {}).get("speculative_hit", False))
                    self.assertEqual(len(grounder.calls), 1)
                    self.assertEqual(wrap.snapshot()["attempts"], 0)
                finally:
                    wrap.close()
                self.assertEqual(grounder.closed, 1)

    def test_env_configuration_and_explicit_override(self):
        os.environ["LUOZI_SPECULATION"] = "1"
        os.environ["LUOZI_SPECULATION_MAX_ATTEMPTS"] = "1"
        os.environ["LUOZI_SPECULATION_DEBOUNCE_S"] = "0.05"
        os.environ["LUOZI_SPECULATION_TTL_S"] = "2.5"
        os.environ["LUOZI_SPECULATION_MATCH_THRESHOLD"] = "0.8"
        os.environ["LUOZI_SPECULATION_WAIT_S"] = "0.5"
        os.environ["LUOZI_SPECULATION_CHANGE_THRESHOLD"] = "0.9"
        os.environ["LUOZI_SPECULATION_UTTERANCE_GAP_S"] = "2.0"
        self.assertTrue(is_speculation_enabled())
        grounder = RecordingGrounder()
        wrap = SpeculativeGrounder(grounder, frame_provider=lambda: make_frame(), start_worker=False)
        try:
            self.assertEqual(wrap.max_attempts, 1)
            self.assertAlmostEqual(wrap.debounce_s, 0.05)
            self.assertAlmostEqual(wrap.ttl_s, 2.5)
            self.assertAlmostEqual(wrap.match_threshold, 0.8)
            self.assertAlmostEqual(wrap.wait_for_inflight_s, 0.5)
            self.assertAlmostEqual(wrap.target_change_threshold, 0.9)
            self.assertAlmostEqual(wrap.utterance_gap_s, 2.0)
        finally:
            wrap.close()
        # 显式参数优先于 env。
        wrap2 = SpeculativeGrounder(
            RecordingGrounder(),
            frame_provider=lambda: make_frame(),
            start_worker=False,
            max_attempts=4,
            ttl_s=9.0,
            debounce_s=0.3,
            wait_for_inflight_s=3.0,
        )
        try:
            self.assertEqual(wrap2.max_attempts, 4)
            self.assertAlmostEqual(wrap2.ttl_s, 9.0)
            self.assertAlmostEqual(wrap2.debounce_s, 0.3)
            self.assertAlmostEqual(wrap2.wait_for_inflight_s, 3.0)
            self.assertEqual(wrap2.snapshot()["params"]["max_attempts"], 4)
        finally:
            wrap2.close()
        for flag in ("false", "off", "no", "disabled", "0"):
            os.environ["LUOZI_SPECULATION"] = flag
            self.assertFalse(is_speculation_enabled(), flag)

    def test_invalid_env_values_fall_back_to_defaults(self):
        os.environ["LUOZI_SPECULATION_MAX_ATTEMPTS"] = "abc"
        os.environ["LUOZI_SPECULATION_TTL_S"] = "nan?"
        os.environ["LUOZI_SPECULATION_MATCH_THRESHOLD"] = "not-a-number"
        wrap = SpeculativeGrounder(RecordingGrounder(), frame_provider=lambda: make_frame(), start_worker=False)
        try:
            self.assertEqual(wrap.max_attempts, sp.DEFAULT_MAX_ATTEMPTS)
            self.assertAlmostEqual(wrap.ttl_s, sp.DEFAULT_TTL_S)
            self.assertAlmostEqual(wrap.match_threshold, 0.72)
        finally:
            wrap.close()

    def test_warmup_close_name_backend_and_idempotent_close(self):
        grounder = RecordingGrounder()
        wrap = SpeculativeGrounder(grounder, frame_provider=lambda: make_frame())
        self.assertEqual(wrap.name, "speculative(fake-grounder)")
        self.assertEqual(wrap.backend, "fake-grounder")
        self.assertEqual(wrap.warmup(True, run_inference=False), "warmed")
        self.assertEqual(grounder.warmups, [((True,), {"run_inference": False})])
        self.assertTrue(wrap.worker_alive)
        wrap.close()
        self.assertEqual(grounder.closed, 1)
        self.assertFalse(wrap.worker_alive)
        self.assertTrue(wrap.closed)
        wrap.close()  # 幂等
        self.assertEqual(grounder.closed, 1)
        snap = wrap.snapshot()
        self.assertTrue(snap["closed"])
        self.assertEqual(snap["attempts"], 0)
        # close 后 locate 仍透明回退到底层（不抛包装器错误）。
        res = wrap.locate(make_frame(), "点击保存按钮", request_id="after-close")
        self.assertEqual(res["request_id"], "after-close")
        self.assertEqual(len(grounder.calls), 1)
        self.assertFalse(res["extra"].get("speculative_hit", False))

    def test_snapshot_is_json_serializable_and_has_required_fields(self):
        import json

        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock, latency_s=0.25)
        latest = {"frame": make_frame()}
        wrap = self.make(grounder, frame_provider=lambda: latest["frame"], clock=clock)
        self.assertTrue(wrap.note_partial("请点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))
        self.assertTrue(wrap.locate(latest["frame"], "请点击保存按钮")["extra"]["speculative_hit"])
        snap = wrap.snapshot()
        json.dumps(snap, ensure_ascii=False)  # 必须可 JSON 序列化
        for key in (
            "enabled", "active", "closed", "worker_alive", "attempts", "attempts_ok",
            "attempts_failed", "attempts_limited", "hits", "misses", "hit_rate",
            "reused_hits", "base_calls_saved", "waited_ms_est", "waited_calls",
            "saved_ms_est", "partials_received", "partials_accepted", "miss_reasons",
            "utterance", "cache", "params",
        ):
            self.assertIn(key, snap)
        self.assertEqual(snap["attempts"], 1)
        self.assertEqual(snap["hits"], 1)
        self.assertEqual(snap["misses"], 0)
        self.assertEqual(snap["hit_rate"], 1.0)
        self.assertEqual(snap["attempts_ok"], 1)
        self.assertEqual(snap["cache"][0]["target"], "保存按钮")
        self.assertEqual(snap["cache"][0]["status"], "ok")
        self.assertEqual(snap["cache"][0]["hits"], 1)
        self.assertGreater(snap["saved_ms_est"], 0.0)


# ---------------------------------------------------------------------------
# 7. 与 vision_policy / grounding 契约的兼容
# ---------------------------------------------------------------------------
class IntegrationCompatibilityTests(_BaseSpecTest):
    def test_grounding_hit_is_copied_and_annotated(self):
        from vision_policy import GroundingHit

        clock = FakeClock()

        class HitGrounder(RecordingGrounder):
            def locate(self, frame, instruction, *, request_id=None, **kwargs):
                self.calls.append({"instruction": instruction, "request_id": request_id, "kwargs": kwargs})
                if self.clock is not None:
                    self.clock.advance(self.latency_s)
                return GroundingHit(
                    ok=True,
                    bbox=(10.0, 10.0, 50.0, 50.0),
                    center=(30.0, 30.0),
                    confidence=0.9,
                    backend="hit",
                    latency_ms=int(self.latency_s * 1000),
                    request_id=request_id,
                    extra={"base_marker": 7},
                )

        grounder = HitGrounder(clock=clock, latency_s=1.2)
        frame = make_frame()
        wrap = self.make(grounder, frame_provider=lambda: frame, clock=clock)
        self.assertTrue(wrap.note_partial("请点击右侧的保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))

        hit1 = wrap.locate(frame, "请点击右侧的保存按钮", request_id="vp-1")
        self.assertIsInstance(hit1, GroundingHit)
        self.assertTrue(hit1.ok)
        self.assertEqual(hit1.center, (30.0, 30.0))
        self.assertTrue(hit1.extra["speculative_hit"])
        self.assertEqual(hit1.extra["base_marker"], 7, "底层 extra 必须保留")
        self.assertEqual(hit1.extra["speculative_original_latency_ms"], 1200.0)
        self.assertEqual(hit1.request_id, "vp-1")
        self.assertLess(hit1.latency_ms, 50.0)

        hit2 = wrap.locate(frame, "点击右侧的保存按钮", request_id="vp-2")
        self.assertIsNot(hit1, hit2)
        self.assertEqual(hit2.extra["speculative_reuse"], 1)
        self.assertEqual(hit2.request_id, "vp-2")
        self.assertEqual(hit1.extra["speculative_reuse"], 0, "先前返回的副本不应被后续复用修改")
        self.assertEqual(len(grounder.calls), 1)

    def test_grounding_result_slots_object_is_copied_not_mutated(self):
        from grounding.base import GroundingResult

        clock = FakeClock()

        class ResultGrounder:
            name = "result"
            backend = "result"

            def __init__(self):
                self.calls = 0
                self.last = None

            def locate(self, frame, instruction, *, request_id=None, **kwargs):
                self.calls += 1
                clock.advance(0.4321)
                self.last = GroundingResult(
                    ok=True,
                    x=30.0,
                    y=30.0,
                    bbox=(10.0, 10.0, 50.0, 50.0),
                    confidence=0.88,
                    backend="result",
                    latency_ms=432.1,
                    target=instruction,
                    request_id=request_id,
                    extra={"base_marker": 2},
                )
                return self.last

            def close(self):
                pass

        grounder = ResultGrounder()
        frame = make_frame()
        wrap = self.make(grounder, frame_provider=lambda: frame, clock=clock)
        self.assertTrue(wrap.note_partial("点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))
        res = wrap.locate(frame, "点击保存按钮", request_id="vp-r")
        self.assertIsInstance(res, GroundingResult)
        self.assertIsNot(res, grounder.last)
        self.assertTrue(res.extra["speculative_hit"])
        self.assertEqual(res.extra["base_marker"], 2)
        self.assertEqual(res.request_id, "vp-r")
        self.assertEqual(res.latency_ms, 0.0)
        # 原始结果对象未被污染（缓存/其他调用方安全）。
        self.assertEqual(grounder.last.extra, {"base_marker": 2})
        self.assertEqual(grounder.last.latency_ms, 432.1)
        self.assertEqual(grounder.last.request_id, "luozi-spec-1")
        self.assertEqual(grounder.calls, 1)

    def test_call_grounder_keyword_dispatch_and_fast_pointer_guard_plus_click(self):
        from vision_policy import FastVisualPointer, _call_grounder

        clock = FakeClock()
        grounder = RecordingGrounder(clock=clock, latency_s=0.3)
        frame = make_frame()
        wrap = self.make(grounder, frame_provider=lambda: frame, clock=clock)
        self.assertTrue(wrap.note_partial("请点击右侧的保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))

        # 1) vision_policy._call_grounder 的关键字映射分支：必须把 request_id/screen_origin 传进包装器。
        raw = _call_grounder(
            wrap,
            frame,
            "请点击右侧的保存按钮",
            request_id="vp-guard",
            screen_origin=(0, 0),
            screen_size=None,
            frame_scale=None,
        )
        self.assertTrue(raw["extra"]["speculative_hit"])
        self.assertEqual(raw["request_id"], "vp-guard")
        self.assertEqual(grounder.calls[0]["screen_origin"], (0, 0))
        self.assertEqual(grounder.calls[0]["request_id"], "luozi-spec-1")

        # 2) 真实 FastVisualPointer（fake executor）：guard locate + click 内部 locate 共用一次预取。
        events: list[tuple] = []

        class FakeExecutor:
            def run(self, name, args, abort=None):
                events.append((name, dict(args)))
                return {"ok": True}

        pointer = FastVisualPointer(
            wrap,
            FakeExecutor(),
            frame_provider=lambda: frame,
            sleep=lambda _s: None,
            preview=False,
            verify="none",
            confidence_threshold=0.7,
            max_attempts=1,
        )
        hit = pointer.locate(frame, "请点击右侧的保存按钮")
        self.assertTrue(hit.ok)
        self.assertEqual(hit.center, (30.0, 30.0))
        self.assertTrue(hit.extra["speculative_hit"])
        self.assertEqual(hit.request_id, "vp-00001")
        pr = pointer.click(frame, "请点击右侧的保存按钮", verify="none")
        self.assertTrue(pr.ok)
        self.assertTrue(pr.executed)
        self.assertTrue(pr.clicked)
        self.assertEqual(pr.center, (30.0, 30.0))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0][0], "click")
        self.assertEqual(len(grounder.calls), 1, "guard + click 只应触发一次底层预取，不应重跑 grounder")
        snap = wrap.snapshot()
        self.assertEqual(snap["attempts"], 1)
        # 本测试里：直接 _call_grounder 1 次 + pointer.locate 1 次 + pointer.click 内部 1 次 = 3 次命中。
        self.assertEqual(snap["hits"], 3)
        self.assertEqual(snap["reused_hits"], 2)
        self.assertEqual(snap["misses"], 0)
        self.assertEqual(snap["hit_rate"], 1.0)
        self.assertEqual(snap["base_calls_saved"], 3)

    def test_signature_filtering_for_minimal_base_locate(self):
        class MinimalGrounder:
            def __init__(self):
                self.calls = []

            def locate(self, frame, instruction):  # 不接受任何 extra kwargs
                self.calls.append(instruction)
                return {"ok": True, "center": [30.0, 30.0], "bbox": [10.0, 10.0, 50.0, 50.0],
                        "confidence": 0.9, "coord_space": "frame_px", "backend": "minimal"}

        grounder = MinimalGrounder()
        frame = make_frame()
        wrap = self.make(grounder, frame_provider=lambda: frame, debounce_s=0.01)
        self.assertTrue(wrap.note_partial("点击保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))
        res = wrap.locate(frame, "点击保存按钮", request_id="vp-min", screen_origin=(0, 0))
        self.assertTrue(res["extra"]["speculative_hit"])
        self.assertEqual(grounder.calls, ["保存按钮"])
        # 回退路径同签名兼容（不传 request_id 等未声明参数）。
        res2 = wrap.locate(frame, "点击取消按钮", request_id="vp-min-2", screen_origin=(0, 0))
        self.assertFalse(res2.get("extra", {}).get("speculative_hit", False))
        self.assertEqual(grounder.calls, ["保存按钮", "点击取消按钮"])

    def test_ground_only_grounder_is_adapted(self):
        class GroundOnly:
            name = "ground-only"
            backend = "ground-only"

            def __init__(self):
                self.requests = []
                self.closed = 0

            def ground(self, request):
                self.requests.append(request)
                return {
                    "ok": True,
                    "point": [30.0, 30.0],
                    "bbox": [10.0, 10.0, 50.0, 50.0],
                    "confidence": 0.9,
                    "coord_space": "frame_px",
                    "backend": "ground-only",
                }

            def close(self):
                self.closed += 1

        grounder = GroundOnly()
        frame = make_frame()
        wrap = self.make(grounder, frame_provider=lambda: frame, debounce_s=0.01)
        self.assertTrue(wrap.note_partial("请点击右侧的保存按钮"))
        self.assertTrue(wait_until(lambda: wrap.snapshot()["attempts_ok"] == 1))
        self.assertEqual(len(grounder.requests), 1)
        self.assertEqual(grounder.requests[0].instruction, "右侧的保存按钮")
        res = wrap.locate(frame, "请点击右侧的保存按钮", request_id="vp-g")
        self.assertTrue(res["extra"]["speculative_hit"])
        self.assertEqual(res["request_id"], "vp-g")
        self.assertEqual(len(grounder.requests), 1)
        wrap.close()
        self.assertEqual(grounder.closed, 1)

    def test_no_ground_priority_issue_wrapper_has_no_ground_method(self):
        # vision_policy._call_grounder 会优先找 .ground；包装器必须只暴露 locate。
        wrap = SpeculativeGrounder(RecordingGrounder(), frame_provider=lambda: make_frame(), start_worker=False)
        try:
            self.assertFalse(hasattr(wrap, "ground"))
            self.assertTrue(callable(wrap.locate))
            self.assertTrue(callable(wrap.warmup))
            self.assertTrue(callable(wrap.close))
        finally:
            wrap.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)

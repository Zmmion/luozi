"""落子 v2.0 纯视觉快慢双模型核心的单测（unittest，无 pytest 依赖）。

运行（在 luozi 目录下）::

D:\\APP\\deepseek\\许愿池\\luozi\\.venv\\Scripts\\python.exe -m unittest discover -s tests -p "test_vision_policy.py" -v

或直接::

D:\\APP\\deepseek\\许愿池\\luozi\\.venv\\Scripts\\python.exe tests\\test_vision_policy.py -v

覆盖：
* 快眼：grounder 命中、预览 → click_here、无预览 → click、归一化坐标映射、
  0..1000 / 0..1 / 整屏物理像素 / 帧像素空间、坐标裁剪与越界拒绝、
  低置信度/缺失置信度不点击（仅预览）、第一次失败重试一次、两次失败安全停止、
  点击执行器失败重试、点击后新帧验证（整帧 & 小控件局部变化）、
  无可见变化不自动重复点击、预览确认（confirm_preview）、拖拽、取消。
* 纯视觉 Prompt：工具 schema 仅 visual_click 可给 approx_point 粗略视觉候选、
  仍禁 x/y/bbox 等坐标参数；禁止 OCR/UIA/TTS、打断/撤销占位。
* 慢脑决策规范化与工具参数校验（忽略 planner 坐标、非法工具安全拒绝）。
* PureVisionAgent：完整点击任务、短工具序列、键盘/滚动/拖拽、失败安全停止、
  低置信度需要澄清、未验证点击回执后慢脑修正、finish 验收（verifier / 画面证据 /
  拒绝后修正 / 拒绝耗尽 / 如实报告失败 / ask_user）、max_steps、打断与撤销占位。

所有测试均使用 fake grounder / fake executor / fake frames，不触碰真实鼠标键盘、
不联网、不需要 GPU，也不导入旧 engine.py / qwen_client.py。
"""

from __future__ import annotations

import json
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from PIL import Image  # noqa: E402
import numpy as np  # noqa: E402

import vision_policy as vp  # noqa: E402
import vision_prompt as vprompt  # noqa: E402
from vision_policy import (  # noqa: E402
    DEFAULT_CHANGE_THRESHOLDS,
    DecisionError,
    FastVisualPointer,
    PointerResult,
    PureVisionAgent,
    frame_change,
    frame_size,
    is_visual_change,
    normalize_planner_decision,
    validate_step,
)

try:  # grounding.base 由 gui-grounder 提供；缺失时契约组测试自动跳过。
    from grounding.base import GroundingResult  # type: ignore
except Exception:  # pragma: no cover
    GroundingResult = None  # type: ignore


# ---------------------------------------------------------------------------
# Fakes / 测试夹具
# ---------------------------------------------------------------------------
def make_frame(color=(30, 60, 90), size=(1024, 640)):
    """纯色 PIL 帧；颜色/尺寸即测试里的“屏幕状态”。"""
    return Image.new("RGB", size, color)


class FakeClock:
    """确定性计时器：每次读取前进 5ms。"""

    def __init__(self, step: float = 0.005):
        self.t = 0.0
        self.step = step

    def __call__(self) -> float:
        self.t += self.step
        return self.t


class SleepRecorder:
    """注入 sleep：记录调用而不真正等待。"""

    def __init__(self):
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


class FakeFrames:
    """可变“屏幕”：current 即 frame_provider 返回的最新帧。"""

    def __init__(self, frame):
        self.current = frame
        self.calls = 0

    def next(self):
        self.calls += 1
        return self.current

    def set(self, frame) -> None:
        self.current = frame


class FakeExecutor:
    """假执行器：记录 (name, args)；由 on_action 决定是否推进画面/失败。"""

    def __init__(self, on_action=None):
        self.calls: list[dict] = []
        self.on_action = on_action

    @property
    def names(self) -> list[str]:
        return [c["name"] for c in self.calls]

    def args_for(self, name: str) -> list[dict]:
        return [c["args"] for c in self.calls if c["name"] == name]

    def run(self, name, args, abort=None):
        self.calls.append({"name": name, "args": dict(args)})
        if self.on_action is not None:
            out = self.on_action(name, dict(args))
            if out is not None:
                return out
        return {"ok": True, "detail": f"{name} ok"}


class ScriptedGrounder:
    """``locate(frame, instruction)`` 形态的 grounder；按脚本返回 dict / 抛异常。"""

    def __init__(self, results=None, *, default=None):
        self.results = list(results or [])
        self.default = default
        self.calls: list[dict] = []

    def locate(self, frame, instruction):
        self.calls.append({"frame": frame, "instruction": instruction})
        if self.results:
            item = self.results.pop(0)
        elif self.default is not None:
            item = self.default
        else:
            raise AssertionError("ScriptedGrounder: no scripted result left")
        if callable(item) and not isinstance(item, BaseException):
            item = item(frame, instruction)
        if isinstance(item, BaseException):
            raise item
        return item

    @property
    def instructions(self) -> list[str]:
        return [c["instruction"] for c in self.calls]


class ContractGrounder:
    """实现 grounding.base.Grounder 的 fake：``ground(request)``，返回整屏物理像素。"""

    def __init__(self, specs):
        self.specs = list(specs)
        self.requests: list = []

    def ground(self, request):
        self.requests.append(request)
        spec = self.specs.pop(0) if self.specs else None
        if isinstance(spec, BaseException):
            raise spec
        if isinstance(spec, GroundingResult):
            return spec
        if spec is None:
            return GroundingResult.failure("no target", target=request.instruction, backend="fake")
        x, y, bbox, conf = spec
        return GroundingResult(
            ok=True, x=x, y=y, bbox=bbox, confidence=conf,
            backend="fake:contract", latency_ms=7.5, target=request.instruction,
        )


class FakePlanner:
    """慢脑 fake：按脚本依次返回决策；脚本项可为 dict / callable(ctx) / 异常。"""

    def __init__(self, script=None, verifier=None):
        self.script = list(script or [])
        self.calls: list = []
        if verifier is not None:
            self.verify_finish = verifier

    def decide(self, ctx):
        self.calls.append(ctx)
        if not self.script:
            raise AssertionError("FakePlanner: script exhausted")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            return item(ctx)
        return item


def hit(bbox=(400, 280, 624, 360), confidence=0.9, **extra):
    """常用命中 dict（帧像素 bbox，中心 (512, 320) → 归一化 (500, 500)）。"""
    out = {"ok": True, "bbox": list(bbox), "confidence": confidence, "coord_space": "frame_px"}
    out.update(extra)
    return out


class AgentHarness:
    """组装 FakePlanner + FakeGrounder + FakeExecutor + FakeFrames + Agent。"""

    def __init__(
        self,
        planner,
        *,
        before=None,
        after=None,
        frames=None,
        grounder=None,
        executor=None,
        on_action=None,
        verifier=None,
        **agent_kwargs,
    ):
        if before is None:
            before = frames.current if frames is not None else make_frame((30, 60, 90))
        self.before = before
        self.after = after if after is not None else make_frame((220, 150, 40))
        self.frames = frames if frames is not None else FakeFrames(self.before)
        if executor is None:
            executor = FakeExecutor(on_action if on_action is not None else self._change_on_action)
        self.executor = executor
        self.grounder = grounder if grounder is not None else ScriptedGrounder()
        self.planner = planner
        self.sleep = SleepRecorder()
        self.clock = FakeClock()
        self.agent = PureVisionAgent(
            planner,
            grounder=self.grounder,
            executor=self.executor,
            frame_provider=self.frames.next,
            sleep=self.sleep,
            clock=self.clock,
            finish_verifier=verifier,
            **agent_kwargs,
        )

    def _change_on_action(self, name, args):
        if name in {"click_here", "click", "drag", "type_text", "press_key", "scroll"}:
            self.frames.set(self.after)
            return {"ok": True, "detail": f"{name} changed screen"}
        return None


# ---------------------------------------------------------------------------
# 快眼：命中 / 预览 / 验证
# ---------------------------------------------------------------------------
class PointerHitTests(unittest.TestCase):
    def _pointer(self, grounder, executor, frames, **kwargs):
        self.sleep = SleepRecorder()
        self.clock = FakeClock()
        return FastVisualPointer(
            grounder, executor, frame_provider=frames.next,
            sleep=self.sleep, clock=self.clock, **kwargs,
        )

    def test_click_hit_preview_click_here_and_verify(self):
        before = make_frame((30, 60, 90))
        after = make_frame((200, 150, 40))
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([hit(confidence=0.92)])

        def on_action(name, args):
            if name == "click_here":
                frames.set(after)
                return {"ok": True, "detail": "clicked"}
            return None

        executor = FakeExecutor(on_action)
        pointer = self._pointer(grounder, executor, frames, confidence_threshold=0.6)
        target = "对话框右下角的蓝色保存按钮"
        result = pointer.click(before, target)

        self.assertIsInstance(result, PointerResult)
        self.assertTrue(result.ok)
        self.assertTrue(result.clicked)
        self.assertTrue(result.executed)
        self.assertTrue(result.previewed)
        self.assertTrue(result.verified)
        self.assertFalse(result.cancelled)
        self.assertEqual(result.reason, "ok")
        self.assertEqual(result.attempts, 1)
        self.assertEqual(result.clicked_count, 1)
        self.assertEqual(result.target, target)
        self.assertEqual(result.bbox, (400.0, 280.0, 624.0, 360.0))
        self.assertEqual(result.center, (512.0, 320.0))
        self.assertEqual(result.center_norm, (500.0, 500.0))
        self.assertEqual(result.confidence, 0.92)
        self.assertIsInstance(result.latency_ms, int)
        self.assertGreaterEqual(result.latency_ms, 0)
        self.assertIsNotNone(result.change)
        self.assertGreater(result.change.mean_diff, 1.0)

        # 先 mouse_move 预览（0..1000 归一化坐标），再 click_here（不带坐标）
        self.assertEqual(executor.names, ["mouse_move", "click_here"])
        self.assertEqual(executor.calls[0]["args"], {"x": 500.0, "y": 500.0})
        self.assertEqual(executor.calls[1]["args"], {"button": "left", "clicks": 1})
        # 预览等待 + 点击后等待新帧
        self.assertEqual(self.sleep.calls, [0.05, 0.25])
        # grounder 收到的是当前帧与自然语言目标
        self.assertEqual(len(grounder.calls), 1)
        self.assertIs(grounder.calls[0]["frame"], before)
        self.assertEqual(grounder.calls[0]["instruction"], target)
        # 诊断记录
        rec = result.attempt_log[0]
        self.assertTrue(rec.clicked)
        self.assertTrue(rec.verified)
        self.assertEqual(rec.reason, "ok")
        # 可 JSON 序列化（遥测）
        blob = json.dumps(result.to_dict(), ensure_ascii=False)
        self.assertIn("保存按钮", blob)  # target 文本被保留

    def test_click_without_preview_uses_normalized_click_coordinates(self):
        before = make_frame()
        after = make_frame((10, 200, 10))
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([hit(confidence=0.9)])

        def on_action(name, args):
            if name == "click":
                frames.set(after)
                return {"ok": True, "detail": "clicked"}
            return None

        executor = FakeExecutor(on_action)
        pointer = self._pointer(grounder, executor, frames, preview=False)
        result = pointer.click(before, "保存", clicks=2, button="right")

        self.assertTrue(result.ok)
        self.assertTrue(result.verified)
        self.assertFalse(result.previewed)
        self.assertEqual(executor.names, ["click"])
        self.assertEqual(
            executor.calls[0]["args"],
            {"x": 500.0, "y": 500.0, "button": "right", "clicks": 2},
        )
        # 没有预览，只有点击后的 settle 等待
        self.assertEqual(self.sleep.calls, [0.25])

    def test_click_without_frame_provider_is_unverified(self):
        grounder = ScriptedGrounder([hit(confidence=0.9)])
        executor = FakeExecutor()
        pointer = FastVisualPointer(
            grounder, executor, sleep=SleepRecorder(), clock=FakeClock(),
            preview=False, verify="change",
        )
        result = pointer.click(make_frame(), "保存")
        self.assertTrue(result.ok)
        self.assertTrue(result.clicked)
        self.assertFalse(result.verified)
        self.assertEqual(result.reason, "clicked_unverified")
        self.assertEqual(executor.names, ["click"])

    def test_click_no_visible_change_is_ok_but_unverified_and_not_reclicked(self):
        before = make_frame((30, 60, 90))
        frames = FakeFrames(before)  # 点击后画面完全不变
        grounder = ScriptedGrounder([hit(confidence=0.95)])
        executor = FakeExecutor()  # 执行器报成功，但不改变画面
        pointer = self._pointer(grounder, executor, frames)
        result = pointer.click(before, "已聚焦的输入框")

        # 点击确实派出去了 → ok=True；但新帧没有观察到变化 → verified=False
        self.assertTrue(result.ok)
        self.assertTrue(result.clicked)
        self.assertEqual(result.clicked_count, 1)
        self.assertFalse(result.verified)
        self.assertEqual(result.reason, "clicked_no_visible_change")
        # 关键：不因“没看到变化”自动再点一次，避免把已生效的切换控件切回去
        self.assertEqual(grounder.calls.__len__(), 1)
        self.assertEqual(executor.names, ["mouse_move", "click_here"])
        self.assertIsNotNone(result.change)
        self.assertFalse(is_visual_change(result.change, DEFAULT_CHANGE_THRESHOLDS))
        self.assertEqual(result.attempts, 1)

    def test_click_verify_disabled_reports_unverified(self):
        before = make_frame()
        after = make_frame((200, 200, 200))
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([hit(confidence=0.9)])
        executor = FakeExecutor(lambda name, args: (frames.set(after), {"ok": True})[1] if name == "click_here" else None)
        pointer = self._pointer(grounder, executor, frames)
        result = pointer.click(before, "保存", verify="none")
        self.assertTrue(result.ok)
        self.assertTrue(result.clicked)
        self.assertFalse(result.verified)
        self.assertEqual(result.reason, "clicked_unverified")
        self.assertIsNone(result.change)

    def test_local_widget_change_is_verified_even_when_global_change_is_small(self):
        before = np.full((640, 1024, 3), 40, dtype=np.uint8)
        after = before.copy()
        after[300:316, 500:516] = 160  # 仅 16x16 小控件区域变亮
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([hit(bbox=(500, 300, 516, 316), confidence=0.95)])
        executor = FakeExecutor(lambda name, args: (frames.set(after), {"ok": True})[1] if name == "click_here" else None)
        pointer = self._pointer(grounder, executor, frames)
        result = pointer.click(before, "小复选框")

        self.assertTrue(result.ok)
        self.assertTrue(result.verified)
        self.assertEqual(result.reason, "ok")
        change = result.change
        self.assertIsNotNone(change)
        self.assertIsNotNone(change.local_mean_diff)
        # 整帧统计不足以判定变化，局部 bbox 邻域捕捉到了它
        self.assertLess(change.mean_diff, DEFAULT_CHANGE_THRESHOLDS.global_mean_diff)
        self.assertLess(change.changed_ratio, DEFAULT_CHANGE_THRESHOLDS.global_changed_ratio)
        self.assertGreaterEqual(change.local_mean_diff, DEFAULT_CHANGE_THRESHOLDS.local_mean_diff)
        self.assertTrue(is_visual_change(change))

    def test_cancelled_before_click_never_touches_executor(self):
        grounder = ScriptedGrounder([hit(confidence=0.9)])
        executor = FakeExecutor()
        pointer = self._pointer(grounder, executor, FakeFrames(make_frame()))
        abort = threading.Event()
        abort.set()
        result = pointer.click(make_frame(), "保存", abort=abort)
        self.assertFalse(result.ok)
        self.assertTrue(result.cancelled)
        self.assertFalse(result.clicked)
        self.assertEqual(result.reason, "cancelled")
        self.assertEqual(result.attempts, 0)
        self.assertEqual(executor.calls, [])
        self.assertEqual(grounder.calls, [])


# ---------------------------------------------------------------------------
# 快眼：置信度闸门、重试、两次失败安全停止、预览确认
# ---------------------------------------------------------------------------
class PointerGatingRetryTests(unittest.TestCase):
    def _pointer(self, grounder, executor, frames, **kwargs):
        self.sleep = SleepRecorder()
        self.clock = FakeClock()
        return FastVisualPointer(
            grounder, executor, frame_provider=frames.next,
            sleep=self.sleep, clock=self.clock, **kwargs,
        )

    def test_low_confidence_only_previews_mouse_move_never_clicks(self):
        before = make_frame()
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([hit(confidence=0.3)])
        executor = FakeExecutor()
        pointer = self._pointer(grounder, executor, frames, confidence_threshold=0.6)
        result = pointer.click(before, "那个按钮")

        self.assertFalse(result.ok)
        self.assertFalse(result.clicked)
        self.assertFalse(result.executed)
        self.assertEqual(result.clicked_count, 0)
        self.assertTrue(result.previewed)
        self.assertTrue(result.needs_clarification)
        self.assertFalse(result.verified)
        self.assertEqual(result.reason, "low_confidence")
        self.assertEqual(result.attempts, 1)
        # 只移动鼠标做预览；没有任何 click / click_here
        self.assertEqual(executor.names, ["mouse_move"])
        self.assertEqual(executor.calls[0]["args"], {"x": 500.0, "y": 500.0})
        self.assertNotIn("click_here", executor.names)
        self.assertNotIn("click", executor.names)
        # 低置信度不重试 grounder
        self.assertEqual(len(grounder.calls), 1)
        self.assertEqual(result.confidence, 0.3)
        self.assertIn("confidence", (result.error or ""))

    def test_low_confidence_stop_mode_does_nothing(self):
        grounder = ScriptedGrounder([hit(confidence=0.2)])
        executor = FakeExecutor()
        pointer = self._pointer(
            grounder, executor, FakeFrames(make_frame()),
            low_confidence_action="stop",
        )
        result = pointer.click(make_frame(), "那个按钮")
        self.assertFalse(result.ok)
        self.assertTrue(result.needs_clarification)
        self.assertFalse(result.previewed)
        self.assertEqual(result.reason, "low_confidence")
        self.assertEqual(executor.calls, [])
        self.assertEqual(len(grounder.calls), 1)

    def test_low_confidence_with_preview_disabled_does_nothing(self):
        grounder = ScriptedGrounder([hit(confidence=0.2)])
        executor = FakeExecutor()
        pointer = self._pointer(grounder, executor, FakeFrames(make_frame()), preview=False)
        result = pointer.click(make_frame(), "那个按钮")
        self.assertFalse(result.ok)
        self.assertTrue(result.needs_clarification)
        self.assertFalse(result.previewed)
        self.assertEqual(executor.calls, [])

    def test_missing_confidence_is_treated_as_low_confidence(self):
        before = make_frame()
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([{"ok": True, "bbox": [400, 280, 624, 360], "coord_space": "frame_px"}])
        executor = FakeExecutor()
        pointer = self._pointer(grounder, executor, frames)
        result = pointer.click(before, "保存按钮")
        self.assertFalse(result.ok)
        self.assertFalse(result.clicked)
        self.assertTrue(result.needs_clarification)
        self.assertEqual(result.reason, "missing_confidence")
        self.assertIsNone(result.confidence)
        self.assertEqual(executor.names, ["mouse_move"])
        self.assertEqual(len(grounder.calls), 1)

    def test_default_confidence_threshold_is_070_and_gates_borderline(self):
        """默认阈值 0.70（GROUNDING_MODELS §7.5 起点）；0.65 不点、恰好 0.70 可点。"""
        import inspect as _inspect

        self.assertEqual(_inspect.signature(FastVisualPointer.__init__).parameters["confidence_threshold"].default, 0.70)
        self.assertEqual(_inspect.signature(PureVisionAgent.__init__).parameters["confidence_threshold"].default, 0.70)

        # 0.65 < 0.70：默认配置下只预览，不点击
        frames = FakeFrames(make_frame())
        executor = FakeExecutor()
        pointer = self._pointer(ScriptedGrounder([hit(confidence=0.65)]), executor, frames)
        self.assertEqual(pointer.confidence_threshold, 0.70)
        low = pointer.click(frames.current, "边缘置信度目标")
        self.assertFalse(low.ok)
        self.assertFalse(low.clicked)
        self.assertTrue(low.needs_clarification)
        self.assertEqual(low.reason, "low_confidence")
        self.assertEqual(executor.names, ["mouse_move"])

        # 恰好 0.70（>= 阈值）：允许点击 → 预览 + click_here + 新帧验证
        before = make_frame()
        after = make_frame((200, 150, 40))
        frames2 = FakeFrames(before)
        executor2 = FakeExecutor(lambda name, args: (frames2.set(after), {"ok": True})[1] if name == "click_here" else None)
        pointer2 = self._pointer(ScriptedGrounder([hit(confidence=0.70)]), executor2, frames2)
        ok = pointer2.click(before, "刚好达阈值的目标")
        self.assertTrue(ok.ok, msg=ok.to_dict())
        self.assertTrue(ok.clicked)
        self.assertTrue(ok.verified)
        self.assertEqual(executor2.names, ["mouse_move", "click_here"])

    def test_first_grounding_failure_is_retried_once_then_succeeds(self):
        before = make_frame()
        after = make_frame((200, 150, 40))
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([RuntimeError("grounder exploded"), hit(confidence=0.9)])
        executor = FakeExecutor(lambda name, args: (frames.set(after), {"ok": True})[1] if name == "click_here" else None)
        pointer = self._pointer(grounder, executor, frames)

        result = pointer.click(before, "保存按钮")

        self.assertTrue(result.ok)
        self.assertTrue(result.clicked)
        self.assertTrue(result.verified)
        self.assertEqual(result.reason, "ok")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.clicked_count, 1)
        self.assertEqual(len(grounder.calls), 2)
        # 第一次失败（grounder 抛异常）→ 重试等待 → 第二次成功；只点击一次
        self.assertEqual(executor.names, ["mouse_move", "click_here"])
        self.assertEqual(result.attempt_log[0].reason, "grounding_error")
        self.assertIn("grounder exploded", result.attempt_log[0].error or "")
        self.assertFalse(result.attempt_log[0].clicked)
        self.assertEqual(result.attempt_log[1].reason, "ok")
        self.assertTrue(result.attempt_log[1].clicked)
        self.assertEqual(self.sleep.calls, [0.12, 0.05, 0.25])

    def test_two_grounding_failures_stop_safely_without_any_click(self):
        before = make_frame()
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([
            {"ok": False, "error": "target not found"},
            {"ok": False, "error": "target not found"},
        ])
        executor = FakeExecutor()
        pointer = self._pointer(grounder, executor, frames)

        result = pointer.click(before, "不存在的按钮")

        self.assertFalse(result.ok)
        self.assertFalse(result.clicked)
        self.assertFalse(result.executed)
        self.assertFalse(result.verified)
        self.assertEqual(result.clicked_count, 0)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.reason, "grounding_failed")
        self.assertEqual(result.error, "target not found")
        self.assertEqual(len(result.attempt_log), 2)
        # 两次失败：没有鼠标移动/点击；grounder 恰好 2 次；重试间隔一次
        self.assertEqual(executor.calls, [])
        self.assertEqual(len(grounder.calls), 2)
        self.assertEqual(self.sleep.calls, [0.12])

    def test_executor_failure_is_retried_once_then_stops_safely(self):
        before = make_frame()
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([hit(confidence=0.9), hit(confidence=0.9)])
        executor = FakeExecutor(lambda name, args: {"ok": False, "error": "pyautogui failed"} if name == "click_here" else None)
        pointer = self._pointer(grounder, executor, frames)

        result = pointer.click(before, "保存按钮")

        self.assertFalse(result.ok)
        self.assertFalse(result.clicked)
        self.assertFalse(result.executed)
        self.assertFalse(result.verified)
        self.assertEqual(result.clicked_count, 0)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.reason, "click_failed")
        self.assertEqual(result.error, "pyautogui failed")
        # 每次尝试都是 预览移动 → 点击失败；最多两次，不无限重试
        self.assertEqual(executor.names, ["mouse_move", "click_here", "mouse_move", "click_here"])
        self.assertEqual(len(grounder.calls), 2)
        self.assertEqual(result.clicked_count, 0)
        self.assertEqual(len(result.attempt_log), 2)

    def test_executor_failure_then_success_on_retry(self):
        before = make_frame()
        after = make_frame((180, 30, 180))
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([hit(confidence=0.9), hit(confidence=0.9)])
        click_calls = {"n": 0}

        def on_action(name, args):
            if name == "click_here":
                click_calls["n"] += 1
                if click_calls["n"] == 1:
                    return {"ok": False, "error": "first click injection failed"}
                frames.set(after)
                return {"ok": True, "detail": "clicked"}
            return None

        executor = FakeExecutor(on_action)
        pointer = self._pointer(grounder, executor, frames)
        result = pointer.click(before, "保存按钮")

        self.assertTrue(result.ok)
        self.assertTrue(result.clicked)
        self.assertTrue(result.verified)
        self.assertEqual(result.attempts, 2)
        self.assertEqual(result.clicked_count, 1)
        self.assertEqual(grounder.calls.__len__(), 2)
        self.assertEqual(result.attempt_log[0].reason, "click_failed")
        self.assertEqual(result.attempt_log[1].reason, "ok")

    def test_confirm_preview_blocks_click_when_second_hit_is_low_confidence(self):
        before = make_frame()
        after = make_frame((200, 150, 40))
        frames = FakeFrames(before)
        # 第一次定位高置信；预览移动后复核（第二次）只有 0.2 → 不点击
        grounder = ScriptedGrounder([hit(confidence=0.9), hit(confidence=0.2)])
        executor = FakeExecutor(lambda name, args: (frames.set(after), {"ok": True})[1] if name == "click_here" else None)
        pointer = self._pointer(
            grounder, executor, frames, confirm_preview=True, max_attempts=1,
        )
        result = pointer.click(before, "保存按钮")

        self.assertFalse(result.ok)
        self.assertFalse(result.clicked)
        self.assertEqual(result.clicked_count, 0)
        self.assertFalse(result.verified)
        self.assertTrue(result.needs_clarification)
        self.assertEqual(result.reason, "preview_unconfirmed")
        self.assertEqual(result.attempts, 1)
        self.assertEqual(executor.names, ["mouse_move"])
        self.assertEqual(len(grounder.calls), 2)
        self.assertEqual(result.attempt_log[0].confirmed, False)
        self.assertEqual(result.attempt_log[0].reason, "preview_unconfirmed")

    def test_confirm_preview_allows_click_when_second_hit_agrees(self):
        before = make_frame()
        after = make_frame((200, 150, 40))
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([hit(confidence=0.9), hit(bbox=(405, 283, 627, 363), confidence=0.88)])
        executor = FakeExecutor(lambda name, args: (frames.set(after), {"ok": True})[1] if name == "click_here" else None)
        pointer = self._pointer(grounder, executor, frames, confirm_preview=True, max_attempts=1)
        result = pointer.click(before, "保存按钮")

        self.assertTrue(result.ok)
        self.assertTrue(result.clicked)
        self.assertTrue(result.verified)
        self.assertEqual(result.reason, "ok")
        self.assertEqual(executor.names, ["mouse_move", "click_here"])
        self.assertEqual(len(grounder.calls), 2)
        self.assertEqual(result.attempt_log[0].confirmed, True)
        # 报告的是实际预览/点击的中心（第一次命中）
        self.assertEqual(result.center, (512.0, 320.0))

    def test_move_previews_and_flags_low_confidence(self):
        frames = FakeFrames(make_frame())
        grounder = ScriptedGrounder([hit(confidence=0.25), hit(confidence=0.9)])
        executor = FakeExecutor()
        pointer = self._pointer(grounder, executor, frames)

        low = pointer.move(frames.current, "那个图标")
        self.assertTrue(low.ok)
        self.assertTrue(low.executed)
        self.assertTrue(low.previewed)
        self.assertTrue(low.needs_clarification)
        self.assertEqual(low.reason, "low_confidence_preview")
        self.assertFalse(low.clicked)
        self.assertEqual(executor.names, ["mouse_move"])

        ok = pointer.move(frames.current, "桌面左上角的回收站图标")
        self.assertTrue(ok.ok)
        self.assertFalse(ok.needs_clarification)
        self.assertEqual(ok.reason, "moved")
        self.assertEqual(executor.names, ["mouse_move", "mouse_move"])
        self.assertNotIn("click_here", executor.names)

    def test_drag_grounds_both_targets_and_verifies(self):
        before = make_frame()
        after = make_frame((10, 10, 220))
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([
            hit(bbox=(100, 100, 200, 160), confidence=0.9),  # 中心 (150,130)
            hit(bbox=(500, 300, 600, 360), confidence=0.9),  # 中心 (550,330)
        ])
        executor = FakeExecutor(lambda name, args: (frames.set(after), {"ok": True})[1] if name == "drag" else None)
        pointer = self._pointer(grounder, executor, frames)
        result = pointer.drag(before, "桌面上的文件图标", "桌面右下角的回收站图标")

        self.assertTrue(result.ok)
        self.assertTrue(result.clicked)
        self.assertTrue(result.executed)
        self.assertTrue(result.verified)
        self.assertEqual(result.reason, "ok")
        self.assertEqual(result.center, (150.0, 130.0))
        self.assertEqual(result.to_center, (550.0, 330.0))
        self.assertEqual(result.center_norm, (146.484, 203.125))
        self.assertEqual(result.to_center_norm, (537.109, 515.625))
        self.assertEqual(grounder.instructions, ["桌面上的文件图标", "桌面右下角的回收站图标"])
        self.assertEqual(executor.names, ["mouse_move", "drag"])
        self.assertEqual(
            executor.calls[1]["args"],
            {
                "from_x": 146.484, "from_y": 203.125,
                "to_x": 537.109, "to_y": 515.625,
                "button": "left",
            },
        )

    def test_drag_low_confidence_on_destination_never_drags(self):
        before = make_frame()
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([
            hit(bbox=(100, 100, 200, 160), confidence=0.9),
            hit(bbox=(500, 300, 600, 360), confidence=0.2),
        ])
        executor = FakeExecutor()
        pointer = self._pointer(grounder, executor, frames)
        result = pointer.drag(before, "文件图标", "回收站图标")

        self.assertFalse(result.ok)
        self.assertFalse(result.clicked)
        self.assertTrue(result.needs_clarification)
        self.assertEqual(result.reason, "low_confidence")
        self.assertEqual(executor.names, ["mouse_move"])  # 仅预览起点，不拖拽
        self.assertEqual(len(grounder.calls), 2)


# ---------------------------------------------------------------------------
# 快眼：坐标空间、归一化、裁剪与越界
# ---------------------------------------------------------------------------
class CoordinateMappingTests(unittest.TestCase):
    def _click_pointer(self, grounder, executor, frames, **kwargs):
        return FastVisualPointer(
            grounder, executor, frame_provider=frames.next,
            sleep=SleepRecorder(), clock=FakeClock(), **kwargs,
        )

    def _assert_click_norm(self, hit_dict, expected_norm, *, frame_size=(1024, 640), pointer_kwargs=None):
        before = make_frame(size=frame_size)
        after = make_frame((200, 150, 40), size=frame_size)
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([hit_dict])
        executor = FakeExecutor(lambda name, args: (frames.set(after), {"ok": True})[1] if name == "click" else None)
        pointer = self._click_pointer(grounder, executor, frames, preview=False, **(pointer_kwargs or {}))
        result = pointer.click(before, "目标")
        self.assertTrue(result.ok, msg=result.to_dict())
        self.assertTrue(result.verified, msg=result.to_dict())
        got = executor.args_for("click")[0]
        self.assertAlmostEqual(got["x"], expected_norm[0], places=3)
        self.assertAlmostEqual(got["y"], expected_norm[1], places=3)
        return result

    def test_frame_pixel_to_normalized_mapping(self):
        # 帧像素 (512, 320) 在 1024x640 画面正中 → 0..1000 约 (500, 500)
        result = self._assert_click_norm(
            {"ok": True, "point": [512, 320], "confidence": 0.9, "coord_space": "frame_px"},
            (500.0, 500.0),
        )
        self.assertEqual(result.center, (512.0, 320.0))
        self.assertEqual(result.center_norm, (500.0, 500.0))
        # 非中心点： (256, 480) → (250, 750)
        result = self._assert_click_norm(
            {"ok": True, "point": [256, 480], "confidence": 0.9, "coord_space": "frame_px"},
            (250.0, 750.0),
        )
        self.assertEqual(result.center, (256.0, 480.0))

    def test_norm_1000_and_norm_1_spaces(self):
        # 显式 coord_space=norm_1000： (500, 500) → 帧 (512, 320) → 归一化 (500, 500)
        r1 = self._assert_click_norm(
            {"ok": True, "point": [500, 500], "confidence": 0.9, "coord_space": "norm_1000"},
            (500.0, 500.0),
        )
        self.assertEqual(r1.center, (512.0, 320.0))
        # 结果不带 coord_space 时：构造参数 grounder_coord_space="norm_1000" 声明空间
        # (500, 900) → 帧 (512, 576) → 归一化 (500, 900)
        r2 = self._assert_click_norm(
            {"ok": True, "point": [500, 900], "confidence": 0.9},
            (500.0, 900.0),
            pointer_kwargs={"grounder_coord_space": "norm_1000"},
        )
        self.assertEqual(r2.center, (512.0, 576.0))
        # 0..1 空间： (0.25, 0.75) → 帧 (256, 480) → 归一化 (250, 750)
        r3 = self._assert_click_norm(
            {"ok": True, "point": [0.25, 0.75], "confidence": 0.9, "coord_space": "norm_1"},
            (250.0, 750.0),
        )
        self.assertEqual(r3.center, (256.0, 480.0))
        # bbox-only：中心取 bbox 中点 (512, 320)
        r4 = self._assert_click_norm(
            {"ok": True, "bbox": [400, 280, 624, 360], "confidence": 0.9, "coord_space": "frame_px"},
            (500.0, 500.0),
        )
        self.assertEqual(r4.center, (512.0, 320.0))

    def test_normalized_coordinates_are_clamped_to_frame_and_executor_range(self):
        before = make_frame()
        after = make_frame((200, 150, 40))
        frames = FakeFrames(before)
        # 0..1000 空间越界值 1200/900：先钳制到 1000 → 帧 (1024, 576) → 像素裁剪到 (1023, 576)
        grounder = ScriptedGrounder([
            {"ok": True, "point": [1200, 900], "confidence": 0.9, "coord_space": "norm_1000"},
        ])
        executor = FakeExecutor(lambda name, args: (frames.set(after), {"ok": True})[1] if name == "click_here" else None)
        pointer = self._click_pointer(grounder, executor, frames, preview=True)
        result = pointer.click(before, "边缘目标")
        self.assertTrue(result.ok)
        self.assertEqual(result.center, (1023.0, 576.0))
        nx, ny = result.center_norm
        self.assertTrue(0.0 <= nx <= 1000.0)
        self.assertTrue(0.0 <= ny <= 1000.0)
        self.assertAlmostEqual(nx, 1023.0 / 1024.0 * 1000.0, places=3)
        self.assertAlmostEqual(ny, 900.0, places=3)
        move = executor.args_for("mouse_move")[0]
        self.assertAlmostEqual(move["x"], nx, places=3)
        self.assertAlmostEqual(move["y"], ny, places=3)

        # 负值 → 钳制到 0 → 帧 (0, 0) → 归一化 (0, 0)
        g2 = ScriptedGrounder([{"ok": True, "point": [-50, -50], "confidence": 0.9, "coord_space": "norm_1000"}])
        frames2 = FakeFrames(before)
        executor2 = FakeExecutor(lambda name, args: (frames2.set(after), {"ok": True})[1] if name == "click_here" else None)
        p2 = self._click_pointer(g2, executor2, frames2, preview=True)
        r2 = p2.click(before, "左上角目标")
        self.assertTrue(r2.ok)
        self.assertEqual(r2.center, (0.0, 0.0))
        self.assertEqual(r2.center_norm, (0.0, 0.0))
        self.assertEqual(executor2.args_for("mouse_move")[0], {"x": 0.0, "y": 0.0})

    def test_frame_pixel_edges_are_tolerated_and_clamped(self):
        before = make_frame()
        after = make_frame((200, 150, 40))
        # 恰好在右下边界 (1024, 640) → 像素裁剪到 (1023, 639)
        frames = FakeFrames(before)
        grounder = ScriptedGrounder([{"ok": True, "point": [1024, 640], "confidence": 0.9, "coord_space": "frame_px"}])
        executor = FakeExecutor(lambda name, args: (frames.set(after), {"ok": True})[1] if name == "click" else None)
        pointer = self._click_pointer(grounder, executor, frames, preview=False)
        result = pointer.click(before, "右下角目标")
        self.assertTrue(result.ok)
        self.assertEqual(result.center, (1023.0, 639.0))
        self.assertTrue(all(0.0 <= v <= 1000.0 for v in result.center_norm))

        # 轻微越界（-2px，容差 4px 内）→ 裁剪到 0
        g2 = ScriptedGrounder([{"ok": True, "point": [-2, 320], "confidence": 0.9, "coord_space": "frame_px"}])
        p2 = self._click_pointer(g2, FakeExecutor(), FakeFrames(before), preview=False)
        h2 = p2.locate(before, "左边缘目标")
        self.assertTrue(h2.ok)
        self.assertEqual(h2.center, (0.0, 320.0))

    def test_far_out_of_frame_targets_are_rejected_never_clicked(self):
        before = make_frame()
        for point in ([1500, 900], [-50, 300], [512, 700], [1100, 320]):
            with self.subTest(point=point):
                frames = FakeFrames(before)
                grounder = ScriptedGrounder([
                    {"ok": True, "point": list(point), "confidence": 0.95, "coord_space": "frame_px"},
                    {"ok": True, "point": list(point), "confidence": 0.95, "coord_space": "frame_px"},
                ])
                executor = FakeExecutor()
                pointer = self._click_pointer(grounder, executor, frames)
                result = pointer.click(before, "画面外的目标")
                self.assertFalse(result.ok)
                self.assertFalse(result.clicked)
                self.assertEqual(result.clicked_count, 0)
                self.assertEqual(result.reason, "target_outside_frame")
                self.assertEqual(result.attempts, 2)  # 失败重试一次后停止
                self.assertEqual(executor.calls, [])  # 不移动、不点击
                self.assertEqual(len(grounder.calls), 2)

    def test_undeclared_out_of_frame_pixels_are_not_guessed_as_normalized(self):
        # 未声明坐标空间且越界 → 安全拒绝（不猜成 0..1000 再钳到边缘误点）
        before = make_frame()
        grounder = ScriptedGrounder([
            {"ok": True, "point": [1100, 320], "confidence": 0.95},
            {"ok": True, "point": [1100, 320], "confidence": 0.95},
        ])
        executor = FakeExecutor()
        pointer = self._click_pointer(grounder, executor, FakeFrames(before))
        result = pointer.click(before, "越界目标")
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "target_outside_frame")
        self.assertEqual(executor.calls, [])

    def test_screen_px_grounder_contract_with_screen_size(self):
        if GroundingResult is None:
            self.skipTest("grounding.base 不存在（独立运行模式）")
        before = make_frame()  # 1024x640 缩放帧
        after = make_frame((200, 150, 40))
        frames = FakeFrames(before)
        # 整屏 2560x1600；grounder 按 grounding.base 契约返回整屏物理像素
        grounder = ContractGrounder([(1280.0, 800.0, (1200.0, 760.0, 1360.0, 840.0), 0.93)])
        executor = FakeExecutor(lambda name, args: (frames.set(after), {"ok": True})[1] if name == "click" else None)
        pointer = self._click_pointer(
            grounder, executor, frames, preview=False, screen_size=(2560, 1600),
        )
        result = pointer.click(before, "保存按钮")

        # 请求：真实 GroundingRequest；screenshot 为 PIL；screen_size 透传
        self.assertEqual(len(grounder.requests), 1)
        req = grounder.requests[0]
        self.assertIs(req.screenshot, before)
        self.assertEqual(req.instruction, "保存按钮")
        self.assertEqual(req.screen_size, (2560, 1600))
        # gui-grounder 2026-12-17 新增 frame_scale：1024x640 缩略帧 → 2560x1600 屏
        self.assertEqual(req.frame_scale, (2.5, 2.5))
        self.assertEqual(req.screen_origin, (0, 0))
        # 结果：整屏像素 (1280, 800) → 帧像素 (512, 320)；bbox 同步换算回帧像素
        self.assertTrue(result.ok)
        self.assertTrue(result.verified)
        self.assertEqual(result.center, (512.0, 320.0))
        self.assertEqual(result.bbox, (480.0, 304.0, 544.0, 336.0))
        self.assertEqual(result.center_norm, (500.0, 500.0))
        self.assertEqual(result.confidence, 0.93)
        self.assertEqual(result.attempt_log[0].bbox, (480.0, 304.0, 544.0, 336.0))
        self.assertEqual(executor.args_for("click")[0], {"x": 500.0, "y": 500.0, "button": "left", "clicks": 1})

    def test_frame_scale_round_trip_with_scaled_grounder_adapter(self):
        """模拟新版 grounding.base 适配器：本地 768x480 帧 + frame_scale → 整屏 2560x1600 像素。"""
        if GroundingResult is None:
            self.skipTest("grounding.base 不存在（独立运行模式）")

        class ScaledContractGrounder:
            """按 request.frame_scale 把模型局部像素换回整屏物理像素（等价新版适配器）。"""

            def __init__(self, local_point=(384.0, 240.0), local_bbox=(360.0, 228.0, 408.0, 252.0), confidence=0.9):
                self.local_point = local_point
                self.local_bbox = local_bbox
                self.confidence = confidence
                self.requests = []

            def ground(self, request):
                self.requests.append(request)
                fx, fy = request.frame_scale
                ox, oy = request.screen_origin
                sx = float(self.local_point[0]) * fx + ox
                sy = float(self.local_point[1]) * fy + oy
                b = self.local_bbox
                sb = (b[0] * fx + ox, b[1] * fy + oy, b[2] * fx + ox, b[3] * fy + oy)
                sw, sh = request.resolved_screen_size()
                sx = min(max(sx, 0.0), float(sw - 1))
                sy = min(max(sy, 0.0), float(sh - 1))
                return GroundingResult(
                    ok=True, x=sx, y=sy, bbox=sb, confidence=self.confidence,
                    backend="fake:scaled", coord_space="screen_px", target=request.instruction,
                )

        size = (768, 480)  # 非整数缩放：2560/768 = 1600/480 = 3.3333...
        before = make_frame((30, 60, 90), size=size)
        after = make_frame((200, 150, 40), size=size)
        frames = FakeFrames(before)
        grounder = ScaledContractGrounder()
        executor = FakeExecutor(lambda name, args: (frames.set(after), {"ok": True})[1] if name == "click" else None)
        pointer = self._click_pointer(
            grounder, executor, frames, preview=False, screen_size=(2560, 1600),
        )
        result = pointer.click(before, "保存按钮")

        self.assertEqual(len(grounder.requests), 1)
        req = grounder.requests[0]
        self.assertEqual(req.screenshot.size, (768, 480))
        self.assertEqual(req.screen_size, (2560, 1600))
        self.assertAlmostEqual(req.frame_scale[0], 2560 / 768, places=6)
        self.assertAlmostEqual(req.frame_scale[1], 1600 / 480, places=6)
        self.assertEqual(req.resolved_screen_size(), (2560, 1600))
        # 整屏 (1280, 800) → 帧 (384, 240) → 归一化 (500, 500)
        self.assertTrue(result.ok, msg=result.to_dict())
        self.assertTrue(result.verified)
        self.assertEqual(result.center, (384.0, 240.0))
        self.assertEqual(result.bbox, (360.0, 228.0, 408.0, 252.0))
        self.assertEqual(result.center_norm, (500.0, 500.0))
        self.assertEqual(executor.args_for("click")[0], {"x": 500.0, "y": 500.0, "button": "left", "clicks": 1})

    def test_legacy_grounder_without_frame_scale_degrades_to_frame_space(self):
        """旧版 base 无 frame_scale：不传 screen_size，把帧当整屏解析，归一化位置仍正确。"""
        old_support = vp._FRAME_SCALE_SUPPORT
        vp._FRAME_SCALE_SUPPORT = False
        try:
            class LegacyLocateGrounder:
                """模拟旧版适配器：只认 frame 像素；记录收到的调用参数。"""

                def __init__(self):
                    self.calls = []

                def locate(self, frame, instruction, screen_size=None, frame_scale=None, **kwargs):
                    self.calls.append({"screen_size": screen_size, "frame_scale": frame_scale, "kwargs": kwargs})
                    return {
                        "ok": True, "point": [384, 240], "bbox": [360, 228, 408, 252],
                        "confidence": 0.9, "coord_space": "frame_px",
                    }

            size = (768, 480)
            before = make_frame((30, 60, 90), size=size)
            after = make_frame((200, 150, 40), size=size)
            frames = FakeFrames(before)
            grounder = LegacyLocateGrounder()
            executor = FakeExecutor(lambda name, args: (frames.set(after), {"ok": True})[1] if name == "click" else None)
            pointer = self._click_pointer(
                grounder, executor, frames, preview=False, screen_size=(2560, 1600),
            )
            result = pointer.click(before, "保存按钮")

            self.assertEqual(len(grounder.calls), 1)
            self.assertIsNone(grounder.calls[0]["screen_size"])  # 不把缩略帧当整屏传
            self.assertIsNone(grounder.calls[0]["frame_scale"])
            # grounder 返回的帧像素 (384,240) 不被误当 2560 屏像素再缩小
            self.assertTrue(result.ok, msg=result.to_dict())
            self.assertEqual(result.center, (384.0, 240.0))
            self.assertEqual(result.center_norm, (500.0, 500.0))
            self.assertEqual(executor.args_for("click")[0]["x"], 500.0)
            self.assertEqual(executor.args_for("click")[0]["y"], 500.0)
        finally:
            vp._FRAME_SCALE_SUPPORT = old_support

    def test_grounding_contract_failure_is_retried_and_reported(self):
        if GroundingResult is None:
            self.skipTest("grounding.base 不存在（独立运行模式）")
        before = make_frame()
        grounder = ContractGrounder([
            GroundingResult.failure("model OOM", backend="fake:contract"),
            GroundingResult.failure("model OOM", backend="fake:contract"),
        ])
        executor = FakeExecutor()
        pointer = self._click_pointer(grounder, executor, FakeFrames(before))
        result = pointer.click(before, "保存按钮")
        self.assertFalse(result.ok)
        self.assertFalse(result.clicked)
        self.assertEqual(result.reason, "grounding_failed")
        self.assertEqual(result.error, "model OOM")
        self.assertEqual(result.attempts, 2)
        self.assertEqual(len(grounder.requests), 2)
        self.assertEqual(executor.calls, [])

    def test_frame_wrappers_with_jpeg_or_image_are_accepted(self):
        # 模拟 vision_stream.ScreenFrame：带 jpeg bytes 与 width/height
        import io

        before = make_frame((30, 60, 90))
        buf = io.BytesIO()
        before.save(buf, format="JPEG", quality=90)
        jpeg_bytes = buf.getvalue()

        class JpegFrame:
            def __init__(self, jpeg, w=1024, h=640):
                self.jpeg = jpeg
                self.width = w
                self.height = h
                self.sequence = 1

        frame = JpegFrame(jpeg_bytes)
        self.assertEqual(frame_size(frame), (1024, 640))
        received = []

        class WrappingGrounder:
            def locate(self, image, instruction):
                received.append(image)
                return {"ok": True, "bbox": [400, 280, 624, 360], "confidence": 0.9, "coord_space": "frame_px"}

        after = make_frame((200, 150, 40))
        frames = FakeFrames(frame)
        executor = FakeExecutor(lambda name, args: (frames.set(after), {"ok": True})[1] if name == "click_here" else None)
        pointer = FastVisualPointer(
            WrappingGrounder(), executor, frame_provider=frames.next,
            sleep=SleepRecorder(), clock=FakeClock(),
        )
        result = pointer.click(frame, "保存按钮")
        self.assertTrue(result.ok)
        self.assertTrue(result.verified)
        self.assertEqual(result.center, (512.0, 320.0))
        # grounder 收到的是解包后的 PIL 图像（而非 ScreenFrame 包装）
        self.assertIsInstance(received[0], Image.Image)


# ---------------------------------------------------------------------------
# 纯视觉系统提示 / 工具 schema
# ---------------------------------------------------------------------------
class PromptContractTests(unittest.TestCase):
    def test_tools_are_exactly_the_pure_vision_set(self):
        self.assertEqual(
            set(vprompt.TOOL_NAMES),
            {"visual_click", "visual_move", "type_text", "press_key", "scroll", "drag", "wait", "finish", "ask_user"},
        )
        self.assertEqual(len(vprompt.TOOLS), len(vprompt.TOOL_NAMES))
        for t in vprompt.TOOLS:
            self.assertEqual(t["type"], "function")
            self.assertIn(t["name"], vprompt.TOOLS_BY_NAME)
            self.assertTrue(t["description"].strip())
            params = t["parameters"]
            self.assertEqual(params["type"], "object")
            self.assertIn("properties", params)
            self.assertIn("required", params)
            self.assertFalse(params.get("additionalProperties", True), f"{t['name']} 应关闭 additionalProperties")

    def test_no_ocr_uia_or_coordinate_tools_in_schema(self):
        banned = {"click_text", "click_here", "open_app", "mouse_move", "click", "propose_plan", "predict_next", "undo"}
        self.assertFalse(banned & set(vprompt.TOOL_NAMES))
        self.assertNotIn(vprompt.UNDO_TOOL_PLACEHOLDER["name"], vprompt.TOOL_NAMES)
        # v2.2：唯一例外是 visual_click 的可选 approx_point（粗略视觉候选）；
        # 其余工具不得有 approx_*，所有工具（含 visual_click）仍禁 x/y/bbox/from_x...
        coord_keys = {
            "x", "y", "from_x", "from_y", "to_x", "to_y", "bbox", "point", "center",
            "coords", "coordinate", "coordinates", "px", "py", "pixel", "position",
        }
        approx_keys = {"approx_point", "approx_confidence"}
        for t in vprompt.TOOLS:
            name = t["name"]
            props = t["parameters"]["properties"]
            allowed = approx_keys if name == "visual_click" else set()
            self.assertFalse(coord_keys & set(props), f"{name} 暴露了坐标参数: {coord_keys & set(props)}")
            self.assertFalse(
                (approx_keys - allowed) & set(props),
                f"{name} 暴露了 approx_* 候选字段: {(approx_keys - allowed) & set(props)}",
            )
            for pname, spec in props.items():
                self.assertNotIn("坐标", pname)
                self.assertNotIn("coord", pname.lower())
                self.assertNotIn("bbox", pname.lower())
            # 自然语言 target 类参数仍只能是字符串，不得是数值/坐标结构
            for visual_param in ("target", "from_target", "to_target"):
                if visual_param in props:
                    self.assertEqual(props[visual_param]["type"], "string")
        # 视觉类工具仍只把自然语言 target 作为必填目标描述；approx_* 是可选字段
        by_name = vprompt.TOOLS_BY_NAME
        self.assertEqual(by_name["visual_click"]["parameters"]["required"], ["target"])
        self.assertNotIn("approx_point", by_name["visual_click"]["parameters"]["required"])
        self.assertNotIn("approx_confidence", by_name["visual_click"]["parameters"]["required"])
        self.assertEqual(by_name["visual_move"]["parameters"]["required"], ["target"])
        self.assertEqual(by_name["drag"]["parameters"]["required"], ["from_target", "to_target"])
        self.assertEqual(by_name["scroll"]["parameters"]["required"], ["amount"])
        self.assertEqual(by_name["finish"]["parameters"]["required"], ["summary"])
        self.assertEqual(by_name["ask_user"]["parameters"]["required"], ["question"])

    def test_system_prompt_states_pure_vision_and_no_tts(self):
        p = vprompt.SYSTEM_PROMPT
        for needle in [
            "纯视觉", "OCR", "UIA", "DOM", "不报坐标", "坐标",
            "visual_click", "visual_move", "type_text", "press_key", "scroll", "drag", "wait", "finish", "ask_user",
            "TTS", "语音播报", "打断", "撤销", "验收", "verifier",
            "低置信度", "needs_clarification", "clicked_no_visible_change", "ask_user",
            "不可信", "ask_user", "success=false",
            # v2.2 慢脑坐标候选：仅 visual_click.approx_point 例外，快眼验证/兜底
            "approx_point", "approx_confidence",
            "除 `visual_click` 的可选 `approx_point` 外不输出坐标", "除 `approx_point` 外严禁输出",
            "当前截图的粗略目标中心 [x,y]", "0..1000 整数，x 右 y 下",
            "high/medium/low，默认 medium", "粗略视觉候选", "允许误差",
            "快眼仍会验证", "错了兜底修正", "仅 high 优先极速", "medium/low/省略走快眼",
            "不确定/目标不可见可省略 `approx_point`",
            "除它外仍禁任何坐标/像素/x,y 参数", "`target` 不夹带坐标",
        ]:
            self.assertIn(needle, p, f"系统提示缺少关键约束: {needle}")
        # 明确禁止旧工具 / 报坐标
        self.assertIn("不要调用也不要假装调用", p)
        self.assertIn("click_text", p)
        self.assertIn("open_app", p)
        self.assertIn("UNDO_TOOL_PLACEHOLDER", p)
        self.assertIn("回复保持文字", p)
        self.assertIn("不要做 TTS", p)
        self.assertEqual(vprompt.PROMPT_VERSION, "pure-vision-planner-v0.2")

    def test_visual_click_approx_point_is_the_only_coordinate_exception(self):
        """v2.2 慢脑坐标候选：仅 visual_click 可给 approx_point/approx_confidence。"""
        coord_keys = {
            "x", "y", "from_x", "from_y", "to_x", "to_y", "bbox", "point", "center",
            "coords", "coordinate", "coordinates", "px", "py", "pixel", "position",
        }
        click = vprompt.TOOLS_BY_NAME["visual_click"]
        params = click["parameters"]
        props = params["properties"]
        self.assertEqual(
            tuple(props),
            ("target", "clicks", "button", "expect_change", "approx_point", "approx_confidence"),
        )
        self.assertEqual(params["required"], ["target"])
        self.assertIs(params["additionalProperties"], False)
        self.assertFalse(coord_keys & set(props))

        point = props["approx_point"]
        self.assertEqual(point["type"], "array")
        self.assertEqual(point["items"], {"type": "integer", "minimum": 0, "maximum": 1000})
        self.assertEqual((point["minItems"], point["maxItems"]), (2, 2))
        for phrase in (
            "可选但推荐", "当前截图", "粗略视觉候选", "目标中心 [x,y]",
            "0..1000 整数", "x 右 y 下", "允许误差", "快眼会验证", "兜底", "可省略",
        ):
            self.assertIn(phrase, point["description"], f"approx_point 描述缺少: {phrase}")

        conf = props["approx_confidence"]
        self.assertEqual(conf["type"], "string")
        self.assertEqual(conf["enum"], ["high", "medium", "low"])
        self.assertEqual(conf["default"], "medium")
        for phrase in ("默认 medium", "仅 high 优先极速", "medium/low/省略走快眼验证"):
            self.assertIn(phrase, conf["description"], f"approx_confidence 描述缺少: {phrase}")

        # 其他 8 个工具没有任何 approx_* / 坐标字段；natural-language target 仍是字符串。
        for t in vprompt.TOOLS:
            if t["name"] == "visual_click":
                continue
            other = t["parameters"]["properties"]
            self.assertFalse(
                (coord_keys | {"approx_point", "approx_confidence"}) & set(other),
                f"{t['name']} 不应暴露坐标/approx_* 字段",
            )
            for pname, spec in other.items():
                self.assertNotIn("坐标", pname)
                self.assertNotIn("coord", pname.lower())
                self.assertNotIn("bbox", pname.lower())
            self.assertIs(t["parameters"]["additionalProperties"], False)
        self.assertEqual(vprompt.TOOLS_BY_NAME["visual_move"]["parameters"]["properties"]["target"]["type"], "string")
        self.assertEqual(vprompt.TOOLS_BY_NAME["drag"]["parameters"]["properties"]["from_target"]["type"], "string")
        self.assertEqual(vprompt.TOOLS_BY_NAME["drag"]["parameters"]["properties"]["to_target"]["type"], "string")

    def test_user_signal_placeholders(self):
        self.assertIn("打断", vprompt.format_user_signal("interrupt", detail="停一下"))
        self.assertIn("用户原话：停一下", vprompt.format_user_signal("interrupt", detail="停一下"))
        self.assertIn("撤销", vprompt.format_user_signal("undo"))
        self.assertEqual(vprompt.format_user_signal("barge_in"), vprompt.USER_SIGNALS["interrupt"])
        self.assertIn("停止", vprompt.format_user_signal("stop"))
        self.assertIn("新任务", vprompt.format_user_signal("new_task"))
        with self.assertRaises(ValueError):
            vprompt.format_user_signal("definitely-not-a-signal")
        self.assertNotIn("undo", vprompt.TOOL_NAMES)

    def test_tool_schemas_and_examples_are_json_serializable_and_deepcopyable(self):
        json.dumps(vprompt.TOOLS, ensure_ascii=False)
        json.dumps(vprompt.UNDO_TOOL_PLACEHOLDER, ensure_ascii=False)
        copy = vprompt.get_tools()
        self.assertEqual(copy, vprompt.TOOLS)
        self.assertIsNot(copy[0], vprompt.TOOLS[0])
        copy[0]["name"] = "mutated"
        self.assertEqual(vprompt.TOOLS[0]["name"], "visual_click")


class PlannerNormalizationTests(unittest.TestCase):
    def test_decision_examples_normalize_and_validate(self):
        for i, example in enumerate(vprompt.DECISION_EXAMPLES):
            with self.subTest(i=i):
                decision = normalize_planner_decision(example)
                self.assertTrue(decision.steps)
                for step in decision.steps:
                    self.assertIn(step.tool, vp.AGENT_TOOLS)
                    args = validate_step(step.tool, step.args)
                    self.assertIsInstance(args, dict)

    def test_single_step_and_step_series_forms(self):
        d = normalize_planner_decision({"goal": "保存", "say": "好", "tool": "visual_click", "target": "保存按钮", "clicks": 2, "button": "left"})
        self.assertEqual(d.goal, "保存")
        self.assertEqual(d.say, "好")
        self.assertEqual(len(d.steps), 1)
        self.assertEqual(d.steps[0].tool, "visual_click")
        self.assertEqual(d.steps[0].args["target"], "保存按钮")
        self.assertEqual(d.steps[0].args["clicks"], 2)
        # 基于 PlannerDecision / 顶层 target / args 字符串 JSON 的宽容形式
        d2 = normalize_planner_decision({"tool": "visual_click", "args": '{"target": "确认按钮", "clicks": 1}'})
        self.assertEqual(d2.steps[0].args["target"], "确认按钮")
        d3 = normalize_planner_decision(vp.PlannerStep(tool="visual_move", target="桌面图标"))
        self.assertEqual(d3.steps[0].args["target"], "桌面图标")
        d4 = normalize_planner_decision([{"tool": "press_key", "key": "ctrl+s"}, {"tool": "wait", "seconds": 0.5}])
        self.assertEqual([s.tool for s in d4.steps], ["press_key", "wait"])
        d5 = normalize_planner_decision({"done": True, "summary": "完成"})
        self.assertEqual(d5.steps[0].tool, "finish")
        self.assertEqual(d5.steps[0].args["summary"], "完成")

    def test_planner_supplied_coordinates_are_ignored_by_validation(self):
        args = validate_step("visual_click", {"target": "保存按钮", "x": 10, "y": 20, "from_x": 7, "clicks": 1})
        self.assertEqual(args, {"target": "保存按钮", "clicks": 1, "button": "left", "expect_change": True})
        self.assertNotIn("x", args)
        self.assertNotIn("y", args)
        move_args = validate_step("visual_move", {"target": "保存按钮", "x": 1, "y": 2})
        self.assertEqual(move_args, {"target": "保存按钮"})

    def test_invalid_decisions_raise_decision_error(self):
        bad = [
            {"tool": "click", "x": 10, "y": 20},  # 旧坐标工具 → 拒绝
            {"tool": "click_text", "text": "保存"},
            {"tool": "visual_click"},  # 缺 target
            {"tool": "visual_click", "target": "  "},
            {"tool": "visual_click", "target": "保存", "clicks": 9},
            {"tool": "visual_click", "target": "保存", "button": "side"},
            {"tool": "type_text", "text": ""},
            {"tool": "press_key", "key": " "},
            {"tool": "scroll", "amount": 0},
            {"tool": "scroll"},
            {"tool": "drag", "from_target": "A"},
            {"tool": "wait", "seconds": float("nan")},
            {"tool": "finish", "summary": "ok", "success": "maybe"},  # 非布尔字符串 → 默认 True（宽容），不报错
            {"steps": [], "tool": "visual_click", "target": "保存"},  # 同时给 steps 与 tool
            {"steps": [{"tool": "visual_click"}]},
            {"goal": "空计划"},
            {},
        ]
        for item in bad:
            with self.subTest(item=item):
                if item == {"tool": "finish", "summary": "ok", "success": "maybe"}:
                    d = normalize_planner_decision(item)
                    args = validate_step("finish", d.steps[0].args)
                    self.assertTrue(args["success"])
                    continue
                with self.assertRaises(DecisionError):
                    d = normalize_planner_decision(item)
                    for s in d.steps:
                        validate_step(s.tool, s.args)

        with self.assertRaises(DecisionError):
            normalize_planner_decision("not a decision")
        with self.assertRaises(DecisionError):
            normalize_planner_decision({"tool": "visual_click", "args": "{not-json"})

    def test_validate_step_accepts_all_agent_tools(self):
        cases = [
            ("visual_click", {"target": "保存按钮", "clicks": 2, "button": "right", "expect_change": False}),
            ("visual_move", {"target": "桌面图标"}),
            ("type_text", {"text": "你好，落子！\n第二行"}),
            ("press_key", {"key": "ctrl+s"}),
            ("scroll", {"amount": -5, "target": "文件列表区域"}),
            ("drag", {"from_target": "文件图标", "to_target": "回收站图标", "button": "left"}),
            ("wait", {"seconds": 1.5}),
            ("finish", {"summary": "已完成", "success": True}),
            ("ask_user", {"question": "要保存到哪里？"}),
        ]
        for tool, raw in cases:
            with self.subTest(tool=tool):
                out = validate_step(tool, raw)
                self.assertIsInstance(out, dict)
        self.assertEqual(validate_step("scroll", {"amount": "3"})["amount"], 3)
        self.assertEqual(validate_step("wait", {"seconds": 99})["seconds"], 10.0)
        self.assertEqual(validate_step("finish", {"summary": ""})["summary"], "任务完成")
        self.assertEqual(validate_step("finish", {"summary": "x", "success": False})["success"], False)
        self.assertEqual(
            validate_step("drag", {"from": "A", "to": "B"}),
            {"from_target": "A", "to_target": "B", "button": "left"},
        )


# ---------------------------------------------------------------------------
# PureVisionAgent：完整循环 / 键盘 / 批次 / 失败 / 澄清
# ---------------------------------------------------------------------------
class AgentLoopTests(unittest.TestCase):
    def test_full_click_task_with_finish_verifier(self):
        verifier_calls = []

        def verifier(ctx):
            verifier_calls.append(ctx)
            return (True, "看到保存成功提示")

        planner = FakePlanner([
            {
                "goal": "点击保存按钮", "say": "好，我来点击保存。",
                "tool": "visual_click", "target": "对话框右下角的蓝色保存按钮",
            },
            {"done": True, "summary": "已点击保存，画面出现保存成功提示。"},
        ])
        h = AgentHarness(
            planner,
            grounder=ScriptedGrounder([hit(confidence=0.95)]),
            verifier=verifier,
        )
        result = h.agent.run("点击保存按钮，保存这个文件")

        self.assertTrue(result.ok)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.summary, "已点击保存，画面出现保存成功提示。")
        self.assertEqual(result.goal, "点击保存按钮")
        self.assertTrue(result.finish_accepted)
        self.assertTrue(result.finish_verified)
        self.assertEqual(result.finish_verification, "verifier")
        self.assertEqual(result.finish_rejections, 0)
        self.assertEqual(result.action_steps, 1)
        self.assertEqual(result.verified_actions, 1)
        self.assertEqual(result.messages, ["好，我来点击保存。"])
        self.assertEqual(len(result.steps), 1)
        step = result.steps[0]
        self.assertEqual(step.tool, "visual_click")
        self.assertEqual(step.target, "对话框右下角的蓝色保存按钮")
        self.assertTrue(step.ok)
        self.assertTrue(step.executed)
        self.assertTrue(step.verified)
        self.assertEqual(step.reason, "ok")
        self.assertIsNotNone(step.pointer)
        self.assertEqual(step.pointer.attempts, 1)
        self.assertTrue(step.pointer.verified)

        # 执行序列：预览移动 → click_here；没有 OCR/UIA/旧工具
        self.assertEqual(h.executor.names, ["mouse_move", "click_here"])
        self.assertEqual(h.grounder.instructions, ["对话框右下角的蓝色保存按钮"])
        self.assertEqual(len(h.grounder.calls), 1)

        # 慢脑第二轮看到了新帧、历史与动作回执
        self.assertEqual(len(planner.calls), 2)
        ctx2 = planner.calls[1]
        self.assertIs(ctx2.frame, h.after)
        self.assertEqual(ctx2.step, 1)
        self.assertEqual(ctx2.instruction, "点击保存按钮，保存这个文件")
        self.assertEqual(ctx2.goal, "点击保存按钮")
        self.assertEqual(len(ctx2.history), 1)
        self.assertEqual(ctx2.last_observation["tool"], "visual_click")
        self.assertTrue(ctx2.last_observation["verified"])
        self.assertEqual(ctx2.last_observation["pointer"]["attempts"], 1)
        self.assertEqual(ctx2.last_observation["reason"], "ok")
        self.assertEqual(ctx2.finish_rejections, 0)

        # 验收器收到最新帧、真实步骤历史与摘要
        self.assertEqual(len(verifier_calls), 1)
        fctx = verifier_calls[0]
        self.assertIs(fctx.frame, h.after)
        self.assertEqual(fctx.instruction, "点击保存按钮，保存这个文件")
        self.assertEqual(fctx.summary, "已点击保存，画面出现保存成功提示。")
        self.assertEqual(len(fctx.steps), 1)
        self.assertEqual(fctx.steps[0].tool, "visual_click")
        self.assertEqual(fctx.attempt, 1)

        self.assertEqual(len(result.finish_attempts), 1)
        fa = result.finish_attempts[0]
        self.assertTrue(fa.accepted)
        self.assertTrue(fa.verified)
        self.assertEqual(fa.mode, "verifier")
        self.assertEqual(fa.reason, "看到保存成功提示")

    def test_planner_supplied_coordinates_are_ignored_in_agent_loop(self):
        planner = FakePlanner([
            {"tool": "visual_click", "target": "保存按钮", "x": 1, "y": 2, "clicks": 1},
            {"done": True, "summary": "已保存"},
        ])
        h = AgentHarness(planner, grounder=ScriptedGrounder([hit(confidence=0.9)]))
        result = h.agent.run("保存")
        self.assertTrue(result.ok)
        # 只使用了 grounder 给出的中心 (512,320) → 归一化 (500,500)，不是 planner 的 (1,2)
        self.assertEqual(h.executor.names, ["mouse_move", "click_here"])
        self.assertEqual(h.executor.calls[0]["args"], {"x": 500.0, "y": 500.0})
        self.assertNotIn("x", h.executor.calls[1]["args"])
        self.assertNotIn("x", result.steps[0].args)
        self.assertEqual(result.steps[0].pointer.center, (512.0, 320.0))

    def test_short_tool_batch_runs_in_order_then_finishes(self):
        planner = FakePlanner([
            {
                "goal": "保存文件",
                "steps": [
                    {"tool": "visual_click", "target": "对话框右下角的保存按钮"},
                    {"tool": "finish", "summary": "已保存。"},
                ],
            }
        ])
        verifier_calls = []

        def verifier(ctx):
            verifier_calls.append(ctx)
            return True

        h = AgentHarness(planner, grounder=ScriptedGrounder([hit(confidence=0.9)]), verifier=verifier)
        result = h.agent.run("保存文件")

        self.assertTrue(result.ok)
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(planner.calls), 1)  # 整个短序列 + finish 一次决策完成
        self.assertEqual(len(result.steps), 1)
        self.assertEqual(len(result.finish_attempts), 1)
        self.assertEqual(h.executor.names, ["mouse_move", "click_here"])
        self.assertEqual(len(verifier_calls), 1)
        self.assertEqual(len(verifier_calls[0].steps), 1)

    def test_agent_retries_grounding_once_then_succeeds(self):
        planner = FakePlanner([
            {"tool": "visual_click", "target": "保存按钮"},
            {"done": True, "summary": "已保存"},
        ])
        h = AgentHarness(
            planner,
            grounder=ScriptedGrounder([RuntimeError("first boom"), hit(confidence=0.9)]),
        )
        result = h.agent.run("保存")
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "completed")
        self.assertEqual(len(result.steps), 1)
        self.assertEqual(result.steps[0].pointer.attempts, 2)
        self.assertTrue(result.steps[0].verified)
        self.assertEqual(len(h.grounder.calls), 2)
        self.assertEqual(h.executor.names, ["mouse_move", "click_here"])  # 只点击一次
        self.assertEqual(result.finish_verification, "evidence")

    def test_agent_two_grounding_failures_stop_safely_and_skip_remaining_steps(self):
        planner = FakePlanner([
            {
                "goal": "点不存在的按钮",
                "steps": [
                    {"tool": "visual_click", "target": "不存在的按钮"},
                    {"tool": "type_text", "text": "不应该被输入"},
                ],
            },
            {"done": True, "summary": "不应到达这里"},
        ])
        h = AgentHarness(
            planner,
            grounder=ScriptedGrounder([
                {"ok": False, "error": "not found"},
                {"ok": False, "error": "not found"},
            ]),
        )
        result = h.agent.run("点不存在的按钮")

        self.assertFalse(result.ok)
        self.assertEqual(result.status, "step_failed")
        self.assertEqual(result.reason, "grounding_failed")
        self.assertFalse(result.finish_accepted)
        self.assertEqual(result.action_steps, 1)
        self.assertEqual(result.verified_actions, 0)
        self.assertEqual(len(result.steps), 1)
        step = result.steps[0]
        self.assertFalse(step.ok)
        self.assertFalse(step.executed)
        self.assertEqual(step.reason, "grounding_failed")
        self.assertEqual(step.pointer.attempts, 2)
        self.assertEqual(step.pointer.clicked_count, 0)
        # 安全：没有鼠标移动/点击，也没有执行批次里的下一步 type_text
        self.assertEqual(h.executor.calls, [])
        self.assertEqual(len(h.grounder.calls), 2)
        self.assertEqual(len(planner.calls), 1)
        self.assertEqual(result.finish_attempts, [])

    def test_agent_low_confidence_stops_without_click_and_asks_for_clarity(self):
        planner = FakePlanner([
            {"tool": "visual_click", "target": "那个按钮"},
            {"done": True, "summary": "不应到达这里"},
        ])
        h = AgentHarness(planner, grounder=ScriptedGrounder([hit(confidence=0.25)]))
        result = h.agent.run("点那个按钮")

        self.assertFalse(result.ok)
        self.assertEqual(result.status, "needs_clarification")
        self.assertTrue(result.needs_user)
        self.assertIn("那个按钮", result.question)
        self.assertEqual(result.reason, "low_confidence")
        self.assertEqual(result.action_steps, 1)
        self.assertEqual(len(result.steps), 1)
        step = result.steps[0]
        self.assertFalse(step.ok)
        self.assertFalse(step.executed)
        self.assertTrue(step.needs_clarification)
        self.assertEqual(step.pointer.reason, "low_confidence")
        # 只有预览移动，绝不点击；慢脑没有再被调用去“猜”
        self.assertEqual(h.executor.names, ["mouse_move"])
        self.assertEqual(len(planner.calls), 1)
        self.assertEqual(result.finish_attempts, [])

    def test_agent_unverified_click_feedback_lets_planner_correct(self):
        before = make_frame((30, 60, 90))
        after = make_frame((20, 220, 20))
        frames = FakeFrames(before)
        clicks = {"n": 0}

        def on_action(name, args):
            if name in {"click_here", "click"}:
                clicks["n"] += 1
                if clicks["n"] >= 2:  # 第一次点击画面不变（点偏/无效果）；第二次生效
                    frames.set(after)
                return {"ok": True, "detail": "clicked"}
            return None

        planner = FakePlanner([
            {"goal": "保存", "tool": "visual_click", "target": "可能点偏的保存按钮"},
            {"tool": "visual_click", "target": "对话框底部中央的蓝色保存按钮"},
            {"done": True, "summary": "已保存。"},
        ])
        verifier_calls = []

        def verifier(ctx):
            verifier_calls.append(ctx)
            return True

        h = AgentHarness(
            planner,
            frames=frames,
            on_action=on_action,
            grounder=ScriptedGrounder([hit(confidence=0.9), hit(bbox=(100, 100, 200, 160), confidence=0.92)]),
            verifier=verifier,
        )
        result = h.agent.run("保存")

        self.assertTrue(result.ok)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.action_steps, 2)
        self.assertEqual(result.verified_actions, 1)
        self.assertEqual(len(result.steps), 2)
        self.assertTrue(result.steps[0].ok)
        self.assertFalse(result.steps[0].verified)
        self.assertEqual(result.steps[0].reason, "clicked_no_visible_change")
        self.assertTrue(result.steps[1].verified)
        self.assertEqual(result.steps[1].reason, "ok")
        self.assertEqual(clicks["n"], 2)
        self.assertEqual(len(planner.calls), 3)
        # 第二轮慢脑明确看到了“已执行但未验证”的回执
        obs1 = planner.calls[1].last_observation
        self.assertTrue(obs1["ok"])
        self.assertTrue(obs1["executed"])
        self.assertFalse(obs1["verified"])
        self.assertEqual(obs1["reason"], "clicked_no_visible_change")
        self.assertEqual(len(planner.calls[1].history), 1)
        self.assertIs(planner.calls[1].frame, before)

    def test_agent_keyboard_scroll_steps_are_verified_by_new_frames(self):
        before = make_frame((30, 60, 90))
        f1 = make_frame((20, 200, 20))
        f2 = make_frame((200, 20, 20))
        f3 = make_frame((20, 20, 200))
        frames = FakeFrames(before)

        def on_action(name, args):
            if name == "type_text":
                frames.set(f1)
                return {"ok": True, "detail": "typed"}
            if name == "press_key":
                frames.set(f2)
                return {"ok": True, "detail": "pressed"}
            if name == "scroll":
                frames.set(f3)
                return {"ok": True, "detail": "scrolled"}
            return None

        planner = FakePlanner([
            {
                "goal": "输入并提交",
                "steps": [
                    {"tool": "type_text", "text": "hello"},
                    {"tool": "press_key", "key": "enter"},
                    {"tool": "scroll", "amount": -3, "target": "文件列表区域"},
                ],
            },
            {"done": True, "summary": "已输入并提交。"},
        ])
        verifier_calls = []

        def verifier(ctx):
            verifier_calls.append(ctx)
            return True

        h = AgentHarness(
            planner,
            frames=frames,
            on_action=on_action,
            grounder=ScriptedGrounder([hit(bbox=(100, 100, 200, 160), confidence=0.9)]),
            verifier=verifier,
        )
        result = h.agent.run("输入 hello 并回车，然后向下滚动")

        self.assertTrue(result.ok)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.action_steps, 3)
        self.assertEqual(result.verified_actions, 3)
        self.assertEqual([s.tool for s in result.steps], ["type_text", "press_key", "scroll"])
        self.assertTrue(all(s.ok and s.executed and s.verified for s in result.steps))
        self.assertTrue(all(s.reason == "ok" for s in result.steps))
        # 滚动带 target：先由快眼定位并预览移动（不点击），再在当前位置滚动
        self.assertEqual(h.executor.names, ["type_text", "press_key", "mouse_move", "scroll"])
        self.assertEqual(h.executor.args_for("type_text")[0], {"text": "hello"})
        self.assertEqual(h.executor.args_for("press_key")[0], {"key": "enter"})
        self.assertEqual(h.executor.args_for("scroll")[0], {"amount": -3})
        self.assertEqual(h.executor.args_for("mouse_move")[0], {"x": 146.484, "y": 203.125})
        self.assertEqual(h.grounder.instructions, ["文件列表区域"])
        self.assertNotIn("click_here", h.executor.names)
        self.assertNotIn("click", h.executor.names)
        self.assertEqual(len(planner.calls), 2)
        self.assertIs(planner.calls[1].frame, f3)
        self.assertEqual(len(verifier_calls), 1)

    def test_agent_scroll_low_confidence_target_does_not_scroll(self):
        planner = FakePlanner([
            {"tool": "scroll", "amount": 5, "target": "文件列表区域"},
            {"done": True, "summary": "不应到达这里"},
        ])
        h = AgentHarness(planner, grounder=ScriptedGrounder([hit(confidence=0.3)]))
        result = h.agent.run("向下滚动文件列表")
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "needs_clarification")
        self.assertTrue(result.needs_user)
        self.assertEqual(result.reason, "low_confidence")
        self.assertEqual(h.executor.names, ["mouse_move"])  # 只预览，不滚动
        self.assertNotIn("scroll", h.executor.names)
        self.assertEqual(len(planner.calls), 1)

    def test_agent_drag_step_and_wait(self):
        before = make_frame((30, 60, 90))
        after = make_frame((20, 20, 200))
        frames = FakeFrames(before)

        def on_action(name, args):
            if name == "drag":
                frames.set(after)
                return {"ok": True, "detail": "dragged"}
            if name == "wait":
                return {"ok": True, "detail": "waited"}
            return None

        planner = FakePlanner([
            {"tool": "drag", "from_target": "桌面上的文件图标", "to_target": "桌面右下角的回收站图标"},
            {"tool": "wait", "seconds": 0.4},
            {"done": True, "summary": "已拖到回收站。"},
        ])
        verifier_calls = []

        def verifier(ctx):
            verifier_calls.append(ctx)
            return True

        h = AgentHarness(
            planner,
            frames=frames,
            on_action=on_action,
            grounder=ScriptedGrounder([
                hit(bbox=(100, 100, 200, 160), confidence=0.9),
                hit(bbox=(500, 300, 600, 360), confidence=0.9),
            ]),
            verifier=verifier,
        )
        result = h.agent.run("把文件拖进回收站")

        self.assertTrue(result.ok)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.action_steps, 2)
        self.assertEqual([s.tool for s in result.steps], ["drag", "wait"])
        self.assertTrue(result.steps[0].executed)
        self.assertTrue(result.steps[0].verified)
        self.assertFalse(result.steps[1].verified)  # wait 不产生“可见效果”证据
        self.assertEqual(result.steps[1].reason, "waited")
        self.assertEqual(h.executor.names, ["mouse_move", "drag", "wait"])
        self.assertEqual(h.executor.args_for("wait")[0], {"seconds": 0.4})
        self.assertEqual(h.grounder.instructions, ["桌面上的文件图标", "桌面右下角的回收站图标"])
        # finish 时的最新帧是 wait 之后取到的（仍是 after）
        self.assertIs(verifier_calls[0].frame, after)


# ---------------------------------------------------------------------------
# PureVisionAgent：finish 验收
# ---------------------------------------------------------------------------
class AgentFinishAcceptanceTests(unittest.TestCase):
    def test_evidence_mode_accepts_finish_after_verified_action(self):
        planner = FakePlanner([
            {"goal": "保存", "tool": "visual_click", "target": "保存按钮"},
            {"done": True, "summary": "已保存。"},
        ])
        h = AgentHarness(planner, grounder=ScriptedGrounder([hit(confidence=0.9)]))
        result = h.agent.run("保存")
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "completed")
        self.assertTrue(result.finish_accepted)
        self.assertFalse(result.finish_verified)  # 没有 verifier：仅画面证据，不声称语义已验证
        self.assertEqual(result.finish_verification, "evidence")
        self.assertEqual(result.finish_rejections, 0)
        self.assertEqual(len(result.finish_attempts), 1)
        fa = result.finish_attempts[0]
        self.assertTrue(fa.accepted)
        self.assertFalse(fa.verified)
        self.assertEqual(fa.mode, "evidence")
        self.assertEqual(fa.reason, "last_action_verified")

    def test_evidence_mode_rejects_self_report_twice_then_reports_unverified(self):
        before = make_frame((30, 60, 90))
        frames = FakeFrames(before)  # 点击后画面不变
        planner = FakePlanner([
            {"goal": "保存", "tool": "visual_click", "target": "保存按钮"},
            {"done": True, "summary": "已经保存成功啦！"},
            {"done": True, "summary": "真的已经保存成功了！"},
        ])
        h = AgentHarness(
            planner,
            frames=frames,
            on_action=lambda name, args: None,  # 点击成功派发但画面不变
            grounder=ScriptedGrounder([hit(confidence=0.95)]),
        )
        result = h.agent.run("保存文件")

        # 仅模型自述成功不算成功 → 两次 finish 均被拒 → 明确报未验证，不虚报 ok
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "unverified")
        self.assertFalse(result.finish_accepted)
        self.assertFalse(result.finish_verified)
        self.assertEqual(result.finish_verification, "evidence")
        self.assertEqual(result.finish_rejections, 2)
        self.assertEqual(len(result.finish_attempts), 2)
        self.assertTrue(all(a.accepted is False for a in result.finish_attempts))
        self.assertTrue(all(a.mode == "evidence" for a in result.finish_attempts))
        self.assertIn("finish_unverified", result.reason)
        self.assertIn("finish_unverified", result.finish_attempts[0].reason)
        # 只点了一次（未验证不自动重点）；慢脑被叫了 3 次：点击 + 两次 finish
        self.assertEqual(h.grounder.calls.__len__(), 1)
        self.assertEqual(h.executor.names, ["mouse_move", "click_here"])
        self.assertEqual(len(planner.calls), 3)
        self.assertEqual(len(result.steps), 1)
        self.assertFalse(result.steps[0].verified)
        self.assertEqual(result.verified_actions, 0)
        # 慢脑第二次、第三次调用都明确看到 finish 被拒的反馈
        self.assertTrue(planner.calls[2].last_observation["finish_rejected"])
        self.assertEqual(planner.calls[2].finish_rejections, 1)
        self.assertIn("finish_unverified", planner.calls[2].last_observation["reason"])
        self.assertEqual(planner.calls[2].last_observation["summary"], "已经保存成功啦！")

    def test_evidence_mode_rejects_unverified_keyboard_action(self):
        # type_text 后画面完全没变 → 没有效果证据 → finish 被拒，不虚报
        planner = FakePlanner([
            {"tool": "type_text", "text": "hello"},
            {"done": True, "summary": "已输入"},
            {"done": True, "summary": "已输入"},
        ])
        h = AgentHarness(planner, executor=FakeExecutor(on_action=None))
        result = h.agent.run("输入 hello")
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "unverified")
        self.assertEqual(len(result.steps), 1)
        self.assertTrue(result.steps[0].ok)
        self.assertFalse(result.steps[0].verified)
        self.assertEqual(result.steps[0].reason, "executed_no_visible_change")
        self.assertEqual(result.finish_rejections, 2)
        self.assertEqual(h.executor.names, ["type_text"])

    def test_evidence_mode_only_wait_actions_then_finish(self):
        planner = FakePlanner([
            {"tool": "wait", "seconds": 0.3},
            {"done": True, "summary": "加载完成"},
        ])
        h = AgentHarness(planner, executor=FakeExecutor())
        result = h.agent.run("等加载完成")
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.finish_verification, "evidence")
        self.assertFalse(result.finish_verified)
        self.assertEqual(result.finish_attempts[0].reason, "only_wait_actions")
        self.assertEqual(h.executor.names, ["wait"])

    def test_verifier_rejects_first_finish_then_accepts_after_correction(self):
        verifier_calls = []

        def verifier(ctx):
            verifier_calls.append(ctx)
            if len(verifier_calls) == 1:
                return (False, "还没有看到保存成功提示")
            return (True, "看到‘保存成功’提示")

        planner = FakePlanner([
            {"goal": "保存", "tool": "finish", "summary": "已保存。"},
            {"tool": "visual_click", "target": "对话框右下角的保存按钮"},
            {"done": True, "summary": "已保存。"},
        ])
        h = AgentHarness(
            planner,
            grounder=ScriptedGrounder([hit(confidence=0.9)]),
            verifier=verifier,
        )
        result = h.agent.run("保存文件")

        self.assertTrue(result.ok)
        self.assertEqual(result.status, "completed")
        self.assertTrue(result.finish_accepted)
        self.assertTrue(result.finish_verified)
        self.assertEqual(result.finish_verification, "verifier")
        self.assertEqual(result.finish_rejections, 1)
        self.assertEqual(len(result.finish_attempts), 2)
        first, second = result.finish_attempts
        self.assertFalse(first.accepted)
        self.assertEqual(first.mode, "verifier")
        self.assertEqual(first.reason, "还没有看到保存成功提示")
        self.assertTrue(second.accepted)
        self.assertTrue(second.verified)
        # 拒绝后慢脑被告知原因并做了修正动作，而不是干等
        self.assertEqual(len(planner.calls), 3)
        ctx2 = planner.calls[1]
        self.assertTrue(ctx2.last_observation["finish_rejected"])
        self.assertEqual(ctx2.last_observation["reason"], "还没有看到保存成功提示")
        self.assertEqual(ctx2.finish_rejections, 1)
        self.assertEqual(ctx2.step, 0)
        self.assertEqual(len(ctx2.history), 0)
        # 验收器第一次看到的是动作前的帧，第二次看到的是点击后的新帧
        self.assertEqual(len(verifier_calls), 2)
        self.assertIs(verifier_calls[0].frame, h.before)
        self.assertIs(verifier_calls[1].frame, h.after)
        self.assertEqual(verifier_calls[0].steps, ())
        self.assertEqual(len(verifier_calls[1].steps), 1)
        self.assertEqual(verifier_calls[1].attempt, 2)
        self.assertEqual(verifier_calls[1].finish_rejections, 1)
        self.assertEqual(h.executor.names, ["mouse_move", "click_here"])

    def test_verifier_rejections_exhausted_reports_unverified(self):
        verifier_calls = []

        def verifier(ctx):
            verifier_calls.append(ctx)
            return (False, "状态未达成：目标窗口没有出现")

        planner = FakePlanner([
            {"tool": "finish", "summary": "已完成。"},
            {"tool": "finish", "summary": "真的完成了。"},
            {"tool": "finish", "summary": "不应到达这里。"},
        ])
        h = AgentHarness(planner, verifier=verifier)
        result = h.agent.run("打开某个窗口")

        self.assertFalse(result.ok)
        self.assertEqual(result.status, "unverified")
        self.assertFalse(result.finish_accepted)
        self.assertFalse(result.finish_verified)
        self.assertEqual(result.finish_verification, "verifier")
        self.assertEqual(result.finish_rejections, 2)
        self.assertEqual(len(result.finish_attempts), 2)
        self.assertEqual(len(verifier_calls), 2)
        self.assertEqual(len(planner.calls), 2)
        self.assertIn("状态未达成", result.reason)
        self.assertEqual(result.steps, [])
        self.assertEqual(result.action_steps, 0)
        self.assertEqual(h.executor.calls, [])

    def test_verifier_exception_is_treated_as_rejection_not_crash(self):
        def broken_verifier(ctx):
            raise RuntimeError("verifier backend down")

        planner = FakePlanner([
            {"tool": "finish", "summary": "完成"},
            {"tool": "finish", "summary": "完成"},
        ])
        h = AgentHarness(planner, verifier=broken_verifier)
        result = h.agent.run("任务")
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "unverified")
        self.assertEqual(result.finish_rejections, 2)
        self.assertIn("verifier_error", result.finish_attempts[0].reason)
        self.assertIn("verifier backend down", result.finish_attempts[0].reason)

    def test_planner_verify_finish_method_is_auto_used(self):
        verifier_calls = []

        def verify_finish(ctx):
            verifier_calls.append(ctx)
            return {"accepted": True, "reason": "慢脑验收通过"}

        planner = FakePlanner([
            {"tool": "visual_click", "target": "保存按钮"},
            {"done": True, "summary": "已保存"},
        ], verifier=verify_finish)
        h = AgentHarness(planner, grounder=ScriptedGrounder([hit(confidence=0.9)]))
        result = h.agent.run("保存")
        self.assertTrue(result.ok)
        self.assertTrue(result.finish_verified)
        self.assertEqual(result.finish_verification, "verifier")
        self.assertEqual(result.finish_attempts[0].reason, "慢脑验收通过")
        self.assertEqual(len(verifier_calls), 1)

    def test_finish_success_false_reports_honest_failure_without_verifier(self):
        verifier_calls = []

        def verifier(ctx):  # 不应被调用：慢脑已如实报告失败
            verifier_calls.append(ctx)
            return True

        planner = FakePlanner([
            {"tool": "finish", "success": False, "summary": "没找到保存按钮，任务未完成。"},
        ])
        h = AgentHarness(planner, verifier=verifier)
        result = h.agent.run("保存文件")

        self.assertFalse(result.ok)
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.summary, "没找到保存按钮，任务未完成。")
        self.assertEqual(result.reason, "planner_reported_failure")
        self.assertTrue(result.finish_accepted)
        self.assertFalse(result.finish_verified)
        self.assertEqual(result.finish_verification, "declared")
        self.assertEqual(result.finish_rejections, 0)
        self.assertEqual(len(result.finish_attempts), 1)
        fa = result.finish_attempts[0]
        self.assertTrue(fa.accepted)
        self.assertFalse(fa.verified)
        self.assertEqual(fa.mode, "declared")
        self.assertEqual(fa.reason, "planner_reported_failure")
        self.assertEqual(verifier_calls, [])  # 如实报失败不需要“完成验收”
        self.assertEqual(h.executor.calls, [])

    def test_declared_mode_trusts_planner_when_evidence_requirement_disabled(self):
        planner = FakePlanner([
            {"tool": "visual_click", "target": "保存按钮"},
            {"done": True, "summary": "已保存"},
        ])
        h = AgentHarness(
            planner,
            grounder=ScriptedGrounder([hit(confidence=0.9)]),
            require_finish_evidence=False,
            executor=FakeExecutor(),  # 画面不变
        )
        result = h.agent.run("保存")
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.finish_verification, "declared")
        self.assertFalse(result.finish_verified)
        self.assertEqual(result.finish_attempts[0].mode, "declared")
        self.assertEqual(result.finish_attempts[0].reason, "planner_declared")


# ---------------------------------------------------------------------------
# PureVisionAgent：ask_user / 非法决策 / 步数上限 / 打断 / 撤销
# ---------------------------------------------------------------------------
class AgentSafetyTests(unittest.TestCase):
    def test_ask_user_returns_needs_user(self):
        planner = FakePlanner([
            {"tool": "ask_user", "question": "要保存到桌面还是文档文件夹？"},
            {"done": True, "summary": "不应到达这里"},
        ])
        h = AgentHarness(planner)
        result = h.agent.run("保存文件")
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "needs_user")
        self.assertTrue(result.needs_user)
        self.assertEqual(result.question, "要保存到桌面还是文档文件夹？")
        self.assertEqual(result.reason, "ask_user")
        self.assertEqual(result.steps, [])
        self.assertEqual(result.finish_attempts, [])
        self.assertEqual(h.executor.calls, [])
        self.assertEqual(len(planner.calls), 1)

    def test_planner_error_and_invalid_decisions_stop_safely(self):
        # 1) 慢脑异常 → planner_error，不执行任何动作
        h = AgentHarness(FakePlanner([RuntimeError("llm down")]))
        result = h.agent.run("保存")
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "planner_error")
        self.assertIn("RuntimeError: llm down", result.reason)
        self.assertEqual(result.steps, [])
        self.assertEqual(h.executor.calls, [])

        # 2) 旧坐标工具 click(x,y) → invalid_decision，绝不执行
        h2 = AgentHarness(FakePlanner([{"tool": "click", "x": 100, "y": 200}]))
        r2 = h2.agent.run("点一下")
        self.assertFalse(r2.ok)
        self.assertEqual(r2.status, "invalid_decision")
        self.assertIn("click", r2.reason)
        self.assertEqual(h2.executor.calls, [])
        self.assertEqual(h2.grounder.calls, [])

        # 3) visual_click 缺 target → invalid_decision
        h3 = AgentHarness(FakePlanner([{"tool": "visual_click", "clicks": 1}]))
        r3 = h3.agent.run("点一下")
        self.assertFalse(r3.ok)
        self.assertEqual(r3.status, "invalid_decision")
        self.assertIn("target", r3.reason)
        self.assertEqual(h3.executor.calls, [])

        # 4) 空计划 → invalid_decision
        h4 = AgentHarness(FakePlanner([{"goal": "空计划"}]))
        r4 = h4.agent.run("随便")
        self.assertFalse(r4.ok)
        self.assertEqual(r4.status, "invalid_decision")
        self.assertEqual(h4.executor.calls, [])

    def test_planner_calling_unknown_or_coordinate_only_tool_never_touches_executor(self):
        for bad in (
            {"tool": "click_text", "text": "保存"},
            {"tool": "mouse_move", "x": 1, "y": 2},
            {"tool": "open_app", "name": "记事本"},
            {"tool": "drag", "from_x": 1, "from_y": 2, "to_x": 3, "to_y": 4},
            {"tool": "visual_pointer", "target": "保存"},
        ):
            with self.subTest(tool=bad["tool"]):
                h = AgentHarness(FakePlanner([bad]))
                result = h.agent.run("任务")
                self.assertFalse(result.ok)
                self.assertEqual(result.status, "invalid_decision")
                self.assertEqual(h.executor.calls, [])
                self.assertEqual(h.grounder.calls, [])

    def test_max_steps_stops_remaining_batch_and_never_executes_extra(self):
        before = make_frame((30, 60, 90))
        frames = FakeFrames(before)
        colors = [(200, 10, 10), (10, 200, 10), (10, 10, 200)]
        idx = {"n": 0}

        def on_action(name, args):
            if name == "click_here":
                i = idx["n"]
                idx["n"] += 1
                if i < len(colors):
                    frames.set(make_frame(colors[i]))
                return {"ok": True, "detail": "clicked"}
            return None

        planner = FakePlanner([
            {
                "goal": "连点三次",
                "steps": [
                    {"tool": "visual_click", "target": "按钮一"},
                    {"tool": "visual_click", "target": "按钮二"},
                    {"tool": "visual_click", "target": "按钮三"},
                ],
            },
            {"done": True, "summary": "不应到达这里"},
        ])
        h = AgentHarness(
            planner,
            frames=frames,
            on_action=on_action,
            grounder=ScriptedGrounder(default=hit(confidence=0.9)),
            max_steps=2,
        )
        result = h.agent.run("连点三次")

        self.assertFalse(result.ok)
        self.assertEqual(result.status, "max_steps")
        self.assertIn("max_steps_exceeded: 2", result.reason)
        self.assertEqual(result.action_steps, 2)
        self.assertEqual(len(result.steps), 2)
        self.assertEqual(len(h.grounder.calls), 2)
        self.assertEqual(idx["n"], 2)  # 第三个动作没有执行
        self.assertEqual(len(planner.calls), 1)
        self.assertTrue(result.steps[0].verified and result.steps[1].verified)

    def test_finish_is_allowed_at_step_budget(self):
        # 2 个点击 + finish 在同一批；max_steps=2 → 两个动作执行完后仍允许 finish 验收
        planner = FakePlanner([
            {
                "goal": "两次点击后完成",
                "steps": [
                    {"tool": "visual_click", "target": "按钮一"},
                    {"tool": "visual_click", "target": "按钮二"},
                    {"tool": "finish", "summary": "已完成。"},
                ],
            }
        ])
        verifier_calls = []

        def verifier(ctx):
            verifier_calls.append(ctx)
            return True

        h = AgentHarness(
            planner,
            grounder=ScriptedGrounder(default=hit(confidence=0.9)),
            verifier=verifier,
            max_steps=2,
        )
        result = h.agent.run("点两个按钮")
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "completed")
        self.assertEqual(result.action_steps, 2)
        self.assertEqual(len(planner.calls), 1)
        self.assertEqual(len(verifier_calls), 1)

    def test_request_stop_between_steps_returns_cancelled(self):
        planner = FakePlanner([
            {"goal": "保存", "tool": "visual_click", "target": "保存按钮"},
        ])
        h = AgentHarness(planner, grounder=ScriptedGrounder([hit(confidence=0.9)]))
        agent = h.agent

        def stop_then_finish(ctx):
            agent.request_stop("barge_in")
            return {"done": True, "summary": "不应完成"}

        planner.script.append(stop_then_finish)
        result = agent.run("保存")

        self.assertFalse(result.ok)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.reason, "barge_in")
        self.assertEqual(len(result.steps), 1)
        self.assertEqual(len(planner.calls), 2)
        self.assertEqual(result.finish_attempts, [])
        self.assertEqual(h.executor.names, ["mouse_move", "click_here"])

    def test_request_stop_during_executor_aborts_cleanly(self):
        planner = FakePlanner([
            {"tool": "visual_click", "target": "保存按钮"},
            {"done": True, "summary": "不应完成"},
        ])
        h = AgentHarness(planner, grounder=ScriptedGrounder([hit(confidence=0.9)]))
        agent = h.agent

        def on_action(name, args):
            if name == "click_here":
                agent.request_stop("stop_button")
                return {"ok": True, "detail": "clicked but aborted"}
            return None

        h.executor.on_action = on_action
        result = agent.run("保存")

        self.assertFalse(result.ok)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.reason, "stop_button")
        self.assertEqual(len(result.steps), 1)
        self.assertEqual(result.steps[0].reason, "cancelled")
        self.assertIn("cancelled", [a.reason for a in result.steps[0].pointer.attempt_log])
        # 取消后不再调用慢脑继续规划
        self.assertEqual(len(planner.calls), 1)

    def test_request_undo_placeholder_stops_with_undo_requested(self):
        planner = FakePlanner([
            {"tool": "visual_click", "target": "保存按钮"},
        ])
        h = AgentHarness(planner, grounder=ScriptedGrounder([hit(confidence=0.9)]))
        agent = h.agent

        def undo_then_finish(ctx):
            agent.request_undo()
            return {"done": True, "summary": "不应完成"}

        planner.script.append(undo_then_finish)
        result = agent.run("保存")

        self.assertFalse(result.ok)
        self.assertEqual(result.status, "undo_requested")
        self.assertTrue(result.undo_requested)
        self.assertEqual(result.reason, "user_undo")
        self.assertEqual(len(result.steps), 1)
        self.assertEqual(result.steps[0].tool, "visual_click")
        self.assertEqual(len(planner.calls), 2)
        self.assertEqual(result.finish_attempts, [])

    def test_should_stop_callback_interrupts_before_first_planner_call(self):
        planner = FakePlanner([{"tool": "visual_click", "target": "保存按钮"}])
        h = AgentHarness(planner, grounder=ScriptedGrounder([hit(confidence=0.9)]), should_stop=lambda: True)
        result = h.agent.run("保存")
        self.assertFalse(result.ok)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.reason, "user_stop")
        self.assertEqual(result.steps, [])
        self.assertEqual(planner.calls, [])
        self.assertEqual(h.executor.calls, [])

    def test_run_clears_previous_interrupt_flags(self):
        planner = FakePlanner([
            {"tool": "visual_click", "target": "保存按钮"},
            {"done": True, "summary": "已保存"},
        ])
        h = AgentHarness(planner, grounder=ScriptedGrounder([hit(confidence=0.9)]))
        agent = h.agent
        agent.request_stop("stale")
        result = agent.run("保存")
        # 新的一轮任务开始时会清空旧的停止标记，不会被上一次的残留标记误取消
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "completed")

    def test_frame_unavailable_and_empty_instruction_guards(self):
        planner = FakePlanner([{"tool": "visual_click", "target": "保存按钮"}])
        h = AgentHarness(planner)
        h.frames.set(None)
        r = h.agent.run("保存")
        self.assertFalse(r.ok)
        self.assertEqual(r.status, "frame_unavailable")
        self.assertEqual(planner.calls, [])

        h2 = AgentHarness(FakePlanner([]))
        r2 = h2.agent.run("   ")
        self.assertFalse(r2.ok)
        self.assertEqual(r2.status, "invalid_instruction")
        self.assertEqual(h2.executor.calls, [])

    def test_on_event_emits_structured_lifecycle_events(self):
        events = []
        planner = FakePlanner([
            {"goal": "保存", "tool": "visual_click", "target": "保存按钮"},
            {"done": True, "summary": "已保存"},
        ])
        h = AgentHarness(
            planner,
            grounder=ScriptedGrounder([hit(confidence=0.9)]),
            on_event=events.append,
        )
        result = h.agent.run("保存")
        self.assertTrue(result.ok)
        kinds = [e["type"] for e in events]
        for expected in ["task_start", "planner_request", "plan", "action", "finish_attempt", "task_end"]:
            self.assertIn(expected, kinds)
        end = events[-1]
        self.assertEqual(end["type"], "task_end")
        self.assertTrue(end["ok"])
        self.assertEqual(end["status"], "completed")
        self.assertEqual(end["finish_verification"], "evidence")
        json.dumps(events, ensure_ascii=False)  # 事件必须可序列化
        action_event = next(e for e in events if e["type"] == "action")
        self.assertEqual(action_event["action"]["tool"], "visual_click")
        self.assertTrue(action_event["action"]["verified"])

    def test_on_event_callback_exception_does_not_break_agent(self):
        def broken(_event):
            raise RuntimeError("telemetry sink down")

        planner = FakePlanner([
            {"tool": "visual_click", "target": "保存按钮"},
            {"done": True, "summary": "已保存"},
        ])
        h = AgentHarness(
            planner,
            grounder=ScriptedGrounder([hit(confidence=0.9)]),
            on_event=broken,
        )
        result = h.agent.run("保存")
        self.assertTrue(result.ok)
        self.assertEqual(result.status, "completed")


# ---------------------------------------------------------------------------
# 少量模块级纯函数 / 数据类测试
# ---------------------------------------------------------------------------
class ModuleUtilityTests(unittest.TestCase):
    def test_frame_size_handles_pil_ndarray_and_wrapper(self):
        img = make_frame(size=(800, 600))
        self.assertEqual(frame_size(img), (800, 600))
        arr = np.zeros((600, 800, 3), dtype=np.uint8)
        self.assertEqual(frame_size(arr), (800, 600))
        self.assertEqual(frame_size(np.zeros((600, 800), dtype=np.uint8)), (800, 600))

        class Wrapper:
            width = 800
            height = 600
            jpeg = b""
            image = img

        self.assertEqual(frame_size(Wrapper()), (800, 600))
        with self.assertRaises(TypeError):
            frame_size(object())

    def test_frame_change_returns_none_for_bad_frames_instead_of_raising(self):
        good = make_frame()
        self.assertIsNone(frame_change(good, "not-a-frame"))
        self.assertIsNone(frame_change(None, good))
        # 相同帧 → 零变化
        same = frame_change(good, good.copy())
        self.assertIsNotNone(same)
        self.assertEqual(same.mean_diff, 0.0)
        self.assertEqual(same.changed_ratio, 0.0)
        self.assertFalse(is_visual_change(same))

    def test_to_dict_round_trip_json_for_all_structures(self):
        planner = FakePlanner([
            {"goal": "保存", "tool": "visual_click", "target": "保存按钮"},
            {"done": True, "summary": "已保存"},
        ])
        h = AgentHarness(planner, grounder=ScriptedGrounder([hit(confidence=0.9)]))
        result = h.agent.run("保存")
        blob = json.dumps(result.to_dict(), ensure_ascii=False)
        data = json.loads(blob)
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "completed")
        self.assertEqual(data["steps"][0]["tool"], "visual_click")
        self.assertEqual(data["steps"][0]["pointer"]["attempts"], 1)
        self.assertEqual(data["finish_attempts"][0]["mode"], "evidence")
        self.assertNotIn("frame", data)  # 结果不含原始帧像素
        self.assertTrue(result.ok)

    def test_protocol_runtime_checks(self):
        self.assertTrue(isinstance(FakePlanner([]), vp.Planner))
        self.assertTrue(isinstance(ScriptedGrounder([]), vp.FastPointer) is False)
        pointer = FastVisualPointer(ScriptedGrounder([]), FakeExecutor(), clock=FakeClock())
        self.assertTrue(isinstance(pointer, vp.FastPointer))
        if GroundingResult is not None:
            self.assertTrue(isinstance(ContractGrounder([]), vp.Grounder))


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""落子 Luozi v2.0 语音意图解析 / 交互状态机测试。

只依赖标准库 ``unittest``（项目 venv 未安装 pytest，勿依赖 pytest）。

运行方式（在 luozi/ 目录下）::

    .venv\\Scripts\\python.exe -m unittest discover -s tests -p "test_voice_intents.py" -v
    .venv\\Scripts\\python.exe tests\\test_voice_intents.py -v
"""

from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from voice_intents import (  # noqa: E402
    STATES,
    Correction,
    Intent,
    IntentResult,
    ParseContext,
    PendingConfirmation,
    VoiceDecision,
    VoiceHooks,
    VoiceInteractionState,
    normalize_text,
    parse_intent,
)

TASK = "打开记事本"


def parse(text: str, *, pending: bool = False, step: float = 40.0) -> IntentResult:
    """纯函数解析；pending=True 模拟“正在等用户确认”。"""
    return parse_intent(text, context=ParseContext(pending_confirmation=pending), nudge_step_px=step)


class Recorder:
    """记录所有 hook 调用 + 可控时钟 + 常用驱动方法的测试夹具。"""

    def __init__(self, *, clock0: float = 100.0, step_px: float = 40.0) -> None:
        self.calls: list[tuple] = []
        self.clock = [clock0]
        self.hooks = VoiceHooks(
            on_cancel=lambda reason, d: self.calls.append(("cancel", reason)),
            on_stop=lambda d: self.calls.append(("stop",)),
            on_pause=lambda d: self.calls.append(("pause",)),
            on_resume=lambda d: self.calls.append(("resume",)),
            on_retry=lambda d: self.calls.append(("retry",)),
            on_correct=lambda c, d: self.calls.append(("correct", c)),
            on_undo=lambda n, actions, d: self.calls.append(("undo", n, list(actions))),
            on_confirm=lambda p, d: self.calls.append(("confirm", p.prompt)),
            on_reject=lambda p, d: self.calls.append(("reject", p.prompt)),
            on_task=lambda t, d: self.calls.append(("task", t)),
            on_instruction=lambda t, d: self.calls.append(("instruction", t)),
            on_cue=lambda cue, d: self.calls.append(("cue", cue)),
        )
        self.s = VoiceInteractionState(self.hooks, clock=lambda: self.clock[0], nudge_step_px=step_px)

    # -- 驱动 -------------------------------------------------------------
    def tick(self, dt: float = 1.0) -> float:
        self.clock[0] += dt
        return self.clock[0]

    def say(self, text: str, dt: float = 1.0) -> VoiceDecision:
        """完整句 / 纯文本输入（apply + flush）。"""
        return self.s.submit(text, now=self.tick(dt))

    def feed(self, text: str, dt: float = 0.2) -> VoiceDecision:
        """一个 ASR 碎片 / partial。"""
        return self.s.apply(text, now=self.tick(dt))

    def flush(self, dt: float = 0.2) -> VoiceDecision | None:
        return self.s.flush(now=self.tick(dt))

    # -- 观察 -------------------------------------------------------------
    def names(self) -> list[str]:
        return [c[0] for c in self.calls]

    def clear(self) -> None:
        self.calls.clear()

    def start_task(self, task: str = TASK) -> None:
        """进入 listening → 开始任务 → planning → acting，并清空记录。"""
        self.s.start_listening()
        self.clear()
        self.s.submit(task, now=self.tick(1.0))
        self.s.begin_planning()
        self.s.begin_acting()
        self.clear()

    def begin_acting(self) -> None:
        self.s.begin_planning()
        self.s.begin_acting()

    def ask(self, prompt: str = "确定要删除这个文件吗？", resume_state: str = "acting") -> None:
        self.s.ask_confirmation(prompt, resume_state=resume_state, now=self.tick(0.5))
        self.clear()

    def confirm_hook_calls(self) -> int:
        return sum(1 for c in self.calls if c[0] == "confirm")


# =========================================================================== #
# 一、纯函数 parse_intent：意图表与边界
# =========================================================================== #


class NormalizationTests(unittest.TestCase):
    def test_normalize_text_removes_punctuation_and_width(self):
        self.assertEqual(normalize_text(" 往右，一点！ "), "往右一点")
        self.assertEqual(normalize_text("ＯＫ"), "ok")
        self.assertEqual(normalize_text("算了吧。。。"), "算了吧")

    def test_empty_and_punctuation_only_are_ignored(self):
        for raw in ["", "   ", "……", "，。！？"]:
            r = parse(raw)
            self.assertEqual(r.intent, Intent.IGNORE, raw)
            self.assertFalse(r.incomplete, raw)

    def test_pure_filler_is_ignored_but_marked_incomplete(self):
        for raw in ["嗯", "呃", "啊", "哦", "呃呃"]:
            r = parse(raw)
            self.assertEqual(r.intent, Intent.IGNORE, raw)
            self.assertTrue(r.incomplete, raw)

    def test_parse_is_pure_and_deterministic(self):
        a = parse("往右一点")
        b = parse("往右一点")
        self.assertEqual(a, b)
        self.assertIsInstance(a, IntentResult)

    def test_fullwidth_english_ok_is_confirm(self):
        self.assertEqual(parse("ＯＫ").intent, Intent.CONFIRM)


class StopIntentTests(unittest.TestCase):
    def test_stop_examples(self):
        samples = [
            "停", "停下", "停下来", "停止", "停住", "停止执行",
            "别动", "不要动", "别乱动", "不要动了", "别动它",
            "算了", "算了不做了", "算了吧", "算了我自己来", "那就算了", "算了，不要了",
            "不要了", "不要啦", "不用了", "不必了", "不需要了",
            "不做了", "不弄了", "不搞了", "不点了", "不想做了",
            "取消", "取消任务", "取消操作", "取消当前任务", "取消掉",
            "别做了", "别弄了", "别点了", "别再继续了", "别继续了",
            "不要做了", "不要点了", "不要继续了", "不要再做了",
            "别这样", "不要这样", "打住", "住手", "停手", "停停停",
            "结束任务", "终止", "先停", "停下吧", "停止监听",
            "stop", "cancel",
        ]
        for text in samples:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.STOP, f"{text} -> {r.intent} ({r.rule})")
                self.assertFalse(r.incomplete, text)
                self.assertEqual(r.rule, "stop.exact")

    def test_stop_is_immediate_and_not_incomplete(self):
        r = parse("停")
        self.assertFalse(r.incomplete)
        self.assertGreaterEqual(r.confidence, 0.95)

    def test_bare_ting_yixia_is_pause_not_stop(self):
        # “停一下/停一停/先停一下”是暂停（可继续），不是永久停。
        for text in ["停一下", "停一停", "先停一下", "停停", "先停停"]:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.PAUSE, f"{text} -> {r.intent}")
        # 但“停下/停下吧/先停”是 stop。
        for text in ["停下", "停下吧", "先停"]:
            with self.subTest(text=text):
                self.assertEqual(parse(text).intent, Intent.STOP, text)

    def test_negative_stop_guard_means_resume_not_stop(self):
        # “不要停/别停/不要暂停/不要取消”语义是继续。
        samples = [
            "不要停", "别停", "不要停下来", "不要暂停", "别暂停",
            "不要取消", "别取消", "不要取消了", "千万别停", "不能停", "不许停",
            "不要停，继续", "不要停继续做", "别停，继续做", "不要停止",
        ]
        for text in samples:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.RESUME, f"{text} -> {r.intent} ({r.rule})")
                self.assertEqual(r.rule, "resume.negative_stop_guard")

    def test_negated_task_content_is_continue_not_stop(self):
        # 核心边界：“不要保存”是在给任务加约束，不是取消任务。
        samples = [
            ("不要保存", False), ("别保存", False), ("不要删除这个文件", False), ("别删除", False),
            ("不要关闭窗口", False), ("不要覆盖原文件", False), ("不要打开那个链接", False),
            ("不要动那个文件", False), ("不用管它", False), ("不要保存了", False),
            ("别清空回收站", False),
            # 以“点/按/选/碰/勾选”开头、可能还有“点这个/选那个”后半句的，先缓冲等拼接。
            ("不要点那个", True), ("别选那个按钮", True), ("别碰那个", True), ("不要勾选自动更新", True),
        ]
        for text, await_more in samples:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.CONTINUE, f"{text} -> {r.intent} ({r.rule})")
                self.assertNotEqual(r.intent, Intent.STOP)
                self.assertTrue(r.negated, text)
                self.assertEqual(r.incomplete, await_more, f"{text}: 是否需缓冲等后续碎片")
                self.assertEqual(r.rule, "continue.negated_imperative")
                self.assertIn("不要" if "不要" in text else ("别" if "别" in text else "不用"), r.task_text)

    def test_contrast_du_yao_le_and_du_yao_baocun_le(self):
        # “不要了”=取消；“不要保存了”=不要保存（约束）。
        self.assertEqual(parse("不要了").intent, Intent.STOP)
        self.assertEqual(parse("不要保存了").intent, Intent.CONTINUE)
        self.assertEqual(parse("不做了").intent, Intent.STOP)
        self.assertEqual(parse("不保存了").intent, Intent.CONTINUE)
        self.assertEqual(parse("不点了").intent, Intent.STOP)

    def test_stop_inside_task_words_is_not_stop(self):
        # 任务原文中出现“算了/取消/停止/撤回”等字样，不应触发 stop。
        samples = [
            "打算了解一下这个软件",
            "取消勾选自动更新",
            "取消订单",
            "撤销订单",
            "撤回消息",
            "停止录屏",
            "拍一张照片然后停止录屏",
            "把视频暂停一下",
            "打开取消按钮",
        ]
        for text in samples:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.CONTINUE, f"{text} -> {r.intent} ({r.rule})")
                self.assertFalse(r.negated, text)

    def test_clause_level_stop(self):
        # 分句里的“算了/取消”仍算 stop（ASR 会带逗号）。
        self.assertEqual(parse("不要保存，算了").intent, Intent.STOP)
        self.assertEqual(parse("算了，不要保存了").intent, Intent.STOP)
        self.assertEqual(parse("打开设置，取消").intent, Intent.STOP)
        # 无标点时，结尾的“算了”同样按放弃任务处理。
        self.assertEqual(parse("不要保存算了").intent, Intent.STOP)

    def test_bie_dong_dui_xiang_vs_bie_dong(self):
        self.assertEqual(parse("别动").intent, Intent.STOP)
        self.assertEqual(parse("不要动它").intent, Intent.STOP)
        r = parse("不要动那个文件")
        self.assertEqual(r.intent, Intent.CONTINUE)
        self.assertTrue(r.negated)

    def test_stop_not_triggered_by_question_or_soft_phrases(self):
        # “停一下行吗”这种带请求语气的仍然是 pause；不误判成 stop。
        self.assertEqual(parse("停一下行吗").intent, Intent.PAUSE)


class PauseResumeTests(unittest.TestCase):
    def test_pause_examples(self):
        samples = [
            "暂停", "暂停一下", "暂停吧", "先暂停", "暂停一下下", "暂停任务",
            "等一下", "等一下下", "等一等", "等等", "等会儿", "等一会", "等一会儿", "等",
            "稍等", "稍等一下", "稍等片刻", "先等一下", "先等等", "慢着", "慢一点", "慢点",
            "先别动", "先别急", "别急", "别着急", "不要着急", "别慌",
            "停一下", "先停一下", "停一停", "停停", "先停停",
            "缓一下", "歇一下", "休息一下", "wait", "hold on", "pause",
        ]
        for text in samples:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.PAUSE, f"{text} -> {r.intent} ({r.rule})")

    def test_pause_task_content_is_not_pause(self):
        for text in ["把视频暂停一下", "暂停一下音乐播放", "等一下再关闭窗口", "打开设置里的暂停按钮"]:
            with self.subTest(text=text):
                self.assertEqual(parse(text).intent, Intent.CONTINUE, text)

    def test_resume_examples(self):
        samples = [
            "继续", "继续吧", "继续做", "继续执行", "继续干", "继续弄", "继续来",
            "接着", "接着做", "接着来", "接着继续", "继续刚才的", "继续刚才的任务", "继续任务",
            "恢复", "恢复执行", "恢复任务", "往下做", "往下进行",
            "开始吧", "开始", "开始做", "接着干",
            "好了继续", "好了，继续吧", "可以继续了", "行，继续", "对，继续",
            "resume", "continue", "go on",
        ]
        for text in samples:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.RESUME, f"{text} -> {r.intent} ({r.rule})")

    def test_resume_not_triggered_by_task_sentence(self):
        for text in ["继续打开设置", "把刚才的文档继续写完", "恢复默认设置", "开始菜单在哪里"]:
            with self.subTest(text=text):
                self.assertEqual(parse(text).intent, Intent.CONTINUE, text)

    def test_continue_vs_resume_context(self):
        # 有待确认时“继续/对，继续/好，继续”是确认；无待确认时是 resume。
        for text in ["继续", "对，继续", "好，继续", "行，继续吧"]:
            with self.subTest(text=text):
                self.assertEqual(parse(text).intent, Intent.RESUME, text)
                self.assertEqual(parse(text, pending=True).intent, Intent.CONFIRM, text)


class RetryUndoTests(unittest.TestCase):
    def test_retry_examples(self):
        samples = [
            "重试", "重试一下吧", "再来一次", "再来一遍", "再来一下", "再来一次吧",
            "再试一次", "再试一下", "再试一遍", "重新来", "重新来一次", "重新来一遍",
            "重来", "重来一次", "重新做", "重做", "重新执行", "重新执行一次",
            "再尝试一下", "再执行一次", "再点一次", "那重试吧", "retry",
        ]
        for text in samples:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.RETRY, f"{text} -> {r.intent} ({r.rule})")

    def test_retry_short_forms_are_incomplete(self):
        # “再来/重新来/重做”可能还会跟“一次/一遍”，标记 incomplete 让控制器先缓冲。
        for text in ["再来", "再试", "重新来", "重来", "重新做", "重做", "再点"]:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.RETRY, text)
                self.assertTrue(r.incomplete, text)
        for text in ["重试", "再来一次", "重新执行", "再试一下"]:
            with self.subTest(text=text):
                self.assertFalse(parse(text).incomplete, text)

    def test_retry_does_not_capture_chongxin_kaishi(self):
        self.assertEqual(parse("重新开始").intent, Intent.NEW_TASK)
        self.assertEqual(parse("重新来过").intent, Intent.NEW_TASK)
        self.assertEqual(parse("重新来").intent, Intent.RETRY)
        self.assertEqual(parse("再来一次").intent, Intent.RETRY)

    def test_undo_examples(self):
        samples = [
            "撤销", "撤回", "撤消", "回退", "退回", "undo",
            "撤销一下", "撤回一下", "撤销吧", "撤销上一步", "撤回上一步",
            "返回上一步", "回到上一步", "退回上一步", "上一步",
            "撤销刚才的操作", "撤销刚才的输入", "撤回刚才的输入", "撤销上一步操作",
        ]
        for text in samples:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.UNDO, f"{text} -> {r.intent} ({r.rule})")
                self.assertEqual(r.undo_count, 1, text)

    def test_undo_count(self):
        cases = {
            "撤销两步": 2,
            "撤销3步": 3,
            "撤回两步": 2,
            "撤回刚才那两步": 2,
            "撤销那两步": 2,
            "回退一步": 1,
            "退回两步操作": 2,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.UNDO, text)
                self.assertEqual(r.undo_count, expected, text)

    def test_undo_not_triggered_by_task_words(self):
        for text in ["撤回消息", "撤销订单", "撤销举报", "返回上一页", "退回桌面"]:
            with self.subTest(text=text):
                self.assertEqual(parse(text).intent, Intent.CONTINUE, text)

    def test_shang_yibu_alone_is_undo_but_other_shang_yibu_phrases_are_not(self):
        self.assertEqual(parse("上一步").intent, Intent.UNDO)
        self.assertEqual(parse("上一步做什么").intent, Intent.CONTINUE)


class NewTaskTests(unittest.TestCase):
    def test_new_task_with_text(self):
        cases = {
            "改口，打开设置": "打开设置",
            "改口打开设置": "打开设置",
            "改口吧，打开设置": "打开设置",
            "换个任务：打开记事本": "打开记事本",
            "换一个任务，帮我打开计算器": "帮我打开计算器",
            "重新开始，帮我打开计算器": "帮我打开计算器",
            "我改主意了，打开记事本": "打开记事本",
            "那我改主意了，打开计算器": "打开计算器",
            "新任务：把文件保存到桌面": "把文件保存到桌面",
            "新任务是打开设置": "打开设置",
            "换个任务吧，打开浏览器": "打开浏览器",
            "重新开始把文件保存一下": "把文件保存一下",
            "算了，改口，打开设置": "打开设置",
            "算了，重新开始，打开设置": "打开设置",
        }
        for text, task in cases.items():
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.NEW_TASK, f"{text} -> {r.intent} ({r.rule})")
                self.assertEqual(r.task_text, task, text)

    def test_new_task_without_text_clears_task(self):
        for text in ["改口", "改口吧", "重新开始", "重新开始吧", "换个任务", "我改主意了", "新任务", "算了，重新开始"]:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.NEW_TASK, text)
                self.assertIsNone(r.task_text, text)

    def test_redirect_task_not_you_x_but_you_y(self):
        r = parse("不是让你打开记事本，是让你打开设置")
        self.assertEqual(r.intent, Intent.NEW_TASK)
        self.assertEqual(r.task_text, "打开设置")
        self.assertEqual(r.rejected_task, "打开记事本")
        self.assertEqual(r.rule, "new_task.redirect")
        r2 = parse("我不是让你打开记事本，是让你打开设置")
        self.assertEqual(r2.intent, Intent.NEW_TASK)
        self.assertEqual(r2.task_text, "打开设置")

    def test_redirect_requires_person_object(self):
        # “不是那个，是右边那个”没有“让你/叫你/要你”，是目标纠正而不是改口换任务。
        r = parse("不是那个，是右边那个")
        self.assertEqual(r.intent, Intent.CORRECT)
        self.assertNotEqual(r.intent, Intent.NEW_TASK)
        self.assertEqual(r.correction.kind, "target")
        self.assertEqual(r.correction.target, "右边那个")
        self.assertEqual(r.correction.rejected_target, "那个")

    def test_new_task_priority_over_stop_when_trigger_present(self):
        # “算了，重新开始”既像停又像重来：按改口/清空任务处理（同样会 on_cancel）。
        r = parse("算了，重新开始")
        self.assertEqual(r.intent, Intent.NEW_TASK)
        self.assertIsNone(r.task_text)

    def test_plain_task_is_continue_not_new_task(self):
        for text in ["打开设置", "打开记事本", "帮我打开计算器", "重新打开设置", "新打开一个窗口"]:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.CONTINUE, text)
                self.assertFalse(r.negated, text)


class ConfirmTests(unittest.TestCase):
    def test_confirm_examples(self):
        samples = [
            "对", "对的", "对呀", "对啊", "对对对", "是", "是的", "是呀", "是呀",
            "没错", "没错的", "好的", "好的呀", "好", "好嘞", "好吧", "行", "行的", "行吧",
            "可以", "可以的", "可以了", "没问题", "没毛病", "确定", "确认", "确认执行",
            "同意", "批准", "嗯嗯", "恩恩", "就是这个", "就是它", "就这个", "就这样",
            "对，就是这个", "好的，就是这个", "是的，没错", "对，没错", "嗯，对", "嗯嗯，对",
            "对对对，就是这个", "好的，没问题", "好，就这样", "OK", "okay", "yes",
        ]
        for text in samples:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.CONFIRM, f"{text} -> {r.intent} ({r.rule})")

    def test_weak_ack_alone_is_not_confirm_without_pending(self):
        # 没有待确认时，单独的“嗯/这个/应该/应该是”只是语气词或半句，不能当成确认。
        for text in ["嗯", "恩", "这个", "那个", "它", "应该", "应该是", "就是"]:
            with self.subTest(text=text):
                self.assertNotEqual(parse(text).intent, Intent.CONFIRM, text)
                self.assertEqual(parse(text).intent, Intent.IGNORE, text)

    def test_pending_confirm_short_replies(self):
        for text in [
            "对", "是的", "好的", "嗯", "嗯嗯", "这个", "那个", "它",
            "应该是这个", "应该是的", "继续", "好，继续", "对，继续", "行，继续吧",
            "点它", "对，点它", "点这个", "好的，点它", "行，点它", "应该是这个",
            "OK", "确定", "可以", "没问题",
        ]:
            with self.subTest(text=text):
                r = parse(text, pending=True)
                self.assertEqual(r.intent, Intent.CONFIRM, f"{text} -> {r.intent} ({r.rule})")

    def test_pending_weak_confirm_is_incomplete(self):
        for text in ["嗯", "这个", "应该", "就是", "差不多"]:
            with self.subTest(text=text):
                r = parse(text, pending=True)
                self.assertEqual(r.intent, Intent.CONFIRM, text)
                self.assertTrue(r.incomplete, text)
                self.assertEqual(r.rule, "confirm.pending.weak")
        for text in ["对", "是的", "就是这个", "好的", "继续", "点它"]:
            with self.subTest(text=text):
                r = parse(text, pending=True)
                self.assertEqual(r.intent, Intent.CONFIRM, text)
                self.assertFalse(r.incomplete, text)

    def test_pending_negative_replies_are_not_confirm(self):
        cases = {
            "不对": Intent.CORRECT,
            "不是": Intent.CORRECT,
            "不是那个": Intent.CORRECT,
            "不行": Intent.CORRECT,
            "不可以": Intent.CORRECT,
            "不要": Intent.CORRECT,
            "别": Intent.CORRECT,
            "不要保存": Intent.CONTINUE,
            "算了": Intent.STOP,
            "停": Intent.STOP,
            "取消": Intent.STOP,
            "重试": Intent.RETRY,
            "撤销": Intent.UNDO,
            "改口，打开设置": Intent.NEW_TASK,
            "往右一点": Intent.CORRECT,
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                r = parse(text, pending=True)
                self.assertEqual(r.intent, expected, f"{text} -> {r.intent} ({r.rule})")
                self.assertNotEqual(r.intent, Intent.CONFIRM, text)

    def test_confirm_does_not_swallow_following_task(self):
        # “好，打开记事本”不是确认，而是（带语气词的）普通任务。
        r = parse("好，打开记事本")
        self.assertEqual(r.intent, Intent.CONTINUE)
        self.assertEqual(r.task_text, "打开记事本")
        # 无待确认时“对，点它 / 好的，点它”像指令，不应被当成纯 ack。
        for text in ["对，点它", "好的，点它", "点它", "点这个"]:
            with self.subTest(text=text):
                self.assertEqual(parse(text).intent, Intent.CONTINUE, text)
                self.assertEqual(parse(text, pending=True).intent, Intent.CONFIRM, text)


class DirectionCorrectionTests(unittest.TestCase):
    def assertMove(self, text, direction, amount=1.0, unit="step", step=40.0, incomplete=False):
        r = parse(text, step=step)
        self.assertEqual(r.intent, Intent.CORRECT, f"{text} -> {r.intent} ({r.rule})")
        self.assertIsNotNone(r.correction, text)
        c = r.correction
        self.assertEqual(c.kind, "move", text)
        self.assertEqual(c.direction, direction, text)
        self.assertAlmostEqual(c.amount, amount, msg=text)
        self.assertEqual(c.unit, unit, text)
        self.assertEqual(r.incomplete, incomplete, text)
        sign = {"left": (-1, 0), "right": (1, 0), "up": (0, -1), "down": (0, 1)}[direction]
        dist = amount * (step if unit == "step" else 1.0)
        self.assertAlmostEqual(c.offset_px[0], sign[0] * dist, msg=text)
        self.assertAlmostEqual(c.offset_px[1], sign[1] * dist, msg=text)
        return r

    def test_basic_directions_with_step(self):
        self.assertMove("往右一点", "right")
        self.assertMove("往左一点", "left")
        self.assertMove("往上一点", "up")
        self.assertMove("往下一点", "down")

    def test_direction_variants(self):
        cases = {
            "往右边一点": "right", "往右边移一点": "right", "往右移一点": "right",
            "往右挪一点": "right", "往右移一点点": "right", "往右移一下": "right",
            "往右点": "right", "向右一点": "right", "向左一点": "left", "朝上一点": "up",
            "靠右一点": "right", "靠左一点": "left", "偏右一点": "right", "偏左一点": "left",
            "右边一点": "right", "左边一点": "left", "上面一点": "up", "下面一点": "down",
            "右一点": "right", "左一点": "left", "右移一点": "right", "左移一点": "left",
            "再往右一点": "right", "再往左一点": "left", "稍微往右一点": "right",
            "往右稍微移一点": "right", "往右边一点吧": "right", "往右一点就好": "right",
            "往右一点就行了": "right", "再往右一点吧": "right",
        }
        for text, direction in cases.items():
            with self.subTest(text=text):
                self.assertMove(text, direction)

    def test_direction_with_explicit_pixels(self):
        self.assertMove("往右50像素", "right", 50.0, "px")
        self.assertMove("往右 50 像素", "right", 50.0, "px")
        self.assertMove("往右五十像素", "right", 50.0, "px")
        self.assertMove("往右移50", "right", 50.0, "px")
        self.assertMove("往右走50", "right", 50.0, "px")
        self.assertMove("往左30像素", "left", 30.0, "px")
        self.assertMove("往上20个像素", "up", 20.0, "px")
        self.assertMove("往下十五像素", "down", 15.0, "px")
        self.assertMove("往右三十", "right", 30.0, "px")

    def test_nudge_step_is_configurable(self):
        self.assertMove("往右一点", "right", step=25.0)
        r = parse("往右一点", step=12.5)
        self.assertEqual(r.correction.offset_px, (12.5, 0.0))
        r = parse("往右五十像素", step=12.5)
        self.assertEqual(r.correction.offset_px, (50.0, 0.0))

    def test_direction_without_amount_is_incomplete_but_actionable(self):
        for text, direction in [("往右", "right"), ("往左", "left"), ("往上", "up"), ("往下", "down"),
                                ("右边", "right"), ("右移", "right"), ("右", "right"), ("向左", "left")]:
            with self.subTest(text=text):
                r = self.assertMove(text, direction, incomplete=True)
                self.assertEqual(r.correction.offset_px[0] if direction in ("left", "right") else r.correction.offset_px[1],
                                 {"left": -40.0, "right": 40.0, "up": -40.0, "down": 40.0}[direction])

    def test_opposite_when_too_far(self):
        cases = {
            "太靠左了": "right", "太靠右了": "left", "太靠上了": "down", "太靠下了": "up",
            "太左了": "right", "太右了": "left", "太上了": "down", "太下了": "up",
            "有点偏左": "right", "有点偏右": "left", "有些偏上": "down", "有些偏下": "up",
            "偏左了": "right", "偏右了": "left", "偏上了": "down", "偏下了": "up",
            "右多了": "left", "左多了": "right", "上多了": "down", "下多了": "up",
            "右过头了": "left", "上过头了": "down", "下过头了": "up", "左过头了": "right",
            "太靠左了一点": "right",
        }
        for text, direction in cases.items():
            with self.subTest(text=text):
                self.assertMove(text, direction)

    def test_direction_overshoot_flips(self):
        for text, direction in [("往右多了", "left"), ("往右过头了", "left"), ("往左多了", "right"),
                                ("往下过头了", "up"), ("往上过了", "down")]:
            with self.subTest(text=text):
                self.assertMove(text, direction)

    def test_direction_with_lead_correction_phrase(self):
        for text, direction in [
            ("不对，往右一点", "right"),
            ("不是，往左一点", "left"),
            ("点错了，往右一点", "right"),
            ("错了，往左一点", "left"),
            ("不对，应该是往右一点", "right"),
            ("不对往右一点", "right"),
        ]:
            with self.subTest(text=text):
                self.assertMove(text, direction)

    def test_direction_not_misclassified_from_task_sentences(self):
        samples = [
            "把窗口往右移一点",
            "把鼠标往左移动一点",
            "往右移动到设置按钮",
            "右边的按钮点一下",
            "打开设置，然后把滑块往右拉一点",
            "上下滚动页面",
            "向左转",
            "向右看齐",
        ]
        for text in samples:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.CONTINUE, f"{text} -> {r.intent} ({r.rule})")


class TargetAndGenericCorrectionTests(unittest.TestCase):
    def test_should_be_target(self):
        cases = {
            "应该是设置": "设置",
            "不对，应该是设置": "设置",
            "不对应该是设置": "设置",
            "错了，应该是取消": "取消",
            "点错了，应该是这个": "这个",
            "点错了，应该是右边那个": "右边那个",
            "应该是右边那个按钮": "右边那个按钮",
            "应该点设置": "设置",
            "应该选右边那个": "右边那个",
            "不对，就是这个": "这个",
            "改点取消": "取消",
            "要的是设置": "设置",
            "我指的是设置": "设置",
        }
        for text, target in cases.items():
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.CORRECT, f"{text} -> {r.intent} ({r.rule})")
                self.assertEqual(r.correction.kind, "target", text)
                self.assertEqual(r.correction.target, target, text)
                self.assertFalse(r.incomplete, text)

    def test_not_x_but_y(self):
        cases = [
            ("不是那个，是右边那个", "右边那个", "那个"),
            ("不是这个按钮，是右边那个", "右边那个", "这个按钮"),
            ("不是这个，是那个", "那个", "这个"),
            ("不是这个按钮，是右边那个按钮", "右边那个按钮", "这个按钮"),
            ("不是这个，应该点那个", "那个", "这个"),
            ("不是那个，应该是设置", "设置", "那个"),
            ("我指的不是那个，是右边这个", "右边这个", "那个"),
            ("我指的不是那个按钮，是设置", "设置", "那个按钮"),
        ]
        for text, new, old in cases:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.CORRECT, f"{text} -> {r.intent} ({r.rule})")
                self.assertEqual(r.correction.kind, "target", text)
                self.assertEqual(r.correction.target, new, text)
                self.assertEqual(r.correction.rejected_target, old, text)

    def test_single_negative_target(self):
        cases = {
            "不是那个": "那个",
            "不是这个": "这个",
            "不是这个按钮": "这个按钮",
            "不是那个按钮": "那个按钮",
            "我指的不是那个": "那个",
            "我指的不是那个按钮": "那个按钮",
            "我说的不是这个": "这个",
            "我要的不是那个": "那个",
        }
        for text, old in cases.items():
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.CORRECT, f"{text} -> {r.intent} ({r.rule})")
                self.assertEqual(r.correction.kind, "target", text)
                self.assertIsNone(r.correction.target, text)
                self.assertEqual(r.correction.rejected_target, old, text)

    def test_dont_click_x_click_y(self):
        cases = [
            ("不要点那个，点这个", "这个", "那个"),
            ("别点那个，点这个", "这个", "那个"),
            ("不要点那个，点这个按钮", "这个按钮", "那个"),
            ("不要点那个按钮，点这个按钮", "这个按钮", "那个按钮"),
            ("不要选那个，选这个", "这个", "那个"),
            ("不要选那个选项，选这个", "这个", "那个选项"),
            ("不要按那个，按这个", "这个", "那个"),
            ("不要点关闭，点取消", "取消", "关闭"),
            ("别点那个，应该是这个", "这个", "那个"),
            ("不要打开那个，打开这个", "这个", "那个"),
        ]
        for text, new, old in cases:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.CORRECT, f"{text} -> {r.intent} ({r.rule})")
                self.assertEqual(r.correction.kind, "target", text)
                self.assertEqual(r.correction.target, new, text)
                self.assertEqual(r.correction.rejected_target, old, text)
                self.assertFalse(r.negated, text)

    def test_do_not_click_that_alone_is_a_constraint_not_stop(self):
        # 没有“点这个”的后半句时，“不要点那个”是约束（不点那个），不能判 stop。
        for text in ["不要点那个", "别点那个", "不要点那个按钮", "别点那个按钮", "不要选那个选项"]:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.CONTINUE, f"{text} -> {r.intent} ({r.rule})")
                self.assertNotEqual(r.intent, Intent.STOP)
                self.assertNotEqual(r.intent, Intent.CORRECT)
                self.assertTrue(r.negated, text)

    def test_generic_corrections(self):
        samples = [
            "不对", "不对不对", "错了", "错啦", "点错了", "点错了", "弄错了", "搞错了",
            "选错了", "按错了", "填错了", "输错了", "你点错了", "你弄错了", "你刚才点错了",
            "不行", "不可以", "不好", "不妥", "不应该", "不是的", "不是吧", "不是这样",
            "没有", "不不不",
        ]
        for text in samples:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.CORRECT, f"{text} -> {r.intent} ({r.rule})")
                self.assertEqual(r.correction.kind, "generic", text)

    def test_dui_bi_not_confirm(self):
        for text in ["不对", "不对不对", "不是", "不是这个", "不", "不行", "不可以"]:
            with self.subTest(text=text):
                self.assertNotEqual(parse(text).intent, Intent.CONFIRM, text)

    def test_not_this_alone_is_incomplete(self):
        for text in ["不是", "不是的", "不", "没有"]:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.CORRECT, text)
                self.assertTrue(r.incomplete, text)

    def test_single_negative_is_not_generic_or_target(self):
        for text in ["不是那个", "不是这个按钮", "不要点那个"]:
            with self.subTest(text=text):
                self.assertNotEqual(parse(text).intent, Intent.CONFIRM, text)
                self.assertNotEqual(parse(text).intent, Intent.STOP, text)


class TaskAndNoiseTests(unittest.TestCase):
    def test_plain_tasks_are_continue(self):
        samples = [
            "打开设置", "打开记事本", "帮我打开计算器", "把窗口最大化", "把文件保存一下",
            "在搜索框输入你好世界", "点击右上角的保存按钮", "滚动到页面底部",
            "打开浏览器搜索今天的天气", "把这段文字复制到备忘录",
        ]
        for text in samples:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.CONTINUE, f"{text} -> {r.intent} ({r.rule})")
                self.assertFalse(r.incomplete, text)
                self.assertFalse(r.negated, text)
                self.assertEqual(r.task_text, text)

    def test_task_text_preserves_content_and_strips_lead_fillers(self):
        self.assertEqual(parse("打开记事本，输入你好世界").task_text, "打开记事本,输入你好世界")
        self.assertEqual(parse("嗯，打开设置。").task_text, "打开设置")
        self.assertEqual(parse("好的，请帮我打开计算器").task_text, "请帮我打开计算器")
        self.assertEqual(parse("对，打开记事本").task_text, "打开记事本")
        self.assertEqual(parse("那个文件打开一下").task_text, "那个文件打开一下")
        self.assertEqual(parse("对不起，打开设置").task_text, "对不起,打开设置")
        self.assertIn("把文件重命名为报告", parse("把文件重命名为报告，然后保存").task_text)

    def test_dont_save_is_not_task_start_but_constraint(self):
        r = parse("不要保存")
        self.assertEqual(r.intent, Intent.CONTINUE)
        self.assertTrue(r.negated)
        self.assertEqual(r.task_text, "不要保存")
        # 不补“算了”时，不应变成 stop；不补“是这个”时，不应变成纠正。
        self.assertNotEqual(r.intent, Intent.STOP)
        self.assertNotEqual(r.intent, Intent.CORRECT)

    def test_cancel_words_in_normal_task_are_not_stop(self):
        for text in ["取消勾选", "取消静音", "取消订单", "取消关注"]:
            with self.subTest(text=text):
                self.assertEqual(parse(text).intent, Intent.CONTINUE, text)

    def test_fragments_are_ignore_but_incomplete(self):
        for text in ["往", "应该", "这个", "那个", "一点", "一下", "一次", "不要", "别", "把", "然后", "重新", "先"]:
            with self.subTest(text=text):
                r = parse(text)
                self.assertEqual(r.intent, Intent.IGNORE, f"{text} -> {r.intent} ({r.rule})")
                self.assertTrue(r.incomplete, text)

    def test_short_commands_with_same_chars_are_not_fragments(self):
        for text in ["点它", "点这个", "点那个", "停", "好", "对", "行"]:
            with self.subTest(text=text):
                self.assertNotEqual(parse(text).intent, Intent.IGNORE, text)

    def test_result_to_dict_is_json_serializable(self):
        r = parse("往右一点")
        data = json.loads(json.dumps(r.to_dict(), ensure_ascii=False))
        self.assertEqual(data["intent"], "correct")
        self.assertEqual(data["correction"]["direction"], "right")
        self.assertEqual(data["correction"]["offsetPx"], [40.0, 0.0])


# =========================================================================== #
# 二、状态机 / 控制器
# =========================================================================== #


class StateMachineBasicsTests(unittest.TestCase):
    def test_states_constant_matches_spec(self):
        self.assertEqual(
            set(STATES),
            {"idle", "listening", "planning", "acting", "paused", "waiting_confirmation", "finished", "stopped", "error"},
        )

    def test_initial_idle_and_start_listening(self):
        s = VoiceInteractionState()
        self.assertEqual(s.state, "idle")
        self.assertIsNone(s.task)
        s.start_listening()
        self.assertEqual(s.state, "listening")

    def test_invalid_initial_state_rejected(self):
        with self.assertRaises(ValueError):
            VoiceInteractionState(initial_state="thinking")

    def test_first_task_from_idle_starts_planning(self):
        rec = Recorder()
        d = rec.say("打开记事本")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.CONTINUE)
        self.assertEqual(d.action, "start_task")
        self.assertEqual(d.state_before, "idle")
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(d.task, "打开记事本")
        self.assertEqual(d.task_text, "打开记事本")
        self.assertTrue(d.task_changed)
        self.assertIn("task", rec.names())
        self.assertEqual(rec.calls[0], ("task", "打开记事本"))
        self.assertIn(("cue", "task"), rec.calls)

    def test_lifecycle_begin_acting_finish_fail(self):
        s = VoiceInteractionState()
        s.start_listening()
        s.submit("打开设置", now=1.0)
        self.assertEqual(s.state, "planning")
        self.assertTrue(s.begin_acting())
        self.assertEqual(s.state, "acting")
        s.finish("已经打开设置")
        self.assertEqual(s.state, "finished")
        self.assertEqual(s.finish_summary, "已经打开设置")
        s.fail("找不到按钮")
        self.assertEqual(s.state, "error")
        self.assertEqual(s.last_error, "找不到按钮")

    def test_begin_acting_only_from_planning_or_acting(self):
        s = VoiceInteractionState()
        self.assertFalse(s.begin_acting())
        s.start_listening()
        s.submit("打开设置", now=1.0)
        self.assertTrue(s.begin_acting())
        self.assertTrue(s.begin_acting())
        s.submit("暂停", now=2.0)
        self.assertFalse(s.begin_acting())
        self.assertEqual(s.state, "paused")

    def test_finish_and_fail_clear_pending_confirmation(self):
        rec = Recorder()
        rec.start_task()
        rec.ask()
        rec.s.finish("done")
        self.assertEqual(rec.s.state, "finished")
        self.assertIsNone(rec.s.pending_confirmation)
        rec.start_task()
        rec.ask()
        rec.s.fail("boom")
        self.assertEqual(rec.s.state, "error")
        self.assertIsNone(rec.s.pending_confirmation)

    def test_reset(self):
        rec = Recorder()
        rec.start_task()
        rec.ask()
        rec.s.reset()
        self.assertEqual(rec.s.state, "idle")
        self.assertIsNone(rec.s.task)
        self.assertIsNone(rec.s.pending_confirmation)
        self.assertEqual(rec.s.history, [])
        self.assertEqual(rec.s.pending_fragments, "")


class StopPauseResumeFlowTests(unittest.TestCase):
    def test_stop_while_acting_cancels_and_stops(self):
        rec = Recorder()
        rec.start_task()
        d = rec.say("停")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.STOP)
        self.assertEqual(d.action, "stop")
        self.assertEqual(d.state_before, "acting")
        self.assertEqual(d.state_after, "stopped")
        self.assertEqual(d.task, TASK, "停止后保留 task，便于‘重试’")
        self.assertTrue(d.message)
        self.assertEqual(d.cue, "stop")
        # 取消回调先触发，然后 on_stop
        self.assertEqual(rec.names()[:2], ["cancel", "stop"])
        self.assertIn(("cancel", "stop"), rec.calls)
        self.assertIn(("cue", "stop"), rec.calls)

    def test_stop_while_planning(self):
        rec = Recorder()
        rec.s.start_listening()
        rec.say("打开设置")
        rec.clear()
        d = rec.say("算了")
        self.assertEqual(d.state_after, "stopped")
        self.assertEqual(rec.names()[:2], ["cancel", "stop"])
        self.assertEqual(rec.calls[0], ("cancel", "stop"))

    def test_stop_in_idle_and_finished_is_noop(self):
        rec = Recorder()
        d = rec.say("停")
        self.assertFalse(d.accepted)
        self.assertEqual(d.action, "noop")
        self.assertEqual(d.state_after, "idle")
        self.assertEqual(rec.names(), [])
        rec.s.start_listening()
        rec.s.finish()  # 直接 finish（模拟任务刚完成）
        rec.clear()
        d = rec.say("停下")
        self.assertFalse(d.accepted)
        self.assertEqual(d.state_after, "finished")
        self.assertEqual(rec.names(), [])

    def test_stop_in_listening_transitions_to_stopped(self):
        rec = Recorder()
        rec.s.start_listening()
        rec.clear()
        d = rec.say("停")
        self.assertTrue(d.accepted)
        self.assertEqual(d.state_after, "stopped")
        self.assertEqual(rec.names()[0], "stop")
        self.assertNotIn("cancel", rec.names())

    def test_stop_is_duplicate_suppressed_within_window(self):
        rec = Recorder()
        rec.start_task()
        d1 = rec.say("停", dt=1.0)
        d2 = rec.say("停", dt=0.2)  # 同文本同意图，0.2s 内 → ASR 重复 final
        self.assertTrue(d1.accepted)
        self.assertFalse(d2.accepted)
        self.assertTrue(d2.duplicate)
        self.assertEqual(rec.names().count("stop"), 1)

    def test_pause_and_resume_from_acting(self):
        rec = Recorder()
        rec.start_task()
        d = rec.say("暂停")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "pause")
        self.assertEqual(d.state_before, "acting")
        self.assertEqual(d.state_after, "paused")
        self.assertEqual(rec.names()[0], "pause")
        self.assertNotIn("cancel", rec.names())
        rec.clear()
        d = rec.say("继续")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "resume")
        self.assertEqual(d.state_before, "paused")
        self.assertEqual(d.state_after, "acting")
        self.assertEqual(rec.names()[0], "resume")
        self.assertNotIn("cancel", rec.names())

    def test_pause_resume_from_planning(self):
        rec = Recorder()
        rec.s.start_listening()
        rec.say("打开设置")
        rec.clear()
        d = rec.say("先暂停")
        self.assertEqual(d.state_after, "paused")
        self.assertEqual(d.state_before, "planning")
        d = rec.say("接着做")
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(rec.names(), ["pause", "cue", "resume", "cue"])

    def test_pause_twice_and_resume_when_not_paused_are_noops(self):
        rec = Recorder()
        rec.start_task()
        rec.say("暂停", dt=1.0)
        rec.clear()
        d = rec.say("先停一下", dt=1.0)  # 文本不同，不会被去重
        self.assertFalse(d.accepted)
        self.assertEqual(d.action, "noop")
        self.assertEqual(d.state_after, "paused")
        self.assertEqual(rec.names(), [])
        rec.say("继续", dt=1.0)
        rec.clear()
        d = rec.say("继续做", dt=1.0)
        self.assertFalse(d.accepted)
        self.assertEqual(d.state_after, "acting")

    def test_resume_when_idle_is_noop(self):
        rec = Recorder()
        d = rec.say("继续")
        self.assertFalse(d.accepted)
        self.assertIn("没有暂停", d.message)
        self.assertEqual(rec.names(), [])

    def test_negative_stop_guard_in_acting_is_noop_resume(self):
        rec = Recorder()
        rec.start_task()
        d = rec.say("不要停")
        self.assertEqual(d.intent, Intent.RESUME)
        self.assertFalse(d.accepted)
        self.assertEqual(d.state_after, "acting")
        self.assertEqual(rec.names(), [], "没暂停过就不应触发 on_resume/on_stop")
        self.assertNotIn("cancel", rec.names())

    def test_negative_stop_guard_while_paused_resumes(self):
        rec = Recorder()
        rec.start_task()
        rec.say("暂停")
        rec.clear()
        d = rec.say("别停")
        self.assertEqual(d.intent, Intent.RESUME)
        self.assertTrue(d.accepted)
        self.assertEqual(d.state_after, "acting")
        self.assertEqual(rec.names()[0], "resume")

    def test_pause_during_pending_keeps_confirmation(self):
        rec = Recorder()
        rec.start_task()
        rec.ask("确定要删除吗？")
        self.assertEqual(rec.s.state, "waiting_confirmation")
        d = rec.say("等一下")
        self.assertTrue(d.accepted)
        self.assertEqual(d.state_after, "paused")
        self.assertEqual(rec.s.pending_confirmation.prompt, "确定要删除吗？")
        rec.clear()
        d = rec.say("继续")
        self.assertTrue(d.accepted)
        self.assertEqual(d.state_after, "waiting_confirmation")
        self.assertEqual(rec.names()[0], "resume")
        rec.clear()
        d = rec.say("对")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "confirm")
        self.assertEqual(d.state_after, "acting")
        self.assertEqual(rec.names()[0], "confirm")

    def test_retry_after_error_and_finished_and_stopped(self):
        for setup in ("error", "finished", "stopped"):
            with self.subTest(state=setup):
                rec = Recorder()
                rec.start_task()
                if setup == "error":
                    rec.s.fail("找不到按钮")
                elif setup == "finished":
                    rec.s.finish("done")
                else:
                    rec.say("停")
                rec.clear()
                d = rec.say("重试")
                self.assertTrue(d.accepted, setup)
                self.assertEqual(d.action, "retry")
                self.assertEqual(d.state_after, "planning")
                self.assertEqual(d.task, TASK)
                self.assertEqual(rec.names()[0], "retry")
                self.assertNotIn("cancel", rec.names(), "任务已结束/失败/停止时没有在途动作可取消")

    def test_retry_without_task_is_noop(self):
        rec = Recorder()
        rec.s.start_listening()
        d = rec.say("重试")
        self.assertFalse(d.accepted)
        self.assertIn("没有可重试", d.message)
        self.assertEqual(rec.names(), [])


class CorrectionFlowTests(unittest.TestCase):
    def test_direction_correction_while_acting(self):
        rec = Recorder()
        rec.start_task()
        rec.s.record_action({"name": "mouse_move", "x": 500, "y": 300})
        rec.clear()
        d = rec.say("往右一点")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "correct.move")
        self.assertEqual(d.intent, Intent.CORRECT)
        self.assertEqual(d.state_before, "acting")
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(d.correction.kind, "move")
        self.assertEqual(d.correction.direction, "right")
        self.assertEqual(d.correction.offset_px, (40.0, 0.0))
        self.assertIs(rec.s.last_correction, d.correction)
        self.assertEqual(rec.s.corrections[-1], d.correction)
        # 顺序：先取消在途动作，再通知纠正
        self.assertEqual(rec.names()[:2], ["cancel", "correct"])
        self.assertEqual(rec.calls[0], ("cancel", "correct"))
        self.assertEqual(rec.calls[1][0], "correct")
        self.assertEqual(rec.calls[1][1], d.correction)
        self.assertIn(("cue", "correct"), rec.calls)

    def test_target_correction_while_acting(self):
        rec = Recorder()
        rec.start_task()
        d = rec.say("不是那个，是右边那个")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "correct.target")
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(rec.names()[:2], ["cancel", "correct"])
        c = rec.calls[1][1]
        self.assertEqual(c.kind, "target")
        self.assertEqual(c.target, "右边那个")
        self.assertEqual(c.rejected_target, "那个")

    def test_generic_correction_while_acting(self):
        rec = Recorder()
        rec.start_task()
        d = rec.say("点错了")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "correct.generic")
        self.assertEqual(d.correction.kind, "generic")
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(rec.names()[:2], ["cancel", "correct"])

    def test_correction_while_planning_does_not_cancel(self):
        rec = Recorder()
        rec.s.start_listening()
        rec.say("打开设置")
        rec.clear()
        d = rec.say("应该是设置")
        self.assertTrue(d.accepted)
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(rec.names(), ["correct", "cue"], "规划阶段没有在途动作，不该 on_cancel")
        self.assertEqual(rec.calls[0][1].target, "设置")

    def test_correction_while_paused_stays_paused(self):
        rec = Recorder()
        rec.start_task()
        rec.say("暂停")
        rec.clear()
        d = rec.say("往右一点")
        self.assertTrue(d.accepted)
        self.assertEqual(d.state_after, "paused")
        self.assertEqual(d.action, "correct.move")
        self.assertEqual(d.state_before, "paused")
        self.assertIn("继续后", d.message)
        self.assertEqual(rec.names(), ["correct", "cue"])
        rec.clear()
        d = rec.say("继续")
        self.assertTrue(d.accepted)
        self.assertEqual(d.state_after, "acting")

    def test_correction_in_idle_or_finished_is_noop(self):
        rec = Recorder()
        d = rec.say("往右一点")
        self.assertFalse(d.accepted)
        self.assertEqual(d.action, "noop")
        self.assertEqual(d.state_after, "idle")
        self.assertEqual(rec.names(), [])
        rec.start_task()
        rec.s.finish("done")
        rec.clear()
        d = rec.say("往右一点")
        self.assertFalse(d.accepted)
        self.assertEqual(d.state_after, "finished")
        self.assertEqual(rec.names(), [])

    def test_correction_at_offset_px_and_px_amount(self):
        rec = Recorder()
        rec.start_task()
        d = rec.say("往右 50 像素")
        self.assertEqual(d.correction.amount, 50.0)
        self.assertEqual(d.correction.unit, "px")
        self.assertEqual(d.correction.offset_px, (50.0, 0.0))

    def test_fragment_direction_merges_into_one_correction(self):
        rec = Recorder()
        rec.start_task()
        d1 = rec.feed("往右")
        self.assertTrue(d1.deferred)
        self.assertFalse(d1.accepted)
        self.assertEqual(d1.action, "buffer")
        self.assertEqual(d1.state_after, "acting")
        self.assertEqual(rec.s.pending_fragments, "往右")
        self.assertEqual(rec.names(), [], "缓冲碎片不触发任何回调")
        d2 = rec.feed("一点")
        self.assertTrue(d2.accepted)
        self.assertEqual(d2.intent, Intent.CORRECT)
        self.assertEqual(d2.action, "correct.move")
        self.assertEqual(d2.text, "往右一点")
        self.assertEqual(d2.correction.direction, "right")
        self.assertEqual(rec.s.pending_fragments, "")
        self.assertEqual(rec.names().count("correct"), 1)
        self.assertEqual(rec.names()[:2], ["cancel", "correct"])

    def test_fragment_direction_three_parts_and_snapshot(self):
        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("往").deferred)
        self.assertTrue(rec.feed("右").deferred)
        d = rec.feed("一点")
        self.assertTrue(d.accepted)
        self.assertEqual(d.correction.offset_px, (40.0, 0.0))
        self.assertEqual(rec.names().count("correct"), 1)

        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("往右").deferred)
        # ASR 发累计快照“往右一点”，不能拼成“往右往右一点”
        d = rec.feed("往右一点")
        self.assertTrue(d.accepted)
        self.assertEqual(d.text, "往右一点")
        self.assertEqual(d.correction.direction, "right")
        self.assertEqual(rec.names().count("correct"), 1)

    def test_direction_fragment_and_bu_yi_dian_variant(self):
        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("往右").deferred)
        # “移一点”本身就是可续接的碎片；拼上“往右”后立即成为完整纠正。
        d = rec.feed("移一点")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.CORRECT)
        self.assertEqual(d.correction.direction, "right")
        self.assertEqual(rec.names().count("correct"), 1)
        self.assertIsNone(rec.flush(), "flush 后无缓冲，返回 None")

    def test_direction_flush_uses_default_step(self):
        rec = Recorder(step_px=30.0)
        rec.start_task()
        d1 = rec.feed("往右")
        self.assertTrue(d1.deferred)
        d = rec.flush()
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.CORRECT)
        self.assertEqual(d.correction.offset_px, (30.0, 0.0))
        self.assertEqual(rec.names().count("correct"), 1)
        self.assertEqual(rec.names()[:2], ["cancel", "correct"])

    def test_duplicate_correction_is_suppressed_even_after_engine_restarts_acting(self):
        rec = Recorder()
        rec.start_task()
        d1 = rec.say("往右一点", dt=1.0)
        self.assertTrue(d1.accepted)
        rec.begin_acting()  # 引擎处理纠正后重新进入 acting
        rec.clear()
        d2 = rec.say("往右一点", dt=0.3)
        self.assertFalse(d2.accepted)
        self.assertTrue(d2.duplicate)
        self.assertEqual(d2.action, "duplicate")
        self.assertEqual(rec.names(), [], "重复 final 不应再次 on_correct")
        # 窗口外再说一次 → 生效
        rec.begin_acting()
        d3 = rec.say("往右一点", dt=1.0)
        self.assertTrue(d3.accepted)
        self.assertEqual(rec.names().count("correct"), 1)
        # 换文本“再往右一点”立刻生效（不是重复）
        rec.begin_acting()
        rec.clear()
        d4 = rec.say("再往右一点", dt=0.2)
        self.assertTrue(d4.accepted)
        self.assertEqual(rec.names().count("correct"), 1)

    def test_duplicate_new_task_is_suppressed(self):
        rec = Recorder()
        rec.s.start_listening()
        d1 = rec.say("改口，打开设置", dt=1.0)
        self.assertTrue(d1.accepted)
        rec.begin_acting()
        rec.clear()
        d2 = rec.say("改口，打开设置", dt=0.2)
        self.assertFalse(d2.accepted)
        self.assertTrue(d2.duplicate)
        self.assertEqual(rec.names(), [])


class UndoRetryNewTaskFlowTests(unittest.TestCase):
    def test_undo_pops_last_action_and_hooks(self):
        rec = Recorder()
        rec.start_task()
        rec.s.record_action({"name": "click", "x": 1})
        rec.s.record_action({"name": "type", "text": "hi"})
        rec.clear()
        d = rec.say("撤销")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "undo")
        self.assertEqual(d.state_before, "acting")
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(d.undo_count, 1)
        self.assertEqual(d.undo_actions, [{"name": "type", "text": "hi"}])
        self.assertEqual(rec.s.undo_stack, [{"name": "click", "x": 1}])
        self.assertEqual(rec.s.last_action, {"name": "click", "x": 1})
        self.assertEqual(rec.names()[:2], ["cancel", "undo"])
        self.assertEqual(rec.calls[1], ("undo", 1, [{"name": "type", "text": "hi"}]))
        self.assertIn(("cue", "undo"), rec.calls)

    def test_undo_multiple(self):
        rec = Recorder()
        rec.start_task()
        for i in range(3):
            rec.s.record_action({"step": i})
        rec.clear()
        d = rec.say("撤销两步")
        self.assertTrue(d.accepted)
        self.assertEqual(d.undo_count, 2)
        self.assertEqual(d.undo_actions, [{"step": 2}, {"step": 1}])
        self.assertEqual(rec.s.undo_stack, [{"step": 0}])
        self.assertEqual(d.message, "好，撤销 2 步。")
        self.assertEqual(rec.calls[1], ("undo", 2, [{"step": 2}, {"step": 1}]))

    def test_undo_count_is_clamped_to_available(self):
        rec = Recorder()
        rec.start_task()
        rec.s.record_action("only")
        rec.clear()
        d = rec.say("撤销两步")
        self.assertTrue(d.accepted)
        self.assertEqual(d.undo_count, 1)
        self.assertEqual(rec.s.undo_stack, [])
        self.assertIsNone(rec.s.last_action)

    def test_undo_without_actions_is_noop(self):
        rec = Recorder()
        rec.start_task()
        d = rec.say("撤销")
        self.assertFalse(d.accepted)
        self.assertIn("没有可以撤销", d.message)
        self.assertEqual(d.state_after, "acting")
        self.assertEqual(rec.names(), [])

    def test_undo_ignores_non_undoable_action(self):
        rec = Recorder()
        rec.start_task()
        rec.s.record_action({"name": "observe"}, undoable=False)
        d = rec.say("撤销")
        self.assertFalse(d.accepted)
        self.assertIsNotNone(rec.s.last_action)

    def test_undo_after_finished_reopens_planning(self):
        rec = Recorder()
        rec.start_task()
        rec.s.record_action({"name": "click"})
        rec.s.finish("done")
        rec.clear()
        d = rec.say("撤销")
        self.assertTrue(d.accepted)
        self.assertEqual(d.state_before, "finished")
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(d.task, TASK)
        self.assertEqual(rec.names()[:2], ["undo", "cue"])
        self.assertNotIn("cancel", rec.names())

    def test_retry_while_acting_cancels_and_replans(self):
        rec = Recorder()
        rec.start_task()
        rec.s.instructions.append("只读不改")
        rec.clear()
        d = rec.say("再来一次")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "retry")
        self.assertEqual(d.state_before, "acting")
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(d.task, TASK)
        self.assertIn("只读不改", rec.s.instructions)
        self.assertEqual(rec.names()[:2], ["cancel", "retry"])
        self.assertEqual(rec.calls[0], ("cancel", "retry"))

    def test_new_task_while_acting_cancels_replaces_and_clears_context(self):
        rec = Recorder()
        rec.start_task()
        rec.s.record_action({"name": "click"})
        rec.s.instructions.append("不要保存")
        rec.s.ask_confirmation("确定吗？", resume_state="acting")
        rec.s.cancel_pending_confirmation()
        rec.clear()
        d = rec.say("改口，打开设置")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "new_task")
        self.assertEqual(d.intent, Intent.NEW_TASK)
        self.assertEqual(d.state_before, "acting")
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(d.task, "打开设置")
        self.assertEqual(d.task_text, "打开设置")
        self.assertTrue(d.task_changed)
        self.assertEqual(rec.s.task, "打开设置")
        self.assertEqual(rec.s.instructions, [])
        self.assertEqual(rec.s.corrections, [])
        self.assertEqual(rec.s.undo_stack, [])
        self.assertIsNone(rec.s.last_action)
        self.assertEqual(rec.names()[:2], ["cancel", "task"])
        self.assertEqual(rec.calls[0], ("cancel", "new_task"))
        self.assertIn(("task", "打开设置"), rec.calls)

    def test_new_task_without_text_clears_and_waits(self):
        rec = Recorder()
        rec.start_task()
        d = rec.say("重新开始")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "new_task_clear")
        self.assertEqual(d.state_after, "listening")
        self.assertIsNone(d.task)
        self.assertIsNone(rec.s.task)
        self.assertEqual(rec.names()[:2], ["cancel", "task"])
        self.assertIn(("task", None), rec.calls)

    def test_new_task_from_listening_does_not_cancel(self):
        rec = Recorder()
        rec.s.start_listening()
        rec.clear()
        d = rec.say("改口，打开设置")
        self.assertTrue(d.accepted)
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(rec.names()[0], "task")
        self.assertNotIn("cancel", rec.names())

    def test_redirect_task(self):
        rec = Recorder()
        rec.start_task()
        rec.clear()
        d = rec.say("不是让你打开记事本，是让你打开设置")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "new_task")
        self.assertEqual(rec.s.task, "打开设置")
        self.assertEqual(d.task_text, "打开设置")
        self.assertEqual(rec.names()[:2], ["cancel", "task"])
        self.assertIn(("task", "打开设置"), rec.calls)

    def test_new_task_clears_pending_confirmation(self):
        rec = Recorder()
        rec.start_task()
        rec.ask()
        d = rec.say("改口，打开设置")
        self.assertTrue(d.accepted)
        self.assertTrue(d.confirmation_cleared)
        self.assertIsNone(rec.s.pending_confirmation)
        self.assertEqual(rec.names()[:2], ["cancel", "task"])
        self.assertNotIn("confirm", rec.names())
        self.assertNotIn("reject", rec.names())


class ContinueInstructionTests(unittest.TestCase):
    def test_negated_constraint_while_acting_is_instruction_not_stop(self):
        rec = Recorder()
        rec.start_task()
        # VAD 把“不要保存”切成两片：第一片缓冲，第二片拼成完整约束后立即下发；
        # 不得触发 stop/cancel，也不需要再等 flush。
        d1 = rec.feed("不要")
        self.assertTrue(d1.deferred)
        self.assertEqual(rec.s.pending_fragments, "不要")
        self.assertEqual(rec.names(), [], "第一片缓冲期间没有任何回调")
        d2 = rec.feed("保存")
        self.assertFalse(d2.deferred)
        self.assertTrue(d2.accepted)
        self.assertEqual(d2.intent, Intent.CONTINUE)
        self.assertEqual(d2.action, "instruction")
        self.assertEqual(d2.text, "不要保存")
        self.assertEqual(d2.state_before, "acting")
        self.assertEqual(d2.state_after, "acting")
        self.assertEqual(d2.task, TASK)
        self.assertEqual(d2.task_text, "不要保存")
        self.assertTrue(d2.negated)
        self.assertEqual(rec.s.pending_fragments, "")
        self.assertEqual(rec.s.instructions, ["不要保存"])
        self.assertEqual(rec.calls[0], ("instruction", "不要保存"))
        self.assertNotIn("stop", rec.names())
        self.assertNotIn("cancel", rec.names())
        self.assertIsNone(rec.flush(), "已经结算，flush 返回 None")

    def test_plain_instruction_while_acting(self):
        rec = Recorder()
        rec.start_task()
        d = rec.say("顺便把字体调大一点")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "instruction")
        self.assertEqual(d.intent, Intent.CONTINUE)
        self.assertEqual(d.state_after, "acting")
        self.assertEqual(rec.s.task, TASK)
        self.assertEqual(rec.s.instructions, ["顺便把字体调大一点"])
        self.assertEqual(rec.calls[0], ("instruction", "顺便把字体调大一点"))
        self.assertNotIn("cancel", rec.names())

    def test_instruction_while_planning(self):
        rec = Recorder()
        rec.s.start_listening()
        rec.say("打开设置")
        rec.clear()
        d = rec.say("不要保存")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "instruction")
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(rec.s.instructions, ["不要保存"])
        self.assertEqual(rec.calls[0], ("instruction", "不要保存"))

    def test_instruction_while_paused_stays_paused(self):
        rec = Recorder()
        rec.start_task()
        rec.say("暂停")
        rec.clear()
        d = rec.say("不要保存")
        self.assertTrue(d.accepted)
        self.assertEqual(d.state_after, "paused")
        self.assertIn("继续后生效", d.message)
        self.assertEqual(rec.s.instructions, ["不要保存"])
        self.assertEqual(rec.calls[0], ("instruction", "不要保存"))

    def test_continue_after_finished_starts_new_task_and_clears_undo(self):
        for terminal in ("finished", "stopped", "error"):
            with self.subTest(state=terminal):
                rec = Recorder()
                rec.start_task("打开记事本")
                rec.s.record_action({"name": "click"})
                if terminal == "finished":
                    rec.s.finish("done")
                elif terminal == "stopped":
                    rec.say("停")
                else:
                    rec.s.fail("找不到按钮")
                rec.clear()
                d = rec.say("打开设置")
                self.assertTrue(d.accepted, terminal)
                self.assertEqual(d.action, "start_task")
                self.assertEqual(d.state_after, "planning")
                self.assertEqual(rec.s.task, "打开设置")
                self.assertEqual(rec.s.undo_stack, [], "新任务清空上一任务的撤销历史")
                self.assertEqual(rec.s.instructions, [])
                self.assertIn(("task", "打开设置"), rec.calls)
                self.assertNotIn("cancel", rec.names())

    def test_continue_from_listening_starts_task(self):
        rec = Recorder()
        rec.s.start_listening()
        rec.clear()
        d = rec.say("打开设置")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "start_task")
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(rec.s.task, "打开设置")

    def test_bu_yao_baocun_via_submit_is_instruction(self):
        rec = Recorder()
        rec.start_task()
        d = rec.say("不要保存")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "instruction")
        self.assertEqual(d.task_text, "不要保存")
        self.assertTrue(d.negated)
        self.assertEqual(rec.s.task, TASK)

    def test_negated_constraint_without_task_does_not_start_a_task(self):
        # 无任务时一句“不要保存/不要点那个”不是完整任务（常见于 stop 后的残留转写）：
        # 不应启动名为“不要保存”的新任务，也不触发 on_task/on_instruction。
        for initial in ("idle", "listening", "stopped", "finished", "error"):
            with self.subTest(state=initial):
                rec = Recorder()
                if initial == "listening":
                    rec.s.start_listening()
                elif initial == "stopped":
                    rec.start_task()
                    rec.say("停")
                elif initial == "finished":
                    rec.start_task()
                    rec.s.finish("done")
                elif initial == "error":
                    rec.start_task()
                    rec.s.fail("boom")
                rec.clear()
                d = rec.say("不要保存")
                self.assertFalse(d.accepted, initial)
                self.assertEqual(d.action, "noop", initial)
                # stopped/finished/error 会保留原 task 供“重试”；关键是它没有被改成“不要保存”。
                expected_task = None if initial in {"idle", "listening"} else TASK
                self.assertEqual(rec.s.task, expected_task, initial)
                self.assertEqual(rec.s.state, initial, initial)
                self.assertEqual(rec.names(), [], initial)
                self.assertIn("没有正在执行的任务", d.message)
                self.assertTrue(d.negated)


class ConfirmationFlowTests(unittest.TestCase):
    def test_confirm_accepts_pending_and_restores_state(self):
        rec = Recorder()
        rec.start_task()
        rec.ask("确定要删除这个文件吗？", resume_state="acting")
        self.assertEqual(rec.s.state, "waiting_confirmation")
        d = rec.say("对，就是这个")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.CONFIRM)
        self.assertEqual(d.action, "confirm")
        self.assertEqual(d.state_before, "waiting_confirmation")
        self.assertEqual(d.state_after, "acting")
        self.assertIsNone(rec.s.pending_confirmation)
        self.assertEqual(rec.calls[0], ("confirm", "确定要删除这个文件吗？"))
        self.assertIn(("cue", "confirm"), rec.calls)

    def test_confirm_with_other_text_is_ack_only(self):
        rec = Recorder()
        rec.start_task()
        rec.clear()
        d = rec.say("对，就是这个")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "ack")
        self.assertEqual(d.state_after, "acting")
        self.assertEqual(d.task, TASK)
        self.assertEqual(rec.names(), [], "没有待确认时不应触发 on_confirm")

    def test_weak_confirm_fragments_trigger_confirm_once(self):
        rec = Recorder()
        rec.start_task()
        rec.ask("确定吗？")
        d1 = rec.feed("嗯")
        self.assertFalse(d1.accepted)
        self.assertTrue(d1.deferred)
        self.assertEqual(d1.intent, Intent.CONFIRM)
        self.assertEqual(d1.state_after, "waiting_confirmation")
        self.assertEqual(rec.names(), [], "弱确认先缓冲，不立即执行")
        d2 = rec.feed("对")
        self.assertTrue(d2.accepted)
        self.assertEqual(d2.action, "confirm")
        self.assertEqual(d2.text, "嗯对")
        self.assertEqual(rec.confirm_hook_calls(), 1)
        d3 = rec.feed("就是这个")
        self.assertTrue(d3.accepted)
        self.assertEqual(d3.action, "ack")
        self.assertEqual(rec.confirm_hook_calls(), 1, "后续重复短应答只 ack，不重复 on_confirm")
        self.assertEqual(rec.s.state, "acting")

    def test_weak_confirm_flush_if_nothing_follows(self):
        rec = Recorder()
        rec.start_task()
        rec.ask("确定吗？")
        d1 = rec.feed("嗯")
        self.assertTrue(d1.deferred)
        d = rec.flush()
        self.assertIsNotNone(d)
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "confirm")
        self.assertEqual(rec.confirm_hook_calls(), 1)
        self.assertEqual(rec.s.state, "acting")

    def test_short_strong_confirm_is_immediate(self):
        rec = Recorder()
        rec.start_task()
        rec.ask("确定吗？")
        d = rec.feed("对")
        self.assertFalse(d.deferred)
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "confirm")
        self.assertEqual(rec.confirm_hook_calls(), 1)

    def test_weak_ack_without_pending_flushes_to_none(self):
        rec = Recorder()
        rec.start_task()
        d = rec.feed("嗯")
        self.assertTrue(d.deferred)
        self.assertIsNone(rec.flush())
        self.assertEqual(rec.names(), [])
        self.assertEqual(rec.s.state, "acting")

    def test_reject_pending_with_dui_bu(self):
        for text in ["不对", "不行", "不可以", "不是的", "不要", "别"]:
            with self.subTest(text=text):
                rec = Recorder()
                rec.start_task()
                rec.ask("确定要删除这个文件吗？")
                d = rec.say(text)
                self.assertTrue(d.accepted, text)
                self.assertEqual(d.intent, Intent.CORRECT, text)
                self.assertEqual(d.action, "reject_confirmation", text)
                self.assertTrue(d.rejected_confirmation, text)
                self.assertTrue(d.confirmation_cleared, text)
                self.assertEqual(d.state_after, "planning", text)
                self.assertIsNone(rec.s.pending_confirmation)
                self.assertEqual(rec.calls[0], ("reject", "确定要删除这个文件吗？"), text)
                self.assertNotIn("confirm", rec.names(), text)

    def test_reject_with_correction_also_emits_correct(self):
        rec = Recorder()
        rec.start_task()
        rec.ask("确定要点击“删除”吗？")
        d = rec.say("不对，往右一点")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "reject_confirmation")
        self.assertEqual(d.intent, Intent.CORRECT)
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(rec.names()[:2], ["reject", "correct"])
        self.assertEqual(rec.calls[1][1].kind, "move")
        self.assertEqual(rec.calls[1][1].direction, "right")
        self.assertNotIn("confirm", rec.names())

    def test_reject_with_target_correction(self):
        rec = Recorder()
        rec.start_task()
        rec.ask("确定要点击“取消”吗？")
        d = rec.say("不是那个，是右边那个")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "reject_confirmation")
        self.assertTrue(d.rejected_confirmation)
        self.assertEqual(rec.names()[:2], ["reject", "correct"])
        self.assertEqual(rec.calls[1][1].target, "右边那个")

    def test_generic_reject_does_not_emit_correct(self):
        rec = Recorder()
        rec.start_task()
        rec.ask()
        d = rec.say("不对")
        self.assertTrue(d.accepted)
        self.assertEqual(rec.names()[0], "reject")
        self.assertNotIn("correct", rec.names(), "泛化拒绝只 on_reject，不额外 on_correct")

    def test_continue_while_pending_rejects_and_adds_instruction(self):
        rec = Recorder()
        rec.start_task()
        rec.ask("确定要保存吗？")
        d = rec.say("不要保存")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.CONTINUE)
        self.assertEqual(d.action, "instruction")
        self.assertTrue(d.rejected_confirmation)
        self.assertTrue(d.confirmation_cleared)
        self.assertTrue(d.negated)
        self.assertEqual(d.state_after, "planning")
        self.assertIsNone(rec.s.pending_confirmation)
        self.assertEqual(rec.s.instructions, ["不要保存"])
        self.assertEqual(rec.calls[0], ("reject", "确定要保存吗？"))
        self.assertIn(("instruction", "不要保存"), rec.calls)
        self.assertNotIn("cancel", rec.names())

    def test_other_task_sentence_while_pending_rejects_and_instructs(self):
        rec = Recorder()
        rec.start_task()
        rec.ask("确定吗？")
        d = rec.say("先别管这个，把窗口最大化")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "instruction")
        self.assertTrue(d.rejected_confirmation)
        self.assertEqual(rec.names()[0], "reject")
        self.assertIn(("instruction", "先别管这个,把窗口最大化"), rec.calls)

    def test_stop_beats_confirm_when_pending(self):
        rec = Recorder()
        rec.start_task()
        rec.ask("确定要删除吗？")
        d = rec.say("停")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.STOP)
        self.assertEqual(d.action, "stop")
        self.assertEqual(d.state_after, "stopped")
        self.assertTrue(d.confirmation_cleared)
        self.assertFalse(d.rejected_confirmation)
        self.assertIsNone(rec.s.pending_confirmation)
        self.assertEqual(rec.names()[:3], ["cancel", "stop", "cue"])
        self.assertEqual(rec.calls[0], ("cancel", "stop"))
        self.assertNotIn("confirm", rec.names())
        self.assertNotIn("reject", rec.names())

    def test_suanle_beats_confirm_and_stops(self):
        rec = Recorder()
        rec.start_task()
        rec.ask("确定要删除吗？")
        d = rec.say("算了")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.STOP)
        self.assertEqual(d.state_after, "stopped")
        self.assertTrue(d.confirmation_cleared)
        self.assertNotIn("confirm", rec.names())

    def test_retry_beats_confirm_and_clears_pending(self):
        rec = Recorder()
        rec.start_task()
        rec.ask("确定吗？")
        d = rec.say("重试")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.RETRY)
        self.assertEqual(d.action, "retry")
        self.assertEqual(d.state_after, "planning")
        self.assertTrue(d.confirmation_cleared)
        self.assertIsNone(rec.s.pending_confirmation)
        self.assertNotIn("confirm", rec.names())

    def test_undo_beats_confirm_and_clears_pending(self):
        rec = Recorder()
        rec.start_task()
        rec.s.record_action({"name": "click"})
        rec.ask("确定吗？")
        d = rec.say("撤销")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.UNDO)
        self.assertEqual(d.action, "undo")
        self.assertTrue(d.confirmation_cleared)
        self.assertIsNone(rec.s.pending_confirmation)
        self.assertNotIn("confirm", rec.names())

    def test_pending_confirm_then_continue_shorthand_is_confirm(self):
        # 有待确认时“继续”= 确认（不是 resume）。
        rec = Recorder()
        rec.start_task()
        rec.ask("是否继续点击下一步？", resume_state="acting")
        d = rec.say("继续")
        self.assertEqual(d.intent, Intent.CONFIRM)
        self.assertEqual(d.action, "confirm")
        self.assertEqual(d.state_after, "acting")
        self.assertEqual(rec.confirm_hook_calls(), 1)

    def test_ask_confirmation_resets_dedupe_window(self):
        # 刚说过“往右一点”后进入待确认；再说同一句是对待确认项的纠正/拒绝，不能当重复 final 丢掉。
        rec = Recorder()
        rec.start_task()
        d1 = rec.say("往右一点", dt=1.0)
        self.assertTrue(d1.accepted)
        rec.begin_acting()
        rec.ask("确定要点击“删除”吗？")
        d2 = rec.say("往右一点", dt=0.3)
        self.assertFalse(d2.duplicate)
        self.assertTrue(d2.accepted)
        self.assertEqual(d2.action, "reject_confirmation")
        self.assertTrue(d2.rejected_confirmation)
        self.assertEqual(rec.calls[0], ("reject", "确定要点击“删除”吗？"))
        self.assertIn("correct", rec.names())

    def test_ask_confirmation_defaults_and_cancel_api(self):
        s = VoiceInteractionState()
        s.start_listening()
        s.submit("打开设置", now=1.0)
        s.begin_acting()
        p = s.ask_confirmation("确定吗？", now=2.0)
        self.assertIsInstance(p, PendingConfirmation)
        self.assertEqual(p.resume_state, "acting")
        self.assertEqual(s.state, "waiting_confirmation")
        p2 = s.cancel_pending_confirmation()
        self.assertIs(p, p2)
        self.assertIsNone(s.pending_confirmation)
        self.assertEqual(s.state, "acting")
        self.assertIsNone(s.cancel_pending_confirmation())

    def test_reject_while_paused_from_pending(self):
        rec = Recorder()
        rec.start_task()
        rec.ask("确定吗？")
        rec.say("暂停")
        self.assertEqual(rec.s.state, "paused")
        rec.clear()
        d = rec.say("不对")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "reject_confirmation")
        self.assertEqual(d.state_after, "paused")
        self.assertIsNone(rec.s.pending_confirmation)
        self.assertEqual(rec.s.state_before_pause, "planning")
        d = rec.say("继续")
        self.assertTrue(d.accepted)
        self.assertEqual(d.state_after, "planning")


class FragmentAndPriorityTests(unittest.TestCase):
    def test_stop_urgent_overrides_buffered_fragment(self):
        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("往右").deferred)
        d = rec.feed("停")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.STOP)
        self.assertEqual(d.state_after, "stopped")
        self.assertEqual(rec.s.pending_fragments, "")
        self.assertEqual(rec.names()[:2], ["cancel", "stop"])
        self.assertNotIn("correct", rec.names(), "缓冲中的方向纠正应被丢弃，不能先微调再停")

    def test_stop_urgent_overrides_filler_fragment(self):
        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("嗯").deferred)
        d = rec.feed("停")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.STOP)
        self.assertEqual(d.state_after, "stopped")
        self.assertEqual(rec.names()[:2], ["cancel", "stop"])

    def test_negative_prefix_plus_ting_is_not_stop(self):
        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("不要").deferred)
        d = rec.feed("停")
        self.assertEqual(d.intent, Intent.RESUME)
        self.assertFalse(d.accepted)
        self.assertEqual(d.state_after, "acting")
        self.assertEqual(rec.names(), [])
        self.assertNotIn("stop", rec.names())
        self.assertNotIn("cancel", rec.names())

    def test_negative_prefix_plus_baocun_merges_before_saving(self):
        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("不要").deferred)
        self.assertEqual(rec.s.pending_fragments, "不要")
        d = rec.feed("保存")
        self.assertFalse(d.deferred, "拼成完整的“不要保存”后立即作为约束下发")
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "instruction")
        self.assertEqual(d.text, "不要保存")
        self.assertEqual(d.task_text, "不要保存")
        self.assertEqual(rec.s.pending_fragments, "")
        self.assertEqual(rec.s.instructions, ["不要保存"])
        self.assertEqual(rec.names(), ["instruction"], "全程没有 stop/cancel")
        self.assertIsNone(rec.flush())

    def test_dont_click_that_then_click_this_merges_into_target_correction(self):
        rec = Recorder()
        rec.start_task()
        d1 = rec.feed("不要点那个")
        self.assertTrue(d1.deferred)
        self.assertEqual(d1.intent, Intent.CONTINUE)
        self.assertEqual(rec.names(), [])
        d2 = rec.feed("点这个")
        self.assertTrue(d2.accepted)
        self.assertEqual(d2.intent, Intent.CORRECT)
        self.assertEqual(d2.action, "correct.target")
        self.assertEqual(d2.text, "不要点那个点这个")
        self.assertEqual(d2.correction.target, "这个")
        self.assertEqual(d2.correction.rejected_target, "那个")
        self.assertEqual(rec.names()[:2], ["cancel", "correct"])
        self.assertNotIn("stop", rec.names())
        self.assertEqual(rec.s.state, "planning")

    def test_dont_click_that_alone_flushes_as_constraint(self):
        rec = Recorder()
        rec.start_task()
        d1 = rec.feed("不要点那个")
        self.assertTrue(d1.deferred)
        d = rec.flush()
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.CONTINUE)
        self.assertEqual(d.action, "instruction")
        self.assertTrue(d.negated)
        self.assertEqual(d.task_text, "不要点那个")
        self.assertNotIn("stop", rec.names())
        self.assertEqual(rec.names(), ["instruction"])

    def test_should_be_three_fragments(self):
        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("应该").deferred)
        self.assertTrue(rec.feed("是").deferred)
        self.assertEqual(rec.s.pending_fragments, "应该是")
        self.assertEqual(rec.names(), [])
        d = rec.feed("设置")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.CORRECT)
        self.assertEqual(d.correction.kind, "target")
        self.assertEqual(d.correction.target, "设置")
        self.assertEqual(rec.names()[:2], ["cancel", "correct"])

    def test_should_be_two_fragments(self):
        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("应该").deferred)
        d = rec.feed("是设置")
        self.assertTrue(d.accepted)
        self.assertEqual(d.correction.target, "设置")

    def test_not_that_split(self):
        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("不是").deferred)
        self.assertEqual(rec.names(), [])
        d = rec.feed("那个")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.CORRECT)
        self.assertEqual(d.correction.kind, "target")
        self.assertEqual(d.correction.target, None)
        self.assertEqual(d.correction.rejected_target, "那个")
        self.assertEqual(rec.names()[:2], ["cancel", "correct"])

    def test_bu_plus_dui_with_pending_rejects_not_confirms(self):
        rec = Recorder()
        rec.start_task()
        rec.ask("确定要删除吗？")
        self.assertTrue(rec.feed("不").deferred)
        self.assertEqual(rec.names(), [], "半截“不”不能当确认/纠正执行")
        d = rec.feed("对")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.CORRECT)
        self.assertEqual(d.action, "reject_confirmation")
        self.assertEqual(rec.names()[0], "reject")
        self.assertNotIn("confirm", rec.names())

    def test_retry_fragments_merge_and_trigger_once(self):
        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("再来").deferred)
        d = rec.feed("一次")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.RETRY)
        self.assertEqual(d.action, "retry")
        self.assertEqual(d.text, "再来一次")
        self.assertEqual(rec.names()[:2], ["cancel", "retry"])
        self.assertEqual(rec.names().count("retry"), 1)

    def test_retry_soft_form_flushes_alone(self):
        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("重新来").deferred)
        d = rec.flush()
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "retry")
        self.assertEqual(rec.names().count("retry"), 1)

    def test_restart_split_into_chongxin_kaishi(self):
        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("重新").deferred)
        self.assertEqual(rec.names(), [])
        d = rec.feed("开始")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.NEW_TASK)
        self.assertEqual(d.action, "new_task_clear")
        self.assertEqual(d.state_after, "listening")
        self.assertIsNone(rec.s.task)
        self.assertEqual(rec.names()[:2], ["cancel", "task"])
        self.assertIn(("task", None), rec.calls)

    def test_filler_then_task_does_not_leak_into_task(self):
        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("嗯").deferred)
        d = rec.feed("不要保存")
        self.assertFalse(d.deferred)
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "instruction")
        self.assertEqual(d.text, "不要保存")
        self.assertEqual(d.task_text, "不要保存")
        self.assertEqual(rec.s.instructions, ["不要保存"])
        self.assertEqual(rec.s.pending_fragments, "")
        self.assertIsNone(rec.flush())

    def test_stale_fragment_is_auto_flushed_before_next_command(self):
        rec = Recorder()
        rec.start_task()
        d1 = rec.feed("往右")  # t = 101.2
        self.assertTrue(d1.deferred)
        rec.tick(5.0)  # 超过 fragment_window_s=1.5
        d = rec.feed("重试")
        self.assertTrue(d.accepted)
        self.assertEqual(d.intent, Intent.RETRY)
        self.assertEqual(d.action, "retry")
        # 旧碎片先按“上一句说完了”结算为纠正，再执行重试
        self.assertEqual(rec.names()[:2], ["cancel", "correct"])
        self.assertIn(("cancel", "retry"), rec.calls)
        self.assertEqual(rec.s.pending_fragments, "")

    def test_empty_flush_returns_none(self):
        rec = Recorder()
        rec.start_task()
        self.assertIsNone(rec.flush())
        self.assertTrue(rec.feed("一下").deferred)
        self.assertIsNone(rec.flush())
        self.assertEqual(rec.names(), [])

    def test_fragment_does_not_trigger_hooks_until_completed(self):
        rec = Recorder()
        rec.start_task()
        self.assertTrue(rec.feed("应该").deferred)
        self.assertTrue(rec.feed("是").deferred)
        self.assertEqual(rec.names(), [])
        d = rec.feed("设置")
        self.assertTrue(d.accepted)
        self.assertEqual(rec.names().count("correct"), 1)


class HookAndIntegrationTests(unittest.TestCase):
    def test_register_cancel_callback_runs_before_on_cancel(self):
        order: list[tuple] = []

        def cb1(reason, decision):
            order.append(("cb1", reason, decision.state_before))

        def cb2(reason, decision):
            order.append(("cb2", reason))

        hooks = VoiceHooks(on_cancel=lambda reason, d: order.append(("hook", reason)))
        s = VoiceInteractionState(hooks, clock=lambda: 10.0)
        s.register_cancel(cb1)
        s.register_cancel(cb2)
        s.start_listening()
        s.submit("打开设置", now=1.0)
        s.begin_planning()
        s.begin_acting()
        d = s.submit("停", now=2.0)
        self.assertEqual(
            order,
            [("cb1", "stop", "acting"), ("cb2", "stop"), ("hook", "stop")],
        )
        self.assertEqual(d.events[:3], ["cancel_callback", "cancel_callback", "on_cancel"])
        s.unregister_cancel(cb1)
        order.clear()
        s.submit("重试", now=3.0)
        # 重试是 planning 状态 → 没有在途动作，不触发 cancel 系列

    def test_hook_exception_is_captured_not_raised(self):
        def boom(*args):
            raise RuntimeError("boom")

        hooks = VoiceHooks(on_stop=boom, on_state_change=boom, on_cue=boom)
        s = VoiceInteractionState(hooks, clock=lambda: 1.0)
        s.start_listening()
        s.submit("打开设置", now=2.0)
        s.begin_planning()
        s.begin_acting()
        d = s.submit("停", now=3.0)
        self.assertTrue(d.accepted)
        self.assertEqual(d.state_after, "stopped")
        self.assertTrue(d.hook_errors)
        self.assertTrue(any("on_stop" in e and "RuntimeError" in e for e in d.hook_errors))
        self.assertTrue(any("on_state_change" in e for e in d.hook_errors))
        self.assertTrue(any("on_cue" in e for e in d.hook_errors))
        self.assertTrue(s.hook_errors)

    def test_lifecycle_state_change_hook_gets_none_decision(self):
        seen: list[tuple] = []
        hooks = VoiceHooks(on_state_change=lambda old, new, d: seen.append((old, new, d)))
        s = VoiceInteractionState(hooks)
        s.start_listening()
        s.submit("打开设置", now=1.0)
        s.begin_planning()
        s.begin_acting()
        s.finish("done")
        self.assertEqual([(old, new) for old, new, _ in seen], [
            ("idle", "listening"),
            ("listening", "planning"),
            ("planning", "acting"),
            ("acting", "finished"),
        ])
        # 生命周期方法（start_listening / begin_acting / finish）没有语音决策，传 None；
        # 由语音指令触发的 listening → planning 传对应 VoiceDecision。
        self.assertIsNone(seen[0][2])
        self.assertIsInstance(seen[1][2], VoiceDecision)
        self.assertEqual(seen[1][2].action, "start_task")
        self.assertIsNone(seen[2][2])
        self.assertIsNone(seen[3][2])

    def test_voice_state_change_hook_gets_decision(self):
        seen: list[tuple] = []
        hooks = VoiceHooks(on_state_change=lambda old, new, d: seen.append((old, new, d)))
        s = VoiceInteractionState(hooks, clock=lambda: 1.0)
        s.state = "acting"
        s.task = TASK
        d = s.submit("暂停", now=2.0)
        self.assertEqual(len(seen), 1)
        old, new, decision = seen[0]
        self.assertEqual((old, new), ("acting", "paused"))
        self.assertIs(decision, d)

    def test_decision_to_dict_is_json_serializable(self):
        rec = Recorder()
        rec.start_task()
        d = rec.say("往右一点")
        data = json.loads(json.dumps(d.to_dict(), ensure_ascii=False))
        self.assertEqual(data["type"], "voice_decision")
        self.assertEqual(data["intent"], "correct")
        self.assertEqual(data["action"], "correct.move")
        self.assertTrue(data["accepted"])
        self.assertEqual(data["stateBefore"], "acting")
        self.assertEqual(data["stateAfter"], "planning")
        self.assertEqual(data["task"], TASK)
        self.assertEqual(data["correction"]["offsetPx"], [40.0, 0.0])
        self.assertEqual(data["cue"], "correct")
        self.assertIn("on_cancel", data["events"])
        self.assertIn("on_correct", data["events"])
        self.assertIn("on_cue", data["events"])
        self.assertEqual(data["hookErrors"], [])

    def test_deferred_decision_to_dict(self):
        rec = Recorder()
        rec.start_task()
        d = rec.feed("往右")
        data = json.loads(json.dumps(d.to_dict(), ensure_ascii=False))
        self.assertTrue(data["deferred"])
        self.assertFalse(data["accepted"])
        self.assertEqual(data["action"], "buffer")
        self.assertEqual(data["pendingFragments"], "往右")

    def test_history_records_non_deferred_decisions(self):
        rec = Recorder()
        rec.start_task()
        rec.say("往右一点")
        rec.say("不对")
        rec.say("停")
        intents = [h.intent for h in rec.s.history[-3:]]
        self.assertEqual(intents, [Intent.CORRECT, Intent.CORRECT, Intent.STOP])
        self.assertIs(rec.s.last_decision, rec.s.history[-1])

    def test_record_action_and_clear_task(self):
        s = VoiceInteractionState()
        s.start_listening()
        s.submit("打开设置", now=1.0)
        s.record_action({"a": 1})
        s.record_action({"a": 2}, undoable=False)
        self.assertEqual(s.undo_stack, [{"a": 1}])
        self.assertEqual(s.last_action, {"a": 2})
        s.clear_task()
        self.assertIsNone(s.task)
        self.assertEqual(s.undo_stack, [])
        self.assertIsNone(s.last_action)

    def test_hooks_can_be_wired_after_construction(self):
        seen: list[str] = []
        s = VoiceInteractionState()
        s.hooks.on_pause = lambda d: seen.append("pause")
        s.start_listening()
        s.submit("打开设置", now=1.0)
        s.begin_planning()
        s.begin_acting()
        s.submit("暂停", now=2.0)
        self.assertEqual(seen, ["pause"])


class PluggableClassifierTests(unittest.TestCase):
    """后续换 LLM 分类器的接口：parser(text, ParseContext) -> IntentResult。"""

    def test_custom_parser_is_used_and_receives_context(self):
        seen: list[tuple[str, bool, str]] = []

        def fake_parser(text, ctx):
            seen.append((text, ctx.pending_confirmation, ctx.state))
            if ctx.pending_confirmation and text == "嗯":
                return IntentResult(Intent.CONFIRM, 0.9, text, normalize_text(text), rule="llm.confirm", task_text=None)
            return IntentResult(
                Intent.CONTINUE, 0.88, text, normalize_text(text),
                rule="llm.continue", task_text=f"LLM任务：{text}",
            )

        s = VoiceInteractionState(parser=fake_parser, clock=lambda: 1.0)
        s.start_listening()
        d = s.submit("帮我整理桌面上的文件", now=2.0)
        self.assertEqual(d.action, "start_task")
        self.assertEqual(d.state_after, "planning")
        self.assertEqual(s.task, "LLM任务：帮我整理桌面上的文件")
        self.assertEqual(d.rule, "llm.continue")
        self.assertEqual(seen[0], ("帮我整理桌面上的文件", False, "listening"))

        s.begin_acting()
        s.ask_confirmation("确定吗？", resume_state="acting", now=3.0)
        d = s.submit("嗯", now=4.0)
        self.assertTrue(d.accepted)
        self.assertEqual(d.action, "confirm")
        self.assertEqual(d.intent, Intent.CONFIRM)
        self.assertEqual(d.rule, "llm.confirm")
        self.assertEqual(seen[-1], ("嗯", True, "waiting_confirmation"))

    def test_custom_parser_must_return_intent_result(self):
        s = VoiceInteractionState(parser=lambda text, ctx: {"intent": "stop"}, clock=lambda: 1.0)
        with self.assertRaises(TypeError):
            s.submit("停", now=2.0)

    def test_default_parser_is_rule_based(self):
        s = VoiceInteractionState(clock=lambda: 1.0)
        self.assertIsNone(s.parser)
        s.start_listening()
        d = s.submit("往右一点", now=2.0)
        self.assertEqual(d.intent, Intent.CORRECT)
        self.assertEqual(d.rule, "correct.move.direction")


if __name__ == "__main__":
    unittest.main(verbosity=2)

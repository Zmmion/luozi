"""Self-correction monitor for Luozi action execution (v0.7).

Pure, offline logic: it never executes tools and never calls the network.
The engine feeds every realtime tool result to :meth:`ActionMonitor.observe`;
when an action failed, was not verified, opened the wrong app, or a ``finish``
claim was rejected, the monitor produces a Chinese "self-check" prompt that
the engine injects before letting the model continue. Repeated unresolved
errors escalate to ``ask_user`` / honest failure and block blind execution.

The optional semantic review (``ActionCritic``) lives in ``action_critic.py``;
this module only consumes its verdict through a synthetic unverified result.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any

DEFAULT_MAX_REFLECTIONS = 2
ENV_MAX_REFLECTIONS = "LUOZI_RECOVERY_MAX"

_VISUAL_EVIDENCE_TOOLS = {"visual_click", "drag", "scroll"}
_IGNORED_TOOLS = {"propose_plan", "predict_next"}
_SUSPECT_REASONS = {
    "planner_point_clicked_no_change",
    "planner_point_and_grounder_unverified",
    "duplicate_click_blocked",
    "click_failed",
    "app_point_no_change_expected",
    "unverified",
}


def _text(value: Any, limit: int = 300) -> str:
    try:
        text = "" if value is None else str(value)
    except Exception:
        text = ""
    text = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    return text[:limit]


def _safe_json(value: Any, limit: int = 600) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        text = _text(value)
    return text[:limit]


@dataclass
class MonitorDecision:
    """Result of observing one tool/action result."""

    status: str = "ok"
    should_reflect: bool = False
    escalate: bool = False
    reason: str = ""
    diagnosis: str = ""
    prompt: str = ""
    attempt: int = 0
    max_attempts: int = DEFAULT_MAX_REFLECTIONS
    action_name: str = ""
    pending: bool = False
    resolved: bool = False
    message: str = ""
    timestamp: float = field(default_factory=time.time)

    def to_event(self) -> dict[str, Any]:
        """JSON-safe short event for WebSocket/status consumers."""
        return {
            "type": "reflection",
            "status": self.status,
            "should_reflect": bool(self.should_reflect),
            "escalate": bool(self.escalate),
            "reason": self.reason,
            "diagnosis": self.diagnosis,
            "attempt": int(self.attempt),
            "max_attempts": int(self.max_attempts),
            "action_name": self.action_name,
            "pending": bool(self.pending),
            "resolved": bool(self.resolved),
            "message": self.message,
            "ts": float(self.timestamp),
        }


class ActionMonitor:
    """Per-turn deterministic self-correction state machine."""

    def __init__(self, max_reflections: int | None = None) -> None:
        if max_reflections is None:
            raw = (os.environ.get(ENV_MAX_REFLECTIONS) or "").strip()
            try:
                max_reflections = int(raw) if raw else DEFAULT_MAX_REFLECTIONS
            except (TypeError, ValueError):
                max_reflections = DEFAULT_MAX_REFLECTIONS
        try:
            value = int(max_reflections)
        except (TypeError, ValueError):
            value = DEFAULT_MAX_REFLECTIONS
        self.max_reflections = max(0, min(8, value))
        self._pending = False
        self._exhausted = False
        self._attempt = 0
        self._reflections = 0
        self._last_status = "ok"
        self._last_diagnosis = ""
        self._last_reason = ""
        self._last_hint = ""
        self._last_action = ""
        self._last_user_text = ""
        self._history: list[dict[str, Any]] = []
        self.total_reflections = 0
        self.total_recoveries = 0
        self.total_failures = 0

    # ------------------------------------------------------------------ state
    @property
    def pending(self) -> bool:
        return bool(self._pending)

    @property
    def exhausted(self) -> bool:
        return bool(self._exhausted)

    @property
    def reflections(self) -> int:
        return int(self._reflections)

    @property
    def attempt(self) -> int:
        return int(self._attempt)

    def reset_turn(self) -> None:
        """New user utterance: clear unresolved error state for this turn."""
        self._pending = False
        self._exhausted = False
        self._attempt = 0
        self._reflections = 0
        self._last_status = "ok"
        self._last_diagnosis = ""
        self._last_reason = ""
        self._last_hint = ""
        self._last_action = ""
        self._last_user_text = ""
        self._history.clear()

    def status(self) -> dict[str, Any]:
        return {
            "pending": bool(self._pending),
            "exhausted": bool(self._exhausted),
            "attempt": int(self._attempt),
            "max_reflections": int(self.max_reflections),
            "reflections": int(self._reflections),
            "total_reflections": int(self.total_reflections),
            "total_recoveries": int(self.total_recoveries),
            "total_failures": int(self.total_failures),
            "last_status": self._last_status,
            "last_diagnosis": self._last_diagnosis,
            "last_action": self._last_action,
        }

    # -------------------------------------------------------------- prompts
    def _build_prompt(
        self,
        *,
        action_name: str,
        args: Any,
        result: dict[str, Any],
        status: str,
        diagnosis: str,
        attempt: int,
        user_text: str,
        context: str,
        hint: str,
        escalate: bool,
    ) -> str:
        goal = _text(user_text, 500) or "（当前用户目标见最近用户话术）"
        ctx = _text(context, 500)
        outcome = {
            "ok": result.get("ok"),
            "verified": result.get("verified"),
            "error": _text(result.get("error"), 200),
            "reason": _text(result.get("reason"), 160),
            "message": _text(result.get("message"), 260),
            "wrong_app": bool(result.get("wrong_app")),
            "foregroundWindow": _text(result.get("foregroundWindow"), 120),
        }
        critic = result.get("critic")
        if isinstance(critic, dict):
            outcome["critic"] = {
                "verdict": _text(critic.get("verdict"), 20),
                "diagnosis": _text(critic.get("diagnosis"), 160),
                "correction": _text(critic.get("correction"), 160),
                "confidence": critic.get("confidence"),
            }
        lines = [
            "【自检监控提示｜系统消息，不是用户的新指令】",
            f"用户目标：{goal}",
            f"上一步动作：{action_name} 参数：{_safe_json(args, 360)}",
            f"执行结果：{_safe_json(outcome, 520)}",
            f"监控判断：{diagnosis}（状态：{status}，第 {attempt}/{self.max_reflections + 1} 次自检）",
        ]
        if ctx:
            lines.append(f"最近上下文：{ctx}")
        if hint:
            lines.append(f"系统提示：{_text(hint, 300)}")
        if escalate:
            lines += [
                "【必须停止原计划】连续自我纠正仍未通过验证，不能再重复旧动作或继续盲点。",
                "现在只能：调用 ask_user 向用户说明当前卡在哪里并询问下一步；或调用 finish(success=false) 如实结束。",
                "不得调用其他动作工具，不得宣称任务成功。",
            ]
        else:
            lines += [
                "【现在请先自检，再决定下一步】",
                "1. 不要继续原计划硬做；先复核最新截图，判断上一步错在哪里（目标找错/坐标偏/点错按钮/进错应用/输入位置错/界面未就绪/步骤顺序错等）。",
                "2. 不要原样重复刚才失败或可疑的同一个动作/目标/坐标；重试必须换策略（重新观察、换目标、关闭错误窗口、修正参数、改用键盘等），并说明依据。",
                "3. 每次只做一个动作；做完后核对新画面是否真正朝用户目标前进。",
                "4. 如果无法确认、连续失败或需要用户协助：调用 ask_user，或如实 finish(success=false)。绝不能把未达成说成成功。",
                "5. 只有观察到目标状态确已达成，才可调用 finish(success=true)。",
            ]
        return "\n".join(lines)[:2200]

    def _decision(
        self,
        *,
        status: str,
        should_reflect: bool,
        escalate: bool,
        reason: str,
        diagnosis: str,
        action_name: str,
        args: Any,
        result: dict[str, Any],
        user_text: str,
        context: str,
        hint: str,
        attempt: int,
        resolved: bool = False,
        message: str = "",
    ) -> MonitorDecision:
        prompt = ""
        if should_reflect:
            prompt = self._build_prompt(
                action_name=action_name,
                args=args,
                result=result,
                status=status,
                diagnosis=diagnosis,
                attempt=attempt,
                user_text=user_text,
                context=context,
                hint=hint,
                escalate=escalate,
            )
        return MonitorDecision(
            status=status,
            should_reflect=should_reflect,
            escalate=escalate,
            reason=reason,
            diagnosis=diagnosis,
            prompt=prompt,
            attempt=attempt,
            max_attempts=self.max_reflections,
            action_name=action_name,
            pending=bool(self._pending),
            resolved=resolved,
            message=message,
        )

    # -------------------------------------------------------------- observe
    def observe(
        self,
        name: Any,
        args: Any = None,
        result: Any = None,
        entry: dict[str, Any] | None = None,
        *,
        user_text: str = "",
        context: str = "",
    ) -> MonitorDecision:
        """Classify one tool result. Never raises; unknown shapes fail safe."""
        started = time.time()
        try:
            return self._observe(str(name or ""), args, result, entry, user_text, context)
        except Exception as exc:  # noqa: BLE001 - monitor must never break the loop
            # Fail-open: let the normal tool result flow continue.
            self._last_status = "monitor_error"
            return MonitorDecision(
                status="monitor_error",
                should_reflect=False,
                reason=f"{type(exc).__name__}: {_text(exc, 120)}",
                diagnosis="自检模块内部异常，已按 fail-open 继续。",
                attempt=self._attempt,
                max_attempts=self.max_reflections,
                action_name=_text(name, 80),
                pending=self._pending,
                timestamp=started,
            )

    def _observe(
        self,
        name: str,
        args: Any,
        raw_result: Any,
        entry: dict[str, Any] | None,
        user_text: str,
        context: str,
    ) -> MonitorDecision:
        result: dict[str, Any] = raw_result if isinstance(raw_result, dict) else {}
        ent: dict[str, Any] = entry if isinstance(entry, dict) else {}
        ok = bool(result.get("ok"))
        error_text = _text(result.get("error"), 240)
        reason_text = _text(result.get("reason"), 160)
        message = _text(result.get("message"), 320)
        hint = _text(result.get("hint"), 400)
        combined = " ".join((error_text, reason_text, message)).lower()
        self._last_action = name
        self._last_user_text = _text(user_text, 500)

        # The engine's exhausted-tool gate: do not count/increment again.
        if error_text == "recovery_exhausted":
            return self._decision(
                status="exhausted",
                should_reflect=False,
                escalate=True,
                reason="recovery_exhausted",
                diagnosis="纠正预算已用尽，动作已被阻止。",
                action_name=name,
                args=args,
                result=result,
                user_text=user_text,
                context=context,
                hint=hint,
                attempt=self._attempt,
                message=message,
            )

        # --- finish: accepted vs rejected --------------------------------
        if name == "finish":
            if result.get("finished") or (ok and not error_text):
                was_pending = self._pending
                self._pending = False
                self._exhausted = False
                self._attempt = 0
                self._last_status = "ok"
                self._last_diagnosis = ""
                self._record("finish_accepted", "finish", was_pending, False)
                if was_pending:
                    self.total_recoveries += 1
                return self._decision(
                    status="ok",
                    should_reflect=False,
                    escalate=False,
                    reason="finish_accepted",
                    diagnosis="任务已由模型结束。",
                    action_name=name,
                    args=args,
                    result=result,
                    user_text=user_text,
                    context=context,
                    hint="",
                    attempt=0,
                    resolved=was_pending,
                )
            if error_text.startswith("finish_rejected_") or not ok:
                diagnosis = message or hint or error_text or "finish 被拒绝：尚无足够证据判定成功。"
                status = "finish_rejected" if error_text.startswith("finish_rejected_") else "failed"
                return self._suspect(
                    status=status,
                    reason=error_text or "finish_rejected",
                    diagnosis=diagnosis,
                    hint=hint,
                    action_name=name,
                    args=args,
                    result=result,
                    user_text=user_text,
                    context=context,
                )
            # Unusual finish result: fail-open to ok.
            return self._ok_or_recover(name, args, result, ent, user_text, context, neutral=True)

        # --- ask_user: pause, do not reflect -----------------------------
        if name == "ask_user":
            if result.get("asked") or ok:
                self._last_status = "paused"
                self._last_diagnosis = "已向用户提问，等待用户回答。"
                self._record("paused", name, self._pending, False)
                return self._decision(
                    status="paused",
                    should_reflect=False,
                    escalate=False,
                    reason="asked_user",
                    diagnosis=self._last_diagnosis,
                    action_name=name,
                    args=args,
                    result=result,
                    user_text=user_text,
                    context=context,
                    hint="",
                    attempt=self._attempt,
                    message=message,
                )
            # Failed ask_user behaves like any failed action.

        # --- non-action / bookkeeping tools ------------------------------
        if name in _IGNORED_TOOLS or (name == "wait" and ok):
            self._record("ignored", name, self._pending, False)
            return self._decision(
                status="ignored",
                should_reflect=False,
                escalate=False,
                reason="bookkeeping_tool",
                diagnosis="非执行类工具，不触发自检。",
                action_name=name,
                args=args,
                result=result,
                user_text=user_text,
                context=context,
                hint="",
                attempt=self._attempt,
            )

        # --- hard failure -------------------------------------------------
        if not ok:
            failed_diag = f"上一步动作执行失败：{error_text or reason_text or '工具返回 ok=false'}"
            if error_text and reason_text and reason_text not in error_text:
                failed_diag += f"（reason={reason_text}）"
            return self._suspect(
                status="failed",
                reason=reason_text or error_text or "action_failed",
                diagnosis=failed_diag,
                hint=hint,
                action_name=name,
                args=args,
                result=result,
                user_text=user_text,
                context=context,
            )

        # --- wrong app ----------------------------------------------------
        if bool(result.get("wrong_app")) or any(
            token in combined for token in ("wrong_app", "app_launch_window_mismatch", "foregroundwindow")
        ) and bool(result.get("wrong_app") or "wrong_app" in combined or "app_launch_window_mismatch" in combined):
            fg = _text(result.get("foregroundWindow") or result.get("wrong_app_title"), 80)
            expected = _text(result.get("expectedApp") or result.get("expected_app"), 80)
            diag = message or f"打开了错误的窗口/应用（实际：{fg or '未知'}，期望：{expected or '目标应用'}）"
            return self._suspect(
                status="wrong_app",
                reason=reason_text or "wrong_app",
                diagnosis=diag,
                hint=hint,
                action_name=name,
                args=args,
                result=result,
                user_text=user_text,
                context=context,
            )

        # --- unverified / blocked visual evidence -------------------------
        relevant = bool(ent.get("evidence_relevant")) if ent else (name in _VISUAL_EVIDENCE_TOOLS)
        if not relevant and not ent and name in _VISUAL_EVIDENCE_TOOLS:
            relevant = True
        expect_change = ent.get("expect_change", result.get("expect_change", True)) if ent else result.get("expect_change", True)
        verified = ent.get("verified", result.get("verified")) if ent else result.get("verified")
        suspect_reason = reason_text in _SUSPECT_REASONS or error_text in _SUSPECT_REASONS
        # Only click/drag/scroll are treated as "unverified" from a missing
        # screen change. press_key/type_text can legitimately not change the
        # screen (copy, shortcuts); hard failures still reflect above, and
        # semantic mistakes are caught by ActionCritic when enabled.
        visual_click_like = name in _VISUAL_EVIDENCE_TOOLS or suspect_reason
        if visual_click_like and relevant and expect_change is not False and (
            verified is False or suspect_reason or reason_text in {"duplicate_click_blocked"}
        ):
            blocked = reason_text == "duplicate_click_blocked" or error_text == "duplicate_click_blocked"
            status = "blocked" if blocked else "unverified"
            critic = result.get("critic") if isinstance(result.get("critic"), dict) else None
            diag = (
                "上一步动作被重复点击保护拦截，不能再次点同一位置。"
                if blocked
                else (
                    f"上一步动作没有观察到预期的画面变化（reason={reason_text or 'no_change'}）；"
                    "可能点偏了、点到无效区域、窗口失焦或界面还没加载好。"
                )
            )
            if critic is not None and not blocked:
                cv = _text(critic.get("verdict"), 20) or "uncertain"
                cd = _text(critic.get("diagnosis"), 200)
                cc = _text(critic.get("correction"), 200)
                diag = (
                    f"语义审查判定上一步可能做错（{cv}）：{cd or '画面变化可能不是用户想要的结果'}。"
                    + (f"纠正建议：{cc}" if cc else "")
                )
                if cc and not hint:
                    hint = "不要继续原计划；" + cc
            return self._suspect(
                status=status,
                reason=reason_text or error_text or "unverified_action",
                diagnosis=diag,
                hint=hint,
                action_name=name,
                args=args,
                result=result,
                user_text=user_text,
                context=context,
            )

        # --- success: possibly recover from a prior pending error ----------
        return self._ok_or_recover(name, args, result, ent, user_text, context)

    def _ok_or_recover(
        self,
        name: str,
        args: Any,
        result: dict[str, Any],
        entry: dict[str, Any],
        user_text: str,
        context: str,
        *,
        neutral: bool = False,
    ) -> MonitorDecision:
        was_pending = self._pending
        if not was_pending or neutral:
            self._last_status = "ok"
            self._record("ok", name, was_pending, False)
            return self._decision(
                status="ok",
                should_reflect=False,
                escalate=False,
                reason="ok",
                diagnosis="动作已正常返回。",
                action_name=name,
                args=args,
                result=result,
                user_text=user_text,
                context=context,
                hint="",
                attempt=self._attempt,
            )
        # Only a success with real visual evidence can clear a pending
        # self-correction. A blind press_key / plan tool must not silently
        # make us believe the error is resolved.
        relevant = bool(entry.get("evidence_relevant")) if entry else (name in _VISUAL_EVIDENCE_TOOLS)
        verified = entry.get("verified") if entry else result.get("verified")
        if relevant and verified is True:
            self._pending = False
            self._exhausted = False
            self._attempt = 0
            self._last_status = "recovered"
            self._last_diagnosis = "修正后的动作已被画面变化验证，恢复正常执行。"
            self._record("recovered", name, True, True)
            self.total_recoveries += 1
            return self._decision(
                status="recovered",
                should_reflect=False,
                escalate=False,
                reason="verified_after_reflection",
                diagnosis=self._last_diagnosis,
                action_name=name,
                args=args,
                result=result,
                user_text=user_text,
                context=context,
                hint="",
                attempt=0,
                resolved=True,
                message="修正后的动作已通过验证。",
            )
        # Pending but no verified evidence yet: keep the monitor pending
        # without spending another reflection on this neutral success.
        self._last_status = "pending"
        self._record("pending_no_evidence", name, True, False)
        return self._decision(
            status="pending",
            should_reflect=False,
            escalate=False,
            reason="pending_no_evidence",
            diagnosis="上一步异常仍未通过画面验证；继续观察下一步。",
            action_name=name,
            args=args,
            result=result,
            user_text=user_text,
            context=context,
            hint="",
            attempt=self._attempt,
        )

    # ------------------------------------------------------------ suspect path
    def _suspect(
        self,
        *,
        status: str,
        reason: str,
        diagnosis: str,
        hint: str,
        action_name: str,
        args: Any,
        result: dict[str, Any],
        user_text: str,
        context: str,
    ) -> MonitorDecision:
        if self._pending:
            self._attempt += 1
        else:
            self._attempt = 1
            self._pending = True
        self._reflections += 1
        self.total_reflections += 1
        self.total_failures += 1
        self._last_reason = reason
        self._last_hint = hint
        escalate = self._attempt > self.max_reflections
        if escalate:
            self._exhausted = True
            status = "exhausted"
            diagnosis = (
                f"{diagnosis}（已连续 {self._attempt} 次未通过自检，超过上限 {self.max_reflections}；"
                "停止原计划，向用户确认或如实结束。）"
            )
        self._last_status = status
        self._last_diagnosis = diagnosis
        self._record(status, action_name, True, False)
        return self._decision(
            status=status,
            should_reflect=True,
            escalate=escalate,
            reason=reason,
            diagnosis=diagnosis,
            action_name=action_name,
            args=args,
            result=result,
            user_text=user_text,
            context=context,
            hint=hint,
            attempt=self._attempt,
            message=diagnosis,
        )

    def _record(self, status: str, action_name: str, pending: bool, resolved: bool) -> None:
        self._history.append(
            {
                "status": status,
                "action": action_name,
                "pending": bool(pending),
                "resolved": bool(resolved),
                "attempt": int(self._attempt),
                "ts": time.time(),
            }
        )
        self._history = self._history[-50:]

    # ---------------------------------------------------------------- finish
    def finish_gate(self) -> tuple[bool, dict[str, Any] | None]:
        """Whether ``finish(success=true)`` may be accepted right now."""
        if not self._pending and not self._exhausted:
            return True, None
        diag = self._last_diagnosis or "最近的动作异常/可疑尚未通过重新验证。"
        info = {
            "error": "finish_rejected_unresolved_error",
            "message": f"自检监控：{diag} 尚不能判定任务成功。",
            "hint": (
                "请先重新观察画面并修正上一步；若修正后动作通过画面验证再 finish(success=true)。"
                "无法确认或重试耗尽时请调用 ask_user 或如实 finish(success=false)。"
            ),
            "attempt": int(self._attempt),
            "max_attempts": int(self.max_reflections),
        }
        return False, info

    def planner_guidance(self) -> str:
        """Short guidance appended to the forced-tool planner context."""
        if not self._pending and not self._exhausted:
            return ""
        lines = [
            "【自检监控纠错指导｜系统消息】",
            f"之前动作异常：{self._last_diagnosis or '未通过验证'}（类型：{self._last_status}；原因：{self._last_reason or 'anomaly'}）",
            f"已自检 {self._attempt} 次（上限 {self.max_reflections}）。",
        ]
        if self._last_user_text:
            lines.insert(1, f"用户目标：{self._last_user_text}")
        if self._exhausted:
            lines.append("纠正预算已用尽：不要再执行旧动作；请选择 ask_user 或 finish(success=false)。")
        else:
            lines.append(
                "不要原样重复刚才失败/可疑的同一个动作、目标或坐标；重新观察截图，选择真正能纠正的错误处理动作"
                "（换目标/先关闭错误窗口/换键盘方式/修正参数等）。无法确认就 ask_user。"
            )
        return "\n".join(lines)


__all__ = [
    "DEFAULT_MAX_REFLECTIONS",
    "ENV_MAX_REFLECTIONS",
    "MonitorDecision",
    "ActionMonitor",
]

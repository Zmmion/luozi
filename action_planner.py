"""Forced-tool fallback planner (v2.3).

The realtime omni model occasionally answers with text promises
("好的，开始，我这就去…") and emits no function call at all.  Nudging it
with more text is unreliable.  This module calls the non-realtime
``qwen3.8-omni-flash`` Chat Completions endpoint with the realtime tool
schemas and ``tool_choice="required"`` (with thinking disabled, which is
required by the API for forced tool choice).  The result is an actual tool
call that the engine executes directly, so "只说不做" becomes impossible on
that turn.

Only used as a fallback when the realtime response contains zero tool calls
and looks like an action promise / bare acknowledgement.  Set
``LUOZI_FALLBACK_PLANNER=0`` to disable.
"""

from __future__ import annotations

import base64
import json
import os
import time
from typing import Any

import requests

DEFAULT_MODEL = "qwen3.8-omni-flash"
DEFAULT_BASE = "https://maas.qianwenaiapi.com/compatible-mode/v1"

PLANNER_SYSTEM_PROMPT = """你是落子 Luozi 的强制执行规划器。你必须在本次回复中调用一个工具，不允许只输出文字。
根据“用户最新话语”、最近对话、最近动作结果和当前截图，选择下一步最有用的一个工具并填好参数。

规则：
1. 用户要求打开应用、点击图标/按钮/条目、输入、按键、滚动等：直接调用对应动作工具。
2. 用户给出位置纠正/澄清（例如“它在桌面第一行第五个”“不是那个，是绿色的”）：结合最近失败动作与截图，调用 visual_click 执行正确位置/目标。已知应用（微信/DeepSeek/WPS等）也会由引擎的系统启动器保证正确应用。
3. 用户只是催促/确认（“做呀/开始/继续/好的”）且上一步还没有真正执行：现在立即执行该动作。
4. 如果动作已经完成且画面/动作回执支持：调用 finish(summary=简短中文结果)。
5. 如果目标不可见、描述有歧义、需要用户选择或确实无法执行：调用 ask_user(question=...)。不要猜一个明显不存在的位置反复点。
6. 如果最近一次点击已验证打开的是错误应用，而用户已指出正确位置：不要重复旧位置，按用户新的位置描述执行。
7. 只有你确信的控件才给 approx_point；不确定时留空由快眼定位。不要编造坐标。
8. 只调用一个工具；工具调用的参数必须是合法 JSON。
9. 绝不要点击落子 Luozi 自己的悬浮窗/右上角深色错误弹窗/红色“停止/关闭”按钮/任何助手面板——它们不是用户任务目标，只是助手自己的界面。忽略它们，寻找目标应用/网页/桌面上的真实控件。
10. 用户说“打开某应用/Deep Sleep/DeepSeek”等：选择真正打开该应用的动作（visual_click 应用图标或窗口标题，或 finish 当且仅当画面/上下文已确认目标应用在前台）；不要把助手弹窗的关闭按钮当成任务目标。"""


def _post_json(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float) -> dict[str, Any]:
    resp = requests.post(url, headers=headers, json=payload, timeout=timeout)
    if resp.status_code >= 400:
        raise RuntimeError(f"fallback planner HTTP {resp.status_code}: {resp.text[:300]}")
    return resp.json()


def build_messages(
    user_text: str,
    context_text: str,
    jpeg_bytes: bytes | None,
) -> list[dict[str, Any]]:
    """Build Chat Completions messages (OpenAI-compatible) for the planner."""
    text = (
        "最近对话与动作：\n"
        + (context_text.strip() or "（无）")
        + "\n\n当前最新用户话语："
        + (user_text.strip() or "（空）")
        + "\n\n请立即调用一个工具执行；不要只回复文字。"
    )
    content: list[dict[str, Any]] = [{"type": "text", "text": text}]
    if jpeg_bytes:
        b64 = base64.b64encode(jpeg_bytes).decode("ascii")
        content.append({"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}})
    return [
        {"role": "system", "content": PLANNER_SYSTEM_PROMPT},
        {"role": "user", "content": content},
    ]


def normalize_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert Qwen-Realtime flat tool schemas to Chat Completions schemas.

    ``vision_prompt.TOOLS`` / the Realtime session use the flat form
    ``{"type":"function","name":...,"description":...,"parameters":...}``.
    Chat Completions (qwen3.8-omni-flash) requires
    ``{"type":"function","function":{"name":...,"description":...,"parameters":...}}``
    and rejects flat tools with HTTP 400:
    ``'function' is a required property, expected an object - 'tools.0'``.
    Already-nested tools are passed through unchanged.
    """
    out: list[dict[str, Any]] = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        fn = t.get("function")
        if isinstance(fn, dict) and str(fn.get("name") or "").strip():
            out.append(t)
            continue
        name = str(t.get("name") or "").strip()
        if str(t.get("type") or "") != "function" or not name:
            continue
        function: dict[str, Any] = {"name": name, "description": str(t.get("description") or "")}
        params = t.get("parameters")
        function["parameters"] = params if isinstance(params, dict) else {"type": "object", "properties": {}}
        out.append({"type": "function", "function": function})
    return out


def plan_action(
    user_text: str,
    context_text: str,
    jpeg_bytes: bytes | None,
    tools: list[dict[str, Any]],
    api_key: str,
    *,
    model: str | None = None,
    base_url: str | None = None,
    timeout: float = 30.0,
    transport: Any = None,
) -> dict[str, Any] | None:
    """Return {"name","args","latency_ms","model"} or None if no tool call."""
    if not api_key or not tools:
        return None
    chat_tools = normalize_tools(tools)
    if not chat_tools:
        return None
    model = (model or os.environ.get("LUOZI_FALLBACK_PLANNER_MODEL") or DEFAULT_MODEL).strip()
    base = (
        base_url
        or os.environ.get("LUOZI_FALLBACK_PLANNER_BASE")
        or os.environ.get("LUOZI_GROUNDER_API_BASE")
        or DEFAULT_BASE
    ).rstrip("/")
    url = base + "/chat/completions"
    payload: dict[str, Any] = {
        "model": model,
        "messages": build_messages(user_text, context_text, jpeg_bytes),
        "tools": chat_tools,
        "tool_choice": "required",
        # Thinking mode rejects tool_choice=required; disabling it also
        # keeps this fallback fast (measured ~0.9s text / ~1.8s with image).
        "enable_thinking": False,
        "temperature": 0.1,
        "max_tokens": 512,
    }
    started = time.monotonic()
    post = transport or _post_json
    try:
        data = post(url, {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}, payload, timeout)
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"fallback planner request failed: {type(exc).__name__}: {exc}") from exc
    choices = data.get("choices") if isinstance(data, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices else {}
    msg = choice.get("message") if isinstance(choice, dict) else {}
    calls = msg.get("tool_calls") if isinstance(msg, dict) else None
    if not isinstance(calls, list) or not calls:
        return None
    call = calls[0] if isinstance(calls[0], dict) else {}
    fn = call.get("function") if isinstance(call.get("function"), dict) else {}
    name = str(fn.get("name") or "").strip()
    if not name:
        return None
    raw_args = fn.get("arguments")
    if isinstance(raw_args, dict):
        args = raw_args
    else:
        try:
            args = json.loads(str(raw_args or "{}"))
        except Exception:
            args = {}
    if not isinstance(args, dict):
        args = {}
    return {
        "name": name,
        "args": args,
        "latency_ms": int((time.monotonic() - started) * 1000),
        "model": model,
    }

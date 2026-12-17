# 强制工具回退规划器（v2.3.0-dev）——为什么“只说不做”以及如何真正执行

> **v2.3.1 修复**：上线后实际触发回退报 HTTP400 `'function' is a required property, expected an object - 'tools.0'`——`vision_prompt.TOOLS` 是 Realtime 扁平 schema，Chat Completions 需要嵌套 `function`。已新增 `normalize_tools()` 转换，并用真实扁平 TOOLS+当前截图重测 2.28s 成功。另：拒绝回退规划器误选 Luozi 自身悬浮窗红色停止/关闭按钮（prompt+上下文+引擎）；收紧 `_expected_launch_app`，不再把无 app 名的弹窗控制劫持成启动 DeepSeek。详见 CHANGELOG v2.3.1。

## 1. 用户反馈

> “不需要催办了，我感觉你那催办没啥用。你就把为什么不落实那个修复就行。”

## 2. 根因

1. **实时模型偶尔只发文字、不发 function call**：Qwen3.8-Omni-Flash-Realtime 在部分轮次输出“好的，开始。我现在就去…”/“我这就去点那个图标打开它。”，本轮 0 工具调用，界面当然不动。同会话其它轮次工具正常，说明工具通道没有断。
2. **Realtime API 不支持强制工具调用**：Qwen 文档明确 *Qwen-Omni-Realtime series does not support the `tool_choice` and `parallel_tool_calls` parameters*。所以无法在实时 session 里设 `tool_choice:"required"` 逼它必须调用工具。
3. **旧催办只是“再问同一模型一次”**：v2.2.3–v2.2.5 向同一个实时模型追加“立即操作”的提醒，希望它这次愿意调用工具；它仍可能再次只回复“好的/我这就…”。所以催办不可靠/没用。
4. 真正修复必须：**当实时模型不调用工具时，由另一个能强制工具输出的通道直接生成并执行动作**。

## 3. 修复架构

### 3.1 离线强制工具规划器 `action_planner.py`

- 调用 `qwen3.8-omni-flash` 的 **Chat Completions** 端点（`/chat/completions`，与 grounder 同一兼容 API/base/key）：
  - `tool_choice: "required"`（必须返回至少一个工具调用）；
  - `enable_thinking: false`（API 要求：thinking mode 不支持 required；也降低延迟）；
  - `temperature: 0.1`, `max_tokens: 512`；
  - `tools`: 复用 `vision_prompt.TOOLS`，但经 `normalize_tools()` 由 Realtime 扁平 schema 转为 Chat Completions 嵌套 `function` schema（v2.3.1 修复 HTTP400）；
  - 输入：当前屏幕 JPEG（≤1024px，≤~190KB）、当前最新用户话语、最近14条对话、最近8条动作及结果、当前前台窗口/最近错误；
  - 输出：`{"name","args","latency_ms","model"}`；解析失败/无 tool_call 返回 None。
- 实测（真实 API）：
  - 文本“deep six 在桌面第一行第五个。”→ **0.94s** 返回 `visual_click(target="桌面第一行第五个 Deep Six 图标")`；
  - 带截图 + 失败上下文 → **1.81s** 返回 `visual_click(target="Windows 桌面第一行第五个 DeepSeek 图标")`；
  - 约 3.1k input tokens/次（含图）。

### 3.2 引擎回退触发与执行（`engine._maybe_fallback_action_planner`）

在实时 `response.done` 且本回复 **0 工具调用**（`_response_tool_calls==0`）时，满足以下任一即触发：

- 助手文本是行动承诺/完成声称（`_looks_like_action_promise`：如“我这就去点…/已经打开了…”）；
- 用户是行动指令且助手只回纯确认（`_looks_like_bare_ack`：“好的/收到/行/可以/OK”）；
- 用户是行动请求，助手给了非问句、非拒绝的文本但没调用工具（如“好的，我来做。”）。

**不触发**：
- 纯聊天/问候/感谢（“你好/谢谢/好的”闲聊）；
- 助手在提问（结尾问号）或明确拒绝/不确定/建议（“要不要/需要你/无法/找不到/失败/不确定”）；
- 用户明确说“先不要动手/只告诉我/只说明/别点/只计划/讲解”；
- 本回复已有实时工具调用（`>0`）；
- 每用户轮已达 `LUOZI_FALLBACK_PLANNER_MAX=4` 步。

触发后流程：

1. 截图 + 最近上下文 → 离线强制规划器 → 拿到真实 `(name,args)`；
2. 引擎通过既有 `_apply_tool(name,args)` **直接执行**该工具：所有安全验证、重复点击保护、应用窗口验证、视觉定位、动作日志/广播、`finish` 证据闸门全部照常走；
3. 执行后把“系统已执行强制动作：name(args)→结果 JSON”作为**系统结果**发给实时模型（不是把它当新用户指令），让它继续下一步或立即 `finish`；
4. 若实时模型继续只发言，下一轮再回退，直到完成/上限；
5. `finish` 成功或 `ask_user` → 直接结束本轮，不再让实时模型复述；
6. 失败/异常 → `last_error` + `fallbackPlanner.failed`，error广播；不会静默假装做了。

### 3.3 删除旧催办

- 移除了 `_maybe_nudge_text_only_action` 与 `_maybe_report_nudge_exhausted`，不再向同一个实时模型重复“立即操作”的文字请求。
- 旧 `TEXT_ONLY_NUDGE.md` 仅作历史（v2.2.x）保留；v2.3 以本文为准。

### 3.4 配置 / 诊断

| env | 默认 | 说明 |
|---|---|---|
| `LUOZI_FALLBACK_PLANNER` | `1` | 启用强制工具回退规划器；`0` 关闭 |
| `LUOZI_FALLBACK_PLANNER_MAX` | `4` | 每用户轮最多回退执行步数 |
| `LUOZI_FALLBACK_PLANNER_MODEL` | `qwen3.8-omni-flash` | 强制规划器模型 |
| `LUOZI_FALLBACK_PLANNER_BASE` | grounder兼容API | Chat Completions base URL |

`/api/status` 新增 `fallbackPlanner: {used, ok, failed, last:{name,args,planner_ms,model,step}}`。

## 4. 验证

### 4.1 自动化

- `tests/test_action_planner.py`（7 tests）：强制工具 payload（`tool_choice=required`、`enable_thinking=false`、image data URL、上下文消息）、tool_call解析、无tool_call返回None、缺key/tools跳过、超时包装、env覆盖。
- `tests/test_engine_vision_integration.py`（28 tests）：
  - 承诺文本零工具 → 触发回退 → 实际执行 `press_key win` → 通知实时模型“系统已执行强制动作”；
  - 位置提示“deep six 在桌面第一行第五个”+承诺 → 回退执行；
  - 聊天/问句/“先不要动手只告诉我” → 不触发；
  - 已有工具调用 / 达到4步 → 不触发；
  - 行动指令+仅“好的。” → 回退执行。
- 全仓 **641 tests OK（2 skipped）**。

### 4.2 真机/接口

- 真实 API 强制规划器带图 1.81s 返回 `visual_click` 目标“Windows 桌面第一行第五个 DeepSeek 图标”；文本 0.94s。
- 真机多轮“打开DeepSeek → 你点错了 → deep six 在桌面第一行第五个”：
  - 实时模型自行完成 Win 搜索/重新打开/点击；`fallbackPlanner.used=0`（未触发回退）；前台 DeepSeek Harness；
  - 说明工具通道正常时回退不会乱介入；本轮未在真机复现纯文字失败，回退执行路径由单测 + 真实规划器接口验证。

## 5. 限制

- 这是“实时模型不调用工具”的确定性补偿，不是让实时模型本身更聪明；规划器也可能选错目标，仍受快眼/应用窗口验证/重复保护/证据闸门约束。
- 额外约3.1k input tokens/次，仅零工具时使用。
- 长会话上下文膨胀（5万–14万 tokens）未压缩；回退只带最近窗口上下文，可能丢失更早细节。
- 如果实时模型正常调用工具但执行错（点错），仍靠既有 fastpath关闭 / grounder / app guard / 用户纠正保护；那是另一个问题。

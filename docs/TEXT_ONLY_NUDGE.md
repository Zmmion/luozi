# 只说不做问题与自动催办（v2.2.4-dev）

> **v2.3.0 起已被取代**：用户反馈“催办没啥用”。现改为离线强制工具回退规划器（`tool_choice=required` + 截图/上下文，直接执行返回的工具），旧催办执行路径已删除。请以 [FORCED_FALLBACK_PLANNER.md](FORCED_FALLBACK_PLANNER.md) 为准；本文仅保留 v2.2.x 历史。

> **v2.2.5 补强**：行动指令后助手只回“好的/收到/行/可以/OK/知道了。”等纯确认短句且零工具调用也会催办；对“你好+好的”闲聊不触发。新增 `test_bare_ack_after_action_command_is_nudged`；全仓 **635 tests**。

> **v2.2.4 更新**：用户反馈“还是时动时不动”。会话显示两种残留问题：① 高置信 fastpath 仍会点错（DeepSeek→Youdao）→ 已默认关闭 fastpath；② 用户说“deep six 在桌面第一行第五个。”后助手承诺“我这就去点…”却零工具调用——旧催办要求用户最后一句是行动请求，**位置提示/纠正没有触发**。现已改为：只要助手文本是严格承诺/完成声称且本轮零工具调用就催办（不再要求用户话语形态），每轮上限 2→3；承诺检测收紧，避免“你好，我能帮你…”误触发。新增 `test_location_hint_with_text_promise_is_nudged`。全仓 **634 tests**。

## 1. 用户反馈

> “他现在只回答我的说话的内容，并且回答好的开始，我现在就去干什么干什么。但是不操作界面。”

会话记录（`/ws get_snapshot`）中的最后几轮：

| 角色 | 内容 |
|---|---|
| 用户 | 帮我下载Git仓库。 |
| 助手 | 好，我打开浏览器去 GitHub 仓库页面。 |
| 用户 | 做呀。 |
| 助手 | 我这就打开浏览器去下载 GitHub 仓库。 |
| 用户 | 开始。 |
| 助手 | 好，开始。我打开浏览器去 GitHub 仓库页面。 |

对应 `actions` 无新增：**模型只发了文本，没有发 function call**，所以鼠标键盘完全没动。
同会话更早的工具调用正常（微信、系统启动器等），所以不是工具通道断开。

## 2. 根因

1. Qwen3.8-Omni-Flash-Realtime 在部分轮次会输出“承诺型文本”而不调用工具（长会话、复杂/不明确任务、用户催促时更容易）。
2. 引擎此前把纯文本 `response.done` 当成正常结束，仅切回 `listening`，不会纠正。
3. 该会话累计 `input≈14万 tokens`，长上下文也可能降低工具调用倾向；当前没有自动上下文压缩/重置。

## 3. 修复（v2.2.3）

### 3.1 每轮工具计数

- `speech_started`（新语音）与 `send_user_text`（新文字）重置：
  - `_turn_tool_calls=0`
  - `_text_nudges=0`
  - `_turn_started_at=now`
- `function_call_arguments.done` → `_turn_tool_calls += 1`。

### 3.2 纯文本承诺检测 + 催办

`response.done` 且没有 pending tool calls、`_turn_tool_calls==0` 时调用 `_maybe_nudge_text_only_action()`：

触发条件（v2.2.4 全部满足）：
1. `finish_summary is None`、running、qwen 可用
2. `_text_nudges < LUOZI_TEXT_ONLY_NUDGE_MAX`（默认2）
3. 助手文本是**严格承诺/完成声称**：
   - 承诺：开头/句首“好的，开始/好，我…”，或含“我这就/我现在/我重新/我直接/我来/我去/让我/正在”等 + 动作动词；
   - 完成声称：`已经/已 + 打开/点击/进入/关闭/下载/保存/发送/输入/完成/切换/返回/安装/运行`，或 `打开/点击/进入/关闭…了`；
   - 排除问句、拒绝/不确定/建议（“要不要/是否/需要你/无法/找不到/失败/不确定/建议你…”）与介绍性回答（“你好，我能帮你操作电脑”）。
4. **不再要求**用户最后一句必须是行动请求/催促：位置提示、纠正（“deep six 在桌面第一行第五个”）也可触发；纯聊天只会因助手无承诺而不触发。

催办消息（通过 `qwen.send_text` 发出，自动 `response.create`；不写入用户 transcript/悬浮窗）：

> 【系统提醒：不要只说明，立即操作】你刚才只回复了文字，没有调用任何工具，所以桌面/界面没有任何实际变化，用户的请求尚未执行。请立刻调用合适的工具执行用户刚才的要求；如果确实无法执行或需要用户澄清，请调用 ask_user 或如实说明原因。不要只重复“好的/我这就/开始”之类的话。

### 3.3 上限与错误反馈

- 每 turn 最多催办 `LUOZI_TEXT_ONLY_NUDGE_MAX`（v2.2.4 默认3）次。
- 次数用尽后仍为零工具调用的承诺 → 设置 `last_error` 并通过 WS 广播 error：
  > 模型只回复了说明，没有调用任何工具执行操作；请重试、换一种说法，或确认目标是否可见。
- 新用户输入重新计数。
- `LUOZI_TEXT_ONLY_NUDGE_MAX=0` 可完全关闭。

### 3.4 不误触发

- 纯聊天（你好/谢谢/你能做什么）、助手提问、建议、无法执行说明 → 不催办。
- 只要本 turn 已有任何工具调用（即使失败）→ 不催办，正常由工具回执驱动。
- 用户在 `finish` 后的下一句是新 turn，计数器重置。
- `test_text_only_chat_or_question_is_not_nudged` 专门覆盖“你好/谢谢/问句”；
  其中“你好 + 我能帮你操作电脑”曾被短催促正则误判，已改为完整匹配修复。

## 4. 验证

`tests/test_engine_vision_integration.py` 23→27：

- `test_text_only_action_promise_is_nudged_to_call_tools`：用户“帮我下载Git仓库。”+ 助手“好的，开始。我现在就去打开浏览器去 GitHub 仓库页面。”+ 零工具 → 发出1条含“立即操作/不要只重复”的催办，`_text_nudges=1`。
- `test_short_urge_after_promise_is_nudged`：“做呀。”+ 承诺 → 催办。
- `test_text_only_chat_or_question_is_not_nudged`：“谢谢/不客气”“帮我打开微信 + 你想打开哪一个？” “你好 + 我能帮你操作电脑。” → 0催办。
- `test_text_only_promise_not_nudged_when_tool_was_called_or_nudges_exhausted`：已有工调用不催办；`_text_nudges=2` 不再催办。
- `test_location_hint_with_text_promise_is_nudged`：用户“deep six 在桌面第一行第五个。”+ 助手“明白了…我这就去点那个图标打开它。”零工具 → 催办。
- 全仓 **634 tests OK（2 skipped）**。

## 5. 限制

- 是启发式纠错，不是让模型变聪明；如果模型连续两次催办仍只回复文字，会报错提示用户重试/换说法。
- 不能修复长上下文导致的退化；建议后续：
  1. 新任务时重置/压缩 Qwen 会话（当前长会话 input≈14万 tokens）；
  2. 卡住时升级更强模型/思考模式；
  3. telemetry 记录“文本承诺但零工具调用”的发生率。
- 本轮是单元/集成验证；尚未在用户长会话中实测催办效果。若实际仍出现，请查看 `/api/status` 的 `lastError` 是否出现“模型只回复了说明…”。
- v2.2.4 起 fastpath 默认关闭（高置信误点），恢复为快眼定位；DeepSeek/微信等已知应用走系统启动器。

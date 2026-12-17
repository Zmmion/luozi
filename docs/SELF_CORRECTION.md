# v0.6.1：实时自检监控与自我纠错

> 版本：**0.6.1-snapshot**（正式版目标 1.0）  
> 日期：2026-12-17

## 1. 要解决的问题

0.6 之前的执行链路是：实时模型发出工具调用 → 引擎执行 → 把结果回给模型 → 模型决定下一步。

这有三个漏洞：

1. **失败/未验证可能被忽略**：点击无变化、重复点击被拦截、打开错误应用后，模型仍可能按原计划继续执行到底；
2. **“画面变了”不等于“做对了”**：点错按钮/进错页面/输入到错误位置，屏幕可能真的变了，原有 `verified=true` 无法判断语义；
3. **`finish` 门控太晚**：等模型想结束时才拒绝，它已经在错误路径上多走了很多步。

v0.6.1 在每次动作之后插入一个**自检层**：先识别异常，再要求模型停下来思考、复盘、纠正，并给纠错次数设上限。

## 2. 两层监控

### 2.1 确定性监控：`action_monitor.py`

纯逻辑、零网络/零额外 token。`ActionMonitor.observe(name, args, result, entry, user_text, context)` 识别：

- 动作 `ok=false`（执行失败/异常）；
- 视觉动作（`visual_click` / `drag` / `scroll`）`expect_change=true` 但 `verified=false`（没观察到预期变化）；
- `duplicate_click_blocked`（重复点击保护拦截）→ `blocked`；
- `wrong_app` / `app_launch_window_mismatch`（打开了错误应用）；
- `finish` 被拒（`finish_rejected_*`）→ `finish_rejected`；
- 成功动作但尚未观察到验证证据：若此前存在 pending，不轻易算恢复；
- `press_key` / `type_text` 的“没有 verified 字段”**不**被误判为未验证（它们可能合法地不改变屏幕；语义错误由 ActionCritic 负责）。

状态机：

- 第一次异常：`attempt=1`、`pending=true`、生成自检提示（`should_reflect=true`）；
- 再次异常：`attempt` 递增；`attempt > max_reflections`（默认 2，`LUOZI_RECOVERY_MAX` 可改）→ `exhausted=true`、`escalate=true`；
- pending 期间出现**有真实视觉验证**的成功动作：`recovered`、`resolved=true`、清 pending/attempt、`total_recoveries+1`；
- `ask_user` 成功：`paused`，保留 pending/exhausted，等新用户回合；
- `finish` 被接受（含 `success=false`）：清 pending/exhausted/attempt；
- 新用户文字/语音回合：`reset_turn()` 重置本轮状态（保留累计统计）。

### 2.2 语义审查：`action_critic.py`

默认开启（`LUOZI_ACTION_CRITIC=0` 关闭）。对**有画面变化证据的成功动作**（`visual_click` / `drag` / `scroll` / `type_text` / `press_key` 且 `entry.verified=true`）：

1. 取动作前/后截图（前：`last_frame_b64` 快照；后：动作后新帧）；
2. 调用 `qwen3.8-omni-flash`（Chat Completions，`temperature=0.1`、`max_tokens=500`、`enable_thinking=false`）做 20s 超时内的 JSON 审查；
3. 输入：用户目标、最近上下文、动作名/参数/结果、前后截图；
4. 要求严格判断：“上一步是否推进了用户目标？是否点错按钮/进错页面/选错对象/输入错位置？即使画面变化/verified=true 也要判断语义正确性；信息不足判 uncertain；只输出 JSON”；
5. 输出 `{verdict: ok|wrong|uncertain, confidence, diagnosis, correction}`；
6. `wrong` / `uncertain` → 合成 `verified=false` / `reason=critic_<verdict>`，进入 ActionMonitor 自检；`ok`/`skipped`/`error` → fail-open 继续。

**失败安全**：无 key/禁用 → `skipped`；网络错误/超时/非 2xx/坏 JSON/空图 → `error`/`skipped`，`reviewed=false`，`is_suspect=false`，绝不抛异常、不阻断任务、不将 key 写入日志或结果；错误文本脱敏截断。

真实 smoke（2026-12-17，本机，单次）：

- 目标“打开记事本并输入 hello”，动作 `visual_click target=桌面上的记事本图标`，结果 `ok=true, verified=true`；
- 实际截图仍在助手/浏览器界面；
- `ActionCritic` 返回 `verdict=wrong, confidence=0.95`，诊断“并没有打开记事本程序”，建议按 Win+R 输入 `notepad` 或从开始菜单搜索；
- 引擎接入后该动作触发 monitor `unverified`（attempt=1），生成并发送「自检监控提示」，不发送普通 `request_response`（约 3.9s，含审查）。

## 3. 引擎如何纠错

### 3.1 实时工具调用路径（`_handle_tool_calls`）

对每个工具调用：

1. 在动作前记录 `last_frame_b64`；
2. 执行 `_apply_tool`；
3. `_observe_action_result(...)`：必要时调用 ActionCritic → ActionMonitor 判定；
4. 若 `should_reflect`：
   - 把诊断转成实时对话记录「【自我纠错】…」；
   - 广播 `reflection` 事件（`active=true`、状态/attempt/max/critic 摘要）和 `self_check` action；
   - 把工具结果照常回给模型；但**不再调用 `request_response()`**，而是调用 `qwen.send_text(自检监控提示)`，让模型先面对错误与纠正要求；
5. 否则正常 `request_response()` 继续。

自检提示包含：

- 「系统消息，不是用户新指令」；
- 用户目标、上一步动作/参数、结果（ok/verified/error/reason/wrong_app/critic）；
- 监控诊断、当前第几次自检/上限；
- 硬性要求：不要原样重复失败/可疑动作、目标或坐标；先复核最新截图；换策略纠正；每步验证；无法确认/预算耗尽 → `ask_user` 或 `finish(success=false)`；只有目标状态确已达成才可 `finish(success=true)`；绝不能宣称未达成的成功。

### 3.2 强制回退规划器路径（`_maybe_fallback_action_planner`）

- 同样在动作后观察；若异常，在发给实时模型的强制动作结果 note 后追加自检提示；
- `_run_fallback_planner_sync` 把 `ActionMonitor.planner_guidance()` 追加到 planner 上下文（含用户目标、异常诊断、已自检次数、不要重复旧动作等），使规划器拿到纠错指导。

### 3.3 纠错预算与停止

- `LUOZI_RECOVERY_MAX`（默认 2）：第 1、2 次异常仍给纠正机会；第 3 次异常 `attempt=3 > 2` → `exhausted`。
- 一旦 exhausted：
  - `finish(success=true)` 被 `finish_gate()` 拒绝（`finish_rejected_unresolved_error`）；
  - 除 `finish` / `ask_user` / `propose_plan` / `predict_next` 外，`_apply_tool` 直接返回 `recovery_exhausted`，不再执行；
  - 自检提示要求停下来向用户确认或如实失败；`ask_user` 可调用；`finish(success=false)` 可结束并清状态；
  - 新用户回合 `reset_turn()` 重新给机会。
- 未 exhausted 时也不允许成功 `finish` 绕过 pending：`finish_gate()` 返回 `(False, {error:"finish_rejected_unresolved_error", message, hint, attempt, max_attempts})`。

注：`finish_gate()` 位于原有 finish 证据门控之后；既有 `finish_rejected_no_evidence`/`finish_rejected_unverified`/`finish_rejected_wrong_app` 仍按原顺序工作。

## 4. 配置与可观测性

| 配置 | 默认 | 说明 |
|---|---|---|
| `LUOZI_ACTION_CRITIC` | 启用 | `0/off/false/no` 关闭语义审查，仅保留确定性监控（零额外网络/延迟） |
| `LUOZI_ACTION_CRITIC_MODEL` | `qwen3.8-omni-flash` | 语义审查模型 |
| `LUOZI_ACTION_CRITIC_BASE` | `https://maas.qianwenaiapi.com/compatible-mode/v1` | Chat Completions base |
| `LUOZI_RECOVERY_MAX` | `2` | 每轮最大纠正提示次数（`0`=首次异常即 exhausted） |

可观测事件：

- 实时对话中新增 assistant 记录「【自我纠错】…」/「【自我纠错】修正后的动作已通过验证…」；
- WebSocket 广播 `reflection`（`active: true/false`, `decision: MonitorDecision.to_event()`, `critic` 摘要）；
- 实时事件区显示 `self_check` action（由现有 `action` 渲染，无需改 UI）。

## 5. 已知边界与风险

1. **语义审查是模型判断，不是真理**：可能误判正常操作为 wrong/uncertain（导致多一次反思），也可能漏判；`uncertain` 也会触发；默认最多 2 次纠正后停止。
2. **延迟/成本**：每个有视觉验证证据的动作增加约 1–4s 与少量 token（真实单次约 3.7s）；不需要时设 `LUOZI_ACTION_CRITIC=0`。
3. **图片隐私**：开启语义审查时，动作前/后截图会发送到 Qwen API（与现有快眼/规划器同一在线通道）；不应在不可信环境处理敏感内容。
4. **确定性监控不判断语义**：verified=true 的误操作靠 ActionCritic；若 critic 关闭/报错/漏判，仍可能继续；`finish` 门控只兜底证据/未验证/错应用/pending。
5. **未接入动作工具的结构化系统工具**（读剪贴板/读窗口/切窗口等）不在本轮监控范围。
6. 自检提示依赖模型遵守；如果实时模型仍无视提示继续动作，预算耗尽后引擎会阻止工具并拒绝成功 finish；但不能绝对保证模型文字上不声称成功（最终 finish 闸门会拒绝）。
7. **测试范围**：ActionCritic 真实调用通过；完整真实语音链路的自动纠错未做系统性 E2E 评测（需要真实桌面任务集/人工评审）。

## 6. 测试

- `tests/test_action_monitor.py`（63）：状态机、分类、prompt、预算、恢复、finish gate、reset、异常输入、fail-open。
- `tests/test_action_critic.py`（65）：fake transport 下的 payload/解析/错误/脱敏/注入方式，全离线。
- `tests/test_self_correction_integration.py`（12）：失败动作注入反思、验证后恢复、错应用、finish 拒绝、exhausted 门控、诚实 finish、语义 critic wrong/ok/skipped/error、fallback 提示与 planner guidance、新回合 reset。
- 全仓 **994 tests OK（3 skipped）**。

## 7. 下一步

- 用真实桌面任务集（点错、弹窗、加载慢、误输入、错应用等）评测纠错成功率/误报率/延迟，调阈值（`max_reflections`、`uncertain` 处理、critic 触发范围）；
- 将自检监控扩展到结构化系统工具/长文本写入（例如粘贴后窗口内容校验）；
- 在状态面板/Overlay 显示更醒目的「自我纠错中…」进度与用户可点「我来接管/继续」；
- 进一步降低语义审查延迟（并发/快照复用/关键动作分级）。

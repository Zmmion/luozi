# 落子 Luozi v2.0 — 语音交互：意图解析与打断 / 纠错状态机（VOICE_INTERACTION）

> 模块：`luozi/voice_intents.py`　测试：`luozi/tests/test_voice_intents.py`（`unittest`，168 个测试方法、600 个 subTest 用例全绿）
> 定位：v2.0 “常驻监听、随时打断 / 纠正 / 撤销 / 改口、**不做语音播报**”体验的**纯文本决策层**。
> 状态：已实现并通过单测；截至本文完成时**未改 `engine.py` / `qwen_client.py`**，也未接入真实音频。接入建议见 §10。

---

## 1. 目标与非目标

### 1.1 目标

- **像 Skydive 一样持续听、随时插话**：用户可以在规划中、执行中、暂停中、等确认时打断。
- **结构化意图**：把中文 ASR 转写解析成 `stop / pause / resume / retry / correct / confirm / undo / new_task / continue`（另有内部 `ignore` 表示语气词/未说完碎片）。
- **轻量状态机**：维护当前任务、交互状态 `idle / listening / planning / acting / paused / waiting_confirmation / finished / stopped / error`、待确认、上一动作、撤销栈和纠正上下文。
- **可注入 hooks**：动作取消、暂停、继续、重试、纠正（含坐标增量）、确认、拒绝、撤销、改口、补充指令。
- **处理真实的 ASR/VAD 形态**：一句话被切成多片、连续短应答（“嗯”“对”“就是这个”）、ASR 累计快照、重复 final、停顿。
- **无语音播报**：只产出 `VoiceDecision.message`（给悬浮窗 / txt 日志）与可选 `cue`（给 UI 的轻提示音种类）；本模块不合成、不播放任何音频，不做 TTS。

### 1.2 非目标（本模块不做）

- 不采集麦克风、不做 VAD/ASR、不做流式音频传输（交给 v2.0 音频/Realtime 层，或直接复用 `engine.py` 的转写事件）。
- 不执行真实鼠标键盘（交给 `executor.py` / `vision_policy.PureVisionAgent`）。
- 不直接改悬浮窗（交给 `overlay.py` 或 `engine.broadcast`）；本模块只提供可 JSON 序列化的 `VoiceDecision.to_dict()`。
- 不实现“语音回答”与 TTS；所有反馈都是文本/状态。
- 不是通用 NLU：规则解析有明确取舍与局限（见 §6、§14）。

### 1.3 设计原则

1. **安全类指令优先**：`stop` / `pause` 永远先于 `confirm` 等；有待确认时“停 / 算了 / 取消”直接停，“不对”是拒绝而不是确认。
2. **保守判定，宁可不猜**：只有整句符合模式才判为控制意图；带对象/任务语义的句子（“取消勾选”“撤回消息”“不要保存”）默认当普通任务内容。
3. **否定约束 ≠ 取消**：`不要保存` 是任务约束（`continue`，`negated=True`）；`不要了` / `算了` / `不做了` 才是 `stop`。
4. **先拼碎片再判断**：VAD 切片可能把 `不要`+`停`、`不是`+`那个`、`往右`+`一点` 分开；控制器先按时间窗拼接，再解析。`stop` / `pause` 例外：立即生效。
5. **无 TTS、少打扰**：状态变化用悬浮窗文字 + 动作日志；`cue` 可选（默认由 UI 决定是否播放柔和提示音，建议默认关闭或很轻）。

---

## 2. 文件与快速开始

| 文件 | 职责 |
|---|---|
| `luozi/voice_intents.py` | 纯函数解析 `parse_intent` + `VoiceInteractionState` 控制器 + 数据类 / hooks。仅用标准库，无第三方依赖。 |
| `luozi/tests/test_voice_intents.py` | `unittest` 测试：意图解析、边界用例、状态迁移、碎片拼接、回调、去重、可插拔分类器。 |
| `luozi/docs/VOICE_INTERACTION.md` | 本文。 |

运行测试（在 `luozi/` 下；项目 venv 未装 pytest，测试只用 `unittest`）：

```powershell
.venv\Scripts\python.exe -m unittest discover -s tests -p "test_voice_intents.py" -v
# 或直接：
.venv\Scripts\python.exe tests\test_voice_intents.py -v
# 或仓库根目录：
python -m unittest discover -s luozi/tests -p "test_voice_intents.py"
```

最小示例（纯文本输入，不涉及音频）：

```python
from voice_intents import VoiceHooks, VoiceInteractionState

state = VoiceInteractionState(VoiceHooks(
    on_cancel=lambda reason, d: print("取消在途动作:", reason),
    on_correct=lambda c, d: print("纠正:", c.kind, c.direction, c.offset_px, c.target),
    on_task=lambda task, d: print("新任务:", task),
    on_instruction=lambda text, d: print("补充要求:", text),
))
state.start_listening()          # idle -> listening
state.submit("打开记事本")        # 完整句便捷入口：apply + flush -> planning
state.begin_planning(); state.begin_acting()
state.submit("往右一点")          # -> correct.move: right, +40px；取消旧动作，回到 planning
state.submit("停")                # -> stopped，on_cancel("stop") + on_stop
```

碎片 / 流式入口：

```python
d = state.apply("往右")      # deferred=True, pending_fragments="往右"，不触发回调
d = state.apply("一点")      # 拼接为 "往右一点" -> 立即派发 correct.move
# VAD 判定这句话说完了、或缓冲超时：state.flush()（没有可执行内容时返回 None）
```

`apply` 与 `submit` 的区别：

| 方法 | 用途 | 行为 |
|---|---|---|
| `apply(text, now=None)` | 流式 / VAD 片段（partial 或 final 都行） | `stop`/`pause` 立即执行；可被切开的碎片先缓冲并返回 `deferred=True`；其它完整意图立即执行。 |
| `flush(now=None)` | 一句话结束（VAD endpoint / 缓冲超时） | 把缓冲碎片按“说完了”结算；返回最终决策或 `None`。 |
| `submit(text, now=None)` | 纯文本 / 已确认完整的一句话 | `apply`，若被缓冲则立刻 `flush`；返回最终生效的决策。测试与调试主要用它。 |

---

## 3. 意图表（Intent）

`Intent` 是 `str, Enum`：`Intent.STOP == "stop"` 为真，JSON 里就是小写字符串。

| 意图 | 典型说法 | 默认 `VoiceDecision.action` | 语义 / 默认效果（以 `acting` 为例） |
|---|---|---|---|
| `stop` | 停、停下、停下来、停止、停止执行、别动、不要动、算了、算了不做了、不要了、不用了、不做了、取消、取消任务、别点了、停停停、住手、打住、结束任务 | `stop` | 立即打断：`on_cancel("stop")`（有在途/规划时）→ `on_stop` → `stopped`。保留 `task`，之后可“重试”或“改口”。 |
| `pause` | 暂停、暂停一下、等一下、等等、等会儿、稍等、慢着、先别动、别急、停一下、先停一下、停一停、歇一下 | `pause` | 记住暂停前状态，`on_pause` → `paused`。在 `paused` 再说暂停是 no-op。有待确认时暂停会保留待确认。 |
| `resume` | 继续、继续吧、接着做、继续执行、恢复、好了继续、可以继续了、继续刚才的任务、开始吧、往下做 | `resume` | 仅 `paused` 生效：`on_resume`，恢复暂停前状态（`planning`/`acting`/`waiting_confirmation`）。`waiting_confirmation` 下说“继续”且未暂停 → 提示先确认（no-op）。另：`不要停 / 别停 / 不要暂停 / 不要取消` 也解析为 `resume`（否定守卫）。 |
| `retry` | 重试、再来一次、再来一遍、重新来、重新来一次、重来、再试一次、再试一下、重新执行、重做、再点一次 | `retry` | 需要当前 `task`：`on_cancel("retry")`（有在途/暂停时）→ `on_retry` → `planning`。`error` / `finished` / `stopped` 后也可重试；没有任务时 no-op。 |
| `correct` | 往右一点、往左、往上、往下、太靠右了、偏左了、往右 50 像素、不对、点错了、应该是设置、不是那个、不是这个按钮、不要点那个，点这个、我指的不是那个 | `correct.move` / `correct.target` / `correct.generic` | 记录 `last_correction` 与 `corrections`；`acting` 时先 `on_cancel("correct")` 再 `on_correct(correction)` 并回 `planning`；`planning` 保持；`paused` 保持暂停并记下。详见 §5.6。 |
| `confirm` | 对、是的、没错、好的、行、可以、没问题、确定、就是这个、对，就是这个、嗯、嗯嗯、OK；有待确认时：继续、点它、点这个、应该是这个 | `confirm`（有待确认）/ `ack`（无） | 有待确认且未暂停：`on_confirm(pending)` → 恢复 `pending.resume_state`。无待确认（或暂停中）：只是 `ack`，不改状态、不触发 `on_confirm`。 |
| `undo` | 撤销、撤回、撤消、回退、返回上一步、回到上一步、退回上一步、上一步、撤销刚才的操作、撤销两步、撤回刚才那两步 | `undo` | 从撤销栈弹出最近 1~N 个动作（`on_undo(count, actions)`）；`acting` 时先 `on_cancel("undo")`；随后回 `planning`（无任务回 `listening`）。栈为空则 no-op。 |
| `new_task` | 改口，打开设置、换个任务：打开记事本、重新开始，帮我打开计算器、我改主意了，打开设置、新任务：…、不是让你打开记事本，是让你打开设置 | `new_task`（带文本）/ `new_task_clear`（不带） | 取消旧工作（`on_cancel("new_task")`）→ 清空指令/纠正/撤销栈/待确认 → 有文本则替换 `task` 并 `planning`，否则清空任务、`listening`、`on_task(None)`。 |
| `continue` | 打开设置、把文件保存一下、顺便把字体调大一点、不要保存（否定约束）、不要点那个 | `start_task` / `instruction` | 没有任务或处于 `idle/listening/finished/stopped/error`：开始新任务 → `planning`。已有任务且处于 `planning/acting/paused`：作为补充指令 `on_instruction(text)`，任务不变、状态不变。`waiting_confirmation` 下：视为拒绝待确认项 + 补充要求 → `planning`。**没有任务**时纯否定约束（`不要保存`/`不要点那个`，`negated=True`）是 no-op（`现在没有正在执行的任务…`），不会被当成新任务启动（常见于 stop 后的残留转写）。否定约束中，`不要保存/不要删除/不要关闭窗口` 等是完整约束立即下发；以“点/按/选/碰/勾选”开头的（`不要点那个`）可能还有“点这个”后半句，先缓冲（`incomplete=True`）。 |
| `ignore`（内部） | 嗯、呃、啊、往、应该、这个、不要、别、一点、一下、重新… 等语气词/未说完碎片 | `buffer`（`apply`）/ `ignore` / no-op | 不启动任务、不触发回调；`apply` 下缓冲等待拼接，`flush` 后纯语气词返回 `None`。 |

> `action` 的完整集合：`stop, pause, resume, retry, correct.move, correct.target, correct.generic, reject_confirmation, confirm, ack, undo, new_task, new_task_clear, start_task, instruction, noop, buffer, duplicate, ignore`。

---

## 4. 解析管线与优先级

`parse_intent(text, context=ParseContext(...), nudge_step_px=40.0) -> IntentResult`

优先级从高到低（命中即返回）：

| 顺序 | 阶段 | 说明 |
|---|---|---|
| A | **否定式 stop 守卫** | `不要停 / 别停 / 不要暂停 / 不要取消 / 千万别停 / 不能停 / 别停，继续做` → `resume`（`rule=resume.negative_stop_guard`）。必须在 stop/pause 之前。 |
| B | **改口 / 新任务** | `改口…`、`改主意了…`、`换个任务…`、`重新开始…`、`新任务…`、`不是让你 X，是让你 Y`。放在 stop 前，使“算了，重新开始”按改口处理（仍会 `on_cancel("new_task")`）。 |
| C | **stop** | 整句或分句命中 stop 表；`算了` 开头、以及结尾的 `算了` 也算（`不要保存算了`）。 |
| D | **pause** | 整句或分句命中 pause 表。 |
| E | **undo** | `撤销 / 撤回 / 回退 / 返回上一步 / 上一步`，可带 1~20 的步数。 |
| F | **retry** | `重试 / 再来一次 / 重新来 / 再试一次 / 重做…`；`重新开始` 不在此列（归 new_task）。 |
| G | **待确认时的 confirm** | 仅当 `context.pending_confirmation=True` 且 `context.state != "paused"`：整句由确认词表组成 → `confirm`（“嗯/这个/应该/就是”等弱确认标 `incomplete=True` 先缓冲）。**在 correct 之前**，所以“应该是这个”在此语境是确认。 |
| H | **correct** | 方向 → 目标 → 泛化纠错；“不要点那个，点这个”也在此处理。 |
| I | **resume** | `继续 / 接着做 / 恢复 / 开始吧…`（有待确认时“继续”已在 G 被截走）。 |
| J | **confirm（无待确认）** | 强肯定词整句 → `confirm`（控制器里只是 ack）；单独的“嗯/这个/应该”等弱词不会在这里命中。 |
| K | **ignore** | 纯语气词 → `ignore.filler`；未说完碎片 → `ignore.fragment`；`incomplete=True` 等拼接或 flush。 |
| L | **continue（默认）** | 其余非空文本都是普通任务/指令；以 `不要/别/不用/…` 开头的否定祈使句标 `negated=True`；其中以“点/按/选/碰/勾选”开头的可能还有替代目标后半句，标 `incomplete=True` 先缓冲，其余是完整约束立即执行。 |

`IntentResult` 字段：`intent, confidence, raw_text, normalized_text, rule, reason, task_text, correction, undo_count, rejected_task, incomplete, negated`。`rule` 是稳定可断言的规则 id（如 `stop.exact`、`correct.move.direction`、`new_task.redirect`、`continue.negated_imperative`）。

### 4.1 归一化

- NFKC（全角→半角/小写）+ 去空白 + 去标点，得到紧凑 `norm` 用于匹配；**任务原文**用保留标点的版本（`_clean_task_text`，只去句首语气词和首尾标点）。
- 句首语气词/应答词（嗯/呃/好的/行/那/那就/对/…）可连续剥离得到 `core`；句尾软语气词（吧/啊/呀/…/就好了/好吗）剥离得到 `ct`（不剥 `了`，因为“算了/不要了/不做了”的“了”有语义）。
- 剥离时做了防拆词处理：`那个/那里/那样/那么` 的“那”、`对不起` 的“对”、`好像/好多` 的“好”等不会被剥掉。
- 英文少量支持：`stop / cancel / wait / pause / resume / continue / retry / undo / ok / yes / retry`（小写化后匹配）。

### 4.2 stop / pause 的精确边界

关键思路：**stop 必须整句（或分句）匹配一个“取消当前任务”的句式**，而不是出现“停/取消/算了”字样就停。

- 是 stop：`停 / 停下 / 停下来 / 停住 / 停止 / 停止执行 / 停手 / 停停停 / 打住 / 住手 / 先停 / 停下吧`；`别动 / 不要动 / 别乱动 / 不要动它 / 不要动了 / 别动它`；`算了…`（开头）；`不要了 / 不要啦 / 不用了 / 不必了 / 不需要了`；`不做了 / 不弄了 / 不搞了 / 不点了 / …`；`取消 / 取消任务 / 取消操作 / 取消当前任务 / 取消掉 / 取消一下`；`别做了 / 别点了 / 别继续了 / 别再…了 / 不要做了 / 不要点了 / 不要继续了 / …`；`不要这样 / 别这样`；`结束 / 结束任务 / 终止 / 退出任务 / 停止监听 / 停止任务 / 任务取消`。
- 不是 stop（继续按任务内容或 pause/其它处理）：
  - `停一下 / 先停一下 / 停一停 / 停停 / 先停停` → **pause**（可继续）；`停下 / 停下吧 / 先停` → stop。
  - `不要保存 / 别删除 / 不要关闭窗口 / 不要覆盖原文件 / 不要点那个 / 不要动那个文件 / 不用管它 / 不要保存了` → **continue**（否定约束，`negated=True`）。
  - `取消勾选 / 取消静音 / 取消订单 / 取消关注 / 撤销订单 / 撤回消息 / 返回上一页 / 退回桌面 / 停止录屏 / 把视频暂停一下` → **continue**。
  - `打算了解一下这个软件`（“打算了解”含“算了”）→ **continue**；`别停 / 不要停 / 不要取消` → **resume**；`不要停止录制` → **continue**（不匹配守卫，也不匹配 stop）。
- 分句级 stop：`不要保存，算了`、`打开设置，取消` 都按 stop（`算了`/`取消` 是独立分句）；无标点但结尾是 `算了` 的 `不要保存算了` 也按 stop。
- `不要太靠右`？当前不匹配 stop/guard，会走 continue —— 见 §14 局限。

### 4.3 confirm 词表（必须整句由确认词组成）

- **强肯定**（单独出现即 `confirm`）：`对/对的/对呀/对啊/对对对/是/是的/是呀/没错/没错的/好/好的/好嘞/好吧/行/行的/行吧/可以/可以的/可以了/没问题/没毛病/确定/确认/确认执行/同意/批准/嗯嗯/恩恩/就是这个/就是它/就这个/就这样/就这么办/照做/按你说的做/听你的/OK/yes/…`。
- **连接词**（不能单独构成确认，但可连接）：`对/好/行/可以/是/没错/的/呀/啊/吧/啦/了/嘛/哦/哈/就是这样/…` → 所以 `对，就是这个`、`好的，没错`、`嗯，对`、`对对对，就是这个`、`好的，没问题` 都是 confirm。
- **弱肯定**（无待确认时是语气词/碎片；**有待确认时**是 `confirm`，标 `incomplete=True` 先缓冲）：`嗯/恩/呃/哦/噢/啊/这个/那个/它/这里/那里/就是/应该/应该是/应该吧/大概是/大概/差不多/随便/你决定/嗯哼/额/可以吧/行吧/好吧`。
- **仅待确认时**才当作确认的强应答：`继续/继续吧/对，继续/好，继续/开始/开始吧/执行/执行吧/点它/点这个/点那个/点吧/就点它/选它/按这个/应该是这个/应该是的/不对，就是这个/不对，是这个/…`。
- 组成规则：整句切分后必须**全部**由词表覆盖，且至少含一个强词；否则不是 confirm。因此 `不要保存`、`不是这个`、`打开设置`、`好，打开记事本`、`对，点它`（无待确认）都不会被误判。
- 语境差异（重要）：
  - `对，继续` / `好，继续`：**有待确认 → confirm**；无待确认 → **resume**。
  - `继续`：有待确认 → confirm；无待确认 → resume；暂停中（即使有待确认）→ **resume**（先恢复待确认界面）。
  - `应该是这个`：有待确认 → confirm；无待确认 → 目标纠正 `target="这个"`。
  - `对，点它` / `好的，点它`：有待确认 → confirm；无待确认 → continue（“点它”是指令）。
  - `嗯` / `这个` / `应该`：有待确认 → 弱 confirm（缓冲）；无待确认 → ignore 碎片。
  - `不对 / 不是 / 不行 / 不可以 / 不要 / 别`：有待确认 → `correct`（控制器里 = **拒绝待确认**，不是确认）；无待确认 → 泛化纠正/碎片。

### 4.4 改口 / 新任务

- 触发词：`改口（了/一下/吧）`、`改主意了/改变主意了`、`换个任务/换一个任务/换任务/换个目标/换目标/换个事做/换件事做/换个新任务`、`重新开始/重新来过`、`新任务/给你个新任务`（可带“我/那/算了/不要了/不做了/好/嗯”等前缀）。
- `改口，打开设置` → `task_text="打开设置"`；`改口` / `重新开始` / `改口吧` → `task_text=None`（清空任务、等新指令）。
- 触发词后接的文本会清洗开头连接词/语气词：`改口吧，打开设置` → `打开设置`；`新任务是打开设置` → `打开设置`；`重新开始吧` → `None`。
- 任务重定向：`不是让你 X，是让你 Y`、`我不是让你 X，是让你 Y`（必须带“让你/叫你/要你”）→ `new_task`，`task_text=Y`、`rejected_task=X`。如 `不是让你打开记事本，是让你打开设置` → task `打开设置`，rejected `打开记事本`。
- **不是改口**：`不是那个，是右边那个`（没有“让你/叫你/要你”）→ 目标纠正 `correct`，不是 `new_task`；`不是这个按钮，是右边那个` 同理。
- **`重新开始` vs `重新来`**：`重新开始` / `重新来过` → `new_task`（清空/换任务）；`重新来` / `重来` / `再来一次` → `retry`。
- 未把“改成…/换成…”单独当 new_task 触发（它们可能被理解为对目标/步骤的修正，默认进 continue 作为补充指令）；需要换任务请说“改口/换个任务/重新开始”。见 §14。

### 4.5 undo / retry

- undo：`撤销/撤回/撤消/回退/退回/undo` + 可选“一下/刚才的/上一步/操作/动作/输入/修改/更改/点击/命令/指令”；`返回上一步/回到上一步/退回上一步/上一步`。
  - 步数：`撤销两步`、`撤回刚才那两步`、`退回两步操作`、`撤销3步` → `undo_count=2/2/2/3`（支持中文数字 一~百 与阿拉伯数字；上限 20，控制器按栈内实际数量截断）。
  - 不误判：`撤回消息`、`撤销订单`、`撤销举报`、`返回上一页`、`退回桌面` → continue。
- retry：`retry / 重试 / 重新试 / 重新尝试 / 再尝试 / 再试 / 重新来 / 重来 / 再来 / 重新做 / 重做 / 重新执行 / 再执行 / 再操作 / 再弄 / 再做 / 再点` + 可选 `一下/一次/一遍/一回/下/次`。
  - 短形式 `再来 / 再试 / 重新来 / 重来 / 重新做 / 重做 / 再点 / …` 标 `incomplete=True`（可能后面还有“一次/一遍”），控制器先缓冲等拼接或 flush；`重试 / 再来一次 / 重新执行 / 再试一下` 是完整立即执行。
  - 不误判：`重新开始` → new_task；`重新打开设置` → continue。

### 4.6 correct：方向、幅度、反方向、目标、泛化

`Correction` 字段：`kind ∈ {"move","target","generic"}`；方向类带 `direction ∈ {"left","right","up","down"}`（**应该往哪边移**）、`amount`、`unit ∈ {"step","px"}`、`offset_px=(dx,dy)`（`up/down` 对应 `dy<0 / dy>0`，屏幕坐标 y 向下）；目标类带 `target`（应该点/选/按的东西）与 `rejected_target`（不要点/不是的东西）；`rule`、`raw_text`。

#### 方向（move）

| 说法示例 | 结果 |
|---|---|
| `往右一点`、`往右移一点`、`往右边一点`、`往右挪一点`、`往右点`、`向右一点`、`靠右一点`、`偏右一点`、`右边一点`、`右一点`、`右移一点`、`再往右一点`、`稍微往右一点`、`往右稍微移一点`、`往右一点吧`、`往右一点就好` | right，1 step，`offset_px=(+step, 0)`，默认 `step=40px` |
| `往左一点` / `往上一点` / `往下一点` 及同族 | left / up / down，1 step |
| `往右 50 像素`、`往右50像素`、`往右五十像素`、`往右移50`、`往右走50`、`往右三十` | right，`amount=50/50/50/50/50/30`，`unit="px"`，`offset_px=(+50, 0)` 等 |
| `往右`、`往左`、`往上`、`往下`、`右边`、`右移`、`右`、`向左` | 方向明确但没幅度 → `incomplete=True`（缓冲；flush 时按 1 step 执行，`offset_px` 已是默认步长） |
| `太靠左了`、`太左了`、`有点偏左`、`偏左了`、`左多了`、`左过头了`、`太靠左了一点` | **反方向**：移动 right |
| `太靠右了`、`偏右了`、`右多了`、`右过头了`、`偏右太多` | 移动 left |
| `太靠上了` / `偏上了` / `上多了` / `上过头了` | 移动 down |
| `太靠下了` / `偏下了` / `下多了` / `下过头了` | 移动 up |
| `往右多了`、`往右过头了`、`往下过头了`、`往上过了` | 移动过头 → 反方向 left/up/down |
| `不对，往右一点`、`不是，往右一点`、`点错了，往右一点`、`错了，往左一点`、`不对，应该是往右一点` | 去掉纠错引导词后按方向处理（right/left） |

- 方向匹配用整句正则：`(?:再|稍微|稍稍)?(?:往|向|朝|靠|偏)(左|右|上|下)(?:边|面|侧|方)?(?:再|稍微|稍稍)?(?:移|挪|调|偏|走|去|拉|推|抬|提|降|滚|按|拨)?(尾部)`，尾部只接受幅度（`一点/一点点/一点儿/一些/一下/点/些/就行/就好`、`N像素/Npx/N`、`多了/过头了/…`），否则不判方向。
- 因此任务句不会被误判为方向：`把窗口往右移一点`、`把鼠标往左移动一点`、`往右移动到设置按钮`、`右边的按钮点一下`、`打开设置，然后把滑块往右拉一点`、`上下滚动页面`、`向左转`、`向右看齐` → 全部 `continue`。
- 单个 `上` / `下` 不按方向处理（太像“上传/下载/上面/下面”的开头），作为碎片缓冲：`上`+`面一点` → `上面一点` → up；`下`+`载文件` → `下载文件` → continue。单字 `左/右` 可作方向（`右` → right, incomplete）。
- 幅度解析：`一点/一点点/一点儿/一些/一下/点/些` = 1 step；中文数字与阿拉伯数字支持；`offset_px` 的 step 距离 = `nudge_step_px`（构造 `VoiceInteractionState(nudge_step_px=40)` 或 `parse_intent(..., nudge_step_px=40)` 可配）。**坐标系由引擎决定**：建议 `offset_px` 与 grounding 使用的截图/屏幕像素空间一致，由引擎换算到物理坐标。

#### 目标（target）

| 说法 | `target` | `rejected_target` | rule |
|---|---|---|---|
| `应该是设置`、`不对，应该是设置`、`错了，应该是取消`、`点错了，应该是这个`、`应该是右边那个按钮`、`应该点设置`、`应该选右边那个`、`不对，就是这个`、`改点取消`、`要的是设置`、`我指的是设置` | `设置`/`取消`/`这个`/`右边那个按钮`/`右边那个` 等 | `None` | `correct.target.should_be` |
| `不是那个，是右边那个` | `右边那个` | `那个` | `correct.target.not_x_is_y` |
| `不是这个按钮，是右边那个`、`不是这个，应该点那个`、`不是那个，应该是设置`、`我指的不是那个，是右边这个`、`我指的不是那个按钮，是设置` | 后半句目标 | 前半句 | `correct.target.not_x_is_y` |
| `不是那个`、`不是这个`、`不是这个按钮`、`不是那个按钮`、`我指的不是那个`、`我说的不是这个`、`我要的不是那个` | `None` | `那个`/`这个按钮`/`那个按钮` 等 | `correct.target.not_x` |
| `不要点那个，点这个`、`别点那个，点这个`、`不要点那个按钮，点这个按钮`、`不要选那个，选这个`、`不要选那个选项，选这个`、`不要按那个，按这个`、`不要点关闭，点取消`、`别点那个，应该是这个`、`不要打开那个，打开这个` | 第二个动词后的目标（`这个`/`这个按钮`/`取消`…） | 第一个动词后的目标（`那个`/`那个按钮`/`那个选项`/`关闭`…） | `correct.target.dont_click_x_click_y` |
| `不要点那个`、`不要点那个按钮`、`别点那个按钮`（没有“点这个”后半句） | — | — | **不是 correct**：`continue.negated_imperative`（`negated=True`，缓冲；flush 后作为约束指令） |

- 动词后带负向先行断言：`按(?!钮)`、`选(?!项)`，因此“不要点那个按钮，点这个”里“按钮/选项”的“按/选”不会被误当第二个动词。`动/弄` 不作为点击动词（否则“不要勾选自动更新”会被拆成“自”+“动”+“更新”）。
- `不对，应该是这个`/`不对，应该是设置` 这类在 `acting` 中同样触发 `on_cancel("correct")` + `on_correct`。
- `不要点那个，点这个` 的判定在“否定祈使句 → continue”之前，所以它既不是 stop 也不是 continue，而是 `correct.target`，`negated=False`。

#### 泛化（generic）

- `不对 / 不对不对 / 错了 / 错啦 / 点错了 / 弄错了 / 搞错了 / 选错了 / 按错了 / 填错了 / 输错了 / 做错了 / 你点错了 / 你刚才点错了 / 不行 / 不可以 / 不好 / 不妥 / 不应该 / 不是的 / 不是吧 / 不是这样 / 没有 / 不不不` → `kind="generic"`。
- `不是 / 不是的 / 不 / 没有 / 没` 标 `incomplete=True`：便于 `不`+`对` 拼成“不对”、`不是`+`那个` 拼成“不是那个”。
- `不是这样` 的 `rejected_target="这样"`，`kind="generic"`（`correct.generic.not_so`）。
- 待确认语境下，所有 `correct`（含 generic）先按“拒绝待确认”处理：`on_reject`；只有具体纠正（move/target）才再调 `on_correct`。

### 4.7 否定祈使句（`negated`）

- 以 `不要/别/不用/不必/不许/不准/不能/无需/千万别/先别/别再/不要再/别给我/不要给我/别乱/不要乱/不要随便/别随便` 开头、且没有被前面规则（stop 守卫、correct、new_task、stop）截走的句子，都会成为 `continue`，`negated=True`，`rule=continue.negated_imperative`，`task_text` 为清洗后的原文（如 `不要保存`、`不要点那个`、`不要动那个文件`、`不要勾选自动更新`）。
- `incomplete` 取决于是否可能还有“替代目标”的后半句：
  - 以 `点击/点/按/选/碰/勾选/选择/选中` 开头（`不要点那个`、`别选那个按钮`、`不要勾选自动更新`、`别碰那个`）→ `incomplete=True`，先缓冲：后续 `点这个/选那个/应该是这个` 到达时升级为 `correct.target`；没有后续则 `flush` 时作为 `instruction` 下发。
  - 其余（`不要保存`、`不要删除这个文件`、`不要关闭窗口`、`不要动那个文件`、`不用管它`）→ 完整约束，`incomplete=False`，立即作为 `instruction` 生效，不必等 `flush`。
- 例：`不要` + `保存` 两片 → 拼成 `不要保存` 后立即 `on_instruction("不要保存")`；`不要点那个` + `点这个` → `correct.target`；`不要保存只复制文字` 一次说完 → 一条 `instruction("不要保存只复制文字")`；若被切成 `不要保存` + `只复制文字` 则是两条先后下发的 `instruction`。
- 因此集成方对“点/选”开头的否定句、方向无幅度等碎片**必须在 VAD 端点调用 `flush()`**；纯文本用 `submit()` 即可。

### 4.8 碎片词（`ignore.fragment`）

`往/向/朝/靠/偏/再/稍微/稍稍/应该/应该是/应/这个/那个/它/这/那/这里/那里/就是/就/一点/一点点/一点儿/点儿/一些/一下/一次/一遍/一回/上/下/面/边/侧/方/个/点/些/次/遍/回/里/儿/别/不要/不用/不必/不许/不准/不能/重新/改/换/把/给/然后/还有/另外/先/请/麻烦/帮我/我/你/还/也/嗯/呃/…`，以及 `移/挪/调/偏/走/去/拉/推/抬/提/降/滚` + 可选幅度（`移一点`）。

- 这些词单独出现时标 `IGNORE + incomplete=True`，不会启动任务、不会触发回调。
- 片段匹配是**整词**，不做任意拼接（否则“点”+“它”会把真实指令“点它”当碎片）。
- 特别地：`不要 / 别 / 不` 不当 stop，也不单独成任务；`不` 会被解析成 `correct.generic.no`（incomplete），`不要/别` 是 ignore 碎片（有待确认时 `不要/别/不用` 是拒绝待确认的 `correct.reject_pending`，仍缓冲）。

---

## 5. 边界用例与解释（速查）

| 用户说 | 解析结果 | 为什么 / 说明 |
|---|---|---|
| `不要保存` | `continue`（`negated=True`, `incomplete=False`, `rule=continue.negated_imperative`） | 否定的是“保存”这个动作，是任务约束；不是取消整个任务。`acting` 中立即 → `on_instruction("不要保存")`，任务继续（`apply` 或 `submit` 均可，无需 flush）。若当前**没有任务**（idle/listening/stopped/finished/error）→ no-op，不会启动名为“不要保存”的任务。 |
| `不要保存了` | `continue`（negated） | 否定的是“保存了”；不匹配 stop 的 `不要了`。 |
| `不要了` / `不要啦` | `stop` | 否定的是“继续做”本身 → 取消任务。 |
| `不要点了` / `别点了` | `stop` | 让助手别再点；`不要点那个` 则不是。 |
| `不要点那个`（单独） | `continue`（negated，缓冲）；flush 后 `instruction` | 这是“不要点那个（目标）”的约束，没说“别做了”。不能 stop；也不构成完整纠正。 |
| `不要点那个，点这个` | `correct.target(target="这个", rejected_target="那个")` | 两段完整句式：否定旧目标 + 指定新目标；不触发 stop。即使被 VAD 切成 `不要点那个` + `点这个`，拼接后仍得此结果。 |
| `别点那个，应该是这个` | 同上（target=`这个`, rejected=`那个`） | 第二段“应该是这个”被归一为点击目标。 |
| `不要点那个按钮，点这个按钮` | target=`这个按钮`, rejected=`那个按钮` | `按(?!钮)` 防止把“按钮”拆成动词。 |
| `不要选那个选项，选这个` | target=`这个`, rejected=`那个选项` | `选(?!项)` 同理。 |
| `不要勾选自动更新` | `continue`（negated） | 不是“点/选”替换句式；动词表不含“动/弄”，不会拆“自动更新”。 |
| `不要动` / `别动` / `不要动它` | `stop` | 明确让助手停下/别动。 |
| `不要动那个文件` / `别碰那个` | `continue`（negated） | 带具体对象的约束，不是 stop。 |
| `不要停` / `别停` / `不要暂停` / `不要取消` / `千万别停` | `resume`（`resume.negative_stop_guard`） | 否定的是“停/暂停/取消” → 语义是继续。在 `acting` 是 no-op ack；在 `paused` 会真的恢复。 |
| `不要停，继续做` | `resume` | 守卫 + 继续尾巴；不触发 stop。 |
| `不要取消订单` / `不要停止录制` | `continue` | 不匹配守卫（后面还有宾语）；也不匹配 stop。 |
| `不要点了` but pending | `stop`（stop 先于一切） | 有待确认时说“不要点了/算了/停/取消”→ 停止任务，同时清掉待确认（`confirmation_cleared=True`）。 |
| `算了` / `算了不做了` / `算了，不要了` / `算了我自己来` | `stop` | “算了”开头 → 放弃当前任务。 |
| `那就算了` / `不要保存，算了` / `不要保存算了` | `stop` | 分句 `算了` 或句尾 `算了`。 |
| `打算了解一下这个软件` | `continue` | “算了”只是“打算了解”的子串；整句/分句均不以“算了”开头或结尾。 |
| `停一下` / `先停一下` / `停一停` | `pause` | “一下/一停”表示暂时停，可“继续”。 |
| `停下` / `停下吧` / `先停` / `停` | `stop` | 明确停。 |
| `停一下行吗` | `pause` | 去掉请求尾巴“行吗”后是“停一下”。 |
| `取消` / `取消任务` | `stop` | 无对象取消。 |
| `取消勾选` / `取消静音` / `取消订单` / `取消关注` | `continue` | 带对象的“取消 X”是任务内容。 |
| `撤回` / `撤销` / `返回上一步` | `undo` | 纯撤销指令。 |
| `撤回消息` / `撤销订单` / `返回上一页` | `continue` | 撤销动词后带非撤销对象。 |
| `撤销两步` / `撤回刚才那两步` | `undo`（count=2） | 中文数字步数。 |
| `重试` / `再来一次` / `重新来` | `retry` | `重新来` 是软形式（incomplete，flush 或与“一次”拼接后执行）。 |
| `重新开始` / `重新开始，帮我打开计算器` | `new_task`（空 / task=`帮我打开计算器`） | “重新开始”按需求归 new_task；重试请说“重试/再来一次/重新来”。 |
| `改口，打开设置` | `new_task(task="打开设置")` | 显式改口。 |
| `不是让你打开记事本，是让你打开设置` | `new_task(task="打开设置", rejected_task="打开记事本")` | 带“让你”的改口句式。 |
| `不是那个，是右边那个` | `correct.target(target="右边那个", rejected="那个")` | 不带“让你/叫你/要你”，是目标纠正，不是改口。 |
| `我指的不是那个` | `correct.target(rejected="那个")` | “我指的”前缀；没有新目标，由引擎重定位。 |
| `不对` / `点错了` / `错了` | `correct.generic` | 泛化纠错；`acting` 中取消旧动作后重新规划/重定位。 |
| `不是` / `不是的` / `不` / `没有` | `correct`（incomplete，generic） | 半句否定：可能后面还有“那个/是…”，先缓冲；待确认时 flush 即拒绝。 |
| `不是这样` | `correct.generic` | 泛化否定；“这样/那样”不当成目标文本。 |
| `往右一点` | `correct.move(right, 1 step, +40px)` | 方向纠正；`acting` 中先 `on_cancel("correct")` 再 `on_correct`。 |
| `往右 50 像素` | `correct.move(right, 50, px, +50px)` | 显式像素幅度。 |
| `太靠右了` | `correct.move(left, 1 step)` | 位置太靠右 → 往左；对比 `偏右一点` = 往右一点。 |
| `偏右了` | `correct.move(left)` | 带“了”是陈述偏了；`偏右一点` 是指令往右。 |
| `往右多了` / `往右过头了` | `correct.move(left)` | 过冲 → 反方向。 |
| `右边的按钮点一下` / `把窗口往右移一点` | `continue` | 方向正则整句锚定 + 尾部校验，任务句不受影响。 |
| `应该是设置` | `correct.target(target="设置")` | 待确认时 `应该是这个` → confirm；`应该是设置` 仍是纠正目标。 |
| `对，就是这个` | 有待确认 → `confirm`；无 → `ack` | 待确认时 `on_confirm(pending)` 并恢复 `resume_state`；无待确认只回“好。”，不触发 hook。 |
| `对，继续` / `好，继续` | 有待确认 → `confirm`；无 → `resume` | “继续”的语境消歧。 |
| `继续` | 有待确认且未暂停 → `confirm`；否则 `resume`（暂停中则恢复） | 暂停中即使保留待确认也先 resume 回待确认界面。 |
| `对，点它` / `好的，点它` | 有待确认 → `confirm`；无 → `continue(task="点它")` | 没在等确认时它是“去点它”的指令。 |
| `嗯` | 有待确认 → 弱 confirm（先缓冲，等“对/就是这个”或 flush）；无 → ignore | 避免把随口“嗯”直接当确认；与“对”拼成“嗯对”后强确认。 |
| `这个` / `应该` / `就是` | 有待确认 → 弱 confirm；无 → ignore 碎片 | 同上。 |
| `嗯` + `对` + `就是这个`（有待确认） | 只 `on_confirm` 一次 | 第一片弱确认缓冲；第二片拼成“嗯对”强确认；第三片已是 ack（`on_confirm` 不重复）。 |
| `不` + `对`（有待确认） | `correct` → 拒绝待确认 | 否定前缀不拆分；拼接成“不对”，不是确认。 |
| `不要` + `停` | `resume`（守卫），不是 stop | 否定前缀必须与后面碎片拼成“不要停”。 |
| `不要` + `保存` | `continue` → 立即 `instruction("不要保存")` | 拼成完整的“不要保存”后立即下发；绝不能按单字 stop/confirm。 |
| `不要点那个` + `点这个` | `correct.target` | 拼成两段式目标纠正。 |
| `往右` + `一点` | 一条 `correct.move(right)`，只回调一次 | 第一片缓冲；第二片拼成完整纠正。 |
| `往右` + `移一点` | 同上 | “移一点”是方向动词碎片，与“往右”拼接。 |
| `往右` + `停` | `stop`（丢弃“往右”，不微调） | stop/pause 立即优先，取消缓冲碎片。 |
| `嗯` + `停` | `stop` | 同上。 |
| `应该` + `是` + `设置` | `correct.target("设置")` | “是”单独是 confirm，但前有“应该”时不会执行，先拼接。 |
| `重新` + `开始` | `new_task_clear` → `listening` | 拼接成“重新开始”；`on_cancel("new_task")` + `on_task(None)`。 |
| `再来` + `一次` | `retry` | “再来”软形式缓冲；拼成“再来一次”。 |
| `一次` / `一下` 单独 | ignore，flush 得 `None` | 量词碎片，不启动任务。 |
| `往右` + 5 秒后 `重试` | 先结算旧碎片（纠正），再 retry | 超过 `fragment_window_s` 的缓冲在下一片到达时自动 flush。 |
| `往右一点`（引擎已重新 acting 后）又收到同文本、0.3s 内 | `duplicate=True`，不重复回调 | 重复 final 去重；`再往右一点` 文本不同 → 立即生效；0.8s 窗口外再说 → 生效。 |
| `停` 后 0.2s 内又说 `停` | `duplicate=True`（第一次已生效） | 去重；0.8s 后再说 `停` 在 `stopped` 状态是 no-op（“已经停了。”）。 |
| 有待确认时说 `停` / `算了` | `stop`，`confirmation_cleared=True`，不触发 `on_confirm`/`on_reject` | 安全优先；`on_cancel("stop")` + `on_stop`。 |
| 有待确认时说 `重试` / `撤销` / `改口…` | 对应意图；清待确认（`confirmation_cleared=True`）；`retry` 会先 `on_cancel("retry")` | 不触发 `on_confirm`。 |
| 有待确认时说 `不要保存` | `continue` → `on_reject(pending)` + `on_instruction("不要保存")` → `planning` | 拒绝待确认项，并把这句话当补充约束。 |
| 有待确认时说 `不对，往右一点` | `correct` → `on_reject` + `on_correct(move right)` → `planning` | 拒绝 + 具体纠正。 |
| 有待确认时先 `暂停` 再 `继续` | 暂停时保留 pending；继续 → 回到 `waiting_confirmation`；再说 `对` 才 confirm | 暂停中 `对` 只 ack，不误确认。 |
| `暂停` 中 `往右一点` | `correct`，`accepted=True`，状态保持 `paused`，`on_correct` 被调用 | 纠正先记下；`继续` 后由引擎按新纠正重新定位。 |
| `暂停` 中 `不要保存` | `continue` → `on_instruction("不要保存")`，保持 `paused` | 补充要求先记下，继续后生效。 |
| `暂停` 中 `不要停` / `别停` | `resume`，恢复暂停前状态 | 否定守卫语义。 |
| 任务 `finished` / `stopped` / `error` 后 `撤销` | 有撤销栈：`on_undo`，回 `planning`；否则 no-op | 支持“任务完成后返回上一步”。 |
| 任务 `error` / `finished` / `stopped` 后 `重试` | 有 task：`on_retry`，回 `planning`；否则 no-op | 不触发 `on_cancel`（没有在途动作）。 |
| `finished` 后说新任务（`打开设置`） | `start_task` → `planning`，清空上一任务的撤销栈/指令 | 新任务重新开始。 |
| `idle` / `stopped` 再说 `停` | no-op（`accepted=False`） | 没有在途任务；`listening` 下说 `停` 则 → `stopped`（`on_stop`，无 `on_cancel`）。 |

---

## 6. 状态机

### 6.1 状态

| 状态 | 含义 | 谁设置 |
|---|---|---|
| `idle` | 未开始监听，无会话 | 初始 / `reset()` |
| `listening` | 常驻监听中，等待用户下任务 | `start_listening()`；`new_task` 清空任务后 |
| `planning` | 慢脑规划 / 重定位中 | 语音 `new_task`/`continue` 启动任务、`retry`、`correct`、`undo`；`begin_planning()` |
| `acting` | 正在执行鼠标键盘/快眼动作 | `begin_acting()`（仅 planning/acting 可进入） |
| `paused` | 用户暂停；记住 `state_before_pause`；可保留待确认 | `pause`、`ask_confirmation` 后暂停 |
| `waiting_confirmation` | 等待用户对某操作说“对/不对” | `ask_confirmation(prompt, resume_state=...)` |
| `finished` | 任务完成（verifier 通过后由引擎调用） | `finish(summary)` |
| `stopped` | 用户停止 | `stop`（来自 listening/planning/acting/paused/waiting_confirmation） |
| `error` | 任务失败/异常 | `fail(error)` |

### 6.2 意图 × 状态迁移（行=当前状态，列=意图；`—`=no-op 且 `accepted=False`）

| 当前状态 | stop | pause | resume | retry | correct | confirm | undo | new_task | continue |
|---|---|---|---|---|---|---|---|---|---|
| `idle` | — | — | — | — | — | ack | — | → planning / listening（清任务） | → planning（start_task） |
| `listening` | → stopped¹ | — | — | — | — | ack | — | → planning / listening | → planning（start_task） |
| `planning` | → stopped | → paused | — | → planning | → planning（记录纠正） | ack 或 confirm² | 有栈→planning；否则 — | → planning / listening | 记指令（保持 planning） |
| `acting` | → stopped | → paused | — | → planning | → planning（先 cancel） | ack 或 confirm² | 有栈→planning（先 cancel）；否则 — | → planning / listening | 记指令（保持 acting） |
| `paused` | → stopped | — | → 暂停前状态 | → planning | 保持 paused（记录纠正） | ack 或 confirm² | 有栈→planning；否则 — | → planning / listening | 记指令（保持 paused） |
| `waiting_confirmation` | → stopped（清待确认） | → paused（保留待确认） | — | → planning（清待确认） | 拒绝待确认 → planning / paused³ | 接受 → `resume_state` | 有栈→planning（清待确认） | → planning / listening（清待确认） | 拒绝待确认 + 记指令 → planning |
| `finished` | — | — | — | 有 task→planning | — | ack | 有栈→planning | → planning / listening | → planning（start_task） |
| `stopped` | — | — | — | 有 task→planning | — | ack | 有栈→planning | → planning / listening | → planning（start_task） |
| `error` | — | — | — | 有 task→planning | — | ack | 有栈→planning | → planning / listening | → planning（start_task） |

脚注：
1. `listening` 下 stop：`on_stop` 被调用，无 `on_cancel`（没有在途工作）。`idle` 下 stop 是 no-op。
2. 有待确认且未暂停 → `confirm`；否则 `ack`。`paused` 中即使有待确认，`对` 也只 ack（先 `继续` 回到待确认界面）。
3. `waiting_confirmation` 下 correct：有 pending 时 `on_reject`；若为具体纠正（move/target）再 `on_correct`；状态→`planning`（若之前暂停则保持 `paused` 且 `state_before_pause="planning"`）。

额外规则：
- `on_cancel(reason, decision)` 的触发条件：`stop`（当前为 planning/acting/paused/waiting_confirmation）、`pause` **不触发**、`retry`（当前为 planning/acting/paused/waiting_confirmation）、`correct`（仅 acting）、`undo`（仅 acting）、`new_task`（当前为 planning/acting/paused/waiting_confirmation）。reason ∈ `stop / retry / correct / new_task / undo`。
- 顺序约定：`on_cancel` 最先（此时 `state`/`task` 仍是旧值，便于引擎中止在途动作）→ 状态迁移 → 其它 hook（`on_stop`/`on_correct`/…）→ `on_cue` → `on_state_change`。
- `finish` / `fail` / `ask_confirmation` 会清掉未完成碎片 & 去重标记；`begin_planning()`/`begin_acting()`（不带新 task）**不会**清去重标记，以支持“纠正后引擎重新 acting，又收到同一 final”的去重。

### 6.3 状态图

```text
                 start_listening()                     voice: new_task(空) / 改口清空
   idle ───────────────────────────────▶ listening ─────────────────────────────┐
    ▲                                         │ voice: continue / new_task(有文本)  │
    │ reset()                                 ▼                                   │
    │                                   planning ◀───────────────────────────────┤
    │                                     │  ▲   ▲   ▲   ▲   ▲                  │
    │                  begin_acting()     │  │   │   │   │   │                  │
    │                                     ▼  │   │   │   │   │                  │
    │                                   acting   │   │   │   │                  │
    │                                     │      │   │   │   │                  │
    │              pause                  ▼      │   │   │   │                  │
    │                                 paused ────┘   │   │   │                  │
    │                                   │    ▲        │   │   │                  │
    │              resume             │    │        │   │   │                  │
    │                                   ▼    │        │   │   │                  │
    │                              (暂停前状态)      │   │   │                  │
    │                                                │   │   │                  │
    │   ask_confirmation()                           │   │   │                  │
    │   ───────────────▶ waiting_confirmation ───────┘   │   │                  │
    │                         │  confirm → resume_state   │   │                  │
    │                         │  correct(reject) → planning│  │                  │
    │                         │  continue → planning       │  │                  │
    │                                                      │   │                  │
    │   finish() / fail() / voice stop                     │   │                  │
    └──────────────── finished / error / stopped ◀─────────┴───┴── retry(有 task)─┘
```

（简图：`stopped` 可由 listening / planning / acting / paused / waiting_confirmation 经 `stop` 进入；`finished`/`error` 由引擎 `finish()`/`fail()` 进入；`paused` 只由 planning / acting / waiting_confirmation 经 `pause` 进入；`retry` 可从 planning/acting/paused/waiting_confirmation/finished/stopped/error 回 planning；`undo` 从有撤销栈的活跃/终态回 planning。）

### 6.4 生命周期 API（引擎侧驱动）

| 方法 | 作用 / 说明 |
|---|---|
| `start_listening()` | 新会话：回 `listening`，清空任务、指令、纠正、撤销栈、待确认、缓冲、去重。 |
| `begin_planning(task=None)` | 慢脑开始规划。传 `task` 且与当前不同：视为显式开始/切换任务，重置指令/纠正/撤销栈/去重。 |
| `begin_acting()` | 仅 `planning`/`acting` 返回 `True` 并切到 `acting`；`paused`/`waiting_confirmation`/`stopped` 等返回 `False`。 |
| `finish(summary=None)` | 任务完成 → `finished`；清待确认、缓冲、去重。 |
| `fail(error=None)` | 任务失败 → `error`；保留 `task` 供“重试”。 |
| `ask_confirmation(prompt, resume_state=None, data=None, now=None)` | 进入 `waiting_confirmation`，返回 `PendingConfirmation`。`resume_state` 默认取当前 planning/acting 或暂停前状态；不允许为 `waiting_confirmation/paused`。会清缓冲、清去重、`on_state_change`。 |
| `cancel_pending_confirmation()` | 引擎/UI 主动撤回待确认（超时/点了别处），不走 `on_reject`；回到 `resume_state`。 |
| `record_action(action, undoable=True)` | 每执行完一个动作调用：更新 `last_action`、压入 `undo_stack`（默认最多 100 条；`undoable=False` 只记 `last_action`）。 |
| `register_cancel(callback)` / `unregister_cancel(cb)` | 注册取消回调 `callback(reason, decision)`；可多个，按注册顺序在 `on_cancel` hook 之前调用。 |
| `clear_task()` | 只清任务上下文（task/指令/纠正/撤销栈/去重），不改状态。 |
| `reset()` | 完全复位到 `idle`，清历史/错误/取消回调/缓冲/待确认。 |
| 属性 | `state`, `task`, `instructions`, `corrections`, `last_correction`, `pending_confirmation`, `undo_stack`, `last_action`, `pending_fragments`, `history`, `last_decision`, `hook_errors`, `state_before_pause`, `finish_summary`, `last_error`。 |

---

## 7. `VoiceDecision`、消息与 `cue`

`apply / flush / submit` 返回 `VoiceDecision`（`flush` 无可执行内容时返回 `None`）。核心字段：

| 字段 | 说明 |
|---|---|
| `text` | 本次生效的文本（拼接后的完整片段，如 `往右一点`、`不要点那个点这个`）。 |
| `intent` | `Intent`；`confidence`、`rule`（命中的规则 id）。 |
| `state_before` / `state_after` | 状态迁移。 |
| `accepted` | 是否被采纳并生效（`ack`/`confirm` 为 True；`noop`/重复/缓冲为 False）。 |
| `action` | 机器可读动作（见 §3 末）。 |
| `task` / `task_text` | 决策后的当前任务 / 本次携带的文本（新任务、补充指令、任务原文）。 |
| `correction` | `Correction` 或 `None`（方向/目标/泛化）。 |
| `undo_count` / `undo_actions` | 实际撤销数量与弹出的动作（最近优先）。 |
| `deferred` | 碎片已缓冲，等待下一片或 `flush()`。 |
| `duplicate` | 被去重（同一意图 + 同一归一化文本 + 窗口内 + 中间无其它生效指令）。 |
| `ignored` | 语气词/噪声（`flush` 不会返回 IGNORE；`apply` 的缓冲除外）。 |
| `negated` | 否定约束（“不要保存”）。 |
| `confirmation_cleared` / `rejected_confirmation` | 是否清掉待确认 / 是否按“拒绝”处理。 |
| `task_changed` | 是否替换/清空了任务。 |
| `cue` | 可选轻提示音种类：`stop / pause / resume / retry / correct / confirm / undo / task`（`ack`、`instruction`、`noop`、`buffer` 无 cue）。**不是 TTS**，由 UI 决定是否播放。 |
| `events` | 实际调用到的 hook 名（`on_cancel`、`cancel_callback`、`on_stop`、`on_pause`、`on_resume`、`on_retry`、`on_correct`、`on_undo`、`on_confirm`、`on_reject`、`on_task`、`on_instruction`、`on_cue`、`on_state_change`）。 |
| `hook_errors` | hook 抛出的异常摘要（不打断状态迁移）。 |
| `pending_fragments` | 决策后仍未结算的缓冲文本（通常为 `None`）。 |
| `to_dict()` | 可直接 `json.dumps`，带 `type="voice_decision"`，供 WebSocket 推给悬浮窗（键名 camelCase，见测试）。 |

**悬浮窗 / 日志反馈（无 TTS）建议**：

- 每条 `accepted=True` 的决策：把 `message` 追加到动作日志 / 悬浮窗“助手回复”区域；`cue` 交给 UI 播放很轻的提示音（可选）。
- `deferred=True`：不显示消息（`message==""`），可让状态显示“在听…”。
- `duplicate=True`：不显示、不播放提示音。
- 待确认时：悬浮窗显示 `pending.prompt` + 可点的“确认/拒绝”按钮（也可语音说“对/不对”）；语音与按钮最终都走同一 `apply`/`confirm` 路径。
- 停止后保留 `task`，悬浮窗可显示“已停：<task>（说‘重试’或‘改口’）”。
- 不要调用任何 TTS/语音播报；不要播放长音效。

`message` 示例：`好，停下了。` / `已暂停，说“继续”接着做。` / `继续。` / `好，重试一次。` / `好，往右一点，重新对准。` / `好，往右移 50 像素，重新对准。` / `好，改点“设置”。` / `好，不点这个，重新找目标。` / `好，我重新确认一下。` / `好，按你说的执行。` / `好。` / `好，不执行。` / `好，撤销上一步。` / `好，改做：打开设置` / `好，请说新任务。` / `收到：打开记事本` / `收到，已补充要求。` / `好，记下了，继续后按新的来。` / `现在没有正在执行的任务。` / `已经停了。` / `已经暂停了。` / `现在没有暂停中的任务。` / `现在没有可以撤销的操作。` / `现在没有可重试的任务。`。

---

## 8. Hooks 与回调契约

`VoiceHooks`（全部可选，构造后也可直接赋值 `state.hooks.on_pause = ...`）：

| hook | 签名 | 触发时机 |
|---|---|---|
| `on_cancel` | `(reason, decision)` | 需要取消在途规划/动作时最先调用；`reason ∈ stop / retry / correct / new_task / undo`。 |
| `on_stop` | `(decision)` | stop 被采纳（含 listening 下的 stop；不含 idle/finished/stopped/error 的 no-op）。 |
| `on_pause` / `on_resume` | `(decision)` | pause 生效 / paused 下 resume 生效。 |
| `on_retry` | `(decision)` | retry 被采纳。 |
| `on_correct` | `(correction, decision)` | 具体纠正：`correct.move` / `correct.target` / `correct.generic`（`acting`/`planning`/`paused` 且无待确认；或待确认时拒绝并带具体纠正）。 |
| `on_undo` | `(count, actions, decision)` | undo 被采纳；`actions` 按最近优先。 |
| `on_confirm` | `(pending, decision)` | 有待确认（且未暂停）时 `confirm`。 |
| `on_reject` | `(pending, decision)` | 有待确认时 `correct` 或“其它指令/否定约束”（CONTINUE）拒绝。 |
| `on_task` | `(task, decision)` | 新任务 / 改口 / 清空任务（`task=None`）/ 从终态开始新任务。 |
| `on_instruction` | `(text, decision)` | 当前任务的补充要求（含“不要保存”这类否定约束）。 |
| `on_cue` | `(cue, decision)` | 可选轻提示音；`cue` 见 §7。 |
| `on_state_change` | `(old, new, decision_or_none)` | 每次状态变化；语音决策触发时传 `decision`，生命周期方法（`start_listening/begin_acting/finish/...`）触发时传 `None`。 |

- `register_cancel(cb)` 的回调签名为 `(reason, decision)`，在 `on_cancel` hook **之前**按注册顺序调用。
- 任一 hook 抛异常都会被捕获：写入 `decision.hook_errors` 与 `state.hook_errors`，状态迁移仍完成（`accepted` 不变）。因此**取消/停止回调必须自己保证快速、幂等、不阻塞**。
- 建议的 hook 实现（伪代码）：

```python
hooks = VoiceHooks(
    on_cancel=lambda reason, d: (abort_event.set(), agent.request_stop(reason)),
    on_stop=lambda d: overlay.show(d.message),
    on_pause=lambda d: overlay.show(d.message),          # 可选：agent 在步骤边界让出
    on_resume=lambda d: agent.resume(),                  # 或重新进入 planning
    on_retry=lambda d: agent.request_stop("retry"),      # 回 planning 后重跑当前 task
    on_correct=lambda c, d: apply_correction(c),         # 见 §10.3
    on_undo=lambda n, actions, d: request_compensation(actions),  # 详见 §10.4
    on_confirm=lambda p, d: run_confirmed_action(p),
    on_reject=lambda p, d: overlay.show("好，不执行。"),
    on_task=lambda task, d: agent.start_new_task(task) if task else None,
    on_instruction=lambda text, d: agent.inject_instruction(text),
    on_cue=lambda cue, d: play_soft_chime(cue),          # 可选；没有就留空
)
```

> 注意：`on_cancel` 在状态尚未切换前调用，因此回调里读 `state.state` / `state.task` 仍是旧值；`on_stop` / `on_correct` 等则在状态更新后调用，`decision.state_after` 已可读。

---

## 9. VAD / ASR 碎片策略（细节）

### 9.1 缓冲与拼接规则

- `fragment_window_s = 1.5`（可配）：`apply` 的碎片在窗口内可与下一片拼接；超过窗口仍未结算的，下一次 `apply` 开始时先按上一句结束自动 `flush`（会有旧碎片的回调先触发）。
- 拼接形态：
  - 若新片以旧缓冲开头（ASR 累计快照：`往右` → `往右一点`）→ 用新片。
  - 若旧缓冲以新片结尾（重复/回退快照）→ 保持旧缓冲。
  - 否则 `旧 + 新`（增量：`往右`+`一点` → `往右一点`）。
- 新片本身是完整的控制指令时：
  - `stop`/`pause`：**除非**旧缓冲是否定前缀（`不/别/不要/不用/不必/不能/不许/不准/先别/千万别/别给我/不要给我`），否则丢弃旧碎片、直接执行新片（`往右`+`停` → stop；`嗯`+`停` → stop）。
  - 旧缓冲是上述否定前缀时**必定拼接**：`不要`+`停`→`不要停`（RESUME）；`不要`+`保存`→`不要保存`（完整约束，立即 `instruction`）；`不要`+`点那个`→`不要点那个`（继续缓冲，等 `点这个` 或 flush）；`不`+`对`→`不对`（CORRECT，待确认时拒绝）。
  - 新片是完整 `resume/retry/undo/new_task`：若拼接后的文本本身也是明确控制指令（`重新`+`开始`→`重新开始`），用拼接结果；否则用新片并丢弃旧碎片（`往右`+`继续` → resume）。
  - 新片是完整方向纠正：若拼接后仍是方向纠正（`往`+`右一点`、`往右`+`移一点`），用拼接结果；否则用新片（`不是`+`往右一点` → move right）。
  - 新片是完整目标纠正/强确认：若拼接结果只是普通任务/噪声/非 incomplete 的 IGNORE，用新片；否则继续拼（`应该`+`是` 不会当确认）。
  - 新片是普通任务（CONTINUE）：只有旧碎片是纯语气词/前缀（`ignore.fragment`、`ignore.filler`）且拼接后仍是任务/噪声时，才以新片为准（`嗯`+`打开记事本` → 任务 `打开记事本`）；`应该`+`是设置` 拼接成 `应该是设置` → 目标纠正，不会被拆成任务；`不要`+`保存` 拼接成约束。若旧碎片是未完成的方向纠正（`往右`）又接了一个完整任务（`打开记事本`），当前会拼成 `往右打开记事本` 作为指令/任务 —— 实际流式里 VAD 端点会先结算“往右”，或用户应说“改口”；见 §14。
- 弱确认（`嗯/这个/应该/应该的` 等）在有待确认时也是 `incomplete=True`：先缓冲；下一片是 `对/点它/…` 时拼成强确认；没有下一片则 `flush` 时按弱确认执行（`on_confirm` 一次）。
- 重复 final 去重（`duplicate_window_s = 0.8`，可配）：仅对 `stop / pause / confirm / correct / new_task`；条件是**与上一次生效决策**意图相同、归一化文本相同、时间差 ≤ 窗口。中间若有其它生效指令、或调用了 `start_listening/finish/fail/ask_confirmation/begin_planning(task 变化)/reset/clear_task` → 去重重置。`undo/retry/continue/resume` 不去重（连续两次“撤销”是两步）。
  - 去重**不依赖**当前状态：纠正后引擎 `begin_acting()` 再收到同一 final 仍会去重；想连续两次同方向微调请说“再往右一点”（文本不同）或等 >0.8s。
  - 重复最终决策 `duplicate=True, accepted=False`，不调用任何 hook、不写 history。

### 9.2 推荐流式调用节奏

```text
ASR partial/final 片段 ──▶ state.apply(text)
VAD 判断说话结束（或 250~400ms 静音、或缓冲超过 fragment_window_s）
                        ──▶ state.flush()
（可选）每 100ms 定时 tick：若 state.pending_fragments 且 age > fragment_window_s → state.flush()
```

- 对 `stop/pause` 不要等 VAD endpoint：`apply` 收到含“停/暂停/算了/…”的 final（或高置信 partial）就立即取消动作。
- 对 `confirm`：强确认（`对/是的/好的/就是这个`）收到 final 即执行；弱确认（`嗯/这个`）等 flush 或下一片。若希望“对”更快，可在 ASR final（通常 100~300ms）直接 `apply`。
- **必须 flush**：以“点/按/选/碰/勾选”开头的否定句（`不要点那个`、`别选那个`）、方向无幅度（`往右`）、软重试（`再来`）、孤立 `不是` 等都以 `incomplete=True` 缓冲；不 flush 会一直不生效（直到下一个 `apply` 或超时自动 flush）。而 `不要保存`、`不要删除`、`不要关闭窗口` 等完整约束，`重试`、`往右一点`、`停`、`暂停` 会立即生效，不需要 flush。
- 同一事件循环内串行调用即可；控制器不是线程安全的（见 §10.5）。
- 若 ASR 提供的是 partial 而非 final：partial 只建议用于“紧急 stop/pause 预判”；其余等 final 或稳定结果再 `apply`，避免半句误触发（我们已缓冲常见半句，但不可能穷尽）。

### 9.3 超时/清理

- `pending` 过期自动 flush 只在 `apply/flush` 时发生；若长时间无新语音，可定时器调用 `flush()`（返回 `None` 或迟到的旧碎片决策）。
- 会话结束/新会话：`start_listening()` 或 `reset()` 清空缓冲、待确认、任务等。

---

## 10. 与 v2.0 流式音频 / 取消执行器对接建议

> 以下为建议方案，**本次没有修改 `engine.py` / `qwen_client.py` / `vision_policy.py`**。截至本模块交付时，旧 engine 仍是 Qwen Realtime 工具调用循环，barge-in 靠旧 `_abort`/VAD；`vision_policy.PureVisionAgent` 已提供 `request_stop(reason)` / `request_undo()` / `reset_interrupts()` 占位。接入时按实际代码调整，但建议保留本模块的语义边界。

### 10.1 数据流

```text
麦克风 PCM ─▶ VAD/ASR（或 Realtime 转写事件）── transcript(partial/final)
                                              │
                                              ▼
                                   VoiceInteractionState
                     apply(fragment) / flush() / submit(final)
                                              │
                     ┌────────────────────────┼──────────────────────────┐
                     ▼                        ▼                          ▼
              on_cancel(reason,d)       on_correct / on_task /      on_cue / message
              ─▶ engine._abort.set()     on_instruction / …           ─▶ overlay / WS
              ─▶ agent.request_stop()    ─▶ 重新规划 / 新任务 /            (文本 + 可选轻音)
              ─▶ executor abort 事件        修正 target / nudge
                     │
                     ▼
           engine 主循环 / PureVisionAgent ──▶ executor.run(..., abort) ──▶ 屏幕
                     ▲
                     └── record_action(...) 回写撤销栈；ask_confirmation()/finish()/fail() 回写状态
```

### 10.2 接入点 A：旧 `engine.py`（Qwen Realtime 工具循环，v1.10 形态）

现状（只读梳理）：`engine` 有一个 `threading.Event` `self._abort`，执行 `executor.run(name, run_args, self._abort)`；`_abort.set()` 会让 `WindowsActionExecutor` 抛 `ActionAborted`；`phase` 为 `listening/thinking/planning/executing/...`（v2 可能已变）。`_handle_event` 处理 `conversation.item.input_audio_transcription.*` 等转写事件。

建议接法（最小侵入）：

1. 在 `RealtimeDeckEngine.__init__` 创建 `self.voice = VoiceInteractionState(VoiceHooks(...))`；`start_session` 末尾 `self.voice.start_listening()`；`stop_session` 里 `self._abort.set()` 之外调用 `self.voice.reset()` 或只清 pending。
2. 在用户转写 **final** 到达处（`_update_user_transcript(..., final=True)` 或 typed 入口 `send_user_text`）调用：
   ```python
   fragment = text  # 或累积转写；调用方保证不重复送同一 final（本模块也做了 0.8s 去重）
   d = self.voice.apply(fragment)
   if d.deferred:
       # 可启动/刷新一个 ~350ms 的 flush 定时器；VAD endpoint 时直接 self.voice.flush()
   self._publish_voice(d)
   ```
   VAD `speech_stopped` 时 `d = self.voice.flush()`（非 None 则发布）。
3. Hooks：
   - `on_cancel(reason, d)`：`self._abort.set()`；若新架构在用 `PureVisionAgent`，同时 `agent.request_stop(reason)`（线程安全）。**不要**在 `on_cancel` 里 `await` 或 `pause` 等待；只置位/调度。
   - `on_stop(d)`：`self._abort.set()` 已由 cancel 做；停掉 Realtime 响应/工具调用（v2 可发 `response.cancel` 或让任务循环见 abort 退出）；更新 `phase="stopped"`；`broadcast` 消息。
   - `on_pause(d)`：置 abort 让当前原子动作/规划尽快让出；记录暂停点（`paused=True`）；不要丢任务。`on_resume(d)`：清 abort，从暂停点/重新规划继续；若旧动作已被 abort，走 `planning`。
   - `on_retry(d)`：置 abort；任务文本保留；重新交给 planner（清空旧计划/预测，保留 `task` 与 `instructions`）。
   - `on_correct(c, d)`：见 §10.3。
   - `on_undo(n, actions, d)`：见 §10.4。
   - `on_task(task, d)`：新任务 → 清计划/动作日志/上下文；`task is None` → 等用户下一条指令。
   - `on_instruction(text, d)`：把 `text` 作为**优先级最高的用户补充要求**注入慢脑下一轮上下文（例如拼到 system/user 上下文；可配合 `vision_prompt.format_user_signal("correct"|"interrupt", detail=text)` 的文本风格，但注意这是补充约束而非否定全部旧计划）。
   - `on_confirm(pending, d)`：执行 `pending.data` 描述的高风险动作（或放行等待中的动作）。
   - `on_reject(pending, d)`：放弃该动作，继续规划或停止（`resume_state` 已给）。
4. 发布给 UI（无 TTS）：
   ```python
   async def _publish_voice(self, d):
       if d is None or d.duplicate:
           return
       await self.broadcast(d.to_dict())            # type="voice_decision"
       if d.message:
           await self.broadcast({"type": "assistant_text", "text": d.message})  # 或复用现有事件
       # 可选：d.cue → 轻提示音；绝不做 TTS
   ```
   悬浮窗按 `intent/action/message/stateAfter/task/correction/cue` 显示；`pending.prompt` 可另发事件或放进 `ask_confirmation` 后的状态快照。
5. 状态回写：`begin_planning()` / `begin_acting()` 在引擎进入规划/执行时调用；`finish()` / `fail()` 在任务终态调用；`ask_confirmation(prompt, resume_state=...)` 在“需要用户确认”时调用；`record_action(...)` 在动作成功/完成时调用（见 §10.4）。
6. 与现有按钮/Esc 的关系：停止按钮、Esc×2、fail-safe 必须继续有效——它们可以直接 `_abort.set()` + `voice.cancel_pending_confirmation()`/`voice.reset()`，不要求走语音状态机；语音 `stop` 与按钮 stop 最终汇合到同一取消路径。

### 10.3 纠正（`Correction`）如何落地

- **方向（move）**：`c.direction` 是“应该往哪边移”，`c.offset_px` 是相对增量（默认 1 step = `nudge_step_px` = 40px；`unit=="px"` 时为显式像素数）。建议引擎：
  - 若鼠标/准星正在预览目标（`mouse_move` 后）：把当前 pointer 像素坐标加 `offset_px`（在 grounding 使用的同一坐标系；若与物理坐标不同按屏幕缩放换算），重新 `mouse_move`/走 `FastVisualPointer` 的落点微调；**不要**直接用旧坐标点击。
  - 若刚点击过/点错：`on_cancel("correct")` 已让当前动作停下；按 `c` 重新定位。若平台支持撤销点击结果（例如刚打开了错误窗口），可结合 `on_undo`/补偿；是否撤销由引擎判断。
  - “太靠右了/偏右了/右多了” 已解析为反方向（left），引擎无需再做符号翻转。
- **目标（target）**：`c.target` 是新的目标描述（`设置`、`右边那个`、`这个按钮`…）；`c.rejected_target` 是旧错误目标。建议：
  - 把 `target` 作为新的 grounding 指令（“点击/选择：{target}”），丢弃旧候选/旧点击点；若 `target` 是 `这个/那个`，应基于最新帧重新取候选并请用户/慢脑确认（不要复用旧坐标）。
  - `c.target is None` 时仅知道“不是 {rejected_target}”：重新 ground 并排除该候选/区域；必要时 `ask_confirmation`。
  - `c.target` 里含方位词（`右边那个`）时，可传给快眼作为目标描述（或本地 grounding 的方位约束）。
- **泛化（generic）**：`不对/点错了/错了` → 建议取消当前动作（已触发）、复核最近一步：刷新帧 → 重新定位/重试一次；若属于已执行的点击，结合 `undo_stack` 考虑撤销（`on_undo` 的补偿策略）；避免机械重复同一动作。
- **`on_correct` 的时序**：`acting` 时已先 `on_cancel("correct")`；回调里应确保旧动作不会再发出输入（检查 generation/abort），再把纠正写入规划上下文并触发 `begin_planning()`。
- **待确认语境**：`on_reject` 已触发；`on_correct` 只在具体纠正时额外触发；引擎应丢弃待确认动作再按纠正处理。
- **`paused` 语境**：`on_correct` 立即调用但状态保持 `paused`；引擎可先记录新 target/offset，等 `on_resume` 后重新规划/微调。

### 10.4 撤销（undo）与 `record_action`

`on_undo(count, actions, d)` 的 `actions` 是引擎自己通过 `record_action` 存进去的对象（最近优先）。建议：

- 动作完成后记录足够信息以支持补偿，例如：
  ```python
  engine.voice.record_action({
      "kind": "click", "target": "保存按钮", "x": ..., "y": ...,
      "frame_seq": ..., "undo": "none" | "ctrl_z" | "reopen" | "custom",
  })
  ```
  `undo_stack` 只是记录，**不自动执行撤销**；补偿语义由引擎定义（`Ctrl+Z`、点界面“撤销/返回/关闭”、恢复剪贴板、关闭新建窗口等）。
- 建议补偿顺序：`stop` 当前动作（`on_cancel("undo")` 已做）→ 取 `actions` 中最近的可撤销项 → 执行补偿（可复用 `executor` 的 `press_key("ctrl+z")` 等，或交给 `PureVisionAgent.request_undo()` 的占位后由上层补偿）→ 若还有剩余 `count` 继续；失败则 `fail(...)` 或提示用户。
- 不支持补偿的动作（如已经提交的不可逆操作）不要 `record_action(..., undoable=True)`；`undoable=False` 只更新 `last_action`。`undo` 时如果栈空会 no-op 并提示“没有可以撤销的操作”。
- 注意：**新任务/改口/清空任务会清空撤销栈**（避免“改口后撤销”误撤上一任务的输入）；`start_listening()`/`reset()` 也清空；`stopped/finished/error` 保留栈，所以“任务完成后撤销”可用。

### 10.5 线程 / 异步 / 竞态

- `VoiceInteractionState` 无线程锁：**所有方法在同一事件循环/线程里调用**。ASR 回调若在别的线程，用 `loop.call_soon_threadsafe(state.apply, text)` 投递。
- Hooks 在 `apply/flush/submit` 的调用栈里同步执行：`on_cancel` 只置事件/调度；不要在 hook 里 `await`、`time.sleep`、长时间 IO，否则会阻塞语音解析。
- **取消的幂等与代次（generation）**：`on_cancel` 后引擎可能有一个正在执行的 `executor.run` 线程；`ActionAborted` 是正常路径。建议给每个任务/动作一个 `task_id/epoch`，旧动作返回的结果若 epoch 已过期则丢弃，避免“停止后旧动作结果覆盖新任务”。
- **迟到事件**：`stop` 后到达的 ASR final（如之前语音的尾巴）可能被当成新 continue 任务！建议：在 stopped 后把 `apply` 限制为只接受 `stop`/`new_task`/`continue` 等——本模块会在 `stopped` 下把普通 `continue` 当作“新任务”启动（设计如此：用户说新任务即可继续）。若担心残留语音，可在 `stop` 后的短窗口（如 300~500ms）忽略非显式新任务的转写，或在 `on_stop` 清空 ASR 缓冲/标记。
- **`on_stop` 后不要重复 `on_cancel`**：`stop` 的 cancel 已触发；`on_stop` 仅做清理/显示。
- **`ephemeral` 重复**：确认后引擎执行待确认动作；若用户又快速说同一句“对”，0.8s 内被去重（不会重复执行）；0.8s 后没有 pending 只是 ack，不触发 `on_confirm`。
- **状态回写竞态**：`begin_acting()` 在 `paused`/`waiting_confirmation` 时返回 `False`；引擎在 `on_pause` 后不要强行调用 `begin_acting`，等 `on_resume` 再切。`begin_planning()` 会清待确认；若引擎自己取消待确认请用 `cancel_pending_confirmation()`。
- **长度/性能**：纯规则解析是 O(规则数 × 文本长度)，正常一句 < 1ms 量级（见测试总耗时），无需异步化；可在 `apply` 前把 ASR 文本限长（例如 200 字）防异常长输入——超长文本会落入 continue 作为任务，由慢脑处理。

### 10.6 与 `PureVisionAgent` / `vision_prompt` 的映射（v2 快慢双模型）

`vision_policy.PureVisionAgent` 已有 `request_stop(reason)`、`request_undo()`（占位）、`reset_interrupts()`；`vision_prompt.format_user_signal(kind, detail=...)` 支持 `interrupt/stop/undo/correct/confirm/new_task`。建议：

| `VoiceDecision` | Agent / prompt 动作 |
|---|---|
| `stop` | `agent.request_stop("stop")`（若正在 `run`，返回 `cancelled`）；`format_user_signal("stop")`；`on_stop` 后不再调度新规划。 |
| `pause` | `agent.request_stop("barge_in")` 让当前 `run` 在安全边界返回 `cancelled`；引擎保存“暂停点”（已完成 `steps`、当前 target）；不要 `format_user_signal("stop")`（不是放弃）。`resume` 时用新 `run` 从暂停点/新计划继续，并把“用户暂停后恢复”作为上下文。 |
| `resume` | 清 `_abort`/`reset_interrupts()`（仅当引擎确认旧 run 已退出），从暂停点重新进 planning；或恢复被暂停的 `run`（若实现支持）。 |
| `retry` | `agent.request_stop("retry")`；清旧计划/预测，保留 task+instructions；重新 `run`。 |
| `correct` | `agent.request_stop("correct")`（acting）；把 `format_user_signal("correct"/"interrupt", detail=原话或目标描述)` 注入慢脑/planner；方向纠正可直接走 preview 微调；目标纠正把 `target` 作为新的 target 描述。 |
| `undo` | `agent.request_stop("undo")` 或 `agent.request_undo()`（占位，返回 `undo_requested`）；然后由引擎按 `on_undo(count, actions)` 做补偿（§10.4）。`format_user_signal("undo")` 也提醒慢脑。 |
| `confirm` | 若确认的是 `ask_user`/`needs_clarification` 的待选项：把选择作为补充信息送入慢脑；若是 `request_confirm` 高风险动作：放行 `pending.data`。`format_user_signal("confirm")`。 |
| `new_task` | `agent.request_stop("barge_in")`/取消旧任务；`agent.reset_interrupts()`；以新 `task` 重新 `run`；`format_user_signal("new_task", detail=task)`。 |
| `continue`（instruction） | 不取消当前 run（除非引擎认为需要让慢脑重新读约束）；把 `detail` 作为最高优先级用户约束注入下一轮慢脑上下文；`format_user_signal("correct", detail=text)` 或直接拼入 user 文本。 |
| `confirm`（ack）/`duplicate`/`deferred`/`noop` | 不改 Agent 状态；只显示/忽略。 |

`format_user_signal` 没有 `pause/resume/retry` 专门文案：可用 `interrupt` + `detail` 或由 engine 自行拼一句；本模块不强制依赖 `vision_prompt`（仅建议）。

### 10.7 `pending confirmation` 对接

- 何时 `ask_confirmation`：高风险/不可逆动作（删除、覆盖、提交、付款、关闭未保存内容）、低置信度 grounding 需要用户点头、`ask_user` 多选一。调用 `ask_confirmation(prompt, resume_state="acting"|"planning", data={"action": ...})`。
- `pending.data` 由引擎定义（例如待执行动作的 `Action`/回调）；`on_confirm` 里执行它，`on_reject` 里丢弃它。
- 用户语音答复：
  - `对/是的/好的/就是这个/确定/嗯/继续/点它/应该是这个/不对，就是这个` → confirm；恢复 `resume_state`。
  - `不对/不是/不行/不可以/不是那个/不要/别/不对，往右一点` → reject（具体纠正同时 `on_correct`）；回 `planning`。
  - `算了/停/取消/不要了` → stop（清待确认；不触发 `on_reject`）。
  - `不要保存` → 拒绝 + `on_instruction("不要保存")`。
  - `重试/撤销/改口…` → 对应意图，清待确认。
- 超时/UI 取消：`cancel_pending_confirmation()`；不要在超时后直接调用 `on_confirm`/`on_reject`。
- 待确认期间**暂停**：`pause` 保留 pending；`resume` 回到 `waiting_confirmation`；暂停中 `对` 只 ack，`继续` 才是 resume。这样用户可以说“等一下……好，继续……对”而不会误确认。
- 待确认期间收到其它较长任务句（如“先别管这个，把窗口最大化”）：按“拒绝 pending + 补充指令”处理（`on_reject` + `on_instruction`，回 planning）；它不会自动变成 new_task。若要换任务，用户应说“改口/重新开始/换个任务”。

---

## 11. 后续替换为 LLM 分类器

### 11.1 已留接口

`VoiceInteractionState(parser=...)` 可注入自定义解析器，签名为：

```python
def parser(text: str, context: ParseContext) -> IntentResult: ...
```

- `text`：控制器拼接/归一化后的待解析文本（碎片合并已由控制器完成；给 LLM 的通常是原始中文，`parse_intent` 默认使用原文）。若不需要控制器拼碎片，可自行在 parser 内处理；但**缓冲/stop-pause 立即优先/去重是控制器的职责**，LLM 不参与。
- `context`：`ParseContext(pending_confirmation: bool, state: str, has_last_action: bool, current_task: str | None)`；LLM 分类器应至少使用 `pending_confirmation` / `state` / `current_task` 做语境消歧。
- 返回 `IntentResult`（字段见 §4）；必须带 `intent`、`confidence`、`raw_text`、`normalized_text`、`rule`；`correction` 用 `Correction`；`task_text` 用于 new_task/continue；`undo_count` 用于 undo；`incomplete` 只对“可能被切成多片”的半句置 True（LLM 分类器一般不需要）。
- 返回非 `IntentResult` 会抛 `TypeError`（便于集成测试发现接口错误）。
- 现有 168 个测试中，`PluggableClassifierTests` 覆盖了“自定义 parser 收到 pending/state、返回 IntentResult 后状态机正确执行”和“默认使用规则解析”。

### 11.2 推荐：规则优先 + LLM 兜底（混合分类器）

规则对 stop/pause/confirm/方向/目标/否定守卫是确定且低延迟的；LLM 只处理规则拿不准的开放语义（例如“先别急着保存，那个按钮再往右挪挪看”之类）。建议混合策略：

```python
from voice_intents import Intent, IntentResult, ParseContext, parse_intent, normalize_text

class HybridIntentParser:
    """规则优先；仅低置信/默认 continue 时才问 LLM；任何超时/异常回退规则结果。"""
    def __init__(self, llm_classify, *, timeout_s=0.8, rule_confidence_floor=0.6):
        self.llm_classify = llm_classify   # (text, ctx) -> dict | None；内部带超时/重试
        self.timeout_s = timeout_s
        self.rule_confidence_floor = rule_confidence_floor

    def __call__(self, text: str, ctx: ParseContext) -> IntentResult:
        ruled = parse_intent(text, context=ctx)
        # 1) 紧急/守卫/明确控制词：规则结果直接生效，不问 LLM（安全、低延迟）
        if ruled.intent in {Intent.STOP, Intent.PAUSE, Intent.RESUME, Intent.CONFIRM, Intent.UNDO, Intent.RETRY}:
            return ruled
        if ruled.rule in {"new_task.trigger", "new_task.redirect", "resume.negative_stop_guard"}:
            return ruled
        if ruled.intent == Intent.CORRECT and ruled.confidence >= 0.9:
            return ruled
        # 2) 低置信/默认 continue：让 LLM 结合语境判断是否其实是 correct/new_task/confirm
        if ruled.intent == Intent.CONTINUE and ruled.confidence >= self.rule_confidence_floor and not ruled.negated:
            return ruled
        try:
            raw = self.llm_classify(text, ctx)       # 返回校验过的 dict，或 None 表示“维持规则结果”
        except Exception:
            return ruled
        if not raw:
            return ruled
        # 3) 只允许 LLM 在“非紧急意图”里改判；映射到 IntentResult 并做最低限度校验
        allowed = {Intent.CORRECT, Intent.CONFIRM, Intent.NEW_TASK, Intent.CONTINUE}
        intent = Intent(raw["intent"])
        if intent not in allowed:
            return ruled
        return IntentResult(
            intent=intent, confidence=float(raw.get("confidence", 0.7)),
            raw_text=text, normalized_text=normalize_text(text),
            rule="llm.fallback", reason=str(raw.get("reason", "")),
            task_text=raw.get("task_text"), correction=...,  # 见 §11.3 校验
            incomplete=False,
        )
```

要点：

1. **紧急意图规则优先**：`stop/pause` 绝不由 LLM 决定；`confirm` 只在规则确认/待确认语境里由规则判定；避免 LLM 把“不要停”判 stop。
2. **LLM 兜底范围收窄**：只允许在 `correct / confirm / new_task / continue` 里改判；`stop/pause/resume/retry/undo` 保留规则结果（或至少 `stop/pause` 必须规则命中）。
3. **待确认语境**：把 `ctx.pending_confirmation` 与 `ctx.state` 写进 prompt；要求“短应答优先按确认/拒绝解释”；但“不对/不是/算了/停”等仍由规则先行。
4. **负例进 prompt**：`不要保存`、`不要点那个，点这个`、`取消勾选`、`撤回消息`、`太靠右了` 等作为 few-shot，明确“否定约束不是取消”。
5. **超时/异常回退规则结果**；LLM 调用离线或异步预分类（在 ASR final 后并发做，不能阻塞 stop/pause 的立即取消）。
6. **输出校验**：只接受白名单 intent；`Correction` 按 kind 校验必填字段（move 要有合法 direction；target 至少 target/rejected 之一）；`task_text` 限长；`undo_count` 取 1..20；`raw_text` 与 `normalized_text` 用传入文本重写；`rule` 统一加 `llm.` 前缀；`incomplete` 置 False（LLM 不参与碎片缓冲判断）。
7. **评测/灰度**：记录 `rule` vs `llm` 分歧样本，离线对比人工标注；可设 `llm_enabled` 开关与按意图白名单；LLM 不可用时零回归（纯规则路径即当前 168 测试）。
8. **不要**让 LLM 直接触发 hooks/改状态：它只返回 `IntentResult`，优先级/状态迁移/取消/撤销栈仍由控制器执行。

### 11.3 LLM 输出 schema 建议

```json
{
  "intent": "correct | confirm | new_task | continue | stop | pause | resume | retry | undo",
  "confidence": 0.0,
  "task_text": "仅 new_task / continue：任务或补充指令文本",
  "correction": {
    "kind": "move | target | generic",
    "direction": "left | right | up | down",
    "amount": 1,
    "unit": "step | px",
    "target": "应该是的目标文本",
    "rejected_target": "不要的目标文本"
  },
  "undo_count": 1,
  "reason": "一句话理由（写入日志，不播报）"
}
```

分类器 prompt 应注入：当前 `state`、`task`、`pending_confirmation`（及 prompt/data 脱敏摘要）、最近 2~3 条用户/助手文本、当前 `last_action` 摘要（不含隐私截图内容）；明确“只输出 JSON，不输出解释/不调用工具”。`parse_intent` 的规则输出可直接作为 few-shot/对照。

---

## 12. 测试与验证

- 运行（`luozi/` 下）：`.venv\Scripts\python.exe -m unittest discover -s tests -p "test_voice_intents.py"` → **168 个测试方法全部通过**（`OK`），其中 `subTest` 子用例 600 个；纯规则、无网络、无音频、无第三方依赖。
- 测试结构：
  - `NormalizationTests`、`StopIntentTests`、`PauseResumeTests`、`RetryUndoTests`、`NewTaskTests`、`ConfirmTests`、`DirectionCorrectionTests`、`TargetAndGenericCorrectionTests`、`TaskAndNoiseTests`：纯函数意图解析与边界。
  - `StateMachineBasicsTests`、`StopPauseResumeFlowTests`、`CorrectionFlowTests`、`UndoRetryNewTaskFlowTests`、`ContinueInstructionTests`、`ConfirmationFlowTests`、`FragmentAndPriorityTests`：状态迁移、hooks、待确认、撤销栈、碎片拼接、去重、过期缓冲。
  - `HookAndIntegrationTests`、`PluggableClassifierTests`：取消回调顺序、hook 异常隔离、`on_state_change`、`to_dict` JSON、`record_action`、自定义 parser。
- 手工冒烟（可读输出）：
  ```powershell
  .venv\Scripts\python.exe voice_intents.py "打开记事本" "往右一点" "停" "重试" "改口，打开设置"
  # 或无参数从 stdin 逐行读，输出每步 VoiceDecision JSON（type=voice_decision）
  ```
- 边界用例数值/规则见 §5；规则 id 可在 `IntentResult.rule` 断言（测试中大量使用）。

---

## 13. 文件清单 / 变更边界

- 新增：`luozi/voice_intents.py`（约 2.1k 行，纯标准库；`python -m py_compile` 通过）。
- 新增：`luozi/tests/test_voice_intents.py`（`unittest`；不依赖 pytest）。
- 新增：`luozi/docs/VOICE_INTERACTION.md`（本文）。
- **未修改**：`engine.py`、`qwen_client.py`、`executor.py`、`overlay.py`、`vision_policy.py` 等其它文件；未安装任何包。

---

## 14. 已知局限与后续

**规则解析的边界（有意保守，宁可 continue 交给慢脑，也不误触发取消/停止）**：

1. 仅覆盖普通话常见短指令与主流句式；方言、口吃、严重 ASR 同音错误（“往右”被转成“王友”）无法识别，会落入 continue 或 ignore。后续 LLM 分类器可缓解（§11）。
2. `不是...` 两段式依赖句式完整性：`不是那个`（无新目标）→ target 仅 `rejected_target`，需要引擎重新定位；`不是那个往右一点` 这类无标点混合句可能被当成目标 `rejected="那个往右一点"`；建议用户分开说“不是那个，往右一点”（有逗号时 compact 后仍可能拼成 `不是那个往右一点` → 方向引导只识别“不是”后直接跟方向，所以 `不是那个往右一点` 目前不是 move；见 §4.6 的引导词表）。可后续增强为“先否定旧目标 + 再方向”的组合 Correction。
3. 对角线方向（`往右下一点`、`左上`）未单独解析，会落入 continue；`offset_px` 目前只有单轴。可扩展为组合方向（同时给 dx/dy）。
4. 方向幅度只认“一点/一些/一下/N像素/中文数字”；“多一点/少一点/一半/再大点/挪两个格”不支持。
5. “太靠右了一点/往右太多了/偏右一点”等语气极近的句子按固定词表：`偏右一点` 视为“往右”指令、`偏右了` 视为“太靠右”反方向；极端口语可能歧义。
6. `不要保存算了` 按 stop（句尾“算了”）；`不要保存，但也不要关闭` 等复杂否定组合会整体作为 continue 约束原文交给慢脑，不拆成多意图。
7. `改成打开设置` / `换成…` 不直接判 `new_task`（可能是在纠正目标/步骤），会作为 continue 补充指令；明确换任务请说“改口/换个任务/重新开始”。
8. `嗯嗯嗯` 被词表判为强确认（`嗯嗯`+`嗯`），单独无待确认时是 ack；非弱语气词。`嗯` 单独有待确认时是弱确认（会缓冲等下一片或 flush）。
9. 分句 stop/pause 以标点/空白切分；ASR 完全不落标点时，只有“算了”开头/句尾等少数模式能识别为 stop；`打开设置然后取消` 不会 stop（作为任务句）。
10. `pending` 期间的普通任务句不会自动变成 `new_task`，而是“拒绝 + 补充指令”；若用户想直接换任务，用“改口/重新开始”。
11. 去重基于 0.8s 内相同归一化文本 + 同意图；连续快速说两次完全相同的“撤销/重试”不受影响（不去重），但两次相同的“往右一点”/“改口…”在 0.8s 内只生效一次（想连续微调用“再往右一点”）。
12. 旧 `engine.py` / 新 `PureVisionAgent` 尚未真正接线（见 §10）；本模块不验证真实麦克风/模型延迟；端到端体验需集成后在 `ui_gallery` / 真机上测。
13. 未做敏感操作确认策略（哪些动作必须 `ask_confirmation` 由引擎/策略决定）；本模块只提供机制。
14. 未做语音声纹/说话人识别：环境里其他人说话也会被当作指令；集成层可用 VAD/快捷键/唤醒开关过滤。

**建议的下一步（按优先级）**：

- 接入（P0）：engine 的转写 final → `apply`/`flush`；hooks → `_abort`/`agent.request_stop`；`on_correction` → 快眼微调/重定位；语音 stop/pause 与按钮/Esc 汇合；`record_action` 与 undo 补偿落地；overlay 显示 `message`/`cue`（不 TTS）。
- 增强（P1）：组合纠正（否定旧目标 + 方向/新目标）；对角线方向；LLM 混合分类器（规则优先 + 超时回退）；真实 ASR 碎片回放集与评测指标（打断延迟、误触发 stop 率、确认误判率、纠正恢复率）。
- 可靠性（P1）：stop 后迟到语音的短窗口抑制、generation/epoch 防旧动作回写、待确认超时 UI、`on_cancel` 幂等。

---

## 15. 交接清单（给集成方 / lead）

1. 在 engine（或新控制循环）实例化一个 `VoiceInteractionState`，传入 hooks；`start_session` 调 `start_listening()`；`stop_session`/关闭时 `reset()`（或至少 `cancel_pending_confirmation()` + 清缓冲）。
2. 转写 final：`d = voice.apply(text)`；`deferred` 时在 VAD endpoint / ~350ms 定时器调 `voice.flush()`；typed 输入直接用 `voice.submit(text)`。把 `d.to_dict()` 广播给 UI（或至少 `d.message`），不播 TTS；`d.cue` 可选轻音。
3. Hooks：`on_cancel → _abort.set() + agent.request_stop(reason)`；`on_pause/on_resume/on_retry/on_undo/on_correct/on_task/on_instruction` 按 §10 落地；`on_confirm/on_reject` 接 pending；`on_cue` 可选。
4. 生命周期回写：规划开始 `begin_planning()`、执行开始 `begin_acting()`、完成 `finish(summary)`、失败 `fail(err)`、需确认 `ask_confirmation(prompt, resume_state=..., data=...)`、动作后 `record_action(action, undoable=...)`。
5. 同步更新 `vision_policy` / `vision_prompt` 的 `format_user_signal` 注入与 undo 补偿；在 `ui_gallery` 上做真实端到端（打断、暂停继续、纠偏、改口、撤销、确认/拒绝）并记录延迟与误触发。
6. 不要改坏旧停止路径（按钮、Esc×2、fail-safe）；它们与语音 stop 汇合即可。不新增 TTS/语音播报。

---

## 16. 变更记录

- 2026-12-17：v2.0.0-dev 初版实现：`voice_intents.py`（规则解析 + `VoiceInteractionState` + hooks + 碎片/去重 + 可插拔 parser）、`tests/test_voice_intents.py`（168 个 unittest 方法 / 600 个 subTest，全绿）、`docs/VOICE_INTERACTION.md`（本文）。

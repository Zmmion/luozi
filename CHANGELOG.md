# Changelog

## v0.6.1-snapshot — 2026-12-17 — 实时自检监控 + 语义纠错（不再错了还执行到底）

- **问题**：动作失败/画面未变化/点错按钮/打开错应用后，实时模型仍可能按原计划一路执行到底；仅靠 `finish` 门控太晚，且“画面变了”不等于“做对了”。
- **确定性自检 `action_monitor.py`**：每个工具结果进入 `ActionMonitor.observe()`；识别 `ok=false`、视觉动作未验证/无变化、重复点击拦截、错应用、`finish` 被拒。异常时产生中文「自检监控提示」并计入有限纠错预算（`LUOZI_RECOVERY_MAX` 默认 2）；未恢复前不允许成功 `finish`；预算耗尽后 `_apply_tool` 阻止继续动作，只允许 `ask_user` / `finish(success=false)`（`recovery_exhausted`）；新用户回合 `reset_turn()` 复位。
- **语义审查 `action_critic.py`**：默认开启（`LUOZI_ACTION_CRITIC=0` 可关）。对 `verified=true` 的视觉动作（click/drag/scroll/type_text/press_key），把动作前/后截图 + 用户目标 + 动作/结果交给 `qwen3.8-omni-flash` 做严格 JSON 审查（`wrong`/`uncertain` 视为可疑）；异常/超时/坏 JSON 全部 fail-open，不阻断任务、不泄露 API Key。真实 smoke：目标是“打开记事本并输入 hello”但截图仍在助手/浏览器界面，判为 `wrong`（confidence 0.95，约 3.7s），并给出改用 Win+R `notepad` 的纠正建议；0.95 wrong 触发反思提示（单次真实调用约3.9s，无普通 `request_response`）。
- **引擎接入 `engine.py`**：`_handle_tool_calls` 对每个动作执行 `observe + ActionCritic`；发现异常时**不直接 `request_response()` 让模型续跑**，而是 `send_text(自检监控提示)` 要求先复盘最新截图、禁止原样重复失败动作/目标/坐标、换策略纠正、每步重验、无法确认则 `ask_user` 或 `finish(false)`；修正后动作被画面验证 → `recovered` 并恢复；`finish` 被拒也触发自检；`finish` 成功后清除 pending；fallback planner 路径同样观察、在结果 note 附加自检提示，并把 `planner_guidance()` 注入 planner 上下文；广播 transcript「【自我纠错】…」、reflection 事件、`self_check` action（现有 dashboard 实时对话/事件区可见）。
- **边界**：语义审查为模型判断，仍可能误判/漏判；默认增加每次视觉动作约 1–4s 延迟与少量 token；`uncertain` 也会触发反思；不是万能 oracle。高风险任务仍需用户盯着。
- **测试**：新增 `tests/test_action_monitor.py` 63、`tests/test_action_critic.py` 65、`tests/test_self_correction_integration.py` 12；全仓 **994 tests OK（3 skipped）**；真实 ActionCritic smoke 通过；既有 919 tests 不回归。

## v0.6-snapshot — 2026-12-17 — 长文本对话 + 长文本写入 + 结构化系统工具

- **长文本对话面板**：新增独立文本模型通道 `chat_brain.py`（`qwen3.8-omni-flash` / Chat Completions，SSE 流式，`max_tokens=4096`、`enable_thinking=false`）；不依赖实时语音监听；聊天记录本地 JSON 持久化（约 60000 字符上限裁剪最旧对话对），支持复制、停止生成、清空/新对话；真实接口实测 984 字中文回答流式完成 13.2s（单次开发实测）。
- **长文本写入当前窗口**：`POST /api/chat/insert` + 前端「插入当前窗口」；默认 2.5s 后通过剪贴板粘贴到当前前台窗口，保留中文/长文本并恢复原剪贴板；`engine.insert_text_to_active()` 记录 action/广播。
- **结构化系统工具** `system_tools.py` + `/api/system/*`：列出窗口、切换窗口、读/写剪贴板、读取当前窗口文字（Windows UIA，懒加载/超时/不可用降级/密码框跳过）、打开 http(s) 链接；显式系统指令快速路由 `try_structured_command()`，无需启动实时语音；当前主要是明确指令/接口使用，尚未全部接入实时模型原生工具调用（下一阶段）。
- **前端**：控制台新增「长文本对话」通栏面板（NDJSON 流式渲染、历史恢复、字符计数、自动滚动、停止生成、两步清空、复制、插入当前窗口、错误/重试/忙状态）；保留全部原 44 个 DOM id 与实时语音逻辑（`static/app.js` 未改）。
- **测试**：新增 chat 57 + system tools 120 + v0.6 集成 17 + UI 契约 17；全仓 **854 tests OK（3 skipped）**；真实接口短/长文本流式测试通过；只读系统端点 smoke 通过（窗口/剪贴板/UIA）。
- **边界**：长文本通道不自动读取屏幕/文档、无文件上传/联网检索/长期记忆；UIA 在 Chromium/自绘界面文字有限且不读密码框；插入需要 2.5s 内聚焦目标输入框；模糊/复合系统指令仍走实时模型；混合感知/按软件技能/长期记忆在下一阶段（v0.7 方向，未发布）。

## v0.5-snapshot — 2026-12-17 — 版本号重置为 0.5 快照版（正式版目标 1.0）

- 版本策略：对外版本从内部迭代号 `2.3.1-dev` 统一改为 **0.5-snapshot（快照版）**；正式版目标 **1.0**。此前 `2.x-dev` 记录保留在本文历史中，仅作开发记录，不再作为当前发布版本。
- 同步更新：`VERSION`、README/INSTALL/使用说明/GIT_WORKFLOW、`install.ps1`、桌面版本目录与快捷方式、安装包/源码包/bundle/校验值、Git 标签与 GitHub Release。
- 代号变更：本快照起安装包/桌面目录统一命名 `v0.5-snapshot`；功能与代码与上一版一致（API-only、Luozi 品牌统一、643 tests OK）。

## v2.3.1-dev 品牌统一 — 2026-12-17 — Freefall Realtime Deck → Luozi（落子）

- 用户确认：项目是独立自研实现，不是 Freefall fork；将自用品牌从早期代号 **Freefall Realtime Deck** 统一改为 **Luozi（落子）**。
- 代码/产品品牌：`capture.py`、`engine.py`、`grounding.py`、`qwen_client.py` SYSTEM_INSTRUCTIONS 改为 Luozi；测试靶场/窗口标题改为 `Luozi`/`LUOZI`。
- 环境变量/路径：`FREEFALL_DECK_URL` → `LUOZI_BACKEND_URL`；`FREEFALL_DECK_TEST_AUDIO` → `LUOZI_TEST_AUDIO_FILE`；临时目录 `FreefallDeck` → `Luozi`；`freefall_deck_*` 临时文件 → `luozi_*`；overlay 状态目录 `FreefallDeck` → `Luozi`。
- `LICENSE` 版权行：`Freefall Realtime Deck contributors` → `Luozi contributors`（如要写你的法定姓名/组织，可直接替换）。
- 删除外项目补丁 `patches/freefall-qwen-adapter.patch`；`.gitignore`/打包脚本移除 `research/freefall-src` 条目（参考克隆已不存在）。
- README 第7节改为“外部参考与来源说明”：明确 **Luozi 是独立自研，不是 Freefall fork、不含其源码**；保留对 Skydive/Freefall 外部项目的致谢/调研引用（仅归档说明，不再宣称保存源码快照）；`docs/RESEARCH_SKYDIVE.md` 顶部补充归档说明。
- 验证：全仓 **643 tests OK（2 skipped）**；`use-api.cmd` 重启后 overlay「落子 Luozi」/dashboard/health 正常；旧品牌自用字符串在代码/配置中为 0，仅历史 CHANGELOG 与外部调研/致谢保留 Freefall 作为外部项目名。

## v2.3.1-dev API-only 清理 — 2026-12-17

- 用户确认**不再使用本地快眼模型，始终使用 API**；本地模型/权重、wheels、CUDA/torch 依赖此前已丢失，不恢复并清除残留。
- 删除本地模型相关入口/脚本：`use-local.cmd`、`requirements-grounding.txt`、`research/grounding/download_model.py`、`fetch_wheels.py`、`run_ablation.py`、`run_grounding_eval.py`。
- `tools/switch_grounder.ps1` 改为 API-only（仅接受 `api`，写入项目/共享 `grounder_mode.txt=api` 并重启）；桌面 `落子 本地快眼.lnk` 与 14 个桌面版本中的本地模式脚本/模型 Junction 已清理（共移除 81 个文件 + 14 个失效 Junction）。
- 文档更新：README/INSTALL/SECURITY/GIT_WORKFLOW/使用说明/GROUNDER_MODES/GROUNDING_MODELS/desktop_release_note 明确 **API-only**；历史本地模式章节仅作研究归档。
- 保留 `grounding/hf_grounder.py` 等休眠代码与契约测试（不加载、不运行、无依赖）；API 模式不受影响。若以后要连代码/测试一起删，可另行处理。
- 验证：API 服务 `phase=idle, grounderMode=api, grounderReady=True`；overlay 窗口「落子 Luozi」可见；dashboard HTTP 200、`/api/health` `ok=true, hasKey=true`；全仓 **643 tests OK（2 skipped）**。
- `research/freefall-src`（外部参考克隆）未下载；仅研究参考，非运行所需。

## v2.3.1-dev 恢复补充 — 2026-12-17 — requests 依赖 + 合成基准 LF 输出

- 环境更新后工作区部分丢失：从桌面完整 bundle（`v2.3.1-dev`）恢复全部 231 个跟踪文件与 2 个提交；`.venv` 与 `research/grounding/{models,wheels}`、`research/freefall-src` 等未跟踪大文件需重建/重下。
- `requirements.txt` 补上 `requests>=2.31`：API grounder 与 `action_planner.py` 都依赖 requests；此前新 venv 未安装导致 `test_action_planner` 导入失败、2 个 API keepalive 测试被 skip。
- `experiments/make_synth_benchmark.py` 写 `ground_truth.json` / `README.md` 时强制 `newline="\\n"`，避免 `.gitattributes` 的 LF 规则与 Windows 默认 CRLF 造成逐字节比较失败。
- 恢复后重建 API venv（仅 `requirements.txt`，不含本地 CUDA/torch/模型）；全仓 **643 tests OK（2 skipped）**。安装包/源码包/bundle/Release 同步重建（requests 已含）。

## v2.3.1-dev — 2026-12-17 — 修复强制规划器 HTTP400（工具 schema 格式）+ 悬浮窗误选/误启动保护

### 用户说“分析错误修复”时的真实错误

`/api/status`：

- `fallbackPlanner: {used:1, ok:0, failed:1, last:{error:"fallback planner HTTP 400: 'function' is a required property, expected an object - 'tools.0'"}}`
- `lastError` 同上；用户追问“为什么错误？”时助手却回答“API Key 未注入”——**是错误归因**：API key 正常（grounder/规划器都可调用），实际是工具 schema 格式不兼容。

### 根因

1. **Realtime 与 Chat Completions 的 tool schema 格式不同**：
   - `vision_prompt.TOOLS` 给 Realtime 的是扁平格式 `{"type":"function","name":...,"description":...,"parameters":...}`；
   - 离线 `qwen3.8-omni-flash` Chat Completions 要求嵌套 `{"type":"function","function":{"name":...,"description":...,"parameters":...}}`；
   - v2.3.0 直接把扁平 TOOLS 发给 `/chat/completions` → HTTP 400 `'function' is a required property ... tools.0`；之前手工接口验证用的是嵌套工具，没覆盖真实 `vision_prompt.TOOLS`，所以上线后回退一触发就失败。
2. **回退规划器会误选落子自己的悬浮窗**：真实失败会话中规划器输出 `visual_click` 目标“屏幕右上角深色弹窗底部左侧的红色按钮，文字为‘停止/关闭’类提示”——那是 Luozi 自身悬浮窗/错误面板，不是任务目标。
3. **`_expected_launch_app` 过度兜底**：用户说“打开Deep Sleep”时，只要 target 没写别的 app 名字，任意不带 app 名的控件（如红色停止按钮）都会被当作“启动 DeepSeek”，从而被系统启动器劫持成打开 DeepSeek；会掩盖规划器错误/点错风险。

### 修复

- **`action_planner.normalize_tools()`**：把 Realtime 扁平工具转换为 Chat Completions 嵌套格式；已嵌套的原样通过；无效项忽略；`plan_action` 发送转换后的 tools。
- **`_expected_launch_app` 收紧**：用户有启动动词但 target 不含应用名时，只有 target 明确是“图标/快捷方式/应用/程序”（或含桌面/任务栏等定位）才视作启动；普通按钮（尤其弹窗停止/关闭按钮）不再被劫持为启动应用。
- **悬浮窗保护（三层）**：
  1. 规划器 system prompt 明确忽略落子自己的悬浮窗/右上角深色错误弹窗/红色“停止/关闭”按钮；
  2. 回退上下文加入同样提醒；
  3. 引擎 `_is_overlay_control_target` 拒绝 `visual_click/visual_move` 指向悬浮窗/停止/错误弹窗的计划并广播错误，不执行。
- **验证**：
  - 新增 `test_realtime_flat_tools_are_normalized_for_chat_completions`（真实扁平 schema→嵌套→payload 断言）；
  - 新增 `test_fallback_refuses_planner_targeting_luozi_overlay` 与 `_expected_launch_app` 弹窗目标不误判断言；
  - 用**真实 `vision_prompt.TOOLS` + 当前截图**重新调用真实 API：**200，2.28s**，返回 `visual_click(target="桌面第一行第五个 DeepSeek 图标…")`；不再 HTTP400；
  - 真机回退端到端（`_work/test_fallback_e2e.py`，真实规划器+真实系统启动器）：`fallbackPlanner.used=1, ok=1, failed=0`；规划 `visual_click` → 系统启动器确认前台 DeepSeek Harness→已把执行结果通知实时模型；`lastError=None`；
  - 真实服务两轮“打开DeepSeek→打开Deep Sleep”：第二轮模型这次选择澄清提问（“你是想打开 DeepSeek 吗？…”），未触发回退，属正常澄清；
  - 全仓 **643 tests OK（2 skipped）**（engine29 + action_planner8）。

### 仍存在/限制

- 强制规划器仍可能把“开始菜单按钮”当作打开应用的路径（实测一次 target=任务栏开始按钮）；因其带“任务栏”定位且用户是打开应用，系统启动器会直接打开目标应用并验证前台窗口，结果正确且更快；但这是启动优化，不是逐字执行规划器的点击目标。
- 规划器带图实测 2.3–4.8s；只在实时模型零工具时触发。
- 用户听到“API Key 未注入”是模型对错误信息的错误解释；真正错误现在已由具体 `fallbackPlanner.last.error` 体现并修复。后续可把错误信息更直接地同步给模型/用户，减少误诊。

## v2.3.0-dev — 2026-12-17 — 不再催办：零工具文字回合直接走“强制工具”离线规划器并执行

### 用户反馈与判断

> “不需要催办了，我感觉你那催办没啥用。你就把为什么不落实那个修复就行。”

### 根因（为什么“只说不做”）

1. **实时模型的输出选择问题**：Qwen3.8-Omni-Flash-Realtime 在部分轮次只生成承诺文本（“好的，开始。我现在就去…”）而不发 function call；同会话其它轮次工具调用正常，说明工具通道没有断。
2. **实时 API 不能强制工具**：查 Qwen 文档，**Qwen-Omni-Realtime 系列不支持 `tool_choice` / `parallel_tool_calls` 参数**（[Function calling 文档](https://docs.qwencloud.com/developer-guides/tool-calling/function-calling)），所以实时 session 无法像 Chat Completions 那样设 `tool_choice:"required"` 强逼它调用工具。
3. **催办只是“再问它一次”**：v2.2.3–v2.2.5 的催办依然是给同一个实时模型发文字提醒、希望它这次愿意调用工具；它可能再次只回“好的/我这就…”。所以用户觉得没用是合理的。
4. 因此根因修复需要**真正执行动作**，而不是继续向不行动的模型请求文字承诺。

### v2.3.0 修复：强制工具回退规划器（Forced-tool fallback planner）

- 新增 `action_planner.py`：调用离线 `qwen3.8-omni-flash` 的 **Chat Completions**（`/chat/completions`）：
  - `tool_choice="required"` + `enable_thinking=false`（API 要求 thinking 关闭才能强制工具调用）；
  - 传入当前截图（≤1024px JPEG≤190KB）、当前用户话语、最近14条对话、最近8条动作+结果、前台窗口/最近错误；
  - 复用 `vision_prompt.TOOLS` 工具 schema；返回真实 tool_call（name/args）；实测纯文字0.94s、带图1.81s；
  - 实测对“deep six 在桌面第一行第五个。”+ 最近失败上下文能返回 `visual_click(target="桌面第一行第五个 DeepSeek 图标")`。
- **引擎回退路径（`engine._maybe_fallback_action_planner`）**：
  - 当实时 `response.done` 且本回复 **0 工具调用**，且满足：助手是行动承诺/完成声称，或行动指令后仅纯确认“好的”，或行动请求+非问句/非拒绝回复 → 触发；
  - 引擎**直接执行**规划器返回的工具（走既有 `_apply_tool` 校验/安全保护/动作日志/广播），不是再催办文字；
  - 执行后把“系统已执行强制动作：name(args)→结果”作为系统结果发给实时模型，让它继续/立刻 finish；若它继续只发言，下轮再回退（每用户轮最多 `LUOZI_FALLBACK_PLANNER_MAX=4` 步）；
  - 已执行动作/`finish` 成功/`ask_user` → 不再要求实时模型重复；
  - 若用户说“先不要动手/只告诉我/只说明/别点…” → 不触发；纯聊天/问句不触发；本轮已有实时工具调用不触发；
  - 可通过 `LUOZI_FALLBACK_PLANNER=0` 关闭；模型/地址可用 `LUOZI_FALLBACK_PLANNER_MODEL` / `LUOZI_FALLBACK_PLANNER_BASE` 覆盖。
- **删除催办执行路径**：旧 `_maybe_nudge_text_only_action` / `_maybe_report_nudge_exhausted` 已移除，不再通过“系统提醒…立即操作”反复请求同一实时模型。相关旧测试替换为强制执行测试。
- **诊断**：`/api/status` 新增 `fallbackPlanner:{used,ok,failed,last}`。
- **测试**：
  - 新增 `tests/test_action_planner.py` 7 tests：强制工具 payload（required/no thinking/image data URL/context）、解析、无工具调用返回None、缺key/tools跳过、超时包装、env覆盖；
  - `tests/test_engine_vision_integration.py` 28 tests 中新增/重写回退测试：承诺文本→规划器→**真实执行 press_key**→通知模型；位置提示→回退执行；聊天/问句/“先不要动手”不触发；已有工具调用或步数耗尽不触发；行动指令+仅“好的。”→回退执行；
  - 全仓 **641 tests OK（2 skipped）**。
- **真机/接口验证**：
  - 离线强制规划器真实 API 带图1.81s返回 `visual_click` 目标“Windows 桌面第一行第五个 DeepSeek 图标”；
  - 真机多轮“打开DeepSeek→你点错了→deep six 在桌面第一行第五个”：实时模型自行完成 Win 搜索/重新打开/点击，`fallbackPlanner.used=0`（未触发回退）；前台仍为 DeepSeek Harness。说明工具通道正常时不会额外调用回退；本轮未在真机复现纯文字失败，回退路径由单测+真实规划器接口验证。

### 限制

- 回退是对“实时模型没调用工具”的确定性补偿，不是让实时模型更聪明；若规划器本身选错（视觉/上下文误判）仍可能误操作，继续受快眼/应用窗口验证/重复保护/证据闸门约束。
- 强制规划器额外消耗离线 API token（实测约3.1k input含图/次），仅在实时模型零工具时使用。
- 长会话上下文膨胀（此前5万–14万tokens）未压缩；回退规划器只看最近窗口，可能丢更早细节。

## v2.2.5-dev — 2026-12-17 — 催办补强：行动指令后仅回“好的。”也自动催办

- 覆盖 “时动时不动” 的另一形态：用户明确行动指令（“帮我打开微信/下载…”）后，助手只回“好的/收到/行/可以/OK/知道了。”等**纯确认短句**且零工具调用。
- 新增 `_looks_like_bare_ack`：仅在用户话语是行动请求且助手为纯确认时催办；对“你好 + 好的”闲聊不触发。
- 与承诺文本/位置纠正催办共用每轮上限3、错误反馈和计数器重置。
- 新增 `test_bare_ack_after_action_command_is_nudged`（含“你好+好的”不误触发）；engine集成 28→29；全仓 **635 tests OK（2 skipped）**。

## v2.2.4-dev — 2026-12-17 — “时动时不动”强化：关闭未校准快眼直点 + 扩大催办 + DeepSeek 系统启动

### 用户反馈

> “他还是时动时不动请进行全力修改”

恢复的最新会话（打开 DeepSeek）暴露三件事：

1. **fastpath 高置信直点仍点错**：模型给 `approx_confidence=high`、`approx_point=(158,109)`，直点两次（都 verified=true）实际打开的是有道翻译的 AI 功能，不是 DeepSeek；用户说“你点错了/这个不是deep sick”。高置信 ≠ 可靠。
2. **位置纠正后只承诺不行动**：用户说“deep six 在桌面第一行第五个。”，助手回“明白了，DeepSeek 在桌面第一行第五个。我这就去点那个图标打开它。”但零工具调用；旧催办要求用户话语必须是“行动请求”，而“位置提示”不算，因此没有触发催办。
3. 会话累计 input≈5.5万 tokens，实时模型工具调用仍不稳定。

### 修复

- **fastpath 默认关闭（`LUOZI_PLANNER_FASTPATH` 默认1→0）**：真实模型高置信 approx_point 已两次误点（WPS、Youdao），在完成大样本校准前不再默认直接点；默认走快眼 grounding + 应用启动系统兜底。仍可 `=1` + `LUOZI_FASTPATH_CONFIDENCES=high` 实验，但已知会误点。
- **催办范围扩大**：不再要求用户最后一句必须是行动请求；只要助手文本是**严格承诺/完成声称**且本 turn 零工具调用，就催办（位置提示/纠正“deep six 在桌面第一行第五个”也覆盖）。每 turn 上限 `LUOZI_TEXT_ONLY_NUDGE_MAX` 默认2→**3**。
- **承诺检测收紧**：区分“我这就/我重新/好的，开始…”等承诺与“你好，我能帮你操作电脑/我可以打开…”等介绍性回答；避免把打招呼误催办。
- **DeepSeek 应用别名/系统启动兜底**：APP_TITLE_GROUPS 新增 DeepSeek（deepseek harness/deep seek/deep sick/deep six/deep sleep 等 ASR 变体）；开始菜单 `DeepSeek Harness.lnk` 可被系统启动器识别；`打开DeepSeek` 不再依赖桌面图标/快眼猜。
- **真机复测**：新代码输入“打开DeepSeek。”→ `press_key win → type_text DeepSeek → press_key enter → wait 2s → finish`；读取前台窗口“查找 Git 上的 Freefall — DeepSeek Harness”包含 DeepSeek→ pure-launch finish guard 通过；`finishSummary=“已打开 DeepSeek。”`；`fastpath.used=0`，无有道误点。
- **测试**：`tests/test_engine_vision_integration.py` 27→28（新增“位置提示+文字承诺→催办”；更新已有测试适配 fastpath 默认关闭与催办上限3）；全仓 **634 tests OK（2 skipped）**。

### 仍待做（诚实）

- 催办仍是启发式兜底，不能保证实时模型每次立即工具调用；长会话上下文（5万–14万 tokens）导致的退化未根治，下一步需要**新任务会话重置/上下文压缩**或卡住时升级更强模型。
- fastpath 已默认关闭，速度回退到快眼定位（约1–3s）；可靠性优先。DeepSeek/微信等已知应用走系统启动，速度快且正确。
- 未见过的 App 仍靠视觉 grounding + 前台窗口验证；grounder 选错未知应用仍可能发生（会被窗口验证/用户纠正挡住部分，不能保证100%）。

## v2.2.3-dev — 2026-12-17 — 修复“只答话不操作”：模型只承诺动作时自动催办

### 用户反馈

用户说：“他现在只回答我的说话的内容，并且回答好的开始，我现在就去干什么干什么。但是不操作界面。”

会话记录显示：在同一个长会话后期，用户说“帮我下载Git仓库 / 做呀 / 开始”，助手连续回复
“好，我打开浏览器去 GitHub 仓库页面。” “我这就打开浏览器去下载 GitHub 仓库。” “好，开始。我打开浏览器去 GitHub 仓库页面。”
但 **没有产生任何工具调用/物理动作**（actions 列表无新增）；引擎收到的是纯文本 `response.done`，此前只是回到 listening，没有纠正。

### 根因

1. Qwen3.8-Omni-Flash-Realtime 在部分轮次会**只生成文本承诺而不发 function call**（尤其长会话/复杂任务/催促时）；这属于模型行为，不是工具断开（同会话早先工具正常）。
2. 引擎没有“文字承诺但零工具调用”的检测；文本回复后直接等待下一句，于是表现成“光说不做”。
3. 长会话累计上下文很大（该会话 usage input 约14万 tokens）也可能降低工具调用倾向；目前未做会话压缩/重置。

### 修复

- **每用户轮次计数**：`speech_started` / 文本输入重置 `_turn_tool_calls=0`、`_text_nudges=0`；`function_call_arguments.done` 累加工具调用数。
- **纯文本承诺检测（`_maybe_nudge_text_only_action`）**：`response.done` 且本 turn **没有任何工具调用** 时，若：
  - 最新用户话语是行动请求或催促（“帮我下载…/打开…/开始/做呀/继续/点开…”等，排除你好/谢谢等聊天）；
  - 且助手文本是行动承诺/完成声称（“我这就/现在去/打开/下载/点击/开始…”；排除提问、拒绝、不确定、建议等）；
  - 且 `finish_summary is None`、`_text_nudges < LUOZI_TEXT_ONLY_NUDGE_MAX`（默认2）；
  → 引擎向 Qwen 追加一条系统提醒文本轮：
    “【系统提醒：不要只说明，立即操作】你刚才只回复了文字，没有调用任何工具……请立刻调用合适的工具执行；无法执行/需澄清请 ask_user 或如实说明，不要只重复‘好的/我这就/开始’。”
    由 `send_text` 自动触发新一轮回复；transcript/overlay 不把这句提醒当作用户消息显示。
- **上限与反馈**：每 turn 最多催办2次；仍只说不做则 `last_error`+广播 error“模型只回复说明，没有调用工具…”（不再无限重复“好的开始”）；新用户话语重置计数。
- **不误触发**：纯聊天（你好/谢谢）、提问、建议、无法执行说明、已有工具调用的正常回合均不催办；`LUOZI_TEXT_ONLY_NUDGE_MAX=0` 可关闭。
- **测试**：`tests/test_engine_vision_integration.py` 23→27：
  - 承诺文本零工具→催办1次；短催促“做呀”+承诺→催办；
  - 聊天/问句/建议不催办（修复“你好”被误判为短促进行动的边界）；
  - 已有工具调用不催办；催办次数耗尽不再催办。
  - 全仓 **633 tests OK（2 skipped）**。

### 限制 / 下一步

- 催办是启发式+最多2次，不能保证模型一定改对；若仍不执行，会明确报错让用户重试/换说法。
- 没有解决长会话上下文过大导致的“变呆”：该会话输入累计14万 tokens，后续应做**新任务上下文重置/压缩**或卡住时升级更强模型。
- 本轮为单元/集成验证，未在用户长会话中重新实机复现纯文本失败；需实际使用确认催办是否有效。

## v2.2.2-dev — 2026-12-17 — 继续修复“打开微信”：系统启动器兜底 + 键盘启动 finish 校验

### 进一步诊断

- 这台机器 **微信 4.2.1.11 已安装**（`D:\APP\Weixin`），开始菜单快捷方式存在：`C:\ProgramData\Microsoft\Windows\Start Menu\Programs\微信\微信.lnk`；但微信未固定到任务栏，公共桌面快捷方式也不在用户自定义桌面 `D:\User\Desktop` 中；DeepSeek 窗口还遮住了桌面图标，所以“桌面上微信图标”对纯视觉不可见，而任务栏 WPS 图标可见 → 之前误点 WPS。
- 实测 `Win 搜索 → 输入“微信” → Enter` 能正常打开微信（前台窗口标题“微信”，进程 Weixin）；之前失败是模型在误点开始按钮后立刻按 Win 把开始菜单又关掉了。
- 已将 `C:\Users\Public\Desktop\微信.lnk` 复制到 `D:\User\Desktop\微信.lnk`，使桌面也有可见微信图标（仅本机环境辅助，不改产品依赖）。

### 新增修复

- **应用启动系统兜底（`engine._try_system_app_launch_sync`）**：对识别为应用启动意图的 visual_click（“打开微信/启动WPS/桌面上微信图标/任务栏上的微信图标”等）：
  - 在开始菜单 Programs 下按应用别名查找 `.lnk`（排除卸载项；`微信.lnk` 优先于 `企业微信.lnk`）；
  - 用 `os.startfile` 启动，等待真实前台窗口标题匹配目标应用（默认4s）；
  - 成功→返回 `ok/executed/verified=true, reason=app_launched_via_system, system_launcher=true, foregroundWindow/expectedApp…`，**完全不点击图标、不等 grounding**，避免微信不可见时误点 WPS；
  - 找不到快捷方式/启动超时→安全回退原快眼点击路径（并保留前台窗口验证/wrong-app guard）。
  - 只对已知应用启动意图生效；**其它所有窗口内操作仍纯视觉**。可设 `LUOZI_SYSTEM_APP_LAUNCH=0` 关闭（严格纯视觉图标点击）。
  - 真机/单测已验证；本机开始菜单快捷方式微信可用。
- **键盘启动也纳入 finish 闸门**：即使没有 visual_click（模型直接 Win 搜索→输入→回车），若最新用户话语是纯“打开X”请求且前台窗口不匹配目标应用 → `finish_rejected_wrong_app`，不能虚报成功。含“并/然后/再/后/和/…”的复合任务不套用纯启动校验。
- **真机复测成功**：关闭微信后输入“打开微信。”：
  - 动作：`press_key win` → `type_text 微信` → `press_key enter` → `wait 2s` → `finish`
  - 真实前台窗口标题：**微信**；进程 Weixin 主窗口“微信”；`finishSummary=“微信已打开。”`
  - 全程无 WPS 点击/打开，无虚假成功。
- 测试：`tests/test_engine_vision_integration.py` 21→23（新增系统启动器无点击打开、键盘启动前台错应用 finish 拒绝）；全仓 **629 tests OK（2 skipped）**。

## v2.2.1-dev — 2026-12-17 — 修复“打开微信却打开 WPS”的误点/虚假成功

### 用户复现

- 用户说“打开微信。”→ 助手点“桌面上微信图标”却点中了任务栏的 WPS 图标 → WPS 打开；
- 像素变化验证只看到“屏幕变了” → `verified=true` → `finish` 接受“已打开微信”（false success）；
- 用户连续说“你点错了/这是WPS/微信。”后，模型仍反复点同一位置/重复错误；中途用 fastpath 关闭 WPS 窗口的几次点击是对的（high置信约(768,81)），但根因是**地标选择错误 + 验证只验“变化”不验“是不是目标应用”**。

### 根因

1. `qwen3-vl-plus` 在 API 模式下返回了任务栏的 WPS 图标（bbox 中心≈frame(121,625)，物理≈(302,1563)）；API 默认 confidence=0.85 是启发值，并非校准概率，无法拦截。
2. 点击后仅有像素变化/局部变化验证；WPS 打开当然改变画面 → `verified=true`。
3. 旧重复点击保护在用户新说话时清除；用户纠正后模型原样重试同一 target+位置，又点同一个 WPS 图标。
4. finish 只检查 `verified`，不检查最终前台窗口是否真的是目标应用。

### 修复

- **应用启动前台窗口验证（`engine._apply_app_launch_guard`）**：
  - 对“打开/启动 + 应用名”或点击“应用图标/快捷方式/任务栏图标”的意图，点击后读取真实前台窗口标题（user32 `GetForegroundWindow/GetWindowTextW`），要求匹配目标应用别名（微信/WeChat/weixin、WPS、QQ、钉钉、飞书、Chrome/Edge、记事本、计算器、设置、终端等 23 组）。
  - 窗口不匹配 → `verified=false`、`needs_clarification=true`、`reason=app_launch_window_mismatch`、`wrong_app=true`；回执新增 `foregroundWindow`/`expectedApp`/`appWindowVerified` 与明确 hint（“前台是 WPS，不是微信；不要重复相同位置，可 Win 搜索或 ask_user”）。
  - 不匹配时**保留 wrong-app 保护跨用户新语音**（不再因“微信。”清 guard），默认窗口 120s；同一位置重试 → `duplicate_click_blocked`，提示上次打开的是 WPS。
  - 普通应用内按钮（如“WPS 窗口右上角关闭按钮”）不会触发应用启动验证，不影响正常恢复操作。
  - **finish 闸门**新增：若最近一次点击是应用启动且当前前台窗口仍不匹配预期应用 → `finish_rejected_wrong_app`，不得声称已打开。
  - fastpath 直点同样应用该验证；视觉变化不再单独构成“打开成功”。
- **API grounding prompt 收紧**：要求精确匹配图标/标识/文字；明示不得用相邻/相似控件替代（“不要拿 WPS/Word/Explorer 等代替微信”）；目标不清晰必须返回 `bbox_2d:null`，不得猜。
- **验证**：`tests/test_engine_vision_integration.py` 17→21 tests：
  - `WPS Office` 前台 vs 目标微信 → 不 verified、hint 含 WPS/微信、finish 被拒、wrong-app guard 跨新语音、同点重试被阻止；
  - `微信` 前台 → `app_launch_window_verified`、finish 允许；
  - finish 时前台变 WPS → `finish_rejected_wrong_app`；
  - 应用启动意图启发式：桌面微信图标/绿色图标+打开微信→微信；WPS关闭按钮不误判。
- **真机复测**：修复后服务重启，说“打开微信。”：grounder 不再选 WPS（选“任务栏上微信的图标”@frame(18,627)，未观察到变化→未 verified；随后尝试 Win 搜索/输入微信/回车/alt-tab 等，最终没有 finish、没有声称成功、没有打开 WPS。WeChat 图标在这台机器当前任务栏不可见/未在测试时间窗内成功唤起，助手如实停在未完成状态（session stopped，finishSummary=null）。此前错误的 WPS 误开/虚假成功未再出现。
- 测试：全仓 **627 tests OK（2 skipped）**。

### 仍有限制

- 只对可识别的应用名与启动意图做窗口校验；应用别名表未覆盖的 App 仍依赖通用像素验证。
- 若前台窗口标题为空/不可读，回退现有视觉证据，不误拒。
- 若错误点击打开的不是已知应用或页面内跳转，窗口标题校验可能不触发；后续可加 OCR/视觉判别或更强的状态 verifier。
- 这不是“能自动找到正确 WeChat 图标”的修复；它阻止的是**点错后还宣称成功/反复点同一错处**。找不到目标时应 Win 搜索或 ask_user，本机测试中 Win 搜索未在时限内完成，可能是 WeChat 未安装/未索引或搜索等待不足，需用户确认目标应用实际可用。

## v2.2.0-dev — 2026-12-17 — 极速路径实验：慢脑直点坐标 + 并行多 grounding

用户要求“按你说的做”，尝试两条超越 API grounding 固定延迟的路线并验证。**结论：均未达到可默认启用的安全/速度标准；v2.2 以实验模块 + 可回退开关交付，默认仍保持 v2.1.1 安全快速配置。**

### 1) 慢脑直接坐标候选（planner fast path）

- **协议 v0.2（`pure-vision-planner-v0.2`）**：`visual_click` 新增可选 `approx_point`（[x,y] 0..1000 整数，目标中心粗略视觉候选）与 `approx_confidence`（high/medium/low，默认 medium）。Prompt：尽量给；仅 high 优先极速，medium/low/省略走快眼；目标不确定/不可见可省略；其他工具仍严禁坐标。SYSTEM_PROMPT 3605字（与v2.1.1持平）；TOOLS +335字（新增两字段结构）；压缩测试预算已更新。
- **实现**：engine `_run_planner_fastpath_sync`：当 `approx_confidence` 在允许集合（默认仅 `high`）且 approx_point 合法时：
  - 立即用 approx_point 调真实执行器点击（不等待 grounder）；
  - 同时后台线程开始 `pointer.locate(frame,target)` 作为快眼兜底；
  - 自适应（100/120/140ms）本地点邻域+敏感全局差验证；
  - 首击未确认→等待后台快眼≤1.2s；若快眼给出可信且相距≥25/1000 的不同点→**一次**修正点击并验证；若快眼指向同附近位置→不再重点，返回 needs_clarification；重复点击保护对 approx_point 同样生效。
  - `/api/status` 新增 `fastpath` 诊断计数与 `lastPlannerApprox`（仅供调试，不暴露给慢脑）。
  - env：`LUOZI_PLANNER_FASTPATH`（默认1但高置信门槛）、`LUOZI_FASTPATH_CONFIDENCES`（默认`high`）、`LUOZI_FASTPATH_BG_WAIT_MS`（1200）、`LUOZI_FASTPATH_CORRECTION_MIN_NORM`（25）。
- **离线验证（qwen3.8-omni-flash 直接坐标 probe，12 synth目标）**：12/12 hit、误差0.4–4.4px、p50 1530ms → 说明 Omni 离线视觉有直接定位能力。
- **实时模型验证（真实 Qwen3.8-Omni-Flash-Realtime + 完整 system/tools + 真实 ui_gallery）**：
  - 3次真实调用模型均返回 `approx_confidence=medium`（从未 high），所以默认 fastpath 未触发；approx_point 也不够准：保存按钮实际归一化≈(607,388)，模型给(850,450)与(850,300)；红色圆形实际≈(919,147)，模型给(950,120)。
  - **强制允许 medium 的危险实测**：保存任务按 approx(850,300) 直点后画面发生可见变化（点中了别的控件）→ 验证误判 verified=true → finish 错误接受，但 `ui_gallery` 状态 `counts={}`、`saved_snapshot=false`。证明：实时模型直接坐标 + 仅像素变化验证会产生 **false success**。
  - **结论**：不将 medium/low 放入默认；默认仅 high（实测未出现），fastpath 保留为实验/opt-in。不能把“能直接给坐标”当成“坐标可靠”。计划中的“让慢脑直接给坐标、快眼只验证”在实时 Omni 模型上当前不可安全落地。

### 2) 并行多 grounding 请求（`grounding/hedge.py`，默认关闭）

- 新增 `HedgedGrounder`：N 个独立 ApiGrounder 并发，第一个 ok 立即返回副本（`extra.hedged/hedge_winner_index/hedge_elapsed_ms`），败者晚到丢弃；全失败汇总；`warmup/close/snapshot`；线程安全；`LUOZI_HEDGE` 默认0（opt-in），`LUOZI_HEDGE_N=2`；engine API 分支在 `LUOZI_HEDGE=1` 时可包装。
- **真实 API 基准（28 synth目标，qwen3-vl-plus@1024，single vs hedge2，各独立 Session，ROI/cache/预热关闭）**：

| 指标 | single | hedge2 | 变化 |
|---|---:|---:|---|
| hit | 28/28 | 28/28 | 0 |
| mean ms | 1304 | 1359 | **+54.7ms（慢4.2%）** |
| p50 ms | 1192 | 1270 | **+77.8ms（慢6.5%）** |
| p95 ms | 1903 | 1858 | −45.5ms（噪声级） |
| max ms | 2498 | 2850 | +351.6ms |
| tokens | 22,724 | 45,448 | **2.0x** |
| 更快/更慢 | — | — | 10 / 28 更快，18 / 28 更慢 |

- 结论：同账号/服务端排队下并发无稳定收益，反而 mean/p50 变慢、成本2x；**默认不启用**（`LUOZI_HEDGE=0`），仅保留 opt-in 实验。

### 3) 测试与交付

- 新增/更新：`tests/test_hedge.py` 20 tests；`tests/test_engine_vision_integration.py` 13→17（fastpath 直点验证/低置信走快眼/后台修正/快眼同意不重点+重复点击阻止）；`test_vision_policy.py` 79→80、`test_prompt_compression.py` 23→24（schema v0.2）。全仓 **623 tests OK（2 skipped）**。
- 保留 v2.1.1 的 semantic_vad@300、5fps+关键帧、激进推测预定位、缓存/keepalive/预热/Prompt压缩、ROI默认关闭、API模型`qwen3-vl-plus@1024`。
- 重要：**这两条“更极致”的路线当前都没有可宣称的端到端提速**；默认行为与 v2.1.1 基本一致（仅 prompt schema 增加 approx_point 字段，实时模型返回medium时走原快眼）。若用户愿意承担误点风险，可显式 `LUOZI_FASTPATH_CONFIDENCES=high,medium` 试验，但本机实测会误点，**不建议**。

## v2.1.1-dev — 2026-12-17 — 速度优先调参（不节省 token，只追求更快反应）

用户明确：**不需要节省 token 用量，只要求快速反应**。据此调整 v2.1.0 的取舍：

### 改回/更激进（用 token 换时间）

- **监听帧率恢复 5fps**：v2.1.0 P1 为省 CPU/截图把 `LUOZI_LISTENING_FPS` 降到3；现在默认恢复 **5fps**，同时保留 `speech_started` 立即强制关键帧，给模型更新鲜画面。`LUOZI_LISTENING_FPS` 仍可调（想更激进可设6–8，实测1–10fps的Qwen token/延迟差异小）。
- **推测预定位更激进（用更多 API 预取换更早命中）**：
  - `LUOZI_SPECULATION_MAX_ATTEMPTS` 默认 **2→4**
  - `LUOZI_SPECULATION_DEBOUNCE_S` **0.18→0.06s**（更早发首个预取）
  - `LUOZI_SPECULATION_TTL_S` **6→8s**（防止慢规划导致预取过期）
  - `LUOZI_SPECULATION_WAIT_S` **2.0→2.2s**（适当多等在飞预取）
  - `LUOZI_SPECULATION_CHANGE_THRESHOLD` **0.85→0.75**（目标增长更容易触发新预取）
  - 安全边界不变：只预取不点击；不匹配/帧变/过期/失败/超时仍回退底层；`LUOZI_SPECULATION=0` 可关。
- **缓存/keep-alive/预热/Prompt压缩继续保留**：虽然它们也省 token，但主要收益是降低延迟/减少每轮 prefill，不是本次优先级调整要移除的对象。
- **API 模型/宽度不改**：仍默认 `qwen3-vl-plus@1024`——A/B 表明它准确率最高；缩到768/640并不提速，omni 长尾更慢。即使不计 token，也没有更快的可靠替代。
- **VAD 保持 semantic_vad@300**（速度优先；可退回 server_vad@450）。

### 不为了“省 token”而牺牲速度/安全

- **ROI 保持默认关闭**：基准里它只省 token、不提速，且真机曾误裁到相邻按钮；现在既然不计 token，更没有理由冒误点风险开启。仍可手动 `LUOZI_GROUNDER_API_ROI=1`。
- 没有因为省 token 而减少帧率/上下文/校验；重复点击保护、finish 证据门禁、置信度阈值等安全规则全部保留。

### 验证与限制

- 全仓 **597 tests OK（2 skipped）**；`tests/test_speculation.py` 45 tests 已按新默认更新并通过（含限流/回退/命中）。
- **TTS A/B 数字仍来自 v2.1.0 参数**（semantic300：`speech_stopped→click` 3.313s，无推测对照3.891s，约省0.58s）；v2.1.1 更激进的预取参数只完成单元/集成验证，尚未拿到干净的第二个TTS A/B样本（测试音频 harness 出现首段丢失/会话不稳定，属测试夹具问题，不是产品正常麦克风路径）。
- 本机当前服务已切回 API 模式，GPU占用约0.8GB；速度优先不等于零延迟：云端Qwen推理/网络波动仍是主要不可控项。

## v2.1.0-dev — 2026-12-17 — 延迟优化：P0/P1 全部 + P2#2 语音未结束前推测预定位

> 保留 v2.0.3-dev 不变，在其基础上实现。完整数据与复现：`docs/LATENCY_OPTIMIZATION.md`、`research/latency/report.md`、`research/latency/speculation/report.md`。

### P0

- **API 快眼连接复用/预热**：`ApiGrounder` 复用 `requests.Session`（HTTP keep-alive）、`warmup()` 发无 token `GET /models` 预热 TCP/TLS；失败不影响 ready。
- **API 结果缓存**：短 TTL（默认8s）LRU（32条），key=图像hash+instruction+坐标元数据+模型/提示等；仅缓存成功结果，返回独立副本 `extra.cached=true`；可 `LUOZI_GROUNDER_API_CACHE=0` 关闭。
- **API 模型/分辨率 A/B（真实在线 API，28目标×5条件=140次，0失败）**：
  - 默认保留 `qwen3-vl-plus@1024`：hit 28/28，IoU mean 0.846，IoU≥0.5 27/28，p50 1454ms / p95 2215ms，约¥0.00105/次；
  - `vl-plus@768`：hit/IoU≥0.5 相同，prompt tokens −35.7%、成本 −26.7%，但 p50 无提升、IoU mean −0.089；作为成本档；
  - **不推荐默认** `qwen3.8-omni-flash`（IoU≥0.5 仅71%/54%，p95 11866/7521ms，长尾严重）或 `vl-plus@640`（漏小图标，27/28）。
- **VAD TTS A/B**：`server_vad@450` 与 `semantic_vad@300` 均12/12正确；semantic 等到句尾的样本 first_response p50 0.596s vs server 0.987s；两种 VAD 都会在部分TTS题约0.8s句中停顿提前截断。进一步用真实引擎+TTS E2E：semantic300 将带停顿命令保留在一个turn（`speech_stopped→click` 3.31s），server450 在停顿处切成两轮（首轮后还要等第二轮，4.77s）；因此 **v2.1 产品默认改用 `semantic_vad@300`**，但保留环境变量 `LUOZI_VAD_TYPE=server_vad`、`LUOZI_VAD_SILENCE_MS=450` 一键回退；真人麦克风 A/B 仍是上线前必要验证。
- **验证等待自适应**：`FastVisualPointer` 新增 `verify_delays`；快捷点击默认按 `100,120,140ms` 轮询，首次观察到变化立即停止；二次敏感补查 `100,120ms`、通用动作验证 `100,140,180ms`；动作后新帧等待 `0.28→0.12s`。可 env 调整/关闭。

### P1

- **ROI 裁剪（自然语言空间词→保守半屏+边距，不新增 planner 坐标）**：真实 API 28×2 对比：hit 均28/28，IoU≥0.5 均27/28；ROI 省 prompt tokens −19.3%、image −23.6%、成本 −14.3%，**延迟无收益**（p50 +14.6ms，噪声级）。真机“保存”E2E 中 ROI 误裁：把“右侧靶场窗口里的保存按钮”定位成相邻“打开确认对话框”导致误点（`btn_open_dialog=1, saved_snapshot=false`）→ **产品默认关闭 ROI（`LUOZI_GROUNDER_API_ROI=0`）**；设为1可启用，真实桌面任务应逐类验证。
- **Prompt/Schema 压缩**：`SYSTEM_PROMPT` 5315→3606字（−32.15%），`TOOLS` compact JSON 3652→3142字（−13.96%），合计 8967→6748字（−24.75%，估算 token −~740）；9工具名称/参数/必填/枚举/默认/边界/安全语义与导出签名全部保留，无坐标参数；新增23个静态契约测试。
- **监听帧率自适应**：`LUOZI_LISTENING_FPS` 默认5→3fps；`speech_started` 时立即 `request_keyframe()` 强制新关键帧，弥补低帧率带来的旧画面问题；acting 仍8fps。
- **Grounding 缓存**：见 P0；同帧+同 target 重复调用毫秒级复用（真实验证缓存目标1,219ms→命中等待547ms；整体命中）。

### P2#2 推测预定位（语音未结束前）

- Trace 实测（30条Qwen连续流）：`speech_started→首delta` p50 0.250s；停止前422/422个delta `text`为空但 `stash`非空；`text+stash` 是最终转写字面前缀；30/30句在 `speech_stopped` 前已出现可用目标，VQA慢句提前量 p50 4.04s（去抖后3.86s；真实短指令会小很多）。
- 新增 `speculation.py`（`SpeculativeGrounder`）：后台线程去抖预取（默认 debounce180ms、每句最多2次、TTL6s、等待在飞最多2s）；`locate()` 在指令目标匹配、帧未明显变化、TTL内时复用预取结果；不匹配/帧变/过期/失败/超时/坐标元数据不同→安全回退底层 grounder；不执行任何GUI动作；`LUOZI_SPECULATION=0` 透明回退。
- 集成：`engine` 在 `transcription.delta` 用 `text+stash` 喂 `note_partial`；`speech_started`/typed 重置utterance；`speech_stopped` 不取消在飞；typed 全文也预取；`/api/status` 暴露 `speculation`/`speculationError`。
- **真机 TTS 语音 A/B**（`ui_gallery` 保存按钮，真实 Qwen 语音、同 TTS 音频，单样本）：
  - 开启推测：`speech_stopped` 9.781s → `visual_click` 13.094s = **3.313s**；attempts=2、hit=1、wasted=1、base_calls_saved=1；`waited_ms_est=1625`、`saved_ms_est=562`
  - 关闭推测：`speech_stopped` 9.891s → `visual_click` 13.782s = **3.891s**；action latency 2599ms
  - 差异约 **−0.58s**（与 saved_ms_est 562ms 一致；单样本、云端有波动）；首次预取在语音结束前触发（目标“右侧靶场”不完整，未命中），完整目标预取在 planner 思考期间命中。
- **真机文本输入复测**（最终产品码，ROI默认关闭）：`visual_click` 1次命中保存按钮(621,247)、confidence0.85、`verified=true`；`finish`成功；`btn_save=1`、`saved_snapshot=true`；脚本全程4.39s；spec attempts=1/hit=1/wasted=0、saved_ms_est=672、waited_ms_est=547。
- API 成本：推测未命中会浪费一次 grounding 调用（实测TTS每句多1次；文本输入0次）；API 用户可 `LUOZI_SPECULATION=0` 或 `MAX_ATTEMPTS=1`。

### 测试

- 全仓 **597 tests OK（2 skipped）**：
  - `test_api_grounder.py` 6→31（keep-alive/warmup/cache/ROI/回退/脱敏）
  - `test_prompt_compression.py` +23
  - `test_speculation.py` +45
  - `test_latency_adaptive.py` +4
  - 原 engine集成13、vision_policy79、grounding契约67 等全部通过
- 真实 API 基准证据：`research/latency/{api_ab_results,vad_results,roi_results}.json` + `report.md`；推测：`research/latency/speculation/{trace_analysis.json,report.md}`；真机 E2E：`benchmarks/out_speculative`、`out_speculative_control`、`out_v21_final2`（ROI-off 成功）与 `out_v21_final`（ROI-on 误点证据）。

### 取舍/风险

- ROI 虽然省 token，但真实桌面“窗口位置词+控件名”容易误裁，产品默认关闭；开启前需逐类验证。
- VAD semantic300 的 TTS/引擎E2E更快且能保住停顿整句，但仍有部分TTS题提前截断；默认已切换，真人麦克风若不合适可env回退 server450。
- 推测预定位不直接点击，安全由匹配/TTL/帧变化/回退与后续验证保证；仍有 API 浪费与误预取成本；真实短指令收益低于VQA长句。
- 云端 Qwen 推理仍是最大波动源（约0.6–3s）；本地快眼 API p50约1.2–1.5s；P0/P1/P2#2 合计实测单次任务可省约0.5–1.5s（视命中/目标长度）。

## v2.0.3-dev — 2026-12-17 — 快眼 local / API 二选一可切换（默认 API，释放显存）

### 新增

- **双模式快眼**：`LUOZI_GROUNDER_MODE=api|local`（也可由 `grounder_mode.txt` / 共享 `%APPDATA%\Luozi\grounder_mode.txt` 决定）
  - `api`：新增 `grounding/api_grounder.py`，调用千问 OpenAI 兼容接口 `https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions`，默认模型 `qwen3-vl-plus`；不 import torch、不加载本地权重、不占显存
  - `local`：保留原 `HFGrounder`（Qwen3-VL-2B）路径，行为不变
- **一键切换**：项目根目录 `use-api.cmd` / `use-local.cmd`（调用 `tools/switch_grounder.ps1`，写入共享模式文件、停止旧服务并重启）；当前默认 `grounder_mode.txt=api`
- **状态可见**：`/api/status` 新增 `grounderMode`、`grounderReady`、`grounderLoadMs`
- **API 配置**：`LUOZI_GROUNDER_API_MODEL`（默认 `qwen3-vl-plus`；`qwen3.8-omni-flash` 会自动 `enable_thinking=false`、`reasoning_effort=none`）、`LUOZI_GROUNDER_API_BASE`、`LUOZI_GROUNDER_API_TIMEOUT`、`LUOZI_GROUNDER_API_MAX_WIDTH`（默认1024，自动缩放并按整屏坐标还原）、`LUOZI_GROUNDER_API_CONFIDENCE`（默认0.85启发值）
- **安全**：API 错误信息会抹掉可能回显的 key；不记录 key；新增6个 API grounder 单元测试（mock HTTP）

### 真机验证（2026-12-17）

- **本机卡顿原因**：本地快眼 + 预加载使 GPU 占用约 **5244–5390MiB**，空闲仅 **531–677MiB/6141MiB**
- **切到 API 后**：GPU 占用 **867–890MiB**，空闲 **5031–5054MiB**（显存释放约4.4GB）
- 模式切换双向验证：`use-local.cmd` → `mode=local, grounderReady=true, loadMs=7250`；`use-api.cmd` → `mode=api, grounderReady=true, loadMs=0`
- **API 模式真机“保存”任务**：
  - `visual_click`：`qwen3-vl-plus` 定位保存按钮，置信度0.85（API未给校准确认度，使用默认值），**只点击1次**，`verified=true`
  - 随后 `finish` 成功；靶场 `btn_save=1`、`saved_snapshot=true`
  - `visual_click` 动作耗时 **2454ms**（本地模式约2832ms），`firstResponseMs=984ms`；脚本全程约5.39s（含启动/连接）
- 全仓 **500 tests OK（2 skipped）**（新增6个 API grounder 测试）

### 注意

- **API 模式每次点击/拖动/滚动定位都会消耗线上 tokens/额度**（慢脑 Qwen Realtime 照旧消耗）；本地模式不消耗快眼 tokens，但占约4GB显存
- API 模式的 confidence 多数为默认0.85启发值，不是校准概率；低置信度保护主要对本地模式 mean_token_prob 有效
- API 模式需要网络；单次实测延迟与本地相当/略快，主要收益是释放显存、降低桌面卡顿

## v2.0.2-dev — 2026-12-17 — 说话后“思考等待”优化

### 已改进

- **启动即预加载快眼**：`server.py` lifespan 后台调用 engine `_warm_grounder()`（默认开启 `LUOZI_PRELOAD_GROUNDER=1`）；`/api/status` 新增 `grounderReady`、`grounderLoadMs`。本机实测加载+warmup 约 **7.3s**，在用户点击开始说话前完成，不再让第一句话等模型加载。
- **VAD 可配置**：`qwen_client.py` 支持环境变量：
  - `LUOZI_VAD_TYPE`：`server_vad`（默认）/ `semantic_vad` / `semantic_vad_ec`
  - `LUOZI_VAD_SILENCE_MS`：默认 450；可试 300
  - `LUOZI_VAD_THRESHOLD`：默认 0.2
  - 真实 TTS 探测：`semantic_vad@300ms` 6/6 正确，VAD 收尾约 0.275–0.307s；`server_vad@450ms` 也 6/6。默认未改，避免未经真实麦克风验证。
- **速度优先提示**：`vision_prompt.py` 新增 SPEED_POLICY：明确指令时先调用工具，不要先输出预告/长思考；验证通过后立即 finish；仍不得为求快跳过置信度/证据规则。
- **实测**：v2.0.1 真机冷启动“保存”任务会话开始→点击约 10.77s；v2.0.2 预加载后约 6.07s（单样本，含会话连接）；热 `visual_click` 动作仍约 2.83s（本地快眼为主）。云端 Qwen 首响应/工具参数存在约 0.7–3s 波动，仍是主要“思考”时间；realtime 模型不支持 reasoning_effort 关闭思考。

### 说明

- 预加载会常驻约 4GB 显存；如需空闲释放显存可设 `LUOZI_PRELOAD_GROUNDER=0`，启动后首次使用会重新承担加载等待。
- 本轮未改测试数量（494 tests OK）。

## v2.0.1-dev — 2026-12-17 — P0 正确性与安全优化

### 已修复

- **重复点击保护**：`visual_click` 已派发但新帧未确认变化后，记录归一化中心与时间；若模型在 8 秒内再次请求点击相近位置（默认半径 18px/1024 帧），先重新 grounding 比对：
  - 若新位置与上次未验证位置相近 → **不发送第二次物理点击**，返回 `duplicate_click_blocked`、`needs_clarification=true` 与明确 `hint`
  - 若新位置不同 → 允许重试
  - 用户新语音/新文字输入或新的已验证动作 → 清除保护
- **点击二次敏感变化检测**：`FastVisualPointer` 普通验证为未变化时，再用敏感全局帧差（`global_mean_diff=0.05`、`changed_ratio=0.00008`、`pixel_tolerance=3`）补查一次；仅真实像素变化才转 `verified=true`。解决“保存”按钮只改状态文字时被误判为未生效。
- **`type_text` / `press_key` / `scroll` 通用验证**：动作前后各截一帧并按敏感帧差判断是否观察到变化；回执与动作日志注明“已确认画面变化 / 未观察到画面变化”。
- **强化 `finish` 证据门禁**：
  - 纯视觉模式下，只要有动作历史，最近一个证据相关动作（点击/拖拽/输入/按键/滚动）必须 `verified=true`；
  - `expect_change=false` **不再能绕过**完成验收；
  - 只有 `wait` / `visual_move` 等无变化证据时拒绝 `finish`；
  - 允许模型在无法确认时 `ask_user` 或 `finish(success=false)` 如实失败。
- **完成延续提示**：工具回执 `verified=true` 时提示 planner 若已达最终状态应立即 `finish(...)`；修复真机“点击后只回复文字、未调用 finish”的偶发。
- **读取 VERSION 发布**：桌面发布脚本继续支持自动读取新版本号；当前版本更新为 `2.0.1-dev`。

### 真机复测

- 靶场：`ui_gallery.py --seed 2026 --geometry 1000x620+1460+60`（右侧），Qwen 自动流程：
  - `visual_click`“保存”按钮：置信度 **0.73**，定位 (622,248)/(1024帧)，**只点击 1 次**，`verified=true`
  - 模型立即 `finish`，任务完成
  - 靶场：`btn_save=1`、`saved_snapshot=true`（v2.0.0 曾为 `btn_save=2`）
- 低置信度长描述测试：模型误描述为“右上角附近的蓝色保存按钮”，grounder `low_confidence` → 未点击，安全失败

### 测试

- 全仓：**494 tests OK（2 skipped）**
- `tests/test_engine_vision_integration.py`：13 tests（新增 5 个：重复点击阻止、不同位置重试允许、新用户输入清除保护、无动作证据拒绝 finish、通用 type_text 验证后允许 finish）

### 仍待解决

- 像素变化验证仍是启发式，不是语义状态 oracle（动画/光标可能误报；无画面变化的正确操作可能被保守拒绝）
- 没有真实任务级 telemetry / 30–50 次真机统计
- 快眼仍约 1.5–2s/次，未达实时目标
- 语音打断未接入；`voice_intents.py` 保持实验模块
- 原生 H.264/WebRTC 视频流未实现

## v2.0.0-dev — 2026-12-17 — 首个纯视觉实时原型

- 从 v1.10 升级：Qwen 慢脑 + 本地 Qwen3-VL-2B 快眼 + 自适应视觉流
- 76 目标合成 grounding 基准：bf16 93.42% hit / p50 1.51s；4bit 88.16% / 1.94s
- Qwen 连续视觉流真实 TTS 30/30
- 真机：红色图标成功；隐私链接低置信度误点；保存按钮命中但重复点击
- 489 tests

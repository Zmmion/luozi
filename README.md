# 落子 Luozi v0.6.1-snapshot

> **搜索关键词 / Search terms**：落子 Luozi v1 · luozi-v1 · Zmmion/luozi · 纯视觉 Computer Use · 实时语音 Windows 桌面 Agent · pure-vision realtime Computer Use

> **开源说明（公开版，2026-12-19）**
> 本仓库是 **Luozi v1** 的公开源码快照（`v0.6.1-snapshot`，纯视觉 + 实时语音的 Computer Use 路线，MIT 许可）。它是工具优先版 [Luozi v2](https://github.com/Zmmion/luozi-v2) 的前身；v2 的现代桌面小窗、设置系统、安装器与下载见 [v2 仓库](https://github.com/Zmmion/luozi-v2) / [v2 Release](https://github.com/Zmmion/luozi-v2/releases/tag/v0.2.0)。
>
> - 本仓库及其 Git 历史**不包含任何真实 API Key、Token 或私钥**；`.env.example` 只是占位模板，请使用你自己的 `DASHSCOPE_API_KEY`。
> - [v0.6.1-snapshot Release](https://github.com/Zmmion/luozi/releases/tag/v0.6.1-snapshot) 已公开提供 `luozi-v0.6.1-snapshot-windows-installer.zip`（Windows 安装包 zip）、源码 zip、git bundle 与 `SHA256SUMS.txt`；下载后 SHA-256 已核对一致。源码运行见 [INSTALL.md](INSTALL.md)；日常使用推荐 v2 安装版。
> - 为保留历史快照原貌，旧代码、实验记录与下方旧文档内容保持原样（仅本说明为公开版新增）；其中版本号/测试数字/本地路径等为当时记录。

> **版本策略（2026-12-17）**：当前快照版本为 **0.6.1-snapshot**；正式版目标为 **1.0**。此前 `2.x-dev` 为内部开发迭代号、`0.5-snapshot`/`0.6-snapshot` 为历史快照，仅保留在 CHANGELOG / 历史文档中作为记录；当前安装包、桌面版本、Git 标签与 Release 统一使用 `v0.6.1-snapshot`。

> **Git 仓库 / 推送 / 环境 / 测试说明**：[docs/GIT_WORKFLOW.md](docs/GIT_WORKFLOW.md)（含 `.env`、API Key、远程推送、大文件/密钥忽略规则）

> **Windows 安装包**：GitHub Releases → `luozi-v0.6.1-snapshot-windows-installer.zip`。解压后双击 `install.cmd`（自动创建 `.venv`、安装依赖、隐私输入 API Key、创建桌面快捷方式），然后双击 `start.cmd`。详见 [INSTALL.md](INSTALL.md)。

> **v0.6.1 新增：实时自检监控 + 语义纠错（不再做错还一路执行到底）**：  
> ① **确定性监控 `ActionMonitor`**：每次动作后检查 `ok=false`、画面未变化/未验证、重复点击拦截、打开错误应用、`finish` 被拒等异常；异常时不再让实时模型按旧计划继续，而是注入「自检监控提示」要求它先复盘最新截图、禁止原样重复失败动作、选择纠正动作并重新验证。  
> ② **语义审查 `ActionCritic`（默认开启）**：对“画面变了、verified=true 但可能点错”的视觉动作（click/drag/scroll/type_text/press_key），用 Qwen 视觉模型对比前/后截图 + 用户目标，判断是否点错按钮/进错页面/选错对象/输入错位置；判定 `wrong`/`uncertain` 时同样触发反思。实测把“目标是打开记事本，却仍停留在助手/浏览器界面”的点击判为 wrong（0.95 置信度，约 3.7s）并给出纠正建议。  
> ③ **有限自我纠错**：默认每轮最多 2 次纠正提示（`LUOZI_RECOVERY_MAX`）；仍不通过则升级为只允许 `ask_user` / `finish(success=false)`，并阻止继续动作、阻止虚假 `finish(success=true)`。修正后动作被画面验证则自动恢复并继续；`finish` 被拒也会转为自检提示。  
> ④ **可关闭/可调**：`LUOZI_ACTION_CRITIC=0` 关闭语义审查（只保留零成本的确定性监控）；语义审查会增加约每次视觉动作 1–4s 延迟与少量 token。  
> 全仓 **994 tests OK（3 skipped）**；详见 [docs/SELF_CORRECTION.md](docs/SELF_CORRECTION.md)。

> **v0.6 新增：长文本对话 + 长文本写入 + 结构化系统工具**：  
> ① **长文本对话面板**：独立于实时语音的文本模型通道（`qwen3.8-omni-flash` / Chat Completions，流式输出，默认 `max_tokens=4096`，聊天记录本地保存，支持复制、停止生成、清空/新对话）；无需启动实时监听即可使用。  
> ② **长文本写入当前窗口**：回复可一键插入当前前台窗口（默认 2.5 秒后粘贴，留时间切到目标输入框；保留中文/长文本并恢复原剪贴板）。  
> ③ **结构化系统工具**：明确指令支持列出窗口、切换窗口、读/写剪贴板、读取当前窗口文字（Windows UIA，可降级）、打开 http(s) 链接；显式指令可走快速路由，无需实时语音会话。当前主要用于明确系统指令/接口，**尚未全部接入实时语音模型原生工具调用**；这属于下一阶段 v0.7 的混合感知工作。  
> 全仓 **854 tests OK（3 skipped）**；长文本真实接口实测 984 字中文回答流式完成（13.2s，单次开发实测，不作为性能承诺）。详见 [docs/V06_CONVERSATION_AND_TOOLS.md](docs/V06_CONVERSATION_AND_TOOLS.md)。

> **2026-12-17 恢复后：仅 API 快眼（API-only）**：本地快眼模型/权重、wheels、CUDA/torch 依赖与模型下载脚本已删除；`use-local.cmd`、`requirements-grounding.txt`、`research/grounding/{download_model,fetch_wheels,run_ablation,run_grounding_eval}.py` 不再存在。现在只使用在线 `qwen3-vl-plus` 快眼 + Qwen Realtime + 强制回退规划器；历史章节中的本地模式说明仅作研究归档。

> **纯视觉 · 实时语音 · 快慢双模型 Windows Computer Use Agent**  
> 目标形态是“能听、能看、能动手”的 Windows 桌面操作助手：实时视觉定位仍是主通道；v0.6 起增加剪贴板/窗口/UIA 结构化系统工具与长文本通道，作为明确系统指令与长文场景的补充；不需要语音播报。

![落子 v2.0 悬浮窗](screenshots/overlay-v2.png)

> 这是从 v1.10 升级并清理后的 **唯一保留版本**：按用户 2026-12-17 的决定，旧版 v1.10 工作区、桌面旧备份（`点击`、`版本1.10`）与旧源码包均已移除；当前工作区为 **v2.1.0-dev**（运行环境已迁入 `luozi\.venv`）。桌面保留 v2.0.0→v2.1.0 的各版本快照。

> **v2.0.1-dev 本次优化**：修复“保存类按钮被点两次”的风险——加入重复点击保护、点击后二次敏感变化检测、非点击动作（type_text/press_key/scroll）前后截图验证、`finish` 不再被 `expect_change=false` 或纯自述绕过。全仓 **494 tests OK**；真机复测“保存”按钮：**单击一次命中 → 确认变化 → finish 成功**。详见 [CHANGELOG.md](CHANGELOG.md)。

> **v2.0.2-dev 延迟优化**：启动后端即后台预加载本地快眼（`grounderReady`/`grounderLoadMs`，实测加载+warmup约 **7.3s**，不再占用用户说完第一句话后的等待）；新增 `LUOZI_VAD_TYPE` / `LUOZI_VAD_SILENCE_MS` 可调（可选 `semantic_vad` + 300ms，TTS 6/6 正确）；planner 增加“先调用工具、少说预告、验证后立刻 finish”的速度策略。真机一次“保存”任务：会话开始→点击约 **6.1s**（优化前冷启动约 **10.8s**），其中热快眼点击仍约 **2.8s**。详见 [CHANGELOG.md](CHANGELOG.md)。

> **v2.0.3-dev 快眼 local/API 双模式（默认 API，解决本机卡顿）**：`LUOZI_GROUNDER_MODE=api` 时快眼改走千问在线 `qwen3-vl-plus`，**不再加载本地 4GB 模型/不占显存**；实测 GPU 占用 **5244MiB → 约890MiB**、空闲 **677MiB → 5031MiB**。真机“保存”任务 API 模式：单击命中、`verified=true`、`finish` 成功，`visual_click` 约 **2.45s**。可双击 `use-api.cmd` / `use-local.cmd` 一键切换并重启服务；详见 [docs/GROUNDER_MODES.md](docs/GROUNDER_MODES.md)。

> **v2.1.0-dev 延迟优化大礼包（P0/P1 全部 + P2#2 推测预定位）**：① API 连接复用/预热 + 结果缓存；② API 模型/分辨率 A/B（保留 `qwen3-vl-plus@1024`）；③ ROI 裁剪已实测（省 token，但真机“保存”任务出现误裁→**产品默认关闭 ROI**，`LUOZI_GROUNDER_API_ROI=1` 可开）；④ 验证等待自适应轮询；⑤ Prompt/Schema 压缩 **-24.75%** 字符；⑥ 监听帧率 5→3fps + 语音开始立即强制关键帧；⑦ 语音未结束前用 ASR 部分转写推测目标并提前 grounding（`speculation.py`，命中可复用，失败安全回退）。真机 TTS 对比：`speech_stopped→click` **3.31s vs 无推测 3.89s（约省0.58s）**；文本“保存”任务命中预取、**1次点击、btn_save=1、saved_snapshot=true**。全仓 **597 tests OK**。详见 [docs/LATENCY_OPTIMIZATION.md](docs/LATENCY_OPTIMIZATION.md) 与 [research/latency/report.md](research/latency/report.md)。

> **v2.1.1-dev 速度优先调参**：用户明确“不需要节省 token，只要求快速反应”。监听帧率恢复 **5fps**（保留语音开始关键帧）；推测预定位更激进（max attempts **2→4**、debounce **180→60ms**、TTL **6→8s**、wait **2.0→2.2s**、目标变化阈值 **0.85→0.75**）；ROI 仍默认关闭（只因误点风险，不为省 token）；API 模型/宽度保持 `qwen3-vl-plus@1024`（更快没有可靠替代）；缓存/keepalive/预热/Prompt压缩继续保留（它们也直接降延迟）。

> **v2.2.0-dev 极速路径实验（planner直点 + 并行多grounding）**：按用户要求实现了①慢脑在 `visual_click` 给可选 `approx_point/approx_confidence` 的极速直点路径（默认仅 `high` 置信触发；同时后台快眼兜底/修正），②`HedgedGrounder` 并发多请求。实测结论：**两条路线均未达到可默认启用的安全/速度标准**——实时模型三次只给 `medium` 且坐标不够准；强制允许 medium 时误点相邻控件并出现 false success；hedge2 28目标 p50 反慢6.5%、token2倍。故默认保持 v2.1.1 配置，fastpath 仅高置信门槛（实测未触发）、hedge默认关闭；详见 [docs/FASTPATH_EXPERIMENTS.md](docs/FASTPATH_EXPERIMENTS.md)。全仓 **623 tests OK**。

> **v2.2.1-dev 修复“打开微信却打开 WPS”**：根因是 API grounder 选错任务栏图标 + 像素变化验证把“WPS 打开”当成功 + 用户纠正后重复点同一位置 + finish 不检查前台应用。现新增**应用启动前台窗口验证**（读真实前台窗口标题，不匹配→`app_launch_window_mismatch`，回执带 `foregroundWindow/expectedApp`）、**wrong-app 保护跨新语音**（同点重试被 `duplicate_click_blocked`）、**finish_rejected_wrong_app** 闸门，并收紧 API grounding prompt（不得用WPS等替代微信；不确定返回null）。全仓 **627 tests OK**；详见 [docs/APP_LAUNCH_VERIFICATION.md](docs/APP_LAUNCH_VERIFICATION.md)。

> **v2.2.2-dev 继续修复打开微信**：本机微信已安装但不在任务栏、桌面图标被窗口遮挡；新增**应用启动系统兜底**——识别“打开某应用/桌面某图标”意图时，优先从开始菜单快捷方式 `os.startfile` 启动并等待前台窗口匹配（`app_launched_via_system`，无需点图标/等grounding；`LUOZI_SYSTEM_APP_LAUNCH=0` 可关）；键盘 Win 搜索启动也纳入 finish 前台窗口校验。真机复测“打开微信”成功：Win搜索→输入微信→回车→前台窗口=微信→finish；无WPS。全仓 **629 tests OK**。详见 [APP_LAUNCH_VERIFICATION.md](docs/APP_LAUNCH_VERIFICATION.md)。

> **v2.2.3-dev 修复“只答话不操作”**：模型只承诺“好的，开始。我现在就去…”却零工具调用时，引擎检测本轮 **0 工具调用 + 行动请求 + 承诺文本**，自动发系统催办“不要只说明，立即操作，否则 ask_user/如实说明”；每轮最多2次，仍不执行则广播错误；聊天/问句/已有工具调用不触发。全仓 **633 tests OK**；详见 [TEXT_ONLY_NUDGE.md](docs/TEXT_ONLY_NUDGE.md)。

> **v2.2.4-dev “时动时不动”强化**：真实模型高置信 fastpath 又会点错（DeepSeek→Youdao）→ **fastpath 默认关闭**；催办不再要求用户最后一句是行动请求（位置提示/纠正也覆盖）、每轮上限3、承诺检测收紧避免“你好”误触发；应用别名新增 DeepSeek 及ASR变体，`打开DeepSeek` 走系统启动/Win搜索+前台窗口校验。真机“打开DeepSeek”成功、无有道误点、`fastpath.used=0`。全仓 **634 tests OK**。详见 [TEXT_ONLY_NUDGE.md](docs/TEXT_ONLY_NUDGE.md) / [FASTPATH_EXPERIMENTS.md](docs/FASTPATH_EXPERIMENTS.md)。

> **v2.2.5-dev 催办补强**：用户明确行动指令后助手只回“好的/收到/行/可以/OK”等纯确认且零工具调用，也会自动催办；对“你好+好的”闲聊不触发。engine集成29；全仓 **635 tests OK**。

> **v2.3.0-dev 不再催办：强制工具回退规划器**：用户反馈催办没用——实时模型若只发承诺文本、零 function call，再问同一模型仍可能不执行（且 Realtime API 不支持 `tool_choice=required`）。现改为：零工具文字回合触发离线 `qwen3.8-omni-flash` **强制工具调用**（`tool_choice:"required"`、`enable_thinking:false` + 当前截图/最近上下文），引擎**直接执行**返回的工具，并把执行结果通知实时模型继续/finish；每轮最多4步；用户说“先不要动手/只告诉我”不触发；`LUOZI_FALLBACK_PLANNER=0` 可关。旧催办路径已删除。全仓 **641 tests OK**；详见 [FORCED_FALLBACK_PLANNER.md](docs/FORCED_FALLBACK_PLANNER.md)。

> **v2.3.1-dev 修复强制规划器真实错误**：上线后回退触发 HTTP400 `'function' is a required property ... tools.0`——Realtime 扁平 tools 不能直接发 Chat Completions；新增 `normalize_tools` 转嵌套 schema（真实API带图重测2.28s成功返回DeepSeek visual_click）。同时修复回退规划器误选Luozi悬浮窗红色停止按钮、以及 `_expected_launch_app` 把非应用按钮劫持成启动DeepSeek的问题（收紧+三层悬浮窗拒绝）。真机回退端到端 used=1/ok=1/failed=0。全仓 **643 tests OK**。

---

## 0. 本轮完成了什么

用户的要求是：“**按纯视觉、实时语音、快慢双模型的方向开始进行，尽量多开对话一起工作**”。本轮以 8 个并行工作流完成从“调研 → 模型真实推理 → 模块实现 → 引擎集成 → 真机测试”的第一阶段。

| 工作流 | 结果 |
|---|---|
| Skydive / Freefall 事实调研（外部资料，仅参考） | [RESEARCH_SKYDIVE.md](docs/RESEARCH_SKYDIVE.md)：外部项目协议/媒体参数/双模型设计蓝本；参考源码快照已移除，仓库不含其源码 |
| 本地纯视觉 grounding | 真实跑通 **Qwen3-VL-2B-Instruct**；76 目标合成基准最高 **93.42% hit / 81.58% center / p50 1.51s**（bf16）；适配器/契约/67 tests |
| 自适应连续视觉流 | [vision_stream.py](vision_stream.py)，1/5/12fps 三档 + diff/keyframe/丢旧帧；真实主屏基准；40 tests |
| 纯视觉快慢双模型协议 | [vision_policy.py](vision_policy.py)、[vision_prompt.py](vision_prompt.py)：planner 不报坐标；快眼 preview/click/verify/低置信度不盲点；79 tests |
| 语音打断/纠错状态机 | [voice_intents.py](voice_intents.py)：168 tests，600 subTests；“停止/暂停/往右一点/重试/撤销/改口”等 |
| 遥测 + 合成评测 + 打分器 | [telemetry.py](telemetry.py)、[eval/](eval)、`datasets/synth_grounding`（6 图 76 目标）；56 tests |
| Windows UI 交互靶场 | [benchmarks/ui_gallery.py](benchmarks/ui_gallery.py)：36 目标、6 个内置任务；71 tests；真实输入 smoke 11/11 |
| 引擎集成（含 v2.0.1 P0 修复） | `LUOZI_VISION_MODE=pure`：Qwen planner + `FastVisualPointer` + 本地 HF grounder + 自适应流 + 重复点击保护 + 通用动作验证 + `finish` 证据门控；13 个集成 tests |

总计 **643 个 unittest 通过（2 skipped，均为真实桌面 smoke opt-in）**；已有多次真实纯视觉点击任务成功，其中“保存”按钮从 v2.0.0 的重复点击（`btn_save=2`）修复为 v2.0.1 的单击命中（`btn_save=1`）；v2.0.3 起默认 API 快眼模式，显存/卡顿明显下降；v2.1 加入连接复用、缓存、自适应验证、Prompt 压缩与推测预定位；v2.2 修复打开应用误点/虚假成功、真机打开微信/DeepSeek成功、默认关闭未校准的fastpath直点；v2.3 用“强制工具回退规划器”真正执行，不再依赖催办，并修复工具schema/悬浮窗误选。

---

## 1. 核心设计：纯视觉为主，UIA/OCR 仅兜底

v1.10 为了修正坐标误差加入了 `click_text`（RapidOCR 全屏约 4.4s）、`open_app`（Win 搜索）与准星闭环；它们是有效的工程补救，但目标从“复刻 Skydive”偏向“可靠 RPA”。

v2.0 改回以**纯像素视觉**为核心：

```text
用户语音（连续流）
        ↓
慢脑 Planner（Qwen Realtime，文本输出，无 TTS）
   只输出“目标描述/键盘/文本/完成”，禁止输出 x,y、禁止 OCR/UIA
        ↓  visual_click(target="桌面左上角红色圆形图标")
快眼 FastVisualPointer + 本地 Qwen3-VL-2B-Instruct（纯画面 → bbox/point）
   置信度门控 → 可选准星预览 → 真实鼠标点击 → 新帧验证
        ↓
WindowsActionExecutor（真实鼠标键盘/剪贴板中文输入）
        ↓
新帧持续回流 + 结果回执 → 慢脑决定完成 / 重试 / 失败
```

**不是纯视觉的地方（仅限动作/工程层）**：

- 键盘快捷键、剪贴板中文输入（文本粘贴不依赖像素定位）
- 可选的 v1.10 工具（OCR `click_text`、`open_app` 等）仍保留在代码中作为兼容 fallback，但 v2.0 默认 prompt/tools 不暴露它们
- 画面仍以应用层 JPEG 帧送入 Qwen WebSocket，不是 H.264/WebRTC 视频流（真正 Skydive 形态的下一阶段目标）

---

## 2. 当前已落地能力

### 2.1 纯视觉 Agent 核心 — `vision_policy.py`

- `FastVisualPointer`：grounder 结果规范化 → 置信度门控 → 预览/点击 → 新帧变化验证
  - 置信度 `None` 或低于阈值：**绝不点击**，返回 `needs_clarification`
  - 点击后新帧无明显变化：`ok=True, executed=True, verified=False`，**不自动重点**
  - 只对 grounding 失败/未派发/执行器失败重试 1 次
- `PureVisionAgent`：planner/verify/stop/undo 的完整循环（目前作为协议与下一阶段路由 B；本轮线上 route A 是 Qwen 直接工具调用 + engine）
- 9 个纯视觉 planner 工具：`visual_click`、`visual_move`、`type_text`、`press_key`、`scroll`、`drag`、`wait`、`finish`、`ask_user`
- Planner 系统提示：[vision_prompt.py](vision_prompt.py)，schema 严格禁止坐标参数

### 2.2 本地“快眼” — `grounding/`

- 后端：`Qwen/Qwen3-VL-2B-Instruct`（Apache-2.0，4.26GB，本地权重在 `research/grounding/models/`，**不提交 git**）
- 硬件：RTX 4050 Laptop 6GB，CUDA torch 2.6.0+cu124 / transformers 4.57.6
- 快速设置：bbox-only JSON prompt、`max_new_tokens=32`、greedy、bf16 不量化（本机默认）或 4bit
- [grounding/base.py](grounding/base.py)、[grounding/hf_grounder.py](grounding/hf_grounder.py)
- 环境变量：`LUOZI_GROUNDER_MODEL`、`LUOZI_GROUNDER_QUANTIZATION`（`none`/`4bit`/`auto`）、`LUOZI_GROUNDER_DTYPE`、`LUOZI_GROUNDER_MAX_NEW_TOKENS`、`LUOZI_GROUNDER_PROMPT_VARIANT`、`LUOZI_GROUNDER_LOCAL_ONLY`
- 详细模型选型、真实评测、消融、复现与失败记录：[GROUNDING_MODELS.md](docs/GROUNDING_MODELS.md)

### 2.3 连续自适应视觉流 — `vision_stream.py`

- 三档模式：idle ~1fps、listening ~5fps、acting ~8–12fps
- `always_send_routes=("acting",)` 用于闭环动作期间每帧编码；UI 预览在 engine 中节流到 ~2fps
- 变化检测 64×40 灰度 diff，对比上一张**已编码**帧；静止不浪费编码
- 真实 2560×1600 基准（1024 宽 12fps 每帧编码）：**11.90fps，0 丢帧，平均 60.9KB/帧，CPU ~42.5%**；详细见 [VISION_STREAM.md](docs/VISION_STREAM.md)
- 引擎集成参数：`LUOZI_STREAM_WIDTH=1024`、`LUOZI_LISTENING_FPS=5`、`LUOZI_ACTING_FPS=8`、`LUOZI_CHANGE_THRESHOLD=0.5`

### 2.4 引擎纯视觉模式 — `engine.py`（本轮新增集成）

- `LUOZI_VISION_MODE=pure` 为 luozi 默认；设为 `v1` 可回退 v1.10 的 OCR/准星工具集
- `QwenRealtime` 支持传入 v2 instructions/tools
- 真实路由：`visual_click` / `visual_move` / `drag(from_target,to_target)` / `scroll(target)` → `FastVisualPointer` + 本地 grounder；`type_text`/`press_key`/`wait` 复用真实执行器
- 工具回执清理：Planner 只收到结构化结果（ok/executed/verified/confidence/reason/error），**收不到 bbox/center 坐标**
- **重复点击保护**：一次 `visual_click` 已派发但未确认变化时，记录位置；若模型在 8 秒内再次请求点击相近位置（±18px/1024 帧）→ 先重新 grounding 比对，若相同则**不发送第二次物理点击**，返回 `duplicate_click_blocked` 并提示检查/询问用户；用户新发声或输入会清除保护
- **点击二次敏感变化检测**：`FastVisualPointer` 常规验证未看到变化时，再用更敏感的全局帧差（`global_mean_diff=0.05`、`changed_ratio=0.00008`、容差3）补查一次，可发现保存状态文字等小范围更新；只有真实像素差才标 `verified=true`
- **通用动作验证**：`type_text` / `press_key` / `scroll` 捕获动作前后截图并比较；检测到画面变化才记 `verified=true`，回执与悬浮窗日志会注明“已确认画面变化 / 未观察到画面变化”
- **强化 `finish` 证据门控**：纯视觉模式下，只要有动作历史，最近一个“证据相关动作”（点击、拖拽、输入、按键、滚动）必须 `verified=true`；只移动准星/等待、或 `expect_change=false` 但无后续实际变化证据，均不能 `finish(success=true)`；应继续验证、`ask_user` 或如实 `finish(success=false)`
- **完成延续提示**：动作验证通过后给 planner 的 `hint` 明确要求：若已达成最终状态，立即调用 `finish(...)`，只回文字不算结束（修复真机“点完只回复不 finish”的偶发）
- 音视频协议门控：只在 `listening`/`executing` 向 Qwen 送帧；`speech_stopped/commit` 后停止送帧，动作后发新鲜帧；长工具执行期间暂停送麦克风，避免 VAD 使 function call id 失效
- 启动会后台 warmup 本地 grounder（加载 + 一次空白推理）
- 默认置信度阈值 `LUOZI_CONFIDENCE_THRESHOLD=0.70`（合成校准起点；可调）
- 仍保留 `open_app`/OCR 等 v1 fallback，但纯视觉 prompt 不暴露

### 2.5 语音交互（模块已就绪，引擎接线下一阶段）

[voice_intents.py](voice_intents.py)、[VOICE_INTERACTION.md](docs/VOICE_INTERACTION.md)：

- 纯中文规则 + 状态机：stop/pause/resume/retry/correct/confirm/undo/new_task/continue
- 支持流式碎片（“往右”+“一点”）、待确认、改口、撤销栈；不把“不要保存”误判为 stop
- 168 个 unittest + 600 个 subTest 全过
- 目前**尚未在 engine 的真实音频循环中启用 hooks**；当前停止仍由 Qwen VAD/双击 Esc/停止按钮实现

### 2.6 遥测、评测、UI 靶场

- `telemetry.py` JSONL/脱敏/timer；`eval/metrics.py` 任务成功率、false-success、p50/p95；`eval/score_grounding.py`
- 合成 grounding 数据集：`datasets/synth_grounding/` 6 张 1024×640、76 个目标（27 个无文字图标）
- `benchmarks/ui_gallery.py`：Windows 原生 36 目标靶场，可自动输出 groundtruth/state/saved；支持 6 个内置任务与真实输入 smoke
- 报告：[EVAL_HARNESS.md](docs/EVAL_HARNESS.md)、[benchmarks/README.md](benchmarks/README.md)
- 注意：telemetry 尚未接入 engine；目前真实任务级 traces 不是自动生成的

---

## 3. 真机实测结果（诚实版）

### 3.1 Qwen Realtime 连续视觉流（真实 TTS 语音，30/30 正确）

测试：合成图含大号数字或彩色按钮；Windows TTS 实时 16k 音频；每档 6 题（3 数字 + 3 颜色），全新会话、text-only。

| 帧流 | 答对率 | 首响应 p50 | 总时延 p50 | 平均 input tokens | 平均 video tokens | 均费/次 | error |
|---|---:|---:|---:|---:|---:|---:|---:|
| 单帧基线 | 100% (6/6) | 1.736s | 1.768s | 750.5 | 640 | ¥0.00131 | 0 |
| 1fps | 100% | 1.962s | 1.978s | 2034.5 | 1920 | ¥0.00324 | 0 |
| 4fps | 100% | 1.947s | 1.979s | 2034.5 | 1920 | ¥0.00324 | 0 |
| 8fps | 100% | 1.932s | 1.971s | 2034.5 | 1920 | ¥0.00324 | 0 |
| 10fps | 100% | 1.963s | 1.986s | 2034.5 | 1920 | ¥0.00324 | 0 |

关键发现：

- 1–10fps 的 video_tokens 实测恒为 1920（单帧 640），因此 **1–10fps 费用相同**；连续流总费用约单帧 2.47 倍
- 时延中约 1.5s 是 VAD 静音等待；TTS 句内 0.9s 停顿在默认 450ms VAD 下会被切成两轮 → 生产建议 silence_duration_ms 450–800ms/semantic VAD，并端到端复测
- `speech_started` 前的帧不进本轮；commit 后继续送帧会偶发 `append image before append audio` → engine 已按此门控
- 结论：默认连续流 **4fps**，动作/快速变化时短时 8fps；不要常驻 10fps。详见 [QWEN_CONTINUOUS_EVAL.md](docs/QWEN_CONTINUOUS_EVAL.md)

### 3.2 本地快眼 Qwen3-VL-2B-Instruct（合成 76 目标，非真实桌面）

| 配置 | top-1 hit | center≤16px | IoU≥0.5 | mean / p50 / p95 ms |
|---|---:|---:|---:|---:|
| 4bit + label 模板 + 64tok（原默认） | 66/76=86.84% | 75.00% | 67.11% | 2750 / 2744 / 3361 |
| 4bit + bbox-only + 32tok（稳妥默认） | 67/76=88.16% | 77.63% | 71.05% | 1991 / 1945 / 2407 |
| **bf16 不量化 + bbox-only + 32tok（本机引擎默认）** | **71/76=93.42%** | **81.58%** | **80.26%** | **1546 / 1510 / 1853** |

- 76/76 解析成功，0 错误；最弱：`light_desktop_files` 13/17；失败多是整行宽框、小图标、搜索框 vs 放大镜
- bf16 显存 allocated~4.06GB，峰值4.32GB，6GB卡仅余0.4–0.8GB；**4bit 只占~1.5GB，是稳妥回退**：
  `set LUOZI_GROUNDER_QUANTIZATION=4bit`
- 延迟目标 p50<300ms / p95<800ms **未达到**；当前 2B VLM 是 1.5–2s 的“中速眼”，受 CPU 竞争可慢1.5–2倍。下一步 point-only/裁剪/缓存/更强专用模型。
- 完整数据：[GROUNDING_MODELS.md](docs/GROUNDING_MODELS.md) §7

### 3.3 真实纯视觉端到端（本轮新跑）

环境：`benchmarks/ui_gallery.py --seed 2026 --geometry 1000x620+1460+60`（窗口在右侧，不与悬浮窗重叠）；Qwen Realtime planner + 本地 bf16 grounder + Windows 执行器；输入为文字。

1. **红色圆形图标（成功）**
   - `visual_click` → 纯视觉定位中心(949,101)/(1024帧) → 置信度0.73 → 点击 → **新帧确认变化**
   - 靶场 `click_counts.icon_red_circle = 1` ✅；动作含冷启动加载，`latency_ms=13550`
2. **“隐私政策”链接（失败但未虚报）**
   - 置信度0.63，点击到(1503,504)，真实目标中心≈(1774.5,522) → 未命中、无变化
   - 回执 `verified=false`；模型文字说“变化不明显，我确认一下”；靶场 `link_privacy=0`
   - 据此把默认阈值提高到 **0.70**，此类低置信度点击将被阻止
3. **“保存”按钮（命中但重复点击）**
   - 置信度0.74，定位中心(622,247)/(1024帧) → 物理(1555,618) ≈ 真实按钮中心；命中 ✅
   - 但按钮触发的小范围状态变化不被画面 diff 识别 → 模型换描述重试同一位置，又点一次；靶场 `btn_save=2`、`saved_snapshot=true`
   - 暴露下一阶段必须修：**状态级 verifier**（不能只靠像素变化阈值）与**重复点击保护**

### 3.3.1 v2.0.1-dev 修复后真机复测（2026-12-17）

- **“保存”按钮**：Qwen 自动流程 `visual_click` → 置信度 **0.73** → 定位 (622,248)/(1024帧) → **只产生 1 次 click**；回执“并已看到变化”（`verified=true`）→ 模型立即调用 `finish` 成功
  - 靶场状态：`click_counts.btn_save = 1`，`saved_snapshot = true` ✅
  - 不再重现 v2.0.0 的 `btn_save=2` 重复点击
- **低置信度安全失败**：另一次模型把保存按钮误描述成“右上角附近的蓝色保存按钮”，grounder 返回低置信度 → 未点击、未完成、靶场状态不变（安全但需更好的目标描述）
- **单元/集成证据**：13 个 engine 集成测试覆盖重复点击阻止、同次不同位置重试允许、新用户文本清除保护、`expect_change=false` 不能绕过验收、无动作证据拒绝 finish、`type_text` 验证通过后允许 finish 等

结论：第一版纯视觉真实链路已打通，v2.0.1 已关闭最危险的“重复点击 + 自述完成”两个直接风险；但**状态级语义 verifier、真实误点率、速度**仍是下一阶段的核心问题。

### 3.3.2 v2.0.2-dev 延迟优化实测

- **启动预加载**：后端启动后后台加载快眼，`grounderReady=true` 且 `grounderLoadMs=7343`（含 `warmup(run_inference=True)`）；不再在用户说完第一句后才等模型加载
- **真机“保存”任务复测**（Qwen 自动、grounder 已预加载）：
  - `visual_click` 1 次，置信度 0.74，`verified=true`，`finish` 成功；靶场 `btn_save=1`、`saved_snapshot=true`
  - 会话开始 → 点击动作约 **6.07s**（v2.0.1 冷启动同一路径约 **10.77s**，含会话连接等开销，单样本）
  - 单击动作自身 `latency_ms=2832`（热快眼 + 确认 + finish 前）；`grounder` 仍是主要耗时
  - `firstResponseMs=3078` 是“function_call_arguments.done”时间，与旧版文字预告先到时统计口径不完全可比；云端 Qwen 推理仍有明显随机波动
- **VAD 探测**（真实 TTS，非真人麦克风，v2.0.2 当时）：`server_vad@450ms` 与 `semantic_vad@300ms` 在 6 个问题均 6/6 正确；semantic 300ms 的 `vad_hangover` 约 0.275–0.307s、`created_after_speech_stopped` 约 0.28–0.53s（偶发 1.05s）。v2.0.2 暂保留 `server_vad@450ms`；v2.1.0 已默认切到 `semantic_vad@300ms`（见下）。
- **结论**：预加载消除本地快眼的 7s 冷等待；VAD 可调最多再省约 0.1–0.2s；planner 速度提示可减少无谓承诺文本。云端 Qwen “思考”延迟（约 0.7–3s 波动）+ 本地快眼（约 1.5–2.8s）仍是主要延迟，不能靠 prompt 完全消除。

### 3.4 单测/基准总览

- 全仓 `unittest discover -s tests -p "test_*.py"`：**643 tests OK（2 skipped）**
- 其中：grounder契约67、vision_policy80、vision_stream40、voice_intents168、telemetry/eval56、ui_gallery71、engine集成29、action_planner强制规划8、API grounder31、Prompt压缩24、推测预定位45、自适应验证4、并行grounding20
- `ui_gallery --self-test`：36 checks 全通过；真实输入 smoke 11/11（见 `benchmarks/out/smoke/`）
- `vision_stream` 真实主屏基准见 [VISION_STREAM.md](docs/VISION_STREAM.md)

---

## 4. 快速启动（v2）

本机工作区具备重建后的 API-only `.venv` 与全部 API 依赖，可直接：

```powershell
cd D:\APP\deepseek\许愿池\luozi
.\start.cmd
```

启动后：本地后端 `http://127.0.0.1:8766/`，健康检查 `/api/health` 中 `"app":"Luozi"`；屏幕悬浮窗标题 **落子 Luozi**。点“开始实时监听”即可。

新机器/重装依赖（API-only）：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

当前运行环境（本机已就绪）：API-only 依赖（fastapi/uvicorn/websockets/requests/pillow/mss/pyautogui/sounddevice/numpy/rapidocr 等）；**不含 torch/CUDA/本地快眼模型**。`use-api.cmd` 设置 API 模式并重启服务；不再提供本地模式。

### 每次发版到桌面

从 v2.0.0-dev 起，每次更新版本都必须同步生成桌面版本文件夹。更新 `VERSION` 后运行：

```powershell
cd D:\APP\deepseek\许愿池\luozi
powershell -NoProfile -ExecutionPolicy Bypass -File tools\release_to_desktop.ps1
```

会在桌面生成 `版本<当前VERSION>`（当前为 `D:\User\Desktop\版本2.1.0-dev`）：包含源码、文档、测试、评测数据；排除模型权重/venv/wheels/日志。脚本会在本机为 `.venv` 与研究模型创建目录联接，因此桌面副本可直接双击 `start.cmd`；移动或分享前请删除联接并按 README 重装。

发布脚本不会修改桌面上的其他文件；如需重发同一版本，显式加 `-Force`。

### 常用环境变量

| 变量 | 默认 | 说明 |
|---|---|---|
| `DASHSCOPE_API_KEY` | 用户环境变量 | Qwen API Key（**绝不写入源码**） |
| `LUOZI_VISION_MODE` | `pure` | `pure` = 纯视觉；`v1` = 旧工具集 |
| `LUOZI_GROUNDER_QUANTIZATION` | `none`（本机 bf16） | 显存不足改 `4bit`（更稳，稍慢/精度略降） |
| `LUOZI_GROUNDER_DTYPE` | `auto` | CUDA 支持 bf16 时用 bfloat16（RTX 4050），否则 float16（如 GTX 1080 Ti / Pascal） |
| `LUOZI_CONFIDENCE_THRESHOLD` | `0.70` | 低于此值不自动点击 |
| `LUOZI_PRELOAD_GROUNDER` | `1` | 后端启动即预加载快眼；设 `0` 可关闭（空闲时不占显存） |
| `LUOZI_VAD_TYPE` | `semantic_vad` | v2.1 默认；可回退 `server_vad`（真人麦克风建议自测） |
| `LUOZI_VAD_SILENCE_MS` | `300` | v2.1 默认；A/B 对照可设 `450`（配 server_vad） |
| `LUOZI_GROUNDER_MODE` | 文件/`grounder_mode.txt`（当前 `api`） | `api`=在线快眼不占显存；`local`=本地 Qwen3-VL-2B（约4GB显存） |
| `LUOZI_GROUNDER_API_MODEL` | `qwen3-vl-plus` | API 快眼模型；也可试 `qwen3.8-omni-flash`（需关思考） |
| `LUOZI_GROUNDER_API_MAX_WIDTH` | `1024` | API 上传前最大宽度；超宽自动缩小并按整屏坐标还原 |
| `LUOZI_GROUNDER_API_ROI` | `0`（v2.1 产品默认关闭） | 设为 `1` 启用自然语言空间词 ROI；基准省 token但无延迟收益，真机曾误裁 |
| `LUOZI_GROUNDER_API_CACHE` / `_CACHE_TTL` | `1` / `8s` | 同帧+同 target 成功结果缓存（仅 ok，返回副本） |
| `LUOZI_GROUNDER_API_KEEPALIVE` / `_WARMUP` | `1` / `1` | 复用 requests.Session；warmup 无 token GET 预热连接 |
| `LUOZI_SPECULATION` | `1` | 语音未结束前部分转写推测目标并预定位；`0` 一键回退 |
| `LUOZI_SPECULATION_MAX_ATTEMPTS` | `4` | v2.1.1 速度优先：每句最多预取次数（更多 token 换更早命中） |
| `LUOZI_SPECULATION_DEBOUNCE_S` / `_TTL_S` / `_WAIT_S` | `0.06` / `8` / `2.2` | 更早发预取、更长有效期、更久等在飞预取 |
| `LUOZI_SPECULATION_CHANGE_THRESHOLD` | `0.75` | 目标增长更容易触发新预取 |
| `LUOZI_PLANNER_FASTPATH` | `0`（v2.2.4默认关闭） | 慢脑 `approx_point` 直点极速路径；真实高置信曾误点DeepSeek→Youdao，校准前不默认开；`1`可实验 |
| `LUOZI_FASTPATH_CONFIDENCES` | `high` | 允许的 approx_confidence；**medium实测误点，不建议** |
| `LUOZI_HEDGE` / `LUOZI_HEDGE_N` | `0` / `2` | 并行多grounding（v2.2实验）：默认关闭；实测无收益/慢6.5% |
| `LUOZI_SYSTEM_APP_LAUNCH` | `1` | v2.2.2：识别到“打开微信”等启动意图时用开始菜单快捷方式启动并验证前台窗口；`0`=严格纯视觉点图标 |
| `LUOZI_SYSTEM_LAUNCH_TIMEOUT_S` | `4.0` | 系统启动后等待前台窗口匹配目标应用的秒数 |
| `LUOZI_FALLBACK_PLANNER` | `1` | v2.3：实时模型零工具文字回合时启用离线强制工具规划器；`0` 关闭 |
| `LUOZI_FALLBACK_PLANNER_MAX` | `4` | 每用户轮最多触发回退执行的步数 |
| `LUOZI_FALLBACK_PLANNER_MODEL` | `qwen3.8-omni-flash` | 离线强制工具规划器模型（Chat Completions + tool_choice=required） |
| `LUOZI_VERIFY_ADAPTIVE` / `LUOZI_VERIFY_POLL_MS` | `1` / `100,120,140` | 点击后验证自适应轮询（首次变化即返回） |
| `LUOZI_SECONDARY_VERIFY_POLL_MS` | `100,120` | 点击未验证时的敏感全局差二次补查 |
| `LUOZI_GENERIC_VERIFY_POLL_MS` | `100,140,180` | type_text/press_key/scroll 前后帧验证轮询 |
| `LUOZI_POST_ACTION_FRAME_DELAY` | `0.12` | 动作后推新帧前的等待（旧0.28） |
| `LUOZI_STREAM_WIDTH` | `1024` | 连续视觉流目标宽度 |
| `LUOZI_LISTENING_FPS` / `LUOZI_ACTING_FPS` | `5` / `8` | 采集帧率；v2.1.1 监听恢复5fps，`speech_started` 立即请求关键帧 |
| `LUOZI_GROUNDER_MODEL` | 本地模型目录 | 换模型时设 |
| `LUOZI_GROUNDER_LOCAL_ONLY` | 未设 | 部署时建议 `1` 离线安全 |

> v2.1 qwen_client 默认 `semantic_vad` + `silence_duration_ms=300`：TTS基准12/12正确、等到句尾时 first response p50约0.60s vs server450约0.99s；真机引擎+TTS E2E中 semantic 将带停顿的整句保留在一个turn（3.31s），server450 把它切成两轮（4.77s）。注意这是TTS证据；真人麦克风若出现切句/抢答，可设 `LUOZI_VAD_TYPE=server_vad`、`LUOZI_VAD_SILENCE_MS=450` 回退。

---

## 5. 已知限制 / 下一步（按优先级）

1. **真实桌面准确率尚未达标**：合成93%不是真机；`ui_gallery` 真机有隐私链接误点记录；v2.1 在真实“保存”任务中验证了 ROI 误裁（点中相邻“打开确认对话框”，随后将 ROI 产品默认关闭）。仍需状态级**语义** verifier、真实30–50次基准与更多误点/恢复统计。
2. **快眼仍偏慢**：API 热 `visual_click` 约2.3–2.6s，基准 API grounding p50约1.2–1.5s、p95约2.1s；A/B 显示缩到768/640几乎不提速，`qwen3.8-omni-flash`长尾严重（p95>7–11s）不适合交互。下一步：point-only 输出、ROI 精准化/两阶段、或更强的专用 grounding 模型。
3. **显存/模式取舍**：本地 bf16 在6GB卡占用约5.2GB、空闲仅0.5–0.7GB，容易让桌面卡顿（v2.0.3 默认切到 API 后 GPU 占用约0.9GB、空闲约5GB）；本地模式 OOM 时回退 4bit。API 模式需网络并按次消耗线上 tokens，且 confidence 默认0.85为非校准启发值。
4. **证据验证仍是启发式**：v2.0.1 已加入通用前后帧比较与重复点击保护，但“像素变化”不等于“语义正确”（如动画/光标可能造成变化；无变化的正确操作仍可能被保守拒绝）；最终应以状态级断言/PureVisionAgent verifier 为主。
5. **语音打断状态机未接入 engine**：`voice_intents.py` 已实现测试；需接 VAD 片段、`_abort`、动作取消、撤销记录与 UI 广播。
6. **telemetry 未自动记录**：需要接 engine/grounder 以生成真实任务 traces、false-success、p50/p95。
7. **架构仍是 JPEG/WS 而非 H.264/WebRTC**：当前是 Skydive 应用层近似；真视频流需后续原生管线（可参考 Freefall）。
8. **无 TTS（符合需求）**；单显示器、未全面覆盖多屏/DPI/提权窗口。
9. **安全**：纯视觉 agent 会真实操作桌面且无二次确认（用户要求）；保留停止按钮/Esc×2/fail-safe；高风险操作仍可能发生。
10. **推测预定位（P2#2）的边界**：仅根据 ASR 部分转写做保守猜测并预取，绝不直接点击；不匹配/帧变/过期/失败/超时自动回退。v2.1.0 实测会浪费一次 API 预取（TTS：attempts=2、hit=1、wasted=1；文本输入：attempts=1、hit=1、wasted=0）；v2.1.1 为了更快把每句最多预取次数2→4、debounce180→60ms（用更多token换更早开始预取），未改变安全回退。语音短指令的提前量不如长句；默认开，若想降成本可设 `LUOZI_SPECULATION=0` 或 `MAX_ATTEMPTS=1`。
11. **VAD 尚未完成真人麦克风 A/B**：TTS 上 `semantic_vad@300` 更快且引擎TTS E2E更完整，v2.1 已将其设为默认；但两种 VAD 在部分TTS题仍会提前截断，真人麦克风可能不同。若出现切句/抢答，设 `LUOZI_VAD_TYPE=server_vad`、`LUOZI_VAD_SILENCE_MS=450` 回退。
12. **v2.2 极速路径未达默认启用标准**：实时模型直点坐标不可靠——medium时曾误点WPS，**high时又曾把DeepSeek点成Youdao**；并行hedge2无延迟收益、mean/p50反慢、token2x。v2.2.4 起 **`LUOZI_PLANNER_FASTPATH=0` 默认关闭**、`LUOZI_HEDGE=0`；详见 [FASTPATH_EXPERIMENTS.md](docs/FASTPATH_EXPERIMENTS.md)。

13. **打开应用类任务：前台窗口验证 + 系统启动器兜底，但仍非万能**：只对已知23组应用别名+启动意图生效；系统兜底依赖开始菜单快捷方式，找不到/超时会回退视觉；未知应用、页面内跳转仍可能误判。窗口标题为空时回退视觉证据。`LUOZI_SYSTEM_APP_LAUNCH=0` 可切回严格纯视觉点图标。详见 [APP_LAUNCH_VERIFICATION.md](docs/APP_LAUNCH_VERIFICATION.md)。
14. **“只说不做”已改为强制工具回退执行**：实时模型零工具文字回合触发离线 `qwen3.8-omni-flash`（`tool_choice:"required"`+截图/上下文）返回真实工具，引擎直接执行后通知实时模型继续/finish；每轮最多4步；“先不要动手/只告诉我”不触发。仍非万能：规划器也可能选错；额外约3.1k input tokens/次；长会话上下文膨胀（5万–14万tokens）未压缩。详见 [FORCED_FALLBACK_PLANNER.md](docs/FORCED_FALLBACK_PLANNER.md)。

---

## 6. 项目结构

```text
luozi/
├─ engine.py                   v2 引擎：pure 路由 + 连续流 + grounder 集成 + finish 门控
├─ qwen_client.py              Qwen Realtime 客户端（支持传入 v2 instructions/tools）
├─ vision_prompt.py            纯视觉 Planner 系统提示 + 9 工具 schema（无坐标）
├─ vision_policy.py            FastVisualPointer / PureVisionAgent / verifier 协议
├─ speculation.py               P2#2 推测预定位包装器（ASR部分转写→预取→安全回退）
├─ grounding/                  纯视觉 GUI grounding 契约 + HFGrounder（Qwen3-VL）+ ApiGrounder（在线 qwen3-vl-plus）
├─ vision_stream.py            自适应连续屏幕帧流
├─ voice_intents.py            语音打断/纠正/撤销状态机
├─ executor.py                 真实 Windows 鼠标键盘执行器（复用 v1.10）
├─ overlay.py                  Tk 原生置顶悬浮窗（已品牌化为 落子 Luozi）
├─ capture.py                  v1.10 采集/网格/准星（fallback）
├─ server.py / static/         FastAPI + 可选网页仪表盘（品牌化）
├─ telemetry.py / eval/        遥测、指标、grounding 打分器
├─ datasets/synth_grounding/   6 张合成图 + 76 目标 GT（可复现）
├─ benchmarks/                 ui_gallery 真实 Windows 靶场 + smoke 证据
├─ experiments/                Qwen 帧率/连续流真实评测、vision_stream 基准
├─ research/
│   └─ grounding/              历史研究卡片/结果（本地模型、wheels、下载/评测脚本已移除）
├─ tests/                      643 个 unittest
├─ docs/                       架构、调研、模型、协议、语音、评测报告
├─ start.cmd / stop.cmd        一键启动/退出
├─ requirements.txt            基础依赖
└─ VERSION                     2.0.0-dev
```

关键文档：

- [ARCHITECTURE_V2.md](docs/ARCHITECTURE_V2.md)
- [RESEARCH_SKYDIVE.md](docs/RESEARCH_SKYDIVE.md)
- [GROUNDING_MODELS.md](docs/GROUNDING_MODELS.md)
- [VISION_STREAM.md](docs/VISION_STREAM.md)
- [PURE_VISION_PROTOCOL.md](docs/PURE_VISION_PROTOCOL.md)
- [VOICE_INTERACTION.md](docs/VOICE_INTERACTION.md)
- [EVAL_HARNESS.md](docs/EVAL_HARNESS.md)
- [QWEN_CONTINUOUS_EVAL.md](docs/QWEN_CONTINUOUS_EVAL.md)

---

## 7. 与 Skydive / Freefall 的关系（外部参考与来源说明）

- **Skydive** 是 OpenAI ChatGPT macOS 端的新界面/harness，底模 GPT-6.1 Terra；官方确认整桌面实时视频 + 连续音频 token，是常驻音视频 agent，而不是“每次请求截图再推理”的回合式功能。它 reportedly 比旧 computer use 快 10x+（官方自测）。
- **Freefall** 是社区（MIT）通过抓包逆向的第三方原生客户端，负责 WebRTC/H.264/Opus/SCTP 传输与输入注入；**它不是模型**，模型推理全在 OpenAI 服务端。抓包可复刻协议，但不能获得模型能力。
- **落子 Luozi 是独立自研的 Python 实现，不是 Freefall 的 fork 或衍生代码**；本仓库不包含 Freefall 源码。v2.0 调研阶段曾阅读/分析外部项目的架构与协议，仅用于设计参考；实现采用自有的 Qwen API + Realtime + 执行器 + 视觉流方案，与 OpenAI/Freefall 的私有端点、账号与代码无关。
- 当前版本为 **API-only**：Qwen Realtime 作慢脑 + 在线 `qwen3-vl-plus` 快眼 + 强制工具回退规划器 + 真实执行器 + 自适应 JPEG 视觉流；本地快眼模型/入口已删除。

更详细证据分级与引用见 [RESEARCH_SKYDIVE.md](docs/RESEARCH_SKYDIVE.md)。

---

## 8. 隐私与安全

- 开启后，麦克风音频与屏幕画面会发送到阿里云千问实时模型；本地 grounder 在 GPU 本地运行。
- 默认高授权自动执行、无二次确认；真实鼠标键盘会改变电脑，可能不可逆。
- 停止：悬浮窗停止、连续两次物理 Esc、或鼠标移到屏幕左上角；`stop.cmd` 完全退出（但已加载的 grounder 显存随 server 退出释放）。
- API Key 只从环境变量读取；本仓库不包含 Key。
- 模型权重、wheels、外部参考克隆、日志/临时输出均已排除；分享源码时不要打包 `research/grounding/models` 或 `wheels`。
- 合成图与测试 UI 截图不含私人桌面；真机截图没有提交到仓库。

---

## 9. 下一阶段建议（v2.0-alpha → v2.1）

1. 将 `PureVisionAgent` 的状态级 verifier / `voice_intents` hooks 正式接入 engine，替换当前“每条 planner 工具直连”的简化 route A。
2. 用 `ui_gallery` 真机跑基线：至少 30 次单目标点击 + 6 个多步任务，记录 hit / false-success / 重复点击 / 延迟；把真实失败样本加入微调数据。
3. 快眼升级：先做 `Qwen3-VL-4B` 或 `UGround-V1-2B` A/B、point-only/裁剪；目标是 p50 < 0.8s 的中期目标。
4. 尝试双模型编排：慢 planner 只在目标变化/纠错时重规划，快眼本地异步预取下一帧候选，降低感知延迟。
5. telemetry 自动接入并发布 v2.0 初始 zip / 桌面版本；旧版 v1 已按用户要求清理，仅保留 v2。

---

## 10. 致谢与来源

- 外部参考项目：[colonelpanic8/freefall](https://github.com/colonelpanic8/freefall)（MIT；仅作调研/架构参考，本仓库不含其源码；参考克隆已移除）
- 慢脑模型：Qwen3.8-Omni-Flash-Realtime（阿里云千问 AI 平台）
- 本机快眼模型：[Qwen/Qwen3-VL-2B-Instruct](https://hf-mirror.com/Qwen/Qwen3-VL-2B-Instruct)（Apache-2.0）
- Skydive 公开资料：OpenAI 官方/帮助中心/System Card、VentureBeat、TechCrunch 等（引用见 `docs/RESEARCH_SKYDIVE.md`）

> 说明：Freefall/Skydive 仅作为外部参考资料与致谢对象出现；Luozi 的代码、品牌、许可证与运行时均不依赖它们。本地模型权重已删除。

# 落子 Luozi v2.0 — 纯视觉实时语音 Computer Use Agent 架构

> 状态：v2.0.0-dev，从 v1.10 的“Qwen 实时工具调用 + 离散截图 + OCR/准星补救”升级为“连续音视频 + 纯视觉感知 + 快慢双模型”。
>
> 本文是 v2.0 的主设计文档；具体模块报告见 `docs/` 下同目录的 `RESEARCH_SKYDIVE.md`、`GROUNDING_MODELS.md`、`VISION_STREAM.md`、`PURE_VISION_PROTOCOL.md`、`VOICE_INTERACTION.md`、`EVAL_HARNESS.md`。

## 1. 产品定义

**落子（Luozi）** 是一个 Windows 上的常驻语音桌面智能体：

- 用户不需要鼠标键盘，只需要持续说话；
- 系统持续看屏幕，理解当前画面；
- 模型直接以像素/画面为感知来源（纯视觉），决定下一步动作；
- 真实鼠标键盘执行动作，并立刻从下一帧确认结果；
- 用户可随时插话、打断、纠正、撤销；
- 不需要语音播报：回复与动作记录以悬浮窗文字呈现。

目标不是 RPA 脚本集合，而是复刻 [OpenAI Skydive](https://openai.com/ja-JP/index/meet-skydive/) 的交互形态：
**persistent audio-visual agent**，常驻、连续音视频、边看边做、近实时。

## 2. 相对于 v1.10 的取舍

| 项目 | v1.10 现状 | v2.0 方向 |
|---|---|---|
| 感知 | 约 1fps JPEG 截图；模型按工具请求才刷新 | 连续自适应屏幕流（活跃 10–15fps，静止降频） |
| 定位 | 通用 Qwen Omni 输出像素坐标；OCR `click_text`、UIA 式 `open_app` 作为补救 | 专用纯视觉 grounding 模型产出 bbox/point；普通交互不再以 OCR 为主 |
| 规划 | Qwen Omni 直接调用所有工具；慢与定位混在一起 | 慢脑负责语音/目标/验收；快眼负责“点哪里” |
| 延迟 | `click_text` 全屏 OCR 约 4–5s；多轮截图+工具往返 | 去掉默认 OCR；连续帧和专用快模型；状态驱动等待 |
| 语音 | 基本问答式；无打断/纠错状态机 | 常驻流式语音，支持打断/暂停/重试/纠正/撤销 |
| 可靠性 | 靠模型提示与截图确认；偶发虚报 | 验收条件 + 低置信度不点击 + 限次重试 + 安全停止 + 数据闭环 |
| 应用打开 | Win 搜索键盘流程（`open_app`） | 保留为动作层快捷技能；视觉路线可逐步替代 |

**重要原则**：v1.10 的 `executor.py`、悬浮窗、真实键鼠执行器仍然是资产，v2.0 保留并复用；OCR/UIA 不再作为主定位路径，只保留为可选调试/应急兜底。

## 3. 总体数据流

```text
        ┌──────────────── 流式音频（麦克风 PCM/Opus） ────────────────┐
        │                                                            ▼
用户说话 ──→ ASR / Realtime 慢脑（Qwen Realtime） ──→ 目标、步骤、验收条件
        ▲            ▲                                       │
        │            │                                       ▼
        │     屏幕连续视频流（自适应 fps）          FastVisualPointer（快眼）
        │            │                              - 纯视觉 GUI grounding 模型
        │            │                              - bbox/point + confidence
        │            │                              - 低置信度先移动准星，不盲点
        │            ▼                                       │
        └──── 动作结果 + 新帧（连续反馈） ◄── WindowsActionExecutor ◄──┘
                                            真实鼠标 / 键盘 / 剪贴板输入
```

### 3.1 慢脑（Planner / Realtime Voice）

- 常驻监听、理解中文语音、维护当前任务；
- 把任务拆成可执行的小步骤，并定义验收条件（看到窗口出现、输入框文本正确、文件已保存等）；
- 每步选择调用“快眼视觉点击 / 键盘 / 文本输入 / 滚动 / 等待”等抽象动作；
- 观察动作后的新帧，判断继续、重试、还是完成；
- 对用户的打断、纠正、取消立即让路（与 `voice_intents.py` 状态机联动）；
- 只输出文字，不做 TTS；
- 当前可先用 Qwen3.8-Omni-Flash-Realtime；v2.0 重点是定位器与流式架构，后续可替换为更强的实时策略模型。

### 3.2 快眼（Fast Visual Pointer / Grounding）

- 输入：当前屏幕帧（纯像素）+ 短目标描述（如“桌面上的 MiniMax Code 图标”“确认输入按钮”）；
- 输出：目标 bbox / 中心点 / 置信度；
- 模型完全基于画面定位，不读取 UIA、DOM、OCR 文本；
- 运行在本地 GPU（RTX 4050 Laptop 6GB）或低延迟推理服务；
- 粗到细：低分辨率全屏找区域 → 高分辨率小裁剪精细定位；
- 命中前可先 `mouse_move` 显示准星/落点，让用户/慢脑看到要点的位置；
- 连续点击同屏时复用视觉特征或只重定位变化区域。

### 3.3 执行器（已有）

复用 `executor.py`：

- `mouse_move` / `click` / `click_here` / `type_text` / `press_key` / `scroll` / `drag` / `wait` / `finish`；
- 中文文本用剪贴板粘贴并恢复原剪贴板；
- 物理坐标映射、DPI、PyAutoGUI fail-safe；
- 现有 `open_app`（Win 搜索）保留为高层技能。

### 3.4 状态与验收

每个任务有明确状态：`idle → listening → planning → acting → verifying → finished / stopped / error / paused`。

验收条件示例：

- 打开应用：期望窗口标题/进程存在；
- 输入文字：输入框内容等于预期；
- 点击按钮：界面出现预期变化（新窗口/新文本/勾选状态）；
- 仅模型自述成功不算成功；verifier 未通过则 `false_success`，必须重试或明确报错。

## 4. 自适应连续视觉流

- **活跃（acting / 用户说话）**：目标 10–15fps；只保留最新帧，旧帧可丢；
- **听候（listening）**：4–6fps；
- **空闲（idle）**：约 1fps 或暂停，节省算力/Tokens；
- 变化检测决定是否送模型，静止画面不重复编码；
- 抓屏 `mss` → 缩放/缩略图 diff → JPEG/视频编码 → 送入模型或本地快眼；
- 输出统计：fps、帧字节、编码耗时、丢弃帧数；基准见 `VISION_STREAM.md`。

注意：当前 Qwen Realtime 接口是“音频/图像/文本事件”式，不是 Skydive 的 H.264/Opus WebRTC；v2.0 先在应用层实现**自适应连续视觉流**，后续再评估 WebRTC/视频编码层或开源实时模型网关。

## 5. 语音交互状态机（无 TTS）

目标体验：用户像对真人助手说话一样，可以随时改口。

- 常驻监听（点开始后）；VAD 检测说话与停顿；
- 用户中途说话 → 立即取消当前动作/停止输出（barge-in）；
- 指令：停止、暂停、继续、重试、纠正、确认、撤销、改口新任务；
- 关键边界：区分“不要保存”（任务内容）与“不要了/算了”（取消任务）；短应答“对/好/行”可作确认；
- 文字反馈 + 悬浮窗状态 + 动作日志；不做语音播报。

详细设计见 `VOICE_INTERACTION.md`。

## 6. 延迟预算（v2.0 目标，供后续实测校准）

| 阶段 | 目标 p50 | 目标 p95 | 说明 |
|---|---|---|---|
| 语音小块流式转写 | < 300ms | < 600ms | ASR partial；不等整句结束 |
| 慢脑意图/计划首个 token | < 500ms | < 1.2s | 不每步重做完整计划 |
| 快眼 grounding（单次） | < 300ms | < 800ms | 本地 GPU，裁剪/小模型 |
| 动作执行+按键注入 | < 150ms | < 400ms | 复用 executor |
| “看到目标→动作完成”端到端 | < 900ms | < 2s | 活跃连续帧，不等固定 sleep |
| OCR 路径（仅 fallback） | 不纳入主路径 | — | v1.10 实测约 4.4s，默认不再走 |

> 目标不是承诺值；必须用 telemetry/harness 实测并回归。

## 7. 数据与持续改进闭环

每一轮任务记录（不记录 API key；敏感截图需用户明确授权/不入库）：

- 任务文本/语音转写、屏幕帧哈希/缩略图、动作、结果、用户纠正；
- grounding 样本：目标描述 + 屏幕帧 + ground-truth 点击点；
- 失败样本优先：误点、漏点、慢、虚报成功；
- 评测：合成 UI benchmark（离线）+ `ui_gallery` Windows 靶场（在线）+ 真实用户任务；
- 指标：Grounding Center Hit@1、任务成功率、false-success、重试恢复率、p50/p95 延迟、单位任务成本。

后续：用开源 GUI 数据集预训练/微调专用 grounding 模型（例如 UGround/UI-TARS 路线），再用本机 Windows 中文桌面数据做 LoRA/全量微调；远期用任务成功信号做 RL/偏好优化。

## 8. 模块清单与职责

| 模块 | 状态 | 职责 |
|---|---|---|
| `executor.py` | 已有可复用 | 真实 Windows 输入执行；坐标映射；剪贴板输入；键盘/滚动/拖拽 |
| `overlay.py` / `server.py` | 已有可复用/待品牌化 | 原生悬浮窗、本地 WebSocket/FastAPI、状态与动作日志 |
| `capture.py` | 已有可复用 | 音频/截图采集、网格/准星工具（v2 可保留调试） |
| `vision_stream.py` | v2 新增 | 自适应连续屏幕流、diff、JPEG 帧与统计 |
| `grounding/` | v2 新增 | 纯视觉 GUI grounding 模型适配器、契约与解析 |
| `vision_policy.py` | v2 新增 | 快慢双模型核心：FastVisualPointer + PureVisionAgent（mock/真实可插拔） |
| `vision_prompt.py` | v2 新增 | 纯视觉 planner 系统提示与工具 schema |
| `voice_intents.py` | v2 新增 | 语音打断/纠错/撤销状态机 |
| `telemetry.py` / `eval/` / `benchmarks/` | v2 新增 | 数据记录、离线与在线评测、UI 基准靶场 |
| `docs/RESEARCH_SKYDIVE.md` | v2 新增 | Skydive/Freefall 调研与工程借鉴 |
| `docs/GROUNDING_MODELS.md` | v2 新增 | 本地 GUI grounding 模型选型与实测 |
| `docs/VISION_STREAM.md` | v2 新增 | 流式采集 API 与基准 |
| `docs/PURE_VISION_PROTOCOL.md` | v2 新增 | 纯视觉 Agent 协议/时序/接入 |
| `docs/VOICE_INTERACTION.md` | v2 新增 | 语音交互状态机 |
| `docs/EVAL_HARNESS.md` | v2 新增 | 遥测/指标/合成数据集/评分 |

## 9. 里程碑

### v2.0.0-dev（当前）

- 完成纯视觉方向调研与 Freefall/Skydive 架构分析；
- 打通快眼 grounding 候选模型/适配器（真实推理结论如实记录）；
- 实现自适应连续屏幕流模块与基准；
- 实现快慢双模型协议、纯视觉 Agent 核心（mock/可替换真实 grounder）；
- 语音打断/纠错状态机；
- 遥测/合成评测/Windows UI 靶场；
- 形成可继续集成的 v2 代码基础与文档。

### v2.0-alpha（下一阶段）

- 将 `vision_stream.py`、`grounding`、`vision_policy.py` 接入新的纯视觉 engine；
- 默认纯视觉模式：关闭 OCR/UIA 主路径，Qwen 慢脑调用 `visual_click`；低置信度先准星预览不点击；
- 悬浮窗切换为“落子 v2.0”品牌，保留 v1.10 作为 fallback；
- 在 `ui_gallery` 靶场跑真实 Qwen + grounder 基线，记录成功率/延迟。

### v2.1（可靠性/数据闭环）

- 增加 verifier（预期状态检查）与 0/1 次重试/安全停止；
- 采集真实任务轨迹与用户纠正，构建微调数据集；
- 增加连续语音打断与纠正的实际集成（`voice_intents.py`）；
- 建立每周回归基准；发布可一键启动的 v2 发行包。

### v2.2+（更接近 Skydive）

- 评估原生 WebRTC/H.264/Opus 低延迟音视频管线（参考 Freefall，注意许可证与 OpenAI 协议使用边界）；
- 更大/更快的本地或 API 视觉策略模型，或训练自己的 UI 点击模型；
- 多显示器、DPI、权限、长任务记忆与恢复；
- 可选高风险确认与可撤销策略（用户可切换）。

## 10. 安全与隐私边界

- 只有用户主动点“开始”才采集麦克风/屏幕；停止按钮、Esc×2、fail-safe 必须始终生效；
- 纯视觉/快眼模型会把屏幕帧发给本地或云端模型；云端运行时需明确告知用户；
- 默认仍为高授权自动执行（用户明确要求），但必须保留紧急停止与失败即停，禁止虚报成功；
- 不在源码/README/日志/benchmark 中写入 API Key 或私人桌面截图；
- `research/` 中第三方源码遵守其原许可证（Freefall 为 MIT）；不要将 OpenAI 的非公开协议用于未授权访问。

## 11. 变更记录

- 2026-12-17：v2.0.0-dev 启动；新建 `luozi/` 从 v1.10 基线；7 个工作流并行：Skydive 调研、GUI grounding、连续视觉流、遥测/评测、语音意图、快慢双模型核心、UI 靶场。
- 2026-12-17 晚些时候：engine 接入纯视觉路由与本地 Qwen3-VL grounder；真实跑通 76 目标合成基准（bf16 93.42% hit / p50 1.51s）、Qwen 连续流 30/30 正确；真机 `ui_gallery` 成功点中图标与保存按钮，同时记录隐私链接误点与保存按钮重复点击的真实失败，下一阶段重点转状态 verifier/重复点击保护/快眼提速。详见根目录 `README.md` 与 `docs/GROUNDING_MODELS.md`、`docs/QWEN_CONTINUOUS_EVAL.md`。
- v2.0.1-dev：P0 优化上线——重复点击保护、点击二次敏感变化检测、type_text/press_key/scroll 前后帧验证、强化 finish 证据门禁；真机“保存”从 `btn_save=2` 修复为 `btn_save=1` 并完成 finish；494 tests。
- v2.0.2-dev：延迟优化——后端启动即预加载快眼（约7.3s，不再堵在首句话后）、VAD 类型/静音时长环境变量可调（semantic_vad@300 TTS 6/6 验证，默认仍 server_vad@450）、速度优先 planner 提示；真机冷启动会话→点击由约10.77s降至约6.07s（单样本，热快眼仍约2.8s）。
- v2.1.0-dev：P0/P1 延迟优化 + P2#2 推测预定位——API keepalive/warmup/cache、模型/分辨率与ROI A/B、验证等待自适应、Prompt/Schema压缩−24.75%、监听3fps+speech关键帧、`speculation.py` 用 ASR text+stash 提前预取并可安全回退；真机TTS `speech_stopped→click` 3.31s vs 3.89s；ROI因真机误裁产品默认关闭；默认仍 `qwen3-vl-plus@1024` / `server_vad@450`；597 tests。
- v2.1.1-dev：速度优先调参（用户不计token只求快）——监听恢复5fps；推测预取更激进（max attempts4、debounce0.06s、TTL8s、wait2.2s、change0.75）；VAD默认semantic300；ROI仍因误点风险默认关闭；API模型保持vl-plus@1024；597 tests。
- v2.2.0-dev：极速路径实验——planner直点approx_point schema+高置信fastpath+后台快眼修正（实测实时模型只给medium且不准，强制medium误点false-success→默认仅high休眠/opt-in）；HedgedGrounder并发2路（28目标无收益、p50慢6.5%、token2x→默认关）；623 tests。
- v2.2.1-dev：修复“打开微信却打开WPS”——应用启动点击后用真实前台窗口标题校验目标应用（不匹配→app_launch_window_mismatch/wrong_app保护跨新语音/同点重试阻止/finish_rejected_wrong_app）；API prompt强调精确匹配不得替代；627 tests。
- v2.2.2-dev：继续修复打开微信——识别应用启动意图后优先用开始菜单快捷方式 `os.startfile` 启动并验证前台窗口（app_launched_via_system，不点图标/不等grounding，env可关）；键盘Win搜索启动也纳入finish前台校验；真机打开微信成功；629 tests。
- v2.2.3-dev：修复“只答话不操作”——每turn工具计数+零工具调用承诺文本检测，自动追加系统催办（最多2次，仍不做报错），聊天/问句/已有工具调用不触发；633 tests。
- v2.2.4-dev：时动时不动强化——fastpath默认关闭（高置信误点DeepSeek→Youdao）；催办不再要求用户行动请求（位置纠正也触发）、上限3、承诺检测收紧；新增DeepSeek别名/系统启动；真机打开DeepSeek成功；634 tests。
- v2.2.5-dev：催办补强——行动指令后仅回“好的/收到/行/可以/OK”等纯确认且零工具调用也催办（闲聊不触发）；635 tests。
- v2.3.0-dev：不再催办，改为强制工具回退规划器——实时零工具文字回合→离线 qwen3.8-omni-flash `tool_choice=required`+截图/上下文→返回真实工具→引擎直接执行→通知实时模型继续/finish；每轮最多4步；旧催办删除；641 tests。
- v2.3.1-dev：修复回退真实错误——扁平Realtime tools→Chat Completions嵌套function schema（normalize_tools）避免HTTP400；拒绝规划器误选Luozi悬浮窗/停止按钮；`_expected_launch_app`收紧防误启动；真实API带图+真机回退e2e成功；643 tests。
- v0.5-snapshot：版本号重置为 0.5 快照版（正式版目标 1.0）；功能与上一版相同（API-only / Luozi 品牌 / 643 tests）。
- v0.6-snapshot：新增长文本对话（独立文本模型/ChatBrain/流式/本地历史）、长文本写入当前窗口、结构化系统工具（窗口/剪贴板/UIA/URL）与聊天面板；854 tests OK。实时模型原生混合感知/技能/记忆留待 v0.7。
- v0.6.1-snapshot：新增动作后自检监控 ActionMonitor + 视觉语义审查 ActionCritic；异常时注入自检提示、限制纠错次数、阻止继续盲点与虚假 finish；994 tests OK。

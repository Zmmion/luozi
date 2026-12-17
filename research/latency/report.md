# Luozi v2.0.3-dev 延迟优化 P0 基准报告

> **v2.1.0 产品决策补充（root，2026-12-17）**：本报告是 v2.0.3-dev 基线/最终版API代码的评测记录。产品落地到 v2.1.0-dev 时：① VAD：本报告P0建议谨慎保持 `server_vad@450`；但报告完成后用真实引擎+TTS E2E发现 server450 把带停顿命令切成两轮（4.77s），semantic300 保留整句（3.31s）且推测命中，因此产品**默认改为 `semantic_vad@300`**（TTS证据；真人麦克风未验证，可用 `LUOZI_VAD_TYPE=server_vad` + `LUOZI_VAD_SILENCE_MS=450` 回退）；② ROI 虽在合成本报告上省 token 无延迟收益，但真机 `ui_gallery` E2E 出现误裁（“右侧靶场窗口里的保存按钮”被定位成相邻“打开确认对话框”，`out_v21_final`；关闭 ROI 后 `out_v21_final2` 正确 `btn_save=1`），因此产品**默认关闭 ROI**（`LUOZI_GROUNDER_API_ROI=0`），报告中的 ROI 结论保留作为实验证据与后续改进依据；③ API 默认保持 `qwen3-vl-plus@1024`、keepalive/warmup/cache 默认开；④ Prompt压缩、自适应验证、3fps+关键帧、P2#2推测预定位见 `docs/LATENCY_OPTIMIZATION.md`。

> 独立评测（benchmark / task-11），**不修改产品源码 / VERSION / README / CHANGELOG，不 release**；只写 `luozi/research/latency/`。  
> 日期：2026-12-17（Asia/Shanghai）｜产品版本：`2.0.3-dev`｜真实在线 API 实测  
> 证据文件：`api_ab_results.json`（含 140 行逐目标原始预测/回包/usage）、`vad_results.json`（含 24 次会话逐事件轨迹）、`roi_results.json`（含 56 行 ROI 逐目标数据）。API key 全程仅在内存使用，**未打印、未写入任何结果/日志**（已扫描输出文件确认不含 key）。

## 0. 结论速览

| 决策项 | 推荐 | 关键证据 | 主要风险 |
|---|---|---|---|
| **API 快眼默认** | **`qwen3-vl-plus`，`max_width=1024`，`ROI=1`**（最终版默认） | 旧全帧协议 A/B：28/28 hit、IoU mean 0.846、IoU≥0.5 27/28、center error mean 2.72px、API p50 1454ms / p95 2215ms；最终版 ROI on：hit 28/28、IoU 0.852、prompt tokens −19.3%、延迟无可测收益但也无回退 | 合成样本、n=28、单次/目标；绝对延迟受网络影响；ROI 在真实桌面上的漏裁风险未验证 |
| **API 成本优先（P1）** | `qwen3-vl-plus@768`（非默认） | hit 28/28、IoU≥0.5 27/28 与 @1024 持平；prompt tokens −35.7%、image tokens −43.6%、估算成本 −26.7%；p50 1452ms（与 @1024 的 1454ms 无差别）；代价是 IoU mean 0.758（−0.089）、center mean 3.86px（+1.14px） | p95 延迟 2558ms（+343ms，样本小属噪声范围）；细框/小控件框精度下降 |
| **不推荐默认** | `qwen3.8-omni-flash@1024/@768`、`qwen3-vl-plus@640` | omni：hit 虽 28/28，但 IoU mean 0.684 / 0.566、IoU≥0.5 只有 20/28、15/28；API p50 2429 / 2414ms、p95 11866 / 7521ms、max 16.4s / 7.7s（56 次中 12 次 >5s）。@640：27/28 hit（漏 `rail_settings` 齿轮图标）、IoU≥0.5 24/28，延迟无优势、成本仅比 @768 低约 16%，且精度明显更差 | omni 延迟长尾严重，交互式快眼不可接受；@640 小图标定位退化 |
| **VAD** | **P0：保持 `server_vad@450` 为生产默认（暂不切换）；P1：`semantic_vad@300` 作为开关，做真人麦克风 A/B 后再决定是否升默认** | TTS 上两者均 12/12 correct、0 失败。`semantic_vad@300` 在 6 次真正等到句尾的颜色题上：vad_hangover 0.275–0.307s（p50 0.291s）、first_response 0.571–0.666s（p50 0.596s）、total 0.587–0.697s（p50 0.635s）。`server_vad@450` 12/12 在句中停顿处提前截断（比句尾早 1.50–1.64s），10/12 在用户说完前就回答 | **TTS 合成语音 ≠ 真人麦克风**；两条件均出现提前切轮与 ASR 转写不完整；语义 VAD 的分段行为随题目内容变化（数字题 6/12 提前切、颜色题等句尾），仍不能直接作为生产默认 |
| **ROI 默认** | **支持保持 `ROI=1` 默认** | 最终版 `f7273be1…` 上 28×2：hit 均 28/28、IoU≥0.5 均 27/28；IoU mean 0.852 vs 0.845、center mean 2.69 vs 2.81px；prompt tokens −151.6（−19.3%）、image tokens −23.6%、估算成本 −14.3%；延迟 p50 +14.6ms / mean +51.3ms / p95 −49ms（噪声级，**没有延迟收益**）；ROI 生效 17/28、整帧回退 0 次、缓存命中 0 | 17/28 才触发 ROI（其余无空间词直接整帧）；真实桌面若目标落在裁剪区外会**静默答错**（回退只在 HTTP/解析/null 失败时触发）；样本为合成图且非随机 |

**源码时序声明（重要）**：本报告包含两批不同版本的 API 数据，不能混用。

* **A) 模型/分辨率 A/B** 的 145 次调用（140 评分 + 5 warmup）由旧版 `grounding/api_grounder.py`（sha256 `6cca21af1391030390a7355da3ecb8d56858a9d0740ba7831e8d4433fdac2e4a`，进程启动时 import）执行，协议 = **整帧上传、一次性 `requests.post`、无缓存、无 ROI、旧版无内建预热**（本实验仍手动做了每条件 1 次独立 warmup 调用，不计分；每次连接为新建）。运行期间另一任务（api-fasteye / task-9）落盘了延迟增强，最终冻结版 sha256 为 `f7273be11f1a8e8a3c3e4ccb7fb117228c701361c2a68161d2ed59c7f13a0c42`。A/B 各行 `resized_frame`/`raw` 可核：全程整帧、无缓存命中、无 ROI 字段。因此 A/B 结论只用于 **model × max_width** 比较，**不代表**最终版 keep-alive / 预热 / ROI 后的绝对延迟。旧行为 ≈ 最终版设 `LUOZI_GROUNDER_API_ROI=0 LUOZI_GROUNDER_API_CACHE=0 LUOZI_GROUNDER_API_WARMUP=0`（若连“每次新建连接”也复刻旧版，另设 `LUOZI_GROUNDER_API_KEEPALIVE=0`）。
* **ROI on/off** 与真实 API 的最终版验证（56 次 chat 调用 + 2 次 token-less warmup GET）在**最终冻结版 `f7273be1…`** 上执行，已核 `matches_expected_final=true`。
* VAD 数据与 `api_grounder.py` 无关；使用 `experiments/qwen_continuous_eval.py`（sha256 `7b131255…`）与 `qwen_client.py`（sha256 `797509a0…`）。

---

## A. API 快眼模型 / 分辨率 A/B（真实在线 API）

### A.1 样本：28 个代表性目标（确定性分层，非随机）

从 `datasets/synth_grounding/ground_truth.json` 的 6 张 1024×640 合成图、76 个目标中选 **28 个**：

* **按图配额**：`light_web_article` 5、`dark_web_console` 5、`light_desktop_files` 5、`dark_web_settings` 5、`light_web_login` 4、`dark_web_modal` 4（该图全部 4 个目标）。明/暗主题各 3 张。
* **覆盖全部 9 种 kind**：`icon_only` 8、`text_link` 6、`button` 5、`input` 3、`icon_label` 2、`tab` 1、`toggle` 1、`dropdown` 1、`checkbox` 1。
* **无文字控件 9 个**（`has_text=false`：8 个 icon-only + toggle）；有文字 19 个。
* **小控件**：`min(w,h) ≤ 40px` 的 18 个（最小 `title_search` 34×34、`modal_close` 36×36、`search_button` 38×38 等），含无文字小图标、任务栏/标题栏图标、窄文字链接与窄输入框等。
* **宽链接**（`text_link`，宽 ≥128px）4 个：`hot_workplace` 208×36、`nav_general` 202×42、`inline_link` 138×32、`side_docs` 128×38；**宽控件/按钮**：`login_button` 362×48、`display_name_input` 340×44、`account_input` 314×46、`new_folder_button` 152×36 等。
* **英文指令 4 个**（全量 76 中共 5 个英文指令，样本含其中 4 个）：`rail_settings`、`refresh_button`、`export_button`、`language_dropdown`；未含 `light_desktop_files__toolbar_refresh`。
* 选取方法：先按图片配额，再在每图内按“kind × 有无文字 × 尺寸（小/宽）× 语言”人工挑选硬例；**非随机、非等比例**，故命中率只代表这 28 个目标，不能直接外推为 76 个目标的无偏估计；合成图也不代表真实桌面。

<details>
<summary>28 个目标清单（可点击展开）</summary>

| # | image_id | target_id | kind | bbox w×h | has_text | 选取理由 |
|---|---|---|---|---|---|---|
| 1 | light_web_article | nav_finance | text_link | 56×30 | T | 小号顶部导航链接 |
| 2 | light_web_article | search_button | icon_only | 38×38 | F | 无文字小图标 |
| 3 | light_web_article | inline_link | text_link | 138×32 | T | 正文中链接 |
| 4 | light_web_article | hot_workplace | text_link | 208×36 | T | 宽链接（全样本最宽 text_link） |
| 5 | light_web_article | action_star | icon_label | 100×44 | T | 图标+文字 |
| 6 | dark_web_console | rail_settings | icon_only | 44×44 | F | 暗色侧栏图标、英文指令、齿轮语义 |
| 7 | dark_web_console | refresh_button | icon_only | 38×38 | F | 无文字小图标、英文指令 |
| 8 | dark_web_console | search_input | input | 248×38 | T | 暗色输入框 |
| 9 | dark_web_console | tab_alerts | tab | 74×38 | T | 唯一 tab 之一 |
| 10 | dark_web_console | export_button | button | 110×38 | T | 英文指令按钮 |
| 11 | light_desktop_files | desktop_projects | icon_label | 98×96 | T | 桌面大图标+标签 |
| 12 | light_desktop_files | task_browser | icon_only | 40×40 | F | 任务栏小图标（近邻干扰多） |
| 13 | light_desktop_files | title_search | icon_only | 34×34 | F | 全样本最小控件 |
| 14 | light_desktop_files | new_folder_button | button | 152×36 | T | 宽按钮 |
| 15 | light_desktop_files | side_docs | text_link | 128×38 | T | 宽链接 |
| 16 | dark_web_settings | back_button | icon_only | 40×40 | F | 暗色无文字图标 |
| 17 | dark_web_settings | nav_general | text_link | 202×42 | T | 宽链接 |
| 18 | dark_web_settings | display_name_input | input | 340×44 | T | 宽输入框 |
| 19 | dark_web_settings | auto_update_toggle | toggle | 54×30 | F | 无文字开关、小控件 |
| 20 | dark_web_settings | language_dropdown | dropdown | 340×44 | T | 英文指令下拉框（唯一 dropdown） |
| 21 | light_web_login | account_input | input | 314×46 | T | 登录输入框 |
| 22 | light_web_login | password_eye | icon_only | 40×42 | F | 无文字眼睛图标 |
| 23 | light_web_login | remember_checkbox | checkbox | 92×28 | T | 唯一 checkbox；小/长条框 |
| 24 | light_web_login | login_button | button | 362×48 | T | 宽主按钮 |
| 25 | dark_web_modal | modal_close | icon_only | 36×36 | F | 无文字关闭图标 |
| 26 | dark_web_modal | plan_details_link | text_link | 98×30 | T | 弹窗内小链接 |
| 27 | dark_web_modal | modal_cancel | button | 190×46 | T | 弹窗宽按钮 |
| 28 | dark_web_modal | modal_confirm | button | 190×46 | T | 弹窗宽按钮（同尺寸兄弟，易混） |

</details>

### A.2 方法 / 口径

* **入口**：直接调用 `grounding.api_grounder.ApiGrounder(model=…, max_width=…, api_key=load_api_key())`；默认 `API_PROMPT`（要求只回 `{"bbox_2d":[x1,y1,x2,y2]}`，norm 0–1000）、`temperature=0`、`max_tokens=96`、JPEG quality=85、`stream=false`；omni 额外 `enable_thinking=false`、`reasoning_effort="none"`（沿用 `ApiGrounder`）。端点 `https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions`。
* **图像**：原图 1024×640；`max_width=1024` 不缩放；`768` → 768×480；`640` → 640×400（逐行 `resized_frame` 已验证）。返回坐标由 `parse_grounding_output` 映射回 1024×640 全屏像素。
* **顺序**：每条件先 1 次 warmup（目标 `dark_web_settings__logout_button`，不在样本内，不计分）；主评测逐目标轮转条件顺序（`target_index % 5`），减少时间漂移；单线程顺序调用。
* **重试**：仅 429/5xx/网络/解析失败重试 1 次（1.5s 间隔）；本次 **0 次重试、0 次失败**（140/140 `ok=true`）。
* **评分**（沿用 `research/grounding/run_grounding_eval.py`）：
  * `hit`：解析出的点（模型只回 bbox 时 parser 输出 bbox 中心）落在 GT bbox 内。
  * `IoU`：预测 bbox 与 GT bbox 的 IoU；`IoU≥0.5` 为二次指标。
  * `center_error_px`：预测点（=预测 bbox 中心）到 GT bbox 中心的欧氏距离。
  * **失败调用计 miss**（本次无失败）；IoU 均值只在有 bbox 的预测上计算。
  * 注意 `hit` 较宽松（中心落框即算），因此**精度差异主要体现在 IoU 与 center error**。
* **延迟**：`ApiGrounder.ground()` 端到端 `latency_ms`（含本地 JPEG 编码、HTTP、解析），不含 warmup。
* **tokens**：响应 `usage.prompt_tokens / completion_tokens / total_tokens`；`prompt_tokens_details` 给出 `image_tokens` / `text_tokens`。均值按每次调用。
* **估算成本**：按阿里云百炼公开目录价（[模型调用价格](https://help.aliyun.com/zh/model-studio/model-pricing)，2026-12-17 抓取，中国内地/全球同价档）：`qwen3-vl-plus` 非思考 ≤32K：输入 ¥1/M、输出 ¥10/M；`qwen3.8-omni-flash`：输入 ¥0.8/M、输出 ¥2.7/M。`cost = prompt_tokens×in + completion_tokens×out`。**未扣免费额度、缓存命中折扣、阶梯价、地域差异**；仅作相对量级参考。`vl-plus@1024` 有 4,352 个 cached prompt tokens（其余条件 0），未折价 → 会略微高估其成本。

### A.3 主结果（28 目标 × 5 条件；140 次评分调用 + 5 次 warmup = 145 次，全部成功）

| 条件 | n | hit% | IoU mean | IoU≥0.5 | center error mean / p50 / p95 (px) | API latency mean / p50 / p95 (ms) | prompt / completion / total tokens（mean） | image tokens（mean） | 估算成本 ¥/call | 相对成本 |
|---|---:|---:|---:|---:|---|---|---|---:|---:|---:|
| **qwen3-vl-plus@1024** | 28 | **28/28 = 100%** | **0.846** | 27/28 = 96.4% | 2.72 / 1.48 / 9.47 | 1570 / **1454** / 2215 | 785 / 26 / 812 | 642 | 0.001048 | 2.18× |
| qwen3-vl-plus@768 | 28 | 28/28 = 100% | 0.758 | 27/28 = 96.4% | 3.86 / 2.20 / 8.09 | 1584 / 1452 / 2558 | 505 / 26 / 532 | 362 | 0.000768 | 1.60× |
| qwen3.8-omni-flash@1024 | 28 | 28/28 = 100% | 0.684 | 20/28 = 71.4% | 5.66 / 2.27 / 17.31 | 3797 / 2429 / 11866 | 788 / 27 / 814 | 642 | 0.000702 | 1.46× |
| qwen3.8-omni-flash@768 | 28 | 28/28 = 100% | 0.566 * | 15/28 = 53.6% | 6.86 / 5.46 / 19.31 | 3201 / 2414 / 7521 | 508 / 28 / 535 | 362 | 0.000481 | 1.00× |
| qwen3-vl-plus@640 | 28 | 27/28 = 96.4% | 0.710 | 24/28 = 85.7% | 7.31 / 4.21 / 30.57 | 1478 / 1497 / 2012 | 385 / 26 / 412 | 242 | 0.000648 | 1.35× |

\* `omni@768`：28 次中 1 次（`dark_web_modal__modal_close`）原始回包为 `{"bbox_2d": [704, 243]}`（只给了 2 个数），parser 按 point 解析：`ok=true`、点 (720.90,155.52)、hit=true，但 **无 bbox → IoU=None**。IoU mean 按 27 个有 bbox 的样本计算；`IoU≥0.5` 按全部 28 次计（该行保守算作未达 0.5；若按 27 个可评样本为 15/27=55.6%）。该现象也说明 omni 的输出格式稳定性较差。

**延迟分布补充**（逐目标原始值在 `api_ab_results.json`）：

* vl-plus 三个分辨率共 84 次调用**最大 2932ms，全部 <3s**；p50 几乎相同（1452–1497ms）。`@640` p95 最低（2012ms）但 p50 最高（1497ms），无稳定延迟收益。
* omni 两个条件共 56 次调用中 **12 次 >5s**（omni@1024 6 次、omni@768 6 次），最长 16406ms（omni@1024 `dark_web_settings__back_button`）与 7711ms（omni@768 `light_desktop_files__title_search`）。omni@1024 的 6 次：`tab_alerts` 5010、`export_button` 7821、`new_folder_button` 6795、`back_button` 16406、`display_name_input` 5059、`remember_checkbox` 14043ms；omni@768 的 6 次：`search_button` 5420、`inline_link` 5637、`title_search` 7711、`side_docs` 7231、`auto_update_toggle` 5832、`modal_cancel` 7677ms。**长尾是排除 omni 作为交互式默认的主因。**
* omni 的 token 成本更低（相对 vl-plus@1024 约为其 67% / 46% 每次），但精度与 p95 延迟均明显更差。

**各切片**：全部 9 种 kind 在 4 个主条件上均 100% hit（n 分别为 button 5、text_link 6、icon_only 8、input 3、icon_label 2、checkbox 1、dropdown 1、tab 1、toggle 1）；`@640` 仅 `icon_only` 7/8（漏 `rail_settings`），其余 kind 100%。`has_text=false` 9 个目标：四个主条件 9/9，`@640` 8/9。6 张图：四个主条件每图 100%，`@640` 仅 `dark_web_console` 4/5。4 个英文指令目标：全部条件 4/4 hit。**主条件下 hit 已到上限，差异在定位精度**：
* `vl-plus@1024` 唯一 IoU<0.5：`hot_workplace`（宽链接 208×36）IoU 0.406，预测框偏窄（中心仍命中，center err 26.88px）。
* `vl-plus@768` 唯一 IoU<0.5：`remember_checkbox`（92×28 小长框）IoU 0.185，center err 37.03px；`hot_workplace` 反而 0.67。
* `vl-plus@640` 的 miss：`dark_web_console__rail_settings`（44×44 齿轮图标），预测框整体上移（bbox y 168.96–208.0 vs GT 218–262），center err 51.61px、IoU 0.0。另 `title_search` 0.496、`password_eye` 0.486 未达 0.5、`remember_checkbox` 0.160。
* `omni@1024` 8/28 IoU<0.5，集中在无文字图标/小控件（`rail_settings` IoU 0.037、`task_browser` 0.062、`title_search` 0.056、`search_button` 0.094、`remember_checkbox` 0.076 等：预测框明显小于真实点击区域）；`omni@768` 12/28 <0.5（同上加 `refresh_button` 0.116、`back_button` 0.046、`modal_cancel` 0.186、`side_docs` 0.347 等）。
* `omni@1024` 对 `display_name_input` 的 IoU 只有 0.557（center err 20.36px），`omni@768` 对 `side_docs` 0.347（center err 25.95px）——宽控件框也会偏。

### A.4 推荐（准确率优先、延迟其次）

1. **默认：`qwen3-vl-plus` + `max_width=1024`**。hit 28/28、IoU mean 最高（0.846）、IoU≥0.5 27/28、center error 最小（mean 2.72px、p95 9.47px）；p50 1454ms / p95 2215ms，p50 与 @768 基本持平、p95 优于 @768（2558ms），仅 p95 高于 @640（2012ms，但 @640 出错且 p50 更高、准确率更低）。成本约 ¥0.00105/次。
2. **P1 成本档：`qwen3-vl-plus@768`**。hit 与 IoU≥0.5 与 @1024 相同（28/28、27/28），p50 相同，prompt tokens −35.7%、image tokens −43.6%、估算成本 −26.7%；代价是 IoU mean −0.089、center mean +1.14px、p95 延迟 +343ms（小样本，不能判定显著）。适合“预算/带宽敏感且能接受框略松”的配置；若启用，应监控小控件（`remember_checkbox` 类）误点率。
3. **不建议默认**：
   * `qwen3.8-omni-flash`：虽然 hit 也 100% 且成本最低，但 IoU 明显差、仅 71%/54% 达 IoU≥0.5、长尾延迟严重（p95 7.5–11.9s、max 16.4s）。仅可考虑非交互、离线批量、极成本敏感场景；做默认会显著劣化快眼体验。
   * `qwen3-vl-plus@640`：唯一出现 miss（齿轮图标），IoU≥0.5 降到 85.7%；p50 1497ms 比 @768 的 1452ms 更慢（仅 p95 2012ms 更低），成本只比 @768 低约 16%。不推荐作为默认或首选成本档。

### A.5 限制

* 合成 Pillow 图、28 个确定性目标、每条件单次调用：**不是随机抽样，也非真实桌面**；命中率不可外推为真实准确率，模型间差异可能在小样本下不稳定（尤其 p95 延迟受网络/服务负载影响）。
* A/B 跑在旧全帧代码路径（`6cca21af…`）；keep-alive/预热/缓存/ROI 的收益未包含在这些延迟数字里。最终版 ROI 单独见 §C。
* hit 判定宽松（中心落入 GT 框即可）；`IoU` 基于模型回包的 bbox，部分长链接/小控件的 bbox 本身存在标注边界歧义（如 `hot_workplace` 在多个条件 IoU 都低但中心命中）。
* 成本为公开目录价估算，未计缓存折扣/免费额度，且 `vl-plus@1024` 存在部分自动缓存 token 未折价；仅用于相对量级。
* API 返回偶发格式变异（omni 的点回复、markdown 包裹 JSON），已按 parser 原样处理并记录；未做提示词工程优化（固定默认 `API_PROMPT`）。

---

## B. VAD 对比：`server_vad@450` vs `semantic_vad@300`（真实 TTS 语音 + 真实 Realtime API）

> **先读这条**：本测试使用 `experiments/qwen_continuous_eval.py` 预生成的 **Windows System.Speech（Microsoft Huihui Desktop）TTS 合成语音**，不是真人麦克风；TTS 的停顿（约 0.8s）、音色、语速、噪声与真人差异很大。**结论只适用于 TTS 合成语音与回归对比，不能替代真人麦克风验证，也不足以单独作为切换生产 VAD 默认的依据。**

### B.1 方法

* 复用 `experiments/qwen_continuous_eval.py::run_attempt`（未改动该文件），仅像 `_work/probe_vad_latency.py` 一样 monkeypatch `EvalQwenRealtime.session_payload()` 的 `turn_detection.type` 与 `silence_duration_ms`；其余保持评测默认：`threshold=0.2`、`prefix_padding_ms=300`、`create_response=true`、`interrupt_response=true`、`modalities=["text"]`、`tools=[]`、`input_audio_transcription=qwen3-asr-flash-realtime`、单帧（`speech_started` 后 0.25s 发 1 帧）、每 run 新 WebSocket 会话、无会话内记忆。
* **条件**：`server_vad@450`（type=server_vad, silence=450ms）与 `semantic_vad@300`（type=semantic_vad, silence=300ms）。两条件均经 `session.updated` 回显验证与实际请求一致（`session_echo_turn_detection_matches=true`）。
* **题目**：`num_42, num_73, num_58, color_red, color_blue, color_green`（数字题 3、颜色题 3）；每条件 **2 轮** = 12 次会话/条件，共 **24 次会话**；round0 顺序 server→semantic，round1 反转 semantic→server；单次超时 35s；**0 失败、0 重试**；总 wall **148.7s**（约 2.5 分钟）。
* **TTS 音频结构**（RMS 能量分析 + `prepare_audio`）：`number.wav` 语音两段约 0.4–2.7s 与 3.6–4.7s（相对 t0，含 0.3s 前置静音），中间有约 0.8s 停顿；`planned_speech_end_s=4.8s`。`color.wav` 两段约 0.5–3.1s 与 4.0–5.1s，中间约 0.8s 停顿；`planned_speech_end_s=5.2s`。**两段之间约 0.8s 的停顿正是 450ms/300ms VAD 的陷阱。**
* **correct**：沿用 `qwen_continuous_eval.score_answer`：数字题取回答中首个整数==truth；颜色题取回答中首个颜色词==truth_color；基于收齐的首个 response 文本。`completed = 收到 response.done 且 answer 非空`。
* **延迟字段**（与 `run_attempt` 一致，均以 `speech_end`=最后含语音能量的 100ms 块发送完成时刻为基准）：
  * `first_response = 首个 response 文本 − speech_end`
  * `total = 最后一个 response.done − speech_end`
  * `vad_hangover = speech_stopped − speech_end`（说话结束 → VAD 判定停止）
  * `created_after_speech_stopped = response.created − speech_stopped`
  * **null 的机制**：`run_attempt` 的 `feed_audio` 在收到首个 `response.done` 时即停止送音频；若模型在完整 TTS 结束前就已回答，则最后语音块根本没发送，`speech_end` 不存在 → 这三个相对 `speech_end` 的字段为 null（详见 B.3）。这不是计时器故障，而是“提前截断/抢答”的直接后果。另给出相对 t0 的绝对时间与相对 `planned_speech_end` 的派生量（`vad_results.json` 的 `derived`）。

### B.2 主结果表（每条件 12 次会话 = 6 题 × 2 轮）

| 条件 | 会话/完成 | correct | first_response (s) | total (s) | vad_hangover (s) | created_after_speech_stopped (s) | speech_stopped@t0 p50 (s) | first_text@t0 p50 (s) | 提前 cut | 首答早于句尾 |
|---|---|---|---|---|---|---|---|---|---|---|
| **server_vad@450** | 12 / 12 | **12/12 (100%)** | 仅 2/12 非空：p50 0.987（0.760–1.213）；**10 null** | 仅 2/12 非空：p50 1.041（0.838–1.244）；**10 null** | 仅 2/12 非空：p50 **−1.569**（−1.631–−1.506）；**10 null** | 12/12：p50 **0.313**（0.265–2.719） | 3.430（3.281–3.594） | 3.844（3.546–6.016） | **12/12**，比句尾早 **1.503–1.638s** | **10/12** |
| **semantic_vad@300** | 12 / 12 | **12/12 (100%)** | 6/12 非空：p50 **0.596**（0.571–0.666）；**6 null** | 6/12 非空：p50 **0.635**（0.587–0.697）；**6 null** | 6/12 非空：p50 **0.291**（0.275–0.307）；**6 null** | 12/12：p50 **0.368**（0.281–0.812） | 4.297（3.093–5.500） | 4.844（3.469–5.860） | **6/12**，比句尾早 **1.691–1.707s** | **6/12** |

派生（`derived`，全部 12 次都有值）：
* server：`speech_stopped` 相对 t0 3.281–3.594s；`speech_stopped − planned_end` 中位 **−1.563s**（−1.638…−1.503）；`first_text − planned_end` 中位 −1.238s（−1.356…+1.216）；`speech_started` 0.578–0.719s；单段/双段：10 次 1 段、**2 次 2 段**（`num_73` r0、`color_red` r0）。
* semantic：`speech_stopped` 相对 t0：数字题 3.093–3.109s（3 轮×2 = 6 次，全部提前切），颜色题 5.485–5.500s（6 次，均等到了句尾）；`first_text − planned_end` 中位 −0.157s（−1.331…+0.660）；`speech_started` 数字题 1.25–1.31s、颜色题 5.06–5.11s（见 B.3 现象）；全部 12 次都是 1 段语音。

**逐题明细（r0 / r1）**：

| 题目 | server 答案 r0/r1 | server first_text@t0 (s) r0/r1 | server vad_hangover (s) r0/r1 | semantic 答案 r0/r1 | semantic first_text@t0 (s) r0/r1 | semantic vad_hangover (s) r0/r1 |
|---|---|---|---|---|---|---|
| num_42 | 42 / 42 | 3.546 / 3.594 | null / null | 42 / 42 | 3.640 / 3.469 | null / null |
| num_73 | 73 / 73 | 6.016 / 3.578 | **−1.506** / null | 73 / 73 | 3.906 / 3.500 | null / null |
| num_58 | 58 / 58 | 3.640 / 3.625 | null / null | 58 / 58 | 3.515 / 3.500 | null / null |
| color_red | 红色 / 红色 | 5.953 / 3.875 | **−1.631** / null | 红色 / 红色 | 5.828 / 5.797 | 0.291 / 0.291 |
| color_blue | 蓝色 / 蓝色 | 3.891 / 3.844 | null / null | 蓝色 / 蓝色 | 5.860 / 5.781 | 0.306 / 0.275 |
| color_green | 绿色 / 绿色 | 3.922 / 3.844 | null / null | 绿色和红色 / 绿色 | 5.781 / 5.782 | 0.307 / 0.291 |

**null 的解释（必须按语义读，不能当成“更快”）**：

* **server_vad@450：10/12 的 `first_response` / `total` / `vad_hangover` 为 null**，原因是首个响应完成于 3.546–3.922s，而完整 TTS 句尾在 4.8s（数字）/5.2s（颜色）——**模型在用户还没说完时就答了**；首个 `response.done` 后 `run_attempt` 停止送音频，最后语音块未发送 → `speech_end=null`。“null”不代表延迟低，而代表提前截断。剩余 2 次（`num_73` r0、`color_red` r0）出现了第二段语音、首答在 6.016/5.953s（语音结束后），相对字段才有值；其 `vad_hangover` 为 **负值**（−1.506 / −1.631s），因为首次 `speech_stopped` 发生在句中停顿处、早于句尾 1.5–1.6s。
* **semantic_vad@300：6/12 为 null**，全部是数字题——它在数字题停顿处 ~3.09s 也提前 cut（比句尾早约 1.70s），首答 3.469–3.906s 早于 4.8s，因此相对句尾字段为 null。**只有 6 次颜色题真正等到了句尾**，这 6 次给出干净的正向时延：`vad_hangover` 0.275–0.307s、`first_response` 0.571–0.666s、`total` 0.587–0.697s、`created_after_speech_stopped` 0.281–0.360s。数字题的 `created_after_speech_stopped` 为 0.375–0.812s（从提前 cut 的 speech_stopped 算到 response.created，包含等待第二段/补全的时间，不能与颜色题的 0.28–0.36 直接比）。
* `server_vad@450` 的 `created_after_speech_stopped` 中位 0.313s；其中 10 次为 0.265–0.344s（单段提前 cut），2 次双段为 2.391/2.719s（先 cut，等到第二段后才响应）。

**事件/转写异常（重要风险）**：

* `asr_matches_question` 在两条件均 **0/12**（无一次转写完整问题）。`server_vad@450`：10 次只有第一段转写（“屏幕上最大的数字是多少？”/“画面中左边的按钮是什么颜色？”），2 次双段各得到两段转写；`semantic_vad@300`：数字题只有第一段转写，颜色题**只转写了最后一段**（“只回答颜色。”），且 `speech_started` 事件直到 5.06–5.11s 才出现（只覆盖句尾附近）。然而颜色题答案仍 6/6 正确（`input_audio_tokens` 仅 14，而 server 颜色题为 28–42）——说明模型可能仍收到了部分/压缩音频或凭图像+指令作答；我们无法从事件单独判定语义 VAD 内部的完整听觉内容，**只能报告观察到的事件与转写不完整**。
* 因此 12/12 correct 的说服力有限：这 6 个问题都很短，且第一段（数字题）或最后一段（颜色题）已含足够信息：数字题首段含“最大的数字是多少”，颜色题末段含“只回答颜色”；再加上图像即可答对。**若问题把关键对象/约束放在第二段（或更复杂），提前 cut 很可能直接答错或答漏。**
* 计分宽松：`color_green` semantic r0 回答“绿色和红色”仍按首个颜色词=绿色判 correct（实际多报了右侧按钮颜色）；数字/颜色题均以首个匹配为准。

### B.3 VAD 结论与建议

* **两条件在这 6 个 TTS 问题上正确率相同（12/12 vs 12/12），没有观察到语义 VAD 带来的正确率提升，也没有观察到它带来一致的端到端加速**：`server_vad@450` 的“快”是因为 12/12 都在 0.8s 句中停顿处提前截断（10/12 在句尾前 1.16–1.36s 就出答案），不是听完再快答；这在真实用户句中停顿时可能答非所问，不能算真正的延迟收益。
* `semantic_vad@300` 在真正等完句尾的 6 次颜色题上表现干净：**vad_hangover ≈ 0.29s、首响应 ≈ 0.60s、总时延 ≈ 0.63s**，符合“300ms 档收尾更快”的预期；但它在数字题上仍 6/12 提前 cut，且颜色题的事件/转写模式与数字题不同（`speech_started` 迟到、只转写末段），分段行为对题目内容敏感、不够稳定。
* **P0 建议**：**保持 `server_vad@450` 为生产默认**（当前 `qwen_client.py` 默认），不因 TTS 数据切换到 semantic；同时保留 `LUOZI_VAD_TYPE` / `LUOZI_VAD_SILENCE_MS` 开关。TTS 结果只作为回归基线：任何后续改动至少维持 12/12 correct 与 0 失败。
* **P1 建议**：把 `semantic_vad@300` 作为可选开关做**真人麦克风 A/B**（多说话人、不同语速、句中停顿、噪声、长问题），重点观察：① 句中停顿是否导致提前 cut（用“关键信息在后半句”的问题）；② ASR 转写完整性；③ 真人口述的 first_response 与用户主观“抢答/漏听”率；④ 结合 `eagerness` 等参数调优。只有真人数据确认不提前截断且正确率不降，再升默认。
* **风险**：TTS 非真人；0.8s 停顿是系统合成语音特性，真实用户停顿分布未知；样本仅 2 种固定问题模板 × 2 轮；颜色题 semantic 的转写异常原因未定论；`first_response`/`total` 在多数 server 与一半 semantic 运行中不可得（null），**不可把两侧 null 比例差异当作速度差异**。

---

## C. P1 ROI on/off 实测（最终冻结版 `f7273be1…`，`qwen3-vl-plus@1024`）

### C.1 方法

* 最终版 `ApiGrounder` 构造器显式参数：`model="qwen3-vl-plus", max_width=1024, keepalive=True, warmup_connection=True, cache_enabled=False, roi_enabled=True/False`；**两条件唯一差异为 `roi_enabled`**，传输层一致（同一进程内各自一个实例，keep-alive 连接复用；cache 关闭；评测前各调用一次 `warmup()`，即 token-less `GET {base}/models`，不产生 token）。
* 样本与 A 完全相同：28 个确定性分层目标（覆盖 6 图、9 kinds、8 个 icon-only、4 个宽链接、小控件、4 个英文指令、明暗主题）。每目标交替条件顺序（偶数 roi_on→roi_off，奇数 roi_off→roi_on），56 次 chat POST，**0 重试、0 失败、0 ROI 回退、0 缓存命中**；wall 约 77s（16:03:54–16:05:11）。
* warmup 观测：`roi_on` GET `/models` HTTP 401、耗时 149.9ms、`warmup=ok`；`roi_off` HTTP 401、94.4ms、`warmup=ok`。**401 是 token-less 设计下的预期响应**（未发送 Authorization，不产生 token）；两条件均有连接预热，不影响比较。
* ROI 仅由自然语言指令中的空间词（left/right/top/bottom/quadrant 及中文方位词）推导裁剪框，**不使用 planner 坐标**；ROI 调用失败（HTTP/网络/解析/null）时自动回退整帧一次。延迟为 `ground()` 端到端（含编码/请求/解析/坐标映射）；tokens 来自最终成功响应的 `usage`（若回退，内部失败尝试的 tokens 不计入 `usage`——本实验回退为 0，无此问题）；成本口径同 A。

### C.2 离线 ROI 覆盖（不花 API 调用，`derive_roi` 最终代码）

| 集合 | 目标数 | 触发 ROI | GT 中心在 ROI 内 | GT bbox 与 ROI 相交 | 被完全裁出 | ROI 面积/整帧（触发时） | ROI 面积/整帧（全体） |
|---|---:|---:|---:|---:|---:|---:|---:|
| 本样本 28 | 28 | 17（60.7%） | 17/17 | 17/17 | **0** | 60.6% | 36.8% |
| 全量 76 | 76 | 52（68.4%） | 52/52 | 52/52 | **0** | 61.3% | 41.9% |

（与本报告独立算出的全量离线结果一致；另见 api-fasteye 的 76 目标离线结论：52/76 触发、全部包含 GT、触发时平均面积 61.3%。）

### C.3 主结果（28 目标 × 2 条件 = 56 次 chat 调用）

| 条件 | n | hit% | IoU mean | IoU≥0.5 | center error mean / p50 / p95 (px) | API latency mean / p50 / p95 (ms) | prompt tokens mean | image tokens mean | total tokens mean | 估算成本合计（mean/call） | ROI applied / 回退 | 平均上传尺寸 |
|---|---:|---:|---:|---:|---|---|---:|---:|---:|---|---|---|
| **roi_on**（默认） | 28 | **28/28 = 100%** | **0.852** | 27/28 = 96.4% | **2.69** / 1.27 / 10.33 | 1400 / 1203 / 2094 | **633.6** | **490.4** | **660.1** | **¥0.025171**（¥0.000899） | **17 / 0** | 868×575 |
| roi_off（整帧） | 28 | 28/28 = 100% | 0.845 | 27/28 = 96.4% | 2.81 / 1.38 / 10.05 | 1348 / 1189 / 2143 | 785.2 | 642.0 | 811.6 | ¥0.029357（¥0.001048） | 0 / 0 | 1024×640 |

**ROI 差异（on − off，配对 28 目标）**：

| 指标 | 结果 |
|---|---|
| hit | 均 28/28；`roi_on_only_hit=[]`、`roi_off_only_hit=[]`（无命中翻转） |
| IoU≥0.5 | 均 27/28（无变化） |
| IoU mean | +0.0073（+0.9%）；逐目标 IoU 提升 11 个、下降 7 个、持平 10 个 |
| center error mean | −0.12px（2.69 vs 2.81）；中位 1.27 vs 1.38；p95 10.33 vs 10.05（噪声） |
| prompt tokens mean | **−151.6（−19.3%）**；image tokens mean **−151.6（−23.6%）**；total tokens −18.7% |
| 估算成本 | 合计 **−14.3%**（¥0.025171 vs ¥0.029357，省 ¥0.004186/28 次 ≈ ¥0.000150/次） |
| API latency | mean **+51.3ms（+3.8%）**、p50 +14.6ms（+1.2%）、p95 −49ms（−2.3%）；逐目标 13/28 ROI 更快、15/28 更慢 → **无稳定延迟收益** |
| ROI 生效 | 17/28（都是含方位词的目标）；无空间词的 11 个目标直接用整帧，无收益；回退 0 次；缓存命中 0；HTTP POST 均 28 次 |

**逐目标方向（说明 ROI 并非单向提升）**：

* ROI 明显改善 IoU（11 个）：`rail_settings` 0.884 vs 0.821、`task_browser` 0.847 vs 0.749、`title_search` 0.818 vs 0.721、`password_eye` 0.915 vs 0.836、`modal_close` 0.900 vs 0.849、`search_button` 0.904 vs 0.858、`nav_finance` 0.818 vs 0.737、`new_folder_button` 0.947 vs 0.926、`hot_workplace` 0.434 vs 0.383、`search_input` 0.980 vs 0.972、`tab_alerts` 0.955 vs 0.938。
* ROI 反而变差（7 个）：`back_button` 0.865 vs 0.929、`auto_update_toggle` 0.835 vs 0.910、`nav_general` 0.873 vs 0.937、`side_docs` 0.730 vs 0.851、`desktop_projects` 0.937 vs 0.957、`refresh_button` 0.820 vs 0.861、`action_star` 0.868 vs 0.890；但全部仍 hit，除 `side_docs`/`nav_general` 外 center error 仍在 1–3px 级。
* 本身难例：`hot_workplace`（长链接 208×36）ROI on/off 都只有 IoU 0.434 / 0.383（center err 27.17 / 28.93px，中心仍命中）；`remember_checkbox` 两者均 0.594；`plan_details_link` 两者均 0.556。这些是模型/标注边界问题，不是 ROI 引入。
* `roi_on` 中 17 次生效的裁剪：例如 `nav_finance` [1024×416，y:top]、`search_button` [725×453，x:right+y:top]、`rail_settings` [666×640，x:left]、`task_browser` [1024×416，y:bottom]、`title_search` [725×453，quadrant:top_right]、`login password_eye` [666×640，x:right]、`auto_update_toggle` [666×640，x:right]。与离线框一致。

### C.4 ROI 结论、风险

* **结论：在本样本与最终代码上，支持保持 `ROI=1` 默认**。理由：准确率指标持平略优（hit 相同、IoU≥0.5 相同、IoU mean +0.007、center mean −0.12px；11 升 7 降），prompt/image tokens 降约 19%/24%，估算成本降 14.3%；延迟没有可测收益（p50 +15ms、mean +51ms，属噪声），所以 **ROI 的收益是省 token/带宽/成本，不是提速**——对外不要把它宣传为延迟优化。
* **风险**：
  1. ROI 仅在自然语言含空间词时生效（本样本 17/28，全量 52/76）；其余仍整帧，收益有限且依赖指令措辞。
  2. **裁错风险是静默的**：自动回退只覆盖 HTTP/网络/解析/null，不覆盖“目标被裁出 ROI 后模型仍返回一个框”的情况；合成图 17/17 都裁在框内，真实桌面/多屏/DPI/弹窗遮挡下未必。上线后应监控 `roi.applied` 与实际命中率，并保留 `LUOZI_GROUNDER_API_ROI=0` 一键回退。
  3. 本样本 n=28、单次/目标、非随机、合成图；17 次 ROI 生效 × 2 条件下 IoU 有升有降，均值差 +0.007 不具统计显著性，不能保证真实桌面不退化。
  4. 延迟没有收益，且绝对延迟受网络/服务负载影响大；ROI 增加一次本地裁剪/编码（~几 ms，已被端到端覆盖）。
  5. warmup 的 token-less GET `/models` 返回 HTTP 401（按设计不带 token，`warmup=ok`）；它只建立 TCP/TLS，不验证鉴权；不要把它当鉴权探针。

---

## D. 最终推荐配置（P0 / P1）与风险

| 优先级 | API 快眼 | VAD | 依据 / 说明 |
|---|---|---|---|
| **P0 现在** | **`qwen3-vl-plus`，`max_width=1024`，`ROI=1`**；最终版默认 keep-alive/预热/缓存保持开启 | **`server_vad@450`（保持现行默认）** | API：旧全帧 A/B 中准确率最高（hit 28/28、IoU 0.846、IoU≥0.5 27/28、center 2.72px），p50 与 @768 持平、p95 优于 @768 与 omni；最终版 ROI on 无准确率回退、tokens −19%、延迟中性。VAD：TTS 12/12 correct 且 0 失败；但 TTS 非真人、提前 cut 风险未解，**不据 TTS 改默认** |
| **P1 验证/成本档** | `qwen3-vl-plus@768`（成本档，canary）；或 ROI 真实桌面评测后再决定是否维持 ROI=1 | **`semantic_vad@300` 作为开关做真人麦克风 A/B** | @768：hit / IoU≥0.5 与 @1024 持平、prompt −35.7%、成本 −26.7%、p50 持平；代价 IoU −0.089、center +1.14px、p95 +343ms。VAD：TTS 12/12 correct，颜色题等句尾时 hangover 0.29s / first 0.60s / total 0.63s；但数字题 6/12 仍提前 cut、ASR 只转写部分问题，需真人验证“不抢答/不丢后半句”后再升默认 |
| **不推荐默认** | `qwen3.8-omni-flash@1024/@768`；`qwen3-vl-plus@640` | 不建议仅凭本 TTS 将 `semantic_vad@300` 设为唯一默认；不建议回到旧式更长 hangover 硬等待（未测） | omni：IoU 0.68/0.57、IoU≥0.5 71%/54%、p95 11.9s/7.5s、max 16.4s（长尾严重）。@640：漏齿轮图标、IoU≥0.5 85.7%、无延迟/成本优势（相对 @768）。VAD：TTS 不能替代真人；两条件都可能提前 cut |

**发布前仍需人/其他任务确认的风险清单**：

1. **A/B 版本混用风险**：`api_ab_results.json` 的 model×width 数字来自旧 sha `6cca21af…`；`roi_results.json` 来自最终 sha `f7273be1…`。不要将 A/B 的绝对延迟当作最终版延迟；最终版绝对延迟应以 ROI on/off 的 1348–1400ms mean / 1189–1203ms p50 为参考（同网络同时段）。
2. **合成基准局限**：所有 API 数据都在 `datasets/synth_grounding` 的 1024×640 Pillow 合成图上；需要真实桌面截图（多 DPI、真实字体/图标、遮挡、动画）复核命中率与 ROI 裁错率。
3. **样本量与随机性**：API A/B 28 目标/条件（非随机），VAD 6 题×2 轮；小样本置信区间宽，p95 尤其不稳；没有做显著性检验。
4. **VAD 只能 TTS 验证**：真人麦克风、噪声、方言/口音、句中停顿、长问题都未测；`semantic_vad` 的事件/转写异常需要真机复核；不要把 TTS 12/12 当作生产安全证明。
5. **计分宽松**：hit=中心落框；颜色题取首个颜色词（“绿色和红色”算对）；API IoU 对长链接/小控件受标注边界影响，建议结合 center error 与真实点击成功率看。
6. **成本估算**：按公开标价、未计缓存/免费额度/地域；`vl-plus@1024` 有少量自动缓存 token 未折价；仅用于相对量级。
7. **API 稳定性**：本次 A/B 0 失败、ROI 0 失败/0 回退；但 omni 长尾高、曾出现点格式/代码块包裹回复；线上仍需超时/重试/失败降级（退回本地 grounder 或 planner 坐标）策略。

---

## E. 复现与文件

```powershell
cd D:\APP\deepseek\许愿池\luozi

# A) 模型/分辨率 A/B（旧全帧协议；在最终代码上复现旧协议需关 ROI/CACHE/WARMUP）
#    结果文件已存在时会复用/续跑；要全新复现请先备份并移走 api_ab_results.json 与 api_ab_calls.jsonl
$env:LUOZI_GROUNDER_API_ROI = '0'
$env:LUOZI_GROUNDER_API_CACHE = '0'
$env:LUOZI_GROUNDER_API_WARMUP = '0'
# 可选：连传输也复刻旧版“每次新建连接”时再加 $env:LUOZI_GROUNDER_API_KEEPALIVE = '0'
.venv\Scripts\python.exe research\latency\api_ab_probe.py --pilot-only   # 每条件 1 次 warmup（5 次）
.venv\Scripts\python.exe research\latency\api_ab_probe.py                # 28 目标 × 5 条件 = 140 次

# B) VAD（2 轮 × 6 题 × 2 条件 = 24 次 Realtime 会话；--rounds 1 可做 12 次冒烟）
.venv\Scripts\python.exe research\latency\vad_probe.py --rounds 2

# C) ROI on/off（最终版；28 目标 × 2 条件 = 56 次 chat + 2 次 warmup GET）
.venv\Scripts\python.exe research\latency\roi_probe.py
```

* 依赖：`luozi\.venv\Scripts\python.exe`（Pillow、requests、websockets 已装）；API key 经 `server.load_api_key()`/环境变量读取。脚本不打印/落盘 key；`api_ab_calls.jsonl`、`roi_calls.jsonl` 只记录条件/目标/延迟/错误摘要。
* `api_ab_probe.py` 支持 `--pilot-only`、`--conditions`、`--limit`、`--max-retries`（默认 5），默认续跑；`vad_probe.py` 支持 `--rounds`、`--conditions`、`--trials`、`--fresh`；`roi_probe.py` 支持 `--limit`（仅调试）、`--max-retries`。
* 测试资产复用：`experiments/qwen_continuous/audio/{number,color}.wav` 与 `frames/*.jpg`（已存在，未重新合成）。

### 文件清单与调用统计

| 文件（均在 `luozi/research/latency/`） | 内容 | 规模 / 调用 |
|---|---|---|
| `api_ab_probe.py` | A 探针：样本、条件、原始调用、评分、汇总、增量落盘、续跑 | 28 目标 × 5 条件 |
| `api_ab_results.json` | A 结果：protocol、selection、summary、每目标 rows（含 raw/usage/bbox）、paired 命中、源码哈希、calls_log | 140 评分调用 + 5 warmup = **145 次**；0 失败/0 重试；15:53:42–15:59:17（调用窗口） |
| `api_ab_calls.jsonl` | A 每次 HTTP 调用审计日志（无 key/请求体） | 145 行 |
| `vad_probe.py` | B 探针：复用 `run_attempt` + 仅改 turn_detection；null 解释与派生量、聚合、增量落盘 | 2 条件 × 6 题 × 2 轮 = **24 次会话**；0 失败/0 重试；wall **148.7s** |
| `vad_results.json` | B 结果：method、summary（含 null 原因计数、derived、逐题答案）、24 次 attempts（含压缩 trace） | 24 次 Realtime 会话 |
| `roi_probe.py` | C 探针：最终版 ROI on/off，固定 keepalive+warmup、关闭 cache；离线 ROI 覆盖 | 28 目标 × 2 条件 = **56 次 chat** + 2 次 warmup GET；0 失败/0 重试/0 回退/0 缓存命中；wall≈77s |
| `roi_results.json` | C 结果：源码校验（`matches_expected_final=true`）、离线覆盖、summary、paired、56 行 rows（含 roi/attempts/upload_frame） | 56 行 |
| `roi_calls.jsonl` | C 每次 `ground()` 审计日志 | 56 行 |
| `report.md` | 本报告 | — |

> 统计口径说明：任务 A 原预算“≤约 150 次 API 调用” → A 实际 **145 次**（含 5 warmup，未超）；ROI 是 lead 在 A/B 之后追加的独立 P1 验证，另用 **56 次 chat + 2 次 GET**（共 201 次 chat 调用跨两项实验）。VAD 为独立 Realtime 会话（24 次），不计入 API chat 调用。所有时间均为 Asia/Shanghai。

### 评测范围声明

本次只做独立基准评测：**没有修改** `grounding/`、`server.py`、`engine.py`、`qwen_client.py`、`experiments/`、`VERSION`、`README.md`、`CHANGELOG.md`，没有 release。`experiments/qwen_continuous/audio|frames` 复用现有资产未重写；`research/latency/` 下除本报告、脚本、结果与审计日志外无其他产品改动。`grounding/api_grounder.py` 的旧→新变更由 task-9 / api-fasteye 完成并冻结（最终 sha `f7273be1…`），本报告只读取与实测。

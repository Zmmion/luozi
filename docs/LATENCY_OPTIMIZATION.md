# 延迟优化（v2.1.0-dev）：P0 + P1 全部 + P2#2 推测预定位

> **v2.1.1-dev 速度优先调参（用户：不需要节省 token，只要求快速反应）**：监听帧率恢复5fps；推测预定位更激进（max attempts 4、debounce 0.06s、TTL 8s、wait 2.2s、目标变化阈值0.75）。本文中 v2.1.0 的实测数字（尤其 TTS 3.31s vs 3.89s）来自旧参数；v2.1.1 的参数调整仅由单元/集成测试验证，尚无干净的第二个TTS A/B样本。详见第8节。

日期：2026-12-17｜基线：v2.0.3-dev（保留未覆盖）｜代码：v2.1.0-dev

## 0. 结论速览

| 项 | 结果 | 是否默认启用 |
|---|---|---|
| API keep-alive + 无 token 连接预热 | 复用 Session；warmup GET `/models`（可能401但已建立连接）| ✅ |
| API 结果缓存 | 同帧同 target 成功结果 8s TTL；重复调用 ms 级 | ✅ |
| API 模型/分辨率 | `qwen3-vl-plus@1024` 准确率最高、p50 与768持平；不换默认 | 保持原默认 |
| ROI 裁剪 | 省词元/成本，但**真机 E2E 误裁**；延迟无收益 | ❌ 产品默认关闭（`...ROI=1` 可开） |
| 验证等待自适应 | 点击后按100/120/140ms轮询，变化即停；二次补查/通用动作/后帧等待均缩短 | ✅ |
| Prompt/Schema 压缩 | 合计字符 **−24.75%**，估算token −~740/轮；契约与安全语义保留 | ✅ |
| 监听帧率 + speech关键帧 | v2.1.0 试过5→3fps；v2.1.1 速度优先恢复**5fps** + 语音开始立即强制关键帧 | ✅ 5fps |
| VAD semantic300 | TTS：等到句尾的样本 first response p50 0.596 vs 0.987s；引擎TTS E2E保留停顿整句(3.31s vs server450切成两轮4.77s)；但两种VAD在部分TTS题都会提前截断，无真人A/B | ✅ v2.1 默认 semantic300（可env回退 server450） |
| P2#2 推测预定位 | TTS `speech_stopped→click` **3.31s vs 3.89s（−0.58s）**；文本输入命中预取并正确点击 | ✅ 应用默认开启（可env关） |

全仓 **597 tests OK（2 skipped）**。新增/扩充：API grounder 31、Prompt压缩23、推测预定位45、自适应验证4、engine集成13。

## 1. 延迟结构与基线

API 模式下一次“点击保存”的主要阶段（前期实测，单样本范围）：

1. VAD 句尾等待：`server_vad@450` 约0.45s；`semantic_vad@300` TTS上hangover约0.28–0.31s。
2. 云端 Qwen 实时模型：语音结束后首个响应/工具参数约0.6–3s（受网络/服务端负载影响，无法通过 prompt 完全消除；实时模型不支持 reasoning_effort）。
3. 本地/API 快眼 grounding：本地约1.5–2.8s；API `qwen3-vl-plus@1024` p50约1.2–1.5s、p95约2.1s（含本地编码/HTTP/解析）。
4. 点击后验证等待：旧版固定 settle 0.25s + 二次补查 0.18s；v2.1 自适应。
5. 点击后到 finish：约1s左右（任务收尾回合）。

## 2. P0 实施与实测

### 2.1 API 快眼连接复用 + 预热 + 缓存（`grounding/api_grounder.py`）

- **keep-alive**：复用单个 `requests.Session`（HTTPAdapter pool_connections=2, pool_maxsize=8, max_retries=0）；`close()` 释放；`LUOZI_GROUNDER_API_KEEPALIVE=0` 退回一次性连接。
- **warmup**：`GET {base}/models`，**不带 Authorization**、超时≤5s；永不抛异常、不影响 ready；`extra.warmup` 记录 `ok/disabled/skipped_injected_transport/failed`。真实网关返回401（~94–150ms），属于无token预热的预期；本地测试证明同一TCP连接可复用。
- **缓存**：LRU 32、TTL 8s、只缓存 `ok=True`；key=图像内容 blake2b-128（max_width归一化后RGB全像素）+原帧尺寸+原始instruction+screen_origin+resolved_screen+screen_size+frame_scale+model/base/max_width/prompt hash/default_confidence+roi_enabled；不含request_id；返回独立副本 `extra.cached=true`、`cache_age_ms`等。
- 相关 env：`...CACHE`（1）、`...CACHE_TTL`（8）、`...CACHE_SIZE`（32）、`...KEEPALIVE`（1）、`...WARMUP`（1）。
- 验证：`tests/test_api_grounder.py` 31 tests（原6保留+25新增：真实localhost HTTP/1.1 keep-alive同端口复用、warmup失败不阻塞、缓存命中/TTL/LRU/失败不缓存、ROI映射/回退、key脱敏）。

### 2.2 API 模型 / 分辨率 A/B

真实在线 API，28个确定性分层目标（覆盖6图、9种控件、8个无文字图标、18个小控件、4个宽链接、4个英文指令），5条件×28=140次评分调用+5warmup，0失败/0重试。

| 条件 | hit | IoU mean | IoU≥0.5 | center mean/p95 px | latency mean/p50/p95 ms | prompt/out tok | 成本¥/call |
|---|---:|---:|---:|---|---|---|---:|
| **qwen3-vl-plus@1024（默认）** | 28/28 | **0.846** | 27/28 | 2.72/9.47 | 1570/**1454**/2215 | 785/26 | 0.00105 |
| qwen3-vl-plus@768 | 28/28 | 0.758 | 27/28 | 3.86/8.09 | 1584/1452/2558 | 505/26 | 0.00077 |
| qwen3.8-omni-flash@1024 | 28/28 | 0.684 | 20/28 | 5.66/17.31 | 3797/2429/11866 | 788/27 | 0.00070 |
| qwen3.8-omni-flash@768 | 28/28 | 0.566* | 15/28* | 6.86/19.31 | 3201/2414/7521 | 508/28 | 0.00048 |
| qwen3-vl-plus@640 | 27/28 | 0.710 | 24/28 | 7.31/30.57 | 1478/1497/2012 | 385/26 | 0.00065 |

\*omni@768 有1次只返回2个数，按点解析：hit、无bbox；IoU≥0.5按全28计为15/28（按27可评样本15/27=55.6%）。

- **结论**：默认保留 `qwen3-vl-plus@1024`；`@768` 可作成本档（hit相同、成本−26.7%，但框略松；p50不降）；不推荐 omni（IoU差+长尾）或@640（漏齿轮图标）。
- 说明：本批A/B由旧版全帧/无缓存/无预热路径执行（源码 sha 6cca…）；最终版可关 ROI/CACHE/WARMUP/KEEPALIVE 复现。完整数据/逐目标在 `research/latency/report.md` + `api_ab_results.json`。

### 2.3 VAD（TTS）

24次全新会话：2条件×6题×2轮；0失败。TTS含约0.8s句中停顿；**不是真人麦克风**。

| 条件 | correct | first_response（等到句尾的样本）p50 | total p50 | vad_hangover p50 |
|---|---:|---|---|---|
| server_vad@450 | 12/12 | 0.987s（仅2/12非空） | 1.041s | —（提前截断，无有效） |
| semantic_vad@300 | 12/12 | **0.596s**（6/12非空） | **0.635s** | 0.291s |

- server450：12/12在停顿处提前cut；semantic300：6/12提前cut（全部数字题），6次颜色题等到句尾。
- 两种VAD都出现提前切轮/ASR不完整；但 semantic300 早切比例更低（6/12 vs12/12）、等到句尾的样本更快。
- **进一步引擎E2E**：用TTS“请点击右侧靶场窗口里的保存按钮，完成后结束。”（6s前导静音）经真实引擎：`semantic_vad@300` 将整句保留在一个turn，`speech_stopped→click` 3.313s、推测命中1次；`server_vad@450` 在停顿处切成“请点击…保存按钮”+“完成后结束”两轮，`speech_stopped→click` 4.77s且推测未命中（reset丢弃首轮预取）。因此v2.1产品默认切到 `semantic_vad@300`。
- 真人麦克风仍建议A/B（关键信息在后半句、句中停顿、ASR完整性）；若出现切句/抢答，设 `LUOZI_VAD_TYPE=server_vad`、`LUOZI_VAD_SILENCE_MS=450` 回退。

### 2.4 验证等待自适应

- `FastVisualPointer` 新增 `verify_delays`（None时为旧单次settle）；engine在 `LUOZI_VERIFY_ADAPTIVE=1`（默认）时传 `100,120,140ms` 轮询：每次取新帧检查变化，**首次变化即返回**；未变化按完整序列最多0.36s。
- engine 的点击二次敏感全局差：`100,120ms`（旧固定0.18s）；`type_text/press_key/scroll`：`100,140,180ms`（旧0.18+0.22）；动作后推新帧等待 `0.28→0.12s`。
- 新增 `tests/test_latency_adaptive.py` 4 tests：首次poll变化即停（只sleep0.10）、第二次poll变化（sleep0.10,0.12）、无变化走满并保持unverified、GroundingHit.extra透传。

## 3. P1 实施与实测

### 3.1 Prompt / Schema 压缩

| 指标 | 压缩前 | 压缩后 | 变化 |
|---|---:|---:|---:|
| SYSTEM_PROMPT 字符 | 5315 | 3606 | −32.15% |
| TOOLS compact JSON 字符 | 3652 | 3142 | −13.96% |
| 合计 | 8967 | 6748 | **−24.75%** |
| 粗估 tokens (chars/3) | ~2989 | ~2249 | −~740 |

- 结构骨架（工具名/参数/required/enum/default/min-max/additionalProperties）未动；只压缩描述；9工具/无坐标/安全/证据门禁/打断撤销/速度提示全部保留。
- Prompt 使用工具的简短名称并依赖同时发送的 schema 参数说明；未来若只发prompt不发schema需要补回。
- `tests/test_prompt_compression.py` 23 tests；原 `vision_policy`、engine、全量测试通过。

### 3.2 ROI 裁剪（自然语言空间词 → 保守半屏/象限裁剪）

- 不新增任何 planner 坐标参数；仅从 target 文本中英方向词（左/右/上/下/顶/底/中/quadrant）推导；方向半屏+15%边距、每条轴≥50%、面积≥50%；矛盾线索→无ROI。
- 裁剪→API→按原整屏坐标还原；ROI调用HTTP/网络/解析/null失败→整帧回退一次；无空间词→全帧；`extra.roi`/`attempts` 记录。
- **A/B（最终代码，qwen3-vl-plus@1024，28×2=56次，0失败/0回退/0缓存）**：

| 条件 | hit | IoU mean | IoU≥0.5 | latency p50/p95 | prompt tok | image tok | 成本合计 |
|---|---:|---:|---:|---|---:|---:|---:|
| ROI on | 28/28 | 0.852 | 27/28 | 1203/2094ms | 633.6 | 490.4 | ¥0.02517 |
| ROI off | 28/28 | 0.845 | 27/28 | 1189/2143ms | 785.2 | 642.0 | ¥0.02936 |

- ROI 省 prompt −19.3%、image −23.6%、成本 −14.3%，**延迟无稳定收益**（p50 +14.6ms，噪声级）；17/28触发ROI；离线全量：52/76触发，GT中心全在ROI内。
- **真机 E2E 反例（重要）**：`out_v21_final` 中 target“右侧靶场窗口里的‘保存’按钮”，ROI 将画面裁到右侧，API 返回了相邻“打开确认对话框”按钮中心(778,250)，点击并误报成功；靶场 `btn_open_dialog=1, saved_snapshot=false`。随后关闭 ROI 默认，同一 target 正确点击(621,247)，`btn_save=1, saved_snapshot=true`。
- 因此 **产品默认 `LUOZI_GROUNDER_API_ROI=0`**；`=1` 可开启（适合逐类验证过、不含窗口位置词混淆的场景）。失败回退只覆盖请求/解析失败，不覆盖“confidently wrong”。

### 3.3 监听帧率 + 语音关键帧

- v2.1.0 曾把 `LUOZI_LISTENING_FPS` 默认5→3fps（省 CPU/截图）；**v2.1.1 速度优先恢复5fps**。`LUOZI_ACTING_FPS` 仍8fps。
- `input_audio_buffer.speech_started` 时调用 `stream.request_keyframe()`：立即抓取并编码一帧，保证模型在本句开始有最新画面，弥补低监听帧率。

### 3.4 Grounding 缓存

- 见 2.1；在真实文本任务中推测缓存目标已完成（latency 1,219ms），planner locate 命中缓存等待547ms；最终测试 `cache` 记录目标status ok、hits1。

## 4. P2#2 推测预定位（语音未结束前）

### 4.1 Trace 证据

分析30条Qwen连续流trace：

- `speech_started→首个delta` p50 0.250s；`speech_stopped→completed` p50 0.234s；`speech_stopped→首个回答delta` p50 0.453s。
- 停止前 422/422 个delta 的 `text` 为空、`stash` 全非空；`text+stash` 422/422 是最终转写前缀；非空`text` 91/91是前缀。
- 30/30句在 `speech_stopped` 前出现可用目标，首次有效目标=最终目标；VQA长句首次目标提前量 p50 **4.04s**（去抖后3.86s）。这是慢速TTS VQA的上限参考，真实短指令提前量会小很多。

### 4.2 模块与安全设计（`speculation.py`）

- `extract_target_guess(partial)`：去礼貌/动作前缀/问句/收尾话术，保留位置+外观+控件；不完整/泛称→None；修复“请点击…保存按钮，完成后结束。”→“右侧靶场窗口里的保存按钮”。
- `target_matches(spec, instruction)`：归一化相等/安全包含/相似度≥0.72，加位置/颜色冲突、bigram floor、英文词集等保护；宁可miss。
- `SpeculativeGrounder` 包装任意 grounder：后台线程去抖预取（v2.1.0实测参数：debounce0.18s、max2/句、TTL6s、等在飞2s；**v2.1.1速度优先：debounce0.06s、max4/句、TTL8s、wait2.2s、目标变化阈值0.75**）；`locate()` 在匹配+帧未变+TTL内直接复用（可多次复用）；不匹配/帧变/过期/失败/超时/坐标元数据不同→回退 base.locate；**不执行任何GUI动作**。
- 结果副本 `extra.speculative_hit=true` 等；`snapshot()` 暴露 attempts/hits/misses/hit_rate/base_calls_saved/wasted_attempts/waited_ms_est/saved_ms_est/partials/cache；`LUOZI_SPECULATION=0` 透明回退。
- engine 接线：`transcription.delta` 用 `(text+stash)` 调 `note_partial`；`speech_started`/typed 重置utterance；`transcription.completed` 与 typed 文本也喂；`speech_stopped` 不取消在飞；`_get_vision_pointer` 把 wrapper 作为 grounder；`/api/status` 暴露 `speculation`/`speculationError`。

### 4.3 真机 TTS A/B 与文本复测

语音：`ui_gallery` 保存按钮，TTS“请点击右侧靶场窗口里的保存按钮，完成后结束。”+引号；相同音频（6s前置静音确保会话稳定）。

| 运行 | speech_stopped→activity false | visual_click 事件t | 相对speech_stopped | action latency_ms | 推测attempts/hit/wasted | saved_ms_est |
|---|---:|---:|---:|---:|---|---:|
| 开启推测（`out_speculative`） | 9.781s | 13.094s | **3.313s** | 2351 | 2 / 1 / 1 | 562 |
| 关闭推测（`out_speculative_control`） | 9.891s | 13.782s | **3.891s** | 2599 | — | — |

- 开启时：第1次预取在语音结束前触发（target“右侧靶场”不完整，未命中，浪费1次）；第2次完整目标预取在planner思考期间命中；`waited_ms_est=1625`，`base_calls_saved=1`。
- 观察到的 `speech_stopped→click` 改善约 **−0.58s**（与 saved_ms_est 562ms 一致）；单样本，云端/网络有波动，不能当统计保证。
- 文本输入（最终产品码，ROI默认关）：`visual_click` 1次命中(621,247)，`finish`成功，`btn_save=1/saved_snapshot=true`，脚本4.39s；spec attempts=1/hit=1/wasted=0，waited547ms，saved672ms。

### 4.4 成本/风险

- 推测只预取不点击，错误猜测仅浪费一次API调用；真机TTS为2次尝试1次浪费（约¥0.001/句量级）；文本输入0浪费。
- API成本敏感：`LUOZI_SPECULATION=0` 或 `LUOZI_SPECULATION_MAX_ATTEMPTS=1`；本地快眼可默认开（浪费本地算力）。
- 匹配假阳性/同义改写、动画帧变化、TTL过期、超时回退（API可能双请求）等风险详见 `research/latency/speculation/report.md`。

## 5. 产品默认配置（v2.1.1-dev）

```text
LUOZI_GROUNDER_MODE=api               # 默认文件 api（在线 qwen3-vl-plus，不占显存）
LUOZI_GROUNDER_API_MODEL=qwen3-vl-plus
LUOZI_GROUNDER_API_MAX_WIDTH=1024
LUOZI_GROUNDER_API_KEEPALIVE=1
LUOZI_GROUNDER_API_WARMUP=1
LUOZI_GROUNDER_API_CACHE=1  (TTL 8s, size 32)
LUOZI_GROUNDER_API_ROI=0              # 产品默认关闭（真机误裁反例；=1可开）
LUOZI_VAD_TYPE=semantic_vad           # v2.1 默认（TTS+引擎E2E更快；真人可env回退server450）
LUOZI_VAD_SILENCE_MS=300
LUOZI_VERIFY_ADAPTIVE=1               # 100,120,140ms轮询
LUOZI_LISTENING_FPS=5                 # v2.1.1恢复5fps；speech_started强制关键帧
LUOZI_SPECULATION=1                   # 语音未结束前预定位；0关闭
LUOZI_SPECULATION_MAX_ATTEMPTS=4      # v2.1.1：2→4，更多预取换更早命中
LUOZI_SPECULATION_DEBOUNCE_S=0.06     # v2.1.1：0.18→0.06
LUOZI_SPECULATION_TTL_S=8             # v2.1.1：6→8
LUOZI_SPECULATION_WAIT_S=2.2          # v2.1.1：2.0→2.2
LUOZI_SPECULATION_CHANGE_THRESHOLD=0.75  # v2.1.1：0.85→0.75
```

关闭任一优化：相应 env 设0/旧值即可回退，不需改代码。

## 6. 复现命令

```powershell
cd D:\APP\deepseek\许愿池\luozi
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
.\.venv\Scripts\python.exe -m unittest tests.test_api_grounder tests.test_prompt_compression tests.test_speculation tests.test_latency_adaptive
# 基准（会消耗API额度；详见 research/latency/report.md）
.\.venv\Scripts\python.exe research\latency\api_ab_probe.py
.\.venv\Scripts\python.exe research\latency\roi_probe.py
.\.venv\Scripts\python.exe research\latency\vad_probe.py --rounds 2
```

## 7. 仍未解决 / 下一步

1. **Qwen云端推理**是最大波动（首响应约0.6–3s）；实时模型不支持 reasoning_effort，prompt压缩不能消掉；可考虑更稳定的网络或专用CUA模型。
2. **API grounding p50~1.2–1.5s**：降低分辨率不提速（受服务端固定开销/排队影响）；point-only输出、更小/更快专用模型、ROI精准化仍值得试。
3. **VAD 真人麦克风 A/B**：v2.1默认semantic300（TTS与引擎E2E更快/更完整），但TTS仍有部分提前截断；需真人测关键信息在后半句/长停顿，若切句/抢答可env回退server450。
4. **ROI**：当前规则会把“右侧窗口里…”这类窗口位置词当成裁剪范围；需更精细的“窗口/控件”语义解析或模型二阶段后再开默认。
5. **推测预定位**：真实短指令提前量/命中率/浪费率还需30+句真机统计；可优化为只对完整控件尾词触发（减少“右侧靶场”这类无效预取）；可考虑本地模式默认开、API模式观察浪费率（默认已开、可关）。
6. 真实桌面30–50次任务基准、telemetry任务级自动trace仍待补；语义状态verifier仍待补。

## 8. v2.1.1-dev 速度优先调参

- 用户明确“不需要节省 token 用量，只要求快速反应”。因此：
  - 监听帧率 3→**5fps**（保留 speech_started 强制关键帧）。
  - 推测预定位更激进：`MAX_ATTEMPTS 2→4`、`DEBOUNCE 0.18→0.06s`、`TTL 6→8s`、`WAIT 2.0→2.2s`、`CHANGE_THRESHOLD 0.85→0.75`。允许每句多花至多几次 API 预取，以更早启动/更早命中；安全回退逻辑不变，仍只预取不点击。
  - ROI 继续默认关闭：它只省 token/不提速，且曾真机误裁；现在更无理由开启。
  - API 模型/宽度保持 `qwen3-vl-plus@1024`：A/B 中最快且准确率最高，`@768/@640` 并不更快，omni 长尾更差。
  - 缓存/keep-alive/预热/Prompt压缩保留：它们的价值本来就包含直接降延迟，不只是省 token。
- 验证：全仓 **597 tests OK（2 skipped）**；`tests/test_speculation.py` 45项按新默认更新并通过。v2.1.1 预取参数尚无新的干净TTS A/B样本（此前 TTS harness 出现首段丢失/会话不稳定）；已有 TTS 3.313s vs3.891s 对比属于 v2.1.0 参数。

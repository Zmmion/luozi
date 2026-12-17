# 推测预定位（Speculative Grounding）调研与验证报告

- 任务：`task-12`（P2#2 语音未结束前推测目标并预定位），v2.0.3-dev，**未 release**。
- 本次只写：`luozi/speculation.py`、`luozi/tests/test_speculation.py`、`luozi/research/latency/speculation/**`。
  未改 `engine.py` / `vision_policy.py` / `qwen_client.py` / `vision_prompt.py` / `VERSION` / `README` / `CHANGELOG`；
  未调用真实 API、未打印或落盘任何 key、未执行鼠标/GUI 动作。
- 产物：
  - `speculation.py`（≈2100 行，含中文 docstring）
  - `tests/test_speculation.py`（45 个 unittest 用例）
  - `research/latency/speculation/probe_traces.py`、`trace_analysis.json`、`trace_analysis.md`、`test_run*.log`
- 一句话结论：**30/30 条 trace 在 `speech_stopped` 之前就已出现可抽取、且与最终目标一致的目标描述**；p50 提前 **4.04s**（TTS 慢速场景，详见 §1 的适用范围）。独立模块与 45 个单测已全绿；建议本地快眼默认开启推测预定位，API 模式先以 `max_attempts=1` 灰度并测量浪费率；任何未命中/过期/帧变化/失败都回退 `base.locate`，不改变定位正确性，代价只是最多 2 次多余底层调用。

---

## 1. 已有 Qwen trace 量化分析

数据：`luozi/experiments/qwen_continuous/traces/*.json`，共 **30 条**（num/color 两类问题 × 1/4/8/10fps/single 五档 × 3 次）。
每条 trace 是合成 TTS 语音的 **VQA 问答**（不点击屏幕），只用于观察 ASR 部分转写的时序与文本形态，不代表真实点击任务的成功率。
探针：`probe_traces.py`（导入真实 `extract_target_guess` / `target_matches`）；完整逐条数据见 `trace_analysis.json`，分组简报见 `trace_analysis.md`。

### 1.1 delta / stash 字段形态

| 指标 | 数值 |
|---|---|
| delta 事件总数 | 513（`speech_stopped` 前 422，之后 91） |
| 事件字段 | `text`, `stash`, `language`, `emotion`, `item_id`, `content_index`, `event_id`, `obfuscation`, `type` |
| `speech_stopped` 前 `text` 是否全为空 | **是（30/30 条，422/422 事件）** |
| `speech_stopped` 前 `stash` 是否全非空 | **是** |
| `speech_started` → 首个 delta | p50 **0.250s**（min 0.187 / max 0.469） |
| 每句 delta 数（前 / 后） | 前 p50 13~16；后 p50 2~4（30/30 条都有 post-stop delta） |
| `speech_stopped` → `completed` | p50 **0.234s**（min 0.172 / max 0.578） |
| `speech_stopped` → 首个 `response.text.delta` | p50 **0.453s**；每句完整说话时长 p50 5.58~6.08s（TTS 音源固定 5s） |

关键发现：

1. **说话未结束时 `text` 恒为空，全部信息在 `stash`**；`stash` 是“整句到目前为止的未稳定尾部”（会重复携带前文，并带 ASR 临时标点/句号），不是增量片段。`speech_stopped` 后 0.17~0.58s 的 `text+stash` 才完成稳定前缀/尾部切分。因此 engine 必须喂 **`text + stash`**（当前已按此接入），只喂 `text` 会几乎永远得到空串；只喂 `stash` 在停止后也可用但会丢稳定前缀。
2. **`text+stash` 基本是最终转写的字面前缀**：`text+stash` 归一化后 507/513 是最终转写的字面前缀；6 条非前缀全部是 `speech_stopped` 之后的 `平/平。` 噪声事件；**`speech_stopped` 前的 422 条全部是前缀**。非空 `text` 事件 91/91 都是最终转写前缀。
3. `stash` 会带临时标点：30/30 条 trace 都出现 `…。` 这类尾部句号；抽目标前已剥离，不影响抽取。
4. `stash` 是临时文本而非稳定结果，不能直接当 “已确认转写” 持久化；只用于推测预取，最终仍以 `completed` / 最终指令为准。

### 1.2 目标何时可用、提前多久

`extract_target_guess` 在目标名词首次完整出现时给出目标（不完整前缀如 `屏幕上最大` / `画面中左边` / `屏幕上最大的` 全部返回 `None`，不会触发预取）。
三组目标抽取一致：num 组 15/15 得到 `最大的数字`，color 组 15/15 得到 `左边的按钮`；30/30 条 trace 首次有效目标即匹配最终目标，且整句只有 **1 个不同有效猜测**（即最多只需 1 次预取，不会被目标漂移浪费）。

| 组（n=15） | 目标首次可用 t（p50, 相对 audio t0） | `speech_stopped` 前提前量 p50 [min, max] | 扣去抖 0.18s 后 | 相对 `completed` 提前量 p50 | 说话时长 p50 |
|---|---|---|---|---|---|
| num：`屏幕上最大的数字是多少？只回答数字。` → `最大的数字` | 2.468s | **3.828s** [3.766, 3.875] | 3.648s | 4.047s | 5.578s |
| color：`画面中左边的按钮是什么颜色？只回答颜色。` → `左边的按钮` | 2.375s | **4.312s** [4.203, 4.344] | 4.132s | 4.562s | 6.078s |
| 全部 30 条 | 2.429s | **4.039s** [3.766, 4.344] | **3.859s** | 4.29s | 5.797s |

（`speech_stopped` 前可用目标：30/30；首次有效猜测=最终目标：30/30。）

**例：`20261217_main_1fps_num_42_0.json`**（题述示例；`speech_started=0.688`，`speech_stopped=6.282`，`completed=6.485`，首个回答 delta=6.766）：

| t (s) | 事件 | `text` / `stash` | `extract_target_guess` |
|---|---|---|---|
| 0.688 | speech_started | — | — |
| 0.954 | delta | text=`''`，stash=`屏` / `屏。` | None |
| 1.079 | delta | text=`''`，stash=`屏幕` / `屏幕。` | None |
| 1.704 | delta | text=`''`，stash=`屏幕上` / `屏幕上最大` | None |
| 1.719 | delta | text=`''`，stash=`屏幕上最大。` | None |
| 2.454 | delta | text=`''`，stash=`屏幕上最大的` | None |
| **2.454** | delta | text=`''`，stash=`屏幕上最大的数字` / `屏幕上最大的数字是` | **`最大的数字`** ← 首次可用 |
| 2.469 | delta | text=`''`，stash=`屏幕上最大的数字是。` | `最大的数字`（同一目标） |
| 4.454~4.469 | delta | text=`''`，stash=`屏幕上最大的数字是多少？只回答。` 等 | `最大的数字`（同一目标） |
| **6.282** | **speech_stopped** | — | 此时目标已可用 **3.828s**；去抖后预取启动仍提前 **3.648s** |
| 6.469~6.485 | delta | text=`屏幕上最大的数字`，stash=`是多少？只回答数字` → `？只回答数字。` | `最大的数字`；6.485 completed |
| 6.766 | response.text.delta | `4` | — |

color 例（10fps_color_red）：`画面中左边的按钮` 在 2.375s 完整出现（此前 `画面中左边` / `画面中左边的` 均为 `None`），`speech_stopped=6.687` → 提前 **4.312s**；4.547s 的 `是什么颜色` 与 6.906s 的 post-stop delta 都保持同一目标。

### 1.3 预取时间线与端到端场景模拟

假设去抖 0.18s 后发预取、底层 grounder 耗时 G、最终 locate 在 `speech_stopped + planner_delay` 到达、期间画面不变、最终指令与预取目标匹配：

| 假设 grounder 耗时 G | 结果在 `speech_stopped` 前就绪的提前量 p50 [min, max] |
|---|---|
| 0.8s | **3.059s** [2.786, 3.364] |
| 1.0s | **2.859s** [2.586, 3.164] |
| 1.5s（本地快眼 p50 参考） | **2.359s** [2.086, 2.664] |
| 2.0s | **1.859s** [1.586, 2.164] |

场景模拟（默认 `wait_for_inflight_s=2.0`、`ttl_s=6.0`；完整 15 行见 `trace_analysis.md`）：

| G | planner_delay | 命中率 | 平均等待 | 平均节省 | 说明 |
|---|---|---|---|---|---|
| 0.8s | 0.5 / 1.0 / 1.5 / 2.0s | 100% | 0 | 0.80s | 立即命中 |
| 0.8s | 3.0s | 50% | 0 | 0.40s | **15 条 color 结果 TTL 6s 过期**（finish≈3.36s → locate≈9.69s，age≈6.33s）；num 仍命中 |
| 1.5s | 0.5 / 1.0 / 1.5 / 2.0 / 3.0s | 100% | 0 | 1.50s | 立即命中 |
| 2.0s | 0.5 / 1.0 / 1.5 / 2.0 / 3.0s | 100% | 0 | 2.00s | 立即命中 |

解读与适用边界（**重要**）：

- 这是**合成 TTS 慢速提问**（每句 ~5.5–6.1s）下的**上限参考**：目标在句子中段就完整出现，所以提前量高达 3.8–4.3s。真人短指令（如“点击保存按钮”约 1s 说完）目标可能到句末才完整，提前量会小得多（预计 0.1–0.6s 量级），收益主要来自“预取提前启动 + `locate` 在飞等待与底层耗时重叠”，预期实际节省约 **0.3–1.5s**，需真实任务 A/B 验证，不能直接外推 4s。
- trace 是 VQA 问答、最终不会调用 grounder；若把预取接到这种“只回答不点击”的流程，预取调用 100% 是浪费。因此仅在纯视觉动作路径（planner 会调 `visual_click` 等）启用；浪费率必须用 §5 的方法在真实动作任务上量。
- `TTL=6.0s`（自结果完成时刻）在 G=0.8s 且 planner_delay≥~2.7s 时会过期 color 组结果；若 API 快眼 + 慢 planner 组合实测命中率偏低，可设 `LUOZI_SPECULATION_TTL_S=8`（帧变化检查仍在，安全性不依赖 TTL 单独保证）。

---

## 2. 模块设计与 API（`speculation.py`）

### 2.1 `extract_target_guess(partial_text) -> str | None`

面向中文/英文口语指令的**保守**规则抽取（纯函数、无副作用；docstring 内含示例 doctest 风格用例）：

1. NFKC 归一化；去掉答题格式尾巴（“只回答数字/只说出颜色/only answer the color”）；
2. 多动作句只取第一个目标（“点击 A，然后点击 B” → A；“完成后点击确定” → A）；去掉收尾话术（“完成后结束/完事后结束/然后结束/做完后结束/结束后/完成后/完成后点击确定/就行/that's all/and finish/when done”等），**不误伤**“完成按钮/结束按钮/返回按钮/关闭按钮/打开按钮”“点击完成/点击结束/click finish”；
3. 循环剥礼貌词/填充词（请/麻烦/帮我/嗯/那个/你好/please/could you…）与动作前缀（点击/点一下/打开/把鼠标移到/click/tap/press/open/double-click…）；对“返回按钮/关闭按钮/打开按钮”和“合并按钮”等标签做目标感知保护，避免剥成泛称；
4. 去问句尾巴（“是多少/是什么颜色/在哪里/what color is/where is…”）；保留位置（左/右/上/下/左上/右上/第二行/底部…）、外观（颜色/大小/形状）、控件名（保存按钮/图标/头像/搜索框…）；
5. 去掉无区分度的场景前缀（屏幕上/画面中/当前界面/桌面上的…），但“屏幕中央/画面上方”等方位词完整保留；
6. 校验（保守）：过短（单字、单字母；但允许 `登录/保存/确定/返回/OK/42` 等 2 字/短标签）、泛称（按钮/图标/屏幕/数字/颜色/那个按钮/左边/最大…）、不完整片段（以 的/是/在/和/最大/左边/按…结尾；`屏幕上最大`、`画面中左边的` → None）、纯问句（哪个…/where is…）、纯语气词/重复字、纯收尾话术（完成后结束/就行）→ `None`。

行为示例（均被单测覆盖）：

| 输入 | 输出 |
|---|---|
| `请点击右侧靶场窗口里的保存按钮，完成后结束。` | `右侧靶场窗口里的保存按钮` |
| `请点击右侧的保存按钮` | `右侧的保存按钮` |
| `屏幕上最大的数字是多少？只回答数字。` | `最大的数字` |
| `画面中左边的按钮是什么颜色？只回答颜色。` | `左边的按钮` |
| `画面上左边那个蓝色的按钮吧` | `左边那个蓝色的按钮` |
| `帮我将右侧的保存按钮点一下` | `右侧的保存按钮` |
| `点击返回按钮` / `点击关闭按钮` / `点击完成` | `返回按钮` / `关闭按钮` / `完成` |
| `Click the red button on the left, please.` | `red button on the left` |
| `What color is the button on the left? Only answer the color.` | `button on the left` |
| `点击一下` / `屏幕上最大的` / `画面中左边` / `嗯嗯` / `点击那个按钮` | `None` |

已知边界（保守优先）：`在输入框里输入hello`、`enable the dark mode toggle` 这类“动作+状态”混合句会保留较完整文本（不强行抽短目标）；“哪个按钮是保存”“哪个是保存按钮”等倒装问句返回 `None`；纯数字目标要求 ≥2 位；极短标签（如 `OK`、`完成`、`结束`）允许但“点击就行/完成后结束”等纯指令返回 `None`。

### 2.2 匹配闸门 `target_matches(spec_target, instruction, threshold=0.72)` / `normalize_target`

`normalize_target`：对目标/最终指令走同一套清洗（动作前缀/礼貌词/问句尾巴/通用场景前缀都去掉，小写去标点空白）。
`target_matches` 在相似度之外增加安全闸门，宁可不命中也不误用：

- 归一化后相等 → 命中；仅多出“吧/是/please”等无语义尾巴的包含关系 → 命中；
- **位置/方向冲突**：两侧都出现左/右/上/下/前/后/中且无交集 → 拒绝（“左边红色按钮” vs “右边红色按钮”；“上一步” vs “下一步”；“上传” vs “下载”）；
- **颜色冲突**：两侧颜色词都有且不一致 → 拒绝（红/蓝/绿/…）；
- **英文/混合目标**：独有词集合不相交 → 拒绝；集合相同 → 命中；集合不同时相似度门槛提到 0.90（“save button” vs “save and close button”）；
- **包含关系**只在“多出的只是语气词”或相似度 ≥ `CONTAINMENT_MIN_RATIO=0.86` 时接受（避免“保存按钮”命中“保存按钮旁边的取消按钮”/“保存按钮图标”；也不允许 “保存” 命中 “保存按钮”/“保存按钮” 命中 “保存”）；
- 其余按 `SequenceMatcher` 字符相似度 ≥ `threshold`（默认 0.72），且相似度 <0.85 时要求字符 bigram Dice ≥0.5（过滤“保存按钮/取消按钮”“确定按钮/确定并关闭按钮”这种只共享通用词的假相似）。
- 负例全部进单测（见 §3）；阈值可由 `match_threshold` / env 调整。

> 说明：任务要求“normalize+包含/相似度≥~0.72”；本实现保留了 0.72 的相似度门槛，但对“包含关系”和短目标加了更保守的额外约束，原因是误命中会直接点到错误目标（比多花一次预取代价大）。宁可 miss 回退 `base.locate`。

### 2.3 `SpeculativeGrounder`

```
SpeculativeGrounder(
    grounder, *,
    frame_provider=None, enabled=None,   # enabled=None 读 LUOZI_SPECULATION，默认 1
    clock=time.monotonic, sleep=time.sleep, start_worker=True,
    max_attempts=None,                   # env LUOZI_SPECULATION_MAX_ATTEMPTS，默认 2
    debounce_s=None,                     # 0.18
    ttl_s=None,                          # 6.0（从预取完成时刻算起）
    match_threshold=None,                # 0.72
    wait_for_inflight_s=None,            # 2.0
    target_change_threshold=None,        # 0.85（新目标与上次预取相似度低于它才再发）
    utterance_gap_s=None,                # 4.0（无在飞时按静默自动切分新句）
    frame_thresholds=None,               # 默认 vision_policy.DEFAULT_CHANGE_THRESHOLDS
    prefetch_kwargs=None,                # 预取时透传的 screen_origin/screen_size/frame_scale；默认 {}（与 engine screen_size=None 一致）
    request_id_prefix="luozi-spec", join_timeout_s=3.0, name=None, backend=None,
)
```

公开成员：

- `note_partial(text) -> bool`：**非阻塞**（仅正则 + 入队 + notify，不碰模型/网络/GUI）；返回是否接受该目标。engine 在 `transcription.delta` 用 `text+stash` 调用。
- `locate(frame, instruction, *, request_id=None, screen_origin=None, screen_size=None, frame_scale=None, **kwargs)`：
  显式声明 `screen_origin/screen_size/frame_scale` 是**必须**的——`vision_policy._call_with_frame_target` 的“关键字映射”分支只传与签名显式匹配的 extra kwargs（不会因 `**kwargs` 全传）；已用真实 `_call_grounder` + `FastVisualPointer` 验证收到并原样透传。底层不是 `locate` 而是 `ground(request)`/callable 时，自动走 `vision_policy._call_grounder` 适配；按底层签名过滤关键字（最小签名 `locate(frame, instruction)` 也兼容）。
- `warmup(*a, **kw)` → 委托底层 warmup；`close()` → 停止/join worker、清缓存、委托底层 `close()` 一次（幂等；engine 应只由包装器 close 底层，避免重复关闭）；`name`/`backend`；`reset_utterance()`（可选，engine 已在 `speech_started`/typed 路径调用）；`snapshot()`；`enabled`/`closed`/`worker_alive`；上下文管理器。
- **不实现 `.ground`**：避免抢在 `locate` 前被 `_call_grounder` 优先选中（lead 明确要求）；只提供 `locate`。模块内无任何鼠标/键盘/GUI 调用。

状态机（`threading.RLock + Condition`）：

1. `note_partial`：抽取目标；若与当前 utterance 目标相同/高度相似 → 只更新待发候选（不新增 attempt）；若待发 pending 存在且目标变化 → 替换 pending 并重置去抖（不消耗预算）；若变化足够大且预算足够 → 置 pending（`not_before = now + debounce_s`）并唤醒 worker；超过 `max_attempts` → `attempts_limited++`，返回 False。
2. 新 utterance 自动切分：`speech_started` 显式 `reset_utterance()`；`locate` 之后（`_utt_done`，0.8s 内同一句残余 delta 忽略）；原始转写不连续/不相似；静默超过 `utterance_gap_s`。切分时清空上一句缓存与待发；旧的在飞结果回来时记 `stale_results` 并丢弃，绝不用于命中。
3. worker（单个守护线程）：等 pending → 去抖（`sleep` 分片 ≤50ms，可注入假时钟/假 sleep）→ 取最新帧 `frame_provider()`（engine 传 `_capture_native_frame`，与最终 locate 的帧同源）→ 调 `base.locate(frame, guessed_target, request_id="luozi-spec-N", **prefetch_kwargs)`；异常/失败只记录不冒泡；`ok` 结果才进入缓存。
4. `locate`：命中条件 = 目标匹配 + 结果 `ok` + 同帧（`vision_policy.frame_change/is_visual_change`，无变化才算同帧；无法解码/比较 → 视为变化）+ TTL 内（`now - finished_at`）+ 坐标元数据 kwargs 一致。命中返回**结果副本**（`extra` 写入，`latency_ms` 改为本次 lookup 耗时，`request_id` 改为当前最终请求 id；底层原始 `latency_ms` 保留在 `extra["speculative_original_latency_ms"]`）；缓存可多次复用（guard locate + click 内 locate），`reuse` 计数递增；命中后不删除缓存，但新 utterance 会清空。
5. 若没有已完成命中、但有“目标匹配且仍在去抖/取帧/在飞”的预取 → 最多等 `wait_for_inflight_s`；等到即命中（`waited_ms_est` 累计）。超时/不匹配/过期/帧变/失败/坐标不一致/包装器内部异常 → 记录 miss 原因并调用 `base.locate` 安全回退（回退时用当前帧、当前 `request_id` 与原始 kwargs，不受预取影响）。
6. `enabled=False` / `LUOZI_SPECULATION=0` / `start_worker=False`：**透明代理**，不启线程，`note_partial` 不调度，`locate` 直接 `base.locate`（`passthrough_calls++`），snapshot 的 attempts/hits/misses 保持 0；`close()` 仍委托底层 close。

`extra`（命中的结果副本；`GroundingHit` / `GroundingResult` / dict 均支持，底层原有 `extra` 保留）：

```
speculative_hit: True
speculative_target: "右侧的保存按钮"        # 预取时用的目标
speculative_request_id: "luozi-spec-1"      # 预取请求 id
speculative_age_ms / speculative_lookup_ms / speculative_waited_ms
speculative_original_latency_ms: 1500.0     # 底层那次预取原始耗时
speculative_reuse: 0|1|2...                 # 同一缓存第几次被复用
speculative_attempt_no / speculative_utterance
```

`snapshot()`（JSON 可序列化；engine 已挂到 `/api/status` 的 `speculation`）：

- 核心：`enabled/active/closed/worker_alive`、`locate_calls`、`attempts`（真实调用底层预取的次数）、`attempts_ok/attempts_failed/attempts_skipped_no_frame/attempts_limited/attempts_aborted/stale_results`、`hits/misses/hit_rate`（`hit_rate = hits / (hits+misses)`，每次 `locate` 非命中即回退）、`reused_hits`、`base_calls_saved = hits`、`used_attempts`（至少被命中过一次的 attempt 数）、`wasted_attempts = attempts - used_attempts`（快照时刻近似；会话结束时才是最终值）、`waited_ms_est/waited_calls/saved_ms_est`、`miss_reasons` 分布、`partials_received/accepted/no_target`、`passthrough_calls`、`utterance{seq, attempts, inflight, cached_ok, pending_target, preparing_target, last_guess, done}`、`cache`（仅 ok 结果）、`attempts_detail`（含失败/在飞）、`params`。
- 线程安全：所有状态读写在同一把 `RLock`/`Condition` 下；**调用底层 `base.locate` 一律在锁外**（worker 与回退都不持锁），避免 gateway/回调重入死锁；`_close()` 先置 stop、清 pending、join（默认 3s）后再清记录并 `base.close()`。

---

## 3. 单测（`tests/test_speculation.py`）

运行命令（在 `luozi` 目录；venv 无 pytest，使用标准库 unittest）：

```
.\.venv\Scripts\python.exe -m unittest tests.test_speculation -v
```

结果：**Ran 45 tests in 0.74–0.77s — OK**（连续 3 次均全绿；日志 `test_run_1.log`~`test_run_3.log`，`test_run.log` 为副本）。全部离线 fake：`PIL` 纯色帧、假时钟、fake grounder；**不调用真实 API、不产生 GUI 动作、不读写真实屏幕/麦克风**。

覆盖矩阵：

| 测试类 / 用例 | 验证点 |
|---|---|
| `ExtractorTests`（8） | 典型中文命令；过短/无意义；真实 trace 不完整前缀全部 None；问句/答题格式尾巴；**收尾话术（含 lead 回归 `请点击右侧靶场窗口里的保存按钮，完成后结束。` → `右侧靶场窗口里的保存按钮`）**及“完成/结束/返回/关闭/打开”按钮标签不误伤；英文命令/问句；非字符串安全；`normalize_target` |
| `TargetMatchTests`（3） | 相同/近义目标命中；不同目标/颜色/位置/动作/包含关系拒绝；阈值可配、相等永远命中 |
| `NotePartialTests`（8） | **speech 结束前触发预取**（不完整前缀不预取、目标完整即调用、`speech_stopped` 标记仍为 False）；去抖（gated sleep：去抖未到不调用、分片推进 ≥0.18s）；同目标细化不重复 attempt；同句目标变化可第 2 次；新 utterance 重置预算；`note_partial` 在底层阻塞时 <0.1s 返回；`reset_utterance` |
| `LocateHitTests`（11） | 相同/近似指令 + 同帧命中，**底层只调用 1 次**，guard→click→近义第三连复用（reuse=0/1/2）；不同指令/帧变化/同内容不同对象/过期（含 TTL 边界）/失败（ok=False 与抛异常）/取帧失败/无 frame_provider/坐标 kwargs 不一致 → 回退；prefetch kwargs 透传与匹配 |
| `InflightWaitTests`（3） | 在飞等待命中（等待期间 `note_partial` 不阻塞；命中后仍可复用且不再调底层）；`wait=0` 超时回退 `wait_timeout`；在飞目标不匹配不等待 |
| `LimitsAndConfigTests`（8） | `max_attempts=2` 限流（第 3 个目标被 `attempts_limited` 拒绝）；`max_attempts=0`；**env 关闭透明代理/不启线程**；显式 `enabled=False`/`start_worker=False` 透明；env 配置与显式覆盖；非法 env 回退默认；`warmup`/`close`/幂等/name/backend；snapshot JSON 字段与 `hit_rate/saved_ms` |
| `IntegrationCompatibilityTests`（6） | `GroundingHit` 副本 + `extra` 合并 + 原结果不污染；`GroundingResult(slots=True)` 用 `dataclasses.replace` 复制、不修改底层对象；真实 `_call_grounder` 关键字映射 + **真实 `FastVisualPointer` guard locate + click 只触发 1 次底层**；最小签名 `locate(frame, instruction)` 过滤；只有 `ground(request)` 的 grounder 适配；包装器无 `.ground` |

额外验证（一次性冒烟，已并入上述用例）：`FastVisualPointer.click` 真实路径下 click 事件仅 1 次且 `center=(30,30)`、`executed/clicked=True`；`speculative_hit` 通过 `_parse_grounding` 保留在 `GroundingHit.extra` 且 `request_id` 被改写为最终请求 id；`hit` 结果 `latency_ms` <50ms（假时钟下 0），原始 1200/1234/432ms 保存在 `extra`。

---

## 4. 与 engine 的集成（已由 root 完成；此处为核对与建议）

已核对当前 `engine.py`（仅阅读，未修改）与约定一致：

- `_handle_event` 的 `transcription.delta`：`partial = (delta_text + stash).strip()` → `_note_speculation(partial)`（`text+stash` ✓；`speech_stopped` 不取消在飞 ✓；`completed` 与 typed 文本也喂入，利于 planner 推理期间重叠）。
- `speech_started` 与 typed 路径调用 `_reset_speculation_utterance()`（显式切新句 ✓，自动切分仍作为兜底）。
- `_ensure_speculation`：`SpeculativeGrounder(self._get_grounder(), frame_provider=self._capture_native_frame, request_id_prefix="luozi-spec")`；raw grounder 仍供 `_warm_grounder` 使用 ✓；`_get_vision_pointer` 把包装器传给 `FastVisualPointer`，异常时回退 raw ✓。
- `/api/status` 输出 `speculation` snapshot 与 `speculationError` ✓。
- `LUOZI_SPECULATION` 在 engine 侧先判 `0/false/no/off`（模块内部也判 `0/false/off/no/disabled/disable/none`）✓。

三点收尾建议（不阻塞）：

1. **`_cleanup` 调一次 `self._speculation.close()`**（当前 engine 未见调用；worker 是 daemon，进程退出不会卡，但热重载/会话结束应停线程并清理缓存）。包装器 `close()` 会委托底层 `base.close()` 一次；engine 不要再用 raw `_get_grounder().close()` 关闭同一实例，避免重复 close。
2. 若使用 API grounder + 慢 planner，观察到 `miss_reasons.expired` 偏高时设 `LUOZI_SPECULATION_TTL_S=8`（见 §1.3 模拟）；`LUOZI_SPECULATION_WAIT_S` 默认 2.0s 覆盖本地快眼 p50（1.5s），若本地 p95 超过 2s 可调到 2.5–3.0 并观察 `wait_timeout`。
3. `note_partial` 已对异常兜底返回 False；engine 可继续每 delta 调用。`completed`/typed 的后置调用会把“预取已命中后的缓存”继续用于同一最终 locate（同一 utterance，不会重复预取）；若 planner 最终 target 与转写目标差异大，则 miss 回退并计入浪费，属预期。

---

## 5. 默认开关、预期收益、API 浪费率测量

### 5.1 建议默认

- **本地 HF 快眼（默认 `local`）：建议默认开**（即 `LUOZI_SPECULATION` 未设置=1）。本地单次推理是固定 GPU 成本，预取 miss 只多一次本地调用、不改变正确性；命中可隐藏约 1.5s（engine 注释 p50≈1.51s）的定位延迟，并借 guard/click 缓存复用减少重复定位。
- **API 快眼（`LUOZI_GROUNDER_MODE=api`）：建议先灰度**：首轮用 `LUOZI_SPECULATION_MAX_ATTEMPTS=1`（甚至 `LUOZI_SPECULATION=0` 做 A/B 对照）跑真实动作任务，按 §5.2 量出“浪费调用率 + 命中率 + 延迟收益”；若浪费率 >15–20% 或命中率 <30%，则 API 模式默认关；否则再开默认（`max_attempts=2`）。原因是 API 每次预取都有 token/费用成本，而 TTS/VQA trace 无法替代真实动作任务的命中率。
- 无论哪种模式都保留 `LUOZI_SPECULATION=0` 作为一键 kill switch；无需改代码/重启配置以外的东西。
- 其它可调 env：`LUOZI_SPECULATION_MAX_ATTEMPTS`、`_DEBOUNCE_S`、`_TTL_S`、`_MATCH_THRESHOLD`、`_WAIT_S`、`_CHANGE_THRESHOLD`、`_UTTERANCE_GAP_S`（显式构造参数优先于 env）。

### 5.2 预期收益

- 命中时 `locate` 返回副本，`latency_ms` 为微秒~毫秒级 lookup；相对回退调用可省下整次底层 `base.locate`（本地≈1.5s；API 以 benchmark 实测为准）。
- 若最终 locate 到达时预取仍在飞且目标匹配，`locate` 最多等 `wait_for_inflight_s`；等待时间与底层耗时重叠，节省 = 底层耗时 − 实际等待（trace 模拟见 §1.3，TTS 场景可省满 1.5s；真人短指令预计 0.3–1.5s）。
- 复用收益：同一次最终动作中 `visual_click` 的 guard `pointer.locate` + `pointer.click` 内部 `locate`（若都发生，或 engine 后续增加 guard）只触发一次 grounder；`base_calls_saved = hits` 可量化。
- 代价：每次失败/miss 只浪费一次预取调用（受 `max_attempts` 限制，默认每句 ≤2 次）；命中后的帧变化/过期/目标不一致仍会回退，最终定位正确性由原 `base.locate` 与原有置信度/验证流程保证。

### 5.3 API 浪费率测量方法（建议 A/B）

用 `/api/status` 的 `speculation` snapshot 作数据源（engine 已暴露），在真实动作任务（例如 `benchmarks/ui_gallery.py` + 语音/文本指令）上按会话结束汇总：

- `attempts`：真实预取调用数（≈ 额外 API 调用数；每个 attempt 一次 `base.locate`）。
- `used_attempts`：至少被一次 `locate` 命中使用的预取数；`wasted_attempts = attempts − used_attempts`（在会话结束、无在飞时统计）。
- **浪费调用率 = `wasted_attempts / attempts`**；**每句预取数 = `attempts / 语音指令句数`**；**预取命中率 = `used_attempts / attempts`**（与 `hit_rate = hits / locate_calls` 区分：后者按最终 locate 次数计，guard+click 复用会让 hits 翻倍）。
- `miss_reasons` 分解浪费原因：`target_mismatch`（planner 改写/抽错目标）、`expired`（TTL）、`frame_changed`（动画/跳转）、`attempt_failed`、`wait_timeout`、`coordinate_mismatch`；`attempts_limited` 表示被预算挡掉的目标变化。
- `attempts_ok − used_attempts` ≈ 预取成功但没被用上的浪费（最值得优化）；`wasted_ms_est`/`saved_ms_est` 估延迟收益。
- API 成本浪费 = `wasted_attempts × 单次平均 token 成本`（token/费用从 API 用量日志或 benchmark agent 的实测中取；本模块不读取/打印 key 与账单）。
- A/B：同一组动作任务（≥30 句，覆盖短指令/带位置/带颜色/改口/取消），分别以 `LUOZI_SPECULATION=0` 与 `=1`（API 另加 `MAX_ATTEMPTS=1`）各跑一轮，比较：`speech_stopped→首个 locate`、`speech_stopped→click`、任务成功率、误点率、`attempts/句`、浪费率、`miss_reasons`、API tokens。决策阈值建议：命中时延迟省 ≥0.5s 且浪费率 ≤20%（本地）/≤10–15%（API）才默认开；否则保持关闭或收紧 `max_attempts/TTL`。
- 若要区分“命中但结果错误”（命中后误点），比较 A/B 的点击成功率/验证失败率；本模块的 `extra.speculative_hit` 已随 `GroundingHit` 传播，可在 engine 遥测里按 `speculative_hit` 分组统计（root 决定字段名）。

---

## 6. 风险与缓解

| 风险 | 表现/影响 | 已做的缓解 | 残余风险 / 建议 |
|---|---|---|---|
| 误预取（目标抽取不准/过早） | 多一次底层调用；API 有成本 | 保守校验（过短/泛称/不完整/问句/纯收尾 → None）；去抖 0.18s；每句最多 2 次；`attempts_limited` 可观测 | 短标签（“保存”）可能是“保存按钮”的前缀 → 会多发一次；`max_attempts` 与去抖限制；用 `wasted_attempts` 量 |
| 目标匹配假阳性 | 复用错误坐标 → 误点 | 位置/方向/颜色冲突拒绝；英文词集；包含 ≥0.86；bigram floor；短目标保守；单测覆盖“保存/取消/保存并关闭/旁边的取消/图标/上一步/下载”等 | 同义改写、分词差异可能漏或极小概率误配；可调阈值；先在 UI gallery 验证；最终置信度/点击后验证仍在 |
| 帧变化/动画/光标闪烁 | 预取帧与最终帧不同 → 安全 miss；若变化低于阈值 → 旧坐标 | `frame_change/is_visual_change`（默认阈值）；无法比较视为变化；TTL；guard/click 用同帧→命中，点击后帧变→下轮不命中 | 缓慢滚动/低对比动画可能低于阈值（与现有验证阈值同源）；frame 变化只导致浪费或与“同一帧定位”等价，不会比直接看该帧更差 |
| 过期（TTL） | 长 planner 延迟/慢 TTS 下命中率下降 | TTL 从完成时刻算 6s；帧检查优先；模拟显示 G=0.8 + planner_delay 3s 会过期 color 结果 | 可设 `LUOZI_SPECULATION_TTL_S=8`；监控 `miss_reasons.expired` |
| 底层并发/线程安全 | 目标不匹配的在飞预取与回退 `base.locate` 可能并发；HFGrounder 内部有 RLock 串行 → 超时回退可能排在预取后并重复推理；API 模式可并发两次请求 | 单 worker 串行预取；只在目标匹配时等待；锁外调用底层；`wait_for_inflight_s` 默认 2s 覆盖本地 p50；异常全兜底 | 本地若 p95 明显 >2s：调大 `WAIT_S`（减少超时后的重复推理）；API 模式并发=多一次请求（计入浪费）；`close()` 默认等 3s，底层调用极慢时 daemon 线程可能延后结束 |
| 抽错/漏抽（新句式） | 预取缺失或浪费 | 250+ 规则/负例已覆盖常见口语；trace 30/30；`extract_target_guess` 对英文/中文/问句/收尾 | 新任务话术需回归：建议把真实转写加入 `test_speculation.py` 负例；`ms` 级规则可迭代 |
| planner 改写目标 | 相似度/词集不满足 → miss + 浪费 | normalize 去动作/场景前缀/礼貌词；近义/词序/中英处理 | planner 若把“屏幕上最大的数字”改写成“数字42所在位置”会 miss；用 `miss_reasons.target_mismatch` 观察，必要时调阈值/加入 planner target 构造约束 |
| VQA/非动作轮次 | 预取 100% 浪费 | 模块只在纯视觉动作路径被 engine 接入；snapshot 可测 `wasted_attempts` | 若将来 VQA 与动作共用会话，可按 planner 模式/首轮意图决定是否 `note_partial` |
| 资源/生命周期 | worker 泄漏、重复 close、缓存占用 | daemon 线程、`close()` 幂等、清 `_records`/pending、旧结果 stale 丢弃、`start_worker=False` 透明 | engine `_cleanup` 尚未调用 `close()`（见 §4 建议）；`base.close()` 只应由包装器调一次 |
| API key/隐私 | — | 本模块不读 key、不写盘、不打印 prompt/响应；只复制结果对象（不深拷贝 raw）；未执行 GUI 动作 | 报告/日志不含 key；trace 示例仅合成数字/颜色问题 |

---

## 7. 局限与后续

- 30 条 trace 仅两种合成问题、TTS 语速慢；**4s 提前量不是真人/真实任务的预期值**。真实收益需 §5.3 的语音动作 A/B；后续可把真实任务转写（尤其带“完成后结束/点一下/把…点一下”等口语）补进 extractor 回归集。
- 未真实调用在线 API 或本地模型（任务范围与时间盒内离线验证；真实延迟由 benchmark agent / root TTS 端到端验证）。
- `extract_target_guess` 是规则启发式，不是语义模型；对倒装问句/多目标并列表述（“点击 A，然后点击 B”只取 A）按第一目标保守处理；多动作任务由 planner 分解后逐动作预取/回退即可。
- 结论：模块可作为纯视觉动作路径的默认延迟优化；**保持 `LUOZI_SPECULATION=0` 可即时回退为原始行为**；建议 root 的 TTS 端到端验证重点观察 `speculation.hit_rate / wasted_attempts / miss_reasons / waited_ms_est` 与 `speech_stopped→click` 延迟、误点率。

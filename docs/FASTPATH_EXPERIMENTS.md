# v2.2 极速路径实验：慢脑直点坐标 + 并行多 grounding

日期：2026-12-17｜基线：v2.1.1-dev｜代码：v2.2.0-dev

用户要求“按你说的做”：尝试①让慢脑直接给坐标候选、快眼只做验证/修正；②并行发多个 grounding 请求。两条路线均实现了实验代码、单测与真实 API/真机验证。**结论：均未达到可默认启用的安全或速度标准。**

> **v2.2.4 更新**：高置信 fastpath 再次被真机证明不可靠——模型 `approx_confidence=high`、approx_point=(158,109) 两次把 DeepSeek 图标点成有道的 AI 功能（verified=true 但错应用）。因此 **`LUOZI_PLANNER_FASTPATH` 默认改为0（关闭）**，默认回到快眼 grounding + 已知应用系统启动器 + 前台窗口验证。仍可显式 `=1` 实验，但已知会误点；不要作为默认。

## 1. 慢脑直接坐标候选（planner fast path）

### 1.1 协议（`pure-vision-planner-v0.2`）

`visual_click` 新增两个**可选**字段：

```json
"approx_point": {"type":"array","items":{"type":"integer","minimum":0,"maximum":1000},"minItems":2,"maxItems":2},
"approx_confidence": {"type":"string","enum":["high","medium","low"],"default":"medium"}
```

- `approx_point` = 慢脑从当前截图估计的目标中心 `[x,y]`，0..1000 归一化（x右 y下），允许粗略误差。
- `approx_confidence`：只有 `high` 默认走极速；`medium/low/省略` 仍走快眼；不确定/不可见可省略。
- 其他8个工具仍完全无坐标字段；`required=["target"]`、`additionalProperties=false` 不变；除 `approx_point` 外 `x/y/bbox/from_x` 等仍禁止。
- Prompt：`SYSTEM_PROMPT` 3605字（v2.1.1为3606，基本持平）；`TOOLS` compact JSON +335字（新增字段结构）；总压缩相对v2.0.3仍−21%。
- 测试：`PromptContractTests` 更新为“仅 visual_click 允许 approx_point/approx_confidence”；新增约束测试；`test_vision_policy`80、`test_prompt_compression`24 通过。

### 1.2 实现

`engine._run_planner_fastpath_sync`：

1. 当 `approx_confidence` ∈ 允许集合（默认仅 `high`；`LUOZI_FASTPATH_CONFIDENCES` 可调）且 approx_point 合法（0..1000）：
   - 先做重复点击检查（与上次未确认点击同位置 → 直接阻止，不调快眼）；
   - **立即**用 approx_point 调真实鼠标执行器点击（不等 grounding）；
   - 同时启动后台线程 `pointer.locate(frame,target)`，作为快眼兜底/校验。
2. 用自适应 `100/120/140ms` 轮询对比：点击点邻域（±120×90px）局部帧差 + 全局敏感差；首次变化即 `verified=true`，**无需等待快眼**。
3. 若首击未确认：
   - 等后台快眼最多 `LUOZI_FASTPATH_BG_WAIT_MS=1200ms`；
   - 快眼结果可信且与慢脑点相距 ≥25/1000 → **一次**修正点击（点击快眼中心）并再次验证；成功则 `reason=planner_point_corrected_by_grounder`；
   - 快眼指向同附近位置（<25/1000）→ 不再点击，返回 `needs_clarification`；
   - 快眼不可用/低置信 → 返回未确认+提示，并 arm 重复点击保护。
4. 无 approx_point / 置信度不满足 → 完全回退原快眼路径（v2.1.1行为）。
5. 状态诊断：`/api/status` 增 `fastpath={used,verified,unverified,corrected,corrected_verified,background_wait_ms}` 与 `lastPlannerApprox`（仅调试）。
6. 安全规则不变：点击后验证、重复点击保护、finish证据门禁、低置信度不点击（fallback路径）。

env：
| 变量 | 默认 | 说明 |
|---|---|---|
| `LUOZI_PLANNER_FASTPATH` | `1` | 1=允许高置信approx_point极速；0=完全关闭 |
| `LUOZI_FASTPATH_CONFIDENCES` | `high` | 可逗号组合；**medium实测会误点，不建议** |
| `LUOZI_FASTPATH_BG_WAIT_MS` | `1200` | 首击未确认时等后台快眼的时间 |
| `LUOZI_FASTPATH_CORRECTION_MIN_NORM` | `25` | 快眼与慢脑点差多少（/1000）才做修正点击 |

### 1.3 验证结果

**A. 离线直接坐标能力（正向概念验证）**
- 模型 `qwen3.8-omni-flash`（关思考），12个 synth 目标，prompt要求只回 `{"point":[x,y],"confidence":"high"}`。
- **12/12 命中**，中心误差 **0.4–4.4px**，API p50 1530ms。说明 Omni 离线视觉有直接定位能力（但比 grounding API 并不更快）。

**B. 实时 Qwen3.8-Omni-Flash-Realtime + 完整 system/tools + 真实 `ui_gallery`（关键）**

3次真实任务记录 `lastPlannerApprox`：
| 任务 | 真实目标中心（归一化 /1000） | 实时模型 approx_point | approx_confidence | 结果 |
|---|---|---|---|---|
| 保存按钮 | ≈(607,388) | (850,450) | medium | 未走快眼，慢脑点很偏 |
| 红色圆形 | ≈(919,147) | (950,120) | medium | 未走快眼，偏差≈41/1000（约96物理px） |
| 保存按钮二 | ≈(607,388) | (850,300) | medium | 未走快眼 |

- 三次**均为 medium，从未 high** → 默认高置信门槛下 fastpath `used=0`；实时模型自身拒绝给高置信。
- **强制允许 medium 的危险实测**（`LUOZI_FASTPATH_CONFIDENCES=high,medium`，独立测试服务 + 新靶场）：
  - 保存任务按 approx (850,300) 直接点击 → 画面确实发生可见变化（点中其他控件）→ 自适应验证标 `verified=true` → 模型 `finish` 被接受；
  - 但靶场真实状态：`click_counts={}`、`saved_snapshot=false` → **false success**。
  - 原因：实时模型 approx_point 不准确，而像素变化验证只能证明“屏幕变了”，不能证明“点对了目标”。后台快眼兜底尚未回来，无法纠正已点击的错误。
- 结论：**实时模型直接坐标目前不可靠**；medium/low 不可默认放开，high 实测未出现。默认仅保留 high 门槛（等于休眠/实验），不宣称提速。`high,medium` 仅可作为风险试验开关，**不建议**。

### 1.4 若要继续这条路线，应怎么做

- 用**校准过的专用坐标模型**或让慢脑基于更清晰的网格/放大 ROI 输出候选；先做 ≥50 任务的高置信准确率 benchmark。
- 或把慢脑点当**候选**而不是直接执行：等快眼/第二模型确认一致后才点击（但需等确认，提速有限）。
- 或“快眼验证后再点”：本质回到当前安全路径；要快需要更快的 grounder 模型/服务，而非更激进的未验证点击。

## 2. 并行多 grounding 请求（`grounding/hedge.py`）

### 2.1 实现

- `HedgedGrounder(grounders, *, hedge_n=2, ...)`：同一 frame/target 并发发给 N 个**独立** ApiGrounder（各自 Session）；第一个 `ok=True` 立即返回副本并标记 `extra.hedged/hedge_winner_index/hedge_elapsed_ms`；其余晚到丢弃；全部失败汇总；不修改原对象；线程安全；`warmup/close/snapshot`。
- engine API 模式：仅 `LUOZI_HEDGE=1`（默认0）时创建 `HedgedGrounder([ApiGrounder()×N], hedge_n=N)`；`LUOZI_HEDGE_N` 默认2；`LUOZI_HEDGE_WARMUP_ALL` 默认1。SpeculativeGrounder 仍可包在外层。
- 20个 fake 单测通过（快胜慢、失败转移、不等慢者、全失败、透明代理、close/warmup、并发安全等）。

### 2.2 真实 API 基准（28 synth目标，qwen3-vl-plus@1024）

条件：single=1个ApiGrounder；hedge2=2个独立Session并发；均 `cache=0, ROI=0, warmup_connection=0, keepalive=1`；逐目标交替顺序；hedge 等两路落定后记账token（drain不计latency）。

| 指标 | single | hedge2 | 变化 |
|---|---:|---:|---|
| hit | 28/28 | 28/28 | 0 |
| ok / 失败 | 28/0 | 28/0 | 0 |
| latency mean | 1304.0ms | 1358.7ms | **+54.7ms（慢4.2%）** |
| latency p50 | 1192.4ms | 1270.2ms | **+77.8ms（慢6.5%）** |
| latency p95 | 1903.2ms | 1857.7ms | −45.5ms（噪声级） |
| latency max | 2498.0ms | 2849.6ms | +351.6ms（更差） |
| total tokens | 22,724 | 45,448 | **2.000x** |
| 估算成本 | ¥0.0294 | ¥0.0587 | 2.000x |
| 配对更快/更慢 | — | — | 10 / 28 更快，18 / 28 更慢 |

- 胜者下标：0=15次，1=13次；败者底层耗时 mean1654ms，晚于返回 mean296ms/p95 490ms。
- 同账号/服务端排队很可能把并发串行化；本次没有稳定延迟收益，p50/mean反而变差，p95只是噪声级改善。
- 结论：**默认不启用**（`LUOZI_HEDGE=0`），仅 `LUOZI_HEDGE=1` opt-in；耗token2倍且可能限流/后台线程等待。
- 复现：`research/latency/hedge_probe.py`；完整数据 `hedge_results.json` / `hedge_report.md`。

## 3. 最终默认（v2.2.0-dev）与验证

- 默认行为 = v2.1.1 速度优先配置 + schema v0.2：
  - API `qwen3-vl-plus@1024`；keepalive/warmup/cache默认开；ROI默认关；
  - VAD `semantic_vad@300`；监听5fps+speech关键帧；
  - 推测预定位：max_attempts4、debounce0.06s、TTL8s、wait2.2s、change0.75；
  - `LUOZI_PLANNER_FASTPATH=1` 但 `LUOZI_FASTPATH_CONFIDENCES=high`（实时模型实测只给medium→不会触发）；
  - `LUOZI_HEDGE=0`。
- 真机默认（fastpath high门槛）保存任务：`lastPlannerApprox={approx_point:[850,450],approx_confidence:"medium"}` → `fastpath.used=0` → 正常快眼路径单击命中、`btn_save=1`、`saved_snapshot=true`、finish成功；未出现误点。
- 测试：全仓 `unittest discover -s tests -p "test_*.py"` **623 tests OK（skipped=2）**：新增 hedge20、fastpath engine +4、prompt/schema +2 等。
- 已知风险：
  - 如果某次实时模型给出 `high` 而 approx_point 仍错，可能误点+像素变化误判；目前没有 high 样本，无法校准；可在配置中把 `LUOZI_PLANNER_FASTPATH=0` 彻底关闭。
  - hedge 败者线程不取消，曾观察到败者晚到最长3.6s；默认关闭。
- 总体结论：**这两条更激进的路线没有带来可安全默认启用的端到端提速**。目前最快的可靠方案仍是 v2.1.1 的“语义VAD300 + 5fps关键帧 + 推测预定位 + API qwen3-vl-plus@1024 + 自适应验证”；本轮没有改变这些默认。

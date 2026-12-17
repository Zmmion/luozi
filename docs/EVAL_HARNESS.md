# 落子 v2.0 评测与数据闭环手册（EVAL_HARNESS）

> 版本：v1.0（2026-12-17） · 任务：`task-4`（遥测 / 指标 / 合成 grounding 基准 / 评分器）
> 运行环境：Windows，`D:\APP\deepseek\许愿池\luozi\.venv\Scripts\python.exe`（Python 3.12.14，Pillow 13.0.0）。
> 依赖：`telemetry.py`、`eval/**` 仅用标准库；合成基准生成器只用 Pillow。**未安装任何新包**，未使用真实截图 / 真实账号 / API key / 音频。
> 写 scope：`luozi/telemetry.py`、`luozi/eval/**`、`luozi/experiments/make_synth_benchmark.py`、`luozi/datasets/synth_grounding/**`、`luozi/tests/test_telemetry_eval.py`、`luozi/docs/EVAL_HARNESS.md`。**没有改引擎/执行器/协议/其他 agent 的文件**（因此遥测目前是「已就绪、待接入」，见 §2.8）。

---

## 0. TL;DR

本任务交付了一条**可离线运行、可复现、可量化**的 grounding 评测与数据闭环底座：

| # | 交付物 | 路径（相对 `luozi/`） | 状态 |
|---|---|---|---|
| 1 | 结构化 JSONL 遥测记录器 | `telemetry.py` | ✅ 完成 |
| 2 | traces → 指标聚合（任务成功率 / false-success / grounding / 延迟） | `eval/metrics.py` + `eval/_stats.py` | ✅ 完成 |
| 3 | 合成离线 GUI grounding 基准（6 图 / 76 目标 / 27 个无文字图标） | `experiments/make_synth_benchmark.py` → `datasets/synth_grounding/` | ✅ 完成并已落盘 |
| 4 | grounding 评分器（point-in-bbox / center hit / IoU / 延迟） | `eval/score_grounding.py` | ✅ 完成 |
| 5 | MOCK / ORACLE 预测脚本与真实运行产物 | `eval/make_mock_predictions.py`、`eval/examples/**`、`eval/results/**` | ✅ 完成（**明确标 mock/oracle，非模型成绩**） |
| 6 | 单元与集成测试（unittest，无需 pytest） | `tests/test_telemetry_eval.py` | ✅ **56 tests OK**（约 1s；实测 0.926s / 1.155s / 1.162s） |
| 7 | 中文评测报告（本文件） | `docs/EVAL_HARNESS.md` | ✅ 完成 |
| 8 | 给 gui-grounder / 策略模块的用法与约定 | 本文件 §2.8、§8；`datasets/synth_grounding/README.md` | ✅ 已同步给 gui-grounder |

**三条必须坚持的诚实性规则**

1. **MOCK / ORACLE 不是模型成绩**。`eval/examples/mock_predictions.json`、`oracle_predictions.json` 是合成基线，仅用于验证评分管线；它们的延迟也是合成的（`latency_source="mock_synthetic (NOT measured)"`）。真实模型成绩由 gui-grounder 的真实推理产出（三套全量 76 目标，见 §6.5），与 mock/oracle 严格分开；不要把 mock/oracle 的数字当模型成绩，也不要把 §6.5 的合成基准成绩当真实桌面准确率。
2. **未验证 ≠ 成功**。任务成功只认 verifier；模型自述成功但 verifier 失败/未验证记为 **false-success**，同时必须报告 verifier 覆盖率。
3. **合成基准 ≠ 真实桌面**。`synth_grounding` 用于快速回归与口径统一，分数不能代表真实 Windows 桌面/真实网页上的 grounding 准确率；真实评测另行采集（不入库）。

> **真实模型成绩（引用 gui-grounder）**：三套全量 76 目标结果见 **§6.5**（均为 `datasets/synth_grounding` 合成基准成绩、非真实桌面；延迟来自 13:12–13:23 窗口，共享负载下存在 ±1.5–2× 环境波动；6 目标消融不作榜单）。

**30 秒复现全部结果**（在 `luozi/` 下）：

```powershell
$PY = "D:\APP\deepseek\许愿池\luozi\.venv\Scripts\python.exe"
$env:PYTHONIOENCODING = "utf-8"          # 可选：让终端中文不乱码；写文件本身始终 UTF-8

& $PY experiments/make_synth_benchmark.py --out datasets/synth_grounding --seed 20261217
& $PY eval/make_mock_predictions.py
& $PY eval/score_grounding.py --predictions eval/examples/oracle_predictions.json --ground-truth datasets/synth_grounding/ground_truth.json --out eval/results/score_oracle.json
& $PY eval/score_grounding.py --predictions eval/examples/mock_predictions.json --ground-truth datasets/synth_grounding/ground_truth.json --out eval/results/score_mock.json
& $PY eval/metrics.py eval/examples/sample_traces.jsonl --out eval/results/metrics_sample.json
& $PY -m unittest discover -s tests -p "test_telemetry_eval.py" -v
```

---

## 1. 交付物清单

```
luozi/
├── telemetry.py                                  # JSONL 遥测：append、线程/async 安全、timer/装饰器、脱敏、no-op
├── eval/
│   ├── __init__.py                               # 包导出（evaluate_grounding / compute_metrics / format_*）
│   ├── _stats.py                                 # percentile / summarize / rate（纯标准库）
│   ├── metrics.py                                # traces → 任务/grounding/延迟指标（CLI + API）
│   ├── score_grounding.py                        # 预测 JSON + GT → 评分（CLI + API）
│   ├── make_mock_predictions.py                  # 生成 ORACLE / MOCK 预测（合成基线）
│   ├── examples/
│   │   ├── README.md
│   │   ├── make_sample_traces.py
│   │   ├── sample_traces.jsonl                   # 41 事件 / 6 合成任务（非真实运行记录）
│   │   ├── oracle_predictions.json               # 76 条 ORACLE 预测
│   │   └── mock_predictions.json                 # 74 条 MOCK 预测 + 2 个故意漏报
│   └── results/
│       ├── metrics_sample.json                   # → 见 §3.6
│       ├── score_oracle.json                     # → 见 §6.3
│       └── score_mock.json                       # → 见 §6.4
├── experiments/
│   └── make_synth_benchmark.py                   # 合成数据生成器（Pillow，固定 seed 逐字节可复现）
├── datasets/
│   └── synth_grounding/
│       ├── light_web_article.png                 # 1024×640 浅色新闻门户
│       ├── dark_web_console.png                  # 1024×640 深色监控台
│       ├── light_desktop_files.png               # 1024×640 浅色桌面 + 文件资源管理器
│       ├── dark_web_settings.png                 # 1024×640 深色设置中心
│       ├── light_web_login.png                   # 1024×640 浅色登录页
│       ├── dark_web_modal.png                    # 1024×640 深色定价页 + 升级确认弹窗
│       ├── ground_truth.json                     # 6 图 / 76 目标（主标签）
│       └── README.md                             # 数据说明（生成器自动写出，与 GT 同步）
├── tests/
│   └── test_telemetry_eval.py                    # 56 个测试
└── docs/
    └── EVAL_HARNESS.md                           # 本文件
```

> 其他 agent 同时新增了 `docs/ARCHITECTURE_V2.md`、`tests/test_*.py`、`experiments/vision_stream/**` 等；本任务未修改它们。

---

## 2. 遥测：`telemetry.py`

### 2.1 设计要点

| 特性 | 实现 |
|---|---|
| **缺省 no-op** | 模块级默认 recorder 初始为禁用；不 `configure` 时 `emit()` 立即返回 `False`、不建文件、不抛异常；`with telemetry.timer(...)` 也几乎零开销。 |
| **可关闭** | `TelemetryRecorder()` / `TelemetryRecorder(path, enabled=False)` / `configure(None, enabled=False)` / `reset_recorder()`；`close()` 后 `emit` 变 no-op。 |
| **可 append** | 每条事件 `open(path, "a")` 追加一行；自动创建父目录；新建 recorder 指向同一路径不会覆盖旧内容；`seq` 是**该 recorder 实例**的写入序号（从 1 开始）。 |
| **JSONL schema 固定** | 每行一个 JSON 对象；核心字段始终存在（缺失为 `null` / `{}`），另有 `seq`；`ensure_ascii=False` 保留中文。 |
| **线程安全** | 写文件、分配 `seq`、更新统计都在同一个 `threading.RLock` 内；8 线程 × 25 条并发测试通过（行数 / 序号 / task 归属全部正确）。 |
| **asyncio 安全** | 当前 task/root 存于 `contextvars.ContextVar`；`async with timer(...)` 支持；并发 asyncio task 的 task_id 隔离测试通过。 |
| **上下文计时器 / 装饰器** | `rec.timer(...)` / `telemetry.timer(...)`（`with` 或 `async with`）；`rec.timed(...)` / `telemetry.timed(...)`（同步函数 + `async def` 均可）；异常记录失败后**原样 re-raise**。 |
| **隐私默认安全** | secret 键整值替换 `[REDACTED]`；audio/base64 键整值替换 `[AUDIO_REDACTED]`；`bytes` → `<bytes:N>`；字符串抹掉 `sk-*` / `Bearer …` / `api_key=…` 等形态并截断；容器限深 5、每层 32 项、防环。**不记录 API key、音频内容、截图/二进制**。 |
| **写入失败不致命** | 默认 `raise_on_error=False`：失败返回 `False`，累加 `stats["errors"]`、记录 `stats["last_error"]`，业务继续；严格模式可 `raise_on_error=True`。 |

### 2.2 事件 schema（每行一个 JSON）

| 字段 | 类型 | 说明 |
|---|---|---|
| `schema_version` | str | `"1.0"` |
| `seq` | int | 本 recorder 实例的单调写入序号（1,2,3…，在锁内分配） |
| `ts` | str | UTC ISO-8601，毫秒精度：`2026-12-17T04:49:35.181Z`（即 timestamp） |
| `ts_ms` | int | Unix epoch 毫秒 |
| `task_id` | str \| null | 优先级：`emit(task_id=…)` > 当前 `task_scope` > recorder 的 `default_task_id` |
| `root` | str \| null | 根任务 id；嵌套 `task_scope` 默认沿用外层 root；缺省 = `task_id`（任务拆分/子任务时用于归并） |
| `kind` | str | 事件类型，默认 `"event"`；推荐值见 §2.3 |
| `stage` | str \| null | 阶段：`intake` / `plan` / `locate` / `execute` / `verify` / `finish` … |
| `action` | str \| null | 动作：`click` / `click_here` / `type_text` / `propose_plan` / `verify` … |
| `route` | str \| null | 路由：`vision` / `realtime` / `local` / `ocr` … |
| `success` | bool \| null | 该事件是否成功。**必须用布尔语义**：`metrics` 用 `is True` / `is False` 判定；字符串 `"true"`、数字 `1` 不算（`emit` 会把非 None 值 `bool()` 化，但建议调用方直接传 `True/False`）。 |
| `latency_ms` | float \| null | 毫秒；`timer` 自动测；或显式传入；负数钳到 0、非有限值置 null、四舍五入 3 位。没有延迟的事件**不参与统计、不补 0**。 |
| `error` | str \| null | 失败原因（已脱敏 + 截断）。异常计时器记录 `ExcType: message`。 |
| `extra` | object | 事件附加字段（已递归脱敏）；无则 `{}`。 |

`CORE_FIELDS` 常量按顺序列出 13 个核心字段；`seq` 为额外字段。读取帮助函数：`telemetry.read_events(path)`（跳过空行与非法行）。

### 2.3 推荐事件约定（`eval/metrics.py` 依赖）

| kind | 何时写 | 必填/推荐字段 | 被 metrics 用于 |
|---|---|---|---|
| `task_start` | 任务开始 | `task_id`, `stage="intake"` | 登记任务（其实任何带 task_id 的事件都会登记） |
| `ground`（或 `grounding`） | **每次** grounding 决策 / 重试各一条 | `success`=点是否落在 GT bbox 内；`extra={target_id, kind, center_hit, distance_px, iou?}`；`latency_ms`；`action`, `route="vision"` | grounding top-1 hit / center hit / center distance / 延迟 / 按目标类型分桶 |
| `action` | 动作执行 | `stage="execute"`, `action="click_here"` 等, `success`, `latency_ms` | 延迟分组（`by_kind` / `by_action` / `by_route`） |
| `model_call`（可选） | 模型一次调用 | `stage="plan"`, `action="propose_plan"`, `route="realtime"`, `latency_ms` | 延迟分组；慢脑/快眼延迟对比 |
| `verify`（或 `verifier` / `verification`） | **verifier 给出结论时**（必须独立于模型自述） | `success=<是否通过>`, `latency_ms`, `error`, **`extra={"verified": true, "check": "..."}`** | 任务成功唯一依据；`extra.verified=false` 的事件被忽略（计入 `ignored_verify_events`） |
| `task_end`（或 `finish`） | 模型/流程结束任务、自述结果 | `success=<模型是否自述成功>` 或 `extra={"claimed_success": true}` | 仅作为「自述成功 claim」；与 verifier 不一致时产生 false-success |

> **关键区分**：`task_end.success=true` 只是「模型说完成了」；`verify.success=true` 才是「验证通过」。两者必须分开记录，否则 false-success 无从计算。没有 verifier 时，所有 claim 成功都会被归入 false-success（未验证）。

### 2.4 API 速查

```python
import telemetry as tm

# 1) 配置（未配置 = no-op）
rec = tm.configure("traces/run-20261217.jsonl")      # 启用并 append；自动建目录
# 或从环境变量：LUOZI_TELEMETRY_PATH、LUOZI_TELEMETRY=0/1（无变量则保持 no-op）
rec = tm.configure_from_env()

# 2) 直接写事件
rec.emit("task_start", stage="intake", success=True)
rec.emit("action", stage="execute", action="click_here", route="vision",
         success=True, latency_ms=42.0, extra={"target_id": "..."})
rec.emit("verify", stage="verify", success=False, latency_ms=230.0,
         error="升级未生效：账户仍为免费方案", extra={"verified": True, "check": "plan_is_pro"})
rec.emit("task_end", stage="finish", success=True, extra={"claimed_success": True})

# 3) 任务上下文（contextvars；可嵌套；root 默认沿用外层）
with rec.task_scope("task-001", root="session-20261217"):
    with rec.timer("ground", stage="locate", action="click", route="vision") as t:
        t.extra.update({"target_id": "light_web_login__login_button",
                        "kind": "button", "center_hit": True, "distance_px": 3.1, "iou": 0.91})
        t.extra["success"] = ...  # 实际用 t.success = hit / t.mark_failure(...)
        # ... 调 grounding ...
    # 退出 with 自动写 kind="ground" 事件：latency_ms 自动测，success 默认 True
    with rec.timer("verify", stage="verify") as t:
        ok = run_verifier()
        t.success = ok
        if not ok:
            t.error = "页面仍显示登录表单"

# 4) 同步 / 异步装饰器
@rec.timed("model_call", stage="plan", action="propose_plan", route="realtime")
def plan(obs): ...

@rec.timed("ground", stage="locate", action="click", route="vision")
async def locate(frame, instruction): ...

# 5) 模块级便捷函数（作用于当前默认 recorder）
tm.emit("task_end", task_id="task-001", stage="finish", success=True)
with tm.task_scope("task-001"):
    with tm.timer("ground", stage="locate", action="click", route="vision") as t:
        ...
```

`TimerHandle`（`with rec.timer(...) as t:` 的 `t`）可写属性/方法：

| 成员 | 作用 |
|---|---|
| `t.extra` | dict；退出时与 `timer(extra=...)` 合并（`t.extra` 优先），然后统一脱敏写入 |
| `t.success` | 默认 `None`：正常退出记 `True`；设 `False` 可无异常标记失败；抛异常时强制 `False` |
| `t.error` | 自定义失败原因；异常时若已设置则优先用它，否则记 `ExcType: message` |
| `t.mark_failure("reason")` | 等价于 `t.success=False; t.error="reason"` |
| `t.latency_ms` | 退出后可读（ms，3 位小数） |
| `t.task_id` / `t.root` | 进入时解析出的 task/root |

其他：`rec.close()`、`with TelemetryRecorder(path) as rec:`、`rec.stats`（`enabled/path/written/errors/last_error/closed`）、`telemetry.current_task_id()`、`telemetry.current_root_id()`、`telemetry.new_task_id()`、`telemetry.reset_recorder()`。
环境变量：`LUOZI_TELEMETRY_PATH`（或 `LUOZI_TRACE_PATH`）指定路径；`LUOZI_TELEMETRY=0/false/off/no` 强制关闭；`1/true/on/yes` 需要路径才启用；没有路径则保持 no-op。

### 2.5 并发与上下文语义

- **线程**：子线程不会自动继承调用线程的 `task_scope`（contextvars 在线程启动时为默认值）；请在线程内部 `with rec.task_scope(...)`（推荐）或 `emit(task_id=...)` 显式传。多线程同时 `emit` 是安全的（锁内写完整行）。
- **asyncio**：`asyncio.create_task` / `gather` 会复制创建时的 context，`task_scope` 天然隔离；`async with rec.timer(...)` 在 `await` 期间不阻塞事件循环。
- **嵌套 timer**：各自独立计时、各自写事件；外层 `latency_ms` 包含内层耗时（用于端到端 span）；内层事件带自己的 `kind/stage/action`。
- **一个路径建议一个 recorder 实例**（多实例也能 append，但 `seq` 各自独立；跨进程并发写同一文件未做文件锁）。

### 2.6 脱敏规则（默认开启，不可关闭）

| 触发 | 结果 |
|---|---|
| key 命中 secret 正则：`api_key/apikey/access_token/refresh_token/auth_token/id_token/token/tokens/secret/password/passwd/pwd/authorization/cookie/credential/private_key/dashscope/bearer/x-api-key/session_id`（不区分大小写、`-`/`_` 兼容） | 整个值 → `"[REDACTED]"`，不递归 |
| key 命中 audio 正则：`audio/pcm/wav/waveform/mic_buffer/voice_data/voice_content/voice_bytes/sound/recording/opus/speech_data/base64/b64` 等 | 整个值 → `"[AUDIO_REDACTED]"`（如 `audio_b64`、`pcm_data`、`nested.audio`） |
| 任意位置的 `bytes / bytearray / memoryview` 值 | `"<bytes:N>"`（绝不写入原始内容；注意 bytes 放在 audio 键下会先命中 audio 规则） |
| 字符串：`Bearer <token>`、`sk-…`、`api_key=…` / `token: …` / `password=…` 等 KV 形态 | 替换为 `[REDACTED]` / `Bearer [REDACTED]`；`error` 字段同样处理 |
| 任意字符串 > `max_str_len`（默认 400） | 截断 + `…[truncated:Nchars]` |
| 容器深度 > `max_depth`（默认 5）、每层 > `max_items`（默认 32） | `"<dict:depth_limit:N>"` / `"<list:depth_limit:N>"` / `"<truncated:K more>"` |
| 自引用 / 循环引用 | `"<recursive>"` |
| 非 JSON 原生对象 | `repr()` 后脱敏截断（`nan`/`inf` → 字符串） |

测试 `test_11_redaction_of_secrets_and_audio` 验证：`sk-rawsecret123456`、`Bearer tok-…`、`hunter2`、`tkn-…`、`QUJDREVGR0g=`、1000 字符长串等**都不出现在** JSONL 原文中，且调用方传入的 dict 不被修改。**约束**：不要在 `extra` 里放音频/截图/原始请求体；需要统计音频时长请用 `latency_ms` 或非 audio 键（如 `capture_ms`）。

### 2.7 写入失败 / 降级行为

- `emit()` 在禁用、已关闭、path 不可写时返回 `False`；前两者是正常 no-op，后者额外累加 `stats["errors"]`。
- 默认不向 stderr 打印（避免污染引擎日志）；排障时看 `rec.stats["last_error"]` 或启用 `raise_on_error=True`。
- `seq` 只在成功写入时递增；失败的那条不占序号。

### 2.8 接入点建议（引擎/策略侧尚未由本任务接线）

本任务只写 scope 内文件；`engine.py / executor.py / vision_policy` 等**没有**被本任务修改，因此目前不会自动产生 traces。建议接入点（由 lead / policy / engine owner 执行）：

1. **任务入口**：`task_scope(task_id)` 包住一次用户任务；写 `task_start`。
2. **每次 grounding 决策**（每次尝试，含重试）：用 `rec.timer("ground", stage="locate", action=..., route="vision")`；根据 GT/判定写入 `t.success`、`t.extra = {"target_id"?, "kind"?, "center_hit"?, "distance_px"?, "iou"?}`。离线基准里这些值可由 benchmark GT 得到；真实任务里 `success` 可先记「点是否落在模型/人工确认的控件上」或先留空（metrics 只统计已评估）。
3. **动作**：`rec.emit("action", stage="execute", action="click_here"/"type_text"/..., route="vision", success=..., latency_ms=...)` 或 `rec.timer("action", ...)`。
4. **verifier**：任务完成后由独立校验（标题/页面状态/文件存在/视觉确认/用户确认）产生 `verify` 事件；**不要**用模型自述替代。若当前没有 verifier，就让它保持缺失——metrics 会如实报告 `verified_coverage < 100%` 与 false-success。
5. **任务结束**：`rec.emit("task_end", stage="finish", success=<模型是否自述完成>, extra={"claimed_success": True})`。
6. **启用**：`telemetry.configure_from_env()` 或 `configure(path)`；建议真机 trace 写到仓库外或 `traces/`（`.gitignore` 可加，但本任务 scope 外）；不要记录真实截图/音频/密钥。

最小接入示例（伪代码，供 policy owner 参考）：

```python
import telemetry as tm

def run_task(task_id, instruction):
    with tm.task_scope(task_id):
        tm.emit("task_start", stage="intake", success=True)
        try:
            for step in range(max_steps):
                with tm.timer("ground", stage="locate", action="click", route="vision") as t:
                    g = grounder.locate(screen, instruction)
                    t.extra.update({"target_id": g.get("target_id"), "kind": g.get("kind"),
                                    "center_hit": g.get("center_hit"), "distance_px": g.get("distance_px")})
                    t.success = bool(g.get("hit", g.get("success", True)))
                with tm.timer("action", stage="execute", action="click_here", route="vision") as t:
                    executor.click(g["point"])
            ok = verifier.check(instruction)          # 独立校验，失败/缺失都不要伪造 True
            tm.emit("verify", stage="verify", success=ok, extra={"verified": True, "check": "task_state"})
            tm.emit("task_end", stage="finish", success=True, extra={"claimed_success": True})
        except Exception as exc:
            tm.emit("verify", stage="verify", success=False, error=f"{type(exc).__name__}: {exc}",
                    extra={"verified": True, "check": "exception"})
            tm.emit("task_end", stage="finish", success=False)
```

> 如果暂时没有 verifier，只写 `task_start/ground/action/task_end`：`eval/metrics.py` 仍能给出 grounding 命中率与延迟，但任务成功率会因 `verified_coverage=0` 而为 `n/a`，所有自述成功会进入 false-success（未验证）——这是**预期且诚实**的行为，不应通过伪造 `verify` 来「美化」数字。

---

## 3. 指标：`eval/metrics.py`

### 3.1 口径（实现即文档）

**任务级**

| 指标 | 定义 |
|---|---|
| `verified` | 该任务存在**有效 verifier 结果**（`kind ∈ {verify, verifier, verification}`，`success` 为 bool，且 `extra.verified is not False`）。同一任务多条时取**最后一条有效结果**。 |
| `claimed_success` | 该任务**最后一次** claim 事件（`kind ∈ {task_end, finish}`）的 `success is True` 或 `extra.claimed_success is True`。 |
| `success` | `verified and verify_success is True`（**只认 verifier**；未验证不算成功）。 |
| `false_success` | `claimed_success and not success`；细分 `unverified`（无有效 verifier）与 `verified_failed`（verifier 失败）。 |
| `task_success_rate` | `success / verified`（**主指标**，仅已验证任务；必须与 `verified_coverage` 同看）。无已验证任务时为 `null`。 |
| `overall_success_rate` | `success / total`（端到端保守口径；未验证按未成功计）。 |
| `verified_coverage` | `verified / total`（verifier 覆盖率）。 |
| `claimed_success_rate` | `claimed_success / total`（模型自述成功率）。 |
| `false_success.rate_among_claimed` | `false_success / claimed_success`（自述成功里有多少是虚报/未验证）。 |
| `false_success.rate_among_tasks` | `false_success / total`（占全部任务）。 |
| `unverified_no_claim` | 既无 verifier 也无 claim 的任务数（放弃/超时/进行中）。 |

**Grounding**（每次 `kind ∈ {ground, grounding}` 的事件算一次决策；重试记多条）

| 指标 | 定义 |
|---|---|
| `total` | grounding 事件数 |
| `top1_evaluated` / `top1_hits` / `top1_hit_rate` | 命中值优先取 `extra.top1_hit`（bool），否则取事件的 `success`（bool）；只有存在 bool 值才算已评估。`top1_hit_rate = top1_hits / top1_evaluated`；`top1_unscored = total - top1_evaluated`。 |
| `center_evaluated` / `center_hits` / `center_hit_rate` | 仅统计 `extra.center_hit` 为 bool 的事件；`center_hit_rate = center_hits / center_evaluated`；缺失不硬算命中。 |
| `center_distance_px` | 对提供了 `extra.distance_px` 的 grounding 事件求 `count/mean/median/p50/p95/min/max`（px）。 |
| `by_target_kind` | 按 `extra.kind`（目标类型：button / icon_only / …）分桶的 `total/top1_*/center_*`。 |

**延迟**（所有带有限数值 `latency_ms` 的事件；不补 0）

- `latency_ms.overall`：`count / mean_ms / median_ms / p50_ms / p95_ms / min_ms / max_ms`。
- `by_kind`、`by_stage`、`by_action`、`by_route`：同样的统计字段（空分组不出现）。
- **分位数算法**：线性插值，`rank = (n-1) * q/100`，`sample[floor] + (sample[ceil]-sample[floor]) * frac`（与 `numpy.percentile` 默认一致）；`p50 == median`；n=1 返回自身；n=0 返回 null。例：`[100,200,300,400,500]` 的 p95 = `400 + 0.8*100 = 480`。
- `summary.latency_*` 为 overall 的扁平别名；`tasks.per_task[].latency_ms_sum` 为该任务所有带延迟事件之和（无则 null）。

**边界**

- 无 `task_id` 的事件不进入任务指标（计入 `events_without_task_id`），但仍参与 grounding / 延迟统计。
- 非法 JSON、非对象行被跳过并计入 `sources.invalid_lines`；空行忽略；`--print-json` / `--out` 写确定性 JSON（无时间戳）。
- `tasks.per_task` 可按 `--no-per-task` 省略（大 traces 减小体积）。

### 3.2 API

```python
from eval import metrics
from eval.metrics import load_events, compute_metrics, format_summary

events = load_events("traces/run.jsonl")                 # 文件/目录/多路径；跳过非法行
result = compute_metrics(events)                          # 或 compute_metrics(events, source_info=...)
print(format_summary(result))
result["summary"]["task_success_rate"]                    # 0.5 ...
result["tasks"]["false_success"]["count"]                 # 3 ...
result["grounding"]["top1_hit_rate"]                      # ...
result["latency_ms"]["by_kind"]["ground"]["p95_ms"]       # ...
```

- 自定义事件 kind：`compute_metrics(events, claim_kinds=[...], verify_kinds=[...], ground_kinds=[...])`；CLI 对应 `--claim-kind/--verify-kind/--ground-kind`（可重复）。
- 返回 JSON 顶层：`schema_version, generated_by, sources, summary, tasks, grounding, latency_ms, event_counts`；`tasks` 含 `per_task[]`（`task_id, status, success, claimed_success, verified, verify_success, false_success, claim_events, verify_events, events, ground_events, ground_top1_hits, ground_center_evaluated, ground_center_hits, latency_ms_sum`）。
- `status` 枚举：`success` / `failure`（验证失败且未自述成功）/ `false_success_verified_failed` / `false_success_unverified` / `unverified_no_claim`。
- 加载器：`load_events_with_info(sources)` → `(events, {files, lines, invalid_lines, blank_lines})`；`skip_invalid=False` 时非法行抛 `ValueError`。

### 3.3 样例 traces 说明（`eval/examples/sample_traces.jsonl`）

**合成 fixture，不是真实运行记录**；由 `eval/examples/make_sample_traces.py` 生成（固定假时间戳，41 条事件 = 40 条带 task_id + 1 条无 task_id 的 `session_start`；6 个任务）。

| task_id | 合成场景 | 自述成功 | verifier | 判定 status |
|---|---|---|---|---|
| `t-001` | 桌面打开「项目资料」并「新建文件夹」；2 次 grounding 均命中 | 是 | 通过 | `success` |
| `t-002` | 登录：密码输错；grounding 3 次（1 次 center 偏 21.5px）；verifier 失败 | 是 | 失败 | `false_success_verified_failed` |
| `t-003` | 设置页关闭自动更新；grounding 命中；无 verifier | 是 | 无 | `false_success_unverified` |
| `t-004` | 搜索设置：第一次点偏、重试命中；任务超时放弃，无 claim 无 verify | 否 | 无 | `unverified_no_claim` |
| `t-005` | 网页搜索文章并订阅周刊：订阅第一次点偏、重试命中（center 偏 23.4px）；verifier 通过 | 是 | 通过 | `success` |
| `t-006` | 升级弹窗点成「暂不升级」（grounding 本身命中，但目标语义错误）；verifier 失败 | 是 | 失败 | `false_success_verified_failed` |

> `t-006` 说明：grounding hit ≠ 任务成功；grounding 只衡量「点是否落在指定目标框内」，任务是否完成必须由 verifier/任务语义判定。

### 3.4 运行结果（真实输出，来自 `eval/results/metrics_sample.json` 对应运行）

命令：

```powershell
& $PY eval/metrics.py eval/examples/sample_traces.jsonl --out eval/results/metrics_sample.json
```

输出：

```text
== 落子遥测指标（eval/metrics.py） ==
事件: 41 条 | 任务: 6 | 无 task_id 事件: 1 | 无效行: 0
任务成功率(仅已验证任务): 2/4 = 50.00%   |   端到端成功率(全部任务): 2/6 = 33.33%   |   verifier 覆盖率: 4/6 = 66.67%
自述成功: 5/6 = 83.33%   |   false-success: 3 条（未验证 1 + 验证失败 2）；占自述成功 60.00%，占全部任务 50.00%
Grounding: n=13 | top-1 hit 11/13 = 84.62% | center hit 9/13 = 69.23% | center dist mean 14.1px / p50 6.0px / p95 44.8px
延迟(ms): n=29 | mean 129.9 | median 142.5 | p50 142.5 | p95 236.0 | min 35.0 | max 260.0
  按 kind: action: n=12 mean=44.7 p95=53.4 | ground: n=13 mean=181.0 p95=242.0 | verify: n=4 mean=220.0 p95=238.5
  grounding 按目标类型: button: top1 4/5 (80.00%), center 3/5 (60.00%) | icon_label: top1 1/1 (100.00%), center 1/1 (100.00%) | icon_only: top1 2/3 (66.67%), center 2/3 (66.67%) | input: top1 3/3 (100.00%), center 2/3 (66.67%) | toggle: top1 1/1 (100.00%), center 1/1 (100.00%)

[metrics] 完整 JSON 已写入: ...\luozi\eval\results\metrics_sample.json
```

要点：`task_success_rate=50.00%` 是「已验证任务」口径（2/4）；`overall_success_rate=33.33%` 是全部任务口径（2/6，未验证不算成功）。自述成功 5/6=83.33%，但其中 3 条是 false-success（占自述成功 60%、占全部任务 50%），覆盖率只有 66.67%——**只看 claimed_success 会严重高估**。延迟样例：ground 均值 181.0ms / p95 242.0ms（合成值，仅演示口径）；全部事件 mean 129.948ms、median 142.5ms、p95 236.0ms（n=29）。grounding：top-1 11/13=84.62%，center hit 9/13=69.23%（center hit 比 point-in-bbox 更严格）。

### 3.5 注意事项

- 重试时 `ground` 事件会多条，grounding 指标按**决策次数**加权，不是按最终结果；若要看「最终命中率」，请结合 `tasks.per_task[].ground_top1_hits/ground_events` 或另做每任务聚合（当前未内置）。
- `by_action` / `by_stage` / `by_route` 只统计有该字段的事件。
- 若任务不含 `task_end` 但含 verifier 成功，仍算成功；若模型 `task_end` 写 `success=False` 但 verifier 通过，`success=True`（verifier 权威）且 `claimed_success=False`。
- 指标不含「重试恢复率」「单位任务成本」「首 token 延迟」等；扩展方向见 §10。

---

## 4. 合成离线 GUI grounding 基准

### 4.1 场景与统计（`datasets/synth_grounding/`）

6 张 1024×640 PNG，浅色 3 / 深色 3，覆盖网页、桌面、设置、登录、弹窗；中文为主（71 条中文指令 + 5 条英文指令），图标全部用 Pillow 几何图元绘制（28 种图标）。**100% 合成，无真实截图**。固定种子 `20261217`；随机性用于位置/尺寸微调、导航项顺序、搜索框/图标位置等（同一 seed 逐字节确定，换 seed 会改变）。

| 图片 | 主题 | 风格 | 目标数 | 其中 icon_only | 内容 |
|---|---|---|---|---|---|
| `light_web_article.png` | light | web_article | 17 | 6 | 浅色新闻门户：顶部导航（3 链接）/搜索输入+搜索图标/铃铛/用户头像、正文内嵌链接、收藏/分享（icon+label）、点赞/评论/更多（icon-only）、热门推荐 3 链接、订阅周刊按钮 |
| `dark_web_console.png` | dark | web_console_dashboard | 14 | 6 | 深色监控台：左侧 4 个图标导航、搜索输入、刷新/铃铛图标、概览/告警标签页、最近 24 小时筛选按钮、导出报表按钮、3 条告警「查看」链接 |
| `light_desktop_files.png` | light | desktop_window | 17 | 8 | 浅色桌面：3 个桌面图标+标签、文件资源管理器窗口（标题栏搜索/关闭、工具栏返回/刷新/新建文件夹按钮、侧栏 3 链接、2 个文件行、任务栏 4 图标） |
| `dark_web_settings.png` | dark | web_settings | 14 | 2 | 深色设置页：返回/搜索图标、5 个设置导航链接、显示名称输入框、界面语言下拉框、2 个开关（开/关）、退出登录/保存更改按钮、查看更新日志链接 |
| `light_web_login.png` | light | web_login | 10 | 4 | 浅色登录页：账号/密码输入框、密码可见性眼睛图标、记住我复选框、忘记密码/立即注册链接、登录按钮、3 个第三方登录图标 |
| `dark_web_modal.png` | dark | web_modal | 4 | 1 | 深色云盘定价页 + 升级确认弹窗；**背景被遮罩压暗且不标注**，仅标注弹窗内：关闭 ×、查看套餐详情链接、暂不升级按钮、确认升级按钮 |

**总计：76 目标 / 6 图 / 27 个 `icon_only` 无文字图标 / 29 个 `has_text=false` 目标**（27 个 `icon_only` + 2 个开关）。类型分布：

| kind | 数量 | 说明 |
|---|---|---|
| `icon_only` | 27 | 无文字图标按钮：`text=null, has_text=false, icon=…`（覆盖 search/bell/user/heart/message/dots/home/bar_chart/gear/refresh/arrow_left/close/plus/eye/check/globe/mail/trash/image/download/folder/file/sheet…） |
| `text_link` | 22 | 纯文字/带小图标的导航、侧栏、正文、告警列表、「查看」链接 |
| `button` | 9 | 文字按钮或 图标+文字按钮（订阅周刊、筛选、导出报表、新建文件夹、保存/退出、登录、暂不升级、确认升级） |
| `icon_label` | 7 | 图标+文字标签：收藏/分享、桌面 3 图标、文件行 2 个 |
| `input` | 5 | 搜索框、显示名称、手机号/邮箱、密码（占位符/当前值算 `has_text=true`） |
| `tab` | 2 | 概览/告警 |
| `toggle` | 2 | 自动检查更新（开）/ 发送使用统计（关），`has_text=false` |
| `checkbox` | 1 | 记住我（含文字，`has_text=true`） |
| `dropdown` | 1 | 界面语言（简体中文） |
| **合计** | **76** | `icon_only` 27 ≥ 8 要求；`has_text=true` 47 / `has_text=false` 29；容器 19 种；28 个不同图标名 |

各图 bbox 两两**不重叠**（生成时校验 + 测试校验）；每张图至少 4 个目标；前五张 10–17 个目标，弹窗图只标前景 4 个控件。

### 4.2 坐标与标签 schema

- 画布 1024×640；像素坐标；原点左上；x 向右、y 向下。
- `bbox = [x, y, w, h]`（整数，控件命中区左上 + 宽高）；`bbox_xyxy = [x0, y0, x1, y1]`；`center = [cx, cy]`（bbox 几何中心，2 位小数）。
- 目标是**可交互控件/文字链接/图标按钮的矩形命中区**，不是文字墨迹紧包围盒；带文字目标包含其文字；`icon_only` 是整个图标按钮区域。
- `ground_truth.json` 顶层字段：`schema_version("1.0"), name("luozi_synth_grounding"), description, seed(20261217), image_size([1024,640]), bbox_format("xywh"), coordinate_space, center_hit_radius_px_suggested(16), dataset_role("synthetic_offline_benchmark"), contains_real_screenshots(false), contains_pii(false), deterministic(true), generator, generator_version("1.0.0"), stats, images[], targets[]`。
- `images[]`：`id, file, title, style, theme, description, width, height, sha256, target_count`（sha256 为 PNG 字节哈希，测试校验）。
- `targets[]` 单目标字段：

| 字段 | 说明 |
|---|---|
| `id` | 全局唯一，`{image_id}__{key}`，如 `light_web_login__login_button` |
| `image_id` / `image` | 所属图 id / PNG 文件名 |
| `instruction` | 自然语言指令（每条唯一；中/英，`language` 标注 zh/en） |
| `target` | 可见文字或图标语义标签（如 `搜索按钮（放大镜图标）`） |
| `kind` | 见上表 9 类 |
| `bbox` / `bbox_xyxy` / `center` | 坐标（见上） |
| `has_text` | 目标表面是否含文字（bool）；`icon_only` / `toggle` 为 false |
| `text` | 可见文字/占位符/当前值；无文字目标为 `null` |
| `icon` | 图标名；纯文字控件为 `null` |
| `container` | 所在区域：`top_nav / article_body / article_actions / sidebar / top_bar / tabs / alert_panel / alert_list / desktop / taskbar / window_titlebar / window_toolbar / window_sidebar / file_list / settings_nav / settings_form / settings_actions / login_form / modal` |
| `aliases` | 同义/英文别名列表（`["搜索","搜索按钮","search","magnifier"]` 等），可用于文本匹配类基线 |
| `language` | instruction 语言（`zh` 70+ / `en` 5；注意 UI 本身以中文为主、夹英文品牌/指标名） |

示例目标（`ground_truth.json` 实际内容）：

```json
{
  "id": "light_web_article__search_button",
  "image_id": "light_web_article",
  "image": "light_web_article.png",
  "instruction": "点击顶部搜索框右侧的放大镜图标，提交搜索",
  "target": "搜索按钮（放大镜图标）",
  "kind": "icon_only",
  "bbox": [847, 18, 38, 38],
  "bbox_xyxy": [847, 18, 885, 56],
  "center": [866.0, 37.0],
  "has_text": false,
  "text": null,
  "icon": "search",
  "container": "top_nav",
  "aliases": ["搜索", "搜索按钮", "search", "magnifier"],
  "language": "zh"
}
```

### 4.3 生成、复现与校验

```powershell
& $PY experiments/make_synth_benchmark.py --out datasets/synth_grounding --seed 20261217
# 输出：
#   images 6 (dark 3, light 3) / targets 76 (icon_only 27, has_text=false 29)
#   kinds {"button":9,"checkbox":1,"dropdown":1,"icon_label":7,"icon_only":27,"input":5,"tab":2,"text_link":22,"toggle":2}
```

- **坐标同源**：每个目标在 `add_target()` 登记时使用的 `(x, y, w, h)` 与绘制矩形完全一致；构建时校验：id/instruction 唯一、bbox 在画布内且 ≥24px、`bbox_xyxy` 与 `center` 自洽、`icon_only` 契约、每图 `target_count`、目标两两不重叠、≥4 图/≥30 目标/≥8 icon_only/浅深双主题、必含 button/text_link/icon_label/input/icon_only。任何违反会 `ValueError`，不会写出半成品。
- **确定性**：JSON 不写生成时间；固定 seed 下 PNG 字节哈希、`ground_truth.json`、`README.md` 逐字节可复现。测试 `test_generator_is_deterministic_and_dataset_in_sync` 重新生成到临时目录并比对全部 6 张 PNG 的 sha256 与两个文本文件字节一致。
- **图-文对应性证据**：测试对每个目标裁出 bbox 区域计算 RGB 平均标准差，最低 13.21（`light_web_login__password_input`），远高于阈值 8.0；说明每个 bbox 内确有绘制内容，不是空框/错位框。6 张图已人工逐张目检（图标、文字、按钮、弹窗均清晰，无目标遮挡）。
- 字体：Windows 自带微软雅黑（`msyh.ttc` / `msyhbd.ttc`）；非 Windows 回退 Noto CJK / 文泉驿 / PingFang，找不到中文字体会明确报错。不同字体/ Pillow 版本下 PNG 哈希可能变化，但 bbox 由布局决定，不依赖字体度量。
- 生成依赖：仅 Pillow；不联网。

### 4.4 基准用途与限制

- **用途**：① 快速、可复现的离线 grounding 回归（center hit / point-in-bbox / center distance / IoU / 延迟）；② 给 gui-grounder、policy 的统一标签与评分口径；③ 失败样本定位（按 kind、has_text、container、image 分桶）。
- **限制**：合成界面规整、字体/对比度高、控件不重叠不遮挡；没有滚动、动态动画、多窗口遮挡、真实系统 UI 的噪声与缩放；每目标一条独立指令（不是多步任务）；`dark_web_modal` 只有 4 个前景目标；无文字图标只覆盖 28 种常见符号；不包含语音。**不要**把它当成真实桌面的准确率；真实评测需另建真实截图集（不入库/不侵犯隐私）。
- 目标数偏少（76），单目标 1–2 个百分点波动大；报告应同时给出 n 与逐 kind 分桶。

---

## 5. Grounding 评分器：`eval/score_grounding.py`

### 5.1 预测 JSON schema（v1.0，三种写法等价）

**写法 1（推荐）**：顶层 dict + `predictions` 记录列表。

```json
{
  "schema_version": "1.0",
  "model": "qwen3.8-omni-flash-realtime",
  "kind": "model",
  "latency_source": "measured",
  "bbox_format": "xywh",
  "predictions": [
    {"target_id": "light_web_login__login_button",
     "point": [513.0, 378.0],
     "bbox": [332, 354, 362, 48],
     "latency_ms": 186.4,
     "confidence": 0.93},
    {"target_id": "light_web_login__password_eye",
     "point": [674.0, 269.0],
     "latency_ms": 173.2}
  ]
}
```

- `target_id`（必需）：与 `ground_truth.json` 的 `targets[].id` 对应。
- `point`（`[x,y]` 像素，或 `{"x":…,"y":…}`）：预测点击点。
- `bbox`（可选）：预测框，默认 `xywh`；可顶层/单条设置 `"bbox_format":"xyxy"`，或 CLI `--pred-bbox-format xyxy`；也接受 `bbox_xyxy` 字段（始终 xyxy）。
- 只有 `bbox` 无 `point`：用预测框中心作为 point（输出 `point_derived=true`）。
- 只有 `point` 无 `bbox`：不算 IoU（`iou=null`，不计入 IoU 分母）。
- `latency_ms`（可选，ms）：缺失不计延迟；候选列表时取 top-1 候选的 `latency_ms`，否则回退记录级。
- 元数据（可选但**强烈建议真实模型填写**）：`model`、`kind`（`model` / `mock` / `oracle` / `human`…）、`latency_source`（`measured` / `mock_synthetic` / `not_measured`）、`note`、`seed`、`schema_version`、`bbox_format`。`kind`/`model` 含 mock/oracle/synthetic/baseline 时，评分器与摘要会打印**诚实性提示**。
- 一个 `target_id` 只取第一条记录；重复记录计入 `duplicate_records` 并忽略；未知 `target_id` 忽略并计入 `unknown_count`；缺少预测的 GT 目标视为 miss（`missing`）。

**写法 2（候选列表 top-k）**：记录里放 `predictions` 数组（或 `candidates`），按排序给出多个候选；top-1 用于所有主指标；另算 `any_candidate_hit`（任意候选点落在 GT bbox 内）。

```json
{"target_id": "dark_web_console__rail_settings",
 "predictions": [
   {"point": [39, 294], "bbox": [17, 272, 44, 44], "latency_ms": 180.0, "score": 0.91},
   {"point": [45, 300], "latency_ms": 195.0, "score": 0.21},
   {"point": [700, 320], "latency_ms": 198.0, "score": 0.03}
 ]}
```

**写法 3（映射写法）**：`{"target_id": [x, y]}`、`{"target_id": {"point": [...], "bbox": [...]}}`、`{"target_id": [{"point": ...}, ...]}`；也接受裸记录列表（每条含 `target_id`）。

> 详细 docstring 在 `eval/score_grounding.py` 顶部；`normalize_prediction_records()` 可单独复用以检查/转换预测文件。

### 5.2 评分规则

| 项 | 规则 |
|---|---|
| **top-1 hit**（`hit` / `top1_hit_rate`） | 预测点是否在 GT bbox 内：`x0 <= px <= x1 and y0 <= py <= y1`（闭区间，含边界）。分母 = **全部 GT 目标数**（缺失按 miss）。 |
| **center hit**（`center_hit` / `center_hit_rate`） | 预测点到 GT `center` 的欧氏距离 `<= center_hit_radius_px`（默认 **16.0 px**，闭区间）。分母 = 全部 GT 目标数（缺失按 miss）。 |
| **center distance** | 逐目标 `hypot(px-cx, py-cy)`（px）；汇总只统计有预测点的目标（`count = predicted`）。 |
| **IoU** | 预测 bbox 与 GT bbox 的 IoU（0..1）；`iou_hit = IoU >= iou_threshold`（默认 **0.5**）。`iou.evaluated` = 提供有效预测 bbox 的目标数；`iou.iou_hit_rate` 分母 = evaluated；`iou_hit_rate_all_targets` 分母 = 全部 GT 目标数。 |
| **延迟** | 对所有提供了 `latency_ms` 的**已匹配预测**求 `count/mean/median/p50/p95/min/max`（缺失/非法不补 0）。 |
| **候选 any-hit** | 仅统计用候选列表写法的记录：`candidates.evaluated`、`any_hit`、`any_hit_rate = any_hit / evaluated`；k 为各记录候选数（不固定），不是标准 Recall@k。 |
| **分桶** | `by_kind`（目标 kind）、`by_image`、`by_text_group`（`with_text` / `no_text`）、`by_container`；每桶含 `targets/predicted/top1_hits/top1_hit_rate/center_hits/center_hit_rate/mean_center_distance_px/mean_iou`。 |

### 5.3 输出 JSON 结构

顶层：`schema_version, generated_by, ground_truth{path,name,seed,images,targets,bbox_format}, predictions{path,model,kind,latency_source,seed,note,name,records,matched,unknown_target_ids,unknown_count,duplicate_records,invalid_point_records}, config{center_hit_radius_px,iou_threshold,pred_bbox_format}, summary{...}, per_target[]`。

`summary` 关键字段：`targets, predicted, missing, top1_hits, top1_hit_rate, center_hits, center_hit_rate, center_distance_px{count,mean_px,median_px,p50_px,p95_px,min_px,max_px}, iou{evaluated,coverage,mean,median,p50,p95,min,max,iou_hit_count,iou_hit_rate,iou_hit_rate_all_targets}, latency_ms{...}, candidates{evaluated,any_hit,any_hit_rate}, by_kind, by_image, by_text_group, by_container`。

`per_target[]` 字段：`target_id, image, instruction, kind, has_text, container, gt_bbox_xyxy, gt_center, predicted, predicted_by(direct|top1_candidates|none), point, point_derived, pred_bbox_xyxy, hit, center_distance_px, center_hit, iou, iou_hit, candidate_count, any_candidate_hit, latency_ms`。

### 5.4 CLI / API

```powershell
# 真实模型预测（示例占位名；实际由 gui-grounder 产出）
& $PY eval/score_grounding.py --predictions eval/examples/mock_predictions.json `
    --ground-truth datasets/synth_grounding/ground_truth.json `
    --out eval/results/score_mock.json [--center-radius 16] [--iou-threshold 0.5] `
    [--pred-bbox-format xywh|xyxy] [--show-targets] [--print-json] [--no-per-target]

# ORACLE 对照
& $PY eval/score_grounding.py --predictions eval/examples/oracle_predictions.json `
    --ground-truth datasets/synth_grounding/ground_truth.json --out eval/results/score_oracle.json
```

```python
from eval.score_grounding import score_grounding, format_score_summary
res = score_grounding("datasets/synth_grounding/ground_truth.json", "preds/real_model.json",
                      center_radius=16.0, iou_threshold=0.5)
print(format_score_summary(res, show_targets=False))
res["summary"]["top1_hit_rate"]; res["summary"]["center_hit_rate"]; res["per_target"]
```

退出码：0 成功；2 输入/参数错误（文件不存在、非法 bbox、非法 point、重复 GT id、空 targets、非法阈值等）。`--print-json` 只打印 JSON；`--show-targets` 在摘要后追加逐目标表（✓/✗、dist、IoU、latency）；`--quiet` 只写 `--out`。

---

## 6. MOCK / ORACLE 基线、真实模型成绩与运行结果

### 6.1 诚实性声明（再次强调）

`eval/examples/oracle_predictions.json` 与 `mock_predictions.json` 由 `eval/make_mock_predictions.py` 从 **GT 本身**合成，**不是模型预测**：

- **ORACLE**：预测点 = GT center、预测 bbox = GT bbox，不带延迟（`latency_source="not_measured"`）。只用于验证评分器全对时是否 100%、坐标约定是否一致。理论最高分，无参考价值。
- **MOCK**：对 GT 做固定 seed 的几何抖动（中心附近 / bbox 内偏离中心 / 擦边未命中 / 随机远点 / 故意漏报 2 个目标），并附**合成** `latency_ms`（lognormal，`latency_source="mock_synthetic (NOT measured)"`，seed=7）。仅用于验证评分器在「部分命中、部分偏移、有缺失、有 bbox、有 top-k、有延迟」时能给出真实非零、非满分的数值。
- 两个文件的 `model` 字段都含 `NOT a model`，`kind` 分别为 `oracle` / `mock`；评分 CLI/摘要遇到它们会打印 `[注意] 本结果来自 MOCK/ORACLE 合成预测基线（非真实模型输出）…不可当作任何模型的真实 grounding 成绩。` 测试也锁定了这一点。
- **真实模型成绩已由 gui-grounder 产出**（`kind="model"`, `model="hf:qwen3vl:Qwen3-VL-2B-Instruct"`, `latency_source="measured"`），全部用本评分器正式评分；三套全量 76 目标结果、口径与延迟波动见 **§6.5**。它们与上面的 mock/oracle 不是一回事：mock/oracle 只是管线自检，真实模型成绩只在 §6.5 引用。

### 6.2 MOCK 组成（seed=7，确定性）

- 74 条预测（76 个目标中故意省略 2 个：`dark_web_console__rail_settings`、`light_desktop_files__toolbar_refresh`）→ `missing=2`。
- 模式计数：`center=32`、`inside=25`、`near_miss=16`、`miss=1`（按 seed 随机分配；`mock_mode_counts` 写在文件里，仅供诊断，不参与评分）。
- 22 条使用候选列表写法（top-1 + 2 个干扰候选），其余 52 条直接 `point+bbox`；延迟为合成 lognormal（约 80–900ms）。
- 每条带 `mock_mode` 字段；顶层 `mock_mode_counts / mock_weights / multi_candidate_records / omitted_target_ids / note`。

```powershell
& $PY eval/make_mock_predictions.py
# [mock_predictions] 注意：这是合成 MOCK/ORACLE 基线，不是模型预测，不能当作模型成绩。
#   oracle -> eval\examples\oracle_predictions.json  (76 records, exact GT centers; no latency)
#   mock   -> eval\examples\mock_predictions.json  (74 records, 2 omitted; modes={"center": 32, "inside": 25, "near_miss": 16, "miss": 1}; multi_candidate=22)
```

### 6.3 ORACLE 运行结果（真实输出，`eval/results/score_oracle.json`）

```text
[注意] 本结果来自 MOCK/ORACLE 合成预测基线（非真实模型输出），仅用于验证评分管线；不可当作任何模型的真实 grounding 成绩。
== Grounding 评分结果（eval/score_grounding.py） ==
GT: 76 目标 / 6 图（name=luozi_synth_grounding, seed=20261217）
预测: kind=oracle | model=ORACLE — ground-truth centers/bboxes (synthetic upper-bound baseline, NOT a model) | latency_source=not_measured | 记录 76 条
top-1 hit (point-in-bbox): 76/76 = 100.00%   |   center hit (<= 16.0px): 76/76 = 100.00%
center distance(px): n=76 | mean 0.00 | median 0.00 | p50 0.00 | p95 0.00 | max 0.00
IoU: evaluated 76/76 (coverage 100.00%) | mean 1.000 | median 1.000 | p50 1.000 | p95 1.000 | IoU>=0.50: 76/76 = 100.00%
延迟(ms): n=0 | mean n/a | median n/a | p50 n/a | p95 n/a | min n/a | max n/a
覆盖: predicted 76/76 | missing 0 | unknown 0 | duplicate 0 | invalid_point 0
按目标类型:  # 9 类全部 100%（button n=9 / checkbox n=1 / dropdown n=1 / icon_label n=7 / icon_only n=27 / input n=5 / tab n=2 / text_link n=22 / toggle n=2）
```

结论：ORACLE 在 76 个目标上 top-1 hit 100%、center hit 100%、center distance 0、IoU 1.0、IoU≥0.5 100%、无缺失、延迟 n=0（未提供）——证明「全对 = 满分」且 GT 坐标/中心与评分器约定自洽。

### 6.4 MOCK 运行结果（真实输出，`eval/results/score_mock.json`）

```text
[注意] 本结果来自 MOCK/ORACLE 合成预测基线（非真实模型输出），仅用于验证评分管线；不可当作任何模型的真实 grounding 成绩。
== Grounding 评分结果（eval/score_grounding.py） ==
GT: 76 目标 / 6 图（name=luozi_synth_grounding, seed=20261217）
预测: kind=mock | model=MOCK — deterministic geometric jitter baseline (synthetic, NOT an AI model) | latency_source=mock_synthetic (NOT measured; lognormal synthetic latency for pipeline demo only) | 记录 74 条
top-1 hit (point-in-bbox): 57/76 = 75.00%   |   center hit (<= 16.0px): 34/76 = 44.74%
center distance(px): n=74 | mean 32.07 | median 20.57 | p50 20.57 | p95 115.02 | max 406.75
IoU: evaluated 74/76 (coverage 97.37%) | mean 0.518 | median 0.500 | p50 0.500 | p95 0.863 | IoU>=0.50: 37/74 = 50.00%
延迟(ms): n=74 | mean 243.1 | median 236.6 | p50 236.6 | p95 387.1 | min 109.9 | max 555.8
覆盖: predicted 74/76 | missing 2 | unknown 0 | duplicate 0 | invalid_point 0
候选列表(any-candidate hit): 19/22 = 86.36%（k 为各记录候选数，不固定）
按目标类型:
  button      n=9   top1 7/9 (77.78%)  center 4/9 (44.44%)  mean_dist 36.13px  mean_iou 0.608
  checkbox    n=1   top1 1/1 (100.00%)  center 0/1 (0.00%)  mean_dist 36.55px  mean_iou 0.359
  dropdown    n=1   top1 1/1 (100.00%)  center 0/1 (0.00%)  mean_dist 146.27px  mean_iou 0.748
  icon_label  n=7   top1 5/7 (71.43%)  center 4/7 (57.14%)  mean_dist 82.53px  mean_iou 0.715
  icon_only   n=27  top1 18/27 (66.67%)  center 11/27 (40.74%)  mean_dist 17.27px  mean_iou 0.382
  input       n=5   top1 3/5 (60.00%)  center 2/5 (40.00%)  mean_dist 57.71px  mean_iou 0.599
  tab         n=2   top1 2/2 (100.00%)  center 0/2 (0.00%)  mean_dist 25.22px  mean_iou 0.443
  text_link   n=22  top1 19/22 (86.36%)  center 13/22 (59.09%)  mean_dist 20.84px  mean_iou 0.578
  toggle      n=2   top1 1/2 (50.00%)  center 0/2 (0.00%)  mean_dist 29.05px  mean_iou 0.285
按是否含文字:
  no_text     n=29  top1 19/29 (65.52%)  center 11/29 (37.93%)  mean_dist 18.14px  mean_iou 0.375
  with_text   n=47  top1 38/47 (80.85%)  center 23/47 (48.94%)  mean_dist 40.07px  mean_iou 0.600
```

| 汇总（MOCK，**非模型成绩**） | 值 |
|---|---|
| 目标 / 预测 / 缺失 | 76 / 74 / 2 |
| top-1 hit（point-in-bbox） | 57/76 = **75.00%** |
| center hit（≤16px） | 34/76 = **44.74%** |
| center distance | mean 32.07 / median 20.57 / p50 20.57 / p95 115.02 / max 406.75 px（n=74） |
| IoU | evaluated 74/76（coverage 97.37%），mean 0.518，median 0.500，p95 0.863；IoU≥0.5 37/74 = 50.00% |
| 延迟（**合成，非实测**） | n=74，mean 243.1 / median 236.6 / p50 236.6 / p95 387.1 / min 109.9 / max 555.8 ms |
| 候选 any-hit | 19/22 = 86.36% |
| 无文字 vs 含文字 | no_text：top1 19/29=65.52%，center 11/29=37.93%；with_text：top1 38/47=80.85%，center 23/47=48.94% |

**观察（只针对 mock 合成数据，不是模型结论）**：管线确实给出非零且非满分的真实结果；center hit（44.74%）明显低于 point-in-bbox（75.00%），说明「点中区域」不等于「点得准」——两者应同时报告；延迟分位数覆盖 74 条合成延迟，p95 > p50；候选 any-hit（86.36%）高于 top-1（75.00%），说明 top-k schema 可用。mock 的 no_text / with_text 差异来自随机模式与目标几何（`inside` 对窄小目标更易落空），**不构成**「模型对无文字图标更差」的结论。真实对比必须用 gui-grounder 的真实模型预测重跑。

### 6.5 真实模型成绩（引用 gui-grounder 的真实推理，2026-12-17）

> **来源与独立性**：gui-grounder 用 `research/grounding/run_grounding_eval.py` 在本机调用 `Qwen3-VL-2B-Instruct`，对 `datasets/synth_grounding` 全部 76 个目标做真实 greedy 推理（每目标一次、无重试/无裁剪/无候选重排）；其 `research/grounding/results/predictions_*.json` 直接交给本任务的 `eval/score_grounding.py` 正式评分，`--out` 写在 gui-grounder 的 scope（`research/grounding/results/score_*.json`），**未覆盖** `eval/results/`。我在 2026-12-17 13:28 用当前评分器对三份 predictions 内存重算，结果与提交的 `score_*.json`、`eval_*.json` 内置统计及 gui-grounder 报告一致（三套均 `predicted=76, missing=0, unknown=0, duplicate=0, invalid_point_records=0`）。完整环境/显存/失败模式/置信度分析/选型建议见 `docs/GROUNDING_MODELS.md` §7。

**全量 76 目标（同一基准、同一 6 张 1024×640 图；表内为 `eval/score_grounding.py` 官方评分结果，`kind="model"`, `latency_source="measured"`）**

| 配置（tag） | prompt / 量化 / max_new | top-1 hit | center hit (≤16px) | 平均中心距离 | IoU 均值 | IoU≥0.5 | 延迟 mean / p50 / p95（ms，实测） |
|---|---|---|---|---|---|---|---|
| **B0** `qwen3vl2b_4bit_full` | 带 label 模板 / 4bit NF4 / 64 | 66/76 = 86.84% | 57/76 = 75.00% | 17.78 px | 0.562 | 51/76 = 67.11% | 2749.99 / 2743.67 / 3360.80 |
| **B1** `qwen3vl2b_4bit_bboxonly32_full` | bbox-only / 4bit NF4 / 32 | 67/76 = 88.16% | 59/76 = 77.63% | 14.76 px | 0.580 | 54/76 = 71.05% | 1991.28 / 1944.80 / 2407.25 |
| **B2** `qwen3vl2b_bf16_bboxonly32_full` | bbox-only / bf16 不量化 / 32 | 71/76 = 93.42% | 62/76 = 81.58% | 15.06 px | 0.654 | 61/76 = 80.26% | 1545.52 / 1510.28 / 1853.11 |

- IoU 均值取评分器 3 位小数（gui-grounder 报告 4 位：0.5616 / 0.5800 / 0.6545）；延迟三套均为实测 `latency_ms`（n=76，非合成）。
- `by_text_group`（top-1）：B0 `no_text` 25/29=86.21% / `with_text` 41/47=87.23%；B1 `no_text` 25/29=86.21% / `with_text` 42/47=89.36%；B2 `no_text` 27/29=93.10% / `with_text` 44/47=93.62%。
- 按 `kind`（top-1）：B2 `icon_only` 25/27=92.59%、`icon_label` 5/7=71.43%、`text_link` 21/22=95.45%、`tab` 2/2，button/input/toggle/checkbox/dropdown 全中；B0 `icon_only` 23/27=85.19%、`icon_label` 5/7=71.43%、`text_link` 19/22=86.36%、`tab` 1/2，其余全中；B1 `icon_label` 6/7=85.71%、`icon_only` 23/27=85.19%、`text_link` 19/22=86.36%、`tab` 1/2，其余全中。逐目标明细在 `score_*.json` 的 `per_target[]`；B2 的 5 个 miss 与典型失败模式（整行宽框导致中心偏出、小图标/窄文字链）见 `docs/GROUNDING_MODELS.md` §7.2。
- **消融不是榜单**：`research/grounding/results/ablation.json` 是 6 张图各取第 1 个目标（**仅 6 个目标**）的 12 组配置消融；`eval_qwen3vl2b_4bit_pilot.json`（6 目标）也只是链路 pilot。**不要**把 6 目标消融/pilot 与 76 目标全量数字混用或用于排名。

**必须一起引用的口径与限制**

1. **合成基准成绩，不是真实桌面**：三套全部在 `datasets/synth_grounding`（100% Pillow 合成、单步、无遮挡/滚动/动态、每目标独立指令）上测得。它只说明「本地模型可跑 + 在该合成 UI 上的定位能力与相对差异」，**不代表**真实 Windows 桌面/中文复杂界面/真实用户任务的准确率；真实桌面会更难（高分辨率、更多 token、中文密集 UI、动态窗口）。与 `docs/GROUNDING_MODELS.md` §7/§8 口径一致。
2. **延迟窗口与波动**：延迟来自 **13:12–13:23 连续评测窗口**（同一机器、gui-grounder 串行执行；每次 `ground()` 端到端，含图像转换/解析，不含 warmup/加载；首个目标含首次推理开销；为实测，非 §6.4 的合成延迟）。**13:25 左右共享负载升高后，同一 4bit bbox-only 配置单次复测明显变慢**：warmup 24.7s、首目标 7.6s、次目标 3.5s（对比连续窗口 4bit p50 1.94s、bf16 p50 1.51s；此前单目标约 1.7–2.3s；当时 GPU 利用率仅 2%、显存空闲 5.3GB，说明 2B VLM 的小 kernel decode 对 CPU 竞争敏感）。因此延迟应视为**带 ±1.5–2×（相对 1.5–2 倍）环境波动**的估计（不是「±1.5–2 秒」的绝对误差；共享负载下的实测绝对值见上），不能当稳定 SLA；引用/对比前应重测并注明窗口与同机负载（详见 `docs/GROUNDING_MODELS.md` §7.6）。
3. **与架构目标的关系**：架构 §6 快眼目标 p50<300ms / p95<800ms；本机最好的稳定配置 B2 p50 1.51s / p95 1.85s，默认 4bit 配置 B1 p50 1.94s / p95 2.41s——**未达亚 300ms 目标**；Qwen3-VL-2B 在本机 6GB 卡上是约 1.5–2s 的「中速眼」，不是「快眼」（§7.6）。
4. **选型不是本任务结论**：B2（bf16 不量化）在本窗口精度最高、延迟最低，但 6GB 显存余量仅 0.4–0.8GB（opt-in，可能 OOM）；B1（4bit + bbox-only + 32tok）是更稳的默认（余量约 3GB）。这是 gui-grounder 的选型建议，引用时保留其约束与风险（§7.4/§7.6）。
5. **只是 grounding 定位，不是任务成功率**：本表是单目标点定位（top-1 / center hit / IoU）；没有多步任务、verifier、false-success、语音延迟或真实任务成本的实测。任务级指标仍需 telemetry 接入后按 §3 口径采集（目前仅有合成 `sample_traces` 演示）。**不要把本表 top-1 hit 当作「任务成功率」或「模型能完成桌面任务」。**
6. **复现/证据**：预测与逐目标 raw/延迟在 `research/grounding/results/predictions_*.json`、`eval_*.json`；评分为 `score_*.json`；覆盖图在 `research/grounding/results/overlays/`。评分命令：
   `& $PY eval/score_grounding.py --predictions research/grounding/results/predictions_<tag>.json --ground-truth datasets/synth_grounding/ground_truth.json --out research/grounding/results/score_<tag>.json --show-targets`

### 6.6 提交的产物与同步性

- `eval/examples/oracle_predictions.json`、`mock_predictions.json` 与 `build_oracle_predictions(gt)` / `build_mock_predictions(gt, seed=7)` 逐字段相等（测试锁定）。
- `eval/results/score_oracle.json`、`score_mock.json` 的 `summary` 与 `per_target` 与当前代码重新计算一致（测试锁定）。
- `eval/results/metrics_sample.json` 与当前 `compute_metrics(load_events(sample_traces))` 一致（测试锁定）。
- 任何代码/数据改动后，重跑 §0 的命令并更新上述文件与本文档。

---

## 7. 测试

```powershell
cd D:\APP\deepseek\许愿池\luozi
& $PY -m unittest discover -s tests -p "test_telemetry_eval.py" -v
```

**结果：`Ran 56 tests in 1.162s` → `OK`**（此前两次为 `0.926s` / `1.155s`；无 skip / 无 fail；未使用 pytest，未安装新包）。测试分组：

| 测试类 | 数量 | 覆盖 |
|---|---|---|
| `TestTelemetryRecorder` | 16 | 默认 no-op、显式 disabled 不建文件、`enabled=True` 无 path 报错、完整 schema/append/seq/延迟取整、`task_scope`/root 嵌套/显式覆盖、同步 timer 计时与 extra 合并、`t.success=False`/`mark_failure`、异常记录+脱敏+re-raise（调用方仍拿到原异常）、同步/异步 `@timed`（含异常）、asyncio task 隔离 + `async with timer`、8 线程 ×25 并发（行数/seq/task 归属）、密钥与音频脱敏（原文不落盘、调用方对象不被修改）、sanitize 深度/循环/奇怪类型、写失败非致命 + strict 模式、close/context manager、模块级 configure/环境变量、`read_events` 跳过非法行 |
| `TestStatsHelpers` | 3 | 线性插值分位数及边界、summarize 键与值、rate |
| `TestMetrics` | 10 | 任务成功率/false-success 细分/覆盖口径、grounding top-1/center/距离/目标类型分桶、延迟 overall + by_kind/by_stage/by_action/by_route、claim/verify 优先级与 `extra.verified=false`/非 bool 忽略、`extra.top1_hit` 覆盖与 unscored 字段、自定义 kinds、空输入、per-task 聚合、非法行/目录/缺失文件加载、CLI 与样例 traces 精确回归（41 事件/6 任务/2-4 成功/3 false-success/13 grounding/29 延迟…）、`--print-json --no-per-task` 与错误退出码 |
| `TestSynthBenchmark` | 8 | 数据集形状与覆盖（76/27/29/6 图/浅深/9 类）、PNG 1024×640 + sha256、每目标字段与坐标自洽、分布要求与精确计数、bbox 两两不重叠、裁剪区可见内容（stddev≥8，实际最低 13.21）、README 要点、固定 seed 重新生成逐字节一致 |
| `TestGeometry` | 3 | point-in-bbox 闭区间边界、center distance、IoU（相同/部分/不相交/包含/边界接触） |
| `TestScoreGrounding` | 10 | 基本评分与 summary 全部字段/分桶、center hit 半径边界（16.0 命中 / 16.5 不命中 / 半径 20 全命中）、bbox-only 推导中心与 IoU=1/3、IoU 阈值与 xyxy/单条格式/`bbox_xyxy`/`--pred-bbox-format`、候选列表 top-k + top-1 延迟、映射写法、缺失/重复/未知/空候选 invalid、空预测与非法输入（缺 target_id、非法 bbox/point/format、非法阈值、重复 GT id、空 targets）、路径输入记录、**gui-grounder 真实预测契约**（顶层+逐条 `bbox_format=xyxy`、失败记录仅含 `latency_ms` → invalid/missing 且不计延迟、`kind=model` 不触发 mock/oracle 提示） |
| `TestCommittedArtifacts` | 6 | examples 与确定性生成器一致、oracle 100%、mock 部分命中且逐目标明细自洽（hit/center/predicted/iou/any-hit 计数）、提交的 results 与当前代码一致、CLI oracle/mock/show-targets/错误路径、CLI print-json 与提交 mock 结果一致 |

> 运行时间约 1s（实测 0.926s / 1.155s / 1.162s；含重新生成 6 张图校验确定性的子进程）。

---

## 8. 给协作 agent 的用法

### 8.1 给 gui-grounder（真实模型评测）

1. **加载基准**：`D:\APP\deepseek\许愿池\luozi\datasets\synth_grounding\ground_truth.json`；`targets[]` 每条含 `id, image, instruction, target, kind, bbox(xywh), bbox_xyxy, center, has_text, text, icon, container, aliases, language`；图片 = 同目录 `image` 字段。**不要**用 `mock_predictions.json` 当模型输出。
2. **跑模型**：对每个 target 用其 `image` + `instruction` 推理；记录预测点（像素坐标，1024×640 原始坐标系；若模型输出归一化坐标 [0,1]，先乘 1024/640 再写入）、可选 bbox、**真实测量的** `latency_ms`（建议包含截图预处理/推理/后处理，口径自定但保持一致）。
3. **写预测 JSON**（示例）：

```json
{
  "schema_version": "1.0",
  "model": "<真实模型名/版本>",
  "kind": "model",
  "latency_source": "measured",
  "bbox_format": "xywh",
  "predictions": [
    {"target_id": "light_web_article__search_button", "point": [866.0, 37.0], "latency_ms": 123.4}
  ]
}
```

4. **评分**：

```powershell
& $PY eval/score_grounding.py --predictions "<真实预测.json>" `
    --ground-truth datasets/synth_grounding/ground_truth.json `
    --out eval/results/score_<model>_<date>.json --show-targets
```

> **已与 gui-grounder 的 `research/grounding/run_grounding_eval.py` 输出契约对齐并加测试**：其预测顶层写 `"kind":"model"`、`"latency_source":"measured"`、`"bbox_format":"xyxy"`，每条带 `point`/`latency_ms`，成功解析出框时再带 `bbox`（xyxy）与逐条 `"bbox_format":"xyxy"`；模型解析失败的目标只写 `target_id/latency_ms/confidence`（无 `point`/`bbox`）。本评分器：顶层/逐条 `xyxy` 均正确解析；失败记录计入 `predictions.invalid_point_records`（对应 GT 计入 `missing`），**不算命中、不计入延迟、不报错**；`kind="model"` 不触发 MOCK/ORACLE 诚实性提示。测试：`test_gui_grounder_style_xyxy_predictions_and_failed_records`。真实模型延迟若按「全部调用」统计（含解析失败）会略多于评分器的 `latency_ms.count`（仅已匹配预测）；请在报告中写明口径。**三套全量 76 目标真实结果已产出并经本评分器复核**（B0/B1/B2，见 §6.5 与 `docs/GROUNDING_MODELS.md` §7；全部预测均解析成功，`latency_ms.count=76`）。

5. **报告**：至少给出 `top1_hit_rate`、`center_hit_rate`（≤16px）、`center_distance_px`（mean/median/p95）、`iou`（若输出 bbox）、延迟 p50/p95（若测量）、`missing`、按 `kind` 与 `with_text/no_text` 分桶；并明确「合成离线基准，不代表真实桌面」。注意：`top-1` = 点落在目标 bbox 内，与「语义上是否选对目标」不同（例如点中弹窗「暂不升级」不算完成「确认升级」）；本基准只测定位，不测任务语义。
6. **延迟口径提醒**：`score_grounding` 只对每条预测的 `latency_ms` 求分位数；若一次推理批量跑多个目标，请记录**每目标单次 grounding 延迟**，不要把整批耗时当单条延迟；并在报告写明是否含截图/预处理。
7. **不要做的事**：不要把 mock/oracle 结果写进模型成绩；不要修改 `ground_truth.json`；若发现标签问题，反馈给 eval-harness（scope owner），不要自行手改（会破坏确定性/同步测试）。

### 8.2 给 policy / engine owner（遥测接入）

见 §2.3、§2.8。最小要求：

- `task_scope(task_id)` 包住任务；结束写 `task_end`（`success`=模型自述是否完成）。
- 独立 verifier 写 `verify`（`success`=是否通过，`extra.verified=true`）；**没有 verifier 就不要写 verify**，`verified_coverage` 会如实反映缺口。
- 每次 grounding（含重试）写 `ground` 事件，带 `success`（点是否在目标内）、`extra.center_hit`/`distance_px`（若可算）、`extra.kind`、`latency_ms`；这样 `eval/metrics.py` 能直接出 grounding 命中率/延迟/按类型分桶。
- 建议 trace 路径：`traces/run-<date>.jsonl`（不入库）；`telemetry.configure_from_env()` 或读取 `LUOZI_TELEMETRY_PATH`；报告时运行 `python eval/metrics.py traces/*.jsonl --out eval/results/<run>.json`。
- 隐私：不要把截图 base64、音频、用户原始语音转写全文、API key 写进 `extra`；`telemetry` 会脱敏 secret/audio 键，但最好源头就不传。

### 8.3 给 bench-ui / ui_gallery（在线靶场）与 lead

- `datasets/synth_grounding` 是**离线、单步**基准；`ui_gallery` 是在线 Windows 靶场，两者互补：离线下做快速回归与模型对比，在线/真实任务下测端到端任务成功、false-success、恢复率、真实延迟。建议 `ui_gallery` 的目标 kind 命名与 `synth_grounding` 对齐（button/text_link/icon_label/icon_only/input/tab/toggle/checkbox/dropdown），便于统一分桶。
- `eval/score_grounding.py` 只负责「预测 vs GT 定位」，不负责「任务是否完成」；任务级指标请走 `eval/metrics.py` + verifier。
- Lead 验收：跑 §0 的 6 条命令 + `unittest` 应全绿；检查 `eval/results/score_mock.json` 标注 mock、`score_oracle.json` 标注 oracle；查看 `datasets/synth_grounding/README.md` 与 `ground_truth.json` 计数；核对没有真实截图/密钥进入仓库（`grep` 敏感字段、`git status` 应只包含 scope 内新文件——本机无 git 命令，需用目录清单核对）。

---

## 9. 数据闭环建议（如何用这套工具持续改进）

```
┌─────────────┐    JSONL     ┌──────────────┐   指标/分桶   ┌──────────────┐
│ 运行任务     │ ──────────▶ │ telemetry.py │ ───────────▶ │ eval/metrics │ ─┐
│ (真机/靶场)  │  traces/     │  append      │              │ 任务/延迟     │  │ 失败切片
└─────────────┘              └──────────────┘              └──────────────┘  ▼
┌─────────────┐  预测 JSON   ┌──────────────────┐  逐目标/汇总   ┌──────────────────┐
│ gui-grounder │ ──────────▶ │ score_grounding  │ ───────────▶ │ 误差分析/回归门禁 │
│ /policy 模型 │  (真实延迟)  │ + synth GT       │              │ prompt/模型/阈值 │
└─────────────┘              └──────────────────┘              └──────────────────┘
```

1. **固定回归集**：每次改 prompt、模型版本、裁剪策略、阈值，先跑 `synth_grounding` 全量（greedy、固定 seed、相同预处理），用 `score_grounding` 记录 top-1/center hit/距离/IoU/延迟；对比上一版，禁止只看单个总分。
2. **真机 trace**：`task_start → ground → action → verify → task_end` 全量记录；`traces/` 不入库、不含密钥；用 `eval/metrics.py` 输出任务成功率（已验证口径 + overall）、false-success、verifier 覆盖率、grounding 命中率、延迟分位数（by_kind/by_route）。
3. **优先看失败**：按 `tasks.per_task` 筛 `false_success_*`、`failure`、`unverified_no_claim`；按 `grounding.by_target_kind` 找弱类型（icon_only/无文字图标、小目标）；按延迟 `by_kind/by_stage` 找慢环节（ground vs model_call vs action vs verify）。例如 `t-006` 这种「点得准但语义错」要找 verifier/task 逻辑，而不是继续调 grounding。
4. **把发现变成新样本**：真实失败样本（脱敏后、经用户同意）补进内部真机集（不入库），不要混入 `synth_grounding`（它保持固定可复现）；合成基准只做版本化变更（改 seed/加目标需同步更新 GT/README/哈希/测试）。
5. **报告规范**：同时给 `n`、分子/分母、`verified_coverage`、`missing`、`false_success` 分解；mock/oracle 只能出现在「管线自检」小节，并醒目标注；模型成绩与延迟必须来自真实预测文件（`kind="model"`, `latency_source="measured"`）。
6. **建议门禁（待真实数据校准，非承诺）**：
   - 任何改动：`tests/test_telemetry_eval.py` 全绿；oracle=100%、mock 指标不漂移（合成基线回归）；`metrics_sample` 回归不变。
   - 真实任务：`verified_coverage` 必须报告；`false_success` 计数不得上升超过阈值；grounding center hit 与 p95 延迟相对基线不退化（阈值由 lead 结合架构目标 §6 定；架构文档中的延迟是目标，需以实测为准）。
   - grounding 真实延迟已有三套合成基准数据（§6.5，13:12–13:23 窗口，共享负载下存在 ±1.5–2× 环境波动，13:25 单次复测绝对值见 §6.5）；**真实任务成功率 / false-success 仍无真机 traces**（telemetry 未接入 engine/policy）。不要用合成基准的 grounding hit 代替任务成功率；待 policy 接入后按 §3 口径重跑补充。

---

## 10. 已知限制与后续工作

| 限制 | 影响 / 后续 |
|---|---|
| `synth_grounding` 是 100% 合成、单步、无遮挡/滚动/动态、目标少（76） | 只能做回归和口径验证，不能代表真实桌面准确率；真实评测需另采真实截图集（不入库、脱敏/授权）。后续可加更多场景、多语言、密集小目标、暗色/高 DPI 变体（需版本化 + 重算哈希/测试）。 |
| 合成数据由微软雅黑渲染；换字体/平台 PNG 哈希会变 | 本机（Windows + Pillow 13）逐字节可复现；跨平台只保证 GT 语义一致，不保证 PNG 哈希一致；CI 若在不同系统运行，需放宽「PNG 哈希一致」测试或安装同字体。 |
| 真实模型成绩仅覆盖合成基准的 grounding 定位，且延迟有波动（§6.5） | 三套全量 76 目标真实成绩（B0/B1/B2）由 gui-grounder 产出、本评分器评分并复核一致；但它们是 `datasets/synth_grounding` 合成基准、单步、非真实桌面，**不能代表真实桌面/真实用户任务准确率**；延迟来自 13:12–13:23 窗口，13:25 共享负载下单次复测明显变慢（warmup 24.7s/首目标 7.6s/次目标 3.5s），应带 **±1.5–2× 环境波动**引用；6 目标消融/pilot 不作榜单；任务成功率/false-success/真实成本仍无真机数据（telemetry 未接入）。真实桌面评测需另采数据，不要用合成成绩替代。 |
| telemetry 尚未接入 engine/policy（scope 限制） | 当前仓库不会自动产生真实 traces；按 §2.8 埋点后 `eval/metrics.py` 即可用。接入前 `metrics_sample.json` 仅演示口径。 |
| 任务级指标不含「重试恢复率」「单位任务成本」「首 token 延迟」「ASR 延迟」 | 可在 `compute_metrics` 上扩展事件约定（如 `kind="retry"`、`extra.cost`、`kind="asr"`/`ttft_ms`）；本任务按 lead 要求先覆盖任务成功率/false-success/grounding/延迟。 |
| `center_hit` 半径固定 16px（可按 `--center-radius` 调） | 对小控件（30–40px）较严格；建议同时报告 center distance 与 point-in-bbox；不同分辨率/缩放需先统一坐标。 |
| grounding 指标按「决策次数」加权 | 多次重试会放大；如需「最终命中率」，需每任务取最后一次或任一命中聚合（未内置，可在 metrics 扩展）。 |
| `top-k` 只提供 any-candidate hit，非标准 Recall@k | 各记录候选数不固定；报告需注明 k 分布。 |
| 同一路径多进程并发写未加文件锁 | 当前按单进程/单 recorder 设计；多进程写不同文件即可。 |
| `extra` 中键名含 `audio/base64` 等会被整体丢弃 | 若需统计音频时长，用 `latency_ms` 或 `capture_ms` 等非敏感键；不要尝试绕过脱敏记录音频内容。 |
| 无 git 命令环境 | 无法用 `git status` 验收 scope；已用目录清单核对，本任务仅新增/修改 scope 内文件（`eval/**`、`telemetry.py`、`experiments/make_synth_benchmark.py`、`datasets/synth_grounding/**`、`tests/test_telemetry_eval.py`、`docs/EVAL_HARNESS.md`）。 |

---

## 附录 A：验收清单

- [x] `telemetry.py`：JSONL append、核心字段、线程安全、async 安全、context 计时器、`@timed` 装饰器、异常记录并 re-raise、默认 no-op、可关闭、脱敏（API key/音频/bytes/长串）、写失败不致命。
- [x] `eval/metrics.py`：任务成功率（已验证 + 全部任务两口径）、false-success（未验证/验证失败细分 + 两种分母）、grounding top-1/center hit + 距离、延迟 mean/median/p50/p95、by_kind/by_stage/by_action/by_route、API + CLI、样例 traces 与回归值。
- [x] 合成基准：6 张 1024×640（浅 3/深 3；网页/桌面/设置/登录/弹窗）、76 目标、27 个无文字图标（`icon_only`）、29 个 `has_text=false`、9 类 kind、bbox 两两不重叠、坐标同源、固定 seed 逐字节可复现、README + GT、已落盘并通知 gui-grounder。
- [x] `eval/score_grounding.py`：point-in-bbox（闭区间）、center hit/距离、IoU/阈值、bbox-only 推导、xyxy/xywh、候选列表 top-k、映射写法、缺失/重复/未知/invalid、延迟分位数、逐目标 + 汇总 + 分桶、CLI + API、诚实性提示。
- [x] MOCK/ORACLE 脚本 + 真实非零运行结果：oracle 76/76 = 100%；mock top-1 57/76 = 75.00%、center 34/76 = 44.74%、延迟 n=74 合成（mean 243.1 / p95 387.1ms）；均明确标注 mock/oracle，非模型结果。
- [x] 引用 gui-grounder 真实模型成绩（§6.5）：B0/B1/B2 三套全量 76 目标，均经 `eval/score_grounding.py` 复核一致（top-1 86.84% / 88.16% / 93.42%）；保留「合成基准 / 非真实桌面 / 延迟 13:12–13:23 窗口与 ±1.5–2× 环境波动（13:25 共享负载单次复测绝对值）/ 6 目标消融不作榜单」口径；未把 mock/oracle 当模型成绩。
- [x] `tests/test_telemetry_eval.py`：56 tests，全部通过（约 1s；实测 0.926s / 1.155s / 1.162s）。
- [x] `docs/EVAL_HARNESS.md`：设计、schema、命令、真实输出、口径、用法、诚实性、限制与后续。

## 附录 B：文件哈希 / 关键数字备忘

- 数据集：`seed=20261217`，6 图 / 76 目标 / `icon_only` 27 / `has_text=false` 29 / `has_text=true` 47 / 唯一图标 28 / 容器 19 / 中文指令 71 + 英文 5。
- 样本 traces：41 事件 / 6 任务 / 无 task_id 1；verified 4、success 2（task_success_rate 50.00%、overall 33.33%、coverage 66.67%）；claimed 5、false-success 3（未验证 1 + 验证失败 2；占自述 60.00%、占全部 50.00%）；grounding 13（top-1 11/13=84.62%，center 9/13=69.23%，距离 mean 14.1/p50 6.0/p95 44.8px）；延迟 n=29（mean 129.948、median 142.5、p50 142.5、p95 236.0、min 35.0、max 260.0）。
- ORACLE：76/76 top-1 = 100%，center = 100%，distance 0，IoU 1.0（76/76），latency n=0。
- MOCK（seed=7，**非模型**）：74 预测 / 缺 2；top-1 57/76=75.00%，center 34/76=44.74%，距离 mean 32.07/median 20.57/p95 115.02/max 406.75px；IoU evaluated 74、mean 0.518、>=0.5 37/74=50.00%；延迟 n=74（mean 243.05、median 236.6、p50 236.6、p95 387.13、min 109.9、max 555.8，**合成**）；any-candidate 19/22=86.36%；mock 模式 center 32/inside 25/near_miss 16/miss 1；多候选 22 条。
- 真实模型（引用 gui-grounder；**合成基准 `synth_grounding`，不是真实桌面**；Qwen3-VL-2B-Instruct 本机真实推理，`kind="model"`, `latency_source="measured"`，均 predicted=76/missing=0/invalid=0）：**B0** `qwen3vl2b_4bit_full`（label/4bit/64）top-1 66/76=86.84%、center 57/76=75.00%、IoU≥0.5 51/76=67.11%、延迟 mean/p50/p95 2749.99/2743.67/3360.80ms；**B1** `qwen3vl2b_4bit_bboxonly32_full`（bbox-only/4bit/32）67/76=88.16%、59/76=77.63%、54/76=71.05%、1991.28/1944.80/2407.25ms；**B2** `qwen3vl2b_bf16_bboxonly32_full`（bbox-only/bf16/32）71/76=93.42%、62/76=81.58%、61/76=80.26%、1545.52/1510.28/1853.11ms。延迟窗口 13:12–13:23，共享负载下有 **±1.5–2×（相对倍数）环境波动**（13:25 单次复测：warmup 24.7s/首目标 7.6s/次目标 3.5s）；6 目标消融（`ablation.json`，12 配置）不作榜单；详见 §6.5 / `docs/GROUNDING_MODELS.md` §7。
- 测试：`Ran 56 tests in 1.162s — OK`（此前 0.926s / 1.155s；unittest；Python 3.12.14；Pillow 13.0.0）。

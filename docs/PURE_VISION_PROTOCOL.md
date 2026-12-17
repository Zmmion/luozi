# 落子 v2.0 纯视觉快慢双模型控制协议（PURE_VISION_PROTOCOL）

> 状态：v2.0.0-dev 已实现可独立单测的核心模块（本文对应 `luozi/vision_policy.py`、`luozi/vision_prompt.py`、`luozi/tests/test_vision_policy.py`）。
> 本文描述 **纯视觉主路径** 的接口、时序、坐标/置信度/验收规则、与 v1.10 OCR fallback 的边界，以及后续接入旧 `engine.py` 的替换方案；本任务（task-6）**没有修改** `engine.py`、`qwen_client.py`、`executor.py`、`grounding/**`、README、requirements（并行集成任务随后对 `engine.py`/`qwen_client.py` 的改动见 §12.1 快照）。
>
> 相关文档：`ARCHITECTURE_V2.md`（总体架构）、`GROUNDING_MODELS.md`（快眼底座选型与实测）、`VISION_STREAM.md`（连续帧流）、`VOICE_INTERACTION.md`（打断/纠错/撤销状态机）、`EVAL_HARNESS.md`（遥测与评测）。

---

## 1. 目标与范围

v2.0 要把 v1.10 的“通用 Qwen Realtime + 离散截图 + 模型估坐标 + OCR/准星补救”升级为“连续音视频 + 纯视觉感知 + 快慢双模型”。本模块负责其中最核心的控制闭环：

| 层 | 角色 | 本模块中的实现 |
|---|---|---|
| 慢脑 | 听用户、看最新帧、给目标/步骤/验收；只输出文字与抽象工具 | `Planner` / `SlowBrain` Protocol、`PlannerContext`、`PlannerDecision`、`PureVisionAgent`；`vision_prompt.py` 的 `SYSTEM_PROMPT` + `TOOLS` 草案 |
| 快眼 | 自然语言目标 + 当前帧 → bbox / center / confidence；门控、预览、点击、新帧验证 | `Grounder` / `FastPointer` Protocol、`FastVisualPointer`、`GroundingHit`、`PointerResult` |
| 手 | 真实鼠标键盘（复用 v1.10） | 不重写；通过 `executor.run(name, args, abort)` 调用 `WindowsActionExecutor`（测试用 fake） |
| 验收 | 判断“真的完成了”，拒绝模型自述成功 | `finish_verifier` / `planner.verify_finish`（权威），无验收器时的“画面证据”弱校验 |
| 语音交互 | 打断、停止、纠正、撤销占位 | `request_stop()` / `request_undo()` / `should_stop`；`vision_prompt.format_user_signal()`、`UNDO_TOOL_PLACEHOLDER` |
| 遥测/UI | 结构化事件、延迟、False-success 统计 | 所有结果 `to_dict()`；`on_event` 生命周期事件；`latency_ms`、`attempt_log`、`finish_attempts` |

**不做的事（本模块边界）**

- 不修改旧 engine 的任何工具路由（接入方案见 §8，由后续 engine 集成落地）。
- 不做 OCR / UIA / DOM / 剪贴板定位；不 import `grounding.py`（OCR）或 `executor.click_text`。快眼只调用纯视觉 `grounder` 接口。
- 不做慢脑模型推理、ASR、TTS、连续视频编码、悬浮窗 UI；这些分别由 `vision_stream.py`、Qwen/慢脑适配器、`voice_intents.py`、`overlay.py` 负责。
- 不做任意 ROI / 多显示器裁剪坐标归一化：快眼默认输入是**整屏、等比缩放**的一帧；`screen_size` + 自动 `frame_scale` 只用来对齐 grounder 的整屏物理像素输出。

---

## 2. 角色、数据流与硬性规则

```text
用户语音/文字（ASR 转写）
        │
        ▼
┌───────────────────────┐   PlannerContext(latest frame, history, last_observation)
│ 慢脑 Planner/SlowBrain │◄──────────────────────────────────────────────┐
│  SYSTEM_PROMPT+TOOLS  │                                               │
└──────────┬────────────┘                                               │
           │ PlannerDecision：单步或 2–3 步短序列（只含自然语言 target，无坐标） │
           ▼                                                              │
┌───────────────────────┐   ground(frame, target)                        │
│ 快眼 FastVisualPointer │──────────────► 纯视觉 grounder（grounding.base / HFGrounder）
│ 阈值门控 / 预览 / 点击 │◄──────────────  bbox / center / confidence / screen_px
└──────────┬────────────┘                                               │
           │ executor.run("mouse_move"/"click_here"/"click"/"drag"/"type_text"/"press_key"/"scroll"/"wait")
           ▼                                                              │
    WindowsActionExecutor（真实键鼠）──► 新帧（vision_stream.latest_frame）──► StepRecord 回执
                                                                          │
           ┌──────────────── finish 验收（verifier 或画面证据）────────────┘
           ▼
     TaskResult(status, ok, steps, finish_attempts, latency_ms, …) ──► engine / overlay / telemetry
```

**八条硬性规则（实现与测试都围绕它们）**

1. **模型不报坐标**：planner 工具没有 `x`/`y`/`from_x` 等参数；`visual_click` / `visual_move` / `drag` 只收自然语言 `target`。planner 就算偷偷塞坐标也会被 `validate_step` 丢弃，执行器只会收到快眼算出的 0..1000 坐标。
2. **纯视觉定位**：主路径不调用 OCR/UIA；旧工具 `click_text` / `open_app` / `click_here` / 带坐标的 `click` / `mouse_move` 不在 `vision_prompt.TOOLS` 中，planner 若输出会被判 `invalid_decision` 安全拒绝。
3. **低置信度绝不点击**：`confidence is None` 或 `< confidence_threshold`（默认 0.70，依据 `GROUNDING_MODELS.md` §7.5 实测起点）时，默认最多 `mouse_move` 到候选位置做预览，然后返回 `ok=False, needs_clarification=True`；不派发 `click` / `click_here` / `drag`。Agent 随即以 `needs_clarification` 停止并给出澄清问题。
4. **先预览、后点击（可选强确认）**：默认 `preview=True` → 先 `mouse_move`，再 `click_here`；`preview=False` → 直接 `click(normalized)`。`confirm_preview=True` 时，预览移动后取新帧重新定位，只有仍高置信且位置一致（默认 24px 内）才点击。
5. **点击后看新帧验证**：点击派发成功后 `sleep(settle_delay)` → `frame_provider()` 取新帧 → 全局缩略差 + 目标 bbox 邻域局部差，返回 `verified`。`frame_provider` 未注入或 `verify="none"` 时不会声称已验证。
6. **最多重试一次，两次失败安全停止**：只有“没点成/没执行”的失败（grounding 失败/异常、目标越界、预览未确认、执行器报错）会自动重试，`max_attempts=2`；两次失败返回 `ok=False` 且不点击，Agent 默认立即 `step_failed` 停止，不执行后续步骤。
7. **不因“没看到变化”自动重复点击**：点击已派发但新帧无变化 → `ok=True, verified=False, reason="clicked_no_visible_change"`，不自动再点（避免把已生效的开关/勾选框再切回去）；回执交给慢脑，由慢脑修正目标描述或改走键盘路线。`finish` 时若没有验收器，这一动作也不算有效证据。
8. **仅模型自述成功不算成功**：`finish(success=true)` 默认需要验收器通过或画面证据；否则拒绝并把原因回灌给慢脑，达到 `max_finish_rejections`（默认 2）后以 `status="unverified"` 明确报错。慢脑确实无法完成时应调用 `finish(success=false, summary=真实原因)`，得到 `status="failed"`，不谎报成功。

---

## 3. 坐标系统与换算

### 3.1 三个坐标系

| 坐标系 | 使用者 | 范围/原点 | 说明 |
|---|---|---|---|
| **帧像素** `frame_px` | 快眼对外报告的 `bbox`/`center`；`frame_change` 的 `bbox`；日志 | `(0,0)` 左上，x 右 y 下；`0..frame_w-1` / `0..frame_h-1`（bbox 可到 `frame_w`/`frame_h`） | 输入帧自身的像素空间（通常 1024×640 或整屏原生分辨率） |
| **整屏物理像素** `screen_px` | `grounding.base.GroundingResult`；`GroundingRequest.screenshot` 在整屏中的位置 | 整屏左上原点，物理像素（如 2560×1600） | gui-grounder 契约：`coord_space="screen_px"` 恒成立；适配器把模型 0..1000/裁剪坐标换算好 |
| **执行器归一化** `0..1000` | `executor.py` 的 `_abspoint`（再换算为 pyautogui 物理像素） | `x∈[0,1000]` 映射整屏宽，`y∈[0,1000]` 映射整屏高 | 与 v1.10 `engine._pixel_args_for_executor` 的 `v / frame_size * 1000` 完全一致 |

快眼输入是**整屏等比缩放帧**时，帧像素与整屏物理像素只差一个统一缩放比例：

```text
frame_x = screen_x * frame_w / screen_w      frame_y = screen_y * frame_h / screen_h
norm_x  = frame_x / frame_w * 1000 = screen_x / screen_w * 1000
norm_y  = frame_y / frame_h * 1000 = screen_y / screen_h * 1000
```

`GroundingRequest` 的 `screen_size` 由快眼构造参数 `screen_size=(screen_w, screen_h)` 透传；不传时 grounder 默认把截图当整屏（`screen == frame`）。`screen_origin` 恒为 `(0,0)`（本模块只接受整屏帧）。

**缩略帧与 `frame_scale`（gui-grounder 2026-12-17 契约更新）**：新版 `grounding.base.GroundingRequest` 新增可选 `frame_scale: tuple[float,float] = (1.0,1.0)`（追加在字段末尾，向后兼容）。当输入帧是整屏缩略帧（如 2560×1600 屏抓成 1024×640 或 768×480）时，必须同时传 `screen_size=(2560,1600)` 与 `frame_scale=(2560/1024, 1600/640)`，适配器才会把模型局部坐标乘回整屏物理像素并裁剪。**快眼已自动处理**：只要构造时给了 `screen_size` 且与帧尺寸不同，`_grounding_space()` 自动算 `frame_scale=(screen_w/frame_w, screen_h/frame_h)` 并随请求传给新版 base（`ground()` 路径与 `locate()` 路径都传）；结果仍按 `coord_space="screen_px"` 换算回帧像素。旧版 base（无 `frame_scale` 字段）会被检测到，此时快眼降级为**不传 `screen_size`、把该帧当整屏**，结果按帧像素解析（归一化位置仍正确，避免把 1024 局部像素误当 2560 整屏像素再缩小）。不传 `screen_size` 或 `screen_size == 帧尺寸` 时无需 `frame_scale`（默认 `(1,1)`）。

**示例**（帧 1024×640，整屏 2560×1600，目标按钮整屏中心 `(1280, 800)`）：

```text
grounder(GroundingResult)：x=1280, y=800, bbox=(1200,760,1360,840), coord_space="screen_px"
快眼报告：center=(512, 320) 帧像素, bbox=(480,304,544,336), center_norm=(500, 500)
executor 收到：mouse_move {"x":500.0,"y":500.0} → click_here {"button":"left","clicks":1}
```

> 该换算有专门单测：`test_screen_px_grounder_contract_with_screen_size`（断言 `req.frame_scale == (2.5, 2.5)`）、`test_frame_scale_round_trip_with_scaled_grounder_adapter`（模拟新版适配器按 `frame_scale` 换算 768×480 → 2560×1600）、`test_legacy_grounder_without_frame_scale_degrades_to_frame_space`（旧版 base 降级）。

### 3.2 grounder 坐标空间声明与安全默认

`_parse_grounding` 支持 `coord_space`（结果字段，以及 `grounding.base` 的 `GroundingResult.coord_space`）或构造参数 `grounder_coord_space`：

| 声明值 | 解释 | 换算 |
|---|---|---|
| `"frame_px"` / `"pixel"` / `"px"` | 帧像素 | 直接使用；超出帧范围按容差校验 |
| `"norm_1000"` / `"normalized_1000"` | 0..1000 归一化 | 先钳到 `[0,1000]`，再 `x/1000*frame_w` |
| `"norm_1"` / `"normalized"` / `"relative"` | 0..1 归一化 | 先钳到 `[0,1]`，再 `* frame_w` |
| `"screen_px"` / `"screen"` | 整屏物理像素（gui-grounder 契约） | 先减 origin、按 `screen_size` 缩放到帧像素，越界超容差则拒绝 |

**安全默认：未声明坐标空间时一律按 `frame_px` 解释，不做数值启发式。** 早期草案曾想把“超出帧高但 ≤1000”自动当 0..1000，但 `[1100, 320]` 这类越界像素会被误猜成归一化并钳到右边缘误点；因此最终实现改为“显式声明优先、未声明按帧像素、越界即拒绝”（`test_undeclared_out_of_frame_pixels_are_not_guessed_as_normalized`）。对接非 `grounding.base` 的第三方 grounder 时，请在结果里带 `coord_space`，或构造时传 `grounder_coord_space="norm_1000"` 等。

### 3.3 越界、裁剪与容差

- `out_of_frame_tolerance_px=4.0`：帧像素/整屏像素输入超出帧边界 4px 以内（含恰好在 `frame_w`/`frame_h` 的右/下边界）视为合法，裁剪到 `[0, frame_w-1] × [0, frame_h-1]`；超出容差 → `GroundingHit(ok=False, reason="target_outside_frame")`，快眼重试一次后返回 `ok=False`，不移动不点击。
- `norm_1000` / `norm_1` 输入先钳制到各自范围（如 `1200 → 1000`、`-50 → 0`），再映射并裁剪到帧像素边界。
- `bbox` 允许部分越界，裁剪到 `[0, frame_w] × [0, frame_h]`；完全在画面外/退化（宽或高 < 0.5px）则丢弃为 `None`。
- `center_norm` 恒在 `[0,1000]`；`click`/`mouse_move`/`drag` 传给执行器的坐标只来自快眼的 `center_norm`。
- 若 point 与 bbox 同时存在：优先显式 point/center；point 无效时退回 bbox 中点；二者皆无效或越界 → 失败。

**重要限制**：以上未做 `screen_origin` 的任意 ROI 归一化；若 `vision_stream` 使用 `roi` 裁剪（非整屏帧），请让 `frame_provider` 返回整屏帧，或由 engine 把 ROI 换算好再接入快眼。多显示器场景需要用主屏尺寸与主屏帧；`executor.set_monitor` 的物理原点应为 `(0,0)`（当前快眼 `screen_origin=(0,0)`）。

### 3.4 帧类型与 `frame_size`

- 接受 `PIL.Image.Image`、`numpy.ndarray`（`HxW` / `HxWx3` RGB / `HxWx4` RGBA，uint8；浮点 0..1 或 0..255 也容忍）、带 `.image` 属性的包装、以及 `vision_stream.ScreenFrame` 这类带 `.jpeg` bytes + `width`/`height` 的包装（`_unwrap_frame` 惰性解码成 PIL 再交给 grounder；`frame_size` 直接读宽高不重复解码）。
- `frame_change` 需要可解码为灰度的帧；不可解码时返回 `None`（调用方按未验证处理，不抛异常）。
- 仅做整屏 diff/局部 diff 与 grounder 输入，不保存截图到磁盘（隐私：调用方/遥测自行决定是否记录哈希/缩略图）。

---

## 4. 模块 API

### 4.1 Protocols（`vision_policy.py`）

```python
@runtime_checkable
class Grounder(Protocol):
    def ground(self, request: Any) -> Any: ...      # grounding.base.Grounder 结构兼容

@runtime_checkable
class FastPointer(Protocol):
    def click(self, frame, target, **kwargs) -> PointerResult: ...
    def move(self, frame, target, **kwargs) -> PointerResult: ...

@runtime_checkable
class Planner(Protocol):                            # SlowBrain = Planner
    def decide(self, context: PlannerContext) -> Any: ...
    # 可选：verify_finish(context) -> bool | (bool, reason) | dict
```

**宽容调用**（不需要严格继承/实现固定签名）：

- `Grounder` 适配顺序：`ground(request)`（优先构造真实 `grounding.base.GroundingRequest`；`grounding` 不存在时用字段对齐的 `_FallbackRequest`）→ `locate(frame, instruction)` → `ground_target` / `predict` / `find` / `detect` → 普通 `callable(frame, instruction)`。参数名识别 `frame/image/screenshot/...` 与 `instruction/target/query/description/...`，也支持 `locate(instruction, frame)` 这种反序调用；静态/方法均可用。`ground()` 抛异常会被捕获并转为 `reason="grounding_error"`。
- 结果形态：`GroundingResult` 对象、任意带属性的对象、dict（`ok/bbox/point/x/y/center/confidence/score/error/latency_ms/backend/coord_space` 等别名）、或 `(x, y)` / `(x1,y1,x2,y2)` 数值简写。bbox 支持 `[x1,y1,x2,y2]`、`{x1,y1,x2,y2}`、`{left,top,right,bottom}`、`{x,y,w,h}`/`{x,y,width,height}`；point 支持 `[x,y]`、`{x,y}`、`x/y` 字段。
- `Planner` 适配：`decide(ctx)` → `plan(ctx)` → `next_step(ctx)` → callable；也接受 `plan(frame, instruction, history)` 这类按参数名映射 `PlannerContext` 字段的写法。返回值：`PlannerDecision`、`{"goal","say","tool","args"/顶层参数}`、`{"steps":[...]}`、`[step, ...]`、`{"done": true, "summary": ...}`；`args` 可为 dict 或 JSON 字符串。
- `FinishVerifier`：可调用对象，或带 `verify_finish` / `verify` / `check` / `accept` 方法的对象；参数可为 `FinishContext`，也可按字段名 `(frame, instruction, summary, steps, ...)`。返回 `bool`、`(bool, reason)`、`{"accepted": bool, "reason": str}`、`FinishVerdict` 或带 `accepted/ok/verified` 属性的对象；异常按拒绝处理（`verifier_error: ...`）。
- `executor` 适配：`executor.run(name, args, abort=None)`（`WindowsActionExecutor` 原样可用）、2 参数 `run(name, args)`、或 callable；返回 `{"ok","detail","error"}` / bool / None（None 视为成功）。`ActionAborted` 或 `abort` 已置位 → `cancelled=True`。
- `pointer`：`FastPointer` 可替换 `FastVisualPointer`；Agent 会按签名过滤 kwargs，并接受 `PointerResult` / dict / 属性对象作为返回。

### 4.2 核心数据类

```python
GroundingHit(ok, bbox, center, confidence, reason, error, latency_ms, coord_space,
             backend, raw, request_id, reported_latency_ms)
```
单次 grounder 调用的规范结果：`bbox`/`center` 为**帧像素**；`confidence` 为 `0..1` 或 `None`（缺失）；失败时 `ok=False`，`reason ∈ {grounding_failed, grounding_error, target_outside_frame}`。

```python
AttemptRecord(attempt, reason, confidence, bbox, center, center_norm,
              previewed, confirmed, clicked, verified, error)

PointerResult(ok, action, target, bbox, center, center_norm, confidence,
              latency_ms, attempts, verified, reason, error,
              clicked, clicked_count, executed, previewed,
              needs_clarification, cancelled, change, attempt_log,
              to_bbox, to_center, to_center_norm)
```
`PointerResult` 是快眼动作回执。必看字段：

| 字段 | 含义 |
|---|---|
| `ok` | 请求的动作是否成功**执行**（点击已由执行器确认派发 / 拖拽已派发 / 移动成功）；低置信度、grounding 失败、越界、执行器报错时为 `False` |
| `bbox`, `center` | 最终命中目标在**帧像素**中的框/中心（`center` 来自 point 或 bbox 中点） |
| `center_norm` | 传给执行器的 0..1000 归一化坐标；`drag` 时另见 `to_*` |
| `confidence` | grounder 给出的置信度（`None` 表示缺失 → 按低置信度处理） |
| `latency_ms` | 本次 `click`/`move`/`drag` 的端到端耗时（含 sleep/grounder/执行器；`clock` 可注入） |
| `attempts` | 外层尝试次数（`1..max_attempts`，默认最多 2） |
| `verified` | 点击/拖拽后新帧是否观察到变化（或 `confirm` 后语义由验收器处理）；`ok=True` 不保证 `verified=True` |
| `reason` | 机器可读结果码（见 §4.3 表） |
| `clicked`, `clicked_count` | 是否实际派发过点击、派发次数（`drag` 时 `clicked=True` 表示拖拽已派发；`clicked_count` 仅统计点击） |
| `executed` | 请求动作是否成功执行（与 `ok` 同步；`move` 成功为 True） |
| `previewed` | 是否执行过 `mouse_move` 预览（低置信度预览也算） |
| `needs_clarification` | 目标不确定，需要更明确描述/用户确认；此时一定没点击 |
| `cancelled` | 被中断/停止（`abort` 事件、`ActionAborted`） |
| `change` | `FrameChange(mean_diff, changed_ratio, local_mean_diff, local_changed_ratio)`，仅验证时有 |
| `attempt_log` | 每次 attempt 的 `AttemptRecord`（grounder 原因、置信度、previewed/confirmed/clicked/verified/error） |
| `to_bbox/to_center/to_center_norm` | 仅 `drag`：终点目标 |

```python
PlannerStep(tool, args, target=None)
PlannerDecision(steps, goal="", say="", done=False)
StepRecord(index, tool, target, args, ok, executed, verified, needs_clarification,
           reason, detail, error, pointer, change)      # .observation() 给慢脑；.to_dict() 给遥测
PlannerContext(instruction, frame, frame_width, frame_height, step, max_steps,
               goal, history, last_observation, finish_rejections)   # .to_dict() 不含像素
FinishContext(instruction, summary, goal, frame, steps, attempt, finish_rejections)
FinishVerdict(accepted, verified, mode, reason)             # mode: verifier | evidence | declared
FinishAttempt(attempt, accepted, verified, mode, reason, summary)
TaskResult(ok, status, instruction, goal, summary, reason, steps, finish_attempts,
           finish_accepted, finish_verified, finish_verification, finish_rejections,
           messages, needs_user, question, undo_requested, action_steps,
           verified_actions, latency_ms)                   # .to_dict() 全 JSON 可序列化
```

`TaskResult.ok` **仅当 `status == "completed"` 时为 True**。`finish_verified` 只有在“验收器（verifier）明确通过”时才为 True；画面证据/声明的 `mode` 分别为 `"evidence"` / `"declared"`，`finish_verified=False`。

### 4.3 `FastVisualPointer`

```python
FastVisualPointer(
    grounder, executor, *,
    frame_provider=None,            # () -> 最新帧；点击后验证/重试刷新用
    sleep=time.sleep, clock=time.perf_counter,
    confidence_threshold=0.70,      # confidence >= 阈值才允许点击（实测起点，按后端校准）
    low_confidence_action="preview",# "preview"（默认：只 mouse_move）| "stop"（什么都不做）
    preview=True,                   # True: mouse_move 后 click_here；False: 直接 click(norm)
    preview_delay=0.05,             # 预览移动后等待（悬停/准星反馈）
    confirm_preview=False,          # True: 预览后取新帧重新定位，一致才点击
    confirm_tolerance_px=24.0,
    settle_delay=0.25,              # 点击/动作后等待界面响应再取新帧
    retry_delay=0.12,               # 失败重试前等待
    max_attempts=2,                 # 首次 + 重试一次
    verify="change",                # "change" | "none"
    refresh_on_retry=True,
    change_thresholds=DEFAULT_CHANGE_THRESHOLDS,
    screen_size=None,               # 整屏物理像素 (w,h)；与帧不同则自动传 frame_scale；默认=帧尺寸
    grounder_coord_space="auto",    # 结果无 coord_space 时的默认空间；默认安全按 frame_px
    out_of_frame_tolerance_px=4.0,
    request_id_prefix="vp",
)
```

方法：

| 方法 | 行为 |
|---|---|
| `locate(frame, target)` | 单次调 grounder 并解析为 `GroundingHit`（不门控、不重试、不动鼠标）；排查/评测用 |
| `move(frame, target, preview=None, abort=None)` | 仅 `mouse_move` 悬停预览；低置信度**也允许**移动（用于展示落点），但 `ok=True, needs_clarification=True, reason="low_confidence_preview"`；grounding 失败重试一次后 `ok=False` |
| `click(frame, target, clicks=1, button="left", preview=None, confirm_preview=None, verify=None, abort=None)` | 门控 → 预览 →（可选确认）→ `click_here`/`click` → 新帧验证；`clicks∈1..3`，`button∈left/right/middle` |
| `drag(frame, from_target, to_target, button="left", preview=None, verify=None, abort=None)` | 起点与终点都定位并门控；任一低置信度都不拖；预览移到起点后执行 `drag`；验证同 click |

**`reason` 结果码（快眼）**

| `reason` | `ok` | `verified` | 说明 / Agent 应对 |
|---|---|---|---|
| `ok` | True | True | 点击/拖拽已派发且新帧观察到变化 |
| `clicked_unverified` / `dragged_unverified` | True | False | 已派发，但无 `frame_provider` 或 `verify="none"`，无法验证；慢脑应看新帧判断 |
| `clicked_no_visible_change` / `dragged_no_visible_change` | True | False | 已派发但新帧没变化；**不自动重点**；慢脑判断后最多换更精确描述重试一次 |
| `low_confidence` | False | False | 置信度低于阈值；默认已预览移动，未点击；`needs_clarification=True` |
| `missing_confidence` | False | False | grounder 未返回 confidence（按低置信度处理）；默认已预览，未点击 |
| `grounding_failed` | False | False | grounder 明确失败/无有效 bbox/point（重试后仍失败） |
| `grounding_error` | False | False | grounder 抛异常（重试后仍失败） |
| `target_outside_frame` | False | False | 坐标越界超出容差（重试后仍失败） |
| `preview_move_failed` | False | False | 预览 `mouse_move` 执行器报错 |
| `preview_unconfirmed` | False | False | `confirm_preview=True` 时二次定位失败/低置信/偏移超限，未点击 |
| `click_failed` / `drag_failed` / `move_failed` | False | False | 执行器返回失败或抛错（重试后仍失败） |
| `moved` / `low_confidence_preview` | True | False | `move()` 成功（低置信度时为预览并标记澄清） |
| `cancelled` | False | False | `abort` 置位 / `ActionAborted`；`cancelled=True` |
| `missing_target` / `invalid_clicks` / `invalid_button` / `invalid_verify_mode` / `invalid_frame` | False | False | 参数/帧非法（不会触达执行器） |

**`ok` 与 `verified` 的关系**（关键语义）

- `ok=True, verified=True`：动作派发成功且新帧有可见变化（或拖拽同理）。
- `ok=True, verified=False`：动作已派发，但无法/未能确认变化（`clicked_no_visible_change`、`clicked_unverified`）。**这是“已执行、待慢脑判断”，不是“失败到要自动重试”**。
- `ok=False`：动作**没有**成功派发（或低置信度未点、越界、预览未确认）；`clicked=False`、`clicked_count=0`（除非前一次尝试点过又失败，见下）。
- 自动重试只针对 `ok=False` 的“未派发/执行器报错”路径；点击已派发即返回，不再自动重复点击。若第 1 次尝试 `click_here` 执行器报错、第 2 次成功，则 `attempts=2, clicked_count=1, ok=True`；若两次都报错，`attempts=2, clicked_count=0, ok=False, reason="click_failed"`。

**`click()` 内部流程（伪代码）**

```text
start = clock()
for attempt in 1..max_attempts:
    hit = locate(frame, target)                       # 1 次 grounder 调用（记入 attempts）
    if not hit.ok:                                    # 失败 → 重试（refresh_on_retry 时 sleep(retry_delay)+新帧）
        last_reason = hit.reason; continue
    if hit.confidence is None or < threshold:         # 闸门：绝不点击
        if preview and low_confidence_action=="preview" and center_norm:
            mouse_move(center_norm); sleep(preview_delay)
        return ok=False, needs_clarification=True, reason=low/missing_confidence
    if preview:
        mouse_move(center_norm); sleep(preview_delay)
        frame = fresh_frame() or frame                # 预览后的帧作为点击前基线（悬停高亮不算点击效果）
    if confirm_preview:
        hit2 = locate(frame, target)                  # 二次定位
        if not (hit2.ok and hit2.confidence>=threshold and dist(hit2.center, hit.center)<=tolerance):
            last_reason = "preview_unconfirmed"; continue（或耗尽）
    if preview: click_here(button, clicks)            # 在预览位置点击
    else:       click(x=center_norm.x, y=center_norm.y, button, clicks)
    if executor failed: last_reason="click_failed"; continue（刷新帧）
    clicked=True; clicked_count+=1; ok=True           # 已派发：不再重试/重点
    if verify=="change" and frame_provider:
        sleep(settle_delay); after = frame_provider()
        change = frame_change(frame, after, bbox=hit.bbox, thresholds)
        verified = is_visual_change(change)
        reason = "ok" if verified else "clicked_no_visible_change"
    else:
        verified = False; reason = "clicked_unverified"
    return
# 循环耗尽
return ok=False, clicked=False, reason=last_reason, attempts=max_attempts
```

**验证算法（`frame_change` / `is_visual_change`）**

- 全局：两帧转灰度、缩到 96×60，逐像素绝对差；`mean_diff` 与 `changed_ratio`（差 > `pixel_tolerance=8` 的像素比例）。
- 局部：若提供 bbox，则在 bbox 四周外扩 `focus_margin_px=12` 裁剪（前后帧按尺寸比例对齐），缩到 64×64，计算 `local_mean_diff` 与 `local_changed_ratio`。
- 判定为“有变化”只需满足任一：`mean_diff ≥ 0.5`、`changed_ratio ≥ 0.002`、`local_mean_diff ≥ 1.0`、`local_changed_ratio ≥ 0.01`。
- 这是**启发式**：小控件（勾选框/输入光标/高亮）靠局部 bbox 捕捉；大窗口变化靠全局。它不是语义验证；阈值应结合 `VISION_STREAM.md` / `EVAL_HARNESS.md` 的真实截图校准（`ChangeThresholds` 可整体注入）。
- 验证基准：`preview=True` 时用预览移动后的新帧（若可取）作为 before，避免把悬停高亮误当成点击效果；`preview=False` 用传入帧。`confirm_preview=True` 时确认失败会返回 `preview_unconfirmed`（并在 `attempt_log[].confirmed=False` 记录），不会点击。

### 4.4 `PureVisionAgent`

```python
PureVisionAgent(
    planner, *,
    pointer=None,                   # 可注入自定义 FastPointer；否则由 grounder+executor 自动构造
    grounder=None,                  # 纯视觉定位器（自动构造 FastVisualPointer 时必需）
    executor,                       # 真实 WindowsActionExecutor 或 fake；键鼠动作与快眼共用
    frame_provider,                 # 必填：() -> 最新帧（PIL/ndarray/ScreenFrame）
    sleep=time.sleep, clock=time.perf_counter,
    finish_verifier=None,           # 权威验收器；不传则用 planner.verify_finish（若有）
    max_steps=12,                   # 非 finish 动作步数上限
    max_finish_rejections=2,        # finish 被拒达到该值 → status="unverified"
    settle_delay=0.25,              # 非点击动作后等待新帧
    verify_actions=True,            # 对 type_text/press_key/scroll 也做画面变化验证（作 finish 证据）
    continue_on_step_failure=False, # 默认步骤失败即安全停止；True 时回灌给慢脑重规划（仍受 max_steps）
    require_finish_evidence=True,   # 无验收器时的画面证据弱校验；False=信任慢脑声明（不推荐）
    change_thresholds=DEFAULT_CHANGE_THRESHOLDS,
    should_stop=None,               # 额外中断回调（如 threading.Event.is_set）
    on_event=None,                  # 生命周期事件回调（异常被吞，不影响控制流）
    confidence_threshold=0.70, low_confidence_action="preview",
    preview=True, confirm_preview=False,
    screen_size=None,               # 传给自动构造的快眼（缩略帧时自动带 frame_scale）
    pointer_options=None,           # 覆盖快眼其他调参（max_attempts/preview_delay/verify/...）
)
```

方法：`run(instruction, *, frame=None, max_steps=None) -> TaskResult`（同步阻塞）；`await run_async(instruction, **kwargs)`（`asyncio.to_thread` 包装）；`request_stop(reason="user_stop")`（线程安全）；`request_undo()`（撤销占位）；`reset_interrupts()`。`run()` 开始时会清空上一轮残留的停止/撤销标记；请在任务运行期间发信号。

**Agent 主循环（伪代码）**

```text
run(instruction):
    clear interrupt flags; frame = provided frame or frame_provider(); if none → frame_unavailable
    steps=[]; pending=deque(); action_index=0; finish_rejections=0; last_observation=None
    while True:
        if interrupted(stop) → status="cancelled"; if interrupted(undo) → status="undo_requested"
        if pending empty:
            ctx = PlannerContext(instruction, latest frame, step=action_index, history=steps,
                                 last_observation, finish_rejections, goal, max_steps)
            decision = normalize(call_planner(planner, ctx))     # 异常 → planner_error；非法 → invalid_decision
            record goal/say; pending.extend(decision.steps)
        step = pending.popleft(); args = validate_step(step.tool, step.args)   # 非法 → invalid_decision
        if step.tool == "finish":   → 验收流程（见下），不占动作预算
        if step.tool == "ask_user": → status="needs_user"（needs_user=True, question=...）
        if action_index >= max_steps: → status="max_steps"
        action_index += 1
        outcome = execute_action(tool, args, latest frame)    # 见下表；内部快眼失败/取消会返回对应 status
        append StepRecord; refresh latest frame; last_observation = record.observation()
        if outcome.cancelled → status="cancelled"
        if outcome.needs_clarification → status="needs_clarification"（needs_user=True + 自动问题）
        if outcome.step_failed → 默认 status="step_failed" 停止；continue_on_step_failure 时清空 pending 继续
        # 否则（ok / 未验证）继续循环 → 新帧交给慢脑决定下一步
```

**工具 → 动作路由**

| planner 工具 | 执行路径 | 成功判据 / 验证 | 失败或不确定 |
|---|---|---|---|
| `visual_click(target, clicks?, button?, expect_change?)` | `pointer.click(...)` | `ok`；`verified` 由新帧变化；`expect_change=false` → 传 `verify="none"` | 低置信度 → `needs_clarification` 停止；可重试失败 → `step_failed` 停止 |
| `visual_move(target)` | `pointer.move(...)` | `ok`（执行器确认移动）；低置信度允许预览但 `needs_clarification=True` 记入回执 | 无有效候选 → `step_failed`；低置信度不停止，回执提示慢脑不要紧接着点击 |
| `type_text(text)` | `executor.run("type_text", {"text": ...})` | `ok`；新帧变化 → `verified`；`executed_no_visible_change` 无证据 | 执行器失败 → `step_failed` |
| `press_key(key)` | `executor.run("press_key", {"key": ...})` | 同上 | 同上 |
| `scroll(amount, target?)` | 可选先 `pointer.move(target)`（低置信度则**不滚动**，`needs_clarification`）→ `executor.run("scroll", {"amount": ...})` | 新帧变化 | 执行器失败 / 目标不确定 |
| `drag(from_target, to_target, button?)` | `pointer.drag(...)` | 起点/终点都门控；`ok`；新帧变化 → `verified` | 低置信度 → `needs_clarification`；失败 → `step_failed` |
| `wait(seconds)` | `executor.run("wait", {"seconds": ...})`（0..10s，超界钳制） | 执行器 ok；刷新帧；`verified=False`（不计入效果证据） | 执行器失败 → `step_failed` |
| `finish(summary, success?)` | 见下“finish 验收” | `accepted`；`success=false` → `status="failed"` | 被拒 → 回灌慢脑继续；达到上限 → `status="unverified"` |
| `ask_user(question)` | 直接返回 `needs_user=True` | 不执行动作 | — |

**`finish` 验收算法**

1. 取最新帧（`frame_provider()`；失败则沿用当前帧），构造 `FinishContext(instruction, summary, goal, frame, steps, attempt, finish_rejections)`。
2. 若 `success=False`：不做完成验收，直接作为终态失败 → `status="failed", ok=False, finish_accepted=True, finish_verified=False, finish_verification="declared"`（慢脑如实报告失败，不要求 verifier 通过；`FinishAttempt.mode="declared"`）。
3. 若 `success=True`：
   - 有 `finish_verifier`（或 `planner.verify_finish`）：调用验收器。接受 → `status="completed", ok=True, finish_verified=True, finish_verification="verifier"`；拒绝 → `finish_rejections += 1`，记录 `FinishAttempt(accepted=False)`，清空 pending，把 `last_observation = {"tool":"finish","ok":False,"finish_rejected":True,"reason":...,"summary":...}` 回灌慢脑；达到 `max_finish_rejections` → `status="unverified", ok=False, finish_accepted=False`。验收器异常视为拒绝（`reason="verifier_error: ..."`）。
   - 无验收器且 `require_finish_evidence=True`（默认）：画面证据弱校验。取 `relevant = [已执行且 tool != "wait" 的步骤]`：
     - 无 `relevant`（纯聊天/无事可做，或只有 wait）→ 接受，`mode="evidence"`，`reason="no_action_required"` 或 `"only_wait_actions"`；
     - 最后一个 `relevant` 是 `visual_move` → 该步 `ok` 且 `needs_clarification=False` 才接受（`last_move_executed`）；
     - 否则要求该步 `verified=True`（`last_action_verified`）；否则拒绝，`reason="finish_unverified:no_observed_effect_from_last_action"`。
     - 接受时 `finish_verified=False, finish_verification="evidence"`（**这不代表语义已验证**，只是“最近动作有画面证据”的弱保护；生产应接 verifier）。
   - 无验收器且 `require_finish_evidence=False`：直接接受慢脑声明，`mode="declared"`，`finish_verified=False`。
4. 被拒次数达到 `max_finish_rejections` → 停止并明确 `status="unverified"`（`finish_accepted=False`），不虚报 `ok=True`。finish 的每次尝试都记录在 `TaskResult.finish_attempts`（含被拒）与 `on_event("finish_attempt"/"finish_rejected")`。

**`TaskResult.status` 枚举（停止原因）**

| `status` | `ok` | 触发 |
|---|---|---|
| `completed` | True | `finish(success=true)` 被验收通过（verifier 或 evidence / declared 策略） |
| `failed` | False | 慢脑 `finish(success=false)` 如实报告失败 |
| `unverified` | False | `finish` 被拒次数达到 `max_finish_rejections`（没有虚报成功） |
| `needs_clarification` | False | 快眼低置信度/缺置信度/预览未确认；未点击；`needs_user=True`，自动生成 `question` |
| `needs_user` | False | 慢脑调用 `ask_user` |
| `step_failed` | False | 快眼两次失败 / 执行器失败 / 拖拽失败等；默认安全停止，后续步骤不执行 |
| `max_steps` | False | 执行到动作步数上限（仍允许 finish/ask_user 在预算处给出终态） |
| `cancelled` | False | `request_stop()` / `should_stop()` / 执行器 `ActionAborted`（含执行期间打断） |
| `undo_requested` | False | `request_undo()` 占位；`undo_requested=True`；上层负责补偿 |
| `invalid_decision` | False | planner 返回未知工具/缺参数/空计划/同时给 steps 与 tool 等 |
| `planner_error` | False | 慢脑调用抛异常 |
| `frame_unavailable` / `invalid_frame` / `invalid_instruction` | False | 帧源/帧/指令不可用 |

`TaskResult` 还给出 `action_steps`（已尝试动作步数，含失败步）、`verified_actions`、`finish_rejections`、`finish_verification`、`messages`（慢脑 `say` 文本，供文字显示，不做 TTS）、`needs_user/question`、`undo_requested`、`latency_ms`。

**事件 `on_event`**：`task_start`、`planner_request`、`plan`、`assistant_text`、`action`（`action` 为 `StepRecord.to_dict()`）、`finish_attempt`、`finish_rejected`、`task_end`。所有事件均为 JSON 可序列化 dict，不含原始帧像素；回调抛异常被吞掉，不影响控制流。

**打断 / 撤销占位**

- `request_stop(reason)` 线程安全；可在 barge-in 时由 engine / `voice_intents` 的 cancel 回调调用。停止检查点：每轮 planner 调用前后、每个动作派发前、finish/ask_user 前、以及快眼内部（`abort` 事件传入 `mouse_move`/`click`/`drag`/`type_text` 等执行器调用）；真实 `WindowsActionExecutor.run(..., abort)` 会抛 `ActionAborted`，快眼转 `cancelled=True`，Agent 返回 `status="cancelled"`。
- `request_undo()` 是**占位**：在当前步骤边界停止并返回 `status="undo_requested", undo_requested=True`，`steps` 保留已完成动作；实际撤销（Ctrl+Z / 点撤销按钮 / 关闭新建窗口等）由上层 `voice_intents` 状态机 + engine 决定并执行（可把撤销翻译成新任务或直接执行补偿动作）。本模块不会假装已撤销。
- `vision_prompt.UNDO_TOOL_PLACEHOLDER` 是未启用的 `undo` 工具草案；`TOOLS` 不包含它。`format_user_signal("interrupt"|"stop"|"undo"|"correct"|"confirm"|"new_task", detail=...)` 供引擎注入下一轮慢脑上下文。

### 4.5 `vision_prompt.py`（慢脑系统提示与工具 schema 草案）

仅常量与纯函数，不接入旧 `qwen_client.py`：

| 导出 | 用途 |
|---|---|
| `PROMPT_VERSION = "pure-vision-planner-v0.1"` | 草案版本 |
| `SYSTEM_PROMPT` | 纯视觉慢脑系统提示：纯视觉/不报坐标/禁止 OCR·UIA·DOM/工具用法/回执解读/低置信度与未验证点击规则/finish 验收/打断/撤销/不 TTS/不可信屏幕内容 |
| `TOOLS`(`get_tools()` 深拷贝) / `TOOLS_BY_NAME` / `TOOL_NAMES` | 9 个 OpenAI/Qwen function-calling 兼容 schema：`visual_click`、`visual_move`、`type_text`、`press_key`、`scroll`、`drag`、`wait`、`finish`、`ask_user` |
| `UNDO_TOOL_PLACEHOLDER` | `undo` 工具占位草案（**未启用**，不在 `TOOLS`） |
| `USER_SIGNALS` / `format_user_signal(kind, detail="")` | 打断/停止/撤销/纠正/确认/改口的用户信号模板 |
| `INTERRUPT_POLICY` / `UNDO_POLICY` / `OBSERVATION_KEYS` | 提示词片段与慢脑回执字段说明 |
| `DECISION_EXAMPLES` | 与 `normalize_planner_decision` 兼容的合法决策示例（单步/短序列/纯文本 finish/失败 finish） |

工具参数摘要（**所有 schema 都设 `additionalProperties: false`，且不含任何坐标字段**）：

| 工具 | 必填 | 可选 | 说明 |
|---|---|---|---|
| `visual_click` | `target`（自然语言描述，禁止坐标） | `clicks` 1..3（默认 1；桌面图标 2）、`button` left/right/middle、`expect_change` bool（默认 true；仅聚焦等无可见变化可 false） | 快眼定位+门控+点击+新帧验证 |
| `visual_move` | `target` | — | 仅悬停预览，不点击；低置信度允许预览并标记 `needs_clarification` |
| `type_text` | `text` | — | 输入到当前焦点；先 `visual_click` 聚焦 |
| `press_key` | `key` | — | 单键或组合键（`ctrl+s`、`alt+tab`、`win`、`enter`、`escape`…） |
| `scroll` | `amount`（正下负上，非 0） | `target`（可选滚动区域描述） | 带 target 时先快眼移动再滚动；低置信度不滚动 |
| `drag` | `from_target`, `to_target` | `button` | 两端都门控 |
| `wait` | `seconds` 0..10 | — | 等待后取新帧；不产生效果证据 |
| `finish` | `summary` | `success` bool（默认 true；失败传 false） | 验收见 §4.4；schema 比任务书多了可选的 `success`，用于如实报告失败 |
| `ask_user` | `question` | — | 暂停任务提问；返回 `needs_user` |

> 说明：`expect_change` 与 `finish.success` 是在任务书工具清单上的向后兼容扩展（均可省略，默认行为与原意一致）。若目标慢脑模型不支持 JSON Schema `default` / `additionalProperties`，适配层可去掉这两个关键字，但坐标禁入约束仍应在提示与 `validate_step` 双侧保持。

### 4.6 `normalize_planner_decision` / `validate_step`（独立可用）

- `normalize_planner_decision(raw)`：把 `PlannerDecision` / `PlannerStep` / list / dict 规范化为 `PlannerDecision`；非法输入抛 `DecisionError`。单步形式 `{"goal","say","tool","target","clicks",...}`；短序列 `{"goal","steps":[...]}`；`{"done": true, "summary": ...}` → `finish`；`args` 若为 JSON 字符串自动解析。**同时给 `steps` 与 `tool` → 拒绝**。
- `validate_step(tool, args)`：逐工具校验与规范化（`clicks` 1..3、`button` 枚举、`amount != 0`、`wait` 钳到 0..10、`finish.summary` 兜底/截断、`ask_user.question` 必填等）；未知工具（含 `click`、`click_text`、`open_app`、`mouse_move` 等旧/坐标工具）抛 `DecisionError`。`visual_click/visual_move` 的 `x/y/from_x...` 被忽略不传执行器。**单独使用这两个函数即可作为旧实时 tool-call 回路与纯视觉协议之间的校验层。**

---

## 5. 时序图

### 5.1 正常点击（预览 → 点击 → 新帧验证 → finish 验收）

```mermaid
sequenceDiagram
    autonumber
    participant U as 用户/引擎
    participant A as PureVisionAgent(慢脑循环)
    participant P as Planner(SlowBrain)
    participant F as FastVisualPointer(快眼)
    participant G as Grounder(纯视觉)
    participant E as WindowsActionExecutor
    participant S as 帧源(frame_provider)

    U->>A: run("点击保存按钮")
    A->>S: 初始帧
    A->>P: decide(PlannerContext{frame, history=[], step=0})
    P-->>A: {tool:"visual_click", target:"对话框右下角的蓝色保存按钮"}
    A->>F: click(frame, target)
    F->>G: ground(GroundingRequest{screenshot, instruction, screen_size})
    G-->>F: GroundingResult{ok, x,y,bbox,confidence=0.95,coord_space=screen_px}
    F->>F: 坐标→帧像素/归一化；置信度 0.95 ≥ 0.70
    F->>E: mouse_move(x=500.0,y=500.0)   # 预览
    F->>F: sleep(preview_delay=0.05)
    S-->>F: 预览后的最新帧（点击前基线）
    F->>E: click_here(button="left", clicks=1)
    E-->>F: {"ok": true}
    F->>F: sleep(settle_delay=0.25)
    S-->>F: 点击后的新帧
    F->>F: frame_change(before, after, bbox) → 观察到大变化 → verified=True
    F-->>A: PointerResult{ok=true, verified=true, reason="ok", center=(512,320), center_norm=(500,500), attempts=1}
    A->>A: StepRecord(ok, executed, verified)；刷新最新帧
    A->>P: decide(ctx{history=[step], last_observation{verified:true,...}, frame=新帧})
    P-->>A: {done:true, summary:"已点击保存，画面出现保存成功提示。"}
    A->>A: 取 finish 时新帧 → 验收器 verifier(ctx) / 画面证据
    A-->>U: TaskResult{ok:true, status:"completed", finish_verified:true, finish_verification:"verifier"}
```

### 5.2 低置信度：只预览，不点击，要求更明确

```mermaid
sequenceDiagram
    autonumber
    participant A as PureVisionAgent
    participant P as Planner
    participant F as FastVisualPointer
    participant G as Grounder
    participant E as Executor

    A->>P: decide(ctx)
    P-->>A: {tool:"visual_click", target:"那个按钮"}
    A->>F: click(frame, "那个按钮")
    F->>G: ground(...)
    G-->>F: bbox, confidence=0.25
    F->>F: 0.25 < 0.70 → 闸门关闭，绝不点击
    F->>E: mouse_move(候选位置)  # 仅预览/悬停
    F-->>A: PointerResult{ok:false, clicked:false, needs_clarification:true, previewed:true, reason:"low_confidence"}
    A-->>A: StepRecord(ok=false, needs_clarification=true)
    A-->>A: 返回 TaskResult{status:"needs_clarification", ok:false, needs_user:true, question:"无法确定「那个按钮」的位置…"}
```

> 变体：`confidence=None` → `missing_confidence`（同样不点击）；`low_confidence_action="stop"` 或 `preview=False` → 连 `mouse_move` 也不做。

### 5.3 首次失败重试一次；两次失败安全停止

```mermaid
sequenceDiagram
    autonumber
    participant A as PureVisionAgent
    participant F as FastVisualPointer
    participant G as Grounder
    participant E as Executor

    A->>F: click(frame, "保存")
    F->>G: ground #1
    G-->>F: {"ok": false} / 抛异常 / 越界
    F->>F: sleep(retry_delay) + 取新帧（refresh_on_retry）
    F->>G: ground #2
    alt 第 2 次成功且高置信
        G-->>F: hit
        F->>E: mouse_move → click_here → settle → 新帧验证
        F-->>A: {ok:true, verified:true/..., attempts:2}
    else 第 2 次仍失败
        G-->>F: {"ok": false}
        F-->>A: {ok:false, clicked:false, attempts:2, reason:"grounding_failed"/...}
        A-->>A: StepRecord(ok=false) → 默认立刻停止，不执行同批剩余步骤
        A-->>A: TaskResult{status:"step_failed", ok:false, action_steps:1}
    end
```

### 5.4 finish 被验收拒绝 → 慢脑修正 → 再验收

```mermaid
sequenceDiagram
    autonumber
    participant A as PureVisionAgent
    participant P as Planner
    participant V as FinishVerifier
    participant E as Executor

    A->>P: decide(ctx{step:0})
    P-->>A: finish(summary="已保存")
    A->>A: 取最新帧 → FinishContext{steps:[]}
    A->>V: verify_finish(ctx)
    V-->>A: (false, "还没有看到保存成功提示")
    A->>A: finish_rejections=1；FinishAttempt(accepted=false)；last_observation={finish_rejected:true, reason:...}
    A->>P: decide(ctx{finish_rejections:1, last_observation:{finish_rejected:true,...}})
    P-->>A: {tool:"visual_click", target:"对话框右下角的保存按钮"}
    A->>E: mouse_move → click_here → 新帧验证 verified=true
    A->>P: decide(ctx{history:[click], step:1})
    P-->>A: finish(summary="已保存")
    A->>V: verify_finish(ctx{frame:新帧, steps:[click], attempt:2})
    V-->>A: (true, "看到‘保存成功’提示")
    A-->>A: TaskResult{ok:true, status:"completed", finish_verified:true, finish_rejections:1}
```

> 若验收器持续拒绝（默认 `max_finish_rejections=2`），返回 `TaskResult{ok:false, status:"unverified", finish_accepted:false}`，**不虚报成功**。若没有验收器，则用 §4.4 画面证据弱校验（没看到变化的 click / 未验证的 type_text 等都不算完成证据）。

---

## 6. 状态机与停止条件（速查）

**快眼 `click` 单次 attempt**

```text
[ground] ──失败/越界/异常──► retry(≤max_attempts) ──耗尽──► ok=False, clicked=False, reason=last
   │ok
   ▼
[gate: confidence ≥ threshold] ──否──► mouse_move 预览(可选) → ok=False, needs_clarification=True, reason=low/missing_confidence（不重试、不点击）
   │是
   ▼
[preview mouse_move] ──执行器失败──► retry
   ▼
[可选 confirm_preview: 新帧二次定位] ──不一致/低置信──► preview_unconfirmed → retry/耗尽
   ▼
[click_here / click] ──执行器失败──► retry（刷新帧）
   ▼
[已派发: ok=True] ──verify change──► [sleep settle → 新帧 → diff] ──变化──► verified=True, reason="ok"
                                             └──无变化──► verified=False, reason="clicked_no_visible_change"（不重点）
                                             └──无帧/verify=none──► verified=False, reason="clicked_unverified"
```

**Agent 停/继续**

| 情形 | 行为 |
|---|---|
| 步骤 `ok=True, verified=True` | 继续；`last_observation` 带 verified 证据；finish 时可作为画面证据 |
| 步骤 `ok=True, verified=False`（clicked_no_visible_change / executed_no_visible_change / clicked_unverified） | 继续；回执交给慢脑；慢脑应看新帧、换描述/键盘或 `finish(success=false)`；未验证动作不计入 finish 证据 |
| 步骤 `ok=False, needs_clarification=True` | 立即停止 → `needs_clarification`，`needs_user=True`，自动生成问题；不执行后续步骤 |
| 步骤 `ok=False`（grounding/执行器/越界失败） | 默认立即停止 → `step_failed`；`continue_on_step_failure=True` 时清空 pending 回灌慢脑（仍受 `max_steps`） |
| `ask_user` | 立即停止 → `needs_user`；不执行后续步骤 |
| finish 被拒且次数未达上限 | 清空 pending，回灌 `finish_rejected`，让慢脑修正/如实报告失败 |
| finish 被拒达到 `max_finish_rejections` | `unverified` 停止（`ok=False`） |
| `action_index >= max_steps` 且仍有动作 | `max_steps` 停止；若 pending 里是 finish/ask_user 仍允许给出终态 |
| `request_stop` / `should_stop` / `ActionAborted` | `cancelled` 停止；不再调用慢脑、不执行后续步骤 |
| `request_undo` | `undo_requested` 停止（占位）；上层执行补偿 |
| 指令为空 / 无初始帧 | `invalid_instruction` / `frame_unavailable`；不调用慢脑 |

---

## 7. 纯视觉 vs v1.10 OCR fallback 的边界

### 7.1 边界原则

1. **默认路由只有纯视觉**：`vision_prompt.TOOLS`、`validate_step`、`FastVisualPointer`、`PureVisionAgent` 全部不包含、不调用 OCR / UIA / 剪贴板 / `open_app` 定位。`FastVisualPointer` 的 `grounder` 只能是纯视觉模型；模块不 import `grounding.py`（OCR）——单测也用 fake grounder，不会偷偷走 OCR。
2. **低置信度不降级到 OCR**：`low_confidence` / `missing_confidence` / 两次 grounding 失败只返回 `needs_clarification` / `step_failed`，由慢脑换描述、改键盘路线、`ask_user` 或如实失败；**绝不自动切到 `click_text`**。是否要 OCR fallback 是 engine 层的显式策略（默认关闭），不是快眼的隐藏行为。
3. **OCR / UIA 只作为显式 legacy fallback**：`executor.py` 里的 `click_text`、`open_app` 原样保留不被本模块调用；`engine.py` 若保留 v1.10 模式，可在一个显式开关（如 `route="legacy_ocr"`）下继续走旧工具路由。纯视觉任务路由（`route="vision"`）不得混用。遥测/日志应记录 `route` 与 `fallback_reason`，便于统计“OCR 仅 fallback 使用率”。
4. **保留 v1.10 资产但不混入主路径**：`WindowsActionExecutor` 的键鼠/剪贴板/DPI/fail-safe、`capture.coordinate_grid_jpeg` 的准星/网格渲染仍可用于调试/旧模式；纯视觉 grounder 吃**原始帧**（不带网格叠加，否则可能影响定位）；准星只作 UI/调试显示，不参与坐标计算。
5. **`open_app` 定位为“保留的高层技能”**：v2.0 纯视觉提示优先教慢脑用 `press_key("win")` → `type_text(应用名)` → `press_key("enter")` 的键盘路线，或 `visual_click` 桌面图标；`open_app` 只在 legacy fallback 或 engine 显式技能路由中提供，不是 planner 默认工具。
6. **OCR fallback 的触发权在 engine**：若未来要“纯视觉失败后用户可点一下应急 OCR”，应由 engine 显式切换 `route`（并在 UI/遥测中标注），而不是快眼或慢脑静默执行；本模块测试明确断言工具清单不含 `click_text`/`open_app`/带坐标工具，且越界/失败时零点击。

### 7.2 旧工具 → v2.0 纯视觉路由对照

| v1.10 工具/机制 | v2.0 纯视觉主路径 | 备注 |
|---|---|---|
| `click(x,y)` / `mouse_move(x,y)` / `click_here(button,clicks)` | `visual_click(target, clicks?, button?)` / `visual_move(target)` | 坐标只由快眼产生；预览/点击由快眼内部 `mouse_move` → `click_here`/`click` 完成 |
| `click_text(text)`（OCR） | `visual_click(target)`（目标描述可含可见文字） | OCR 仅 legacy fallback，默认不启用 |
| `open_app(name)`（Win 搜索/快捷方式） | 键盘路线：`press_key("win")` → `type_text(名称)` → `press_key("enter")`；或 `visual_click` 图标 | `open_app` 保留为 engine 层 legacy 技能 |
| `type_text` / `press_key` / `wait` / `scroll(amount,x,y)` | 同名工具，但 `scroll` 的区域用 `target` 自然语言描述（可选）；`wait` 后看新帧 | 执行仍复用 `WindowsActionExecutor` |
| `drag(from_x,from_y,to_x,to_y)` | `drag(from_target, to_target, button?)` | 两端都由快眼定位/门控 |
| `propose_plan` / `predict_next` + `finish` | 慢脑 `PlannerContext`/`PlannerDecision` + `finish` 验收（verifier / 画面证据） | 计划文本显示仍可复用 overlay；`finish` 不再由旧 `_apply_tool` 直接宣布成功 |
| 模型目测坐标 + 准星截图 micro-adjust | 专用快眼 grounding + 置信度门控 + 预览 + 新帧验证 | `capture.coordinate_grid_jpeg` 可留作调试/旧模式 |
| `_pixel_args_for_executor`（截图像素→0..1000） | 快眼内部完成同样换算（`center_norm`） | 接入后 engine 不再对视觉工具做像素换算 |

---

## 8. 如何由 engine 替换旧工具路由（接入方案，本次未改旧文件）

### 8.1 旧 engine 现状（只读梳理）

- `engine.py::_handle_tool_calls` 串行执行 Qwen 返回的 tool calls → `_apply_tool(name,args)` → `qwen.send_tool_result` → `request_response`。
- `_apply_tool`：`propose_plan` / `predict_next` 更新计划 UI；`finish` 直接设置 `finish_summary` 并广播 `finished`；`name in ACTION_NAMES` 时把模型像素坐标经 `_pixel_args_for_executor` 转成 0..1000 后 `executor.run(name, run_args, self._abort)`，成功动作后 sleep 0.28 并 `_push_fresh_frame`（`coordinate_grid_jpeg` + 最新截图发给 Qwen）。
- `_screen_loop` 约 1fps 抓屏，变化 >1 或 2.5s 保活才送 Qwen；`qwen_client.py::SYSTEM_INSTRUCTIONS/TOOLS` 是 v1.10 提示与工具（含 `click_text`/`open_app`/带坐标工具/准星流程）。
- 可复用：`WindowsActionExecutor`、`capture.ScreenGrabber`、`overlay`/`server` 事件通道、`_abort`/Esc 逻辑、`_push_fresh_frame` 的 UI 广播格式。

### 8.2 两条迁移路线

**路线 A（最小侵入，先让旧实时回路会说纯视觉协议）**

1. `qwen_client` 的 session 改用 `vision_prompt.SYSTEM_PROMPT` + `vision_prompt.TOOLS`（或 engine 侧注入新 tool 列表；`qwen_client.py` 可不动，在 send `session.update` 前替换）。
2. `engine._apply_tool` 增加新工具分支：
   - `visual_click` / `visual_move` / `drag`：调用 `FastVisualPointer`（构造一次复用；`frame_provider` 返回当前最新原始帧，不是网格图；`screen_size` 传整屏物理尺寸）；把 `PointerResult.to_dict()` 作为 tool result 返回给模型；低置信度/失败时把 `needs_clarification`/`reason` 回给模型，提示其换描述/键盘/ask_user。
   - `type_text` / `press_key` / `scroll` / `wait`：继续走 `executor.run`，但 `scroll` 的 target 先经快眼 `move`（低置信度不滚动）；动作后取新帧并做 `frame_change` 验证，回执带 `verified/reason`。
   - `finish`：不要直接广播 `finished`；先取最新帧并调用验收器（或 evidence 规则），未通过则把 `finish_rejected` 回给模型；通过后才设置 `finish_summary`/广播 `finished`。
   - `ask_user`：广播问题，进入等待用户输入状态（与 `voice_intents` 的 pending confirmation 对接）。
   - 旧 `click_text`/`open_app`/`click`/`mouse_move`/`click_here` 在 `vision` 模式下不暴露给模型；`_apply_tool` 收到也返回“该工具在纯视觉模式不可用”，不静默回退 OCR。
3. 画面：`_push_fresh_frame` 继续给 UI；发给慢脑的帧建议用原始帧 + 可选准星（不要网格叠加影响 grounder；慢脑可看带准星帧，快眼用原始帧）。`capture.ScreenGrabber(max_width=1024)` 可继续作为帧源（整屏等比缩放），`screen_size` 用 monitor 原生尺寸。
4. 打断：`_abort` 事件可同时作为 `FastVisualPointer(abort=...)` / `PureVisionAgent(should_stop=is_abort_set)` 的信号；用户插话/停止按钮把 `_abort.set()` 并（若已切到 Agent 循环）调用 `agent.request_stop(...)`。

**路线 B（v2.0-alpha 目标：Agent 循环驱动慢脑）**

1. 实时语音层（Qwen Realtime 或 ASR+文本慢脑）只负责转写/意图 → 形成一条用户指令或中断/纠正信号；不再让实时模型直接调用细粒度键鼠工具。
2. 每轮任务：`TaskResult = await agent.run_async(instruction)`（或后台线程 `agent.run`），engine 在 `on_event` 中把 `plan/action/finish_attempt` 广播给悬浮窗，把 `action`/`task_end` 写入 telemetry；`say`/`summary` 以文字显示（不做 TTS）。
3. 慢脑适配器：把 `PlannerContext.to_dict()` + 最新帧 + `SYSTEM_PROMPT`/`TOOLS` 组装成 Qwen（文本/Realtime 均可）请求，把返回 tool call 解析为 `PlannerDecision`（`normalize_planner_decision` 可直接用）；`verify_finish` 可复用同一模型（看新帧 + 任务 + 摘要）或用轻量画面证据。
4. 中断/纠正/撤销：`voice_intents.VoiceInteractionState` 的 cancel 回调 → `agent.request_stop(reason)`；`undo` 意图 → `agent.request_undo()` 后由 engine 执行补偿（Ctrl+Z / 点撤销按钮 / 关闭新窗口等）；纠正/确认/新任务按 `VOICE_INTERACTION.md` 处理，并把 `format_user_signal(...)` 注入慢脑下一轮上下文。
5. 旧 v1.10 模式保留为显式 fallback（`route="legacy"`），默认关闭 OCR；`open_app` 保留为显式技能。

### 8.3 参考接线代码（伪代码，落地时按实际模块名调整）

```python
# 仅示意；本次未改动 engine.py / qwen_client.py
import asyncio
from grounding import HFGrounder
from vision_stream import AdaptiveScreenStream, VisionStreamConfig
from vision_policy import FastVisualPointer, PureVisionAgent, normalize_planner_decision
from vision_prompt import SYSTEM_PROMPT, TOOLS, format_user_signal
from executor import WindowsActionExecutor

stream = AdaptiveScreenStream(VisionStreamConfig(target_width=1024))
executor = WindowsActionExecutor()                  # 复用 v1.10
grounder = HFGrounder()                             # 懒加载；首次 ground 才加载模型

def frame_provider():
    f = stream.latest_frame()                       # ScreenFrame(jpeg,width,height)；本模块可直接吃
    return f

mon = stream.monitor()                              # MonitorInfo(left, top, width, height)
screen_size = (mon.width, mon.height) if mon else None

pointer = FastVisualPointer(
    grounder, executor,
    frame_provider=frame_provider,
    screen_size=screen_size,                        # 缩略帧自动配 frame_scale；grounder 返回 screen_px → 快眼换回帧像素/0..1000
    confidence_threshold=0.70,                      # 合成实测起点；真实桌面需重校准（GROUNDING_MODELS §7.5）
    preview=True, preview_delay=0.05,
    confirm_preview=False,                          # 高风险点击可开
    settle_delay=0.25, retry_delay=0.12, max_attempts=2,
)

class SlowBrain:
    """把 Qwen/其他模型接到 Planner Protocol：接收 PlannerContext，返回 PlannerDecision/dict。"""
    def decide(self, ctx):
        # 1) 消息 = SYSTEM_PROMPT + 最近帧（PIL）+ ctx.to_dict() + 可选 format_user_signal(...)
        # 2) 调模型；解析 tool call → dict；可在这里用 normalize_planner_decision 预检
        ...
    def verify_finish(self, ctx):
        # 看 ctx.frame + ctx.instruction + ctx.summary + ctx.steps → (bool, reason)
        ...

agent = PureVisionAgent(
    SlowBrain(),
    pointer=pointer, executor=executor, frame_provider=frame_provider,
    finish_verifier=None,                           # 用 planner.verify_finish；或显式传 verifier
    max_steps=12, max_finish_rejections=2,
    on_event=lambda ev: asyncio.run_coroutine_threadsafe(engine.broadcast({"type": "vision", **ev}), loop),
)

# 任务入口（异步引擎里不要阻塞事件循环）
result = await asyncio.to_thread(agent.run, instruction)   # 或 await agent.run_async(instruction)
# barge-in / 停止：agent.request_stop("barge_in")；撤销占位：agent.request_undo()
```

### 8.4 接入时容易踩的点

- **`finish` 必须由验收结果决定**：旧 `_apply_tool("finish")` 直接 `finished`；接入后必须走 `FinishContext`/verifier（或 `require_finish_evidence` 规则），否则失去“仅模型自述不算成功”的意义。
- **别把旧 `_pixel_args_for_executor` 再套一层**：`FastVisualPointer` 已输出 0..1000；再按帧像素换算会错位。
- **`screen_size` 别漏；缩略帧还要靠自动 `frame_scale`**：`vision_stream` 默认 `target_width=1024` 是缩小帧（768×480/1024×640 等），而新版 `HFGrounder`/`GroundingResult` 需 `GroundingRequest.screen_size` + `frame_scale=(sw/fw, sh/fh)` 才返回整屏物理像素；快眼在传入 `screen_size` 且与帧尺寸不同时会自动补 `frame_scale`（§3.1，已单测）。漏传 `screen_size` 时 grounder 会把缩略帧当整屏、返回帧像素（快眼仍按帧像素解析、归一化位置正确，但 grounder 侧不知道整屏物理尺寸）；旧版 base 无 `frame_scale` 时快眼会自动降级为不传 `screen_size`。整屏原生帧（engine 当前 `_capture_native_frame`）可省略 `screen_size`。`screen_size` 必须与帧同比例（整屏等比缩放）；ROI 裁剪帧不在自动换算范围。
- **`HFGrounder` 实测配置（GROUNDING_MODELS §7.4–7.6）**：默认 prompt 已改低延迟 bbox-only、`max_new_tokens=32`、`LOGPROB=1`（关掉会 `confidence=None` → 一律不自动点击）；4bit 稳定档 hit 88.16% / p50 1.94s，bf16 opt-in hit 93.42% / p50 1.51s；初始自动点击阈值建议 `≈0.70–0.75`（合成数据起点，真实桌面重校准）。engine 13:28 版本已把 `LUOZI_CONFIDENCE_THRESHOLD` 默认改为 0.70（详见 §12.1），真实桌面仍需重校准。
- **grounder 输入用原始帧**：不要送 `capture.coordinate_grid_jpeg` 的网格/准星叠加图给 grounder；准星只用于 UI/旧模式调试。`vision_prompt` 的慢脑可以看带/不带准星的最新帧，但 target 描述必须来自画面内容。
- **`frame_provider` 要足够新**：`latest_frame()` 可能是上一帧；点击后 `settle_delay` 内应等待流更新（或改用 `next_frame(timeout=...)` 包装），否则新帧验证可能拿到旧帧 → `clicked_no_visible_change` 误判。`PureVisionAgent`/`FastVisualPointer` 已可注入 `sleep`，可替换为流条件等待。
- **`abort` 事件**：`PureVisionAgent` 内部 `request_stop` 用 `threading.Event`；同时支持 `should_stop=old_abort.is_set`。若 engine 的 `_abort` 被 Esc/停止触发，请确保它也能传入快眼执行器（真实 `executor.run` 第三参）或调用 `agent.request_stop()`。任务结束后调用 `agent.reset_interrupts()`（新 `run` 也会自动清）。
- **并发**：同一个 `PureVisionAgent` 同一时间只跑一轮；新一轮前先停止旧轮/等待线程结束。`on_event` 回调在 agent 线程触发，不能阻塞；转发到 asyncio 用 `run_coroutine_threadsafe` 或线程安全队列。
- **旧 `open_app` / 键盘路线**：`visual_click` 打开应用对图标定位要求高；提示词已给出 Win 搜索键盘路线作为首选；`open_app` 若保留，只在 engine 技能层显式调用，不要混进 `vision_prompt.TOOLS`。
- **`qwen_client` 是 Realtime 事件流**：若走路线 B，慢脑适配器需处理“一次 response 可能多个 tool call / 文本 + tool call 混合”；`normalize_planner_decision` 支持单步、`steps` 批、`done`；注意把 `send_tool_result` 换成普通文本/JSON 响应，或保留旧实时回路在路线 A。
- **UI/遥测**：`on_event` 的 `action` 事件适合映射旧 `{"type":"action","action":{name,ok,detail,ts}}`；`plan` 事件可映射 `plan` 广播；`finish_attempt`/`finish_rejected` 是新事件，建议 overlay 显示“验收未通过，继续修正”；`task_end.status` 需区分 `unverified` / `needs_clarification` 与真正失败。

---

## 9. 延迟预算与调参

> 本模块单测全部用 fake，**不测量真实模型/键鼠**；真实 grounding 数字来自 `GROUNDING_MODELS.md` §7.2/§7.6（gui-grounder 2026-12-17 实测，Qwen3-VL-2B-Instruct，合成 76 目标），端到端任务延迟需接入 `HFGrounder` + `vision_stream` + 真实慢脑后用 telemetry 校准；见 `VISION_STREAM.md`、`EVAL_HARNESS.md`。**延迟数据随环境波动大**：同机 CPU 竞争时同一配置曾从 1.7–2.3s 退化到 3.5–7.6s，务必在目标环境复测。

### 9.1 快眼 grounding 实测（合成 76 目标，来源 `GROUNDING_MODELS.md` §7.2/§7.6）

| 配置 | top-1 hit | center hit（≤16px） | 延迟 mean / p50 / p95 | 备注 |
|---|---|---|---|---|
| **4bit + bbox-only + 32 token（默认稳妥档）** | **88.16%**（67/76） | 77.63% | 1991 / **1945** / 2407 ms | VRAM 余量约 3GB |
| bf16 不量化 + bbox-only + 32（opt-in，需 free VRAM≥~4.8GB） | **93.42%**（71/76） | 81.58% | 1546 / **1510** / 1853 ms | 最快/最准，显存余量仅 0.4–0.8GB |
| 4bit + label 模板 + 64 token（旧默认基线） | 86.84% | 75.00% | 2750 / 2744 / 3361 ms | 更慢更差；已改为 bbox-only |

- 架构目标（`ARCHITECTURE_V2.md` §6）是单次 grounding p50 < 300ms / p95 < 800ms；**实测慢约 5–6.5 倍，未达标**。Qwen3-VL-2B 在 RTX 4050 Laptop 6GB 上是约 1.5–2s 的“中速眼”，不是亚 300ms 的“快眼”；主要成本是 ~30 个 decode token。改进方向（point-only、小裁剪、缓存/预取、更小专用模型、云端兜底）见 `GROUNDING_MODELS.md` §7.6。
- 合成 UI 成绩 ≠ 真实桌面准确率；2560×1600 原生帧直接送模型 token 数更大，延迟可能更高（`GROUNDING_MODELS.md` §7.6）。
- 首次 `HFGrounder` 调用含懒加载/首推理（数秒到几十秒）；启动时应 `warmup(run_inference=True)`（engine 已有 `_warm_grounder`）。

### 9.2 端到端估算（不含慢脑；基于上表 + 本模块动作开销）

| 阶段 | 目标 p50 / p95（架构） | 实际/说明 |
|---|---|---|
| 慢脑意图/计划首个 token | < 500ms / < 1.2s | 不在本模块（planner 适配器）；每步或每短批一次慢脑调用；路线 A 的 realtime 模型首响应另计 |
| 快眼 grounding（单次） | < 300ms / < 800ms | **实测 4bit p50 1.94s / p95 2.41s；bf16 p50 1.51s / p95 1.85s（未达标，§9.1）**；`PointerResult.latency_ms` 记录整体，`GroundingHit.latency_ms` 记录单次 |
| 预览 `mouse_move` + `preview_delay` | ~50–150ms / < 300ms | 执行器 `mouse_move` 默认 duration≈0.15s + `preview_delay=0.05`；`preview=False` 可省 |
| `click` 注入 | ~30–80ms / < 150ms | `executor.run("click_here"/"click")`（PyAutoGUI 含 0.12s 移动 + 点击间隔）；以真机为准 |
| `settle_delay` + 新帧 | ~150–300ms / < 500ms | 当前固定 `0.25s`；接入连续流后建议改为“等待新 sequence 帧”而非固定 sleep |
| 画面验证（帧差） | ~5–20ms / < 50ms | `frame_change`（96×60 + 局部 64×64）；不触网/不调模型 |
| **正常单次点击（不含慢脑）** | **目标 ~0.5–0.9s / < 1.5–2s** | **按实测 grounding 估算约 2.0–3.0s（preview=False 约 1.9–2.8s）；p95 约 2.5–3.5s，环境波动时更高**；与 v1.10 OCR ~4.4–5s 比仍有优势，但离“近实时”目标差距大 |
| 低置信度路径 | — | grounding（1.5–2.4s）+ 可选预览 mouse_move ~0.15s；**不点击**、无 settle/验证；慢脑随后澄清/换描述 |
| 失败重试（一次） | — | + grounding + `retry_delay=0.12` + preview/click；`max_attempts=2`，两次失败即停（最坏约 2 次 grounding） |
| `confirm_preview=True` | — | +1 次 grounding（约 +1.5–2.4s）+ 一次取帧；当前不建议常规开启，仅高风险/低置信边缘 |
| 连续同一画面多点 | — | 每次独立 grounding；后续可做“粗到细/变化区域重定位”、缓存/异步预取 |
| OCR 路径（仅 legacy fallback） | 不纳入主路径 | v1.10 实测约 4.4–5s；默认不启用 |

**调参建议**

- `confidence_threshold`：默认 **0.70**（`GROUNDING_MODELS.md` §7.5 合成实测起点：bbox-only `mean_token_prob` 命中均值 ≈0.73、未命中均值 ≈0.69，分布有重叠）。数据：4bit B1 在 ≥0.70 时保留 56/76（其中命中 51 → 91.1% 精确率）；bf16 B2 ≥0.70 保留 64/76（61 命中 → 95.3%）；≥0.75 两套均 100% 精确但只覆盖约 1/3–1/4；`<0.70` 或 `None` 不自动点击。**engine 13:28 版本已把 `LUOZI_CONFIDENCE_THRESHOLD` 默认改为 0.70（见 §12.1），与模块默认对齐；真实桌面仍需重校准**；且阈值依赖 prompt/量化，换成 label 模板或别的 grounder 必须重校准。最终以真实桌面样本的命中/误点/覆盖率扫阈值为准（用 telemetry）。
- `confidence=None`：不自动点击（`missing_confidence` → 默认仅预览/要求澄清）；若改用 `LUOZI_GROUNDER_LOGPROB=0` 会导致几乎全部 None，等于无法自动点击，不推荐关闭。
- `settle_delay`：0.25s 是当前保守默认；窗口打开/加载慢时由慢脑用 `wait` 补；接入连续流后以“新帧 sequence 变化”替代固定等待更省。
- `preview`：默认 True（先预览再 `click_here`），有利于 hover 反馈与可解释；追求最快可 `preview=False`（直接 `click(norm)`），但失去鼠标预览与悬停确认（**engine 当前 pure 模式设 preview=False**，低置信度不会预览鼠标，只返回 needs_clarification）。
- `confirm_preview`：默认 False；增加一次 grounding（+1.5–2.4s）与取帧；当前延迟下不建议常规开启。
- `retry_delay`：0.12s；对 grounder 异常重试意义有限，对动画中的 UI 有帮助；在 ~2s grounding 成本下，重试一次的代价明显。
- 变化阈值：`ChangeThresholds` 默认见 §4.3；真实截图的 JPEG 噪声、光标闪烁、时钟翻秒可能导致全局变化误报 → 建议用局部 bbox 为主 + 全局阈值提高，或用帧源 `diff`/sequence 校验；可注入自定义 `ChangeThresholds`。
- **本模块单测耗时**：`Ran 79 tests in 0.27s`（fake；无真实模型/无真实键鼠）——只说明逻辑开销，不代表端到端延迟。

---

## 10. 安全、已知限制与失败模式

**安全不变量（已有测试）**

- 低置信度 / 缺失置信度 / 置信度低于阈值：`executor.names` 中无 `click`/`click_here`/`drag`（仅可能 `mouse_move` 预览）；`needs_clarification=True`。
- 两次 grounding 失败：`grounder.calls == 2`，`executor.calls == []`，`Agent` 停止且不执行同批后续步骤。
- 越界目标：不移动、不点击；未声明坐标空间的越界像素不被猜成归一化（防钳到边缘误点）。
- 点击已派发但无可见变化：只点一次（`clicked_count == 1`），不自动重点。
- 仅模型自述成功：两次 finish 均被拒 → `status="unverified", ok=False`；未验证动作不会通过 evidence 验收。
- 旧坐标工具/OCR 工具：planner 输出 `click`/`click_text`/`open_app`/`mouse_move(x,y)` 等 → `invalid_decision`，`executor.calls == []`，`grounder.calls == []`。
- 打断：`request_stop` / `should_stop` / 执行器期间 `request_stop` → `status="cancelled"`，不再调用慢脑；`request_undo` → `undo_requested` 占位。
- 验收器异常 → 按拒绝处理，不崩溃、不误判成功。

**已知限制 / 待验证**

1. **`verified` 是画面启发式，不是语义验收**：焦点/光标类无可见变化的点击会被判 `clicked_no_visible_change`（`ok=True, verified=False`），由慢脑决定；复选框/小控件依赖 bbox 局部裁剪，可能漏检或受动画/JPEG 噪声影响。生产必须接语义 `finish_verifier`（慢脑/独立 VLM/状态检查）；`evidence` 模式只是防止“完全没证据就宣称成功”的弱保护。
2. **confidence 未校准、弱区分度**：`GROUNDING_MODELS.md` §7.5 实测 bbox-only 配置下命中均值 ≈0.73、未命中均值 ≈0.69（B2 有 miss 高达 0.727、B1 miss 高达 0.744），且与 prompt/量化强相关。模块默认阈值 0.70 只是合成数据起点；`None`（`LOGPROB=0` 时 `confidence_source="unavailable"`）按缺失处理 → `missing_confidence`，只预览/不点击。不能把 confidence 当安全保证；必须按实际后端在真实桌面重校准。
3. **不自动重试“未验证点击”**：这是有意取舍（避免二次触发切换控件）；误点/漏点由慢脑下一轮修正，可能多一次慢脑往返。若产品需要自动重点策略，应在 engine/策略层显式开关，并先确认目标类型可安全重复。
4. **`confirm_preview` 的确认是几何一致性**（二次定位置信度 + 偏移 ≤ `confirm_tolerance_px`），不是语义确认；不同帧尺寸/滚动场景可能不适用。
5. **固定 `settle_delay`/`preview_delay`**：慢 UI 可能导致新帧仍未更新 → `clicked_no_visible_change`（慢脑可 `wait` 后重查）；接入连续流后应改为等待新 sequence 帧。
6. **同步 grounder**：`FastVisualPointer` 假设 `ground()` 同步返回；慢脑/grounder 的异步调用请由调用方包装（线程/`asyncio.to_thread`）。`run_async` 只把整轮 `run` 放线程。
7. **整屏单帧假设**：不支持任意 `screen_origin` ROI / 多屏归一化；`screen_size` 必须与帧同比例（整屏等比缩放）。缩略帧需给 `screen_size`（快眼自动算 `frame_scale=(sw/fw, sh/fh)` 给新版 base；旧版 base 无该字段时降级为把帧当整屏）。裁剪区域帧需由 engine 换算或使用能直接返回本帧坐标的 grounder。
8. **`frame_provider` 停更/返回旧帧**：验证可能基于旧帧；`frame_provider` 异常视为无帧（`clicked_unverified`/重试不刷新），不会崩。
9. **`move` 低置信度仍会移动鼠标**（有意，用于预览）；若产品要求“低置信度完全不移动”，构造 `low_confidence_action="stop"` 或 `visual_move` 不用；`visual_move` 后慢脑不应紧接着 `visual_click` 同一模糊目标（回执带 `needs_clarification`）。`visual_move` 仅低置信度时证据不通过（`last_move_low_confidence`）。
10. **撤销是占位**：`request_undo()` 仅停止+报告；`UNDO_TOOL_PLACEHOLDER` 未启用；撤销补偿需 `voice_intents` + engine 落地。
11. **`finish` 的 evidence 规则是启发式**：可能拒绝“无可见变化的合法最后动作”（如 `ctrl+s` 保存成功但无界面变化、`type_text` 输入相同文本）→ 慢脑会收到 `finish_unverified`，可如实报失败或改用有可见反馈的验证路径；反之，若前序动作有变化但最后一步未验证会拒绝（偏保守）。有 verifier 时以 verifier 为准。
12. **`record_action`/`undoable` 集成未做**：`voice_intents` 的动作日志与 `request_undo` 尚未接线；`StepRecord` 已包含 tool/args/pointer 可供上层记录。
13. **真实 grounder 的延迟/准确率/显存由 gui-grounder 实测，本模块未重复测量**：见 `GROUNDING_MODELS.md` §7（4bit 88.16% / p50 1.94s；bf16 93.42% / p50 1.51s；未达 300ms 目标；合成数据非真实桌面）；本模块的 fake 单测不验证真实模型行为。真实 `HFGrounder` 首次调用含懒加载，应提前 `warmup(run_inference=True)`；同机 CPU 竞争可导致 2–4× 延迟波动。
14. **本任务未改 `engine.py`/`qwen_client.py`**：并行集成任务已按路线 A 接入 `vision_prompt` + `FastVisualPointer`（见 §12.1）；`PureVisionAgent`、完整 finish 验收、`voice_intents` 撤销等仍是后续工作。`engine` 13:28 版本已把 `LUOZI_CONFIDENCE_THRESHOLD` 默认改为 0.70（与 §9 实测建议对齐），但仍 `preview=False`（低置信度不移动准星）；真实桌面需重校准阈值。

---

## 11. 待接入项（TODO / 交接清单）

| # | 事项 | 建议落点 / 负责模块 | 备注 |
|---|---|---|---|
| 1 | 接真实 `HFGrounder`（懒加载/预热/显存）并用真实桌面截图校准 `confidence_threshold` 与 `ChangeThresholds`；测 p50/p95、OOM 降级 | `grounding/hf_grounder.py` + `docs/GROUNDING_MODELS.md` + 新 engine | gui-grounder 已实测合成 76 目标（88–93% hit、p50 1.5–1.9s，见 §9）；本模块已适配 `frame_scale`；阈值默认 0.70 需按后端/真实桌面重校准；engine 13:28 已把默认改为 0.70 |
| 2 | 慢脑适配器：Realtime/文本 Qwen ↔ `PlannerContext`/`PlannerDecision`；使用 `vision_prompt.SYSTEM_PROMPT/TOOLS`；只显示文字，不 TTS | 新 `slow_brain.py` / engine 适配层（或 `qwen_client.py` 新会话配置） | 旧 `qwen_client` 仍是 v1.10 提示；路线 A 可先换 session 指令/工具 |
| 3 | 语义 `finish_verifier`：慢脑/VLM 检查最终帧 + 任务 + 摘要；或状态检查（窗口标题/输入框文本/文件存在） | planner `.verify_finish` 或显式 `finish_verifier` | 在未接之前 `evidence` 模式只是弱保护；生产默认应配 verifier |
| 4 | `vision_stream` 接入：`AdaptiveScreenStream.latest_frame()` 帧源、`screen_size` + 自动 `frame_scale`、acting/listening 模式切换、等待新帧替代固定 `settle_delay`、`roi` 与整屏归一化处理 | 新 engine + `vision_stream.py` | `ScreenFrame(.jpeg,.width,.height)` 已可被本模块直接消费；缩略帧+`screen_size` 自动带 `frame_scale`（新版 base）；`roi` 模式需改为整屏帧 |
| 5 | 真实 `WindowsActionExecutor` 冒烟：鼠标/键盘/拖拽/剪贴板；`abort`/Esc/fail-safe 与 `request_stop` 联动；点击后 `_push_fresh_frame` 与流模式切换 | 新 engine + `executor.py`（不改接口） | 单测全 fake；需在 `ui_gallery` 上跑端到端 |
| 6 | `voice_intents` 联动：barge-in → `agent.request_stop`；停止/暂停/继续/纠正/重试/确认/撤销/改口 → 新任务或 `agent.request_undo` + 补偿动作；`ask_user`/`needs_clarification` 的 pending 回复 | `voice_intents.py` + 新 engine | `format_user_signal` 与 `UNDO_TOOL_PLACEHOLDER` 已备；撤销补偿策略待定 |
| 7 | 遥测/评测：`on_event` → `telemetry.TelemetryRecorder`；记录 task_id、route、grounding attempts、阈值、verified、finish mode、false-success、p50/p95；在 `ui_gallery` / 合成 benchmark 上跑真实基线 | `telemetry.py`、`eval/`、`benchmarks/` | `TaskResult.to_dict()`、`PointerResult.to_dict()`、`attempt_log` 已 JSON 化；注意脱敏 `type_text` 文本 |
| 8 | 旧 engine 路由切换：显式 `route="vision" | "legacy_ocr"` 开关、默认纯视觉、OCR fallback 显式/可观测、`open_app` 技能保留 | `engine.py`（后续任务） | 见 §7/§8；本模块未改 engine |
| 9 | 多显示器/DPI/ROI/权限：主屏假设、`executor.set_monitor` 原点、缩放比例、UAC 窗口；跨屏/负坐标不在本模块范围 | 新 engine | 目前 `screen_origin=(0,0)`、整屏帧假设 |
| 10 | 性能/体验：grounding 实测 p50 1.5–1.9s 未达 300ms 目标；慢脑短序列 vs 每步调用、粗到细/裁剪复核、`settle_delay` 自适应、异步 grounder/流式帧、低置信度预览 UI 与用户确认交互 | 新 engine / `vision_stream` / `grounding` | 本模块已留 `preview` / `confirm_preview` / 注入点；延迟优化清单见 `GROUNDING_MODELS.md` §7.6 |
| 11 | 真实设备安全回归：误点高危按钮、删除/发送/付款确认、fail-safe、隐私（不存原始截图/不记录 key）；`finish(success=false)` 诚实失败率、false-success 指标 | 评测 + engine | 见 `EVAL_HARNESS.md`；测试只覆盖逻辑层 |
| 12 | 若有旧 `test_*` 与 `vision_stream` 等并行模块，集成后统一跑 `unittest discover -s tests`（注意旧测试可能依赖桌面/网络，需区分） | 集成任务 | 本模块 `test_vision_policy.py` 独立可跑、无外部依赖 |

---

## 12. 测试与验证

**运行命令**（本仓库指定解释器；无 pytest，使用 unittest）：

```powershell
# 在 D:\APP\deepseek\许愿池\luozi 下
D:\APP\deepseek\许愿池\luozi\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_vision_policy.py" -v

# 或在仓库根目录直接跑
D:\APP\deepseek\许愿池\luozi\.venv\Scripts\python.exe luozi\tests\test_vision_policy.py -v
```

**本次结果**（2026-12-17，Windows，Python 3.12.14，Pillow 13.0.0，numpy 2.5.5）：

```text
Ran 79 tests in 0.27s
OK
```

- 全部用 fake grounder / fake executor / fake frames / fake clock / fake sleep；**不触碰真实鼠标键盘、不联网、不需要 GPU、不导入旧 engine/qwen_client**。
- 测试文件自包含：将 `luozi/` 加入 `sys.path` 后 `import vision_policy` / `vision_prompt`；`grounding.base` 存在时额外跑真实契约测试（`GroundingRequest`/`GroundingResult`/`GroundingResult.failure` 的 `screen_px`/`screen_size`/`frame_scale` 路径、新版适配器缩略帧换算模拟、旧版无 `frame_scale` 降级），不存在时自动跳过该组契约测试（核心 fake 测试仍全部通过）。

**覆盖矩阵（对应任务要求）**

| 要求 | 测试（`test_vision_policy.py`） |
|---|---|
| grounder 命中 → 预览 `mouse_move` → `click_here` → 新帧验证 | `PointerHitTests.test_click_hit_preview_click_here_and_verify`、`test_click_without_preview_uses_normalized_click_coordinates` |
| 低置信度不点击（仅预览/停止/缺置信度/默认阈值 0.70 边界） | `PointerGatingRetryTests.test_low_confidence_only_previews_mouse_move_never_clicks`、`test_low_confidence_stop_mode_does_nothing`、`test_low_confidence_with_preview_disabled_does_nothing`、`test_missing_confidence_is_treated_as_low_confidence`、`test_default_confidence_threshold_is_070_and_gates_borderline`、`AgentLoopTests.test_agent_low_confidence_stops_without_click_and_asks_for_clarity`、`test_agent_scroll_low_confidence_target_does_not_scroll` |
| 第一次失败重试一次（grounder 异常 / 执行器失败） | `test_first_grounding_failure_is_retried_once_then_succeeds`、`test_executor_failure_then_success_on_retry`、`AgentLoopTests.test_agent_retries_grounding_once_then_succeeds` |
| 两次失败安全停止（不点击、不继续后续步骤） | `test_two_grounding_failures_stop_safely_without_any_click`、`test_executor_failure_is_retried_once_then_stops_safely`、`AgentLoopTests.test_agent_two_grounding_failures_stop_safely_and_skip_remaining_steps` |
| 坐标归一化/映射（帧像素 / 0..1000 / 0..1 / 整屏物理像素）与裁剪、越界拒绝 | `CoordinateMappingTests` 全部 11 个测试（含 `screen_px` 真实契约 + `frame_scale` 2.5 断言、768×480→2560×1600 缩略帧 round-trip、旧版 base 无 `frame_scale` 降级、`frame_wrappers`、未声明坐标空间安全默认） |
| 点击后新帧验证（整帧 & 小控件局部变化；无变化不重点） | `test_click_no_visible_change_is_ok_but_unverified_and_not_reclicked`、`test_local_widget_change_is_verified_even_when_global_change_is_small`、`test_click_verify_disabled_reports_unverified`、`test_click_without_frame_provider_is_unverified`、`AgentLoopTests.test_agent_unverified_click_feedback_lets_planner_correct` |
| 预览确认 / 拖拽 / 移动 / 取消 | `test_confirm_preview_blocks_click_when_second_hit_is_low_confidence`、`test_confirm_preview_allows_click_when_second_hit_agrees`、`test_move_previews_and_flags_low_confidence`、`test_drag_grounds_both_targets_and_verifies`、`test_drag_low_confidence_on_destination_never_drags`、`test_cancelled_before_click_never_touches_executor` |
| 完成验收：verifier 通过 / 拒绝后修正 / 拒绝耗尽 / 如实失败 / 仅自述不算 / 证据 / 异常 | `AgentLoopTests.test_full_click_task_with_finish_verifier` + `AgentFinishAcceptanceTests` 全部 10 个测试（`test_verifier_rejects_first_finish_then_accepts_after_correction`、`test_verifier_rejections_exhausted_reports_unverified`、`test_evidence_mode_*`、`test_finish_success_false_reports_honest_failure_without_verifier`、`test_planner_verify_finish_method_is_auto_used`、`test_verifier_exception_is_treated_as_rejection_not_crash` 等） |
| 纯视觉提示/schema：无坐标工具、禁 OCR/UIA/TTS、打断/撤销占位 | `PromptContractTests` 全部 5 个、`PlannerNormalizationTests` 全部 5 个 |
| Agent 循环：短工具序列、键盘/滚动/拖拽/wait、忽略 planner 坐标、max_steps、ask_user、非法决策、打断/撤销 | `AgentLoopTests`、`AgentSafetyTests` 全部 |
| 数据类 / 事件 / JSON / 协议运行时检查 | `ModuleUtilityTests` 全部 4 个 |

按测试类统计（共 79）：`PointerHitTests` 7、`PointerGatingRetryTests` 14、`CoordinateMappingTests` 11、`PromptContractTests` 5、`PlannerNormalizationTests` 5、`AgentLoopTests` 10、`AgentFinishAcceptanceTests` 10、`AgentSafetyTests` 13、`ModuleUtilityTests` 4。

> 注：`FakePlanner` 的 `script` / `FakeExecutor` / `FakeFrames` 等均在本测试文件内；未新增 `tests/__init__.py`，直接 `unittest discover` 或直接执行均可。

### 12.1 集成现状快照（并行集成任务的改动，非本任务；2026-12-17 13:03 观察，13:40 更新至 engine 13:28 版本）

本任务只写 §13 的 4 个文件；写文档时发现 `engine.py` / `qwen_client.py` 已被并行的引擎集成任务改动（非本任务所为，之后可能继续变化），当前已落地的是 **路线 A（旧 Realtime 回路 + 新提示/新工具 + 快眼）**，与本文 API 对齐情况如下：

- `qwen_client.QwenRealtime` 新增 `instructions` / `tools` 覆盖参数，默认仍为 v1.10 旧提示/旧工具（向后兼容）；`engine` 在 `LUOZI_VISION_MODE=pure`（默认）时把 `vision_prompt.SYSTEM_PROMPT` / `vision_prompt.TOOLS` 传入。
- `engine` 新增 `_get_vision_pointer()`：`FastVisualPointer(self._get_grounder(), self.executor, frame_provider=self._capture_native_frame, confidence_threshold=LUOZI_CONFIDENCE_THRESHOLD(13:28 版本已改为默认 0.70，与 §9 实测建议一致), preview=False, confirm_preview=False, max_attempts=LUOZI_MAX_GROUND_ATTEMPTS(默认2), verify="change", settle_delay=LUOZI_SETTLE_DELAY(默认0.25), screen_size=None, request_id_prefix="luozi-v2")`；`_get_grounder()` 懒加载 `grounding.HFGrounder`。`_capture_native_frame()` 13:28 版本起会按 `LUOZI_GROUNDER_FRAME_WIDTH`（默认 1024）把主屏缩到 1024×640（之前是原生 2560×1600）；由于 pointer 的 `screen_size=None`，grounder 把该帧当整屏、返回 1024×640 帧像素，快眼再归一化 0..1000 给 executor，**位置仍正确**；若以后希望 grounder 直接返回整屏物理像素，把 `screen_size=(monitor.width, monitor.height)` 传入即可（本模块会自动补 `frame_scale=(2560/1024, 1600/640)`，见 §3.1）。
- `_apply_tool` 在 pure 模式把 `visual_click` / `visual_move` / `ask_user`、带目标的 `drag` / `scroll` 路由到 `_apply_vision_tool` → `_run_vision_pointer_sync`；后者调用的是本模块 `pointer.click(frame, target, clicks=, button=, verify=None|"none", abort=self._abort)`、`pointer.move(frame, target, abort=...)`、`pointer.drag(frame, from_target, to_target, button=, abort=...)`，读取 `PointerResult.to_dict()` 的 `ok/executed/verified/needs_clarification/reason/error/center/bbox/confidence/attempts/previewed` 字段；`_vision_observation` 只回传结构化回执（不含坐标），`_last_vision_observation` 记录最近回执。**这些调用与当前 `FastVisualPointer` 签名/字段完全兼容。**
- **gui-grounder 契约更新（13:14–13:35）**：`grounding.base` 冻结字段未变，仅新增 `GroundingRequest.frame_scale`（默认 `(1,1)`）；`HFGrounder` 默认 prompt 改低延迟 bbox-only、`max_new_tokens=32`、`LOGPROB=1`，关 logprob 时 `confidence=None`（`confidence_source="unavailable"`）；真实 Qwen3-VL-2B 已跑通（合成 76 目标：4bit 88.16% hit / p50 1.94s；bf16 opt-in 93.42% / p50 1.51s）。本模块已同步适配：`screen_size` 与帧尺寸不同时自动向新版 base 传 `frame_scale=(sw/fw, sh/fh)`，旧版 base 自动降级；`confidence=None` 按 `missing_confidence` 不点击。**engine 当前用原生帧 + `screen_size=None`，`frame_scale=(1,1)`，不受影响。**
- **仍存在的集成缺口（建议后续补齐；本模块接口已就绪）**：
  1. `finish` 在 pure 模式仍走旧 `_apply_tool("finish")`；13:28 版本已加了一层**窄证据守卫**：若最后一步是 `visual_click`/`drag`、其回执 `verified=False`、非 `needs_clarification` 且 `expect_change=True`，则返回 `{"ok": False, "error": "finish_rejected_unverified", ...}` 并拒绝结束（`expect_change` 已传入 observation）。但它还不是完整的 `finish_verifier`/画面证据验收：最后一步若是 `type_text`/`press_key`/`wait`/普通 `scroll` 或纯自述仍可直接 `finished`；`finish(success=false)` 则按未完成文案结束。更完整做法是接 `FinishContext` + verifier 或改用 `PureVisionAgent`。
  2. `type_text` / `press_key` / `wait` / 不带 target 的 `scroll` 仍走旧 `ACTION_NAMES` 路径：动作会执行并推新帧，但回执没有 `verified/reason`；`_last_vision_observation` 只在视觉动作时更新，因此 evidence 校验会缺少这些动作的“可见效果”证据。
  3. `PureVisionAgent` / `PlannerContext` / `request_stop` / `request_undo` / `finish_verifier` 尚未被 engine 使用（当前是 realtime 模型直接发工具调用，不是 Agent 循环驱动慢脑）；barge-in 目前仍靠旧 `_abort`/VAD 机制，`voice_intents` 的撤销/纠正状态机也尚未接入。
  4. `_run_vision_pointer_sync` 的 `scroll` 分支把 `verified` 直接设为 `out["ok"]`（执行器成功），不是画面验证；`pr_dict`/`d` 混用但当前逻辑可用。真实 `HFGrounder` 首次懒加载耗时应先 `warmup(run_inference=True)`；`LUOZI_CONFIDENCE_THRESHOLD` 默认已是 0.70（合成数据起点，真实桌面需重校准）；`preview=False` 意味着低置信度不会先移动准星（仅返回 `needs_clarification`，与默认 `preview=True` 的行为不同）。

> 以上仅为现状记录，不是本任务验收范围；本任务的交付物是 §13 的 4 个文件及其 79 个单测。路线 B（Agent 循环）落地时，§8.3 的接线示例可直接复用。

---

## 13. 文件清单与变更边界

本次只新增/写入以下 4 个文件（写 scope 内）：

| 文件 | 内容 |
|---|---|
| `luozi/vision_policy.py` | 纯视觉快慢双模型核心：Protocols、`GroundingHit`/`PointerResult`/`PlannerContext`/`PlannerDecision`/`StepRecord`/`TaskResult` 等、坐标解析与帧差验证、`FastVisualPointer`、`normalize_planner_decision`/`validate_step`、`PureVisionAgent`（含 finish 验收/打断/撤销占位/事件） |
| `luozi/vision_prompt.py` | 纯视觉系统提示、9 个工具 schema、`UNDO_TOOL_PLACEHOLDER`、`USER_SIGNALS`/`format_user_signal`、`DECISION_EXAMPLES`、`get_tools()` |
| `luozi/tests/test_vision_policy.py` | 79 个 unittest（fake grounder/executor/frames/clock/sleep；含真实 `grounding.base` 契约/`frame_scale` 集成测试，base 缺失时自动跳过） |
| `luozi/docs/PURE_VISION_PROTOCOL.md` | 本文（架构/接口/时序/边界/接入/延迟预算/限制/待接入项/测试） |

**本任务未修改**：`engine.py`、`qwen_client.py`、`executor.py`、`capture.py`、`grounding.py`、`grounding/**`（包括 `base.py`、`hf_grounder.py`）、`README.md`、`requirements.txt`、旧 `test_*.py`、仓库根 `VERSION` 等（`engine.py`/`qwen_client.py` 在本任务交付期间被并行集成任务改过，见 §12.1；与本任务 4 个文件无关）。模块只依赖标准库 + 已安装的 Pillow/numpy，并与 `grounding.base`、`executor`、`vision_stream.ScreenFrame` 做松耦合适配。

**版本**：协议/提示草案 `PROMPT_VERSION = "pure-vision-planner-v0.1"`；后续如改工具字段/结果码，请在本文 §4 与 `vision_policy.__all__` 同步更新并跑 `test_vision_policy.py`。

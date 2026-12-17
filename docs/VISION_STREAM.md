# 落子 v2.0 自适应连续屏幕流（VISION_STREAM）

> 模块：[`vision_stream.py`](../vision_stream.py)（独立、零新增依赖）
> 测试：[`tests/test_vision_stream.py`](../tests/test_vision_stream.py)（unittest；40 个用例全绿）
> 基准：[`experiments/vision_stream/benchmark.py`](../experiments/vision_stream/benchmark.py) 与 [`results/benchmark.json`](../experiments/vision_stream/results/benchmark.json)
> 状态：已实现、已单测、已在真实主屏完成 21 格基准；**本次未修改 `engine.py` / `README.md` / `capture.py`**，引擎接入方案见 §8。

## 0. 结论速览

- 把 v1.10 的「`ScreenGrabber` 每秒同步抓一张 1024×640 JPEG」升级为独立的**线程化自适应屏幕帧流**：mss 主屏抓取 → 缩小到 `target_width` → 64×40 灰度缩略图变化检测 → **只在需要时**做 JPEG 编码 → 最新帧槽 + 可选 drop-oldest 推送队列 / 回调。
- 三种路由采集帧率：`idle` 1.0、`listening` 5.0、`acting` 12.0 fps（均可配置）；`set_mode()` 会立即唤醒正在等待的采集线程。
- 默认发送策略 = **首帧 / 变化 ≥ 阈值 / ≥2.5 s keyframe / 最小间隔 50 ms**；静止画面不重复编码。另提供 `always_send_routes=("acting",)` 选项，用于闭环 acting 时**连续送帧**（仍受最小发送间隔保护）。
- 实测（真实主屏 2560×1600，Windows 11，quality 72，详见 §7）：
  - 三种路由目标帧率全部达到：**1.00 / 5.00 / 11.9 fps**；
  - 采集+编码吞吐上限：**1024→19.5 fps，1280→17.8 fps，1440→15.8 fps**（每帧都编码的 ceiling 套件，CPU ≈ 70%）；
  - 连续发送（acting 12 fps，每帧编码）时：平均 **60.9 / 88.7 / 115.3 KB/帧**（1024/1280/1440），平均处理耗时 **52.8 / 55.0 / 61.8 ms**，整进程 CPU **42.5% / 45.9% / 54.2%**；
  - 默认变化门控下，静止桌面 12 s 只发首帧 + 周期 keyframe（0.33–0.67 fps，4–8 帧），但 **acting 采集 12 fps 仍消耗 ≈ 41–51% CPU**——编码便宜、抓屏/缩放贵；
  - JPEG 编码本身只占约 **1.2–2.9 ms/帧**；主要成本是 mss 抓屏+RGB 转换（约 36–39 ms）与缩放/缩略图/diff（约 15–21 ms）。
- 推荐：默认 **1024 / quality 72 / acting 12 fps**；模型上行先按 `experiments/QWEN_FRAME_RATE_PROBE.md` 的结论从 4–8 fps 起调（该探测里 10 fps 图像追加无 error，但未测视觉准确率/Token），带宽与分辨率取舍见 §7.5。

---

## 1. 目标与边界

**做什么**

- 连续、可配置帧率地采集**主屏**（mss），用缩略图变化检测决定是否编码 JPEG，支持背压不累积的「只保留最新帧」投递，输出 `ScreenFrame` 与 `StreamStats`。
- 纯读取屏幕：不调用 PyAutoGUI，不发送任何鼠标/键盘输入，不保存任何截图。
- 单测可注入假 `CaptureSource`，不依赖真实桌面；真实 mss 路径另有 opt-in smoke 测试。
- 单独的 `FrameSender` 纯策略类，可用显式时间戳做确定性测试，也可被 engine 单独复用。

**不做什么（本次范围外）**

- 不是 H.264/WebRTC/Opus 视频编码；仍然是应用层 JPEG 帧流（后续可换编码层，接口 `ScreenFrame.jpeg` 保持）。
- 不负责音频、不调用 Qwen、不做模型侧的「音频先于图像」协议门控（这些留在 engine，见 §8）。
- 不修改 `engine.py`、`README.md`、`capture.py`、`qwen_client.py`；不安装新包。
- 不做多屏拼接、DPI 坐标换算、OCR/UIA、动作执行。

**文件清单**

| 文件 | 内容 |
|---|---|
| `luozi/vision_stream.py` | 全部生产代码：配置、帧、统计、`FrameSender`、`MssCapture`、`AdaptiveScreenStream`、`encode_jpeg` |
| `luozi/tests/test_vision_stream.py` | 40 个 unittest 用例（默认 38 跑 + 2 个真实主屏 smoke 跳过） |
| `luozi/docs/VISION_STREAM.md` | 本文档 |
| `luozi/experiments/vision_stream/benchmark.py` | 真实主屏基准脚本（只落盘统计） |
| `luozi/experiments/vision_stream/README.md` | 实验目录说明 |
| `luozi/experiments/vision_stream/results/benchmark.json` | 本次完整统计（21 个 cell + 环境元数据），无截图 |
| `luozi/experiments/vision_stream/results/benchmark_tables.md` | 由脚本生成的基准表（§7 来源） |
| `luozi/experiments/vision_stream/results/benchmark_summary.txt` | 由同一次 `benchmark.json` 重新生成的 UTF-8 干净摘要（逐格进度 + 表格） |

---

## 2. 数据流与并发模型

```
                 ┌─────────────────────────── vision-stream-capture 线程 ───────────────────────────┐
 mss 主屏/ROI ──▶ │ source.grab(region)  [capture_ms]                                                      │
   (MssCapture)  │      └─ 失败: capture_errors++, last_error, stop_event.wait(capture_backoff_s), 重试       │
                 │ 缩小到 target_width（仅当更宽；bilinear，不放大）                                         │
                 │ Image.convert("L").resize(64×40)  →  diff = mean(|thumb − ref_thumb|)  [0..255]      │
                 │        ref_thumb = 最近一次「成功编码」帧的缩略图（慢漂移会累积）                         │
                 │ FrameSender.decide(now, diff, force, continuous)                                      │
                 │      ├─ skip → skipped_unchanged / skipped_min_interval++，不编码，直接继续节奏           │
                 │      └─ send → encode_jpeg [encode_ms] → ScreenFrame(sequence++, reason, keyframe, …)   │
                 │                   └─ 失败: encode_errors++，不更新 ref/sender，下一帧重试                       │
                 │                   提交 sender.mark_sent(now)、ref_thumb=thumb                              │
                 │                   ├─ latest 槽 ← frame（覆盖，永不阻塞）                                  │
                 │                   └─ 若已挂推送消费者：FIFO 追加；超 queue_size 丢最旧 + frames_dropped++   │
                 └───────────────────────────────────────────────────────────────────────────────────────┘
                                                                     │
        latest_frame() 任意时刻 O(1) 读最新帧（推荐 engine 轮询 / 同时用于 UI 预览）
        next_frame() / frames()  —— 单消费者拉取（首次调用即挂接；晚挂接先拿到当前最新帧）
        on_frame(frame)          —— 独立 vision-stream-callback 线程消费同一 FIFO；慢回调 → 丢旧帧，不拖慢采集
```

线程与线程安全：

| 线程 | 何时存在 | 职责 |
|---|---|---|
| `vision-stream-capture` | `start()` 后 | 唯一调用 `source.open/grab/close` 的线程；抓屏、缩放、diff、决策、编码、发布；`stop()` 后退出 |
| `vision-stream-callback` | 仅传入 `on_frame` 时 | 从 FIFO 取帧并调用 `on_frame`；回调异常被捕获、计入 `callback_errors` 并写入 `last_error`，不杀死线程 |
| 调用方线程 | 任意 | `set_mode` / `request_keyframe` / `latest_frame` / `next_frame` / `frames` / `stats` / 选定的 `on_frame` |

- 共享状态由一把 `threading.RLock`（`self._cond` 的条件锁）保护；采集线程**不会**持锁做抓屏或编码，因此消费者读 `latest_frame()`/`stats()` 不会被编码阻塞。
- `set_mode()` / `request_keyframe()` / `stop()` 通过 `_wakeup` 事件打断采集线程的节拍等待；`stop()` 会 join 采集与回调线程（默认最多各等 2 s）。
- 采集线程是 daemon，但**必须显式 `stop()`** 以获得确定性关闭（关闭 mss 句柄、回调线程退出）。类支持 `with` 上下文管理器。
- 时间：发送门控/节拍默认用 `time.perf_counter()`（Windows 上高精度；`time.monotonic()` 在此环境是 ~15.6 ms 刻度，会让 50 ms 最小间隔不准确）；`captured_at` 是 `time.time()` 的 Unix 秒；`cpu_percent` 用 `time.process_time()`。三者都可在构造时注入（测试用）。

---

## 3. 快速开始

```python
from vision_stream import AdaptiveScreenStream, VisionStreamConfig

# 1024 宽；idle 1fps / listening 5fps / acting 12fps；变化阈值 0.5；50ms 最小间隔；2.5s keyframe
stream = AdaptiveScreenStream(VisionStreamConfig(target_width=1024))
stream.start()                         # 阻塞到 mss 打开（失败抛 RuntimeError / ROI 非法抛 ValueError）

stream.set_mode("listening")           # 5 fps 采集；单调/静态画面只发变化 + keyframe
frame = stream.latest_frame()          # ScreenFrame | None，O(1)，不阻塞
if frame is not None:
    print(frame.sequence, frame.width, frame.height, len(frame.jpeg), frame.diff, frame.route)

stream.set_mode("acting")              # 12 fps 采集
# 闭环 acting 想「无论是否变化都连续送帧」：构造时加 always_send_routes=("acting",)
stream.request_keyframe()              # 让下一帧立刻编码（跳过节流与阈值，可在动作后调用）

stream.stop()                          # 幂等；返回 True 表示线程已在超时内退出
print(stream.stats().to_dict())        # JSON 友好的统计快照
```

常用变体：

```python
# 1) 回调推送（回调在独立线程；慢回调会丢旧帧而不是拖慢采集）
def on_frame(frame):
    loop.call_soon_threadsafe(queue.put_nowait, frame)   # 注意：engine 侧自己的队列也要有界/丢旧

stream = AdaptiveScreenStream(VisionStreamConfig(always_send_routes=("acting",)), on_frame=on_frame)

# 2) 同步迭代（单消费者；stop() 后会先排空队列再结束）
with AdaptiveScreenStream(VisionStreamConfig()) as stream:
    for frame in stream.frames():
        handle(frame)          # 你处理得慢时队列只保留最新 queue_size 帧，旧帧计入 frames_dropped

# 3) 只用最新帧 + 自己控速（推荐 agent 循环；不会产生 frames_dropped）
stream = AdaptiveScreenStream()
stream.start()
try:
    while running:
        frame = stream.latest_frame()
        if frame is not None and frame.sequence != last_seq:
            last_seq = frame.sequence
            handle(frame)
        time.sleep(0.02)
finally:
    stream.stop()

# 4) 只抓一个较小 ROI（主屏像素坐标 (left, top, width, height)，相对主屏左上角）
cfg = VisionStreamConfig(target_width=1024, roi=(800, 200, 1280, 800))
```

> 首次 `next_frame()`/`frames()` 才挂接推送消费者；若在挂接前已有帧，会立即收到**当前最新一帧**，随后按序接收新帧。`on_frame` 在 `start()` 时即挂接，因此不会漏掉首帧。

---

## 4. API 参考

### 4.1 `VisionStreamConfig`（frozen dataclass）

非法值在构造时抛 `ValueError`；`fps_for(mode)` 返回该路由采集帧率，未知路由抛 `ValueError`。

| 字段 | 默认 | 取值/校验 | 说明 |
|---|---:|---|---|
| `target_width` | `1024` | int，64..7680 | 编码帧宽度；源更宽才用 bilinear 缩小，**不放大**。基准覆盖 1024/1040/1280/1440 |
| `jpeg_quality` | `72` | int，1..100 | Pillow JPEG 质量；与 v1.10 默认观感一致 |
| `idle_fps` | `1.0` | (0, 120] | 空闲采集帧率 |
| `listening_fps` | `5.0` | (0, 120] | 听候采集帧率（架构目标 4–6） |
| `acting_fps` | `12.0` | (0, 120] | 动作采集帧率（架构目标 10–15） |
| `change_threshold` | `0.5` | 0..255 | 64×40 灰度缩略图的平均绝对亮度差 ≥ 阈值 → 送；`0.0` = 每次采集都算「变化」。v1.10 的 keepalive 口径是 1.0；实测静置桌面噪声约 0.03 量级 |
| `min_send_interval_s` | `0.05` | 0..60 | 两次编码帧之间的硬最小间隔（首帧与显式 `request_keyframe()` 例外）；`0.0` 关闭 |
| `keyframe_interval_s` | `2.5` | (0, 3600] | 距上一编码帧超过此值则即使画面不变也发 keyframe；替代 v1.10 的 2.5 s keepalive。idle 1 fps 时实际间隔约 3 s（下一个采集节拍才触发） |
| `always_send_routes` | `()` | `idle/listening/acting` 的子集 | 这些路由每次采集都送（仍受 `min_send_interval_s` 约束）。默认空 = 静止画面不重复编码；闭环 acting 可设 `("acting",)` |
| `thumbnail_size` | `(64, 40)` | 各 4..512 | 灰度缩略图尺寸；diff 分辨率。越小越省、对小变化越不敏感 |
| `roi` | `None` | `(left, top, width, height)` int 或 None | 主屏像素坐标 ROI（相对主屏左上角）；超出部分裁掉；完全不相交时 `start()` 抛 `ValueError`。设置后帧尺寸是裁剪后宽度、坐标是裁剪局部坐标 |
| `monitor_index` | `1` | int 1..64 | mss 显示器索引；mss 约定 0=所有屏并集、1=主屏 |
| `queue_size` | `1` | int 1..1024 | 推送 FIFO 容量；1 = 只保留最新待取帧 |
| `jpeg_optimize` | `False` | bool | Pillow `optimize=True` 略省字节但更耗 CPU；实时路径默认关 |
| `capture_backoff_s` | `0.25` | 0.01..10 | 抓屏失败后的重试等待 |

### 4.2 `ScreenFrame`（frozen dataclass；只有 `jpeg` 是大字段）

| 字段 | 类型 | 说明 |
|---|---|---|
| `jpeg` | `bytes` | 编码后的 JPEG；已缩放到 `target_width`（或源更窄时的原宽） |
| `width`, `height` | `int` | 实际 JPEG 像素尺寸（含 ROI 裁剪、不放大） |
| `captured_at` | `float` | 抓取开始时的 Unix 时间（`time.time()`） |
| `sequence` | `int` | 本会话内**编码帧**的 1 起递增序号（跳过的采集不占号） |
| `diff` | `float` | 相对「上一张已编码帧」的缩略图平均绝对亮度差；首帧为 `0.0`（原始值，未四舍五入） |
| `route` | `"idle" \| "listening" \| "acting"` | 抓取瞬间的模式 |
| `encode_ms` | `float` | 本帧 Pillow JPEG 编码耗时（毫秒） |
| `keyframe` | `bool` | 是否 keyframe（`first`/`force`/`keyframe` 为 True） |
| `reason` | `str` | 发送原因：`first` / `force` / `keyframe` / `change` / `continuous` |
| `capture_ms` | `float` | `source.grab()` 耗时（含 mss 抓取 + RGB 转换；毫秒） |

辅助：`frame.size_bytes`（`len(jpeg)`）；`frame.to_meta()` → 不含 JPEG 的 JSON 友好 dict（适合 WS `frame_meta`、日志、遥测）。

### 4.3 `StreamStats`（frozen dataclass；`stats()` 返回快照，`to_dict()` 可 `json.dumps`）

| 字段 | 说明 |
|---|---|
| `route`, `running` | 当前模式；采集线程是否存活 |
| `elapsed_s` | 会话墙钟时长（`start()` 到 `stop()`；运行中为到当前时刻） |
| `captures` | **成功 grab** 的次数（含之后被跳过或编码失败的帧） |
| `capture_errors` | grab 失败次数（grab 尝试数 = `captures + capture_errors`） |
| `encode_errors` | 缩放/缩略图（`last_error` 前缀 `prepare:`）或 JPEG 编码（`encode:`）失败次数 |
| `callback_errors` | `on_frame` 抛异常次数（`last_error` 前缀 `callback:`） |
| `frames_encoded` | 成功编码并发布的帧数 = `keyframes + change_frames + continuous_frames` |
| `frames_delivered` | 已通过推送通道交给 `next_frame`/`frames`/回调的帧数 |
| `frames_dropped` | 已挂接推送消费者后，因 FIFO 满被丢的最旧帧数（别名 `dropped`）；只轮询 `latest_frame()` 时恒为 0 |
| `keyframes` | `keyframe=True` 的编码帧数（**包含**首帧与 force 帧） |
| `change_frames` | `reason == "change"` 的帧数（diff 达阈值） |
| `continuous_frames` | `reason == "continuous"` 的帧数（`always_send_routes` 送来但 diff 未达阈值） |
| `forced_frames` | `reason == "force"` 的帧数（`request_keyframe()` 触发；是 `keyframes` 的子集） |
| `skipped_unchanged` | 采集了但 `reason == "unchanged"` 未编码的帧数 |
| `skipped_min_interval` | 因最小发送间隔被压掉的采集次数 |
| `capture_fps` | 成功 grab 次数 / `elapsed_s` |
| `fps` | 编码帧数 / `elapsed_s`（别名 `encoded` = `frames_encoded`） |
| `delivered_fps` | 推送交付帧数 / `elapsed_s` |
| `avg_jpeg_bytes`, `max_jpeg_bytes`, `total_jpeg_bytes` | 编码帧字节统计（avg 保留 1 位小数） |
| `avg_capture_ms`, `max_capture_ms` | `source.grab()` 耗时；分母为「进入决策阶段的成功采集数」（含被跳过/编码失败的帧，不含 grab 失败） |
| `avg_encode_ms`, `max_encode_ms` | JPEG 编码耗时；分母为 `frames_encoded` |
| `avg_frame_ms`, `max_frame_ms` | 单次采集从 grab 开始到「已编码可交付」或「判定跳过」的总处理耗时（含缩放/缩略图/diff/决策/编码）；**不含**排队与轮询等待；grab 失败不计入 |
| `cpu_time_s`, `cpu_percent` | `time.process_time()` 增量及 / `elapsed_s` × 100；**整个进程**（采集线程 + 回调线程 + 调用方），可超过 100%，不是单线程、不含 DWM/其他进程 |
| `queue_depth`, `latest_sequence`, `last_error` | 当前 FIFO 深度、最新已发布序号、最近一次错误字符串（成功不会清空；初始 None） |

统计口径/不变量（单测覆盖）：

- `frames_encoded == keyframes + change_frames + continuous_frames`；`forced_frames <= keyframes`。
- 推送消费者自 `start()` 起就挂接（`on_frame`）并在 `stop()` 后把队列排空时：`frames_encoded == frames_delivered + frames_dropped` 且 `queue_depth == 0`。
- 只轮询 `latest_frame()` 时：`frames_delivered == frames_dropped == queue_depth == 0`，`frames_encoded == latest_sequence`；丢帧发生在 engine 侧（跳过了哪些序号由调用方处理）。
- 晚挂接的推送消费者可能错过挂接前的帧，因此一般 `frames_delivered + frames_dropped <= frames_encoded`。
- `skipped_unchanged + skipped_min_interval` 是「采集了但没编码」的次数；`frames_encoded + skipped_* == captures - 编码失败相关计数`（编码/预处理失败不计入 encoded 也不计入 skipped）。

### 4.4 `FrameSender`（纯策略，无时钟/线程/图像依赖）

```python
sender = FrameSender(change_threshold=0.5, min_send_interval_s=0.05, keyframe_interval_s=2.5)
d = sender.decide(now=12.34, diff=0.8, force=False, continuous=False)
# SendDecision(send=True, reason="change", keyframe=False, elapsed_s=1.2)
if d.send:
    ... # 编码成功后
    sender.mark_sent(12.34)
```

`from_config(config)` 复制三个阈值；`reset()` 清空；`last_sent_at`、`sent_count` 只读属性。`decide()` 不修改状态，`mark_sent(now)` 只在编码成功后调用（编码失败不会推进 keyframe/间隔/参照帧）。判定顺序：

| 顺序 | 条件 | 结果 `send` / `reason` / `keyframe` |
|---:|---|---|
| 1 | `force=True`（`request_keyframe()`） | `True` / `force` / `True`（跳过所有门控；`elapsed_s` 为距上一帧秒数或 None） |
| 2 | 尚无已发送帧 | `True` / `first` / `True` |
| 3 | `elapsed < min_send_interval_s` | `False` / `min_interval` / `False` |
| 4 | `elapsed >= keyframe_interval_s` | `True` / `keyframe` / `True` |
| 5 | `diff >= change_threshold` | `True` / `change` / `False`（阈值是 `>=`；`change_threshold=0.0` 时恒真） |
| 6 | `continuous=True`（路由在 `always_send_routes` 中） | `True` / `continuous` / `False` |
| 7 | 其他 | `False` / `unchanged` / `False` |

> 最小间隔优先于 keyframe（若把 `min_send_interval_s` 配得比 `keyframe_interval_s` 还大，keyframe 也会被压到最小间隔之后）。首帧与 force 不受任何节流。`continuous` 要在「变化」之后判断，所以真正变化时 `reason` 记 `change`。

### 4.5 `AdaptiveScreenStream`

```python
AdaptiveScreenStream(
    config: VisionStreamConfig | None = None,      # None -> 默认配置
    *,
    source: CaptureSource | None = None,           # None -> MssCapture(config.monitor_index)
    on_frame: Callable[[ScreenFrame], Any] | None = None,
    clock=time.perf_counter,                       # 发送门控/等待用的单调秒
    wall_clock=time.time,                          # captured_at
    cpu_clock=time.process_time,                   # CPU 统计
)
```

| 成员 | 说明 |
|---|---|
| `start() -> None` | 打开 source 并启动采集；**阻塞到 source 打开完成**。已在运行 → `RuntimeError`；source 打开失败 → `RuntimeError`（`__cause__` 为原始异常）；ROI 完全在屏外 → `ValueError`；超过 10 s 未就绪 → `RuntimeError`。失败后线程/回调会被清理，可重试 |
| `stop(timeout=2.0) -> bool` | 幂等。置停止标志并唤醒采集线程，join 采集线程与回调线程（各最多等 `timeout`）。返回两者是否都已结束；超时返回 `False`（可再次调用）。**不要**在 `on_frame` 回调里阻塞等待 `stop()` |
| `set_mode(mode)` | `"idle" \| "listening" \| "acting"`；未知值 `ValueError`（原模式不变）。可 `start()` 前调用（决定首帧 `route` 与采集节奏）；唤醒等待中的采集线程，下一拍立即按新 fps 采；不重置 sender/keyframe 计时 |
| `request_keyframe()` | 请求下一帧无论 diff/间隔都编码；唤醒等待；请求被记住直到某帧**成功编码**（编码失败/启动前调用都不丢）；可随时调用 |
| `latest_frame() -> ScreenFrame \| None` | 最新已编码帧；O(1)、不阻塞、不计数丢帧 |
| `next_frame(timeout=None) -> ScreenFrame \| None` | 以 `timeout` 秒等待并弹出推送 FIFO 最旧帧；首次调用挂接消费者（并把当前最新帧立即给你）；超时/已停止且队列空 → `None`。单消费者 |
| `frames() -> Iterator[ScreenFrame]` | 反复 `next_frame()` 直到 `None`；`stop()` 后先排空队列再结束。单消费者；不要与 `on_frame` 或第二个迭代器混用 |
| `stats() -> StreamStats` | 一致快照（线程安全）；停止后仍可读最终统计 |
| `running` / `mode` / `monitor` / `region` | 只读属性：采集线程存活；当前模式；`MonitorInfo`（启动成功后非 None）；绝对抓取矩形 `(left, top, width, height)`（ROI 裁剪后） |
| `with AdaptiveScreenStream(...) as s:` | `__enter__` 调 `start()`，`__exit__` 调 `stop()` |

行为细节：

- `start()` 后再次 `start()` 抛 `RuntimeError`；`stop()` 后可再次 `start()`：新会话重置 `sequence`、计数、keyframe/sender 状态与最新帧，**保留当前 mode**；`capture_backoff_s` 等配置不变。
- 抓屏失败（`source.grab` 抛异常）：`capture_errors++`、`last_error`、按 `capture_backoff_s` 等待（可被 `stop()` 打断）后继续；流不会自行退出。
- 编码/预处理失败：`encode_errors++`、不推进 sender/参照帧/序号，下一帧重试（首帧失败后下一帧仍是 `first`）。`request_keyframe` 在编码失败后仍保持待发。
- 回调异常：`callback_errors++`、`last_error`，分发线程继续；不会回传给采集线程。
- 若 `stop()` 时队列还有帧，`next_frame()` 会先把它们交付完（回调线程同样先排空）；之后返回 `None`。

### 4.6 采集后端与编码助手

```python
class CaptureSource(Protocol):
    def open(self) -> MonitorInfo: ...
    def grab(self, region: tuple[int, int, int, int]) -> Image.Image: ...   # RGB 或可 convert 的 PIL Image
    def close(self) -> None: ...
```

- `MonitorInfo(left, top, width, height)`：显示器/源矩形（虚拟屏像素）。
- `MssCapture(monitor_index=1)`：真实实现。`open()` 用 `mss.MSS()`（兼容旧版回退 `mss.mss`，规避 10.2.0 的 `mss.mss` DeprecationWarning），取 `monitors[monitor_index]`；`grab(region)` 调 `sct.grab({...})` 后 `Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")`；所有 mss 调用都在采集线程（open/grab/close 都由该线程执行）；`close()` 幂等。
- 自定义 source：构造函数传 `source=...`，可做合成画面测试、加 instrumentation、或未来换 DXGI 抓屏实现。
- `encode_jpeg(image, quality=72, optimize=False) -> bytes`：Pillow JPEG 编码；RGBA 自动转 RGB。

---

## 5. 状态机

### 5.1 路由状态机（采集模式）

```
             set_mode("listening")                set_mode("acting")
   ┌────────┐ ─────────────────────▶ ┌───────────┐ ─────────────────▶ ┌─────────┐
   │  idle  │                        │ listening │                    │ acting  │
   │ 1.0fps │ ◀───────────────────── │  5.0fps   │ ◀───────────────── │ 12.0fps │
   └────────┘   set_mode("idle")     └───────────┘   set_mode("idle")  └─────────┘
        ▲                                  │  ▲                              │
        └──────────── set_mode("acting") ──┘  └──────── set_mode("acting") ──┘
                    （任意路由间可直接切换；上面的环形只是常见路径）
```

- 路由只决定：**采集节拍 fps**、`ScreenFrame.route`、是否属于 `always_send_routes`（连续送帧）。
- 切换不会重置 `FrameSender`：keyframe 计时、最小发送间隔、参照缩略图都跨模式延续（避免切模式造成额外全量帧或漏变化）；`request_keyframe()` 可显式强制下一帧。
- `set_mode()` 会 `wakeup` 采集线程：从 idle 切到 acting 时无需等完剩余 1 s。若切换发生在一次抓取/编码进行中，当前帧仍按它抓取时的 route 记录，下一拍按新 fps。
- 默认 `always_send_routes=()`：**任何路由**静止时都只发首帧+keyframe；此时 `acting` 只是「采集更快、检测更密」。要让闭环 acting 每拍都发，构造时设 `always_send_routes=("acting",)`；`listening` 仍按变化/keyframe 发（也可加入，但不推荐浪费带宽）。`idle` 不建议加入。
- 引擎推荐的 phase → route 映射见 §8.2。

### 5.2 采集线程生命周期

```
  NEW/STOPPED ──start()──▶ OPENING ──open+ROI ok──▶ RUNNING ──stop()/唤醒──▶ STOPPING ──join──▶ STOPPED
                             │                                                                  ▲
                             ├─ open 失败 ─▶ start() 抛 RuntimeError（线程清理，回到 STOPPED）  │
                             ├─ ROI 非法 ─▶ start() 抛 ValueError（source 已 close）             │
                             └─ 10s 未就绪 ─▶ start() 抛 RuntimeError（可再 stop() 清理）        │
  STOPPED ──start()──▶ 新会话 OPENING（sequence/统计/sender/最新帧重置，mode 保留）──────────────┘
```

- `running` 仅在采集线程存活时为 True；`stats().running` 同理。
- `STOPPING` 期间采集线程会做完当前这次 grab/encode（在 grab 后也会检查停止标志提前跳出），`finally` 里 close source、写 `_ended_*`、置 `closed` 并唤醒等待者。
- `next_frame()`：`queue` 非空 → 交付；否则 `closed` → `None`；否则按 `timeout` 等待。`stop()` 之后的 `next_frame()` 先排空再 `None`。

### 5.3 单帧决策流程

```mermaid
flowchart TD
    A[采集节拍到] --> B[source.grab region]
    B -- 异常 --> B1[capture_errors++ / last_error / 等待 backoff / 重试]
    B -- 成功 --> C[缩小到 target_width + 生成 64×40 灰度缩略图]
    C -- 异常 --> C1[encode_errors++ / last_error / 不推进状态]
    C --> D[diff = mean abs thumb 与 ref_thumb 差]
    D --> E{FrameSender.decide}
    E -- 跳过 unchanged / min_interval --> E1[skipped_*++ / 不编码 / 下一拍]
    E -- first / force / keyframe / change / continuous --> F[encode_jpeg]
    F -- 异常 --> F1[encode_errors++ / 不更新 ref 与 sender / 下一拍重试]
    F -- 成功 --> G[sequence++ / ScreenFrame / mark_sent / ref=thumb / latest=frame]
    G --> H{已挂接推送消费者?}
    H -- 否 --> I[只更新 latest 槽]
    H -- 是 --> J[FIFO 追加; 超 queue_size 丢最旧并 frames_dropped++]
    I --> K[节拍等待]
    J --> K
```

关键语义：

- **参照帧是「上一张已编码帧」**，不是上一拍采集。缓慢漂移（每拍只变 6，阈值 20）会累积到 24 才发送一次，然后参照重置；不会永远卡在阈值下，也不会每拍重复编码。单测 `test_slow_drift_accumulates_until_threshold_then_resets_reference` 覆盖。
- `first` / `force` / `keyframe` 帧都会更新参照缩略图；编码失败不更新。
- 跳过的采集只增加 `captures` 与 `skipped_*`，不占 `sequence`。

### 5.4 投递与背压

| 通道 | 语义 | 慢消费者时 |
|---|---|---|
| `latest_frame()` | 单槽覆盖；永远只保留最新编码帧 | 无背压；旧帧自然被覆盖；不记 `frames_dropped` |
| `next_frame()` / `frames()` | 首次调用挂接；FIFO 最多 `queue_size`（默认 1） | 队列满 → 丢最旧，`frames_dropped++`；采集线程从不等待 |
| `on_frame` | `start()` 即挂接；独立分发线程；顺序调用 | 回调耗时 > 帧间隔 → 同上丢旧帧；慢回调不会拉长采集节拍 |
| 晚挂接 | 首次 `next_frame()` 时若已有 `latest`，先交付它 | 挂接前的历史帧不会补发 |

- 不要同时用 `on_frame` 与 `next_frame()`/`frames()`（它们争抢同一 FIFO，帧会被分走）；不要多个 `frames()` 迭代器同时消费。需要多个消费者时，用 `on_frame` 在回调里分发到各自队列，或各自轮询 `latest_frame()`。
- 关键指标 `frames_dropped` 只反映**推送通道**的丢弃。engine 若用 `latest_frame()` 轮询并跳序号，丢帧由 engine 自己观测（`frame.sequence` 不连续）。
- 队列只在消费者挂接后才开始入队；纯 `latest_frame()` 用法不会产生「无消费者所以全部丢弃」的假象。

---

## 6. 调参建议

| 诉求 | 建议 |
|---|---|
| 默认 / 兼容 v1.10 的 1024×640 输入 | `target_width=1024, jpeg_quality=72`（v1.10 `ScreenGrabber` 默认 max_width=1024、quality=72） |
| 小字/密集 UI 的 grounding 精度不够 | 先升到 1280（带宽 +46%）或 1440（+89%）；务必用 `eval/` 实测 grounding 命中与模型时延，不要只看「更清楚」；grounding 若走本地快眼，可直接用原图/ROI，不必依赖给慢脑的帧宽 |
| 只想在画面变化时送模型 | 默认 `always_send_routes=()`（首帧+变化+keyframe）；约 2.5 s 保活 |
| 闭环 acting 需要连续视觉反馈 | `always_send_routes=("acting",)`；或 `("listening","acting")`（不推荐，listening 变化少时纯浪费）；仍可把 `min_send_interval_s` 设 0.05–0.11 控速 |
| 打字/勾选/hover 等小范围变化也要立刻触发 | 降 `change_threshold` 到 0.15–0.25，或 `thumbnail_size=(96,60)`（更敏感但略贵），或 acting 直接 continuous；0.5 对整屏平均差来说只对窗口/滚动/视频级变化敏感 |
| 只关心窗口切换/大变化 | `change_threshold=1.0`（v1.10 口径，省编码） |
| 想给模型限到 ~8–10 fps | 模块 `acting_fps=12` 保持采集，`min_send_interval_s=0.10`（约 10 fps）或 0.125（8 fps）；或在 engine 侧用第二个 `FrameSender` 决定「转发到模型」的节奏 |
| 省 CPU | 静止/思考时用 `idle`/`listening` 而不是 acting：实测 acting 12 fps 采集即使不编码也要 ~41–51% 进程 CPU；idle 1 fps 仅 ~3.4–4.3%。编码只占 1–3 ms/帧 |
| 生成超大帧 / 内存顾虑 | `queue_size=1` 默认；只用 `latest_frame()`；`on_frame` 回调必须快速返回/转投有界队列 |
| 抓屏偶发失败 | `capture_backoff_s` 默认 0.25 s；失败计数/错误在 `stats()`；流不会退出 |
| 只关心主屏某区域（如游戏窗口/应用区） | `roi=(left, top, width, height)`；注意模型坐标是 ROI 局部坐标，engine 需加回 ROI 偏移再映射屏幕坐标；默认 None 无影响 |
| JPEG 质量/带宽 | 本次基准只测 quality=72；`benchmark.py --quality 60` 可重测；降低 quality 会减小字节但可能影响小字识别，需用 eval 验证 |

> 实测桌面变化噪声（2560×1600，64×40 缩略图均值差）约 0.03，因此 0.5 阈值在基准里没有因光标闪烁/时钟误触发；1280/1440 的 adaptive 变化帧来自真实窗口内容变化（其他 agent 的窗口/界面更新）。

---

## 7. 实测基准（真实主屏）

完整数据：[`experiments/vision_stream/results/benchmark.json`](../experiments/vision_stream/results/benchmark.json)（21 个 cell，无截图）；表格由脚本生成：[`benchmark_tables.md`](../experiments/vision_stream/results/benchmark_tables.md)；干净的逐格摘要：[`benchmark_summary.txt`](../experiments/vision_stream/results/benchmark_summary.txt)（当时 PowerShell 控制台重定向把中文日志编码弄乱了，已删除原始日志，并从 UTF-8 JSON 重新生成摘要）。

### 7.1 环境与方法

| 项 | 值 |
|---|---|
| 时间 | 2026-12-17T12:52:29+08:00（单轮，约 4 分钟） |
| 机器 | Windows 11（`Windows-11-10.0.26300-SP0`），16 逻辑 CPU，`Intel64 Family 6 Model 186 Stepping 2, GenuineIntel` |
| 主屏 | 2560×1600 @ (0,0)，mss 主屏 `monitors[1]`；同时存在虚拟并集 monitor[0]（同尺寸） |
| 运行时 | Python 3.12.14，Pillow 13.0.0，numpy 2.5.5，mss 10.2.0；项目 venv `luozi\.venv` |
| 配置 | `target_width ∈ {1024, 1280, 1440}`，`jpeg_quality=72`；其余默认（idle 1 / listening 5 / acting 12，阈值 0.5，最小间隔 50 ms，keyframe 2.5 s，`always_send_routes=()`，64×40 缩略图） |
| 套件 A `adaptive` | 真实桌面、默认策略，12 s/cell × 3 宽 × 3 模式 = 9 格。桌面近乎静止（浅色 UI）：只发首帧 + keyframe + 少量真实变化帧 |
| 套件 B `saturated` | 真实桌面，`change_threshold=0`、`min_send_interval_s=0`、`always_send_routes` 全开（每拍都编码），目标 1/5/12 fps，10 s/cell × 9 格。用来测「若画面一直变」时各目标帧率的成本 |
| 套件 C `ceiling` | acting 路由目标 30 fps，每拍都编码，10 s/宽 × 3 格。测真实可达吞吐上限（不是要求业务跑 30 fps） |
| 预热 | 正式前 1 s 未记录的 acting always-send 运行（不计入表） |
| 采集方式 | 主线程每 20 ms 轮询 `latest_frame()`，记录新 `sequence` 的观测延迟；**不挂推送消费者**（所以 `frames_dropped` 全 0 只表示未用推送队列，不代表模型侧不丢帧） |
| CPU | `time.process_time()` 增量 / 墙钟 × 100，**整个 benchmark 进程**（采集线程 + Pillow + 轮询主线程）；不含 DWM/浏览器/其他进程；本环境无 psutil，未安装新包 |
| 观测延迟 | 轮询时刻 `time.time()` − `frame.captured_at`；含抓屏+缩放+diff+编码+队列+最多约 20 ms 轮询等待；**不含**模型/网络/`coordinate_grid_jpeg`/base64/WS |
| 字节 | 只统计 JPEG 字节；不含 WebSocket/JSON/base64 开销 |
| 内容 | 真实屏幕（其他 agent 可能同时开窗/改 UI）。主要是浅色近静态桌面 → JPEG 偏小，**属于偏乐观的字节估计**；换壁纸/视频/深色密集内容会更大 |
| 完整性 | 21 格全部 `stopped_cleanly=True`；`capture_errors = encode_errors = callback_errors = 0`；`last_error=None`；`frames_dropped=0`（未挂推送消费者）；观测序列无中间缺口（`sequence_gaps=0`；有 2 格因最后一帧正好在截止时发布，观测数比编码数少 1：118/119、177/178） |

真实主屏、无合成刺激：桌面上的任何变化都来自当时真实窗口。基准脚本不保存任何截图/JPEG；`results/` 里只有聚合统计和 JSON。

### 7.2 套件 A：adaptive（默认策略；桌面近乎静止）

| 模式 | 目标宽 | 目标 fps | 采集 fps | 发送 fps | 编码帧 (关键帧/变化/连续) | 平均 KB | 最大 KB | 采集 ms | 编码 ms | 处理 ms 平均/最大 | 观测延迟 ms 平均/p95/最大 | CPU % | 丢帧 |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---|---|---:|---:|
| idle | 1024 | 1 | 1.00 | 0.33 | 4 (4/0/0) | 60.4 | 60.5 | 36.6 | 1.3 | 51.4/64.7 | 56.6/68.9/70.3 | 3.4 | 0 |
| listening | 1024 | 5 | 5.00 | 0.42 | 5 (5/0/0) | 59.7 | 59.9 | 37.1 | 1.3 | 51.9/77.0 | 57.7/62.2/62.3 | 17.7 | 0 |
| acting | 1024 | 12 | 11.91 | 0.58 | 7 (5/2/0) | 59.9 | 60.8 | 36.5 | 1.3 | 51.2/63.6 | 59.2/67.2/68.5 | 41.4 | 0 |
| idle | 1280 | 1 | 1.00 | 0.33 | 4 (4/0/0) | 87.9 | 87.9 | 38.5 | 2.0 | 57.1/64.2 | 67.6/75.8/76.0 | 4.0 | 0 |
| listening | 1280 | 5 | 5.00 | 0.67 | 8 (3/5/0) | 91.2 | 95.7 | 37.5 | 2.0 | 55.5/69.8 | 67.6/79.0/81.3 | 19.4 | 0 |
| acting | 1280 | 12 | 11.92 | 0.42 | 5 (5/0/0) | 88.3 | 88.9 | 36.2 | 2.0 | 53.8/66.5 | 62.9/70.7/71.4 | 45.6 | 0 |
| idle | 1440 | 1 | 1.00 | 0.33 | 4 (4/0/0) | 111.7 | 111.8 | 39.1 | 2.6 | 61.1/84.3 | 79.3/98.0/101.0 | 4.3 | 0 |
| listening | 1440 | 5 | 5.00 | 0.67 | 8 (3/5/0) | 122.6 | 127.1 | 39.7 | 2.8 | 61.9/90.1 | 68.2/79.6/81.6 | 22.5 | 0 |
| acting | 1440 | 12 | 11.91 | 0.58 | 7 (5/2/0) | 115.0 | 125.9 | 36.8 | 2.8 | 56.9/91.6 | 70.9/75.4/75.8 | 51.0 | 0 |

> 注：idle 1 fps + keyframe 2.5 s 时，keyframe 实际落在约 3 / 6 / 9 s 的采集节拍上（首帧 + 3 个 keyframe = 4 帧），这是 2.5 s 到期与 1 s 采集节拍相位差造成的预期结果。

读法：

- **目标采集帧率全部命中**：1.00 / 5.00 / 11.91–11.92（acting 达目标的 99.2%）。
- **静止桌面几乎不编码**：12 s 内仅 4–8 帧（0.33–0.67 fps），其中大部分是 keyframe；`listening` 在 1280/1440 各有 5 个 `change` 帧，`acting` 1024/1440 各 2 个 `change` 帧——这是当时桌面上其他窗口真实变化触发的，说明变化门控在工作。
- **CPU 主要花在采集而不是编码**：acting 11.9 fps 采集、12 s 只编码 5–7 帧，仍耗 41–51% 进程 CPU（抓屏 36–37 ms/次 + 缩放/缩略图/diff）；idle 1 fps 仅 3.4–4.3%，listening 5 fps 为 17.7–22.5%。所以「省 CPU」靠降低采集 fps，而不是靠跳过 JPEG 编码。
- 观测延迟均值 56.6–79.3 ms（p95 最高 98.0 ms，1440 idle 首帧）；处理耗时均值 51–62 ms，其余主要是 ≤20 ms 轮询等待与线程调度。

### 7.3 套件 B：saturated（每帧都编码；目标 1/5/12 fps）

| 模式 | 目标宽 | 目标 fps | 采集 fps | 发送 fps | 编码帧 (关键帧/变化/连续) | 平均 KB | 最大 KB | 采集 ms | 编码 ms | 处理 ms 平均/最大 | 观测延迟 ms 平均/p95/最大 | CPU % | 丢帧 |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---|---|---:|---:|
| idle | 1024 | 1 | 1.00 | 1.00 | 10 (1/9/0) | 60.5 | 61.3 | 37.2 | 1.2 | 53.1/63.5 | 61.8/75.9/78.8 | 4.5 | 0 |
| listening | 1024 | 5 | 5.00 | 5.00 | 50 (1/49/0) | 61.9 | 68.5 | 38.7 | 1.3 | 55.0/88.1 | 64.6/82.3/93.9 | 20.0 | 0 |
| acting | 1024 | 12 | 11.90 | 11.90 | 119 (1/118/0) | 60.9 | 68.7 | 36.7 | 1.4 | 52.8/85.1 | 61.9/76.2/94.4 | 42.5 | 0 |
| idle | 1280 | 1 | 1.00 | 1.00 | 10 (1/9/0) | 89.0 | 89.9 | 38.4 | 2.1 | 58.8/65.5 | 63.2/72.5/77.8 | 5.2 | 0 |
| listening | 1280 | 5 | 5.00 | 5.00 | 50 (1/49/0) | 88.1 | 88.2 | 36.3 | 2.0 | 56.4/78.3 | 64.0/77.0/89.8 | 20.2 | 0 |
| acting | 1280 | 12 | 11.90 | 11.90 | 119 (1/118/0) | 88.7 | 89.2 | 35.6 | 1.9 | 55.0/70.9 | 64.2/74.8/79.5 | 45.9 | 0 |
| idle | 1440 | 1 | 1.00 | 1.00 | 10 (1/9/0) | 112.7 | 113.9 | 36.9 | 2.4 | 58.9/67.2 | 67.0/80.1/80.8 | 4.8 | 0 |
| listening | 1440 | 5 | 5.00 | 5.00 | 50 (1/49/0) | 111.5 | 111.8 | 37.2 | 2.5 | 59.3/72.9 | 67.8/80.1/85.1 | 21.1 | 0 |
| acting | 1440 | 12 | 11.90 | 11.90 | 119 (1/118/0) | 115.3 | 126.4 | 38.3 | 2.7 | 61.8/91.8 | 69.5/82.5/104.7 | 54.2 | 0 |

读法：

- 每拍都编码时，**三个宽度在 12 fps 目标下都达到 11.90 fps**（10 s 内 119 帧；丢帧 0），说明 12 fps 连续发送在当前机器/桌面内容下可行且有吞吐余量。
- 字节/帧：**约 60.9 / 88.7 / 115.3 KB（1024 / 1280 / 1440）**；最大值 68.7 / 89.2 / 126.4 KB。1280 比 1024 平均 +45.7%，1440 比 1024 +89.3%（面积比 1.56× / 1.98×；JPEG 字节增长略低于面积）。
- acting 12 fps 的 CPU：**42.5% / 45.9% / 54.2%**（整进程）；平均处理耗时 52.8 / 55.0 / 61.8 ms，最大 85.1 / 70.9 / 91.8 ms（偶发抖动）。
- listening 5 fps：CPU 20.0–21.1%；idle 1 fps：4.5–5.2%。编码耗时仅 1.2–2.7 ms/帧。

### 7.4 套件 C：ceiling（acting 目标 30 fps，每帧都编码；吞吐上限）

| 模式 | 目标宽 | 目标 fps | 采集 fps | 发送 fps | 编码帧 (关键帧/变化/连续) | 平均 KB | 最大 KB | 采集 ms | 编码 ms | 处理 ms 平均/最大 | 观测延迟 ms 平均/p95/最大 | CPU % | 丢帧 |
|---|---:|---:|---:|---:|---|---:|---:|---:|---:|---|---|---:|---:|
| acting | 1024 | 30 | 19.49 | 19.49 | 195 (1/194/0) | 60.3 | 60.5 | 35.3 | 1.2 | 51.1/71.0 | 59.6/70.8/89.0 | 69.3 | 0 |
| acting | 1280 | 30 | 17.79 | 17.79 | 178 (1/177/0) | 89.0 | 89.8 | 36.1 | 2.1 | 56.2/84.0 | 65.5/77.0/87.5 | 71.7 | 0 |
| acting | 1440 | 30 | 15.80 | 15.80 | 158 (1/157/0) | 112.9 | 115.7 | 38.9 | 2.9 | 63.0/109.9 | 70.7/102.6/113.9 | 71.7 | 0 |

读法：

- 这台机器（2560×1600 主屏、单线程采集）真实吞吐上限约 **19.5 fps @1024、17.8 fps @1280、15.8 fps @1440**（此时每拍都编码+每拍都发，无变化门控）。相对 12 fps 目标，余量约 **1.6× / 1.5× / 1.3×**；1440 余量最小，其他进程抢占 CPU 时更容易掉到 12 以下。
- 上限由**单帧墙钟耗时**（处理均值 51.1 / 56.2 / 63.0 ms）决定，不是纯 CPU 跑满：进程 CPU ≈ 70%（抓屏调用里包含等待 DWM/合成器的时间）。按每帧 CPU 估算约 35.6 / 40.3 / 45.4 ms。
- 成本拆解（acting 12 fps saturated，均值）：采集（mss grab + `Image.frombytes`）36–39 ms + 缩放/缩略图/diff 约 15 / 18 / 21 ms + JPEG 1.2–2.7 ms ≈ 51–62 ms 处理。**JPEG 编码只占 ~2–5%**；字节和部分 CPU 随 target_width 增长，而抓屏成本与 target_width 无关（始终全屏 2560×1600）。

### 7.5 带宽预算与选型

以 acting 12 fps、每帧都发（saturated acting）的平均字节估算，仅图像负载（不含 JSON/WS 帧头；base64 按 ×4/3 计）：

| target_width | 编码尺寸（2560×1600 →） | 平均 KB/帧 | 原始速率 | base64 后速率 | 约合 |
|---:|---|---:|---:|---:|---:|
| 1024 | 1024×640 | 60.9 KB | 724.7 KiB/s（0.71 MiB/s） | 0.94 MiB/s | **≈ 7.9 Mbit/s** |
| 1280 | 1280×800 | 88.7 KB | 1054.9 KiB/s（1.03 MiB/s） | 1.37 MiB/s | **≈ 11.5 Mbit/s** |
| 1440 | 1440×900 | 115.3 KB | 1372.6 KiB/s（1.34 MiB/s） | 1.79 MiB/s | **≈ 15.0 Mbit/s** |

（本次桌面内容偏浅色、近静态，字节偏乐观；复杂画面/深色视频会更高。`coordinate_grid_jpeg` 会再解码并重编码为 quality=74，其额外 CPU 与字节未计入上表，见 §10。）

选型建议：

1. **默认 1024**：与 v1.10 模型输入/坐标网格口径一致；约 61 KB/帧、0.71 MiB/s 原始、~7.9 Mbit/s base64；12 fps 时 CPU ~42%，余量 1.6×。配合 `always_send_routes=("acting",)` 时最平衡。
2. **1280**：字节/带宽比 1024 高约 46%（~11.5 Mbit/s base64），CPU +3.4 个百分点；只有 eval 证明小字/图标 grounding 明显受益时再升。
3. **1440**：字节比 1024 高约 89%（~15.0 Mbit/s base64），CPU +11.7 个百分点，余量仅 1.3×；对上行带宽、Qwen 接收和本机抖动都最敏感。除非有明确精度收益，不建议作为默认。
4. **发模型的节奏不要直接等于采集节奏**：参考 `experiments/QWEN_FRAME_RATE_PROBE.md`：10 fps 图像追加在协议层无 error，但未验证视觉准确率/Token/时延，建议从 4–8 fps 起步。建议模块 acting 采集 12 fps（`always_send_routes=("acting",)` 时全发），engine 侧对模型转发用 `min_send_interval_s` 或独立 `FrameSender` 限到 8–10 fps；UI 预览 ≤2 fps。
5. **CPU 预算**：若本机还要跑本地 grounding 模型（RTX 4050 6GB / 16GB RAM），全程 acting 12 fps 的 ~42–54% CPU 并不低；静止/思考阶段保持 `listening`（~20%）或 `idle`（~4%），只有 `executing`/`planning` 阶段切 `acting`。阶段映射见 §8.2。

### 7.6 可信度与限制

- 单轮、共享桌面、约 4 分钟；其他 agent/窗口活动会带来实际变化与抖动（例如 adaptive 的 `change` 帧、偶发最大耗时）。不同时间重跑会有 ±若干 % 的 CPU/时延波动；**调参或换机器后应重跑**。
- CPU% 是整进程口径（含 20 ms 轮询主线程的 Python 开销），不是采集线程单独 CPU，也不含 DWM/解码器/其他进程；`time.process_time()` 在 Windows 上包含用户+内核态。没有 psutil，未安装新包。
- 字节数依赖屏幕内容；本次是真实桌面的浅色 UI，不是视频/游戏/深色复杂界面，**字节与带宽估计偏乐观**。quality 只测了 72。
- 观测延迟包含轮询等待（≤~20 ms）与线程调度；不含 `coordinate_grid_jpeg`、base64、WebSocket/网络、Qwen 推理/排队。
- 只验证了**主屏 2560×1600、mss 10.2.0、Windows 11、Python 3.12.14、Pillow 13.0.0**；其他 DPI/多屏/ROI 场景未基准。吞吐上限与屏幕分辨率/桌面合成器/机器负载强相关。

---

## 8. 接到 `engine.py` 的建议（本次未改 engine）

以下基于 v1.10 `engine.py` 的现状（行号为本次阅读时的位置）。目标：用 `AdaptiveScreenStream` 替换 `_screen_loop` 的 1 fps 同步抓取；**保留** Qwen 协议门控、音频流与 UI 广播。

### 8.1 现状对照

| 位置 | v1.10 现状 | 建议 |
|---|---|---|
| `engine.py:74` | `self._screen = ScreenGrabber()` | 换成一个会话级 `self._vision = AdaptiveScreenStream(VisionStreamConfig(...))`；`_push_fresh_frame`（`engine.py:902-933`，一次性刷新）仍可用 `ScreenGrabber`，后续再迁 |
| `engine.py:418-475` `_screen_loop` | 每 1 s `await asyncio.to_thread(self._screen.grab)`；每帧都 base64 广播给 UI；仅 `phase == "listening"` 且 `_audio_ready`/`_can_send_image` 时送模型，条件是 `diff > 1.0 or keepalive 2.5 s` | 删除 1 fps 循环，改为 `_vision_loop`：轮询 `latest_frame()`（~15–20 ms）或 `on_frame` 入有界队列；send 决策交给 `FrameSender`/`always_send_routes`，engine 只保留「是否转发给模型」的门控 |
| `engine.py:447-462` | 音频先于图像：先 `await self.qwen.send_audio(b"\x00\x00"*480)` 再 `send_frame(coordinate_grid_jpeg(...))`；`input_audio_buffer.committed` 后 `_can_send_image=False` | **原样保留**。模块不感知 Qwen 协议；`_can_send_image` 仍由 engine 的音频循环重新置 True（`engine.py:406`） |
| `engine.py:434-443` | 每次采集都 `base64.b64encode` 并广播 `frame`（含完整 JPEG） | **预览限流**：12 fps × ~60–115 KB base64（约 1–1.8 MiB/s）会压 WebSocket/悬浮窗；预览建议 ≤2 fps 或仅 keyframe/变化时发，模型路径不受影响；`frame_meta` 可每帧发（或同样限流） |
| `engine.py:119-140` `status()` | `framesCaptured/framesSent` 等 | 增加 `"vision": self._vision.stats().to_dict()`；`framesSent` 继续按 model send 计数；`framesCaptured` 可用 `stats.frames_encoded` 或保持 engine 侧消费计数（overlay 兼容） |
| `engine.py:331-346` `_cleanup` | 停音频、取消任务、关 qwen | 在取消任务后 `await asyncio.to_thread(self._vision.stop)`（默认 join 2 s，放线程里避免阻塞事件循环） |
| `engine.py:317` / `_last_model_frame_ts` | v1.10 的 2.5 s keepalive 时间戳 | 由 `FrameSender.keyframe_interval_s` 接管；engine 若保留转发节流可另用 `FrameSender` |
| `engine.py:302` 等计数器 | `frames_captured/frames_sent` | 保持对外字段名不变；统计来源可改为 `stream.stats()` + engine 自己的「已转发模型」计数 |

### 8.2 phase → route 映射（建议）

| engine phase | 建议 route | 理由 |
|---|---|---|
| `idle`、`stopped`、`error`、连接断开 | `idle`（1 fps） | 省 CPU；只有 keyframe/大变化才编码 |
| `connecting` | `idle` | 连接建立前无需高频采集 |
| `listening` | `listening`（5 fps） | 用户说话、等待指令；变化门控 + keyframe |
| `thinking`、`speaking` | `listening`（5 fps） | 等模型/播报阶段屏幕通常静止；保持 5 fps 以便变化可被捕捉，但不值得 12 fps |
| `planning`、`executing` | `acting`（12 fps） | 模型在规划/执行动作；闭环需要最密视觉反馈。建议 `always_send_routes=("acting",)` 或至少 12 fps 变化检测 |
| 动作完成、准备验证/截图 | `acting` + `request_keyframe()` | 保证验证看到最新画面（尤其默认变化门控时） |

实现上建议把散落的 `self.phase = "..."`（v1.10 在 86/230/241/273/328/349/506/513/522/545/580/611/768 等处）统一收敛到 `_set_phase(new)`，里面调用 `self._vision.set_mode(...)` 并 `await self._status()`；避免漏改某一处导致模式不跟随。若暂不重构，至少在关键转换（开始监听、开始 planning、开始 executing、回 listening/idle）处调用同步函数。

### 8.3 推荐的 engine 消费循环（示意，未写入 engine）

**方案 1：轮询 `latest_frame()`（推荐，最简单、天然只保留最新）**

```python
# engine.py —— 建议改动示意（本次未修改）
import base64
from vision_stream import AdaptiveScreenStream, VisionStreamConfig, FrameSender

# __init__: 替换 self._screen = ScreenGrabber()
self._vision = AdaptiveScreenStream(
    VisionStreamConfig(
        target_width=1024,
        # 闭环 acting 连续送帧；若严格「静止不重复编码」则留默认 ()
        always_send_routes=("acting",),
        # 想让模块自身把编码上限压到 ~9 fps：min_send_interval_s=0.11,
    )
)
self._vision_last_seq = 0

# start_session / _run 里、连接建立后：
await asyncio.to_thread(self._vision.start)
monitor = self._vision.monitor
if monitor is not None:
    self.executor.set_monitor(monitor.left, monitor.top, monitor.width, monitor.height)
self._tasks.add(asyncio.create_task(self._vision_loop()))

async def _vision_loop(self) -> None:
    """消费者：只读最新帧；不阻塞采集线程；UI 预览限流；模型发送保留 v1.10 门控。"""
    last_seq = 0
    last_preview_ts = 0.0
    while self._running:
        frame = self._vision.latest_frame()
        if frame is None or frame.sequence == last_seq:
            await asyncio.sleep(0.015)        # ~15 ms 轮询，远小于 83 ms 帧间隔
            continue
        last_seq = frame.sequence
        ts = frame.captured_at

        # (a) UI 预览：≤ ~2 fps，避免 12 fps × base64 JPEG 压垮 WebSocket/overlay
        if ts - last_preview_ts >= 0.5:
            last_preview_ts = ts
            self.last_frame_b64 = base64.b64encode(frame.jpeg).decode("ascii")
            self.last_frame_w, self.last_frame_h, self.last_frame_ts = frame.width, frame.height, ts
            self.last_frame_was_sent = False
            await self.broadcast({
                "type": "frame", "jpeg": self.last_frame_b64,
                "width": frame.width, "height": frame.height, "ts": ts,
                "diff": round(frame.diff, 2), "route": frame.route,
            })

        # (b) 送模型：保留 audio-before-image、_audio_ready、_can_send_image（commit 后失效）规则
        if (
            self._audio_ready.is_set() and self._can_send_image
            and self.qwen is not None
            and self.phase in {"listening", "thinking", "planning", "executing", "speaking"}
        ):
            jpeg = await asyncio.to_thread(coordinate_grid_jpeg, frame.jpeg, self._pointer_pixel)
            await self.qwen.send_audio(b"\x00\x00" * 480)   # 先补极小静音，满足/复位 Qwen 图像前置条件
            await self.qwen.send_frame(jpeg)
            self.frames_sent += 1
            self._last_model_frame_ts = ts
            self.last_frame_was_sent = True

        await self.broadcast({
            "type": "frame_meta", "width": frame.width, "height": frame.height,
            "ts": ts, "sent": self.last_frame_was_sent, "route": frame.route,
        })
        await self._status()

# _cleanup()：取消 _vision_loop 等任务后
await asyncio.to_thread(self._vision.stop)
```

**方案 2：`on_frame` + 有界 asyncio 队列 + 独立发送任务**

适合希望把「采集/编码」与「模型发送」彻底解耦的场景，尤其当 `qwen.send_frame` 偶尔变慢时：

```python
self._vision_q: asyncio.Queue = asyncio.Queue(maxsize=2)   # 有界：慢则丢最旧
self.vision_dropped = 0
# 在事件循环线程里创建 stream 之前：self._loop = asyncio.get_running_loop()

def _on_frame(self, frame):                 # 回调线程：只做线程安全转投，绝不 await
    self._loop.call_soon_threadsafe(self._enqueue_vision_frame, frame)

def _enqueue_vision_frame(self, frame):     # 事件循环线程：有界 drop-oldest
    try:
        self._vision_q.put_nowait(frame)
    except asyncio.QueueFull:
        try:
            self._vision_q.get_nowait()     # 丢最旧
            self.vision_dropped += 1
        except asyncio.QueueEmpty:
            pass
        self._vision_q.put_nowait(frame)

async def _vision_send_loop(self):          # 独立任务：串行 await 网络发送
    while self._running:
        frame = await self._vision_q.get()
        ...  # 与方案 1 的 (a) 预览限流 / (b) 模型门控相同
```

不推荐在 `on_frame` 回调里直接 `await` 网络发送；也不要把无界队列接到 12 fps 生产者后面。无论方案 1/2，**编码/采集线程都不应被网络阻塞**。

### 8.4 其它注意点

- **`coordinate_grid_jpeg` 成本未计入基准**：它每条送模型的帧都要 `Image.open`、绘制、再以 quality=74 重编码；12 fps 下是额外 CPU/字节。建议集成后单独测量；必要时：只对模型帧做网格（现状如此）、或缓存固定网格层/仅光标变化时重绘、或评估直接发无网格 JPEG + 坐标归一化提示。坐标网格/`_pointer_pixel` 语义与 ROI 相关：若配置了 `roi`，`ScreenFrame` 是 ROI 局部坐标，engine 的 `_pointer_pixel`→屏幕坐标换算（`_pixel_to_screen` 一类函数）需要加 ROI 偏移；默认 `roi=None` 时与 v1.10 完全一致（仍以 1024 宽帧坐标为基准）。
- **模型转发节流**：若 `always_send_routes=("acting",)` 全发 12 fps，而 Qwen 探测只证明 10 fps 协议不报错，建议 engine 再加一层：`model_sender = FrameSender(change_threshold=0.5, min_send_interval_s=0.10, keyframe_interval_s=2.5)`，每次 `latest_frame()` 拿到新帧时调用 `decide` 决定是否 `send_frame`；这样模块采集 12 fps、模型最多 ~10 fps。或把模块 `min_send_interval_s` 设为 0.10 并让 always-send 处理（此时模块发送 fps ≈ 10；采集仍 12）。Qwen 的视觉准确率/Token/时延必须用真实语音端到端 eval 决定，不要仅因不报 error 就一路调高。
- **回退**：`stream.start()` 抛异常时（无显示/权限等），engine 可记录错误并回退到 v1.10 `ScreenGrabber` 的 1 fps 循环；`_push_fresh_frame` 的一次性抓图可继续用 `ScreenGrabber`，后续再统一。
- **状态/遥测**：`engine.status()` 增加 `"vision": self._vision.stats().to_dict()`；测试/评测可读取 `capture_fps`、`fps`、`avg_jpeg_bytes`、`frames_dropped`（仅推送通道）、`avg_frame_ms`、`cpu_percent` 等。`frames_captured/frames_sent` 对外字段保持不变。
- **启动/停止时机**：在音频/连接启动后 `await asyncio.to_thread(self._vision.start)`；在 `_cleanup` 里 `await asyncio.to_thread(self._vision.stop)`。`start()` 可能阻塞到 mss 打开（通常 <100 ms；超时 10 s 抛错），不要直接在事件循环线程里同步调用。
- **不要**把 `stop()` 放进 `on_frame` 回调里同步等；不要在 `_screen_loop` 的旧循环还在跑时再启动新循环（会导致双倍采集）。
- **兼容性**：`capture.py` 未改，`ScreenGrabber` 仍可供一次性抓取/旧测试使用；`requirements.txt` 已有 `mss`、`Pillow`、`numpy`，无需新增依赖。

---

## 9. 测试

```powershell
# 在 luozi/ 仓库根目录；默认 38 个用例执行 + 2 个真实主屏 smoke 跳过
D:\APP\deepseek\许愿池\luozi\.venv\Scripts\python.exe -m unittest tests.test_vision_stream -v

# 额外汇跑真实主屏 smoke（只断言尺寸/首帧，不保存图像）
$env:LUOZI_VISION_SMOKE = "1"
D:\APP\deepseek\许愿池\luozi\.venv\Scripts\python.exe -m unittest tests.test_vision_stream -v
Remove-Item Env:\LUOZI_VISION_SMOKE

# 也可以直接运行文件（测试内已把仓库根加入 sys.path）
D:\APP\deepseek\许愿池\luozi\.venv\Scripts\python.exe tests\test_vision_stream.py
```

本次运行结果（2026-12-17，Python 3.12.14）：

- 默认：`Ran 40 tests in 3.290s` → `OK (skipped=2)`；随后连续重跑 3 次均 `OK (skipped=2)`（3.260 / 3.268 / 3.274 s）。
- `LUOZI_VISION_SMOKE=1`：`Ran 40 tests in 3.359s` → `OK`（2 个真实 mss 用例通过）。
- 无需 pytest（环境未安装）；测试只用标准库 `unittest` + 已有 Pillow/numpy。

覆盖（共 40 个）：

| 类 | 数量 | 覆盖点 |
|---|---:|---|
| `VisionStreamConfigTests` | 5 | 默认值符合 v2 基线（1024 / 72 / 1 / 5 / 12 / 阈值 / 最小间隔 / keyframe）；1024/1040/1280/1440 可配；30+ 非法值（质量、fps、阈值、keyframe、thumbnail、ROI、routes、queue、backoff…）抛 `ValueError`；list/str 归一化；frozen |
| `FrameSenderTests` | 10 | 首帧必发；阈值 `>=` 边界；最小间隔压制 change 与 keyframe 且优先于 keyframe；keyframe 到期（即使不变）；force 绕过全部门控；continuous 仅绕过变化门，仍受最小间隔；0 阈值+0 间隔 = 每拍发；`mark_sent`/`reset`/`from_config`；非法参数 |
| `EncodingHelperTests` | 2 | JPEG SOI/可解码/尺寸/RGB/RGBA 转 RGB；高质量更大、optimize 不膨胀 |
| `AdaptiveScreenStreamTests` | 21 | 真实线程 + 假 source：首帧字段/尺寸/解码/时间戳；静止不重复编码；变化阈值与「相对上一编码帧」参照；慢漂移累积后重置；`acting` 连续发送与切回 `listening` 停发；默认门控连 acting 也生效；`set_mode` 唤醒 1 s idle 等待并生效；模式校验/启动前设置；keyframe 保活；最小间隔封顶 100 fps acting；`request_keyframe` 唤醒 idle 且绕过 10 s 间隔；慢回调时 drop-oldest、采集不阻塞且不丢最新；回调异常隔离与计数；纯 `latest_frame` 轮询无推送丢弃且统计 JSON 化；`frames()` 迭代顺序与 stop 后收尾；ROI 偏移/裁剪/越界抛错并关闭 source；2560×1600→1024/1040/1280/1440 尺寸；抓屏失败恢复；编码失败保留首帧/参照并重试；source 打开失败上抛且 stop 安全；重复 start/stop/重启/上下文管理器/幂等 |
| `RealScreenSmokeTests` | 2（默认跳过） | `MssCapture.open/grab/close` 尺寸；真实 `AdaptiveScreenStream` 首帧宽度=min(1024, 屏宽)、高度按比例、可解码、keyframe；不落盘图像 |

---

## 10. 已知限制与未验证

1. **编解码层**：仍是逐帧 JPEG（约 60–115 KB/帧），不是 H.264/VP8/WebRTC；没有帧间预测、没有码率控制。base64 只算了理论 ×4/3，WebSocket/JSON 实际开销、Qwen 接收/解码与模型侧容量未在本次端到端测量（协议层参考 `QWEN_FRAME_RATE_PROBE.md`）。
2. **不是端到端验证**：本次未修改/未运行 `engine.py` 的新视觉循环；未接入真实 Qwen 语音会话；视觉 grounding 准确率、Token 消耗、时延与「12 fps 是否比 4–8 fps 更准」均未测，需后续端到端 eval。
3. **基准局限**：单轮、共享桌面、近静态浅色内容；只在 2560×1600 主屏 + Windows 11 + mss 10.2.0 + Python 3.12.14 测过；其他分辨率/DPI/多屏/深色视频内容/低配机器需重跑；CPU% 为整进程口径（见 §7.1）。
4. **`coordinate_grid_jpeg` 与 base64 成本未计入**：engine 每帧发给模型前还会解码+画网格+重编码（quality 74）；12 fps 下的额外 CPU/字节需集成后测量；UI 预览若每帧 base64 广播也会成为瓶颈（建议限流）。
5. **`roi` 的坐标语义**：设置 ROI 后 `ScreenFrame` 是裁剪局部像素；engine 做「帧像素 → 屏幕坐标」换算必须加回 ROI 偏移，否则点击会偏。默认 `roi=None` 与 v1.10 一致。ROI 未做真实基准。
6. **单消费者限制**：`next_frame()`/`frames()` 与 `on_frame` 共用同一 FIFO，不可同时/多消费者；`frames_dropped` 只统计推送通道，纯 `latest_frame()` 用法下丢帧由调用方按 `sequence` 自行发现。
7. **回调约束**：`on_frame` 在独立线程执行；必须快速返回或转投有界队列；阻塞/极慢会导致旧帧被丢（这是设计，不是 bug）。不要在回调里同步等 `stop()`（代码已避免自 join，但文档不建议）；daemon 线程需显式 `stop()` 关闭 mss 句柄。
8. **时间精度**：Windows 下 `time.monotonic()` ~15.6 ms 刻度不足以准确执行 50 ms 门控，因此默认用 `time.perf_counter()`；若注入自定义 `clock`，`next_frame(timeout=...)` 的截止判断也使用它（注入静态假时钟会让带 timeout 的等待异常）。`stats.cpu_percent` 在极短会话/粗粒度 process_time 下可能为 0。
9. **不放大**：`target_width` 大于源宽（或 ROI 宽）时保持原尺寸（帧尺寸记录为实际值）；`target_width` 合法范围 64..7680，各 fps ≤120。
10. **PyAutoGUI**：模块完全不调用；benchmark 也不调用输入。抓屏期间不隐藏其他窗口/通知；真实屏幕上的隐私内容只在内存中处理，不落盘、不打印像素。
11. **键/字段命名**：`route` 表示采集模式（`idle/listening/acting`）；`StreamStats.route` 是当前模式（不是按帧路由的细分统计）。如需按路由细分的 fps/字节，可用 `frames`/`on_frame` 自行按 `frame.route` 聚合。

---

## 11. 隐私与证据

- 仓库内没有保存任何主屏截图或 JPEG：`experiments/vision_stream/results/` 仅含 JSON/Markdown/日志统计；`tests/test_vision_stream.py` 只生成内存中的纯色/噪声图；真实主屏 smoke 只断言尺寸与首帧。
- 基准证据：[`benchmark.json`](../experiments/vision_stream/results/benchmark.json)（21 个 `runs`、`meta` 环境、`observed` 延迟）；[`benchmark_tables.md`](../experiments/vision_stream/results/benchmark_tables.md)（§7 表格）；[`benchmark_summary.txt`](../experiments/vision_stream/results/benchmark_summary.txt)（逐格摘要）。
- 测试证据：`tests/test_vision_stream.py` 可直接重跑；`LUOZI_VISION_SMOKE=1` 运行真实主屏 smoke。

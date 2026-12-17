# Qwen 连续视觉流 + 真实语音提问评测（2026-12-17）

> 目的：为落子 v2.0 的 Qwen “慢脑”选择帧率策略。用 **真实中文语音问题**（Windows TTS 合成，16 kHz PCM16，100 ms 实时分块送入）+ **纯本地合成画面**，比较单帧基线与 1 / 4 / 8 / 10 fps 连续 `input_image_buffer.append` 的识别准确率、时延、Token/费用与错误。
>
> 全部 30 次正式运行都真实调用了 `qwen3.8-omni-flash-realtime`（华北2·北京端点）；原始结果在 [`experiments/qwen_continuous/runs.jsonl`](../experiments/qwen_continuous/runs.jsonl)，逐 run 完整事件时间线在 [`experiments/qwen_continuous/traces/`](../experiments/qwen_continuous/traces/)，聚合统计在 [`experiments/qwen_continuous/summary.json`](../experiments/qwen_continuous/summary.json)。没有编造或补写任何数据。

## 1. 结论（TL;DR）

1. **30/30 全部答对，0 个 error 事件，0 次失败/超时，全部单轮回答**（`n_responses=1`）；ASR 转写 30/30 与问题原文完全一致。数字题 15/15、颜色题 15/15。本测试中 **1–10 fps 连续视觉没有出现任何准确率下降，但也没有比 1 fps 或单帧更高**（题目对模型偏简单，准确率触顶）。
2. **时延与帧率基本无关**：说完到首文本 p50 为单帧 **1.736 s**、1 fps **1.962 s**、4 fps **1.947 s**、8 fps **1.932 s**、10 fps **1.963 s**；总时延 p50 1.97–1.99 s。差异主要是服务端抖动，不是帧率趋势。其中约 **1.5 s 是 VAD 静音等待**（为适配 TTS 句内 0.9 s 停顿，本评测把 `silence_duration_ms` 调到了 1500 ms），模型在 `response.created` 之后 **0–15 ms** 就出首个文本（text-only 短答）——**真正的瓶颈不是生成，而是 VAD/轮次收尾**。
3. **费用不随 1–10 fps 增加，但连续流比单帧贵约 2.47 倍**：`response.done.usage` 显示单帧 `video_tokens=640`，1/4/8/10 fps 全部是 `video_tokens=1920`（与发送 7–65 帧无关；看起来服务端按视频聚合计费，不是按 append 帧数线性计费）。平均每次：单帧 **¥0.00131**，连续流 **¥0.00324**；视频 Token 占连续流费用 **89%**。
4. **建议 v2.0 Qwen 慢脑帧率策略**：**按需单帧 / 1 fps 为默认，活跃任务窗口用 4 fps，8–10 fps 只做短时升档，不把 10 fps 当常驻基线**；同时加入“commit 后停帧/先补音频”的协议门控（见 §6）。在没做真实动态页面测试之前，本报告只能证明 4–10 fps “不坏且不贵”，不能证明高帧率能提升动态任务成功率。

## 2. 与既有协议探测的区别

[`experiments/QWEN_FRAME_RATE_PROBE.md`](../experiments/QWEN_FRAME_RATE_PROBE.md) 只测了**协议层**：用静音音频 + `send_text` 触发，2/5/10 fps 追加图像未报 error；其文本回答（17/7/12 等）不可靠，不能当视觉准确率。本评测**不重复协议探测**，而是：

- 每次用真实中文语音问题（非 `send_text`）经 100 ms PCM16 实时块送入；
- 记录 `conversation.item.input_audio_transcription.completed` 校验问题是否被听清；
- 记录回答文本、`response.done.usage`（含 `input_tokens_details.{text,audio,video}_tokens`）、首文本/`response.done` 时间线与 error 事件；
- 用纯 PIL 生成的合成画面（无真实桌面/私人内容）。

本评测同时复验了协议的三个关键边界（见 §5）：图像须在本轮 `speech_started` 之后、`commit` 之前送入；commit 后继续送图可能触发 `Error append image before append audio.`；默认 450 ms VAD 会把 TTS 一句话切成两轮。

## 3. 方法

### 3.1 模型与会话

- 模型：`qwen3.8-omni-flash-realtime`（`qwen_client.MODEL`），端点 `https://cn-beijing.maas.qianwenaiapi.com/api-ws/v1`（`qwen_client.DEFAULT_BASE`），北京地域。
- 复用 `qwen_client.QwenRealtime` 的连接/鉴权/发送；**未修改 `qwen_client.py`**。评测脚本内 `EvalQwenRealtime(QwenRealtime)` 只重写 `connect()` 发送评测专用 `session.update`：
  - `modalities=["text"]`（与生产相同；本评测不测语音输出）；
  - `instructions` 换成简短的视觉问答指令（要求只回答所问内容、不解释、不调用工具），避免生产版长系统提示 + 13 个动作工具干扰；
  - `tools=[]`（去掉动作工具）；`voice`、音频格式、`input_audio_transcription=qwen3-asr-flash-realtime` 与生产一致；
  - `turn_detection=server_vad`，`threshold=0.2`、`prefix_padding_ms=300`、**`silence_duration_ms=1500`**（生产为 450，原因见 §5.1）；`create_response=true`、`interrupt_response=true`；
  - `temperature/top_p/seed` 不传，使用服务端默认（`temperature` 默认 0.6）。除上面列出的差异外，与生产会话一致。
- 每个 run 新建一条 WebSocket、只问 1 轮、收到 `response.done` 后关闭；不做多轮历史积累。30 个 run 顺序执行，未并发（公开限流为 60 RPM / 2,000,000 TPM；实测未触发任何限流）。API Key 仅从进程环境/Windows 用户环境变量读取，只在内存中使用，未写入任何结果文件。

### 3.2 测试画面（纯本地合成，1024×640 JPEG）

生成脚本即评测脚本的 `ensure_frames()`，产物在 [`experiments/qwen_continuous/frames/`](../experiments/qwen_continuous/frames/)：

- 数字题 3 张：`num_42.jpg`、`num_73.jpg`、`num_58.jpg`。白底中央 260 px 超大数字（42 / 73 / 58），下方两个 64 px 小号干扰数字（7、19 / 8、26 / 9、31），顶部写“合成测试画面 · 数字”。问题语音：“屏幕上最大的数字是多少？只回答数字。” → 真值 42 / 73 / 58。
- 颜色题 3 张：`color_red.jpg`、`color_blue.jpg`、`color_green.jpg`。左右两个带“按钮 A / 按钮 B”文字的圆角按钮；左钮分别为红/蓝/绿，右钮为蓝/橙/红。问题语音：“画面中左边的按钮是什么颜色？只回答颜色。” → 真值 红色 / 蓝色 / 绿色。
- 同一题型复用同一段问题音频，但**每张图真值不同**；每个 run 是独立会话，所以不存在会话内背诵。所有 6 个试验在每个 fps 档位各跑 1 次（顺序固定：3 数字 + 3 颜色），同档位图像/音频完全相同，便于横向比较。

### 3.3 语音与送帧

- **TTS**：Windows 自带 `System.Speech.Synthesis`，`Microsoft Huihui Desktop`（zh-CN），直接输出 16 kHz、mono、16-bit PCM WAV。音频在 [`experiments/qwen_continuous/audio/`](../experiments/qwen_continuous/audio/)（`number.wav` 5.265 s、`color.wav` 5.675 s；含 TTS 自带的句内约 0.9 s 停顿和尾部约 0.8 s 静音）。
- **实时送音频**：WAV 前面加 300 ms 静音、后面加 3500 ms 静音，按 100 ms（3200 B）一块、按 `t0 + i*0.1s` 的绝对时间表发送；最终 30 次运行的客户端音频发送最大滞后 12–18 ms，未出现成批补发。`t0` 定义为开始送第一块音频的时刻（连接与 session 协商不计入）。
- **单帧基线**：等收到 `input_audio_buffer.speech_started` 后 0.25 s 发 1 帧，之后不再发帧。**不能早于 speech_started 发**——首轮调试里在 0.3 s 发的唯一一帧没有进入本轮（`usage` 无 `video_tokens`，输入只有 text+audio 75 tokens），回答也错了；详见 §5.2。
- **连续流**：从第一块 audio append 之后开始，以目标 fps 发同一张 JPEG，持续到服务端 `input_audio_buffer.speech_stopped` 事件（随后同批 `committed`）为止。`speech_started` 之前的帧照常发送但不计入“本轮内帧”；`speech_stopped` 之后不再送帧（原因见 §5.3）。帧率采用绝对时间表、落后即重新对齐（不突发补帧）；实测 1/4/8/10 fps 分别达到 1.03 / 4.01 / 8.01 / 10.02 fps（按 speech_started→speech_stopped 间送达帧数计算）。
- 每个 run 结束时记录：`response.text.delta/done` 文本、`response.done.usage`、所有 `error` 事件、WS 异常、超时（26 s 上限）、ASR 转写、帧/音频发送时间线。

### 3.4 指标定义

- **语音结束 `speech_end`**：最后一块“能量高于阈值”的 100 ms 音频块的**发送完成时刻**（用 PCM RMS 判断，前后补的静音不计）。因此时延从用户实际说完算起，而不是从 WAV 文件尾或 `committed` 事件算起。
- **首响应时延（first response）** = 首个 `response.text.delta`（若没有 delta 则 `response.text.done`）时间 − `speech_end`。包含 server VAD 静音等待与 `response.created` 前的服务端开销。
- **总时延（total latency）** = `response.done` 时间 − `speech_end`。
- 另拆三项便于比较：`speech_end→speech_stopped`（VAD 等待）、`speech_stopped→response.created`、`response.created→首个文本`。
- **答对判定**：数字题取回答中第一个整数是否等于真值（如 `42`、`42。` 均可）；颜色题取回答中第一个颜色词是否等于真值（支持“红/红色/red”等）。判分脚本一并保存，原始回答可在 `runs.jsonl` 逐条核对。`红色。` 属于 8 fps 的一个正确回答（多一个句号）。
- **错误数**：协议 `error` 事件数 + 发送异常 + WS 异常 + 超时；另列失败尝试数（未完成或出现任一错误）。

### 3.5 费用口径

- 公开单价（华北2·北京，元 / 百万 Token，2026-12-17 从[模型页](https://help.aliyun.com/zh/model-studio/qwen3-8-omni-flash-realtime)读取）：**输入音频 6；输入文本/图片/视频 1.5；输出文本 4.5；输出音频 12**。页面同时说明北京地域有 100 万 Token 免费额度（以控制台为准）。限流 60 RPM / 2,000,000 TPM。
- 本评测 `modalities=["text"]`，`output_audio_tokens=0`，实际出现的是 `input_tokens_details.{text_tokens, audio_tokens, video_tokens}` 与 `output_tokens_details.text_tokens`；图像/视频 Token 在 usage 中字段名就是 `video_tokens`（不是 `image_tokens`）。
- 按 usage 明细直接计价：`(text_in + video_in)*1.5/1e6 + audio_in*6/1e6 + text_out*4.5/1e6 + audio_out*12/1e6`。**未扣免费额度**，未计 `qwen3-asr-flash-realtime` 输入转写若单独产生的费用（usage 中没有该项）。这是基于公开标价与实测 Token 的估算，不等于最终账单。

## 4. 结果

### 4.1 主表（n=6 / 档，30 次全部完成）

| 目标帧率 | 次数 | 答对 | 答对率 | 首响应 p50 (s) | 总时延 p50 (s) | 平均 input tokens | 平均 output tokens | 平均 video tokens | 平均费用 (元/次) | 错误事件 / 失败尝试 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| 单帧基线（1 帧） | 6 | 6 | 100% | 1.736 | 1.768 | 750.5（747–754） | 2.5 | 640 | 0.00131 | 0 / 0 |
| 1 fps | 6 | 6 | 100% | 1.962 | 1.978 | 2034.5（2031–2038） | 2.5 | 1920 | 0.00324 | 0 / 0 |
| 4 fps | 6 | 6 | 100% | 1.947 | 1.979 | 2034.5（2031–2038） | 2.5 | 1920 | 0.00324 | 0 / 0 |
| 8 fps | 6 | 6 | 100% | 1.932 | 1.971 | 2034.5（2031–2038） | 2.67 | 1920 | 0.00324 | 0 / 0 |
| 10 fps | 6 | 6 | 100% | 1.963 | 1.986 | 2034.5（2031–2038） | 2.5 | 1920 | 0.00324 | 0 / 0 |

- 首响应 p50 来自 `latency_s.first_response`，总时延 p50 来自 `latency_s.total`；p50 为 6 个值的中位数（偶数个取中间两数平均，如 4 fps 总时延 1.9785 → 1.979）。括号内为跨 run 范围。
- input tokens 的差异来自题型（数字题 2031、颜色题 2038；音频输入 35 vs 42 tokens），不是帧率。
- 6 个 run 的回答文本：单帧/1/4/10 fps 均为 `42, 73, 58, 红色, 蓝色, 绿色`；8 fps 为 `42, 73, 58, 红色。, 蓝色, 绿色`。无错答、无拒答、无空答、无多轮回答（全部 `n_responses=1`）。

逐档结论（建议 v2.0 的 Qwen 帧率策略详见 §6）：

| 档位 | 本次实测结论 | v2.0 定位建议 |
|---|---|---|
| 单帧基线 | 6/6，p50 1.736 s，¥0.00131/次，最快最省；静态读屏足够 | **简单问答/确认的首选快路径**（speech_started 后抓 1 帧） |
| 1 fps | 6/6，p50 1.962 s，¥0.00324/次；与 4–10 fps 同价同速 | 空闲监听/低变化阶段的省流档 |
| 4 fps | 6/6，p50 1.947 s，有效 4.01 fps，无错误 | **连续流默认基线**（活跃任务窗口） |
| 8 fps | 6/6，p50 1.932 s，有效 8.01 fps，无错误；出现 1 次 3.26 s 尾延迟 | 快速变化/动作后的短时升档，不常驻 |
| 10 fps | 6/6，p50 1.963 s，有效 10.02 fps，无错误；出现 1 次 2.74 s 尾延迟 | 协议可用，但无准确率/时延/费用收益；仅瞬时升档上限，不常驻 |

### 4.2 实际送帧与有效帧率

| 档位 | 目标 | 平均发送帧数（总 / speech_started→speech_stopped 内） | 实测有效 fps p50（min–max） | 客户端单次发帧耗时 max |
|---|---:|---:|---:|---:|
| 单帧 | 1 帧 | 1 / 1 | —（单帧） | ≤ 0.015 s |
| 1 fps | 1.0 | 7 / 6 | 1.03（0.98–1.08） | ≤ 0.015 s |
| 4 fps | 4.0 | 26.5 / 23.5 | 4.01（3.99–4.12） | ≤ 0.015 s |
| 8 fps | 8.0 | 52.5 / 46.5 | 8.01（7.96–8.07） | ≤ 0.016 s |
| 10 fps | 10.0 | 65.5 / 58 | 10.02（9.86–10.18） | ≤ 0.015 s |

- 连续档“总发送帧数”含 `speech_started` 之前预送的帧（约 7 帧）；这部分不计入“本轮内帧”，但出现在 `frames.sent_total`。
- 音频发送最大滞后 12–18 ms；没有出现目标 10 fps 被反压拖慢的情况。**“10 fps 协议上可连续送、且本轮内稳定 10 fps”在真实语音下复验成立**（前提是帧不越过 speech_stopped/commit，见 §5.3）。
- 最终运行的 `frames.attached_before_commit` 等于 `sent_total`（帧都在 commit 前送达），但真正落在 `speech_started→speech_stopped` 之间的帧数才是上表“本轮内帧”。

### 4.3 时延分解（说明绝对时延为何约 1.9 s）

| 档位 | 说完→`speech_stopped` p50 (s) | `speech_stopped`→`response.created` p50 (s) | `response.created`→首文本 p50 (s) | 首响应 p50 (s) | 总时延 p50 (s) |
|---|---:|---:|---:|---:|---:|
| 单帧 | 1.494 | 0.242 | 0.000（0–0.015） | 1.736 | 1.768 |
| 1 fps | 1.502 | 0.461 | 0.000（0–0.015） | 1.962 | 1.978 |
| 4 fps | 1.494 | 0.453 | 0.000 | 1.947 | 1.979 |
| 8 fps | 1.494 | 0.438 | 0.000 | 1.932 | 1.971 |
| 10 fps | 1.494 | 0.469 | 0.000 | 1.963 | 1.986 |

- 首段约 1.5 s 是 `silence_duration_ms=1500` 的 VAD 收尾等待（实测 p50 1.478–1.510 s，含 100 ms 分块对齐）。为了不让 TTS 约 0.9 s 的句内停顿把一句话切两轮，评测必须把它从生产的 450 ms 调大；**因此本报告的绝对时延比生产 450 ms 配置多约 1.05 s，不能直接拿来当生产端到端时延**。
- 第二段 `speech_stopped→response.created` 通常 0.42–0.48 s（单帧 0.22–0.33 s），这是服务端在 commit 后到开始响应之间的开销；**这段才是 1–10 fps 档之间与单帧档差异的主要来源**（单帧约 0.24 s，连续约 0.45 s，差约 0.2 s）。
- 首文本与 `response.created` 基本同毫秒（`response.text.done` 也几乎紧接着）；这是文本输出、3 个 token 以内的短答，**不代表语音输出的 TTFA**（本评测没有音频输出）。
- 尾延迟（均答对，仅时延变长）：8 fps `num_42` 首响应 3.259 s（总 3.275）、10 fps `num_42` 2.744 s（总 2.775）、4 fps `color_red` 2.337 s、1 fps `color_blue` 2.181 s / `color_green` 2.150 s。这些 run 的 VAD 等待仍是 1.48–1.51 s，多出来的是 `speech_stopped→response.created`（分别 1.750 / 1.235 / 0.859 / 0.688 / 0.640 s）。没有伴随错误或错答；样本量小，不能断定与帧率有关（8/10 fps 的异常恰好都是该档第一个 run，更像服务端调度抖动）。

### 4.4 准确率

- 总：**30/30 = 100%**；数字题 15/15，颜色题 15/15；每个档位 6/6。
- 所有回答都与真值一致（8 fps `color_red` 仅多一个句号）；没有把干扰数字当答案，也没有把“左边”答成右边。
- 需要强调：**这是“准确率触顶”的简单合成任务**，6 张静态、高对比、大字画面，模型看一眼就能答。因此“1–10 fps 都是 100%”只能说明连续视觉流**没有引入干扰/退化**，不能说明 4 fps 比 1 fps 更准，更不能外推到密集小字、动态变化、需要坐标定位的桌面任务。

### 4.5 Token 与费用

逐题型明细（`response.done.usage` 实测，单位：tokens）：

| 题型 | 输入文本（单帧 / 连续） | 输入音频 | 输入视频/图像（单帧 / 连续） | 输出文本 | 单帧费用 (元/次) | 连续费用 (元/次) |
|---|---:|---:|---:|---:|---:|---:|
| 数字（42/73/58） | 72 / 76 | 35 | 640 / 1920 | 3 | 0.0012915 | 0.0032175 |
| 颜色（红/蓝/绿） | 72 / 76 | 42 | 640 / 1920 | 2 | 0.0013290 | 0.0032550 |

- **视频 Token 与目标 fps 无关**：单帧 1 张图 = 640 tokens；1 fps（本轮 6 帧）、4 fps（约 23.5 帧）、8 fps（约 46.5 帧）、10 fps（约 58 帧）全部 = 1920 tokens，且 6 个 run 内每次都是 1920（`video_tokens` 在 1/4/8/10 fps 的 min–max 都是 1920）。这看起来像服务端对一轮视频做了聚合/固定采样后计费，而不是把每次 `input_image_buffer.append` 都线性计费；**具体换算规则未在可访问的公开文档里确认，本报告只采用 `usage` 实测值，不做机制猜测**。另有 `session.video.input.representation_compact="normal"` 文档称可把视频 Token 降到 1/4（本次未测）。
- **费用构成**：连续流单次 ¥0.00323625 中，视频 1920×1.5e-6 = ¥0.00288（约 **89.0%**），音频输入 ¥0.00021–0.000252，文本输入约 ¥0.000114，输出约 ¥0.000009–0.0000135。单帧 ¥0.00131025，连续流约为单帧的 **2.47 倍**。
- **总计**：30 次运行 input 53,331 tokens（其中 video 49,920、audio 1,155、text 2,256），output 76 tokens，总费用估算 **¥0.085536**（单帧 6 次 ¥0.0078615；连续 24 次 ¥0.0776745）。按北京 100 万免费 Token 看，这 30 次用掉约 5.3% 的免费额度（实际扣费/免费额度以控制台为准）。
- 未计入：输入转写 ASR 若单独计费；输出音频（本次 pure text）；空闲待机时的音频/视频 Token（本次每轮只测一个提问回合，没有测“长时间开着麦克风待机”的持续消耗，生产预算必须单独测待机成本）。

## 5. 关键协议发现与调试记录（哪些是真实语音测试、哪些是限制）

以下都是研发过程中实际观察到的事件；**正式计入结果的只有 §4 的 30 次运行**。

### 5.1 默认 450 ms VAD 会切句（真实语音，未计入结果）

第一次用生产同款 `silence_duration_ms=450` 的探针（`_smoke`，已删）送 `number.wav`：TTS 在“多少？”后有约 0.9 s 停顿，服务端在 2.8 s 就 `speech_stopped` 并生成第一轮回复，随后 3.2 s 又开始听后半句，产生 **2 个 response**：

- 第一轮回答 `屏幕上最大的数字是 10,999.00。`（16 个输出 token；输入 54 text + 21 audio = 75，**usage 里没有 video_tokens**）
- 第二轮回答 `10,999.00`（输入 116 = 81 text + 35 audio）

即：不仅被切轮，而且当时那唯一一帧是在 `speech_started` 之前（0.313 s）送的，**根本没有进入本轮视觉输入**。把 `silence_duration_ms` 调到 1500 ms、并在 `speech_started` 之后送帧后，同样画面得到正确 `42`，usage 出现 `video_tokens`。正式 30 次里 `speech_stopped` 全部只出现 1 次、`response.done` 也只出现 1 次，ASR 全部完整。

> 生产建议：真实麦克风下不要直接照搬 1500 ms；450–800 ms 或 `semantic_vad` 才是合理的起点（生产原来是 450）。但必须意识到：**短句/停顿长时会被切轮；并且“本轮首帧”要在 `speech_started` 之后抓，否则可能丢失**。如果做“用户一开口就抓当前屏幕”的单帧快路径，需要配合 `prefix_padding_ms`/手动 commit 或在 speech_started 事件到达后立即补抓一帧。

### 5.2 图像归属：什么时候发的帧算本轮

文档与实测都表明 `input_image_buffer.append` 的图像随 `input_audio_buffer.commit` 一起提交；VAD 模式下由服务端在 `speech_stopped` 后自动 commit。实测：

- 在 `speech_started` 之前只发 1 帧（0.313 s，speech_started 事件 0.594 s）→ `usage.input_tokens_details` 只有 text/audio，**没有 video_tokens**，回答错误（10,999.00）。
- 同样 1 帧改在 `speech_started` 之后 0.25 s 发 → 单帧档 6/6 正确，`video_tokens=640`。
- 连续流从 t0 开始送，`speech_started` 之前预送的帧不计入本轮内帧；`speech_started` 到 `speech_stopped` 之间的帧才被计入。

### 5.3 commit 之后继续送帧会触发协议错误（调试期，未计入 30 次正式结果）

早期版本让连续流一直送到 `response.done`，在 10 fps 的两次预测试中各出现 1 个 error 事件：

```
{"type": "error", "error": {"type": "invalid_request_error",
 "message": "Error append image before append audio."}}
```

- 首次出现在 `response.done` 之后 31 ms 左右（commit 之后约 0.5–1.1 s）；当时 response 文本已完整（42 正确），但该 error 会污染错误计数与生产 telemetry。
- 即使把“commit 后等下一块 audio append 再发帧”作为门控，只要帧在 `response.done` 附近还在发送，仍会出现该错误（`commit` 事件到达客户端前，客户端已发出的帧/音频与服务端缓冲区边界存在竞态）。
- 正式方案：**帧只送到 `speech_stopped`（与 commit 同一批事件）为止；`speech_stopped` 之后不再发送图像，音频继续送尾部静音到 `response.done`**。此后连续 30 次正式运行 error 事件为 0。
- 另外，早期一次 `t0` 对齐错误导致前几块音频在启动时成批补发、并伴随发送阻塞（单次发帧最长 0.875 s、有效帧率降到约 4 fps）；将 `t0` 改为真正开始送音频的时刻后，正式 30 次音频最大滞后 ≤18 ms、有效 fps 达标。

> 生产建议（v2.0 连续流实现）：图像发送必须与 audio buffer 状态机绑定——`commit` 之后到下一块 audio append 之前不发图；`response.done` 后若没有继续的音频/下一轮，不要续发图；或捕获 `error.control_action` 按服务端指示处理。不要把“10 fps 一直 append 就完事”直接搬进引擎。

## 6. 对 v2.0 的 Qwen 帧率策略建议

基于本次真实语音数据（静态合成 VQA 场景）——**1–10 fps 准确率同为 100%，时延 p50 差异 <0.04 s，费用在 1–10 fps 间完全相同（¥0.00324/次）**：

1. **默认“按需单帧 / 低速关键帧”，而不是常驻高 fps。**
   - 简单问答/确认类（“现在屏幕上数字是多少/左边按钮什么颜色/是否完成”）：优先 **单帧快路径**。本评测 6/6 准确、p50 1.736 s、¥0.00131/次（比连续流快约 0.2 s、便宜约 60%；视频 Token 640 vs 1920）。可在用户开口后（`speech_started`）抓一帧再送，或直接走 Manual commit。
   - 需要理解变化、对象刚出现、连续操作反馈时：用连续流。
2. **连续流基线取 4 fps；8–10 fps 作为“变化窗口/动作后瞬时升档”，不常驻。**
   - 4 fps 本轮内 ~23 帧，足够覆盖一次 5–6 s 的口语提问；协议稳定、有效 4.01 fps、无错误、时延/费用与 1 fps 相同。
   - 8–10 fps 在本次同样无错误（有效 8.01 / 10.02 fps），但没观察到任何准确率、时延或费用优势；8/10 fps 还各出现一个尾延迟 3.26 / 2.74 s。**在真实动态页面 A/B 出“高 fps 提升动作成功率”的证据前，不把 8–10 fps 设成默认**；可设 1 fps 空闲 + 4 fps 活跃 + 变化/关键动作瞬间 8–10 fps 的阶梯策略，并保留硬上限与降级。
   - 文档建议的官方推荐是 1 张/秒；4–10 fps 属于超规格用法，本次短时测试未限流/丢帧，但长时间会话、多人并发和真实桌面复杂画面需另行压测。
3. **成本控制要抓“轮次数/单帧路径/视频聚合”，不是抓 fps。**
   - 1–10 fps 的 video_tokens 恒定 1920（单帧 640），费用由轮次决定。降低费用应优先：简单回合走单帧、减少无意义回合、避免长时间静默开麦、评估 `video.input.representation_compact="normal"`（文档称视频 Token 1/4，本次未测）。另外要单独测“空闲待机持续听觉+视觉”的 Token 消耗（本评测未覆盖）。
4. **Qwen 慢脑的时延预算要按“VAD + 服务端响应”，不要按生成 TTFT。**
   - 本次 `response.created→首文本` 0–15 ms；真正耗时是 VAD 1.5 s（生产 450 ms 时会显著缩短，但本次未在真实麦克风下测）+ commit 后服务端 0.42–0.48 s（单帧 0.24 s）。若生产要 1 s 内首响应，450 ms VAD + 连续流可能达到约 0.9–1.1 s 量级（推算，需实测）；不要用 1500 ms 配置的 1.9 s 去评估生产。
   - 文本回答短（2–3 个输出 token）；若改用语音输出，需要另测首音频包（TTFA）与输出音频费用（12 元/百万 tokens）。本次结论只适用于 text-only。
5. **不要用 `send_text` 的结果评估视觉能力；真实语音输入下 Qwen 静态读屏是可靠的，但只把它当慢脑。**
   - 本次真实语音 30/30，而前序 `send_text` 协议探测回答 17/7/12 不可靠；说明输入通路会直接改变结论。v2.0 的 Qwen 定位应是“理解语义/做计划/读屏回答”，高频 grounding 与点击仍应交给 FastVisualPointer/OCR；本次没有测坐标定位、动态跟踪或多轮工具调用。

## 7. 限制（务必和结论一起引用）

1. **画面简单且静态**：6 张 1024×640 纯合成图、高对比大字/纯色块，无密集小字、无弹窗遮挡、无动画变化。准确率 100% 是触顶；不能推导 4–10 fps 在真实桌面上也 100%，也不能推导高 fps 能提升动态任务成功率。
2. **TTS 不是真人麦克风**：`Microsoft Huihui Desktop` 合成音，句内有约 0.9 s 停顿、尾部自带静音；因此被迫用 1500 ms VAD，绝对时延包含额外约 1.05 s。没有环境噪声、回声、抢话、打断、长时间连续说话测试。真实麦克风下 450–800 ms / semantic_vad 的表现未知。
3. **text-only 输出**：没有测 `response.audio.delta`、音频首包时延、输出音频 Token（12 元/百万）与语音回复费用。生产若用语音答复，时延与费用会更高。
4. **每轮新会话、单轮提问**：每个 run 连接新 WebSocket、只问 1 轮、无上下文历史、无工具调用、无并发；使用的是评测专用短 instructions 与 `tools=[]`。生产的长系统提示 + 13 个工具 + 多轮历史 + 真实连续麦克风音频/图像流是否仍保持 100% 与相近时延，需要端到端再测。`temperature` 用服务端默认 0.6，未做多种子重复。
5. **样本量**：每档 6 次（数字/颜色各 3），单次重复；时延对服务端抖动敏感（见 §4.3 的尾延迟）。p50 是 6 个样本的中位数，不应作严格统计推断。
6. **费用是 usage×公开标价的估算**：未计 ASR 转写可能的独立计费，未扣 100 万免费额度；`video_tokens` 仅以服务端返回为准，未从公开文档验证聚合公式。`representation_compact=normal` 未测。
7. **帧发送在 `speech_stopped` 停止**：没有测 commit 之后继续送帧的成功路径（实测会报协议错误）；生产如果要在回答生成期间继续送帧，必须自行解决 §5.3 的门控/限流并重新验证，不能直接引用本报告的 0 error。
8. **单帧基线是“在 speech_started 后抓的 1 帧”**：不是“把静态截图在开口前上传”，因此它代表一种可实现的快路径；不代表任意单帧时机都一定成功（§5.2）。
9. **未验证**：限流/高并发（本次 30 个顺序会话远低于 60 RPM/2M TPM）、长时间会话上下文累计（公开上限：196,608 总输入 Token；音频历史 100 轮/600 s；视频历史 50 轮/240 s）、`semantic_vad`、`representation_compact`、不同分辨率/压缩质量、真实 GUI 的 OCR/坐标任务。

## 8. 复现

```powershell
cd "D:\APP\deepseek\许愿池\luozi"
.\.venv\Scripts\python.exe experiments\qwen_continuous_eval.py --tag 20261217_main
# 只跑某个档位/题型：
.\.venv\Scripts\python.exe experiments\qwen_continuous_eval.py --conditions 10 --trials num_42,color_red --tag smoke
```

- 脚本：[`experiments/qwen_continuous_eval.py`](../experiments/qwen_continuous_eval.py)。首次运行会：用 Windows `System.Speech` 生成 `qwen_continuous/audio/{number,color}.wav`（若已有则复用），用 PIL 生成 `qwen_continuous/frames/*.jpg`。
- API Key：脚本通过 `server.load_api_key()` 从进程环境/Windows 用户环境变量读取；**仓库和结果目录中不保存 Key**。未设置 Key 时脚本会直接退出（不会发请求）。
- 产物：
  - [`qwen_continuous/runs.jsonl`](../experiments/qwen_continuous/runs.jsonl)：30 行，每行一次尝试的完整记录（含答案、真值、评分、耗时分解、usage、费用、帧/音频发送时间线、错误）。
  - [`qwen_continuous/summary.json`](../experiments/qwen_continuous/summary.json)（同 `summary_20261217_main.json`）：按档位聚合的 p50/均值/费用/错误。
  - [`qwen_continuous/traces/`](../experiments/qwen_continuous/traces/)：30 个 JSON，每个 run 的完整服务端事件时间线（相对 t0）。
  - [`qwen_continuous/run_log.txt`](../experiments/qwen_continuous/run_log.txt)：本次 30 次运行的终端日志（模型/档位/回答/耗时/Token/错误）。
  - [`qwen_continuous/frames/`](../experiments/qwen_continuous/frames/)：6 张纯合成测试图；[`qwen_continuous/audio/`](../experiments/qwen_continuous/audio/)：2 段 TTS 问题语音。均无真实桌面/私人内容。
- 运行环境：Windows 11，`luozi/.venv` Python 3.12.14，`websockets 17.4`，Pillow；系统语音 `Microsoft Huihui Desktop`；2026-12-17 执行。
- 参考：公开价格/限流/额度来自 [qwen3.8-omni-flash-realtime 模型页](https://help.aliyun.com/zh/model-studio/qwen3-8-omni-flash-realtime) 与 [模型调用价格](https://help.aliyun.com/zh/model-studio/billing-for-model-studio)（2026-12-17 访问）；协议约束（图片随 commit 提交、必须先发 audio、建议 1 张/秒、`representation_compact`）来自 [客户端事件](https://help.aliyun.com/zh/model-studio/client-events)、[WebSocket 接入](https://help.aliyun.com/zh/model-studio/omni-realtime-websocket-access)、[实时多模态](https://help.aliyun.com/zh/model-studio/realtime)。

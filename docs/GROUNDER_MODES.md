# 快眼模式：local（本机 GPU） vs api（在线千问）

> **2026-12-17 起：仅 API 模式（API-only）**。本地快眼模型、wheels、CUDA/torch 依赖以及 `use-local.cmd`、`requirements-grounding.txt`、模型下载/评估脚本已删除；本文中 local 模式的说明仅作历史归档，当前不可用。

从 v2.0.3-dev 起，“快眼”FastVisualPointer 的 grounding 后端可以二选一：

| | local（本机） | api（在线） |
|---|---|---|
| 模型 | Qwen3-VL-2B-Instruct 本地权重 | 默认 `qwen3-vl-plus`（OpenAI兼容接口） |
| 显存 | 约 4GB 常驻（预加载后本机 GPU 总占用约 5.2GB） | 不加载本地模型，GPU 仅剩系统/其他程序占用（实测约0.9GB） |
| 网络 | 不需要 | 每次定位需要联网 |
| Token | 不消耗线上 tokens | **每次定位消耗线上 tokens/额度**（慢脑 Qwen Realtime 照旧消耗） |
| 延迟 | 热 p50 约1.5s（合成），真机一次约2.8s | 实测一次 `visual_click` 约2.45s（qwen3-vl-plus） |
| 置信度 | mean_token_prob（已做阈值校准起点0.70） | 默认启发值0.85；非校准概率 |
| 适用 | 不想消耗快眼 tokens、显存充足 | **桌面卡顿/显存紧张，优先释放 GPU** |

当前发布默认：`api`（`grounder_mode.txt`），以解决 RTX 4050 6GB 上预加载本地快眼后桌面卡顿的问题。

> v2.1.0-dev 起 API 模式进一步加入：keep-alive Session、无 token 连接预热、8s TTL 结果缓存；ROI 裁剪虽然实测省 token 但真机出现误裁，**产品默认关闭 ROI**。详见 [LATENCY_OPTIMIZATION.md](LATENCY_OPTIMIZATION.md)。

## 一键切换

项目根目录 / 桌面版本文件夹中：

- `use-api.cmd`：切到在线 API，停止当前服务并重启
- `use-local.cmd`：切回本机 Qwen3-VL-2B，停止当前服务并重启（需要约7s加载）

两者都会写共享模式文件 `%APPDATA%\Luozi\grounder_mode.txt`，所以桌面版本和工作区版本的行为保持一致；脚本只含 ASCII，避免 PowerShell 编码问题。

也可以手动编辑：
- 环境变量 `LUOZI_GROUNDER_MODE=api|local`（最高优先级）
- 共享文件 `%APPDATA%\Luozi\grounder_mode.txt`
- 项目文件 `grounder_mode.txt`

改完模式必须重启后端（`stop.cmd` → `start.cmd`，或直接运行 `use-*.cmd`）。

## API 配置

| 环境变量 | 默认 | 说明 |
|---|---|---|
| `LUOZI_GROUNDER_API_MODEL` | `qwen3-vl-plus` | 在线视觉定位模型；可试 `qwen3.8-omni-flash`（自动关闭思考） |
| `LUOZI_GROUNDER_API_BASE` | `https://maas.qianwenaiapi.com/compatible-mode/v1` | OpenAI 兼容接口根地址 |
| `LUOZI_GROUNDER_API_TIMEOUT` | `45` | 秒 |
| `LUOZI_GROUNDER_API_MAX_WIDTH` | `1024` | 上传前最大宽度；超宽自动缩小并还原整屏坐标 |
| `LUOZI_GROUNDER_API_CONFIDENCE` | `0.85` | 模型未给显式 confidence 时使用的启发值 |
| `LUOZI_GROUNDER_API_KEEPALIVE` | `1` | 复用持久 requests.Session（HTTP keep-alive） |
| `LUOZI_GROUNDER_API_WARMUP` | `1` | warmup 发无 token GET `/models` 预热连接（401也仅表示已建连） |
| `LUOZI_GROUNDER_API_CACHE` | `1` | 同帧+同target成功结果缓存；`_CACHE_TTL`默认8s、`_CACHE_SIZE`默认32 |
| `LUOZI_GROUNDER_API_ROI` | `0`（v2.1产品默认关闭） | 空间词ROI裁剪；=1开启，真机“窗口位置词+保存按钮”曾误裁到相邻按钮 |
| `LUOZI_API_GROUNDER_PROMPT` | 内置 | 自定义 prompt，必须包含 `{instruction}` 且返回 `{"bbox_2d":[x1,y1,x2,y2]}`（0–1000） |

API Key 依次读取 `LUOZI_GROUNDER_API_KEY`、`DASHSCOPE_API_KEY` 环境变量、当前用户环境变量；不会写入日志或回显到错误信息。

## API 模式实测（2026-12-17）

- GPU：切 API 前本地模式占用约 **5244–5390MiB / 6141MiB**（仅剩约0.5–0.7GB空闲）；切 API 重启后占用 **867–890MiB**、空闲 **5031–5054MiB**
- 模式切换双向验证：
  - `use-local.cmd`: `grounderMode=local`, `grounderReady=true`, `grounderLoadMs=7250`，GPU占用回升到约5244MiB
  - `use-api.cmd`: `grounderMode=api`, `grounderReady=true`, `grounderLoadMs=0`，GPU占用降到约0.9GB
- 真机 `ui_gallery`“保存”任务（API模式 `qwen3-vl-plus`）：
  - 定位到保存按钮，仅点击 **1次**，`verified=true`，随即 `finish` 成功
  - 靶场 `btn_save=1`、`saved_snapshot=true`
  - `visual_click` 动作耗时 **2454ms**；`firstResponseMs=984ms`；脚本全程约5.39s（含会话启动）
- 模型调用量参考（合成1024×640图）：一次约 **729 prompt tokens**（其中图像642）+ **25 completion tokens**，实际费用以平台计费为准
- 单元测试（v2.1）：**597 tests OK（2 skipped）**，其中 `tests/test_api_grounder.py` 31个（keep-alive/warmup/缓存/ROI/回退/key脱敏，无真实网络）

## 已知限制 / 注意

- API 模式需要联网；网络失败或限流会返回 grounding 失败，不会自动回退本地（避免隐式占显存/费用）。
- API 模式默认 confidence=0.85 是启发值；`low_confidence` 保护在 API 模式主要只在解析失败/模型返回空时生效，模型给 bbox 即会通过阈值。
- API 模式的在线模型选择/坐标准确率尚未做完整 76 目标真机对比；当前 `qwen3-vl-plus` 是 GUI grounding 专用候选，实测保存按钮命中。
- 切到 local 前请确认显存空闲；如果同时有游戏/视频等占用，可能 OOM，可设 `LUOZI_GROUNDER_QUANTIZATION=4bit`。
- `use-*.cmd` 会重启服务：正在执行的动作会被终止；切换后重新开始监听即可。

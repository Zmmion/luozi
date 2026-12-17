# v0.6：长文本对话、长文本写入与结构化系统工具

> 版本：**0.6-snapshot**（正式版目标 1.0）  
> 日期：2026-12-17  
> 状态：已实现并通过自动化/真实接口验证；仍为快照版，能力边界见文末。

## 1. 为什么做

0.5-snapshot 是一个“看屏幕 → 找坐标 → 真实点按输入”的实时语音桌面助手，强项是通用视觉操作，但有三类明显限制：

1. **交互性低**：每一步都依赖截图 + 视觉定位 + 真实鼠标键盘，缺少窗口/剪贴板/控件等更直接的通道；
2. **适配性低**：不同软件界面只能靠视觉模型临场判断；
3. **长文本弱**：实时语音模型适合短回合听说与快速决策，不适合长输出/长对话；长文本若走工具参数，容易被截断或缺少上下文管理。

v0.6 的选择是**不推翻实时视觉主通道**，在旁边叠加两个稳定通道：

- **长文本通道**：独立文本模型 + 流式输出 + 本地聊天记录 + 长文本写入当前窗口；
- **结构化系统工具**：窗口列表/切换、剪贴板读写、UIA 读取当前窗口文字、打开链接；明确的系统指令可走本地快速路由，不必让视觉模型猜。

## 2. 长文本对话（ChatBrain）

模块：`chat_brain.py`。默认：

- 模型：`qwen3.8-omni-flash`（`LUOZI_CHAT_MODEL` 可覆盖）
- 端点：`https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions`（`LUOZI_CHAT_BASE` 可覆盖）
- `max_tokens=4096`（`LUOZI_CHAT_MAX_TOKENS` 可覆盖；支持长输出）
- `temperature=0.7`、`enable_thinking=false`
- 历史：`user`/`assistant` 成对记录，超过约 60000 字符裁剪最旧对话对（最新一对始终保留完整）；`reset()` 清空
- 持久化：默认 `%APPDATA%\Luozi\chat_history.json`（`LUOZI_CHAT_HISTORY` 可改路径；`0` 关闭）；坏文件自动容错
- 安全：API Key 不进日志/异常/历史文件；错误文本脱敏截断

HTTP API：

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/chat` | 返回 `messages`、`model`、`busy`、`max_tokens`、`has_key`（不含 API Key） |
| POST | `/api/chat` | body `{"text": "..."}`；返回 `application/x-ndjson` 流：`start` → 若干 `delta{text}` → `done{message,history_len}` 或 `error{message}`；与实时语音会话无关 |
| POST | `/api/chat/reset` | 清空对话历史；生成中返回 409 |
| POST | `/api/chat/insert` | body `{"text":"...","delay_ms":2500}`；默认 2.5s 后把文本粘贴到当前前台窗口 |

说明：

- 流式文本在模型正常结束且非空后才提交 user+assistant；失败/中断不污染历史；
- 同步 `iter_reply()` 在 FastAPI 线程池/StreamingResponse 中运行；同一时刻只允许一个生成回合（并发请求返回 409）；
- 长文本不经过实时模型的函数调用参数，因此不受其短回合输出风格限制。

实测（2026-12-17，本机，单次）：要求约 800 字中文短文，返回 **984 字、296 个 delta、13.2s**，`done` 正常，历史 2 条。该数据仅为开发验证，不是普遍性能/成功率承诺。

## 3. 长文本写入当前窗口

- 前端每条 assistant 消息有「复制」「插入当前窗口」；
- 插入调用 `POST /api/chat/insert`；后端 `engine.insert_text_to_active(text, delay=2.5s)` 通过执行器的剪贴板粘贴路径写入当前前台窗口；
- 为什么要延迟：点击按钮后焦点还在浏览器控制台，2.5 秒留给用户切到目标软件输入框；
- 粘贴保留中文/长文本；执行器在粘贴后尽量恢复用户原来的剪贴板；
- 限制：不是后台写入；如果 2.5 秒内没有切到正确输入框，文本会进入当时前台窗口；不会自动点击/寻找输入框。

## 4. 结构化系统工具

模块：`system_tools.py`。工具名：`get_windows`、`focus_window`、`read_clipboard`、`write_clipboard`、`read_window`、`open_url`。

| 工具 | 作用 | 备注 |
|---|---|---|
| `get_windows` | 列出可见、有标题的顶层窗口（hwnd/title/pid/bounds/是否前台，最多50，前台优先） | `include_own=true` 可含自身 |
| `focus_window` | 按标题/子串/hwnd 切换窗口，必要时恢复最小化并置前 | 受 Windows 前台锁/提权窗口限制，失败返回 `ok:false` |
| `read_clipboard` | 读取剪贴板文本，最多20000字 | 空/失败有明确错误 |
| `write_clipboard` | 写入剪贴板文本，最多20000字 | 空字符串=清空 |
| `read_window` | 读取目标/当前窗口的 UIA 文字（Name/Value/Text 去重，默认12000、最多20000字） | Windows UIA，`uiautomation` 懒加载；不可用/超时优雅降级；**跳过密码框** |
| `open_url` | 打开 http/https 链接 | 仅允许 http/https |

HTTP 接口：

- `GET /api/system/windows`
- `POST /api/system/focus` `{"target": "..."}`
- `GET /api/system/clipboard`
- `POST /api/system/clipboard` `{"text": "..."}`
- `POST /api/system/read-window` `{"target": "..."（可省略=当前前台）, "max_chars": 12000}`
- `POST /api/system/open-url` `{"url": "https://..."}`

### 明确系统指令快速路由

`try_structured_command(text)` 只在完整、明确的系统指令上匹配并执行（不经过实时模型/不需要启动实时语音）；例如：

- 列出所有窗口 / 有哪些窗口
- 切换到记事本窗口 / 把某某窗口切到前台
- 读取剪贴板 / 剪贴板里是什么
- 把「要写入的文本」复制到剪贴板 / 清空剪贴板
- 读取当前窗口的文字
- 打开 https://example.com

模糊、指代、复合、非 http(s) URL 的句子返回 `None`，继续交给实时模型；这是有意保守，避免误写剪贴板/误切窗口。快速路由目前覆盖的指令以测试矩阵为准。

### 与实时语音的关系

- **v0.6 已做**：显式系统指令快速路由 + REST/API 工具接口；主控制台文字框输入这些指令在未开始实时监听时也可用；实时语音会话的提示词/工具集保持稳定（未改纯视觉协议）；
- **尚未做（v0.7 方向）**：把结构化工具接入实时模型原生 function calling 与强制回退规划器（结构化优先 + 视觉兜底）、跨应用组合任务、按软件技能与长期记忆。当前不能宣称“所有桌面任务都自动优先走 UIA”。

## 5. 控制台 UI

- 新增通栏「长文本对话」面板（`static/chat.js` 独立 IIFE；`static/app.js` 未改）；
- 支持：历史恢复、流式增量显示、自动滚动/回到底部、字符计数、Ctrl+Enter 发送、停止生成、两步确认清空、复制（含非安全上下文回退）、插入当前窗口、错误重试/忙状态轮询、窄屏响应式；
- 聊天与实时语音监听互相独立，不依赖 WebSocket/开始监听；
- 新 id 与样式见 `static/index.html`、`static/style.css`；原 44 个 id 全部保留。

## 6. 验证

- **854 tests OK（3 skipped）**；新增：
  - `tests/test_chat_brain.py`：57 tests（SSE、错误、历史裁剪/持久化、脱敏等，全离线）
  - `tests/test_system_tools.py`：120 tests（窗口/焦点/UIA/剪贴板/URL/指令矩阵，mock OS；另有本机只读/临时窗口 smoke）
  - `tests/test_v06_integration.py`：17 tests（/api/chat NDJSON、错误/锁/校验、系统端点、engine 快速路由/插入）
  - `tests/test_chat_ui_contract.py`：17 tests（HTML/DOM/流解析/安全/响应式静态契约；Node 语法检查在无 node 环境 skip）
- 真实接口：
  - `qwen3.8-omni-flash` 流式短回复与 984 字中文长回答均通过；
  - `/api/system/windows`、`/api/system/clipboard`、`/api/system/read-window` 本机只读 smoke 通过；
  - 浏览器 E2E（mock 同契约、Edge headless）：5,784 字超长回答不丢字、XSS 字面显示、停止/复制/插入/错误/清空/响应式测试通过。
- 说明：`requirements.txt` 追加 `uiautomation>=2.0.29`（已安装到开发 `.venv`）；其缺失时 `read_window` 优雅降级，不影响其他功能。`httpx` 仅用于本地集成测试（未加入运行时依赖，缺失时测试 skip）。

## 7. 已知边界

1. 长文本通道是纯文本问答/写作：**不自动读取当前屏幕、文档、剪贴板**，没有文件上传、联网检索、RAG、长期记忆；用户需自己粘贴内容或先用系统指令读剪贴板/窗口；
2. 长文本“插入当前窗口”需要 2.5 秒内聚焦目标输入框，不是后台写入；
3. UIA 在 Chromium/自绘/游戏界面可读文字很少或为空，且不读取密码框；读取失败会明确返回错误/空，而非伪造；
4. 结构化工具的快速路由只匹配明确指令；实时模型原生调用结构化工具尚未接入；
5. 文本模型默认 `qwen3.8-omni-flash` 的长回答质量/速度/费用依赖 Qwen 服务；API Key 自备、按量计费；默认 `max_tokens=4096`，极端长文可调整 `LUOZI_CHAT_MAX_TOKENS`，但历史/耗时也随之增长；
6. 仅 Windows 10/11 x64 验证；未做移动端/其他系统；
7. 仍保留快照版定位：不宣称通用 AGI、全自动无错误或真实任务成功率。

## 8. 下一步（v0.7 方向，未发布）

- 将结构化工具接入实时模型/强制回退规划器（结构化优先、视觉兜底、状态验证）；
- 按软件/浏览器技能（Playwright/CDP、文件、办公文档等）；
- 文档读取/长文上下文注入、长期记忆与检索；
- 更精细的权限/确认/撤销与真实任务评测。

# 落子 Luozi Windows 安装说明（v0.6.1-snapshot 快照版；正式版目标 1.0）

本说明对应 GitHub Releases 里的安装包 `luozi-v0.6.1-snapshot-windows-installer.zip`。它包含完整源码、启动脚本、`install.cmd` / `install.ps1` 与说明；**不包含** `.venv`、模型权重和 API Key。当前为 **0.6.1 快照版**（在 0.6 的长文本对话、长文本写入、结构化系统工具之上，新增加实时自检监控与语义纠错），正式版目标 **1.0**。

## 1. 系统要求

- Windows 10/11 x64
- Python **3.12**（3.10–3.13 可尝试；推荐 3.12）
- 网络连接（安装依赖、调用在线模型 API）
- 你自己的 Qwen/DashScope API Key（`DASHSCOPE_API_KEY`，不要提交到任何文件）
- **仅 API 快眼**：不需要 NVIDIA GPU/本地模型；本地快眼模型/wheels/脚本已删除

> 当前机器原本没有全局 git；安装包不依赖 git，直接解压即可使用。

## 2. 安装步骤

1. 从 GitHub Release 下载 `luozi-v0.6.1-snapshot-windows-installer.zip`，解压到一个**不含空格/中文也可**的目录（例如 `D:\Apps\luozi`）。不要直接在压缩包里双击。
2. 双击 **`install.cmd`**。
   - 脚本会：查找 Python 3.12 → 创建 `.venv` → 安装 `requirements.txt` 依赖 → 隐私输入 `DASHSCOPE_API_KEY` 并写入 **Windows 用户环境变量**（不写入仓库文件）→ 创建桌面快捷方式 `落子 Luozi.lnk` → 设置 API 快眼模式。
   - 需要联网；pip 安装可能需要几分钟。
   - 如果不想现在输入 Key，可先留空；启动前自行设置环境变量 `DASHSCOPE_API_KEY` 即可。
3. 安装完成后双击 **`start.cmd`**（或桌面 `落子 Luozi.lnk`）启动：
   - 悬浮窗出现在屏幕右上角；
   - 完整控制台：运行 `start.ps1 -Dashboard`，或打开 `http://127.0.0.1:8766/`；
   - 首次使用请允许麦克风权限，然后开始说话。
4. 健康检查：`http://127.0.0.1:8766/api/status`，应看到 `grounderMode: "api"`。

命令行等价：

```powershell
# 在解压目录
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1
# 或跳过输入 Key（已有环境变量时）
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -SkipApiKey
# 仅检查 Python/目录，不安装
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -CheckOnly
# 安装后立刻启动
powershell -NoProfile -ExecutionPolicy Bypass -File .\install.ps1 -Start
```

## 3. 配置 API Key（不要写进文件/仓库）

推荐用 Windows 用户环境变量（安装脚本可代填）：

```powershell
[Environment]::SetEnvironmentVariable("DASHSCOPE_API_KEY", "sk-...", "User")
# 已运行的服务需重启；只对当前终端生效可用 $env:DASHSCOPE_API_KEY = "sk-..."
```

旧 `.env` 不会被启动脚本自动加载；`.env.example` 只是字段参考。

## 4. 启动/停止与模式切换

```powershell
.\start.ps1             # 启动（后台，8766端口，overlay+server）
.\start.ps1 -Dashboard  # 启动并打开控制台页面
.\stop.ps1              # 停止
.\use-api.cmd           # 在线 API 快眼（安装包默认；低显存）
```

本版本已移除本地快眼：`use-local.cmd`、`requirements-grounding.txt`、模型下载/评估脚本均不再提供；请始终使用 API 快眼。`docs/GROUNDING_MODELS.md` 等仅作历史研究归档。

## 5. 安装包包含 / 不包含

包含：

- 全部产品源码（`engine.py`、`action_planner.py`、`grounding/`、`overlay.py`、`server.py` 等）
- `static/` 控制台、`start.ps1`/`stop.ps1`/`use-api.cmd`
- `install.cmd` / `install.ps1` / `INSTALL.md` / `README.md` / `使用说明.txt` / `CHANGELOG.md`
- `docs/`、`tests/`、`tools/`、`benchmarks/`、`datasets/`、`experiments/`、`research/` 中的文本与小型数据（合计约10MB）
- `SECURITY.md`、`.env.example`、`.gitignore`、`.gitattributes`、`LICENSE`

不包含：

- `.venv`（数百MB~5GB，由 install 脚本在本机创建）
- 本地快眼模型权重/wheels/CUDA 依赖（已删除，不再支持本地模式）
- `.env`/API Key/日志/屏幕或录音数据/运行状态
- Git 历史（GitHub 仓库/`*.bundle` 另提供）

## 6. 首次使用建议

1. 先确认麦克风正常；`check_mic.py` 可检查。
2. 先说简单指令“打开微信”“打开 DeepSeek”“打开记事本”，验证应用启动/前台窗口校验。
3. 输入/点击前先看当前画面；不确定目标时助手应 `ask_user` 或说明，而不是乱点。
4. 运行单测：`.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"`，基线 **643 tests OK（2 skipped）**。

## 7. 卸载

- 关闭服务：`.\stop.ps1`；
- 删除解压目录（其中 `.venv` 也一并删除）；
- 删除桌面快捷方式 `落子 Luozi.lnk`（可选）；
- 删除用户环境变量：`[Environment]::SetEnvironmentVariable("DASHSCOPE_API_KEY", $null, "User")`（如不再使用）。

## 8. 安全与隐私

- 本产品会真实操作鼠标键盘，无二次确认；仅在受控环境运行，记住 Esc×2 紧急停止。
- 屏幕/音频会发送到配置的在线模型 API；敏感内容请勿在不可信环境使用。
- API Key 只应保存在用户环境变量/系统凭据管理器，绝不提交到仓库、安装包、日志或聊天记录。
- 详见 `SECURITY.md` 与 `docs/GIT_WORKFLOW.md`。

## 9. 常见问题

- **pip 安装失败/超时**：检查网络/代理；重试 `install.cmd`，或手动安装 `requirements.txt`。
- **没有 Python**：安装 Python 3.12，勾选 Add to PATH，再重新运行 `install.cmd`。
- **启动后提示缺少 Key**：设置 `DASHSCOPE_API_KEY` 用户环境变量并重启服务。
- **麦克风没声音**：Windows 隐私设置允许麦克风；`check_mic.py`；`/api/status` 看 `micName`。
- **本地快眼**：已删除，不再支持；请使用 API 模式（`use-api.cmd`）。

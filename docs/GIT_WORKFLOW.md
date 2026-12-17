# Git 仓库与推送说明（v2.3.1-dev）

本目录（`luozi/`）是落子 Luozi 的产品源码根目录。本文说明如何把它作为独立 Git 仓库管理、测试、发布与推送到远程。

## 1. 仓库内容与忽略项

已跟踪的核心内容：

- `engine.py` / `qwen_client.py` / `action_planner.py` / `vision_policy.py` / `vision_prompt.py` / `vision_stream.py` / `speculation.py` / `voice_intents.py`
- `grounding/`、`capture.py`、`executor.py`、`overlay.py`、`server.py`、`telemetry.py`
- `static/` 控制台页面、`tools/` 运维/发布脚本、`start.ps1`、`stop.ps1`、`use-api.cmd`、`use-local.cmd`
- `tests/`（643 tests）、`docs/`、`benchmarks/`、`experiments/`、`eval/`、`datasets/`、`research/` 中的文本/小型数据
- `README.md`、`使用说明.txt`、`CHANGELOG.md`、`VERSION`、`LICENSE`、`SECURITY.md`、`.env.example`

`.gitignore` 排除（**不要提交**）：

- `.venv/`（约5GB）、`__pycache__/`、`*.pyc`
- `research/grounding/models/`、`research/grounding/wheels/`、`research/freefall-src/`、`*.safetensors`、`*.bin`、`*.ckpt`（模型/研究克隆，数GB）
- 各类 `logs/`、`*.log`、`target_state.json`、`datasets/runtime/`、`benchmarks/out*/`、`experiments/vision_stream/out/`
- `.env`、`.env.*`（保留 `.env.example`）
- `*.zip`、`*.7z`、`*.bundle`（桌面发布包不进仓库）
- `.vscode/`、`.idea/`、`.pytest_cache/`、`Thumbs.db`、`.DS_Store` 等本机杂物

运行时开关 `grounder_mode.txt` 当前内容为 `api`，会被跟踪；`use-api.cmd` / `use-local.cmd` 会改写它，切换后工作区可能显示 modified，这是正常运行时状态。

## 2. 环境要求

- Windows 10/11 x64
- Python 3.12（开发环境 3.12.14）
- Git for Windows（`git --version` 可用）
- API 模式（默认）：在线 Qwen 兼容 API key（`DASHSCOPE_API_KEY`），可联网；显存占用低
- 本地快眼模式（可选）：NVIDIA GPU ~6GB，按 `requirements-grounding.txt` 安装 CUDA torch 等（见文件头注释）

### 安装 Python 依赖

```powershell
cd <repo>
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
# 可选本地快眼：按 requirements-grounding.txt 安装 CUDA torch 后再装该文件
```

### 配置 API Key（不要写进仓库）

推荐写入 Windows 用户环境变量（服务启动时 `server.py/load_api_key()` 会读取）：

```powershell
[Environment]::SetEnvironmentVariable("DASHSCOPE_API_KEY", "sk-...", "User")
# 已打开的终端/服务需重启才能读到；也可只对当前进程设置 $env:DASHSCOPE_API_KEY
```

`api_grounder._load_api_key()` 的读取顺序：`LUOZI_GROUNDER_API_KEY` → `DASHSCOPE_API_KEY`（进程环境）→ Windows 用户环境变量 `DASHSCOPE_API_KEY`。

> `.env.example` 只是字段参考；启动脚本**不会自动加载 `.env`**。不要把真实 key 填进 `.env.example` 并提交。

## 3. 启动与自检

```powershell
# 默认 API 快眼模式（grounder_mode.txt=api）
.\use-api.cmd
# 或本地 GPU 快眼（首次需下载/安装额外模型与 CUDA 依赖）
.\use-local.cmd

# 启动服务（后台，overlay + 8766 端口）
.\start.ps1
# 可选打开完整控制台
.\start.ps1 -Dashboard
```

健康检查：`http://127.0.0.1:8766/api/status`（`phase`/`grounderMode`/`fallbackPlanner` 等）。

## 4. 测试

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_*.py"
```

当前基线（v2.3.1-dev）：**643 tests OK（2 skipped）**，约13s。2个 skipped 为需要真实桌面/交互的 opt-in smoke 测试，不会在普通单测中自动操作你的桌面。

重点模块：

- `tests/test_engine_vision_integration.py`（29）
- `tests/test_action_planner.py`（8，强制工具回退规划器）
- `tests/test_grounder_contract.py`（67）、`test_vision_policy.py`（80）、`test_vision_stream.py`（40）、`test_voice_intents.py`（168）、`test_speculation.py`（45）、`test_hedge.py`（20）等

## 5. 当前版本与关键配置

- `VERSION`：`2.3.1-dev`（见 `CHANGELOG.md` 顶部完整变更）
- 默认：API 快眼 `qwen3-vl-plus` + Realtime `qwen3.8-omni-flash-realtime`
- `LUOZI_PLANNER_FASTPATH=0`（v2.2.4 起因真实高置信误点关闭）
- `LUOZI_FALLBACK_PLANNER=1`：实时模型零工具文字回合 → `qwen3.8-omni-flash` Chat Completions `tool_choice=required`（`enable_thinking=false`）+ 截图/最近上下文 → 引擎直接执行工具；每轮最多4步
- `LUOZI_SYSTEM_APP_LAUNCH=1`：已知应用（微信/DeepSeek/WPS等）启动优先系统开始菜单快捷方式 + 前台窗口校验
- 所有开关/限制见根 [README.md](../README.md) 与 [使用说明.txt](../使用说明.txt)

## 6. 初始化 Git 仓库（本目录尚未初始化时）

```powershell
cd <repo>
git init -b main
git config user.name "Luozi Dev"
git config user.email "luozi-dev@users.noreply.github.com"
git add .
git status --short            # 检查：不应出现 .venv、models、*.zip、.env、日志
git commit -m "feat: import Luozi v2.3.1-dev with forced fallback planner"
git tag -a v2.3.1-dev -m "Luozi v2.3.1-dev"
```

提交前安全自查：

```powershell
git grep -nE "sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}" -- . ":!docs/GIT_WORKFLOW.md"
# 应无输出；如果命中真实密钥，立刻移除并轮换。
git ls-files | Select-String -Pattern "\.venv|models/|wheels/|\.zip$|\.env$|\.log$"
# 应无输出。
```

## 7. 推送到远程（GitHub / Gitee / 自建 Git）

1. 在代码托管平台创建一个**空仓库**（不要勾选自动生成 README/.gitignore，避免首次推送冲突），例如 `luozi`。
2. 在本目录添加远程并推送：

```powershell
git remote add origin https://github.com/<your-account>/luozi.git
# 或 git remote add origin git@github.com:<your-account>/luozi.git
git push -u origin main
git push origin v2.3.1-dev
```

3. 鉴权（任选其一，**不要把 token 写进仓库文件或提交信息**）：
   - GitHub 使用 **Fine-grained PAT**（仅该仓库 Contents: Read and write）作为 HTTPS 密码，配合 Git Credential Manager 保存；或
   - 安装 GitHub CLI 后 `gh auth login`，再 `gh repo create <name> --private --source . --push`；或
   - SSH key 添加到 GitHub 后使用 `git@github.com:...` remote。
   - Gitee/自建 Git：按其 HTTPS/SSH 地址替换 `origin`。

4. 以后更新：

```powershell
git add -A
git commit -m "fix: ..."
git push
```

## 8. 发布到本机桌面（与 Git 分离）

桌面版发布是本地运维动作，产物不进入 Git：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\release_to_desktop.ps1
```

会生成 `D:\User\Desktop\版本<X>-dev` 快照（保留旧版本），配合 `luozi-v<X>-dev-source.zip` 与快捷方式。详见 `tools/` 与 `CHANGELOG.md`。

### 8.1 Windows 安装包（GitHub Release 资产）

`v2.3.1-dev` 起提供可直接分发的安装包：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\tools\package_installer.ps1
```

产物（`D:\User\Desktop\luozi-v2.3.1-dev-windows-installer.zip`）包含全部源码 + `install.cmd` / `install.ps1` / `INSTALL.md`，不含 `.venv`/模型/密钥。最终用户解压后双击 `install.cmd`：

- 查找 Python 3.12（找不到可自动下载安装官方 Python 3.12）
- 创建 `.venv`、安装 `requirements.txt`
- 隐私输入 `DASHSCOPE_API_KEY` 并写入 Windows 用户环境变量（不写文件）
- 创建桌面快捷方式 `落子 Luozi.lnk`、设置 API 模式
- 之后双击 `start.cmd` 使用

GitHub Release `v2.3.1-dev` 附件：

- `luozi-v2.3.1-dev-windows-installer.zip`：推荐安装包（约5MB，需 Python+网络+自己的 API Key）
- `luozi-v2.3.1-dev-source.zip`：纯源码包
- `luozi-v2.3.1-dev.bundle`：完整 Git 仓库 bundle
- `SHA256SUMS.txt`：上面三个文件的 SHA-256

说明：安装包/Release 资产不进 Git 历史（`.gitignore` 排除 `*.zip`、`*.bundle`）。

## 9. 说明与限制

- 本仓库是 **Windows 桌面 agent**，不是纯离线模型包：不包含 `.venv`、模型权重、wheels、日志、屏幕/录音数据。
- 真实操作桌面无二次确认，仅应在受控环境运行；详见 [SECURITY.md](../SECURITY.md)。
- 已知能力边界（应用启动窗口校验、强制回退规划器 schema/悬浮窗保护、fastpath 默认关闭、催办已删除等）见 `CHANGELOG.md` 顶部 v2.3.1-dev、[FORCED_FALLBACK_PLANNER.md](FORCED_FALLBACK_PLANNER.md)、[APP_LAUNCH_VERIFICATION.md](APP_LAUNCH_VERIFICATION.md)。
- 原始 README 包含大量实验数据与历史版本记录；快速使用看本文第2–5节即可。

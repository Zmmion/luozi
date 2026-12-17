# 安全说明

- **不要提交 API Key、`.env`、日志、屏幕/录音数据或本机路径中的隐私文件。** `.gitignore` 已排除 `.env*`（`.env.example` 除外）、`.venv/`、模型权重/wheels、日志、运行时状态、发布 zip 等。
- API Key 从进程环境变量或 Windows 用户环境变量 `DASHSCOPE_API_KEY` 读取；`tools/switch_grounder.ps1` / `api_grounder._load_api_key()` 不会把密钥写入浏览器或源码。提交前请用 `git grep -nE "sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}"` 自查。
- 本产品会真实操作 Windows 桌面（鼠标/键盘），没有二次确认；请仅在受控机器上运行，并保留 Esc×2 紧急停止。高风险操作（删除、支付、发送消息等）需谨慎配置和使用。
- 屏幕画面/音频会发送到配置的在线模型 API（默认阿里云百炼 Qwen 系列）。敏感屏幕内容请勿在不可信环境使用，或改用 `use-local.cmd` 本地快眼（realtime/fallback 仍可能调用在线模型）。
- 发现密钥泄露：立即在服务商控制台吊销并轮换；不要只删除提交，必要时清理 Git 历史并强制推送。

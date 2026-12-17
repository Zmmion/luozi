# 打开应用类任务的验证与“微信→WPS”修复（v2.2.1-dev）

## 1. 用户报告与根因

用户说“打开微信”，助手却打开了快捷栏/任务栏中的 **WPS Office**，并声称“已打开微信”；用户说“你点错了/这是 WPS/微信。”后仍然反复点同一个位置。

恢复出的会话动作（`/ws get_snapshot`）：

1. `visual_click “桌面上微信图标” @ (121,625)px` → 实际物理≈(302,1563)，是任务栏中的 WPS 图标；WPS 打开。
2. `finish “已打开微信”` 被接受 → **false success**。
3. 用户指出错误后，模型用 fastpath 关闭 WPS（`approx_point≈(768,81)`，准确，两次成功），然后继续点击同一个“桌面上微信图标”位置，又打开 WPS。

根因不是单点 bug，而是链式缺口：

1. **API grounder 选错元素**：`qwen3-vl-plus` 在目标“微信图标”不可见/难辨认时把 WPS 图标当成了候选；API 模式默认 confidence=0.85 是启发值，不是校准概率，拦截不了。
2. **点击验证只看“画面是否变化”**：WPS 打开必然引起画面变化 → `verified=true`。
3. **错误纠正无效**：用户新说话会清掉旧重复点击 guard，模型原样重试同 target/位置，再次点同一 WPS 图标。
4. **finish 只看 verified**：没有检查实际前台窗口是否为目标应用，于是“已打开微信”被接受。

## 2. 修复内容（v2.2.1-dev）

### 2.1 应用启动的前台窗口验证

`engine._apply_app_launch_guard()`：

- 仅当目标/最新用户话语是**应用启动意图**时启用：
  - target 含 `图标/快捷方式/任务栏/托盘/开始菜单/桌面` 等，且能识别应用；或
  - 用户话里有 `打开/启动/运行/唤起/open/launch/start`，target 指向该应用。
- 已知应用别名组 23 组（微信/WeChat/weixin、企业微信、WPS、QQ、钉钉、飞书、Chrome、Edge、记事本、计算器、设置、资源管理器、回收站、终端、网易云音乐、腾讯会议等），**最长/特定别名优先**（企业微信 ≠ 微信）。
- 点击成功后读取真实前台窗口标题（Win32 `GetForegroundWindow` + `GetWindowTextW`）：
  - 标题匹配目标应用 → `verified=true`、`reason=app_launch_window_verified`、`appWindowVerified=true`，回执含 `foregroundWindow/expectedApp`。
  - 标题非空但不匹配 → `verified=false`、`needs_clarification=true`、`reason=app_launch_window_mismatch`、`wrong_app=true`；回执含真实 `foregroundWindow`、`expectedApp` 和明确 hint：
    > 前台是“WPS Office”，不是目标应用“微信”。很可能点错了图标；不要原样重复 target/位置，也不要声称已打开；请重新看图标文字/外观，可 Win 搜索应用名，或 ask_user。
  - 窗口标题为空/不可读 → 回退现有视觉证据，不误拒。
- **普通应用内控件不触发**：“WPS Office 窗口右上角的关闭按钮”/“微信输入框”等，即使旧用户话里有“打开微信”，只要 target 不是启动意图且不是同名应用，就不会被误判成启动验证。
- fastpath（慢脑 approx_point 直点）成功点击后也走同一应用验证；**画面变化不再单独等于“打开成功”**。

### 2.2 错误应用保护（wrong-app guard）

- 不匹配时记录 `_last_unverified_click`（含 `wrong_app=True`、实际标题、预期应用）与 `_wrong_app_memory`。
- 用户新说话/新输入**不再清除 wrong-app guard**（普通未验证点击仍按旧逻辑清除）；默认保护窗口 120s。
- 同一 target/位置再次点击 → `duplicate_click_blocked`，hint 明说“上次这里打开的是 WPS，不是微信”；需要点真正匹配的图标或改用 Win 搜索/ask_user。
- 换成不同位置/不同 task 可正常继续；点击其它应用内按钮（如关闭 WPS）不会继续带着旧预期。

### 2.3 finish 闸门

- 最近一次 visual_click 是应用启动时记录 `_last_click_app_guard`。
- `finish(success=true)` 前（现有证据检查通过后）再读前台窗口：若不匹配预期应用 → `finish_rejected_wrong_app`，message/hint 指明真实前台窗口；不允许声称已打开目标应用。
- 若前台窗口已变为目标应用则允许 finish。

### 2.4 Grounder prompt 收紧

API prompt 现在明确：

- 必须匹配真实图标/logo/文字/标签，不能只选附近的相似控件；
- 应用图标必须是指定应用；**不得用 WPS/Word/Explorer 等替代微信**；
- 精确目标不可见时返回 `{"bbox_2d": null}`，不要猜。

## 3. 验证

### 2.5 v2.2.2 系统启动器兜底（继续修复）

- 诊断：本机**微信已安装**（`D:\APP\Weixin`，4.2.1.11），开始菜单存在 `C:\ProgramData\Microsoft\Windows\Start Menu\Programs\微信\微信.lnk`，但微信不在任务栏，公共桌面快捷方式也不在自定义桌面 `D:\User\Desktop`；桌面图标又被窗口遮挡，所以纯视觉看不到微信。Win 搜索输入“微信”回车能正常打开（前台标题“微信”）。
- `engine._try_system_app_launch_sync(target)`：对识别为应用启动意图的 `visual_click`：
  1. 从开始菜单 Programs 下按应用别名找 `.lnk`（排除卸载项，微信优先于企业微信）；
  2. `os.startfile(path)` 启动；
  3. 等真实前台窗口标题匹配预期应用（默认4s，`LUOZI_SYSTEM_LAUNCH_TIMEOUT_S`）；
  4. 成功 → `ok/executed/verified=true`、`reason=app_launched_via_system`、`system_launcher=true`、`foregroundWindow/expectedApp`；**不点图标、不等grounding**；
  5. 找不到/启动超时 → 回退原视觉路径（窗口验证与wrong-app guard照旧）。
- 只用于已知应用启动意图；其它窗口内操作仍纯视觉。`LUOZI_SYSTEM_APP_LAUNCH=0` 可关闭，严格用视觉点图标。
- 键盘 Win 搜索路径也补强：最新用户话是纯“打开X”时，finish 会读前台窗口标题，若不匹配目标应用 → `finish_rejected_wrong_app`。
- 单测：`test_system_app_launcher_opens_wechat_without_visual_click`（不产生任何 mouse click、不调用 grounder，完成并 finish 成功）、`test_finish_rejected_for_keyboard_launch_when_wrong_app_foreground`。
- 环境辅助：已把公共桌面 `微信.lnk` 复制到 `D:\User\Desktop\微信.lnk`，使桌面图标可见（可作为纯视觉路径备用）。

### 3.1 自动化（`tests/test_engine_vision_integration.py` 17→21）

- `test_app_launch_wrong_window_is_not_verified_and_blocks_repeat`：
  - 像素变化（WPS 打开）但窗口标题 WPS → `verified=false`、`reason=app_launch_window_mismatch`、hint 含 WPS+微信、`foregroundWindow=WPS Office`、`expectedApp=微信`；
  - finish 被拒 `finish_rejected_unverified`；
  - 新用户 `speech_started` 后 wrong-app guard 仍在；同 target 重试 → `duplicate_click_blocked`、没有第二次物理点击。
- `test_app_launch_matching_window_is_verified_and_finish_allowed`：微信窗口标题匹配 → verified/app_launch_window_verified、finish 允许。
- `test_finish_rejected_when_foreground_app_mismatch`：finish 时前台 WPS → `finish_rejected_wrong_app`。
- `test_expected_launch_app_heuristics`：桌面微信图标/绿色图标+打开微信→微信；WPS 窗口关闭按钮不误判；标题别名匹配。
- 全仓 **629 tests OK（2 skipped）**（v2.2.2 新增2个应用启动测试）。

### 3.2 v2.2.1 修复后的真机复测（当时未完全成功）

输入“打开微信。”：

- 第一次 `visual_click` 选“任务栏上微信的图标”@frame(18,627)（不再选 WPS 图标）；没有可见变化 → 未 verified，应用窗口验证失败；
- 模型随后尝试 **Win 搜索 → 输入“微信” → 回车 → wait → alt+tab → wait → 点击任务栏微信图标**，均未观察到确认变化；
- 会话在时限内停止：`finishSummary=null`、没有“已打开微信”的虚假 finish、**没有打开 WPS**。这是一次诚实的未完成。
- 说明：当前机器任务栏中看不到确定的微信图标，Win 搜索也未能在这个时间窗内唤起；WeChat 是否安装/可通过搜索启动需用户确认。本轮修复的目标是“不许点错还报成功/不许反复点错处”，不是凭空找到不存在的图标。

### 3.3 v2.2.2 真机复测（最终成功）

关闭微信后输入“打开微信。”：

- 模型动作：`press_key win` → `type_text “微信”` → `press_key enter` → `wait 2s` → `finish “微信已打开。”`
- 读取真实前台窗口标题：**“微信”**；进程 `Weixin` 主窗口标题“微信”；`finishSummary=“微信已打开。”`
- 全程没有点击/打开 WPS，没有误点，没有虚假成功。
- 说明：本次模型自己选择了 Win 搜索路径（未走 visual_click 系统兜底），但两条路径都已验证：系统兜底有单测+本机快捷方式实测，Win 搜索已真机成功；无论走哪条，finish 都要求前台窗口是目标应用。

### 3.4 v2.2.4 增补：DeepSeek 别名与真机

- 真机“打开DeepSeek。”会话曾出现：fastpath 高置信 approx_point=(158,109) 两次点中有道的 AI 功能，误报 DeepSeek；用户纠正后模型只文字承诺不操作。
- 修复：`APP_TITLE_GROUPS` 新增 DeepSeek（deepseek harness/deepseek/deep seek/deep sick/deep six/deep sleep）；v2.2.4 默认关闭 fastpath；催办扩大到位置纠正类话语。
- 重新用新码输入“打开DeepSeek。”：模型走 `Win → 输入 DeepSeek → Enter → wait2s → finish`；前台窗口“查找 Git 上的 Freefall — DeepSeek Harness”包含 DeepSeek → pure-launch finish guard 通过；`finishSummary=“已打开 DeepSeek。”`；`fastpath.used=0`、无有道误点。

## 4. 限制

- 仅对已知应用别名+启动意图生效；未覆盖的 App 仍靠通用像素验证。
- 前台标题为空/不可读时回退视觉证据。
- 若错误点击打开的是未知应用或页面内跳转、返回桌面等，窗口校验可能不触发；页内任务仍需更强状态 verifier。
- 不知道该图标是否真正正确，只是阻止错误宣称；找不到时应 Win 搜索或 ask_user。

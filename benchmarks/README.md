# 落子 v2.0 · 纯视觉 UI 交互基准靶场（ui_gallery）

> 一个**独立于旧 `test_target.py`** 的、可重复的 Windows 原生 Tkinter 测试靶场：
> 31 个常驻可交互目标 + 3 个下拉浮层选项 + 2 个模态弹窗按钮 = **36 个带 ground truth 的目标**。
> 布局由 `--seed` 决定（同 seed 完全可复现），每次交互实时更新 `state.json`；
> 内置 **6 个参考任务**（单步 / 多步 / 纠错恢复）与纯函数评测 `evaluate_task`。

![靶场初始界面（seed 2026，1000×620）](screenshots/gallery.png)

| 下拉浮层展开 | 模态弹窗打开 |
| --- | --- |
| ![下拉浮层](screenshots/dropdown_open.png) | ![确认弹窗](screenshots/dialog.png) |

![填写后状态（备注、勾选、每周）](screenshots/filled.png)

截图由真实 Tk 窗口 + 真实鼠标/键盘输入得到（见 §8），只截取窗口客户区，不含桌面其它内容。

---

## 1. 文件与角色

| 文件 | 作用 |
| --- | --- |
| `benchmarks/ui_gallery.py` | 靶场本体：**纯布局** `build_layout` + **纯状态机** `GalleryModel` + Tk 渲染/交互 + CLI + headless 自检。只用标准库（tkinter）。 |
| `benchmarks/run_ui_gallery_smoke.py` | **可选**的真实鼠标/键盘 smoke test（必须显式 `--yes`，默认只打印计划）。复用仓库现有 `luozi/executor.py`。 |
| `benchmarks/README.md` | 本文件：设计、目标表、运行、schema、评测公式、DPI/坐标注意事项。 |
| `benchmarks/out/` | 运行产物（默认输出目录，运行时生成）：`groundtruth.json`、`state.json`、`state_history.jsonl`、`saved.json`、`gallery_stderr.log`。 |
| `benchmarks/out/smoke/` | 一次真实输入 smoke 的完整证据（11/11 PASS；见 §8、§11）。 |
| `benchmarks/screenshots/` | 上述四张真实截图。 |
| `tests/test_ui_gallery.py` | headless `unittest` 测试（71 项），不创建 Tk 窗口、不移动鼠标。 |

设计原则：**布局与状态机是纯函数**，可在无显示器/CI/其它进程中直接测试和生成 ground truth；
Tk 只负责绘制、收事件、落盘。`--list-groundtruth` 与 `--self-test` 都不会创建窗口。

---

## 2. 靶场内容

设计稿为 **1000×620**（深色面板、高对比文字、无外部图片/emoji 依赖：图标全部用 Canvas 几何图形绘制）：

```
┌ 标题：落子 · 视觉交互基准靶场            [seed 2026] ┐
├ 纯图标（无文字）  6 个 148×84 卡片                     ┤
├ 图标 + 文字      6 个应用卡片（日历/邮件/音乐/相机/天气/地图）┤
├ 文字按钮 5 个（分享/导出/刷新/复制/新建）  输入框 2 个（备注/搜索）┤
├ 文字链接 4 个（服务条款/联系我们/隐私政策/帮助中心）  复选框 3 个 ┤
├                                            下拉：通知频率 ▾ ┤
├ 主要操作：保存 / 确认提交 / 重置 / 打开确认对话框   实时状态卡 ┤
└ 页脚提示                                                     ┘
```

* **随机位置模式**：`icons(6)`、`apps(6)`、`text_buttons(5)`、`links(4)`、`entries(2)`、`checkboxes(3)`
  这 6 组的目标在各自固定槽位内按 `random.Random(seed)` 做置换；**内容/ID 与 seed 无关，只有位置变**。
  底部 4 个动作按钮、下拉触发按钮、浮层选项与弹窗坐标固定，便于形成稳定任务路径。
  默认 `seed=2026`。布局里的 `slot_order`、`targets[*].slot` 记录了置换结果，便于核对。
* 某些 seed 的置换可能偶然与另一 seed 相同；同 seed 必然逐字节一致（含 `bbox`、`slot_order`）。
* 窗口默认 **置顶**（`--no-topmost` 可关），`resizable(False, False)`。
* 所有常驻目标的 bbox **两两不重叠**；下拉浮层与弹窗是条件覆盖层，见 §2.2。
* 窗口可大于设计稿：`--geometry WxH` 会按 `scale = min(W/1000, H/620)` 整体等比缩放并居中，
  字体用负数字号（像素）同步缩放；最小 `760×480`。布局自检覆盖 `760×480`～`1400×760` 多种尺寸。

### 2.1 目标类型表（`kind`）

| `kind` | 数量 | 目标 id / 可见内容 | 交互与期望状态（`expected` / `state_key`） | 条件 |
| --- | ---: | --- | --- | --- |
| `icon` | 6 | 纯图标，无文字：红圆 / 蓝方 / 绿三角 / 黄五角星 / 紫菱形 / 粉六边形；id `icon_red_circle`、`icon_blue_square`、`icon_green_triangle`、`icon_yellow_star`、`icon_purple_diamond`、`icon_pink_hexagon` | 点击 → `click_counts.<id>` +1（`effect: increment`） | 常驻 |
| `icon_label` | 6 | 彩色圆角方块 + 自绘 glyph + 中文说明：`app_calendar` 日历、`app_mail` 邮件、`app_music` 音乐、`app_camera` 相机、`app_weather` 天气、`app_maps` 地图 | 点击 → `click_counts.<id>` +1 | 常驻 |
| `text_button` | 5 | 左侧 5 个文字按钮：`btn_copy` 复制、`btn_new` 新建、`btn_refresh` 刷新、`btn_export` 导出、`btn_share` 分享 | 点击 → `click_counts.<id>` +1 | 常驻 |
| `link` | 4 | 蓝色下划线文字链接：`link_help` 帮助中心、`link_privacy` 隐私政策、`link_terms` 服务条款、`link_contact` 联系我们 | 点击 → `click_counts.<id>` +1 | 常驻 |
| `text_button`（动作） | 4 | 底部：`btn_save` 保存、`btn_confirm` 确认提交、`btn_reset` 重置、`btn_open_dialog` 打开确认对话框 | 见下方“动作按钮”表 | 常驻 |
| `entry` | 2 | 单行输入框：`entry_note`（上方 caption “备注”）、`entry_search`（caption “搜索”）；字段本体无文字 | 点击聚焦、键入/粘贴 → `entry_text.note` / `entry_text.search` 变化，`dirty` 重算；**不计 click_counts、不写 action_log** | 常驻；弹窗/下拉展开时不可编辑 |
| `checkbox` | 3 | 自绘方框 + 文字：`checkbox_notify` 启用通知、`checkbox_auto_backup` 自动备份、`checkbox_show_hints` 显示提示 | 点击 → `checkboxes.notify` / `auto_backup` / `show_hints` 取反；`click_counts.<id>` +1；`dirty` 重算 | 常驻 |
| `dropdown` | 1 | `dropdown_frequency`：显示 “通知频率：请选择” / “通知频率：每周”… + 箭头 | 点击**切换**下拉浮层：`dropdown_open` 取反；`click_counts.dropdown_frequency` +1；`last_action.menu_open` 记录开/关 | 常驻；弹窗打开时不可点 |
| `dropdown_option` | 3 | 浮层选项：`option_daily` 每天、`option_weekly` 每周、`option_never` 从不 | 点击 → `selected_option = 每天/每周/从不`，`dropdown_open=false`；`click_counts.<option_id>` +1；`dirty` 重算；`last_action.action = select_option` | **仅 `dropdown_open=true`** |
| `popup_button` | 2 | 弹窗按钮：`popup_apply` 应用、`popup_cancel` 取消 | 点击 → `dialog_open=false`，`dialog_result = applied/cancelled`，`click_counts.<id>` +1 | **仅 `dialog_open=true`**，独立 Toplevel |

合计：**31 常驻 + 3 下拉选项 + 2 弹窗按钮 = 36 个 ground-truth 目标**；
`click_counts` 有 **34** 个键（36 减去 2 个 `entry`）。

**动作按钮**（均为 `text_button`，区别在 `role` / `variant` / `expected.effect`）：

| id | 可见文字 | 点击后的状态转换 |
| --- | --- | --- |
| `btn_save` | 保存 | `click_counts.btn_save++`；`saved_snapshot = 当前表单`；`dirty=false`；UI 写 `saved.json`（`schema`、`seed` + 快照三字段） |
| `btn_confirm` | 确认提交 | `click_counts.btn_confirm++`；不改表单；不关闭下拉/弹窗（弹窗/下拉打开时本按钮不可点） |
| `btn_reset` | 重置 | `click_counts.btn_reset++`、`reset_count++`；清空两个输入框、三个复选框、`selected_option`、`dialog_result`、`dropdown_open`；**保留** `click_counts`、`action_log`、`reset_count`、`saved_snapshot` 与 `saved.json`；随后 `dirty = (空表单 != saved_snapshot)` |
| `btn_open_dialog` | 打开确认对话框 | `click_counts.btn_open_dialog++`；`dialog_open=true`；UI 创建模态 Toplevel 并 `grab_set`，实测回填 `popup.client_origin_on_screen` / `popup.targets[*].screen_*` |

**`entry` 的坐标细节**：`bbox == input_bbox ==` 可输入的字段本体（不含上方 caption）；`center` 落在字段正中，
点击必然聚焦输入框。上方 “备注”/“搜索” 是画在 bbox 外的 caption，记录在 `caption` 字段（`caption_position: "above_bbox"`）；
因而 `visible_text` 为 `""`。`input_center` 与 `center` 相同，保留字段是为了 schema 统一。

### 2.2 条件目标、浮层遮挡与模态规则

* **静态目标**（`targets`）：31 个，bbox 两两不重叠、全部在窗口客户区内。
* **下拉浮层**（`dropdown_menu`）：`dropdown_open=true` 时画在主 Canvas **最上层**，
  覆盖 `btn_open_dialog` 的右半部分与状态卡左半部分（有意为之；面板区域 `[492,462,484,120]` @1000×620）。
  此时只有 `dropdown_menu.targets` 的 3 个选项可点：
  * 点选项 → 选中并收起；
  * 再点触发按钮 → 收起（计一次 `click_counts.dropdown_frequency`）；
  * 点浮层空白/菜单外任意静态目标 → **只关闭菜单**，不激活被点目标（`close_dropdown` 日志，不计点击）；
  * 点输入框/按 Esc → 关闭菜单（不计点击）；
  * 菜单展开时模型层拒绝其它目标的激活/输入（`InvalidActionError`），UI 也按上述规则处理。
* **模态弹窗**（`popup`）：独立 Toplevel，居中盖在主窗口上并 `grab_set()`；`dialog_open=true` 时主窗口全部目标/输入框不可操作
  （模型层抛 `InvalidActionError`；UI 侧由 grab 拦截）。只应操作 `popup.targets`：
  * “应用” → `dialog_result="applied"`；“取消” → `dialog_result="cancelled"`；两者 `dialog_open=false`、计各自点击次数、不改表单。
  * **Esc / 弹窗标题栏关闭按钮** → `dialog_result="cancelled"`、`dialog_open=false`，但**不计** `click_counts.popup_cancel`；
    `action_log` 追加 `{"action":"dismiss_dialog","target_id":null,...}`。评测 `dialog_result` 时与点击“取消”等效；
    评测“是否点中取消按钮”时用 `click_counts.popup_cancel`。
  * 弹窗打开期间不能操作下拉或主窗口；`btn_open_dialog` 不能在下拉展开时打开弹窗。
* 优先级：`dialog_open` > `dropdown_open` > 普通状态。重置按钮在弹窗/下拉打开时不可点（先关闭/选择）。

---

## 3. 运行说明

### 3.1 环境

* Windows 10/11，Python 3.12 + Tk 8.6；本机用仓库现有 venv（**不安装任何新包**）：
`D:\APP\deepseek\许愿池\luozi\.venv\Scripts\python.exe`（原 v1 环境已迁入 v2 的 `.venv`）。
* `ui_gallery.py` 只依赖标准库（`tkinter`、`ctypes` 等），不需要 Pillow / pyautogui / pytest。
* smoke 脚本复用 `luozi/executor.py`（pyautogui / pyperclip 已在 venv 中）。

以下命令默认在 **`D:\APP\deepseek\许愿池\luozi`** 下执行（`cd` 到该目录）。

### 3.2 启动真实靶场

```powershell
cd D:\APP\deepseek\许愿池\luozi
.\.venv\Scripts\python.exe benchmarks\ui_gallery.py
# 指定 seed / 几何 / 输出目录 / 8 秒后自动关闭
.\.venv\Scripts\python.exe benchmarks\ui_gallery.py --seed 2026 --geometry 1000x620+80+60 --out-dir benchmarks\out --auto-close-after 8
```

* 正常运行会打开置顶窗口；**关闭窗口**（或 `--auto-close-after` 到点）即退出，退出码 0，不留后台进程。
* **不会自动点击真实桌面**。
* 每次启动：创建 `--out-dir`（默认 `benchmarks/out/`）；**删除上一轮的 `saved.json`**；截断并重写
  `state_history.jsonl`；写初始 `state.json` 与 `groundtruth.json`（含实测 `window.client_origin_on_screen`）。
  `--auto-close-after` 秒到即关窗；`0`（默认）表示不自动关。
* 启动信息（seed / 窗口尺寸 / 客户区原点 / 目标数 / out_dir / DPI 模式 / 文件路径）打印到 **stderr**；
  stdout 为空（`--list-groundtruth`/`--self-test` 才用 stdout 输出 JSON）。
* 若请求的客户区尺寸被 WM 改成别的值（正常不会），会按实际尺寸重建布局并在 stderr 说明。

### 3.3 CLI 参数（`ui_gallery.py`）

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--seed INT` | `2026` | 布局随机种子；同 seed 布局逐字段一致；不同 seed 置换不同（内容不变） |
| `--geometry WxH[+X+Y]` | `1000x620+80+60` | 窗口客户区 `WxH`（物理像素，≥`760×480`）+ 外框左上角 `+X+Y`；**只写 `WxH` 则运行时在屏幕居中**。`+X+Y` 是 Tk 外框位置，不是客户区原点；客户区原点以 GT 实测为准。窗口会被夹紧到主屏内。 |
| `--out-dir PATH` | `benchmarks/out` | 产物目录；不存在会创建 |
| `--auto-close-after SECONDS` | `0` | >0：真实窗口 N 秒后自动关闭（0=不自动关）；负数报错退出 2。用于自动化兜底 |
| `--list-groundtruth` | 关 | 不创建 Tk 窗口、不写文件；向 stdout 打印纯布局 groundtruth JSON（所有 `screen_*`、`client_origin_on_screen` 为 `null`，popup 未打开），退出 0 |
| `--self-test` | 关 | 不创建窗口；跑 36 项 headless 自检（多尺寸/多 seed 布局、冲突检测、groundtruth 映射、状态机、6 个参考任务），stdout 打印 JSON 报告，stderr 打印 `SELF-TEST: OK/FAILED`；退出 0/1 |
| `--no-topmost` | 关 | 不置顶（默认置顶，便于抓屏） |
| `--no-dpi-aware` | 关 | 不调用 Windows DPI awareness（不推荐，见 §7） |
| `--version` | — | 打印 `luozi ui_gallery 2.0` |

退出码：`0` 正常/自检通过/列表成功；`1` `--self-test` 有失败项；`2` 参数/几何/Tk/输出目录错误。
`--list-groundtruth` / `--self-test` 可与 `--seed`、`--geometry` 组合（自检只用 seed 与默认尺寸列表）。

### 3.4 纯逻辑模式（无需窗口/显示器）

```powershell
# 1) 查看某个 seed/尺寸的布局与全部元数据（跳转到 JSON 查看）
.\.venv\Scripts\python.exe benchmarks\ui_gallery.py --list-groundtruth --seed 2026 > "$env:TEMP\gt_static.json"
# 2) headless 自检（退出码 0 = 通过）
.\.venv\Scripts\python.exe benchmarks\ui_gallery.py --self-test
# 3) 单元测试（pytest 未安装，用 unittest；71 项，约 0.07s）
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_ui_gallery.py" -v
```

`--list-groundtruth` 的 JSON 与运行时 `out/groundtruth.json` 的差别只有：`window.client_origin_on_screen` 及所有
`screen_*` 为 `null`，`popup.client_origin_on_screen` 为 `null`（弹窗尚未打开）。

### 3.5 对上层 agent / 执行器的使用方式

1. 启动 `ui_gallery.py --out-dir <dir> [--auto-close-after N]`（后台进程）。
2. 轮询 `<dir>/groundtruth.json`：等到出现且 `window.client_origin_on_screen` 非空、`<dir>/state.json` 可读。
3. 纯视觉 agent 只看**截图**（不读 GT）；评测器用 `<dir>/groundtruth.json` 判命中、用 `<dir>/state.json` 判任务成功。
4. 若模型给出的是整屏截图坐标：`client_x = screen_x - origin_x`，`client_y = screen_y - origin_y`（见 §7）。
5. 任务结束（或超时）后关闭窗口/结束进程；不要留下置顶窗口。

---

## 4. 输出文件与 schema

默认目录 `benchmarks/out/`（`--out-dir` 可改）：

| 文件 | 写入时机 | 内容 |
| --- | --- | --- |
| `groundtruth.json` | 启动时写；弹窗每次打开时更新 popup 屏幕坐标 | 布局 + 目标 + 任务 + 汇总（见 4.1） |
| `state.json` | 启动时写；**每次**状态变化后原子替换（点击/输入字符/勾选/选择/保存/重置/开关菜单等） | 当前完整状态（见 4.2） |
| `state_history.jsonl` | 启动时截断重写；每次状态变化追加一行 `{"seq": n, "state": {...}}` | 全过程回放，用于纠错/恢复/尝试次数分析 |
| `saved.json` | 点击“保存”时写（重置不删、下次启动删除） | 已保存快照（见 4.4） |
| `gallery_stderr.log` | 仅 smoke 脚本重定向 | 靶场 stderr 日志（smoke 证据目录里） |

### 4.1 `groundtruth.json`（schema：`luozi.ui_gallery.groundtruth/v1`）

顶层字段：

| 字段 | 说明 |
| --- | --- |
| `schema` / `benchmark` / `version` | `luozi.ui_gallery.groundtruth/v1` / `luozi-ui-gallery` / `2.0` |
| `seed` | 布局 seed |
| `generated_by` | `luozi/benchmarks/ui_gallery.py` |
| `coordinate_space` | 固定 `"window_client_px"` |
| `coordinate_note` | 中英文坐标约定说明（与 §7 一致） |
| `window` | `width`/`height`（客户区物理像素）、`design_width`/`design_height`（1000/620）、`scale`、`client_origin_on_screen`（`[sx, sy]` 或 `null`） |
| `targets` | 31 个常驻目标（见下） |
| `dropdown_menu` | 下拉浮层：`id`、`owner`、`visible_when: {"dropdown_open": true}`、`panel_bbox`、`screen_panel_bbox`、`targets`（3 个选项，同主窗口客户区坐标 + 原点） |
| `popup` | 模态弹窗：`id`、`window_title`、`heading`、`body`、`modal: true`、`width`/`height`（弹窗客户区）、`scale`、`client_origin_on_screen`（弹窗首次打开时回填）、`targets`（2 个 popup_button，bbox 相对**弹窗客户区**） |
| `tasks` | 6 个参考任务（id/difficulty/instruction/checks/artifact/reference_actions） |
| `slot_order` | 各组从槽位 0 开始的 id 顺序（`icons`/`apps`/`text_buttons`/`links`/`entries`/`checkboxes`） |
| `summary` | `static_target_count: 31`、`dropdown_option_count: 3`、`popup_target_count: 2`、`total_target_count: 36`、`kinds` 计数 |

目标通用字段：

| 字段 | 说明 |
| --- | --- |
| `id` | 稳定 id（见 §2.1）；同一次运行内唯一；跨 seed 不变 |
| `kind` | `icon` / `icon_label` / `text_button` / `link` / `entry` / `checkbox` / `dropdown` / `dropdown_option` / `popup_button` |
| `label` | 面向人/评测的语义名（如 “红色圆形”、“备注输入框”、“通知频率”、“每周”） |
| `group` / `slot` / `role` / `variant` | 分组、槽位、语义角色（如 `save`/`reset`/`apply`）、按钮样式 |
| `visible_text` | 目标上实际渲染的文字；`icon` 与 `entry` 为 `""`；下拉触发为初始文案 “通知频率：请选择”（后续会变） |
| `bbox` | `[x, y, w, h]`，**窗口客户区坐标/物理像素**（popup 目标相对弹窗客户区） |
| `center` | `[cx, cy] = [x + w/2, y + h/2]`，可能带 `.5`；恒等于 bbox 几何中心，且一定在 bbox 内 |
| `screen_bbox` / `screen_center` | `= bbox/center + 原点`，运行时实测回填；`--list-groundtruth` 时为 `null`。**popup 目标在弹窗打开前为 `null`** |
| `expected` | 期望效果：`action`（`click`/`type`）、`effect`、`state_key`、部分带 `initial`/`options`/`result`/`value`/`file` 等；见 §2.1、§5 |
| `count_key` | 非 entry 目标均有：`click_counts.<id>`；entry 没有 |
| 类型附加字段 | `icon`：`shape`/`color`；`icon_label`：`glyph`/`tint`；`entry`：`caption`/`input_bbox`/`input_center`；`checkbox`：无（字段名由 `expected.state_key` 给出）；`dropdown`：`options`/`menu_id`/`placeholder`；`dropdown_option`：`value`/`owner`/`visible_when`；`popup_button`：`visible_when` |

示例（seed 2026，1000×620，客户区原点 `[91,105]`）：

```jsonc
// 纯图标
{"id":"icon_red_circle","kind":"icon","label":"红色圆形","group":"icons","slot":5,"visible_text":"",
 "bbox":[824,94,148,84],"center":[898.0,136.0],"shape":"circle","color":"#f87171",
 "count_key":"click_counts.icon_red_circle",
 "expected":{"action":"click","effect":"increment","state_key":"click_counts.icon_red_circle"},
 "screen_bbox":[915,199,148,84],"screen_center":[989.0,241.0]}

// 输入框：bbox=字段本体；caption 在其上方 26px（不在 bbox 内）
{"id":"entry_note","kind":"entry","label":"备注输入框","group":"entries","slot":0,"visible_text":"",
 "caption":"备注","caption_position":"above_bbox",
 "bbox":[492,328,237,38],"center":[610.5,347.0],"input_bbox":[492,328,237,38],"input_center":[610.5,347.0],
 "expected":{"action":"type","effect":"set_text","state_key":"entry_text.note","initial":""},
 "screen_bbox":[583,433,237,38],"screen_center":[701.5,452.0]}

// 下拉触发：点击切换 dropdown_open（不是直接选值）
{"id":"dropdown_frequency","kind":"dropdown","label":"通知频率","bbox":[492,420,484,38],"center":[734.0,439.0],
 "visible_text":"通知频率：请选择","placeholder":"通知频率：请选择","options":["每天","每周","从不"],
 "menu_id":"dropdown_frequency_menu","count_key":"click_counts.dropdown_frequency",
 "expected":{"action":"click","effect":"toggle_menu","state_key":"dropdown_open","initial":false,"options":["每天","每周","从不"]}}

// 下拉选项（dropdown_menu.targets[1]；仅 dropdown_open=true 时可见可点）
{"id":"option_weekly","kind":"dropdown_option","label":"每周","value":"每周","owner":"dropdown_frequency",
 "visible_when":{"dropdown_open":true},"visible_text":"每周","bbox":[498,506,472,32],"center":[734.0,522.0],
 "count_key":"click_counts.option_weekly",
 "expected":{"action":"click","effect":"select_option","state_key":"selected_option","value":"每周"}}

// 弹窗按钮（popup.targets[0]；bbox 相对弹窗客户区，screen_* 打开时回填）
{"id":"popup_apply","kind":"popup_button","label":"应用","role":"apply","visible_when":{"dialog_open":true},
 "bbox":[28,168,180,48],"center":[118.0,192.0],"count_key":"click_counts.popup_apply",
 "expected":{"action":"click","effect":"close_dialog","state_key":"dialog_result","result":"applied","dialog_open":false},
 "screen_bbox":[399,459,180,48],"screen_center":[489.0,483.0]}
```

`popup` 的 `screen_*` 何时可用：调用 `attach_popup_origin(gt, origin)`（UI 在 `_open_dialog` 实测 `popup.winfo_rootx/rooty` 后调用并重写 GT）；
`popup.targets[*].screen_bbox/center = 弹窗 client 坐标 + popup.client_origin_on_screen`。
**不要**假设弹窗在屏幕上的位置是先验固定的：它由主窗口实际客户区原点决定，打开后以 GT 回填为准。

`expected.effect` 一览：`increment`（图标/文字按钮/链接/确认）、`toggle`（复选框）、`set_text`（输入框）、
`toggle_menu`（下拉触发）、`select_option`（选项）、`save_snapshot`（保存）、`reset_form`（重置）、
`open_dialog`（打开弹窗）、`close_dialog`（应用/取消）。`expected.state_key` 为**主可观察状态**；
需完整效果时结合 §2.1 的按钮表与 `count_key`。`expected.initial` 是初始值（用于判断“是否已改变”）。

### 4.2 `state.json`（schema：`luozi.ui_gallery.state/v1`）

```jsonc
{
  "schema": "luozi.ui_gallery.state/v1",
  "seed": 2026,
  "click_counts": { "icon_red_circle": 0, ..., "option_weekly": 0, "popup_apply": 0, ... },  // 34 个键
  "entry_text": {"note": "", "search": ""},
  "checkboxes": {"notify": false, "auto_backup": false, "show_hints": false},
  "selected_option": null,          // null | "每天" | "每周" | "从不"
  "dropdown_open": false,
  "dialog_open": false,
  "dialog_result": null,            // null | "applied" | "cancelled"（最近一次弹窗结果）
  "saved_snapshot": null,           // null | {entry_text, checkboxes, selected_option}
  "dirty": false,
  "reset_count": 0,
  "last_action": null,              // 最近一条 action_log 记录（副本）
  "action_log": []                  // 按时间顺序的激活记录
}
```

| 字段 | 语义 |
| --- | --- |
| `click_counts.<id>` | **累计**激活次数；不随重置清零。计入：icon、icon_label、文字按钮、链接、复选框（每次切换）、下拉触发（开/关各计一次）、下拉选项（每次选择）、保存、确认、重置、弹窗按钮。**不含 entry**。 |
| `entry_text.note` / `.search` | 输入框当前内容（单行；模型把 `\r`/`\n` 规范成空格；空串=空） |
| `checkboxes.notify` / `.auto_backup` / `.show_hints` | 勾选状态；点击切换；多次点击交替 true/false |
| `selected_option` | 下拉当前选中值；初始/重置为 `null`；只有点选项或 `select_option` 才会变 |
| `dropdown_open` | 画布内下拉浮层是否展开；点触发按钮/选选项/点菜单外/Esc/重置会关闭 |
| `dialog_open` / `dialog_result` | 模态弹窗是否打开；最近一次结果为 `applied`/`cancelled`；重置清空 `dialog_result`；重新打开不清空（直到新结果） |
| `saved_snapshot` | 最近一次点“保存”时的表单快照副本：`{"entry_text": {...}, "checkboxes": {...}, "selected_option": ...}`；初始/未保存为 `null`；重置不改变它 |
| `dirty` | **公式**：`dirty = 当前表单 != (saved_snapshot ?? 空表单)`。保存后为 `false`；修改为 `true`；勾选再取消（且无保存）可回到 `false`；重置后若曾保存过非空快照则为 `true`；保存后再改再重置仍为 `true` |
| `reset_count` | 点击“重置”的累计次数（不随重置清零） |
| `last_action` | 最近一条 `action_log` 记录（无则 `null`） |
| `action_log` | 激活/选择/关闭记录的列表；**输入字符不写日志**（避免逐字符噪声，输入结果看 `entry_text`/`dirty`/`state_history`）；每次记录的 `seq` 从 1 递增 |

`action_log` 记录示例：

```jsonc
{"seq": 1, "action": "click", "target_id": "icon_red_circle", "kind": "icon", "label": "红色圆形"}
{"seq": 2, "action": "click", "target_id": "checkbox_auto_backup", "kind": "checkbox", "label": "自动备份", "checked": true}
{"seq": 3, "action": "click", "target_id": "dropdown_frequency", "kind": "dropdown", "label": "通知频率", "menu_open": true}
{"seq": 4, "action": "select_option", "target_id": "option_weekly", "kind": "dropdown_option", "label": "每周", "option": "每周"}
{"seq": 5, "action": "click", "target_id": "btn_save", "kind": "text_button", "label": "保存", "role": "save"}
{"seq": 6, "action": "click", "target_id": "btn_open_dialog", "kind": "text_button", "label": "打开确认对话框", "role": "open_dialog"}
{"seq": 7, "action": "click", "target_id": "popup_apply", "kind": "popup_button", "label": "应用", "role": "apply"}
{"seq": 8, "action": "click", "target_id": "btn_reset", "kind": "text_button", "label": "重置", "role": "reset"}
{"seq": 9, "action": "close_dropdown", "target_id": null, "kind": "dropdown", "label": "关闭下拉菜单（点击菜单外）"}
{"seq": 10, "action": "dismiss_dialog", "target_id": null, "kind": "dialog", "label": "取消弹窗（Esc/关闭按钮）"}
```

`action` 取值：`click`（含图标/按钮/复选框/触发按钮/弹窗按钮）、`select_option`（下拉选项）、
`close_dropdown`（点菜单外/Esc 收起，不计点击）、`dismiss_dialog`（Esc/关闭按钮取消弹窗，不计点击）。
`target_id` 为 `null` 仅出现在后两种非点击关闭事件。

### 4.3 `state_history.jsonl`

每行一个完整快照：`{"seq": 1, "state": {…}}`。启动后的初始状态是 `seq=1`；之后每次持久化（包括每输入一个字符）
追加一行。它记录的是**状态**而不是动作序列；动作序列见 `state["action_log"]`。
用于分析：达到任务成功前经历多少步/多少次错误点击/是否重置/是否关闭过菜单/是否取消过弹窗、
`dirty` 何时从 false 变 true 等。

### 4.4 `saved.json`（schema：`luozi.ui_gallery.saved/v1`）

```jsonc
{
  "schema": "luozi.ui_gallery.saved/v1",
  "benchmark": "luozi-ui-gallery",
  "seed": 2026,
  "entry_text": {"note": "落子 smoke", "search": ""},
  "checkboxes": {"notify": false, "auto_backup": true, "show_hints": false},
  "selected_option": null
}
```

点击“保存”时：`state.saved_snapshot ==` 上面前三个数据字段；`saved.json` 与之同步写出（另加 schema/benchmark/seed）。
验证：`{k: doc[k] for k in ("entry_text","checkboxes","selected_option")} == state["saved_snapshot"]`。
启动新一轮运行时旧 `saved.json` 被删除；**重置不会删除/改写 `saved.json`**，只是表单回到初始状态（此时通常 `dirty=true`）。
`--list-groundtruth` / `--self-test` 不写 `saved.json`。

---

## 5. 如何计算评测指标

### 5.1 Grounding / 点击准确率

评测器读取 `out/groundtruth.json`（判对错）与 `out/state.json`（验证真实效果）：

1. **点命中（point hit）**：把模型输出的点换算到与 GT 相同的坐标空间后，判断
   `bbox[0] <= x <= bbox[0]+w and bbox[1] <= y <= bbox[1]+h`（popup 目标用 popup 客户区坐标；其余用窗口客户区）。
   * 若输出是**整屏截图**坐标：`x_client = x_screen - window.client_origin_on_screen[0]`，y 同理。
   * 若输出是**窗口客户区截图**坐标：DPI 感知一致且截图尺寸 == `window.width×height` 时直接使用；否则按截图尺寸缩放。
   * 也可用 `screen_bbox` 直接在整屏物理像素中判命中（仅当其非 null）。
2. **中心误差**：`sqrt((x - center[0])² + (y - center[1])²)` px；可统计 median / p90 / ≤10px / ≤bbox 半径命中率。
3. **真实激活验证（推荐与点命中同时报告）**：一次点击是否真的改变了预期状态——即 `state` 中
   `expected.state_key` / `count_key` 相对点击前发生变化（如 `click_counts.<id>` +1、`checkboxes.<id>` 翻转、
   `selected_option` 更新、`dialog_result` 出现等）。这能发现“点中了但被遮挡/被模态拦截/点到了别处”的情况。
   * **不要只凭模型自述成功**：`success = 最终 state 满足任务 checks`；模型说完成但 checks 不通过 = false success。
   * 快捷验证：查 `state_history.jsonl` 最后一条或 `state["action_log"]` 是否出现对应 `target_id`。
   * 遮挡态注意：下拉展开时点被浮层盖住的静态目标不会激活它（点击只关闭菜单或命中浮层）；弹窗打开时主窗口目标被模态阻塞。
4. **指标定义**：
   * `click_accuracy = 真实激活次数 / 总点击尝试次数`（尝试次数可由模型动作日志或 `state_history` 的 `seq` 差值近似；
     错误点可能落在空白处不产生 state 变化）；
   * `grounding_hit_rate = 点命中目标 bbox 次数 / 尝试次数`（需模型带目标 id 或评测器把预测点匹配到 id）；
   * `false_success_rate = 声称成功但 evaluate_task 为 false 的回合占比`；
   * 建议按 `kind` 分组报告：纯图标（无文字）、带文字图标、文字按钮、链接、输入框、复选框、下拉（触发/选项）、弹窗按钮。
5. **关于 `expected`**：每个目标都带 `expected.state_key` 与 `expected.effect`；例如 `icon_red_circle` 的
   `expected.state_key = "click_counts.icon_red_circle"`，`option_weekly` 的 `expected.state_key = "selected_option"` 且
   `expected.value = "每周"`，`popup_apply` 的 `expected.state_key = "dialog_result"` 且 `expected.result = "applied"`。
   对 `btn_save`/`btn_reset` 等复合效果，以 §2.1 动作按钮表 + `count_key` 为准。

### 5.2 多步任务成功率

`tasks` 已写进 `groundtruth.json`，同时模块提供纯函数（可直接 `sys.path` 引入 `ui_gallery` 调用）：

```python
import json
from benchmarks import ui_gallery as ug   # 或 sys.path.insert(0, "benchmarks"); import ui_gallery as ug

state = json.loads(open("benchmarks/out/state.json", encoding="utf-8").read())
ok = ug.evaluate_task(state, "form_save")         # bool：全部 checks 通过才 True
results = ug.evaluate_tasks(state)                 # {"single_icon": bool, ...}
```

* 每个任务是一组 `{"path": "a.b.c", "op": "=="|"!="|">="|"in"|"not_in", "value": ...}`；全部满足 = 成功；
  路径缺失 = 失败；数值比较拒绝 bool。
* **最终状态判定**：不关心中间过程；错误点击/重试只要最终满足 checks 即可。需要过程指标时结合 `action_log`/`state_history`。
* **artifact**：`form_save` 还要求 `saved.json` 与 `state.saved_snapshot` 一致；`evaluate_task` 本身只看 state，
  评测脚本应额外检查 `saved.json`（见 §4.4）。
* **参考解**：每个任务带 `reference_actions`（供自检/测试证明任务可满足；**不要喂给被测模型**）。
  `replay_reference_actions(GalleryModel(seed), task["reference_actions"])` 可重放到满足状态。
* `reference_actions` 只支持 `activate` / `set_entry` / `dismiss_dialog`；`select_option` 任务写成
  `activate dropdown_frequency` + `activate option_weekly` 两步（与真实 UI 一致）。

**6 个参考任务**（来自 `groundtruth.json["tasks"]`）：

| id | difficulty | 指令（中文） | 成功判定（checks 摘要） |
| --- | --- | --- | --- |
| `single_icon` | `single_step` | 点击红色圆形图标。 | `click_counts.icon_red_circle >= 1` |
| `single_link` | `single_step` | 点击“隐私政策”链接。 | `click_counts.link_privacy >= 1` |
| `dialog_apply` | `multi_step` | 点击“打开确认对话框”，然后在弹窗中点击“应用”。 | `click_counts.btn_open_dialog>=1`、`click_counts.popup_apply>=1`、`dialog_result=="applied"`、`dialog_open==false` |
| `form_save` | `multi_step` | 在“备注”输入框输入“落子”，勾选“自动备份”，把“通知频率”选为“每周”，然后点击“保存”。 | `entry_text.note=="落子"`、`checkboxes.auto_backup==true`、`selected_option=="每周"`、快照三字段匹配、`click_counts.btn_save>=1`、`click_counts.dropdown_frequency>=1`、`click_counts.option_weekly>=1`、`dirty==false`；另需 `saved.json` 一致 |
| `cancel_recovery` | `recovery` | 点击“打开确认对话框”后点击“取消”，再点击“重置”恢复空表单。 | `btn_open_dialog`、`popup_cancel` 计数 ≥1、`dialog_open==false`、`reset_count>=1`、两个输入框空、三复选框 false、`selected_option==null`、`dirty==false` |
| `edit_reset_recover` | `recovery` | 在“搜索”输入框输入“旧内容”，点击“重置”，再在“搜索”输入框输入“视觉基准”，最后点击“确认提交”。 | `entry_text.search=="视觉基准"`、`reset_count>=1`、`click_counts.btn_reset>=1`、`click_counts.btn_confirm>=1`、`dirty==true`（未保存） |

（`form_save` 的 `dirty` 为 false 要求最后一步确为保存且保存后没再改动；`edit_reset_recover` 未保存故 `dirty` 为 true。）

**自定义任务**：按同一 schema 自己加 checks 调用 `evaluate_task(state, {"checks": [...]})` 即可（无需注册）。

### 5.3 纠错与恢复（可观测项）

| 想测什么 | 看哪里 / 怎么算 |
| --- | --- |
| 点错目标 | `action_log` 中 `target_id` 与参考步骤不符；`click_counts` 的额外增量；`state_history` 中表单在成功前出现的中间值 |
| 撤销/纠正表单 | 复选框再次点击回到原值；输入框改写（前后值可看 `state_history`）；下拉换选项；`dropdown_open` 开关 |
| 使用重置 | `reset_count`、`click_counts.btn_reset`、`action_log` 中 `btn_reset`；重置后表单回到初值但历史/点击计数保留 |
| 取消弹窗 | 点“取消”：`click_counts.popup_cancel` + `dialog_result=="cancelled"`；Esc/关闭按钮：`action_log` 末尾 `action=="dismiss_dialog"`、`popup_cancel` 不计 |
| 关闭误开的下拉 | 选项计数不增、`action_log` 中 `close_dropdown`；或 `dropdown_open` 由 true→false（触发按钮再点，`click_counts.dropdown_frequency` +1） |
| 保存后又改动 | `dirty` 由 false→true，`saved_snapshot` 仍是旧值；`saved.json` 未被改写 |
| 从错误中回到成功 | 最终 `evaluate_task` 为 true，同时统计达到 true 前 `state_history` 行数 / 错误激活次数 / `reset_count` |

可定义恢复类指标：`steps_to_success`（成功前激活次数）、`wrong_target_clicks`、`resets_used`、`cancels_used`、
`recovery_success_rate`（在人为诱导错误或任务含“先错后改”要求时，最终仍满足 checks 的比例）。
`cancel_recovery` 与 `edit_reset_recover` 是内置的恢复类任务。

---

## 6. 状态机语义细节（纯逻辑 `GalleryModel`）

`ui_gallery.py` 中的 `GalleryModel(seed)` 是唯一真相来源；UI 只是把事件映射到它。可直接单测：

```python
from benchmarks import ui_gallery as ug
m = ug.GalleryModel(2026)
m.activate("icon_red_circle")            # 点击
m.set_entry("entry_note", "落子")         # 输入（不写 action_log）
m.activate("checkbox_auto_backup")       # 切换
m.activate("dropdown_frequency")         # 展开下拉
m.activate("option_weekly")              # 选 “每周”（自动收起）
m.activate("btn_save")                   # saved_snapshot 更新、dirty=False
m.activate("btn_open_dialog"); m.activate("popup_apply")
m.activate("btn_reset")                  # 重置表单、保留历史
```

* **非法动作抛 `InvalidActionError`**（不改变状态、不写日志）：未知 target；在错误的状态点弹窗目标；弹窗打开时点主窗口目标/输入；
  菜单未展开时点选项；菜单展开时点其它目标或写输入框；`entry` 走 `activate`；`set_entry` 指向非 entry；
  选项带 `option=` 参数 / 触发按钮带 `option=`；`dismiss_dialog` 无弹窗时；`close_dropdown` 无菜单时。
* **`select_option(option)`** = 便捷 API：若菜单关闭先 `activate("dropdown_frequency")`，再 `activate(option_id)`；
  因此会同时增加触发与选项的点击计数、并写两条日志（等价真实两次点击）。`activate("dropdown_frequency", option=...)` 是**非法**的（旧 API 已移除）。
* **输入**：`set_entry(target_id, text)` 规范化 `\r`/`\n` → 空格；相同文本为 no-op（不 dirty 变化）；不写 `action_log`；
  每次变更都持久化并进 `state_history`。UI 的 Entry `StringVar` trace 实时调用它；重置时反向把 state 写回 Entry。
* **`dirty`** 由 `_refresh_dirty` 统一重算，只在表单变化（输入/勾选/选选项/重置）与保存时更新；纯按钮/菜单开关/弹窗不影响。
* **重置** 保留：`click_counts`、`action_log`、`last_action`（最后一条是 reset 本身）、`reset_count`、`saved_snapshot`、`saved.json`、`seed`；
  清空：`entry_text`、`checkboxes`、`selected_option`、`dropdown_open`、`dialog_open`、`dialog_result`。
* **弹窗 Esc/关闭**：`dismiss_dialog()` → `dialog_result="cancelled"`，不增加任何 click_count，写一条 `dismiss_dialog` 日志。
  它**不是** `popup_cancel` 点击；评测“是否点中取消”请查 `click_counts.popup_cancel`。
* **下拉 Esc/菜单外点击**：`close_dropdown()` → `dropdown_open=false`，不增加 click_count，写一条 `close_dropdown` 日志。
* **UI 的点击分配**：`tag_bind` 以整个 bbox 的命中矩形保证“bbox 内任意点都算命中”；对 entry 是真实 `tk.Entry` 覆盖字段 + caption/边框区由 Canvas 聚焦；
  对 link 有透明命中区；图标/按钮/复选框/下拉的命中区覆盖完整 bbox。
* **无键盘快捷键目标**（除 Esc 关闭浮层/弹窗、Entry 输入、Enter 在 Entry 里回主窗口）：所有目标都通过鼠标/触控板点击；
  Tab 焦点不被用作评测路径。
* **下拉点击外部行为**：点浮层外静态目标只关闭菜单、不激活该目标；点 Entry 会关闭菜单并把焦点给输入框；点浮层空白/面板背景只关闭菜单。
  这些路径都写 `close_dropdown`（或 Entry 聚焦时写 `close_dropdown`）日志。Esc 在主窗口按同样方式关闭菜单。
* 保存后 `dirty` 的基线是 `saved_snapshot`；从未保存时基线是空表单（所以勾选再取消回到 false 时 `dirty=false`）。
  没有自动保存；`saved.json` 只在“保存”点击时写。

---

## 7. 坐标、DPI、窗口位置（重要）

### 7.1 DPI 感知

* 启动真实窗口时，`run_gallery` 在创建 Tk 根窗口**之前**调用 `enable_dpi_awareness()`：
  优先 `SetProcessDpiAwarenessContext(PER_MONITOR_AWARE_V2=-4)`，失败回退 `SetProcessDpiAwareness(2)` / `SetProcessDPIAware()`。
  本机（2560×1600 物理屏、系统缩放 150%）：不声明时 Win32 虚拟化为 1707×1067；声明后 `winfo_screenwidth/height = 2560/1600`。
* Tk 字号一律用**负数字号**（像素），不随 `tk scaling` 放大；布局与字体按同一 `scale` 缩放。
  因此默认窗口的客户区就是 **1000×620 物理像素**，`bbox/center/screen_*` 均为物理像素。
* **截图进程也要 DPI 感知**：用 mss / Pillow `ImageGrab` / 其它抓屏库前，同样调用
  `ctypes.windll.shcore.SetProcessDpiAwareness(2)`（或 per-monitor-v2），否则拿到的整屏图可能是 1707×1067 虚拟坐标，
  与 GT 的物理坐标换算不一致。`run_ui_gallery_smoke.py` 已在导入 pyautogui/executor 前调用 `enable_dpi_awareness()`。
* `--no-dpi-aware` 仅用于特殊调试：Tk 坐标/`winfo_rootx` 将变成虚拟化坐标，截图与点击映射需要自行按缩放因子换算；
  不推荐、评测结果不可直接比较。

### 7.2 窗口外框 vs 客户区

* `--geometry 1000x620+80+60` 的 `+80+60` 是 **Tk 外框（含标题栏/边框）左上角**；客户区原点在屏幕上更靠右下。
  本机实测：外框 +80+60 → `window.client_origin_on_screen = [91, 105]`（标题栏约 45px、左边框约 11px）。
  **不要**用 `+80+60` 当客户区原点；以 `groundtruth.window.client_origin_on_screen`（运行时由 `root.winfo_rootx()/winfo_rooty()` 实测）为准。
* 换算公式（主屏物理像素）：
  * `screen_x = client_origin_x + bbox_or_point_x`；`screen_y = client_origin_y + bbox_or_point_y`；
  * 反向：`client = screen - client_origin`；
  * `screen_bbox = [origin_x + bbox_x, origin_y + bbox_y, bbox_w, bbox_h]`；`screen_center = [origin_x + cx, origin_y + cy]`；
  * `center` 可能带 `.5`（如 `[610.5, 347.0]`）；点击时用 `round()` 或直接用浮点转整数像素均可（落在目标内）。
* 运行时会把窗口夹紧到主屏内（`0 ≤ x ≤ screen_w - width`，y 同理）；若发生夹紧，GT 里的实测原点为准。
  `--geometry` 只解析 `WxH` 或 `WxH+X+Y`（不支持 `-X-Y` 负偏移/多屏负坐标）；默认放在主屏。
* 整屏截图（物理像素）→ 命中判断可直接用 `screen_bbox`；窗口客户区截图（裁剪到客户区、物理像素）→ 直接用 `bbox/center`。
  若截图缩放/编码改变尺寸（如 1024 宽 JPEG），先映射回物理像素：`x_phys = x_img * (window.width / img_width)`，y 同理。

### 7.3 缩放与几何

* 设计稿 1000×620；`--geometry WxH`（W≥760,H≥480）→ `scale = min(W/1000, H/620)`，内容等比缩放并在客户区居中；
  多余空间为深色背景。例：`1200×760` → `scale=1.2`，内容 1200×744（上下各 8px 留白）；`800×500` → `scale=0.8`，内容 800×496（上下各 2px）。
* `bbox` 按设计坐标缩放后再取整到物理像素；相邻槽位留白 ≥ ~9px（0.76 倍时），仍保证互不重叠。
* 目标字体/命中区一起缩放；最小尺寸下 12–15px 字体缩至 9–11px，仍可读但建议评测用默认 1000×620 以获得最佳 OCR/视觉可辨性。
* 缩放后的真实窗口示例（`--seed 7 --geometry 800x500+80+60`，scale 0.8；注意 seed 7 的置换与 seed 2026 不同）：

![800×500 缩放示例](screenshots/gallery_800x500.png)

### 7.4 弹窗（独立 Toplevel）

* `popup.targets[*].bbox/center` 相对**弹窗客户区**（不含标题栏）；`popup.width/height` 为弹窗客户区尺寸（440×248 @scale 1）。
* 弹窗首次打开时，UI 把 `popup.winfo_rootx()/rooty()` 实测为 `popup.client_origin_on_screen` 并回填每个目标的
  `screen_bbox/screen_center`，重写 `groundtruth.json`。**点击弹窗目标前轮询 GT 直到 `popup.client_origin_on_screen` 非空**。
* 弹窗位置居中于主窗口客户区（再用外框偏移修正标题栏）；可能被屏幕边界夹紧；不要先验写死 `[371,291]`（本机 seed 2026 实测值）。
* 弹窗的标题栏是系统绘制的（非 Canvas），不属于客户区，不在 `bbox` 内；`Esc` 与标题栏 X 都是合法的取消路径（不计 popup_cancel 点击）。
* 下拉浮层不是独立窗口，画在主窗口 Canvas 上；其 `dropdown_menu.targets[*].bbox/center` 就是主窗口客户区坐标
  （`screen_*` 随主窗口原点直接回填，无需等打开）。仅 `dropdown_open=true` 时可见；面板出现会遮住静态控件（见 §2.2）。

---

## 8. 可选：真实鼠标/键盘 smoke test（`run_ui_gallery_smoke.py`）

**默认不运行真实输入**：不加 `--yes` 时只打印计划并退出（退出码 2），不启动窗口、不移动鼠标。
加 `--yes` 后，它启动靶场子进程、读取运行时 GT、通过仓库现有 `executor.WindowsActionExecutor`（真实 SendInput/pyautogui）
点击/输入，并轮询 `state.json` 验证。**运行时会移动真实鼠标并键入文字；请先确认桌面空闲/没有会议演示。**

```powershell
cd D:\APP\deepseek\许愿池\luozi
# 只打印计划（安全）
.\.venv\Scripts\python.exe benchmarks\run_ui_gallery_smoke.py
# 真正执行（默认输出到系统临时目录，结束后清理；--keep 保留；--out-dir 指定则保留）
.\.venv\Scripts\python.exe benchmarks\run_ui_gallery_smoke.py --yes --keep --seed 2026
.\.venv\Scripts\python.exe benchmarks\run_ui_gallery_smoke.py --yes --out-dir benchmarks\out\smoke
```

参数：`--yes`（必需）、`--seed`、`--geometry`、`--out-dir`、`--keep`、`--auto-close-after`（默认 60s 兜底）、`--startup-timeout`（默认 15s）。
安全/清理：脚本 `finally` 中终止靶场子进程（若仍在）、恢复鼠标原位置；靶场自身 `--auto-close-after` 兜底；输出目录默认临时并在结束时删除。
脚本会先删除目标 out 目录内上一轮的 GT/state/history/saved（该目录是脚本/靶场专用目录）。

11 个步骤（全部通过才算 SMOKE OK）：

1. 等待 `groundtruth.json` + `state.json` 就绪、校验 31 个常驻目标与 2 个 popup；
2. 真实点击 `icon_red_circle` → `click_counts.icon_red_circle == 1`、`dirty` 仍为 false；
3. 真实点击 `checkbox_auto_backup` 三次（开→关→开）→ 翻转、`dirty` 变化、计数 3；
4. 真实点击 `entry_note` 后 `type_text("落子 smoke")`（中文经剪贴板粘贴）→ `entry_text.note == "落子 smoke"`；
5. 真实点击 `link_help` → 计数 1；
6. 真实点击 `btn_save` → `saved.json` 写出且与 `saved_snapshot` 一致、`dirty=false`；
7. 真实点击 `btn_open_dialog` → `dialog_open=true`、GT popup 屏幕坐标回填；
8. 真实点击 `popup_apply` → `dialog_result=="applied"`、`dialog_open=false`、表单保持不变；
9. 真实点击 `dropdown_frequency` 展开 → 真实点击 `option_weekly` → `selected_option=="每周"`、菜单收起、触发/选项计数各 1；
10. 真实点击 `btn_reset` → 表单清空、`reset_count=1`、点击历史/`saved_snapshot`/`saved.json` 保留、`dirty=true`（已保存内容 != 空表单）；
11. 再次打开弹窗并真实按 Esc → `dialog_result=="cancelled"`、`click_counts.popup_cancel == 0`、`last_action.action == "dismiss_dialog"`。

**本机实测结果（2026-12-17，seed 2026，1000×620+80+60）：11/11 PASS，`SMOKE: OK`，退出码 0。**
证据目录：`benchmarks/out/smoke/`（`groundtruth.json`、`state.json`、`state_history.jsonl`、`saved.json`、`gallery_stderr.log`）。
点坐标由 GT 的 `center` 归一化到对应窗口/弹窗/菜单的 monitor 矩形后交给 executor；未用 OCR/UIA 定位。
最终状态示例见该目录 `state.json`（`reset_count=1`、`dialog_result="cancelled"`、`saved_snapshot` 保留等）。
注意 smoke 是“真实输入路径”的补充验证，**不是单元测试**；它需要可交互桌面。

---

## 9. 测试

pytest 未安装，全部用标准库 `unittest`（可用 `python -m unittest discover` 自行发现；文件名 `test_ui_gallery.py`）：

```powershell
cd D:\APP\deepseek\许愿池\luozi
.\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_ui_gallery.py" -v
# 等价：... -m unittest tests.test_ui_gallery -v（tests 为 namespace 目录也可）
```

**结果：71 tests，OK（约 0.07s，2026-12-17 本机）。** 测试不创建 Tk 窗口、不移动真实鼠标；只调用纯函数与 CLI 纯模式。

覆盖要点（`tests/test_ui_gallery.py`）：

* 布局：常驻目标 31（≥24）、36 个 GT 目标、9 种 kind 覆盖、id 唯一、bbox 在窗口内、**常驻目标两两不重叠**、
  popup/下拉选项自身不重叠且落在面板/弹窗内、`center == bbox 中心` 且 center 在 bbox 内、entry 的 center 落在输入字段；
* seed：同 seed 完全相等（含 `slot_order`），不同 seed 至少一个 bbox 不同，内容（id→label）不随 seed 变；
  各组 `slot_order` 是成员 id 的置换且与 `slot` 一致；多尺寸（1000×620、1200×760、800×500、900×600、1400×620、760×480、1000×760）× 多种子布局自检为空；
* `layout_checks` 能抓出越界、重叠、center 偏移、目标不足、重复 id、非法 state_key、下拉/弹窗结构破坏；
* 几何解析（`WxH+X+Y`、居中、非法、过小）、CLI `--list-groundtruth`/`--self-test`/错误退出码；
* groundtruth：无原点时 screen 全 null；有原点时 `screen = client + origin`（含下拉选项与 panel）；popup 打开前 screen null、
  `attach_popup_origin` 纯函数回填；JSON 往返；GT 中所有 `expected.state_key`/`count_key` 在初始 state 中存在；
* 状态机：34 个 click_counts 键、图标/按钮/链接计数、复选框翻转与 dirty、输入规范化与不写日志、下拉开/关/选项/非法路径/外部关闭、
  弹窗打开/应用/取消/dismiss/模态拦截/与下拉互斥、保存快照与 dirty、重置保留哪些/清空哪些、未知目标、快照是深拷贝；
* 任务：初始全部 false、6 个任务参考解全部满足、错误/部分动作不误判、`form_save` 必须已保存且保存后无改动、
  `cancel_recovery` 必须 reset_count≥1、`edit_reset_recover` 必须真正重置再输入、评测 operators（==/!=/>=/in/not_in、缺失路径、bool 不算数值）；
* selftest：36 项全通过、目标数汇总、kinds 计数、多种子/尺寸。

headless 自检（CLI `--self-test`）= 36 项：多尺寸×多种子 `layout_checks`、目标数/kinds、seed 可复现/可变、GT 屏幕映射
（主窗口/下拉/popup/list 模式）、JSON 序列化、初始状态、点击计数、输入、复选框、下拉状态机、保存/重置语义、弹窗模态与取消、
6 个任务的初始 false 与参考解 true。`--self-test` 退出码 0/1，stdout 是 JSON 报告。

---

## 10. 设计取舍与限制

* **纯逻辑与 UI 解耦**：`build_layout`、`initial_state`、`GalleryModel`、`evaluate_task`、`layout_checks`、`build_groundtruth`、`attach_popup_origin`
  都不需要 Tk root；`import ui_gallery` 只构建一次默认布局元数据（`_BASE_LAYOUT`/`TARGET_INDEX`），不创建窗口。
* **不依赖外部图片/emoji**：6 个纯图标是 Canvas 几何图形（圆/方/三角/五角星/菱形/六边形），6 个应用图标是自绘 glyph；
  中文字体优先 `Microsoft YaHei UI`（回退 `Microsoft YaHei`/`Segoe UI`/`Arial`/Tk 默认）。无网络、无 PIL 依赖。
* **可评测的“下拉”**：没有用原生 `tk.Menu`（系统弹出菜单是临时窗口，菜单项坐标不在稳定布局内、难以纳入 GT 并跨环境复现）；
  改为画在主窗口 Canvas 上的浮层，选项有独立 bbox 与状态字段 `dropdown_open`。它覆盖下方控件是有意设计，评测时按条件目标处理。
* **模态弹窗**是真实独立 Toplevel（有系统标题栏、`grab_set`），按钮有独立 GT（相对弹窗客户区）。
* **输入框**是真实 `tk.Entry`（支持 IME/粘贴/中文）；其值由 `StringVar` trace 同步到 state。单行；`\n` 被规范为空格。
* **无 UIA/OCR 辅助**：所有目标对纯视觉模型只通过截图可见；GT 仅供评测器/执行器使用（smoke 用 GT 供真实鼠标点击，模拟“视觉定位正确”的路径）。
* **不自动点击桌面**：`ui_gallery.py` 自身只响应真实用户/外部输入；真实输入只发生在显式 `run_ui_gallery_smoke.py --yes`。
* **单主屏**：布局/`--geometry` 假定主屏物理像素；不支持把窗口放到负坐标副屏。多屏/混合 DPI 需自行扩展并保持 DPI 感知一致。
* **状态写盘**：`state.json`/`groundtruth.json` 用临时文件 + `os.replace` 原子替换；外部轮询偶发读到半截的可能性低，但仍建议读失败时短暂重试。
  每输入一个字符就重写 `state.json` 并追加 history（文件小，实测流畅）；超长会话可定期归档 history。
* **时间戳**：state/saved/groundtruth 中**不含**时钟时间（只有 `seq` 顺序），便于确定性测试；需要真实耗时请由外层遥测记录。
* **`saved.json` 在下次启动时删除**：保证“文件存在”与本次运行“点过保存”一致；重置不清文件/快照（见 §6）。
* **Tk 8.6 外观**：系统标题栏/弹窗标题栏由 Windows 绘制；截图里弹窗的 Tk 图标是 Tk 默认；不影响靶场目标。
* **`--auto-close-after`** 是兜底；smoke 默认 60s，单元测试/`--list-groundtruth`/`--self-test` 不涉及真实窗口。
* 本靶场测的是“给定窗口里的视觉定位与多步交互/恢复”，不测任意应用、不测语音链路、不测延迟；可作为纯视觉 agent 的
  grounding/任务成功率/恢复能力的可重复回归靶场。

---

## 11. 本机实测记录（2026-12-17）

环境：Windows，Python 3.12.14（venv），Tk 8.6；DPI 感知后 `winfo_screenwidth/height = 2560×1600`；
默认 `--geometry 1000x620+80+60` 实测 `client_origin_on_screen = [91, 105]`（外框 +80+60，标题栏/边框偏移由 WM 决定）。
`dpi=per-monitor-v2`。默认 seed 2026。

```text
# 单元测试
Ran 71 tests in 0.067s
OK
# headless 自检
SELF-TEST: OK    （36 checks，failed=[]，targets={static:31, dropdown_options:3, popup:2, total:36}）
# 真实输入 smoke（--yes）
11/11 PASS，SMOKE: OK，exit=0
```

产物位置：

| 路径 | 说明 |
| --- | --- |
| `benchmarks/out/` | 基线运行（短时自动关闭的真实窗口）产物：初始 `state.json`、实测原点 `groundtruth.json`、history；无 `saved.json`（未点保存） |
| `benchmarks/out/smoke/` | 真实输入 smoke 的完整证据（最终 state、15 行 history、`saved.json`、stderr 日志）；`groundtruth.json` 含 popup 打开时回填的屏幕原点 |
| `benchmarks/screenshots/` | `gallery.png` / `dropdown_open.png` / `dialog.png` / `filled.png`（seed 2026，1000×620）与 `gallery_800x500.png`（seed 7，缩放/居中验证），均由真实窗口（+真实输入）截取 |
| `benchmarks/README.md` | 本文档 |
| `tests/test_ui_gallery.py` | 71 项 headless 单元测试 |

seed 2026 的槽位置换（`slot_order`，从左到右）：

* icons: `icon_purple_diamond`, `icon_blue_square`, `icon_yellow_star`, `icon_pink_hexagon`, `icon_green_triangle`, `icon_red_circle`
* apps: `app_calendar`, `app_mail`, `app_music`, `app_camera`, `app_maps`, `app_weather`
* text_buttons: `btn_share`, `btn_export`, `btn_refresh`, `btn_copy`, `btn_new`
* links: `link_terms`, `link_contact`, `link_privacy`, `link_help`
* entries: `entry_note`, `entry_search`
* checkboxes: `checkbox_show_hints`, `checkbox_auto_backup`, `checkbox_notify`

（运行 `--list-groundtruth --seed 2026` 可随时核对；换 seed 时只有这些置换与坐标变化，任务指令里的语义名不变。）

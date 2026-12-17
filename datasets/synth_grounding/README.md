# 落子合成 GUI Grounding 基准（synth_grounding v1.0）

> 100% 合成数据：由 Pillow 绘制，**不含任何真实截图、真实账号、密钥或音频**。用于离线、可复现地评测纯视觉 GUI grounding 的定位能力，不替代真实屏幕评测。

## 文件

- `*.png`：6 张 1024×640 截图（浅色 3 张 / 深色 3 张）。
- `ground_truth.json`：seed=`20261217`，共 76 个目标，6 张图。
- `README.md`：本说明（由生成器自动写出）。

## 生成

```powershell
# 在 luozi/ 目录下；固定 seed 下逐字节可复现
python experiments/make_synth_benchmark.py --out datasets/synth_grounding --seed 20261217
```

## 统计

- 图片：6 张，全部 1024×640；主题：{'dark': 3, 'light': 3}
- 目标：76 个；其中 `icon_only`（无文字图标）27 个；`has_text=false` 共 29 个
- 类型分布：`{"button": 9, "checkbox": 1, "dropdown": 1, "icon_label": 7, "icon_only": 27, "input": 5, "tab": 2, "text_link": 22, "toggle": 2}`

| 图片 | 主题 | 风格 | 目标数 | 无文字图标 | 内容 |
|---|---|---|---|---|---|
| `light_web_article.png` | light | web_article | 17 | 6 | 浅色新闻门户：顶部导航/搜索、正文阅读区、文章操作栏、热门推荐侧栏 |
| `dark_web_console.png` | dark | web_console_dashboard | 14 | 6 | 深色运维监控台：左侧图标导航栏、顶部搜索/刷新/通知、标签页、筛选与导出按钮、告警列表链接 |
| `light_desktop_files.png` | light | desktop_window | 17 | 8 | 浅色桌面：壁纸、桌面图标、任务栏 + 文件资源管理器窗口（标题栏/工具栏图标、侧栏链接、文件行、新建按钮） |
| `dark_web_settings.png` | dark | web_settings | 14 | 2 | 深色设置页：返回/搜索图标、左侧设置导航链接、输入框、下拉框、两个开关、保存/退出按钮、更新日志链接 |
| `light_web_login.png` | light | web_login | 10 | 4 | 浅色登录页：居中登录卡片、两个输入框、眼睛图标、记住我复选框、忘记密码/立即注册链接、登录按钮、三个第三方图标按钮 |
| `dark_web_modal.png` | dark | web_modal | 4 | 1 | 深色云盘定价页 + 居中升级确认弹窗；背景页面被遮罩压暗且不标注，仅标注弹窗内的关闭图标、套餐详情链接与两个按钮 |

## 坐标与标签 schema

- 画布：1024×640 像素；原点左上；x 向右，y 向下；坐标连续值，范围为 `[0,1024] × [0,640]`。
- `bbox`：`[x, y, w, h]`（左上角 + 宽高，整数）；`bbox_xyxy`：`[x0, y0, x1, y1]`；`center`：`[cx, cy]`（bbox 几何中心，保留 2 位小数）。
- 目标是**可交互控件的矩形命中区**（按钮/链接/图标按钮/输入框/开关/复选框等），不是文字墨迹紧包围盒；带文字目标包含其文字，无文字图标目标是整个图标按钮区域。
- 同一张图内所有目标 bbox 两两不重叠；无遮挡目标。`dark_web_modal.png` 的背景页面被遮罩压暗且**不标注**，仅标注前景弹窗的 4 个控件。
- `icon_only` 目标满足 `has_text=false, text=null, icon!=null`；其余目标的 `has_text` 表示其可见表面是否含文字（输入框的占位符/值也算文字，开关为 false）。
- `instruction` 为自然语言指令（中英混合；`language` 字段标注 `zh`/`en`）；`target` 为可见文字或图标语义标签；`aliases` 为同义/英文别名，方便文本匹配类基线使用。

### ground_truth.json 顶层字段

| 字段 | 说明 |
|---|---|
| `schema_version` | 数据集 schema 版本（1.0） |
| `name` | 数据集名 luozi_synth_grounding |
| `seed` | 随机种子；固定 seed 输出确定 |
| `image_size` | [1024, 640] |
| `bbox_format` | 默认 bbox 语义 xywh |
| `coordinate_space` | 坐标约定说明 |
| `center_hit_radius_px_suggested` | 建议 center hit 半径 16px（可按需改） |
| `stats` | 统计：总数、类型分布、每图目标数 |
| `images` | 每张图的 id/file/title/style/theme/description/sha256/target_count |
| `targets` | 全部目标（见下） |

### 单目标字段（`targets[]`）

| 字段 | 说明 |
|---|---|
| `id` | 全局唯一，`{image_id}__{key}` |
| `image_id / image` | 所属图片 id / 文件名 |
| `instruction` | 自然语言指令 |
| `target` | 目标的可读名称（文字目标=可见文字；图标=语义标签） |
| `kind` | button / text_link / icon_label / input / icon_only / tab / toggle / checkbox / dropdown |
| `bbox` | [x,y,w,h] |
| `bbox_xyxy` | [x0,y0,x1,y1] |
| `center` | [cx,cy] 用于 center distance |
| `has_text` | 目标表面是否含文字（bool） |
| `text` | 可见文字/占位符/当前值；无文字目标为 null |
| `icon` | 图标名（search/bell/heart/…）；纯文字控件为 null |
| `container` | 所在区域：top_nav / sidebar / modal / taskbar / …，便于分桶分析 |
| `aliases` | 同义/英文别名列表 |
| `language` | instruction 的语言（zh/en） |

### 示例目标

```json
{
  "id": "light_web_article__search_button",
  "image_id": "light_web_article",
  "image": "light_web_article.png",
  "instruction": "点击顶部搜索框右侧的放大镜图标，提交搜索",
  "target": "搜索按钮（放大镜图标）",
  "kind": "icon_only",
  "bbox": [
    847,
    18,
    38,
    38
  ],
  "bbox_xyxy": [
    847,
    18,
    885,
    56
  ],
  "center": [
    866.0,
    37.0
  ],
  "has_text": false,
  "text": null,
  "icon": "search",
  "container": "top_nav",
  "aliases": [
    "搜索",
    "搜索按钮",
    "search",
    "magnifier"
  ],
  "language": "zh"
}
```

## 用法（给 gui-grounder / 策略模块）

```python
import json
from pathlib import Path
root = Path('luozi/datasets/synth_grounding')
gt = json.loads((root / 'ground_truth.json').read_text(encoding='utf-8'))
for t in gt['targets']:
    img = root / t['image'];  # 1024x640
    x, y, w, h = t['bbox']; cx, cy = t['center']
    # 预测一个点后：hit = (x <= px <= x+w) and (y <= py <= y+h)
```

预测文件 schema 与评分命令见 `luozi/docs/EVAL_HARNESS.md` 与 `luozi/eval/score_grounding.py`：

```powershell
python eval/score_grounding.py --predictions eval/examples/mock_predictions.json --ground-truth datasets/synth_grounding/ground_truth.json
python eval/score_grounding.py --predictions eval/examples/oracle_predictions.json --ground-truth datasets/synth_grounding/ground_truth.json
```

## 诚实性 / 限制

- 合成界面风格有限、控件规整、字体/对比度可控；分数**不代表**真实 Windows 桌面或真实网页上的 grounding 准确率。真实评测需另行采集（不入本仓库）的截图集。
- 基准不含语音、不含多步任务、不含滚动/遮挡/动态动画；只测“单步、单目标、点定位（可附带 bbox）”。
- 目标是可点击区域（bbox），point-in-bbox 命中对按钮大小敏感；请同时报告 center hit 与 center distance，避免大目标虚高。
- 无文字图标只覆盖常见几何符号（铃铛、齿轮、爱心、分享等），不是完整图标库。
- 生成依赖 Pillow 与系统字体（Windows 微软雅黑），不同字体/版本下 PNG 哈希可能变化；ground truth 的 bbox 由布局决定，不依赖字体度量。
- 同 seed 下本仓库提交的图片与 ground_truth.json 逐字节确定（不写生成时间）。

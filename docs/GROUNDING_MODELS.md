# 落子 v2.0 纯视觉 GUI Grounding 模型选型与实测（GROUNDING_MODELS）

> **2026-12-17 起：API-only**。本地快眼模型、wheels、CUDA/torch 依赖及下载/评测脚本已删除；本文仅作历史研究归档，当前版本只使用在线 API 快眼。

> 状态：v2.0 调研 + 契约/适配器已落地；**真实模型推理结果见 §7**（由 `research/grounding/run_grounding_eval.py` 在本机生成，原始输出与逐目标延迟均落盘可复核）。
> 日期：2026-12-17（Asia/Shanghai）。调研/测试机器：Windows 11，i5-13500H，16 GB RAM，NVIDIA GeForce RTX 4050 Laptop GPU **6 GB**（`nvidia-smi` 实测总 6141 MiB，模型加载前空闲约 4549–4661 MiB，桌面已占约 1.25 GB）。
> Python：`D:\APP\deepseek\许愿池\luozi\.venv\Scripts\python.exe`（3.12.14；原 v1 环境已迁入 v2 的 `.venv`）。
> 说明：本报告中的**基准成绩只来自合成基准** `datasets/synth_grounding`（100% Pillow 绘制，6 张 1024×640，76 个目标），**不是真实桌面/真实用户任务准确率**；公开榜单数字均为模型卡/第三方卡片引用，已标注来源，未在本机复现。

---

## 1. 结论（TL;DR）

1. **首选本机快眼：`Qwen/Qwen3-VL-2B-Instruct`，greedy 解码、`bbox_2d` JSON 约定（0..1000 归一化）；默认 `quantization="auto"`→4bit NF4 + bf16 计算，另提供本机实测更快的 bf16 不量化 opt-in 档。**
   - 许可证 **Apache-2.0**；HF 镜像实测权重 **4.26 GB**（bf16 单个 safetensors），torch+transformers 原生支持（`Qwen3VLForConditionalGeneration` / `AutoProcessor`，无需 `trust_remote_code`），无自定义动作词表，解析稳定。
   - 6 GB 显存下：**4bit NF4** allocated ~1.5 GB / reserved ~2.0 GB，余量 ~3 GB，稳妥默认；**bf16 不量化（4.06 GB 权重）本机实测也能跑**（allocated 4059–4067 MiB、峰值 4319 MiB，评测后 free 422–516 MiB），更快也更准，但余量仅 0.4–0.8 GB，列为 opt-in。权重文件全量放在本地磁盘，离线可复用。详见 §7。
   - 选型逻辑：许可证干净 + 权重适中 + 原生 transformers 支持 + 输出格式稳定（JSON bbox）> 需要自定义代码/动作语法的方案。
2. **升级路径（精度不够时）**：`Qwen3-VL-4B-Instruct`（Apache-2.0，8.88 GB，4bit 权重约 2.6–3 GB，6 GB 卡仍可尝试）；或专精 grounding 的 `osunlp/UGround-V1-2B`（Apache-2.0，4.42 GB，Qwen2-VL 底座，官方模型卡 ScreenSpot 平均 77.7）做 A/B。两者在本时间盒内**未下载/未实测**，适配器已预留 `family="uground"` 的官方 point prompt 与解析。
3. **不建议在 6 GB 本机上作主力的**：7B 级（UGround-V1-7B / UI-TARS-1.5-7B / OS-Atlas-Base-7B / Holo1.5-7B，权重 16.6–33.2 GB，4bit 后 ~4.2–4.5 GB 权重 + KV，余量极小、下载成本高）；`Qwen2.5-VL-3B-Instruct`（**Qwen Research License 非商用**）；`UI-TARS-2B-SFT`（权重 9.77 GB，明显重于 2B 级别预期，需 4bit，动作串解析更复杂）；`ShowUI-2B`（仅 `pytorch_model.bin`，较旧）；`SeeClick`（HF 上 `showlab/SeeClick`、`microsoft/SeeClick` 在 hf-mirror 均 404，且模型卡对比表中 ScreenSpot 平均仅 53.4，已落后）。
4. **接入约定**：`grounding.base.Grounder.ground(GroundingRequest) -> GroundingResult`；所有输出坐标统一为**整屏物理像素**（`coord_space="screen_px"`），适配器负责 0..1000 → 截图局部 → 加 `screen_origin` → 裁剪。`GroundingRequest` 另支持 `frame_scale`（把 1024×640 或 768×480 的缩略帧坐标乘回 2560×1600 等整屏物理像素）。`ground()` 永不抛运行时异常；加载失败/OOM/解析失败/模型声明不可见都返回 `ok=False + error`。
5. **真实推理结果（合成 76 目标，详见 §7）**：默认稳妥档（4bit + bbox-only + max_new_tokens=32）**hit 88.16% / center 77.63% / p50 1.94 s**；本机 bf16 不量化档（opt-in）**hit 93.42% / center 81.58% / p50 1.51 s**；原默认带 label 模板 4bit 基线 86.84% / 75.00% / p50 2.74 s。全部 76 目标解析成功、0 超时。**这些是合成 UI 成绩，不是真实桌面准确率。**
6. **置信度不是校准概率**：Qwen3-VL 不原生输出 confidence；适配器用生成本身的平均 token 概率 `exp(mean logprob)` 作启发式（`confidence_source="mean_token_prob"`），若文本显式含 `confidence` 则优先。阈值分析（§7.5）显示弱区分度且与 prompt/量化强相关。快眼必须把 confidence 当提示而非安全保证：低置信度先 `mouse_move` 准星、裁剪复核或让慢脑确认，禁止盲点。
7. **延迟未达架构目标**：目标（`ARCHITECTURE_V2.md` §6）是单次 grounding p50 < 300 ms / p95 < 800 ms；本机最优稳定配置 p50 **1.51 s** / p95 **1.85 s**，慢约 5–6.5 倍。2B VLM 在 6 GB 卡上是约 1.5–2 s 的“中速眼”。消融（§7.3）表明去 label 的 bbox-only prompt、`max_new_tokens=32`、bf16（显存允许时）最有效；进一步可试 point-only 输出、裁剪、缓存、云端兜底。
8. **推荐给 engine 的配置**：`LUOZI_GROUNDER_MODEL=<本地权重>`、`LUOZI_GROUNDER_QUANTIZATION=4bit`（默认 auto）、`LUOZI_GROUNDER_DTYPE=bfloat16`、`LUOZI_GROUNDER_PROMPT_VARIANT=auto`（Qwen3-VL→bbox-only）、`LUOZI_GROUNDER_MAX_NEW_TOKENS=32`、`LUOZI_GROUNDER_LOGPROB=1`；启动 `warmup(run_inference=True)`；若本机 free VRAM ≥4.8 GB 可 opt-in `LUOZI_GROUNDER_QUANTIZATION=none`（OOM 则回退 4bit）。初始门控 `auto_click_min_confidence≈0.70–0.75`，须在真实桌面重校准。详见 §7.4–§7.5。

---

## 2. 候选矩阵（2026-12-17 通过 `hf-mirror.com/api/models/<id>?blobs=true` 实测元数据）

> “权重”= 仓库内 `.safetensors`（无则 `.bin`）文件大小之和；是下载体积/bf16 显存的下界近似。许可证取自 HF API `cardData.license`（`qwen-research` = Qwen Research License，非商用；`other/other` = 需看模型卡原文）。

| 模型 ID（真实可查） | 底座/规模 | 许可证 | 权重体积 | 6 GB VRAM 可行性（bf16 权重 / 4bit 估计） | 输出/推荐 prompt | hf-mirror API | 本机实测 |
|---|---|---|---|---|---|---|---|
| **`Qwen/Qwen3-VL-2B-Instruct`** | Qwen3-VL 2B dense | **apache-2.0** | **4.26 GB** | **bf16 实测可跑但仅剩 0.4–0.8 GB 余量**（allocated 4.06 GB / 峰值 4.32 GB）；**4bit NF4 约 1.5 GB allocated，余量 ~3 GB，稳妥** | 官方 2D grounding：`bbox_2d` JSON、0..1000 归一化；prompt 见 §4/§7.4 | 200，可下载 | **已下载、已真实推理（§7，76 目标全量）** |
| `Qwen/Qwen3-VL-4B-Instruct` | Qwen3-VL 4B | apache-2.0 | 8.88 GB | bf16 不可行；4bit 约 2.6–3.0 GB，可行但余量小 | 同上 | 200 | 未下载（升级候选） |
| `Qwen/Qwen3-VL-8B-Instruct` | Qwen3-VL 8B | apache-2.0 | 17.53 GB | 4bit 约 5 GB+，6 GB 卡过紧 | 同上 | 200 | 未下载 |
| `Qwen/Qwen2.5-VL-3B-Instruct` | Qwen2.5-VL 3B | **qwen-research（非商用）** | 7.51 GB | 4bit 约 2.1–2.4 GB，技术可行 | 通用 VLM；0..1000 约定（需按具体版本验证） | 200 | 未下载；**许可证不适合商业产品** |
| `Qwen/Qwen2.5-VL-7B-Instruct` | Qwen2.5-VL 7B | apache-2.0 | 16.58 GB | 4bit 约 4.2–4.6 GB，6 GB 过紧 | 通用 VLM | 200 | 未下载 |
| **`osunlp/UGround-V1-2B`** | Qwen2-VL-2B 底座，专精 GUI grounding | **apache-2.0** | **4.42 GB** | bf16 紧；4bit ~2.3 GB 可行 | 点 `(x, y)`，0..1000，**temperature=0**；prompt 直接取自官方模型卡（见 §4） | 200；ModelScope API 200 | 未下载（时间盒）；`family="uground"` 已实现 |
| `osunlp/UGround-V1-7B` | Qwen2-VL-7B 底座 | apache-2.0 | 16.58 GB | 4bit ~4.3 GB，6 GB 过紧 | 同上 | 200 | 未下载 |
| `ByteDance-Seed/UI-TARS-2B-SFT` | Qwen2-VL 架构（config `qwen2_vl`, bf16） | apache-2.0 | **9.77 GB**（index `total_size=9,769,437,184`） | 体积是 2B 预期的两倍多；bf16 放不下，**必须 4bit**（~2.8–3.2 GB） | 动作串 `click(start_box='<|box_start|>(x,y)<|box_end|>')`；解析器已兼容 | 200 | 未下载；成本/复杂度高于 Qwen3-VL-2B |
| `ByteDance-Seed/UI-TARS-7B-SFT` / `UI-TARS-1.5-7B` | Qwen2-VL 7B | apache-2.0 | 33.17 GB | 4bit ~4.4 GB，6 GB 过紧 | 同上；1.5 系列更强但更重 | 200 | 未下载 |
| `OS-Copilot/OS-Atlas-Base-7B` | Qwen2-VL-7B 微调，GUI grounding | apache-2.0 | 16.58 GB | 4bit ~4.3 GB，6 GB 过紧 | bbox/point（Qwen2-VL 系，未实测） | 200 | 未下载；模型较旧 |
| `Hcompany/Holo1.5-3B` | Qwen2.5-VL-3B 底座，UI localization | **other（模型卡：Qwen Research License，3B 继承 Qwen 许可）** | 8.13 GB | 4bit 可行；许可非商用需注意 | 官方模型卡 UI localization；未适配 | 200（有一次 SSL 超时，重试可） | 未下载 |
| `Hcompany/Holo1.5-7B` | Qwen2.5-VL-7B 底座 | apache-2.0 | 16.58 GB | 4bit ~4.4 GB，6 GB 过紧 | 同上 | 200 | 未下载 |
| `showlab/ShowUI-2B` | 2B（Qwen2-VL 系），UI-guided | mit | 4.42 GB（**只有 `pytorch_model.bin`**，无 safetensors） | bf16 紧；4bit 可行 | 自定义 prompt/输出，较旧（2024） | 200 | 未下载；不优先 |
| `Datawall/brend-2b-260602` | Qwen3-VL-2B 的 ScreenSpot-Pro GRPO 微调 | apache-2.0 | 8.51 GB | bf16 不可行；4bit 可行 | 专门化模型；第三方卡称 ScreenSpot-Pro 48.39%（base 同 harness 43.26%），仅 13 downloads | 200 | 未下载；可作为后续专项实验 |
| SeeClick | 9.6B（Qwen-VL 底座，2024） | — | — | 过大；HF ID 失效 | 模型卡对比 ScreenSpot 平均 53.4 | `showlab/SeeClick`、`microsoft/SeeClick` 均 **404** | 排除 |

**公开基准（引用，未在本机复现）**
- UGround-V1-2B / 7B：模型卡 ScreenSpot（Standard Setting）平均 **77.7 / 86.3**；Agent Setting 平均 81.5 / 84.0（来源：`research/grounding/cards_osunlp__UGround-V1-2B.md`，模型卡表格）。2B 在 ScreenSpot 上明显强于同尺寸通用 VLM 的旧版本，但在本机 6 GB 上同样要 4bit。
- Qwen3-VL 官方模型卡强调 2D grounding 与空间感知增强，但**未给出** Qwen3-VL-2B 在 ScreenSpot 的官方数字；第三方卡片（Datawall/brend-2b-260602）给出的 base Qwen3-VL-2B-Instruct ScreenSpot-Pro 为 43.26%（同一 harness），说明 2B 通用模型在专业高分辨率桌面（IDE/CAD/DAW）上仍弱，需要裁剪复核/升级 4B 或专精模型。
- Holo1.5 模型卡列出 ScreenSpot-v2 / ScreenSpot-Pro / GroundUI-1K / OSWorld-G 等 UI localization 成绩；本机未复现，不引用具体数值。

> 结论：**没有“既 2B 以下、又专精、又许可干净、又能在 6 GB 轻松跑”的完美选项**。Qwen3-VL-2B 是当前综合最优起点；UGround-V1-2B 是最值得做 A/B 的专精对照；7B 留给 12 GB+ 或云端。

---

## 3. 连接性、下载与依赖安装实测（含每一道失败）

### 3.1 网络探测（2026-12-17 12:44–12:45 CST）

| 目标 | 结果 |
|---|---|
| `https://pypi.org/simple/torch/` | 200（655 ms） |
| `https://download.pytorch.org/whl/cu124/torch/` | 200（索引可达，但 wheel 下载 ReadTimeout，见下） |
| `https://mirrors.aliyun.com/pypi/simple/torch/` | 200 |
| `https://hf-mirror.com/api/models/...` | 200，候选元数据可查（“grounding-labs/UGround-V1-2B”是错误 ID → 404；正确为 `osunlp/UGround-V1-2B`） |
| `https://huggingface.co/api/models/...` | 超时（12 s） |
| `https://github.com` | 超时（12 s）→ GitHub releases 路线不可用 |
| `https://www.modelscope.cn/api/v1/models/Qwen/Qwen3-VL-2B-Instruct` | **200**（Qwen2.5-VL-3B、osunlp/UGround-V1-2B 也 200，页面 200） |
| `https://modelscope.cn/models/Qwen/Qwen3-VL-2B-Instruct` | 200 |

**总出口带宽约 5.6–5.8 MB/s**：同时下载模型与 torch wheel 时互相饿死（SJTU 测速从 4.9 MB/s 掉到 0.02 MB/s，pip 拿到 0 字节 wheel）；因此必须串行下载，见 §3.4 的排障时间线。

### 3.2 候选模型元数据/权重可达性（hf-mirror）

`hf-mirror.com/api/models/<id>?blobs=true` 对 12 个候选全部返回（仅 `showlab/SeeClick`、`microsoft/SeeClick` 404）。`Qwen/Qwen3-VL-2B-Instruct` 的 4.26 GB `model.safetensors` 用自写分块下载器（8 线程 Range，32 MB 块，失败重试，LFS sha256 校验）从 hf-mirror 实测下载成功，见 §3.4 与 `research/grounding/logs/download_model.log`。权重校验 sha256 见日志 `sha256 OK model.safetensors`。

### 3.3 PyPI / PyTorch 依赖安装

- 现状：venv 只有 `onnxruntime 1.32.0`、`opencv-python 5.1.0.95`、`pillow 13.0.0`、`numpy 2.5.5`、`rapidocr-onnxruntime 1.4.4` 等，**无 torch / transformers / accelerate / bitsandbytes**。
- `pip index versions torch --index-url https://download.pytorch.org/whl/cu124` → 可用版本最高 **2.6.0+cu124**；PyPI 最新 `transformers` 为 5.27.1（本机时间线）；为稳定优先选择 **transformers==4.57.6**（Qwen3-VL 自 4.57 起原生支持；避开 5.x 的 API 变动）。
- **失败 1**：`pip install torch==2.6.0 torchvision==0.21.0 --index-url https://download.pytorch.org/whl/cu124` → `ReadTimeoutError: HTTPSConnectionPool(host='download-r2.pytorch.org', port=443): Read timed out`（见 `research/grounding/logs/pip_torch.log`）。
- **失败 2**：`transformers==4.57.6 accelerate bitsandbytes safetensors` 的 pip 在 torch 未安装时开始解析 `accelerate/bitsandbytes` 的 `torch` 依赖，试图从 PyPI 装 CPU 版 `torch-2.15.0`（约 2 GB+），在总带宽受限时长期停滞；已终止（进程 56680/66872 在 12:48 停止）。**教训：必须先装 CUDA torch，再装其余包。**
- **失败 3**：SJTU 镜像 `https://mirror.sjtu.edu.cn/pytorch-wheels/cu124/` 实测可用（torch 2.6.0+cu124 cp312 win_amd64，2,532,302,369 字节，sha256 `3313061c…`；torchvision 0.21.0+cu124）。但 pip 直连下载时（与模型下载并发）拿到 **0 字节 wheel**：`ERROR: Wheel 'torch' located at ...\torch-2.6.0+cu124-cp312-cp312-win_amd64.whl is invalid`。改为模型下载完毕后用 `research/grounding/fetch_wheels.py` 分块+续传+sha256 下载，再本地 `pip install`。
- **失败 4**：官方 PyTorch R2 直连测速 6.3 MB / 47.5 s ≈ 0.13 MB/s（并发挤占下）；SJTU 在并发下 2.3 MB / 101.8 s ≈ 0.02 MB/s → 不能并行下载大文件。
- 其他镜像探测：`mirror.nju.edu.cn/pytorch-wheels`、`mirrors.bfsu.edu.cn/pytorch-wheels`、`mirrors.aliyun.com/pytorch-wheels`、`mirrors.sustech.edu.cn/pytorch-wheels`、`mirrors.hit.edu.cn/pytorch-wheels`、`mirror.iscas.ac.cn/pytorch-wheels` 均 404；`mirrors.hust.edu.cn` 超时。**SJTU 是唯一可用的 PyTorch wheel 镜像。**

> **最终安装结果（成功）**：`fetch_wheels.py` 从 SJTU 分块下载并校验 torch 2.53 GB + torchvision 6 MB 后本地安装成功；随后安装 `transformers 4.57.6 / accelerate 1.16.0 / bitsandbytes 0.51.0 / safetensors 0.8.0 / huggingface_hub 0.36.2 / tokenizers 0.22.2 / psutil 7.2.2` 等；`torch.cuda.is_available()=True`、设备识别为 RTX 4050 Laptop、bf16 supported，真实推理 76 目标全部成功（§7）。`pip` 依赖冲突提示仅涉及 `sympy` 版本/`psutil`（已补装），不影响运行。

### 3.4 模型下载记录

- 来源：`https://hf-mirror.com/Qwen/Qwen3-VL-2B-Instruct/resolve/main/...`；脚本 `research/grounding/download_model.py`；目标目录 `research/grounding/models/Qwen3-VL-2B-Instruct/`。
- 小文件（config/tokenizer/processor/chat_template/vocab/merges 等）秒级完成；`model.safetensors` 4.26 GB 用 8 线程 × 32 MB Range 分块，稳定 **5.5–5.8 MB/s**，全程约 13 分钟；完成后按 `_hf_meta.json` 中 LFS sha256 校验。
- 备用下载命令（未执行，但来源已确认 200）：
  ```powershell
  # ModelScope（推荐国内备用；需先 pip install modelscope）
  modelscope download --model Qwen/Qwen3-VL-2B-Instruct --local_dir research/grounding/models/Qwen3-VL-2B-Instruct
  # 或 Python API
  python -c "from modelscope import snapshot_download; snapshot_download('Qwen/Qwen3-VL-2B-Instruct', local_dir=r'research/grounding/models/Qwen3-VL-2B-Instruct')"
  # huggingface_hub + hf-mirror
  $env:HF_ENDPOINT='https://hf-mirror.com'; python -c "from huggingface_hub import snapshot_download; snapshot_download('Qwen/Qwen3-VL-2B-Instruct', local_dir=r'research/grounding/models/Qwen3-VL-2B-Instruct')"
  ```
- 日志：`research/grounding/logs/download_model.log`、`logs/fetch_wheels.log`、`logs/pip_*.log`。

---

## 4. Prompt 与坐标格式（适配器内置）

### 4.1 Qwen3-VL（默认，`family="qwen3vl"`）

Qwen3-VL 的 grounding 约定（官方文档/ms-swift 说明）：bbox 用 **0–1000 归一化**，JSON 键 `bbox_2d`，`[x1, y1, x2, y2]`，x 向右、y 向下。适配器默认 prompt（`QWEN3VL_PROMPT`，见 `grounding/hf_grounder.py`）：

```text
You are a GUI grounding assistant. In the screenshot, locate the single UI element that best matches the target description.
Target: {instruction}

Reply with ONLY a JSON object in this exact format:
{"bbox_2d": [x1, y1, x2, y2], "label": "<short name of the element>"}
Rules:
- x1, y1, x2, y2 are integers in [0, 1000], normalized to the screenshot size (0 = left/top edge, 1000 = right/bottom edge); x grows right, y grows down.
- The box must tightly enclose the whole clickable element (button, icon, text field, link, menu item, checkbox, etc.).
- Output one box only. No markdown, no explanation, no extra text.
- If the target is not visible in the screenshot, reply exactly: {"bbox_2d": null}
```

- 解码：`do_sample=False`（greedy）、`max_new_tokens=96`（默认；JSON 通常 < 40 token）、`use_cache=True`。
- 解析：优先 `</think>` 之后的内容，再依次识别 `"bbox_2d"`/`"bbox"`/`"bounding_box"`、`<|box_start|>(x1,y1),(x2,y2)<|box_end|>`、`start_box='...'`、`(x1,y1),(x2,y2)`、`[x1,y1,x2,y2]`、`point_2d`、`(x,y)`、`[x,y]`、`x=..,y=..` 等；按优先级去重，取第一候选。一个 prompt 里让模型只输出一个框，避免多候选歧义。
- 若模型输出 `{"bbox_2d": null}` 或拒答（“not visible / cannot find / 无法找到” 等）→ `ok=False`，`error` 明确区分 `null_coordinates` / `refusal` / `unparseable` / `out_of_range`，`raw` 保留原文。
- 坐标换算：`local_x = x/1000 * frame_w`，`screen_x = screen_origin_x + local_x`，再裁剪到 `screen_size`；`x,y` = bbox 中心（若模型给 `point_2d` 则直接使用该点，`bbox=None`）。

### 4.2 UGround（`family="uground"`，未实测）

直接采用官方模型卡 prompt（`research/grounding/cards_osunlp__UGround-V1-2B.md` 第 134–175 行）：输出 `(x, y)` 单点、0..1000 归一化、`temperature=0`。原文：

```text
Your task is to help the user identify the precise coordinates (x, y) of a specific area, object or element on the screen based on a description.
- Your response should aim to point to the center or a representative point within the described area or object as accurately as possible.
- If the description is unclear or ambiguous, infer the most relevant area or object based on its likely context or purpose.
- Your answer should be a single string (x, y) corresponding to the point of interest, with x and y normalized to 0-1000 relative to the screenshot.

Description: {instruction}

Answer:
```

解析器把 `(x, y)` 作为 point（0..1000），映射回整屏像素；`chat template` 走 Qwen2-VL 的 `AutoProcessor` 路径（`Qwen2VLForConditionalGeneration`；本机未下载该权重，只做了代码与单测）。注意：`UGround-V1-2B` 模型卡明确提示 `temperature=0`；适配器 `do_sample=False` 等效。

### 4.3 UI-TARS（`family="uitars"`，参考实现，未实测）

UI-TARS 系输出动作串 `click(start_box='<|box_start|>(x,y)<|box_end|>')`（0..1000）。`UITARS_PROMPT` 为按该格式整理的参考模板；解析器已支持 `start_box`/`end_box`（4 数=bbox、2 数=point）与 `<|box_start|>` 标记。`trust_remote_code` 对该家族默认 True。**未在本机下载/验证**。

### 4.4 通用兜底（`generic` / `qwen2vl` / `qwen2_5vl` / `holo`）

`GENERIC_PROMPT` 要求 `{"bbox_2d": [x1,y1,x2,y2]}`（0..1000）；仅当家族未实测时可作兜底，坐标约定按 `norm_1000`，可通过构造参数 `coord_space` 覆盖为 `norm_1`/`raw_px`。

---

## 5. 契约与实现（已交付）

### 5.1 文件

| 文件 | 内容 |
|---|---|
| `luozi/grounding/base.py` | `GroundingRequest`、`GroundingResult`、`@runtime_checkable Grounder` 协议、`BaseGrounder`（`locate` 便利入口）、`make_request`、`to_pil_rgb`、`screenshot_size`、`clip_to_screen`、`map_local_to_screen`、`Stopwatch`。**不 import torch/PIL/numpy 于模块顶层**（PIL/numpy 在函数内惰性 import）。 |
| `luozi/grounding/hf_grounder.py` | `HFGrounder`（懒加载；`device`/`quantization`/`dtype` 自动 + 环境变量配置；本地路径/模型 ID；`family` 猜测；`prompt_variant`（auto→bbox-only，label/tiny 可切）；`prompt_for`；`_build_inputs` 双路径兼容；greedy 生成；logprob 置信度；`parse_grounding_output` 纯函数解析器（含 `frame_scale`）；异常→失败结果；`warmup(run_inference=...)`/`close`/`describe`）。 |
| `luozi/grounding/__init__.py` | 导出契约；`HFGrounder` 等惰性 `__getattr__` 导出（`import grounding` 不加载 torch）。 |
| `luozi/tests/test_grounding_contract.py` | **67 个** unittest：契约/坐标/协议/解析（JSON、box 标记、tuple、start_box、点、norm_1、raw_px、越界、反转、null、拒答、多候选、think 尾段、裁剪、origin 映射、`frame_scale` 缩放映射）/mock HFGrounder 状态机（懒加载一次、显式 confidence、解析失败保留 raw、推理异常、OOM hint、加载异常可重试、非法入参不加载、`locate`、`warmup`/`close`、prompt 模板与变体、家族猜测、env 覆盖与优先级）/PIL 合成按钮端到端 mock。 |
| `luozi/research/grounding/run_grounding_eval.py` | 真实推理评测：读取 `datasets/synth_grounding/ground_truth.json`，逐目标调用 `HFGrounder.ground`，落盘 predictions（兼容 `eval/score_grounding.py`）、逐目标 raw/latency/命中、GPU 显存采样、可选叠加图。 |
| `luozi/research/grounding/run_ablation.py` | 性能消融：同一 6 目标子集测试 12 组 prompt/max_new_tokens/缩图/量化/置信度配置，输出 `results/ablation.json`。 |
| `luozi/research/grounding/download_model.py` / `fetch_wheels.py` | hf-mirror 分块下载 + sha256 校验 / SJTU wheel 分块下载 + sha256 校验。 |
| `luozi/research/grounding/models/Qwen3-VL-2B-Instruct/` | 实际下载的模型权重（4.26 GB，含 `_hf_meta.json`）。 |
| `luozi/research/grounding/results/` | 真实推理的 predictions / eval JSON / 官方评分 JSON / 消融 `ablation.json` / `overlays/*.png`。 |
| `luozi/research/grounding/wheels/` | 下载并 sha256 校验的 CUDA wheels（torch 2.4 GB、torchvision 5.9 MB；候选交付物，不入库）。 |
| `luozi/research/grounding/cards_*.md` | 抓取的模型卡快照（UGround-V1-2B/7B、UI-TARS-2B-SFT、Qwen3-VL-2B、Holo1.5-3B）。 |
| `luozi/research/grounding/logs/` | 下载/安装/评测日志。 |

### 5.2 `GroundingRequest`

```python
@dataclass
class GroundingRequest:
    screenshot: PIL.Image.Image | np.ndarray | str | Path   # RGB(A)；ndarray 为 HxW[x3|x4] uint8，RGB 顺序
    instruction: str                                       # 目标描述，如 “点击保存按钮”
    screen_origin: tuple[int, int] = (0, 0)                # 截图左上角在整屏物理像素中的位置
    screen_size: tuple[int, int] | None = None             # 整屏物理尺寸；缺省 origin+截图尺寸
    request_id: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)    # max_new_tokens / prompt 覆盖等
    frame_scale: tuple[float, float] = (1.0, 1.0)          # 截图→整屏缩放（缩略帧用）；裁剪时保持 (1,1)
```

- **PIL 或 ndarray 都接受**；`mss` 的 BGRA 原始 bytes 不接受（调用方先转 RGB）。若传整屏原分辨率帧，用默认 `screen_origin=(0,0), frame_scale=(1,1)` 即可；若传**整屏缩略帧**（如 2560×1600 屏抓成 1024×640），传 `frame_scale=(2560/1024, 1600/640)`，适配器把归一化坐标乘回整屏物理像素（已单测）；若传粗定位**裁剪**，把裁剪左上角放 `screen_origin`、整屏尺寸放 `screen_size`，`frame_scale` 保持默认，适配器自动加回偏移并裁剪到整屏。
- 空 `instruction`：`ground()` 返回 `ok=False, error="instruction is empty"`，不加载模型。

### 5.3 `GroundingResult`

字段顺序：`ok, x, y, bbox, confidence, raw, backend, latency_ms, error, coord_space, target, request_id, extra`。

- `x,y`：整屏物理像素的点击中心（float）；`bbox=(x1,y1,x2,y2)` 整屏物理像素（有框时）；`bbox=None` 表示模型只给了点。
- `coord_space` 恒为 `"screen_px"`；**不存在** 0..1000/0..1 外泄。
- `confidence`：0..1 或 `None`。`extra["confidence_source"] ∈ {"model_explicit","mean_token_prob","unavailable"}`。
- `raw`：模型原始文本（解析失败也保留）；`error`：失败原因；`backend` 如 `hf:qwen3vl:Qwen3-VL-2B-Instruct`；`latency_ms` 含懒加载的端到端耗时；`extra` 含 `infer_ms`、`load_ms_this_call`、`device/dtype/quantization`、`coord_source`、`parsed_coord_space`、`candidate_count`、`config` 等诊断。
- 便利属性：`point`/`center` → `(x,y)`；`click_point` → `(round(x), round(y))`；`to_dict()`；`res["x"]`、`res.get("score")`。
- `GroundingResult.failure(error, backend=..., raw=..., ...)` 统一构造失败结果。

### 5.4 `Grounder` 协议与 `HFGrounder`

```python
@runtime_checkable
class Grounder(Protocol):
    def ground(self, request: GroundingRequest) -> GroundingResult: ...

g = HFGrounder(
    "research/grounding/models/Qwen3-VL-2B-Instruct",  # 缺省 env LUOZI_GROUNDER_MODEL 或 Qwen/Qwen3-VL-2B-Instruct
    device="auto",            # CUDA 可用→cuda:0，否则 cpu；也可 "cuda"/"cuda:0"/"cpu"
    quantization="auto",      # CUDA+bitsandbytes→4bit NF4；否则不量化；可 "4bit"/"8bit"/"none"
    dtype="auto",             # CUDA→bf16（不支持则 fp16）；CPU→fp32
    family=None,              # None 按路径猜：qwen3vl/uground/uitars/qwen2vl/qwen2_5vl/holo/generic
    coord_space="auto",       # 模型输出约定；auto 按家族 + 数值形态
    max_new_tokens=None,      # 缺省：bbox-only→32；含 label→96；见 §7.4
    prompt_template=None,     # 自定义 "{instruction}" 模板
    prompt_variant=None,      # None/auto→qwen3vl 用 bbox-only；"label"/"bbox_only"/"tiny"
)
res = g.ground(make_request(frame, "点击保存按钮"))
# 或 res = g.locate(frame, "点击保存按钮")
```

- 构造**不加载**权重；首次 `ground()`/`warmup()` 才加载。`warmup()` 只加载权重；`warmup(run_inference=True)` 额外跑一次 768×480 空白图推理吸收首次 kernel/allocator 开销（推荐生产启动用）。`close()` 释放并允许再次懒加载；`describe()` 返回配置与状态。
- **默认 prompt 已按实测改为低延迟 bbox-only**（`prompt_variant="auto"` + qwen3vl → `BBOX_ONLY_PROMPT`，默认 `max_new_tokens=32`）；带 label 的官方 `QWEN3VL_PROMPT` 仍可用 `prompt_variant="label"`（默认 96 token）。环境变量与推荐档见 §7.4。
- 加载失败：`ground` 返回 `ok=False, error="model load failed: ...", extra.stage="load"`，不崩溃、可重试。推理异常同理（`extra.stage="infer"`）；CUDA OOM 额外给出 `extra.hint` 指向 4bit / max_pixels / 裁剪。
- 线程安全：`RLock` 串行化加载与生成（实时循环里同一时刻只有一个快眼推理，够用；后续可做 micro-batch）。
- **OOM/内存**：4bit + bf16 compute；`max_new_tokens` 小；`use_cache=True`。如果 4bit 仍 OOM，首选传更小的裁剪图（`screen_origin` 映射）或 `processor.image_processor.max_pixels` 调小（当前未加显式参数，可后续加）。
- 置信度细节：`use_logprob_confidence=True` 时从 `generate(output_scores=True, return_dict_in_generate=True)` 取每个生成 token 的 log-softmax，`exp(mean(logprob))`；显式 `"confidence"` 文本优先。**这是启发式，不是校准概率**；相同模型的“答错但流畅”输出也可能高概率。
- 输入的图像处理：`apply_chat_template(messages, tokenize=True, add_generation_prompt=True, return_dict=True, return_tensors="pt")`（Qwen3-VL 官方路径）；失败时回退到先渲染文本再 `processor(text=[...], images=[...])`。
- **不修改** `engine.py` / `qwen_client.py` / `README.md` / `requirements.txt`；`vision_policy.py` 由 vision-policy 接入（其适配层兼容 `ground`/`locate`、dict/对象等）。
- **惰性依赖**：`import grounding` / `grounding.base` / `grounding.hf_grounder` 均不会 import torch；只有真正 `_load()` 才导入 torch/transformers。新增 `frame_scale` 不改变已有字段顺序（追加在 `GroundingRequest` 末尾，默认值 (1,1)），对 vision-policy 现有调用向后兼容。

### 5.5 测试现状

```powershell
cd D:\APP\deepseek\许愿池\luozi
D:\APP\deepseek\许愿池\luozi\.venv\Scripts\python.exe -m unittest discover -s tests -p "test_grounding*.py" -v
# Ran 67 tests ... OK   （2026-12-17 实测；无需 torch、无需下载模型）
```
> 说明：这些是**契约/解析器/mock 状态机**测试，不是模型精度成绩；模型精度只来自 §7 的真实推理。

---

## 6. 推荐接入架构（给快慢双脑）

```text
慢脑（Qwen Realtime / Planner）: 只输出目标描述 “点击保存按钮” / “桌面回收站图标”
        │  (instruction + 当前帧)
        ▼
FastVisualPointer (vision_policy.py)
        │  make_request(frame, instruction)  →  grounding.base.Gounder.ground()
        ▼
本地 HFGrounder(Qwen3-VL-2B-Instruct, 4bit 默认 / bf16 opt-in, bbox-only, 32 tok)  ← 常驻单例、启动 warmup(run_inference=True)
        │  GroundingResult{ok,x,y,bbox,confidence,latency_ms,raw}
        ├─ confidence 低 / bbox 过大或退化 / 与上一帧不一致
        │     → ① mouse_move 准星，取新帧复核（不动用 OCR）
        │     → ② 用 bbox 外扩裁剪（screen_origin 映射），二次高分辨率定位
        │     → ③ 仍不确定：让慢脑确认或放弃，不盲点
        └─ 高置信度 + 在屏内 → executor.click(round(x), round(y)) → 下一帧验收
```

- **常驻服务**：把 `HFGrounder` 作为单例常驻；启动/开始监听时调用 `warmup(run_inference=True)`（加载 ~3–10 s + 一次虚拟推理），避免首句指令等待加载与首调用开销；同一时刻串行推理，新目标到来时合并/丢弃过期请求（只保留最新目标）。
- **裁剪复核**：`GroundingRequest.screen_origin` / `screen_size` 已支持；粗定位框外扩 ~30–60 px 作为裁剪，送更高有效分辨率；结果自然映射回整屏，无需调用方换算。
- **置信度门控**：`mean_token_prob` 未经校准（§7.5 有合成数据分桶），建议上线后用真实任务记录 `(confidence, 命中/验收结果)` 做 isotonic/分桶校准；初期建议 `≥0.75` 自动点击候选、`0.70–0.75` 准星/裁剪复核、`<0.70` 或 `None` 不自动点击（须按所选 prompt/量化配置重校准）。
- **缓存**：同屏相同 instruction 的 grounding 结果可短暂复用（画面哈希 + instruction）；屏幕变化后失效。
- **延迟**：实测 p50 1.51 s（bf16 opt-in）/ 1.94 s（4bit 默认），未达 `<300 ms p50 / <800 ms p95` 目标（§7.6）；优先级建议：(1) point-only 输出 + 小裁剪/只送候选区域（减少 decode/prefill token）；(2) 缓存同屏同指令 + 异步预取；(3) 探索专精/蒸馏更小模型（UGround-V1-2B 等对照）；(4) 云端低延迟 grounding API 作为兜底（见 §8）。注意 bf16 的 0.4–0.8 GB 显存余量不适合再叠加大图/并发。
- **闭环数据**：每次 grounding 记录帧哈希、instruction、raw、坐标、confidence、耗时、是否命中/验收；失败样本（误点、漏点、拒答）进入微调/评测集。`research/grounding/run_grounding_eval.py` 已是这一数据格式的最小实现。

---

## 7. 本机真实推理实测

> 本节全部数字来自**本机真实推理**：`research/grounding/run_grounding_eval.py` 调用本地 `Qwen3-VL-2B-Instruct`，原始 `raw`、逐目标点/框/置信度/延迟落盘在 `research/grounding/results/eval_*.json`；`predictions_*.json` 再经 eval-harness 的 `eval/score_grounding.py` 正式评分（`score_*.json`，本节同时列出官方评分器结果，与 run 脚本内置统计一致）。**合成基准 100% Pillow 绘制，不是真实桌面准确率**；所有延迟都是本机共享环境实测，受其他进程 CPU 竞争影响（见 §7.6）。

### 7.1 环境、加载与显存实测

- 实际安装版本：`torch 2.6.0+cu124`（CUDA 12.4，`torch.cuda.is_available()=True`，RTX 4050 Laptop，bf16 supported）、`torchvision 0.21.0+cu124`、`transformers 4.57.6`、`accelerate 1.16.0`、`bitsandbytes 0.51.0`（Windows wheel）、`safetensors 0.8.0`、`tokenizers 0.22.2`、`huggingface_hub 0.36.2`、`psutil 7.2.2`、`Pillow 13.0.0`、`numpy 2.5.5`、Python 3.12.14。
- 模型：`research/grounding/models/Qwen3-VL-2B-Instruct`（4.26 GB `model.safetensors`，HF LFS sha256 校验 OK；全部 tokenizer/processor 文件齐备）。
- 首次加载（`warmup()`，含 `AutoProcessor.from_pretrained`，**不含**首次推理）：

| 配置 | 加载耗时 | torch allocated | torch reserved | max allocated | 采样时 GPU free（总 6140 MiB） |
|---|---|---|---|---|---|
| **4bit NF4 + bf16 compute** | 8.3–10.6 s（另一次共享负载下 24.7 s） | 1507–1515 MiB | 2024–2068 MiB | 1926 MiB | 3044 → 2982–3002 MiB（加载后/评测后） |
| **不量化 bf16**（`quantization="none"`） | 2.7–6.3 s | 4059–4067 MiB | 4064 → 4448 MiB | 4319 MiB | 847 → 422–516 MiB（加载后/评测后） |

- 结论：**4bit 只占约 1.5 GB allocated / 2.0 GB reserved，6 GB 卡余量约 3 GB，是稳妥默认**；**bf16 全量（4.06 GB 权重）在本机 6 GB 上确实能加载并完成 76 次推理**（总显存峰值 max allocated 4319 MiB，评测后 free 约 422–516 MiB），但余量只有 0.4–0.8 GB，桌面窗口/浏览器/其他 GPU 进程一增长就可能 OOM。`gpu_after_load` 与 `gpu_after_eval` 原值见 `eval_*.json`。
- 输入路径：`apply_chat_template(messages, tokenize=True, add_generation_prompt=True, return_dict=True, return_tensors="pt")`（Qwen3-VL 官方路径，实测生效）；单张 1024×640 截图 + 437 字符 bbox-only prompt。greedy（`do_sample=False`）、`use_cache=True`、sdpa attention；每个目标生成 **27–32 token**（bbox-only；含 label 模板 48.7 token 左右）。
- 加载/推理日志里有一条无害警告：`The following generation flags are not valid and may be ignored: ['temperature', 'top_p', 'top_k']`（模型 `generation_config.json` 自带采样默认值，被 greedy 忽略）；不影响结果，后续可在加载后清空 `generation_config` 的采样字段消警。
- **首次推理开销**：4bit baseline 加载后第一个目标 3444 ms，后续稳定约 2.7 s；bbox-only 4bit 首目标 2328 ms；bf16 首目标 1922 ms。共享负载下复测（13:25 左右）4bit 出现 warmup 24.7 s、第 1 目标 7.6 s、第 2 目标 3.5 s 的波动，见 §7.6。生产建议 `warmup(run_inference=True)`（新增参数：加载后跑一次 768×480 空白图推理以吸收首次 kernel/allocator 开销）。

### 7.2 全量 76 目标真实结果（三套配置）

同一 `datasets/synth_grounding` 全部 76 个目标、同一 6 张 1024×640 图；每个目标一次 greedy 调用、无重试、无裁剪、无候选重排。官方评分命令：`python eval/score_grounding.py --predictions ... --ground-truth datasets/synth_grounding/ground_truth.json --out ...`。

| 配置（tag） | prompt / 量化 / max_new | top-1 hit | center hit (≤16px) | 平均中心距离 | IoU 均值 | IoU≥0.5 | 延迟 mean / p50 / p95（ms） | 解析失败 | 平均置信度 |
|---|---|---|---|---|---|---|---|---|---|
| **B0** `qwen3vl2b_4bit_full` | 带 label 官方模板 / 4bit NF4 / 64 | **66/76 = 86.84%** | 57/76 = 75.00% | 17.77 px | 0.5616 | 51/76 = 67.11% | 2750.0 / 2743.7 / 3360.8 | 0/76 | 0.8068 |
| **B1** `qwen3vl2b_4bit_bboxonly32_full` | bbox-only / 4bit NF4 / 32 | **67/76 = 88.16%** | 59/76 = 77.63% | 14.76 px | 0.5800 | 54/76 = 71.05% | 1991.3 / 1944.8 / 2407.2 | 0/76 | 0.7268 |
| **B2** `qwen3vl2b_bf16_bboxonly32_full` | bbox-only / **bf16 不量化** / 32 | **71/76 = 93.42%** | 62/76 = 81.58% | 15.06 px | 0.6545 | 61/76 = 80.26% | 1545.5 / 1510.3 / 1853.1 | 0/76 | 0.7347 |

- 官方 `eval/score_grounding.py` 复核（三套均 `predicted=76, missing=0, invalid_point_records=0`）：`top1_hit_rate` = 0.868421 / 0.881579 / **0.934211**；`center_hit_rate` = 0.75 / 0.776316 / **0.815789**；`iou.iou_hit_rate` = 0.671053 / 0.710526 / **0.802632**；`latency_ms.p50_ms` = 2743.67 / 1944.795 / **1510.275**，`p95_ms` = 3360.798 / 2407.245 / **1853.11**；`latency_ms.mean_ms` = 2749.985 / 1991.282 / 1545.517。run 脚本内置统计与评分器一致（`center_hit` 半径 16 px、bbox 闭区间命中）。
- 延迟口径：`eval_*.json.summary.latency_ms_all_calls` 是 76 次 `ground()` 端到端耗时（含图像转换/解析，**不含**预热加载；首个目标含首次推理开销）；`latency_ms_warm_excl_first`（75 次）与全部调用几乎相同（B2：mean 1540.5 / p50 1509.0 / p95 1829.8）。官方评分器只统计**有 point 的预测**（本处 76/76 全有），三套口径一致。
- 重要：B0→B1 改了 prompt（label→bbox-only）与 max_new_tokens 64→32（4bit 不变）：hit +1.32pp、center +2.63pp、IoU≥0.5 +3.95pp、平均延迟 **-27.6%**（其中 prompt 变化为主，6 目标消融 A→C 在同样 max 64 下即省 ~0.88 s；C→D 再省 ~0.25 s；max_new 从 64 降到 32 对精度的影响未单独全量对照，只知 32 足够容纳 bbox-only 输出且 24 会截断）。B1→B2 只改量化（4bit→bf16 不量化）：hit +5.26pp、center +3.95pp、IoU≥0.5 +9.21pp、平均延迟 **-22.4%**。因此**在 bbox-only 下，bf16 相对 4bit 的收益可单独归因于量化精度**；label 模板生成 token 更多、延迟更高是实测事实。

**分桶（B2 / B0 对比）**

| 维度 | B0（4bit+label） | B2（bf16+bbox-only） |
|---|---|---|
| button 9 / input 5 / toggle 2 / checkbox 1 / dropdown 1 | 全中（18/18） | 全中（18/18） |
| tab（2） | 1/2 = 50.0% | 2/2 = 100% |
| text_link（22） | 19/22 = 86.36% | 21/22 = 95.45% |
| icon_only（27） | 23/27 = 85.19% | 25/27 = 92.59% |
| icon_label（7） | 5/7 = 71.43% | 5/7 = 71.43% |
| with_text（47） / no_text（29） | 87.23% / 86.21% | 93.62% / 93.10% |
| 分图最弱 | light_web_article 14/17、light_desktop_files 14/17 | **light_desktop_files 13/17 = 76.47%**；light_web_article 16/17；console/settings/modal/login 全中 |

**未命中模式（B2 的 5 个 miss；其余 71 个命中）**
1. `light_web_article__search_button`（icon_only，放大镜按钮）：预测框 `[600,34,800,84]` 横跨搜索输入框+按钮，中心偏到 716.8；GT 在 x=847–885（中心距离 149 px）。模型把“搜索框右侧的放大镜”理解为整个搜索框。
2. `light_desktop_files__file_report`、`__file_budget`（文件行 icon_label）：预测框横向铺满整行（x≈348–938），中心落在行中部 658/667；GT 是文件名区域 x=366–596（距离 177/186 px）。**“框住整行”导致中心落在文字之外**，是列表行类目标的主要失败模式。
3. `light_desktop_files__side_downloads`（text_link）：预测框偏高偏大（y=388–455 vs GT 288–326），中心偏 37 px。
4. `light_desktop_files__task_settings`（icon_only 齿轮）：预测 x 偏左约 55 px（预测 485.9 vs GT 中心 541）。
- B0 的 10 个 miss 还包含 `action_star`（宽框偏右 52 px）、`action_comment`（偏左 49 px）、`rail_settings`（偏上 68 px）、`tab_alerts`（偏左 76 px）、`nav_notifications`/`nav_privacy`（偏上 42–50 px）。共性：**小图标、窄文字链、需要看“文字/图标本身”而非整行的目标；模型倾向输出偏大/偏整行的框**。缓解：低置信度准星复核、按 bbox 太大/长宽比异常触发裁剪二次定位、用点 prompt（下一步可试）或更大模型/裁剪。

**置信度与命中（B2，`mean_token_prob`）**：命中目标均值 0.737（min 0.636），未命中均值 0.699（max 0.727）；分布重叠，不可单凭阈值分离。分桶见 §7.5。

### 7.3 性能消融（同一 6 目标子集；`run_ablation.py`，全部 4bit 同进程复用权重，bf16 单独加载）

目标：6 张图各第 1 个目标（`light_web_article__nav_finance`、`dark_web_console__rail_home`、`light_desktop_files__desktop_projects`、`dark_web_settings__back_button`、`light_web_login__account_input`、`dark_web_modal__modal_close`）。延迟为 `GroundingResult.latency_ms`（模型已 warmup，不含加载）；"生成"= 生成 token 数均值；"置信"= 有非 None confidence 的目标数（/6）。原始数据 `results/ablation.json`。

| # | 配置（4bit 除 L 外；全分辨率 1024×640 除 G/H/I/J） | hit | ok | 延迟 mean / p50 / p95 (ms) | 生成 token | 置信 |
|---|---|---|---|---|---|---|
| A | 带 label 官方 prompt，max 64，logprob 开（=原默认） | 6/6 | 6 | 2875.8 / 2859.8 / 3369.5 | 48.7 | 6 |
| B | 带 label prompt，max 64，**logprob 关** | 6/6 | 6 | 2713.8 / 2566.3 / 3178.4 | 48.7 | **0** |
| C | bbox-only prompt，max 64，logprob 开 | 6/6 | 6 | 1999.6 / 1794.4 / 2590.4 | 34.7 | 6 |
| D | **bbox-only，max 32**，logprob 开 | 6/6 | 6 | **1752.1 / 1772.9 / 1836.9** | 30.5 | 6 |
| E | bbox-only，**max 24** | **0/6** | 0 | 1520.9 / 1512.4 / 1611.2 | 24（截断） | 0 |
| F | bbox-only，max 32，logprob 关 | 6/6 | 6 | 1772.3 / 1795.2 / 1844.9 | 30.5 | **0** |
| G | bbox-only，max 32，**缩到 768×480** | 6/6 | 6 | 1584.0 / 1577.8 / 1676.2 | 29.8 | 6 |
| H | bbox-only，max 32，**缩到 640×400** | 6/6 | 6 | 1562.5 / 1540.6 / 1670.8 | 30.2 | 6 |
| I | bbox-only，max 32，**缩到 512×320** | 6/6 | 6 | 1481.4 / 1483.5 / 1586.7 | 29.8 | 6 |
| J | 768×480 + max 24 + logprob 关 | **0/6** | 0 | 1336.3 / 1341.3 / 1380.4 | 24（截断） | 0 |
| K | 极简 tiny prompt，max 32，logprob 开 | 6/6 | 6 | 1789.4 / 1791.2 / 1918.5 | 30.2 | 6 |
| L | **bf16 不量化**（none），bbox-only，max 32，全分辨率 | **6/6** | 6 | **1474.8 / 1476.5 / 1575.2** | 29.3 | 6 |

**逐项结论（针对 lead 的问题）**

1. **`use_logprob_confidence=False`（B / F）**：延迟几乎不变（A→B 均值 -5.6% 但不稳定；D→F 反而 +20 ms），**却丢失 confidence**——Qwen3-VL 不会在文本里输出 confidence，所以结果是 `confidence=None`、`confidence_source="unavailable"`。**不推荐关闭**；logprob 计算开销很小（毫秒级/可忽略），且置信度对门控/复核有用。若引擎确实不需要 confidence，可关；但策略侧必须把 `None` 当“未知→不自动点击/先准星”，不能当高置信。
2. **`max_new_tokens` 64→32→24**：bbox-only 下 64→32 延迟 2000→1752 ms（-12%），6/6 命中；**24 则 6/6 全部 JSON 截断、解析失败（0/6）**。原因是 bbox-only JSON 本身需要 27–32 token（含 markdown fence 与 tokenizer 细节），32 是实测下限，建议 32（留 1–2 token 余量可设 36；不要再低）。带 label prompt 需要 ~48.7 token，64 才安全；不要用 32 配 label 模板。
3. **缩图（G/H/I）**：768×480 均值 1584 ms（比 D 全分辨率 1752 ms 省 ~10%），640×400 1563 ms，512×320 1481 ms；6 目标全部命中。缩图收益有限（prefill 只占一部分，decode ~30 token 是主因）。**仅 pilot 6 目标验证，未做全量 76**；生产中若用缩图，务必传 `frame_scale=(1024/rw, 640/rh)`（本次已实现并单测），否则会得到缩图坐标而非整屏坐标。注意 512×320 对小图标/文字可能损失精度，不建议默认。
4. **不量化 bf16（L）**：**在 6 GB 上能跑**——加载 2.7–6.3 s，allocated 4059–4067 MiB，峰值 4319 MiB，评测后 free 422–516 MiB；pilot 6/6、mean 1474.8 ms（比 4bit D 的 1752 ms 快 16%，比 bbox-only 4bit 的均值还快）；**全量 76 上 93.42% hit / 81.58% center（vs 4bit 88.16% / 77.63%），p50 1510 vs 1945 ms**。代价是显存余量仅 0.4–0.8 GB、加载快但 OOM 风险高（其他 GPU 进程/更大截图/更多 token 都可能触发）。建议作为**本机 opt-in 模式**（`LUOZI_GROUNDER_QUANTIZATION=none` + `LUOZI_GROUNDER_DTYPE=bfloat16`），默认仍 `auto`→4bit；引擎捕获 `ok=False` 后回退 4bit。
5. **prompt 压缩（K）**：把 bbox-only 再压到 tiny 无收益（1789 vs 1752 ms，可能因模板变化使输出更长/更不稳定）；label prompt 平均多 ~14 token、慢 ~0.88 s（A vs C，均 max 64）。**bbox-only 是当前最优 prompt**；不需要再压 system 文字。另可试“只输出 point（point_2d）”把生成压到 ~15–20 token，预计再省 0.3–0.6 s，但小目标用点可能不如 bbox 稳——未实测，列为下一步。
6. **KV / attention / 其它**：已使用 `use_cache=True` + sdpa（未装 flash-attn；6 GB Windows 上不优先折腾 flash-attn）；KV 很小（~30 token 生成），不是瓶颈；单请求串行，`torch.inference_mode()` 已开。未测 `torch.compile`、`attn_implementation` 其它后端、4bit 计算 dtype fp16 vs bf16、CUDA graphs；这些是后续可选优化。**结论：真正有效的是“去 label（少生成 token）+ 够用的 max_new_tokens=32 + bf16（若显存允许）”，不是压 prompt 文字/KV。**

### 7.4 给 engine / lead 的推荐参数与环境变量

`grounding/hf_grounder.py` 现支持以下环境变量（显式构造参数优先；`LUOZI_GROUNDER_MODEL` 仍为本地模型路径）：

| 环境变量 | 取值 | 推荐（6 GB 默认，稳） | 说明 |
|---|---|---|---|
| `LUOZI_GROUNDER_MODEL` | 路径/ID | `research/grounding/models/Qwen3-VL-2B-Instruct` | 本地权重；不设则 `Qwen/Qwen3-VL-2B-Instruct` |
| `LUOZI_GROUNDER_QUANTIZATION` | `auto`/`4bit`/`8bit`/`none` | `auto`（→4bit）或 `4bit` | 4bit 余量 ~3 GB |
| `LUOZI_GROUNDER_DTYPE` | `auto`/`bfloat16`/`float16`/`float32` | `bfloat16` | RTX 4050 支持 bf16 |
| `LUOZI_GROUNDER_DEVICE` | `auto`/`cuda`/`cuda:0`/`cpu` | `auto` | — |
| `LUOZI_GROUNDER_PROMPT_VARIANT` | `auto`/`label`/`bbox_only`/`tiny` | `auto`（Qwen3-VL→bbox_only） | `label` 仅作对照，慢 ~30% |
| `LUOZI_GROUNDER_MAX_NEW_TOKENS` | 整数 | `32`（bbox-only）或留空 | 留空按模板自动 32/96；**<32 会截断** |
| `LUOZI_GROUNDER_LOGPROB` | `1`/`0` | `1` | 关掉后 confidence 通常 `None` |
| `LUOZI_GROUNDER_COORD_SPACE` | `auto`/`norm_1000`/`norm_1`/`raw_px` | `auto` | 换模型时务必小样本核对 |
| `LUOZI_GROUNDER_FAMILY` | `qwen3vl`/`uground`/`uitars`/… | 留空自动 | — |
| `LUOZI_GROUNDER_LOCAL_ONLY` | `1`/`0` | 部署时 `1` | 离线安全开关；设为 1 后显式 False 也关不掉 |

**推荐配置（三档）**

- **档 1 — 默认稳妥（推荐先上线）**：`4bit` + bbox-only（默认）+ `max_new_tokens=32` + logprob 开。全量合成：hit **88.16%**、center **77.63%**、p50 **1.94 s**、p95 **2.41 s**；VRAM 余量约 3 GB。命令：不设置 `LUOZI_GROUNDER_QUANTIZATION`（默认 auto→4bit），或显式 `4bit`；`LUOZI_GROUNDER_PROMPT_VARIANT` 不设（auto→bbox_only）。
- **档 2 — 本机最快/最准（opt-in，显存换速度）**：`LUOZI_GROUNDER_QUANTIZATION=none LUOZI_GROUNDER_DTYPE=bfloat16`（其余同上）。全量合成：hit **93.42%**、center **81.58%**、p50 **1.51 s**、p95 **1.85 s**；VRAM 余量仅 0.4–0.8 GB。建议 engine 仅在 `nvidia-smi` free ≥ ~4.8 GB 时启用，并捕获 `ok=False`（`extra.stage="load"/"infer"`、`extra.hint`）回退档 1。注意：切回 4bit 需先 `close()` 旧实例再新建，避免显存叠加。
- **档 3 — 极限低延迟（仅 pilot，未全量）**：档 1 + 输入缩到 768×480（或 640×400），`frame_scale=(1024/768, 640/480)`；pilot 6/6，均值约 1.58 s / 1.56 s（vs 全分辨率 1.75 s）。未验证全量命中率，若用请先在 `synth_grounding` 全量回归，并注意小目标风险。

**engine 启动**：`g = HFGrounder(...)` → `g.warmup(run_inference=True)`（加载 + 一次 768×480 空白图推理，吸收首次调用开销）→ 常驻单例。候选阈值/门控见 §7.5；建议 `auto_click_min_confidence ≈ 0.70–0.75`（合成数据，仅起点），`0.65–0.70` 先准星/裁剪复核，`<0.65` 或 `None` 不自动点击；**最终阈值必须在真实桌面样本上重新校准**。

### 7.5 置信度阈值分析（`mean_token_prob`，合成 76 目标）

| 配置 | 命中均值 / 最小 | 未命中均值 / 最大 | 阈值 | 保留（自动点击）数 | 其中命中 | 覆盖率（命中被保留） |
|---|---|---|---|---|---|---|
| B2 bf16 bbox-only | 0.737 / 0.636 | 0.699 / 0.727 | ≥0.70 | 64/76 | 61/64 = **95.3%** | 61/71 = 85.9% |
| | | | ≥0.75 | 25/76 | 25/25 = **100%** | 25/71 = 35.2% |
| B1 4bit bbox-only | 0.731 / 0.626 | 0.694 / 0.744 | ≥0.70 | 56/76 | 51/56 = **91.1%** | 51/67 = 76.1% |
| | | | ≥0.75 | 21/76 | 21/21 = **100%** | 21/67 = 31.3% |
| B0 4bit label | 0.811 / 0.714 | 0.779 / 0.838 | ≥0.78 | 59/76 | 55/59 = 93.2% | 55/66 = 83.3% |

- **置信度有弱区分度、但未校准且与 prompt/量化强相关**：同样是 `mean_token_prob`，label 模板均值 0.81 却比 bbox-only 的 0.73 更不准；阈值不能跨配置照搬。命中/未命中的分布有重叠（B2 有 miss 高达 0.727；B1 miss 高达 0.744）。
- 建议策略（合成数据上的起点，**不是真实桌面承诺**）：`confidence >= 0.75` 可作为自动点击候选（两套 bbox-only 在 6 目标/全量上此阈值内 100% 命中，但只覆盖 ~1/3）；`0.70–0.75` 先 `mouse_move` 准星 + 新帧确认/裁剪复定位；`<0.70` 或 `None` 不自动点击（裁剪复核或慢脑确认）。B0 的阈值应另取（≥0.78），再次说明需按配置重校准。
- **不要用阈值替代闭环**：全量 5 个 miss 中有 2 个 miss 置信度 ≥0.72；对“整行宽框/中心偏”类失败，可用几何规则（bbox 过宽、长宽比异常、面积占比过大、中心与行内文字位置不符）触发裁剪二次定位或点 prompt 复测，作为置信度之外的补充信号。

### 7.6 延迟 vs 架构目标（诚实结论）

- `ARCHITECTURE_V2.md` §6 目标：单次快眼 grounding **p50 < 300 ms、p95 < 800 ms**。本机实测最优稳定配置（bf16+bbox-only+32）**p50 1.51 s / p95 1.85 s**；4bit 稳妥配置 **p50 1.94 s / p95 2.41 s**——**比目标慢约 5–6.5 倍，未达标**。Qwen3-VL-2B 在 RTX 4050 6 GB 上是一个 **约 1.5–2 s 的“中速眼”，不是亚 300 ms 的“快眼”**。
- 延迟构成（由消融推断）：约 30 个 decode token 是主因——去 label（A→C，均 max 64）48.7→34.7 token 省 ~0.88 s；限制 max_new 32（C→D）再省 ~0.25 s；缩图只省 ~0.17–0.27 s；logprob 开销可忽略；max_new_tokens 降不到 24（截断）。要再快，优先级：(a) **point-only JSON**（预计 15–20 token，省 0.3–0.6 s，未实测）；(b) 小裁剪/只给候选区域（大幅减 prefill token）；(c) 缓存同屏同指令结果 + 异步预取（慢脑说话时先算）；(d) 蒸馏/更小专用 grounding 模型；(e) 云端低延迟 API 兜底。按模型规模预期 4B/7B 只会更慢，不是延迟解（未实测）。
- **测量波动（必须知道）**：全量评测与消融在 13:12–13:23 的连续窗口内完成，三次全量 + 12 组消融的内部一致性很好；但 13:25 左右同机其他 agent 负载升高后，同一 4bit bbox-only 配置单次复测变为 warmup 24.7 s、首个目标 7.6 s、第二个 3.5 s（vs 之前 1.7–2.3 s），GPU 利用率本身仅 2%、显存空闲 5.3 GB，说明 **2B VLM 的小 kernel decode 对 CPU 竞争很敏感**。因此：以上延迟应带 ±1.5–2× 的环境波动理解；engine 上线前必须在目标运行环境（无其他重负载）复测，并考虑把快眼与重 CPU 任务错峰。
- 延迟数据的可信度：原始 `latency_ms` 逐目标落盘、含 `infer_ms` 与 `generated_tokens`；未对失败/截断做剔除（全量 0 失败）。合成基准本身简单，真实桌面（高分辨率、更多 token、中文密集 UI）延迟可能更高（若 2560×1600 直接送入，token 数约为 1024×640 的数倍）。

### 7.7 证据文件清单

- 全量结果：`research/grounding/results/eval_qwen3vl2b_4bit_full.json`（B0）、`eval_qwen3vl2b_4bit_bboxonly32_full.json`（B1）、`eval_qwen3vl2b_bf16_bboxonly32_full.json`（B2）；对应 `predictions_*.json` 与官方评分 `score_*.json`。
- Pilot：`eval_qwen3vl2b_4bit_pilot.json`（6 目标，初始 6/6，用于验证链路）。
- 消融：`results/ablation.json`（12 配置 × 6 目标逐条 raw/延迟/生成 token）与 `logs/ablation.log`。
- 叠加图（绿=GT bbox、蓝=预测 bbox、红/橙十字=预测点；命中红、未命中橙）：`results/overlays/<tag>_<image>.png`（6 图 × 各配置；B2 的 5 个 miss 可直接目视核对）。
- 日志：`logs/eval_full*.log`、`logs/ablation.log`、`logs/score_*.log`、`logs/pip_*.log`、`logs/fetch_wheels.log`、`logs/download_model.log`。
- 模型权重：`research/grounding/models/Qwen3-VL-2B-Instruct/`（4.26 GB，LFS sha256 OK）；wheels：`research/grounding/wheels/`（torch 2.4 GB + torchvision 5.9 MB，sha256 OK）。
- 测试：`tests/test_grounding_contract.py` 67 个（含 frame_scale、env 配置、mock 适配器；无需 torch/权重）。

---

## 8. 已知限制、风险与替代方案

1. **6 GB 显存是硬约束**：桌面占约 0.6–1.25 GB；4bit 余量 ~3 GB（稳），bf16 不量化实测可跑但余量仅 0.4–0.8 GB（峰值 allocated 4319 MiB），**默认用 4bit；bf16 只作 opt-in，并要求 free VRAM ≥4.8 GB、失败可回退**。本机实录另见 §7.1/§7.6：其他 agent/桌面负载会改变空闲显存与延迟。
2. **2B 通用 VLM 的定位精度有限**：合成 76 目标：默认档 88.16% hit / 77.63% center，bf16 opt-in 93.42% / 81.58%；真实桌面（IDE、CAD、中文桌面、密集小图标、深色主题）会更难；合成数据里最弱的是 `light_desktop_files`（13/17）以及小图标/列表行/窄文字链。强烈建议：低置信度先准星 / 裁剪复核 / 慢脑确认；对高价值场景升级 Qwen3-VL-4B 或专精模型（本机未验证 4B）。
3. **置信度未校准**：`mean_token_prob` 是序列平均 token 概率，不是“定位正确概率”；不要单凭阈值自动点击。可加：多候选一致性、裁剪二次定位一致性、裁剪-全屏一致性作为更强的自一致性信号。
4. **坐标约定风险**：不同模型/版本对坐标空间的说法不一致（0..1000 vs 绝对像素 vs 0..1）。适配器按家族设定默认（Qwen3-VL/UGround/UI-TARS = norm_1000），并提供 `coord_space` 显式覆盖 + `norm_1` 形态自动识别。接入新模型**必须先用单测/小样本核对**坐标映射（两轴都要验证，避免 x 没缩放、y 缩放了这类错误）。
5. **模型输出格式漂移**：Qwen3-VL 偶尔可能输出 markdown/多个框/解释文字；解析器按优先级和 think 尾段处理，但遇到未覆盖格式会返回 `ok=False` 并保留 `raw`。生产中应监控 `error`/`unparseable` 比例并持续补解析用例。
6. **下载/网络**：HuggingFace 主站与 GitHub 超时；依赖 hf-mirror/ModelScope/SJTU 镜像；总带宽 ~5.7 MB/s，大文件必须串行 + 分块 + 校验（并发下载会让 pip 拿到 0 字节 wheel/超时，见 §3.3）。ModelScope 命令见 §3.4。`modelscope` 包本机未安装，命令未执行（API 200 已验证可达）。
7. **GPU 依赖**：Windows 上 bitsandbytes 4bit 本机实测可用（0.51.0 wheel + torch 2.6.0+cu124）；安装时先装 CUDA torch 再装 transformers/accelerate/bitsandbytes，否则 pip 会从 PyPI 拉 CPU torch 并卡住。若 bnb 不可用：可尝试 bf16（需 ≥4.8 GB free，余量小）或云端 API。`torch` 必须是 CUDA 版；PyPI `torch` 是 CPU 版，不适合实时快眼。
8. **延迟/环境波动**：p50 1.51–1.94 s 是 13:12–13:23 连续评测窗口的结果；13:25 共享负载下同配置复测单次 3.5–7.6 s（warmup 24.7 s）。2B decode 对 CPU 竞争敏感；engine 上线前须在目标环境实测，不要把本报告的绝对毫秒当 SLA。首次推理比稳态慢（见 §7.1），生产用 `warmup(run_inference=True)`。
9. **云端兜底（未实现，建议保留接口）**：`Grounder` 协议与 `GroundingResult` 不变，新增 `CloudGrounder` 即可（DashScope Qwen-VL / OpenAI-compatible 的 grounding prompt，base64 截图 + 目标，返回同结构）。适用：本机 OOM、需要更高精度、或延迟/并发要求超出本地 2B 能力（尤其 p50<300 ms 目标）。注意 API key 只走环境变量、不进日志/仓库；本报告与代码未包含任何 key。本任务未实现/未调用云端。
10. **合规**：`Qwen2.5-VL-3B-Instruct` 与 `Holo1.5-3B` 为 Qwen Research License（非商用）；如产品要商用，优先 Apache-2.0 的 Qwen3-VL-2B/4B、UGround-V1-2B/7B、UI-TARS、Holo1.5-7B，或先做法务确认。`Datawall/brend-2b-260602` 虽标 Apache-2.0，但下载量极小、未经本机验证，不建议直接生产使用。
11. **合成基准 ≠ 真实桌面**：§7 的数字只证明“模型在本机可跑 + 合成 UI 上有效”，不代表真实 Windows 桌面/中文界面准确率；真实桌面评测需在 `datasets/ui_gallery` 或用户授权截图上另行进行。
12. **未验证项**：UGround/UI-TARS/Qwen3-VL-4B/Holo 等未实际下载推理（仅元数据/模型卡/解析器支持）；point-only prompt、裁剪二次定位全量、768×480 全量准确率、torch.compile/其他 attention 后端、4bit compute dtype fp16、以及真实桌面延迟/精度均未做；`frame_scale` 已单测但未在全量评测中使用（全量均为 1024×640 原分辨率）。

---

## 9. 依赖变更建议（不改 `requirements.txt`）

v1.10 的 `requirements.txt` 保持不变（ONNX/OCR 路径仍是 fallback）。建议 v2.0 新增**可选**依赖文件 `requirements-grounding.txt`（或在 `requirements.txt` 末尾以注释说明可选 extra），内容：

```text
# --- grounding (optional; local HF VLM fast-eye) ---
# 1) CUDA torch must come from PyTorch/SJTU mirror, NOT plain PyPI (PyPI wheel is CPU-only).
#    Windows + CUDA 12.4 example (tested: torch 2.6.0+cu124 / torchvision 0.21.0+cu124):
#    pip install torch==2.6.0 torchvision==0.21.0 --index-url https://download.pytorch.org/whl/cu124
#    (on this machine the official index timed out; SJTU mirror wheels were fetched by research/grounding/fetch_wheels.py)
torch==2.6.0
torchvision==0.21.0
transformers==4.57.6
accelerate==1.16.0
bitsandbytes==0.51.0     # only needed for 4bit/8bit on CUDA (Windows wheel; tested)
safetensors==0.8.0
huggingface_hub==0.36.2  # transformers 4.57.6 requires <1.0; do NOT let pip pick 2.x
tokenizers==0.22.2       # transformers 4.57.6 requires >=0.22,<0.23
psutil>=5.9              # accelerate requires it
# pillow, numpy already present in requirements.txt
```

- **注意顺序**：先装 CUDA torch/torchvision，再装 `transformers accelerate bitsandbytes safetensors`；否则 pip 会为了 `accelerate`/`bitsandbytes` 的 `torch` 依赖去 PyPI 拉 CPU 版 torch（本机实测踩坑）。
- **本机实际安装方式**（绕开镜像超时/CPU torch）：`fetch_wheels.py` 下载 torch/torchvision 本地 wheel 并 sha256 校验后 `pip install`；其余包用 `pip install --no-deps "transformers==4.57.6" accelerate bitsandbytes safetensors "huggingface_hub==0.36.2" "tokenizers==0.22.2" regex filelock`（固定 hub/tokenizers 版本，避免 `--no-deps` 下装到不兼容的最新 2.x）；再装 `requests fsspec sympy networkx jinja2 typing-extensions psutil`。`--no-deps` 仅用于本机受带宽限制的排障，正常网络环境用上面的 requirements 即可。
- 模型权重不入 git/requirements：由 `download_model.py`/ModelScope/`huggingface_hub` 下载到 `research/grounding/models/` 或部署目录；权重 4.26 GB。
- CPU-only 回退：`pip install torch --index-url https://download.pytorch.org/whl/cpu` + `transformers`；`HFGrounder(device="cpu", quantization="none")` 可运行但很慢，仅建议离线调试。
- 版本锁定依据：本机 `transformers` 最新为 5.27.1，但 Qwen3-VL 在 4.57 已稳定支持且 API 与已知代码/文档一致，故选 `4.57.6`；升级 5.x 前需重跑 `test_grounding_contract.py` 与真实推理冒烟。

---

## 10. 复现步骤

```powershell
cd D:\APP\deepseek\许愿池\luozi
$py = 'D:\APP\deepseek\许愿池\luozi\.venv\Scripts\python.exe'

# 0) 契约/解析器/mock 测试（67 个；不需要权重）
& $py -m unittest discover -s tests -p "test_grounding*.py" -v

# 1) 下载模型（hf-mirror；本机已验证）—— 约 13 分钟 @5.7 MB/s
& $py research/grounding/download_model.py --repo Qwen/Qwen3-VL-2B-Instruct `
    --out research/grounding/models/Qwen3-VL-2B-Instruct --conns 8

# 2) 下载 CUDA wheels（SJTU；本机已验证）并安装
& $py research/grounding/fetch_wheels.py --conns 8
& $py -m pip install research/grounding/wheels/torch-2.6.0+cu124-cp312-cp312-win_amd64.whl `
    research/grounding/wheels/torchvision-0.21.0+cu124-cp312-cp312-win_amd64.whl
& $py -m pip install "transformers==4.57.6" "accelerate==1.16.0" "bitsandbytes==0.51.0" `
    "safetensors==0.8.0" "huggingface_hub==0.36.2" "tokenizers==0.22.2" psutil

# 3) 真实推理 —— 默认稳妥档（4bit + bbox-only + 32 token，全量 76；约 2.5 分钟）
& $py research/grounding/run_grounding_eval.py `
    --model-path research/grounding/models/Qwen3-VL-2B-Instruct `
    --dataset datasets/synth_grounding --tag qwen3vl2b_4bit_bboxonly32_full `
    --quantization 4bit --dtype bfloat16 --prompt-variant bbox_only --max-new-tokens 32 --overlay

# 3b) 本机 bf16 opt-in 档（需 free VRAM ≥4.8GB；全量约 2 分钟）
& $py research/grounding/run_grounding_eval.py `
    --model-path research/grounding/models/Qwen3-VL-2B-Instruct `
    --dataset datasets/synth_grounding --tag qwen3vl2b_bf16_bboxonly32_full `
    --quantization none --dtype bfloat16 --prompt-variant bbox_only --max-new-tokens 32 --overlay

# 3c) 原默认基线（4bit + 带 label 官方模板 + 64 token）与性能消融
& $py research/grounding/run_grounding_eval.py --tag qwen3vl2b_4bit_full --prompt-variant label --max-new-tokens 64
& $py research/grounding/run_ablation.py --out research/grounding/results/ablation.json

# 4) 官方评分（eval-harness 提供）
& $py eval/score_grounding.py `
    --predictions research/grounding/results/predictions_qwen3vl2b_4bit_bboxonly32_full.json `
    --ground-truth datasets/synth_grounding/ground_truth.json `
    --out research/grounding/results/score_qwen3vl2b_4bit_bboxonly32_full.json

# 5) 用环境变量启动（engine 侧推荐写法）
$env:LUOZI_GROUNDER_MODEL = 'research/grounding/models/Qwen3-VL-2B-Instruct'
$env:LUOZI_GROUNDER_QUANTIZATION = '4bit'          # 或 none + bf16（opt-in）
$env:LUOZI_GROUNDER_DTYPE = 'bfloat16'
$env:LUOZI_GROUNDER_MAX_NEW_TOKENS = '32'
$env:LUOZI_GROUNDER_LOGPROB = '1'
$env:LUOZI_GROUNDER_LOCAL_ONLY = '1'
# g = HFGrounder(); g.warmup(run_inference=True); res = g.ground(make_request(frame, "点击保存按钮"))
```

> 说明：`run_grounding_eval.py` 的 `--prompt-variant` 缺省为 `label`（保留基线复现）；`HFGrounder` 自身缺省为 `auto`→bbox-only。直接构造 `HFGrounder()` 不传 prompt 时即低延迟档。

---

## 11. 参考来源

- Qwen3-VL-2B-Instruct 模型卡 / 权重元数据：<https://hf-mirror.com/Qwen/Qwen3-VL-2B-Instruct>（本地快照 `research/grounding/cards_Qwen__Qwen3-VL-2B-Instruct.md`）
- Qwen3-VL 坐标约定（0–1000 归一化、`bbox_2d`）：<https://github.com/modelscope/ms-swift/pull/6206/commits/e8bba54bb694f802106594249a53b6a2ac10e9c0>（ms-swift 文档：Qwen3-VL bbox output uses normalized 1000 relative coordinates）
- UGround-V1-2B 模型卡（prompt、ScreenSpot 表、0–1000、temperature 0）：<https://hf-mirror.com/osunlp/UGround-V1-2B>（`cards_osunlp__UGround-V1-2B.md`）
- UI-TARS-2B-SFT 模型卡：<https://hf-mirror.com/ByteDance-Seed/UI-TARS-2B-SFT>（`cards_ByteDance-Seed__UI-TARS-2B-SFT.md`）
- Holo1.5-3B 模型卡（许可说明）：<https://hf-mirror.com/Hcompany/Holo1.5-3B>（`cards_Hcompany__Holo1.5-3B.md`）
- OS-Atlas-Base-7B 模型卡：<https://hf-mirror.com/OS-Copilot/OS-Atlas-Base-7B>
- Datawall/brend-2b-260602（第三方 Qwen3-VL-2B ScreenSpot-Pro 微调，43.26%→48.39%）：<https://hf-mirror.com/Datawall/brend-2b-260602>
- 本仓库：`docs/ARCHITECTURE_V2.md`、`datasets/synth_grounding/README.md`、`eval/score_grounding.py`

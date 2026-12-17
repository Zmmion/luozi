# vision_stream 实验目录

本目录只放 `vision_stream.AdaptiveScreenStream` 的真实主屏基准脚本与**统计结果**。不保存任何屏幕截图或 JPEG 帧；`results/` 里的 JSON/Markdown 只包含 fps、字节数、耗时、数量与 CPU 等聚合数据。

| 文件 | 说明 |
|---|---|
| `benchmark.py` | 真实主屏基准脚本（mss 抓主屏，统计仅落盘） |
| `results/benchmark.json` | 一次完整运行的全部原始统计（meta + 每个 cell 的 StreamStats、观测延迟） |
| `results/benchmark_tables.md` | 由脚本生成的 Markdown 表格（`docs/VISION_STREAM.md` 的基准表来源） |
| `results/benchmark_summary.txt` | 由 `benchmark.json` 重新生成的 UTF-8 干净摘要（逐格进度 + 表格）；原始 PowerShell 控制台日志因中文编码问题已删除 |

## 运行

在仓库根目录、使用项目虚拟环境（需要 `mss`、`Pillow`、`numpy`，不依赖 pytest/psutil）：

```powershell
D:\APP\deepseek\许愿池\luozi\.venv\Scripts\python.exe experiments\vision_stream\benchmark.py
```

默认会真实抓取主屏约 4 分钟：`adaptive` 12s/格 × 9、`saturated` 10s/格 × 9、`ceiling` 10s/格 × 3，再加 1s 预热。参数见 `--help`；每个 cell 的时长下限为 10s。脚本不会调用 PyAutoGUI，也不会移动鼠标/发送按键，只读取像素。

快速验证脚本本身（不跑完整基准）：

```powershell
python -c "import sys; sys.path.insert(0,'experiments/vision_stream'); import benchmark, argparse; print(benchmark.run_case('adaptive', 1024, 'acting', 72, 2.0, argparse.Namespace(ceiling_fps=30.0))['stats'])"
```

## 方法要点

- **adaptive**：默认配置（变化阈值 0.5、最小发送间隔 50ms、keyframe 2.5s、`always_send_routes=()`）。主屏静止时只发首帧和周期 keyframe；`acting` 采集仍按 12fps 跑。桌面上恰有真实变化时会额外发送（见 `keyframes/change_frames`）。
- **saturated**：`change_threshold=0`、`min_send_interval_s=0`、`always_send_routes` 全开，保持目标 fps 1/5/12，用于观察"每帧都编码"时的字节/CPU/耗时。
- **ceiling**：`acting` 路由目标 30fps、每帧都编码，实测采集+编码吞吐上限。
- CPU% 为 `time.process_time()` 增量 / 墙钟时间 × 100，统计**整个 benchmark 进程**（采集线程、Pillow 编码、20ms 轮询主线程），不是单线程、也不含 DWM/其他进程；本环境没有 psutil，未安装新包。
- 观测延迟 = 轮询时刻 `time.time()` − `ScreenFrame.captured_at`，含抓屏、缩放、缩略图、编码、队列与最多约 20ms 的轮询等待，不含模型/网络。
- 单轮测量、共享桌面（其他 agent 可能打开窗口造成变化与抖动）；数字只代表本次运行，调参后应重跑。
- 字节数取决于当时屏幕内容：本次运行桌面主要是浅色 UI、近乎静止，JPEG 偏小，属于偏乐观的字节估计。

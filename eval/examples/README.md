# eval/examples 与 eval/results 说明

本目录的预测文件与 traces **全部是合成/基线数据，不是任何模型的真实成绩**：

| 文件 | 性质 | 说明 |
|---|---|---|
| `oracle_predictions.json` | **ORACLE** 合成基线 | 直接把 GT 的 center/bbox 当预测；验证评分器「全对 = 100%」与坐标约定；无延迟（未测量）。 |
| `mock_predictions.json` | **MOCK** 合成基线 | 由 `eval/make_mock_predictions.py`（seed=7）对 GT 做确定性几何抖动：center 32 / inside 25 / near_miss 16 / miss 1，另故意漏报 2 个目标、22 条用候选列表 schema；`latency_ms` 是 lognormal 合成值（`latency_source="mock_synthetic (NOT measured)"`），**不是测得的延迟**。 |
| `sample_traces.jsonl` | **合成遥测样例** | 由 `make_sample_traces.py` 编排的 6 个任务、41 条事件（含 1 条无 task_id 会话事件），覆盖成功 / verifier 失败却自述成功 / 未验证却自述成功 / 放弃 / 重试后成功 / 点错目标。用于演示与回归 `eval/metrics.py` 口径。 |
| `make_sample_traces.py` | 样例生成脚本 | 运行后重写 `sample_traces.jsonl`（固定假时间戳，可复现）。 |
| `make_mock_predictions.py`（在 `eval/` 下） | MOCK/ORACLE 生成脚本 | 运行后重写 `oracle_predictions.json` 与 `mock_predictions.json`。 |

`eval/results/` 中是对应的真实运行产物（由当前代码计算）：

| 文件 | 生成命令 |
|---|---|
| `score_oracle.json` | `python eval/score_grounding.py --predictions eval/examples/oracle_predictions.json --ground-truth datasets/synth_grounding/ground_truth.json --out eval/results/score_oracle.json` |
| `score_mock.json` | `python eval/score_grounding.py --predictions eval/examples/mock_predictions.json --ground-truth datasets/synth_grounding/ground_truth.json --out eval/results/score_mock.json` |
| `metrics_sample.json` | `python eval/metrics.py eval/examples/sample_traces.jsonl --out eval/results/metrics_sample.json` |

**不要把 mock/oracle 的数字当作模型 grounding 成绩**；真实模型预测请另建文件并标注 `"kind": "model"`、`"model": "<真实模型名>"`、`"latency_source": "measured"`，再由 `eval/score_grounding.py` 评分。完整 schema、口径与结果见 [`docs/EVAL_HARNESS.md`](../../docs/EVAL_HARNESS.md)。

> **真实模型成绩（引用 gui-grounder，2026-12-17）**：三套全量 76 目标预测在 `research/grounding/results/predictions_*.json`，评分为同目录 `score_*.json`（由本评分器计算，不在 `eval/results/` 里）；数字、口径（合成基准、非真实桌面、延迟 13:12–13:23 窗口与共享负载下 ±1.5–2× 环境波动）与限制见 [`docs/EVAL_HARNESS.md`](../../docs/EVAL_HARNESS.md) §6.5 及 [`docs/GROUNDING_MODELS.md`](../../docs/GROUNDING_MODELS.md) §7。本目录的 `mock_predictions.json` / `oracle_predictions.json` 仍只是合成基线，**不是**模型成绩。

# -*- coding: utf-8 -*-
"""落子 v2.0 评测包：遥测指标（metrics）与 grounding 评分（score_grounding）。

直接运行脚本时也可用::

    python eval/metrics.py <traces.jsonl> [--out result.json]
    python eval/score_grounding.py --predictions pred.json --ground-truth datasets/synth_grounding/ground_truth.json
"""

from .metrics import compute_metrics, load_events, format_summary
# 注意：不要把函数名起成与子模块同名（否则 ``from eval import score_grounding`` 会拿到函数而非模块）。
from .score_grounding import score_grounding as evaluate_grounding, format_score_summary

__all__ = [
    "compute_metrics",
    "load_events",
    "format_summary",
    "evaluate_grounding",
    "format_score_summary",
]

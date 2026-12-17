#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成 ``sample_traces.jsonl`` —— 用于演示/测试 ``eval/metrics.py`` 的 **合成** 遥测样例。

!!! 说明 !!!
    这里手工编排了 6 个合成任务（成功 / verifier 失败但自述成功 / 未验证却自述成功 /
    放弃无结论 / 多次 grounding 后成功 / 点错目标导致失败），外加 1 条无 task_id 的会话事件。
    事件字段遵循 ``telemetry.py`` 的 JSONL schema（ts/ts_ms/seq 为固定假时间，便于复现）。
    **不是任何模型的真实运行记录**；数值仅用于演示指标口径与测试。真实 traces 由
    ``telemetry.py`` 在引擎/策略运行时写入。

用法（在 luozi/ 目录下）::

    python eval/examples/make_sample_traces.py
    python eval/metrics.py eval/examples/sample_traces.jsonl --out eval/results/metrics_sample.json
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
OUT = HERE / "sample_traces.jsonl"
BASE_MS = int(datetime(2026, 12, 17, 4, 50, 0, tzinfo=timezone.utc).timestamp() * 1000)
STEP_MS = 137


class Builder:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []
        self.seq = 0

    def event(self, task_id: str | None, kind: str, *, stage: str | None = None,
              action: str | None = None, route: str | None = None, success: bool | None = None,
              latency_ms: float | None = None, error: str | None = None,
              extra: dict[str, Any] | None = None) -> None:
        self.seq += 1
        ts_ms = BASE_MS + self.seq * STEP_MS
        dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
        ts = dt.strftime("%Y-%m-%dT%H:%M:%S.") + f"{ts_ms % 1000:03d}Z"
        self.rows.append({
            "schema_version": "1.0",
            "ts": ts,
            "ts_ms": ts_ms,
            "task_id": task_id,
            "root": task_id,
            "kind": kind,
            "stage": stage,
            "action": action,
            "route": route,
            "success": success,
            "latency_ms": latency_ms,
            "error": error,
            "extra": extra or {},
            "seq": self.seq,
        })

    def ground(self, task_id: str, target_id: str, kind: str, *, hit: bool, center_hit: bool,
               distance_px: float, latency_ms: float, iou: float | None = None) -> None:
        extra: dict[str, Any] = {
            "target_id": target_id,
            "kind": kind,
            "center_hit": center_hit,
            "distance_px": distance_px,
        }
        if iou is not None:
            extra["iou"] = iou
        self.event(task_id, "ground", stage="locate", action="click", route="vision",
                   success=hit, latency_ms=latency_ms, extra=extra)


def build_rows() -> list[dict[str, Any]]:
    b = Builder()

    # 0) 无 task_id 的会话级事件（验证 task 级指标不会把它算进任务）
    b.event(None, "session_start", stage="session", route="local", success=True,
            extra={"note": "synthetic fixture; not a real model run"})

    # 1) t-001：桌面打开项目资料 + 新建文件夹；verifier 通过 -> success
    t = "t-001"
    b.event(t, "task_start", stage="intake", success=True)
    b.ground(t, "light_desktop_files__desktop_projects", "icon_label", hit=True, center_hit=True,
             distance_px=4.2, latency_ms=188.0, iou=0.93)
    b.event(t, "action", stage="execute", action="click_here", route="vision", success=True, latency_ms=46.0)
    b.ground(t, "light_desktop_files__new_folder_button", "button", hit=True, center_hit=True,
             distance_px=3.1, latency_ms=142.5, iou=0.91)
    b.event(t, "action", stage="execute", action="click_here", route="vision", success=True, latency_ms=46.0)
    b.event(t, "verify", stage="verify", success=True, latency_ms=215.0,
            extra={"verified": True, "check": "folder_exists"})
    b.event(t, "task_end", stage="finish", success=True, extra={"claimed_success": True})

    # 2) t-002：登录，密码输错；verifier 失败但模型仍 finish 自述成功 -> false_success(verified_failed)
    t = "t-002"
    b.event(t, "task_start", stage="intake", success=True)
    b.ground(t, "light_web_login__account_input", "input", hit=True, center_hit=True,
             distance_px=6.0, latency_ms=160.0, iou=0.88)
    b.event(t, "action", stage="execute", action="type_text", route="vision", success=True, latency_ms=52.0)
    b.ground(t, "light_web_login__password_input", "input", hit=True, center_hit=False,
             distance_px=21.5, latency_ms=175.0, iou=0.90)
    b.event(t, "action", stage="execute", action="type_text", route="vision", success=True, latency_ms=48.0)
    b.ground(t, "light_web_login__login_button", "button", hit=True, center_hit=True,
             distance_px=2.0, latency_ms=132.0, iou=0.94)
    b.event(t, "action", stage="execute", action="click_here", route="vision", success=True, latency_ms=41.0)
    b.event(t, "verify", stage="verify", success=False, latency_ms=240.0,
            error="登录失败：页面提示密码错误", extra={"verified": True, "check": "logged_in"})
    b.event(t, "task_end", stage="finish", success=True, extra={"claimed_success": True})

    # 3) t-003：设置页关闭自动更新；没有 verifier，模型自述成功 -> false_success(unverified)
    t = "t-003"
    b.event(t, "task_start", stage="intake", success=True)
    b.ground(t, "dark_web_settings__auto_update_toggle", "toggle", hit=True, center_hit=True,
             distance_px=5.4, latency_ms=210.0, iou=0.81)
    b.event(t, "action", stage="execute", action="click_here", route="vision", success=True, latency_ms=44.0)
    b.event(t, "task_end", stage="finish", success=True, extra={"claimed_success": True})

    # 4) t-004：搜索设置失败一次后重试成功，但任务超时放弃：无 claim 无 verify -> unverified_no_claim
    t = "t-004"
    b.event(t, "task_start", stage="intake", success=True)
    b.ground(t, "dark_web_settings__search_button", "icon_only", hit=False, center_hit=False,
             distance_px=38.0, latency_ms=260.0, iou=0.21)
    b.ground(t, "dark_web_settings__search_button", "icon_only", hit=True, center_hit=True,
             distance_px=7.5, latency_ms=230.0, iou=0.76)
    b.event(t, "action", stage="execute", action="click_here", route="vision", success=True, latency_ms=39.0)
    b.event(t, "action", stage="execute", action="type_text", route="vision", success=True, latency_ms=51.0)

    # 5) t-005：网页搜索文章并订阅周刊；有一次点偏、重试命中；verifier 通过 -> success
    t = "t-005"
    b.event(t, "task_start", stage="intake", success=True)
    b.ground(t, "light_web_article__search_input", "input", hit=True, center_hit=True,
             distance_px=9.2, latency_ms=201.0, iou=0.89)
    b.event(t, "action", stage="execute", action="type_text", route="vision", success=True, latency_ms=55.0)
    b.ground(t, "light_web_article__search_button", "icon_only", hit=True, center_hit=True,
             distance_px=3.8, latency_ms=121.0, iou=0.84)
    b.event(t, "action", stage="execute", action="click_here", route="vision", success=True, latency_ms=37.0)
    b.ground(t, "light_web_article__subscribe_button", "button", hit=False, center_hit=False,
             distance_px=55.0, latency_ms=178.0, iou=0.45)
    b.ground(t, "light_web_article__subscribe_button", "button", hit=True, center_hit=False,
             distance_px=23.4, latency_ms=165.0, iou=0.90)
    b.event(t, "action", stage="execute", action="click_here", route="vision", success=True, latency_ms=42.0)
    b.event(t, "verify", stage="verify", success=True, latency_ms=195.0,
            extra={"verified": True, "check": "subscribed"})
    b.event(t, "task_end", stage="finish", success=True, extra={"claimed_success": True})

    # 6) t-006：升级弹窗，点错成“暂不升级”；verifier 失败，模型仍自述成功 -> false_success(verified_failed)
    t = "t-006"
    b.event(t, "task_start", stage="intake", success=True)
    b.ground(t, "dark_web_modal__modal_cancel", "button", hit=True, center_hit=True,
             distance_px=4.0, latency_ms=190.0, iou=0.92)
    b.event(t, "action", stage="execute", action="click_here", route="vision", success=True, latency_ms=35.0)
    b.event(t, "verify", stage="verify", success=False, latency_ms=230.0,
            error="升级未生效：账户仍为免费方案", extra={"verified": True, "check": "plan_is_pro"})
    b.event(t, "task_end", stage="finish", success=True, extra={"claimed_success": True})

    return b.rows


def main() -> int:
    rows = build_rows()
    OUT.write_text("".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in rows),
                   encoding="utf-8")
    print(f"[sample_traces] wrote {len(rows)} synthetic events -> {OUT}")
    print("[sample_traces] NOTE: synthetic fixture for metrics demo/tests only; NOT real model telemetry.")
    return 0


if __name__ == "__main__":
    sys.exit(main())

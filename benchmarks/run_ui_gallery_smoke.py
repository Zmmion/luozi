#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ui_gallery 的可选真实输入 smoke test（会移动真实鼠标/键盘，必须显式 --yes）。

它把 ``benchmarks/ui_gallery.py`` 作为独立子进程启动，读取运行时写出的
``groundtruth.json``，再通过仓库现有的 ``luozi/executor.py``（Windows 真实鼠标/键盘）
按 ground truth 的屏幕坐标点击若干目标，并轮询 ``state.json`` 验证状态更新：

    图标点击 -> 复选框切换两次(纠错) -> 输入框中文输入 -> 文字链接 -> 保存(saved.json)
    -> 打开模态弹窗 -> 弹窗“应用” -> 下拉选择“每周” -> 重置(保留历史/保存快照)
    -> 再开弹窗后 Esc 取消（不计 popup_cancel 点击） -> 关闭靶场子进程

安全约定
--------
* 不带 ``--yes`` 时只打印计划并退出（退出码 2），**不会启动窗口、不会移动鼠标**。
* 运行时会移动真实鼠标并输入文本；请不要在远程会议/演示中运行，或先确认桌面空闲。
* 靶场置顶并在 --auto-close-after（默认 60s）自动退出；脚本 finally 中会终止子进程、
  恢复鼠标位置。输出目录默认是系统临时目录，--keep 可保留证据（--out-dir 指定则保留）。
* 依赖仅限现有 venv：pyautogui / pyperclip 由 executor.py 使用，不安装新包。

用法::

    cd D:\\APP\\deepseek\\许愿池\\luozi
    .\\.venv\\Scripts\\python.exe benchmarks\\run_ui_gallery_smoke.py            # 仅打印计划
    .\\.venv\\Scripts\\python.exe benchmarks\\run_ui_gallery_smoke.py --yes      # 真正执行
    .\\.venv\\Scripts\\python.exe benchmarks\\run_ui_gallery_smoke.py --yes --keep --seed 2026
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parent
UI_GALLERY = HERE / "ui_gallery.py"

if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import ui_gallery as ug  # noqa: E402

PLAN = [
    "等待靶场窗口就绪（groundtruth.json + state.json）",
    "真实点击 icon_red_circle -> click_counts.icon_red_circle == 1，dirty 不变",
    "真实点击 checkbox_auto_backup 两次（开/关）再点一次开 -> checkboxes.auto_backup / click_counts 校验",
    "真实点击 entry_note 并用 type_text 输入中文“落子 smoke” -> entry_text.note 校验",
    "真实点击 link_help -> click_counts.link_help == 1",
    "真实点击 btn_save -> saved.json 写出、dirty == false、saved_snapshot 校验",
    "真实点击 btn_open_dialog -> dialog_open == true、groundtruth popup screen 坐标回填",
    "真实点击弹窗 popup_apply -> dialog_result == applied、dialog_open == false",
    "真实点击 dropdown_frequency 展开画布内下拉浮层，再点浮层选项 option_weekly -> selected_option == 每周 且菜单收起",
    "真实点击 btn_reset -> 表单清空、reset_count == 1、click_counts 与 saved_snapshot 保留",
    "再次打开弹窗并真实按 Esc -> dialog_result == cancelled 且 click_counts.popup_cancel == 0",
]


class SmokeError(RuntimeError):
    pass


def read_json(path: Path) -> Any:
    """尽最大努力读取原子写出的 JSON；短暂重试避免撞上写盘瞬间。"""
    last_exc: Exception | None = None
    for _ in range(40):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception as exc:  # FileNotFoundError / JSONDecodeError / PermissionError
            last_exc = exc
            time.sleep(0.025)
    raise SmokeError(f"cannot read JSON {path}: {last_exc}")


def short_state(state: dict) -> str:
    return json.dumps(
        {
            "click_counts": {k: v for k, v in state.get("click_counts", {}).items() if v},
            "entry_text": state.get("entry_text"),
            "checkboxes": state.get("checkboxes"),
            "selected_option": state.get("selected_option"),
            "dialog_open": state.get("dialog_open"),
            "dialog_result": state.get("dialog_result"),
            "dirty": state.get("dirty"),
            "reset_count": state.get("reset_count"),
            "saved_snapshot": state.get("saved_snapshot"),
        },
        ensure_ascii=False,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="ui_gallery 真实鼠标/键盘 smoke test（必须显式 --yes；否则只打印计划）。",
        epilog="示例: python benchmarks/run_ui_gallery_smoke.py --yes --keep",
    )
    parser.add_argument("--yes", action="store_true", help="确认允许移动真实鼠标/键盘并启动置顶窗口（不加则只打印计划，退出码 2）")
    parser.add_argument("--seed", type=int, default=ug.DEFAULT_SEED, help=f"传给 ui_gallery 的 seed（默认 {ug.DEFAULT_SEED}）")
    parser.add_argument("--geometry", default="1000x620+80+60", help="传给 ui_gallery 的几何（默认 1000x620+80+60）")
    parser.add_argument("--out-dir", default=None, help="证据目录（默认在系统临时目录新建；--out-dir 指定则保留）")
    parser.add_argument("--keep", action="store_true", help="保留临时输出目录（groundtruth/state/history/saved/日志）")
    parser.add_argument("--auto-close-after", type=float, default=60.0, help="靶场兜底自动关闭秒数（默认 60）")
    parser.add_argument("--startup-timeout", type=float, default=15.0, help="等待靶场就绪秒数（默认 15）")
    args = parser.parse_args(argv)

    if not args.yes:
        print("run_ui_gallery_smoke: 未提供 --yes，仅打印计划（不移动鼠标、不启动窗口）。", file=sys.stderr)
        for i, line in enumerate(PLAN, 1):
            print(f"  {i:2d}. {line}")
        print("确认桌面空闲后，加 --yes 真正执行。", file=sys.stderr)
        return 2

    try:
        geom = ug.parse_geometry(args.geometry)
    except ug.GalleryError as exc:
        print(f"run_ui_gallery_smoke: error: {exc}", file=sys.stderr)
        return 2
    if args.auto_close_after <= 0:
        print("run_ui_gallery_smoke: error: --auto-close-after must be > 0", file=sys.stderr)
        return 2

    # DPI 感知必须先于 pyautogui / executor 的坐标计算；executor 自己也会尝试设置。
    ug.enable_dpi_awareness()
    import pyautogui  # noqa: E402  (executor 依赖；真实输入前先导入以便恢复鼠标)
    from executor import WindowsActionExecutor  # noqa: E402

    out_dir_given = args.out_dir is not None
    out_dir = Path(args.out_dir).expanduser().resolve() if out_dir_given else Path(tempfile.mkdtemp(prefix="luozi_ui_gallery_smoke_"))
    out_dir.mkdir(parents=True, exist_ok=True)
    gt_path = out_dir / "groundtruth.json"
    state_path = out_dir / "state.json"
    saved_path = out_dir / "saved.json"
    log_path = out_dir / "gallery_stderr.log"
    # 清理可能残留的上一轮运行产物（out_dir 是本脚本/靶场专用目录）。
    for stale in (gt_path, state_path, saved_path, out_dir / "state_history.jsonl", log_path):
        try:
            if stale.exists():
                stale.unlink()
        except OSError:
            pass

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    cmd = [
        sys.executable,
        str(UI_GALLERY),
        "--seed", str(args.seed),
        "--geometry", geom.tk_geometry(),
        "--out-dir", str(out_dir),
        "--auto-close-after", str(args.auto_close_after),
    ]

    ex = WindowsActionExecutor()
    try:
        orig_pos = pyautogui.position()
    except Exception:
        orig_pos = None

    steps: list[dict[str, Any]] = []
    log_handle = None
    proc: subprocess.Popen | None = None
    failure: str | None = None

    def record(name: str, ok: bool, detail: str) -> None:
        steps.append({"name": name, "ok": bool(ok), "detail": detail})
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}", flush=True)

    def wait_state(pred: Callable[[dict], bool], timeout: float = 4.0, label: str = "") -> dict:
        deadline = time.monotonic() + timeout
        last: dict | None = None
        last_exc: Exception | None = None
        while time.monotonic() < deadline:
            if proc is not None and proc.poll() is not None:
                raise SmokeError(f"gallery process exited early (code {proc.returncode}) while waiting for {label}")
            try:
                last = json.loads(state_path.read_text(encoding="utf-8"))
                if pred(last):
                    return last
            except Exception as exc:
                last_exc = exc
            time.sleep(0.04)
        raise SmokeError(f"timeout waiting for {label or 'state'}; last={short_state(last) if last else None}; err={last_exc}")

    def exec_ok(name: str, payload: dict | None = None) -> dict:
        result = ex.run(name, payload or {})
        if not result.get("ok"):
            raise SmokeError(f"executor {name} failed: {result.get('error')}")
        return result

    def click_window_target(tid: str, popup: bool = False, dropdown_menu: bool = False) -> None:
        gt = read_json(gt_path)
        if popup:
            block = gt["popup"]
            origin = block.get("client_origin_on_screen")
            if not origin:
                raise SmokeError("popup groundtruth screen origin not populated yet")
            w, h = block["width"], block["height"]
            targets = block["targets"]
        else:
            block = gt["window"]
            origin = block.get("client_origin_on_screen")
            if not origin:
                raise SmokeError("window groundtruth screen origin missing")
            w, h = block["width"], block["height"]
            targets = gt["dropdown_menu"]["targets"] if dropdown_menu else gt["targets"]
        target = next((t for t in targets if t["id"] == tid), None)
        if target is None:
            raise SmokeError(f"target {tid} not in groundtruth")
        cx, cy = target["center"]
        ex.set_monitor(int(origin[0]), int(origin[1]), int(w), int(h))
        exec_ok("click", {"x": cx / w * 1000.0, "y": cy / h * 1000.0, "duration": 0.12})

    def run_step(name: str, fn: Callable[[], str]) -> bool:
        nonlocal failure
        try:
            detail = fn()
        except Exception as exc:  # noqa: BLE001 - smoke 需要报告任意失败
            failure = f"{name}: {type(exc).__name__}: {exc}"
            record(name, False, failure)
            return False
        record(name, True, detail)
        return True

    try:
        log_handle = log_path.open("wb")
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=log_handle, env=env)
        print(f"run_ui_gallery_smoke: gallery pid={proc.pid} seed={args.seed} geometry={geom.tk_geometry()} out_dir={out_dir}", flush=True)

        # 1) 等待就绪 ------------------------------------------------------
        def step_ready() -> str:
            deadline = time.monotonic() + args.startup_timeout
            gt = None
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    raise SmokeError(f"gallery exited before ready (code {proc.returncode})")
                try:
                    gt = json.loads(gt_path.read_text(encoding="utf-8"))
                    st = json.loads(state_path.read_text(encoding="utf-8"))
                    if gt and st and gt["window"].get("client_origin_on_screen") and (out_dir / "state_history.jsonl").exists():
                        break
                except Exception:
                    pass
                time.sleep(0.05)
            else:
                raise SmokeError(f"gallery not ready within {args.startup_timeout}s")
            if len(gt["targets"]) < 24 or gt["summary"]["popup_target_count"] != 2:
                raise SmokeError(f"unexpected groundtruth summary: {gt['summary']}")
            origin = gt["window"]["client_origin_on_screen"]
            time.sleep(0.8)  # 等窗口真正绘制/置顶完成
            return f"seed={gt['seed']} window={gt['window']['width']}x{gt['window']['height']} client_origin={origin} targets={len(gt['targets'])}"

        if not run_step("ready_groundtruth_state", step_ready):
            raise SmokeError(failure)

        # 2) 图标点击 ------------------------------------------------------
        def step_icon() -> str:
            click_window_target("icon_red_circle")
            st = wait_state(lambda s: s["click_counts"]["icon_red_circle"] >= 1, label="icon_red_circle click")
            if st["dirty"] is not False:
                raise SmokeError("icon click must not dirty the form")
            return f"click_counts.icon_red_circle={st['click_counts']['icon_red_circle']} dirty={st['dirty']}"

        # 3) 复选框开/关/开（纠错恢复） --------------------------------------
        def step_checkbox() -> str:
            click_window_target("checkbox_auto_backup")
            st = wait_state(lambda s: s["checkboxes"]["auto_backup"] is True, label="checkbox on")
            if st["dirty"] is not True:
                raise SmokeError("checkbox on should set dirty=true")
            click_window_target("checkbox_auto_backup")
            st = wait_state(lambda s: s["checkboxes"]["auto_backup"] is False, label="checkbox off")
            if st["dirty"] is not False:
                raise SmokeError("toggling back to initial should clear dirty before any save")
            click_window_target("checkbox_auto_backup")
            st = wait_state(lambda s: s["checkboxes"]["auto_backup"] is True, label="checkbox on again")
            if st["click_counts"]["checkbox_auto_backup"] != 3:
                raise SmokeError(f"expected 3 checkbox clicks, got {st['click_counts']['checkbox_auto_backup']}")
            return f"auto_backup toggled 3x -> {st['checkboxes']['auto_backup']} dirty={st['dirty']}"

        # 4) 输入框 + 中文输入 ------------------------------------------------
        def step_entry() -> str:
            click_window_target("entry_note")
            time.sleep(0.25)  # 让 Tk 完成聚焦/标题栏激活
            typing = ex.run("type_text", {"text": "落子 smoke"})
            if not typing.get("ok"):
                raise SmokeError(f"type_text failed: {typing.get('error')}")
            st = wait_state(lambda s: s["entry_text"]["note"] == "落子 smoke", timeout=5.0, label="entry note text")
            if st["dirty"] is not True:
                raise SmokeError("typing should set dirty=true")
            return f"entry_text.note={st['entry_text']['note']!r} dirty={st['dirty']}"

        # 5) 文字链接 ------------------------------------------------------
        def step_link() -> str:
            click_window_target("link_help")
            st = wait_state(lambda s: s["click_counts"]["link_help"] >= 1, label="link_help click")
            return f"click_counts.link_help={st['click_counts']['link_help']}"

        # 6) 保存 -> saved.json ---------------------------------------------
        def step_save() -> str:
            click_window_target("btn_save")
            st = wait_state(lambda s: s["click_counts"]["btn_save"] >= 1 and s["dirty"] is False, label="save")
            if not saved_path.exists():
                raise SmokeError("saved.json was not written")
            doc = read_json(saved_path)
            if doc.get("schema") != ug.SCHEMA_SAVED or doc.get("seed") != args.seed:
                raise SmokeError(f"saved.json schema/seed mismatch: {doc.get('schema')}/{doc.get('seed')}")
            if doc["entry_text"]["note"] != "落子 smoke" or doc["checkboxes"]["auto_backup"] is not True:
                raise SmokeError(f"saved.json payload mismatch: {doc}")
            snap = st["saved_snapshot"]
            if snap is None or snap["entry_text"] != doc["entry_text"] or snap["checkboxes"] != doc["checkboxes"] or snap["selected_option"] != doc["selected_option"]:
                raise SmokeError("state.saved_snapshot != saved.json payload")
            return f"saved.json written; snapshot.note={snap['entry_text']['note']!r}; dirty={st['dirty']}"

        # 7) 打开模态弹窗 ---------------------------------------------------
        def step_open_dialog() -> str:
            click_window_target("btn_open_dialog")
            st = wait_state(lambda s: s["dialog_open"] is True and s["click_counts"]["btn_open_dialog"] >= 1, label="dialog open")
            deadline = time.monotonic() + 4.0
            gt = None
            while time.monotonic() < deadline:
                gt = read_json(gt_path)
                if gt["popup"].get("client_origin_on_screen") and all(t.get("screen_bbox") for t in gt["popup"]["targets"]):
                    break
                time.sleep(0.05)
            else:
                raise SmokeError("popup groundtruth screen coords were not populated")
            time.sleep(0.35)  # 等弹窗完成 grab / 置顶
            return f"dialog_open=true popup_origin={gt['popup']['client_origin_on_screen']} popup_targets={[t['id'] for t in gt['popup']['targets']]}"

        # 8) 点击弹窗“应用” -------------------------------------------------
        def step_popup_apply() -> str:
            click_window_target("popup_apply", popup=True)
            st = wait_state(lambda s: s["dialog_open"] is False and s["dialog_result"] == "applied" and s["click_counts"]["popup_apply"] >= 1, label="popup_apply")
            if st["entry_text"]["note"] != "落子 smoke":
                raise SmokeError("popup apply must not change form content")
            time.sleep(0.25)
            return f"dialog_result={st['dialog_result']} popup_apply={st['click_counts']['popup_apply']} form preserved"

        # 9) 下拉选择“每周”（展开画布内浮层 -> 点 option_weekly） ---------------
        def step_dropdown() -> str:
            click_window_target("dropdown_frequency")
            st = wait_state(
                lambda s: s["dropdown_open"] is True and s["click_counts"]["dropdown_frequency"] >= 1,
                timeout=4.0,
                label="dropdown menu open",
            )
            time.sleep(0.25)  # 等浮层绘制完成
            click_window_target("option_weekly", dropdown_menu=True)
            st = wait_state(
                lambda s: s["selected_option"] == "每周" and s["dropdown_open"] is False,
                timeout=4.0,
                label="dropdown option weekly",
            )
            if st["click_counts"]["dropdown_frequency"] != 1 or st["click_counts"]["option_weekly"] != 1:
                raise SmokeError(
                    f"dropdown click counts unexpected: trigger={st['click_counts']['dropdown_frequency']} option={st['click_counts']['option_weekly']}"
                )
            if st["dirty"] is not True:
                raise SmokeError("changing dropdown after save should set dirty=true")
            return (
                f"selected_option={st['selected_option']!r} dropdown_open={st['dropdown_open']} dirty={st['dirty']} "
                f"trigger_clicks={st['click_counts']['dropdown_frequency']} option_clicks={st['click_counts']['option_weekly']}"
            )

        # 10) 重置（保留历史/快照） -------------------------------------------
        def step_reset() -> str:
            click_window_target("btn_reset")
            st = wait_state(lambda s: s["reset_count"] >= 1 and s["click_counts"]["btn_reset"] >= 1, label="reset")
            if st["entry_text"] != {"note": "", "search": ""} or any(st["checkboxes"].values()) or st["selected_option"] is not None:
                raise SmokeError(f"reset did not clear form: {short_state(st)}")
            if st["click_counts"]["icon_red_circle"] != 1 or st["click_counts"]["link_help"] != 1 or st["click_counts"]["btn_save"] != 1 or st["click_counts"]["popup_apply"] != 1:
                raise SmokeError(f"reset must preserve click_counts: {short_state(st)}")
            if st["saved_snapshot"] is None or st["saved_snapshot"]["entry_text"]["note"] != "落子 smoke":
                raise SmokeError("reset must preserve saved_snapshot")
            if st["dirty"] is not True:
                raise SmokeError("after reset with a non-empty saved snapshot, form != snapshot -> dirty=true")
            if not saved_path.exists() or read_json(saved_path)["entry_text"]["note"] != "落子 smoke":
                raise SmokeError("reset must not remove/rewrite saved.json")
            return f"reset_count={st['reset_count']} history={len(st['action_log'])} clicks preserved, saved snapshot kept, dirty={st['dirty']}"

        # 11) 再开弹窗 + Esc 取消 ---------------------------------------------
        def step_dismiss() -> str:
            click_window_target("btn_open_dialog")
            st = wait_state(lambda s: s["dialog_open"] is True and s["click_counts"]["btn_open_dialog"] >= 2, label="dialog reopen")
            time.sleep(0.4)
            res = ex.run("press_key", {"key": "escape"})
            if not res.get("ok"):
                raise SmokeError(f"press escape failed: {res.get('error')}")
            st = wait_state(lambda s: s["dialog_open"] is False and s["dialog_result"] == "cancelled", label="escape dismiss")
            if st["click_counts"]["popup_cancel"] != 0:
                raise SmokeError("Esc dismiss must not count as a popup_cancel click")
            last = st["last_action"] or {}
            if last.get("action") != "dismiss_dialog":
                raise SmokeError(f"unexpected last_action after dismiss: {last}")
            return f"dialog_result={st['dialog_result']} popup_cancel_click_count={st['click_counts']['popup_cancel']} last_action={last.get('action')}"

        for name, fn in (
            ("click_icon_red_circle", step_icon),
            ("checkbox_toggle_recovery", step_checkbox),
            ("type_entry_chinese", step_entry),
            ("click_link_help", step_link),
            ("save_and_saved_json", step_save),
            ("open_modal_dialog", step_open_dialog),
            ("popup_apply", step_popup_apply),
            ("dropdown_select_weekly", step_dropdown),
            ("reset_preserves_history", step_reset),
            ("escape_dismiss_dialog", step_dismiss),
        ):
            if not run_step(name, fn):
                break

        # 汇总 ------------------------------------------------------------
        final_state = read_json(state_path) if state_path.exists() else {}
        print("\n=== smoke summary ===")
        print(f"passed={sum(1 for s in steps if s['ok'])}/{len(steps)}  out_dir={out_dir}")
        print("final state:", short_state(final_state))
        print("task results:", json.dumps(ug.evaluate_tasks(final_state), ensure_ascii=False))
        passed = len(steps) == len(PLAN) and all(s["ok"] for s in steps)
        if not passed:
            print(f"SMOKE: FAILED ({failure or 'see above'})", file=sys.stderr)
            if log_handle is not None:
                try:
                    log_handle.flush()
                    log = log_path.read_text(encoding="utf-8", errors="replace")
                    print("--- gallery stderr ---", file=sys.stderr)
                    print(log[-2000:], file=sys.stderr)
                except Exception:
                    pass
            return 1
        print("SMOKE: OK")
        return 0
    except Exception as exc:  # noqa: BLE001 - 顶层保护，保证清理与可读错误
        print(f"SMOKE: FAILED with unexpected error: {type(exc).__name__}: {exc}", file=sys.stderr)
        if log_handle is not None:
            try:
                log_handle.flush()
                print("--- gallery stderr ---", file=sys.stderr)
                print(log_path.read_text(encoding="utf-8", errors="replace")[-2000:], file=sys.stderr)
            except Exception:
                pass
        return 1
    finally:
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        if log_handle is not None:
            try:
                log_handle.close()
            except Exception:
                pass
        if orig_pos is not None:
            try:
                pyautogui.moveTo(orig_pos.x, orig_pos.y, duration=0.15)
            except Exception:
                pass
        if not args.keep and not out_dir_given:
            try:
                shutil.rmtree(out_dir, ignore_errors=True)
            except Exception:
                pass
        elif not out_dir_given:
            print(f"kept output dir: {out_dir}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())

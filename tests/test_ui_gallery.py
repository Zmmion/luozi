# -*- coding: utf-8 -*-
"""ui_gallery 的 headless 单元测试（unittest；不创建 Tk 窗口、不移动真实鼠标）。

运行（用仓库现有 venv；pytest 未安装，改用标准库 unittest）::

    cd D:\\APP\\deepseek\\许愿池\\luozi
    .\\.venv\\Scripts\\python.exe -m unittest discover -s tests -p "test_ui_gallery.py" -v

覆盖：布局目标数 >= 24、bbox 越界/重叠、center==bbox center、seed 可复现、
几何缩放、groundtruth 屏幕映射、纯状态机全部转换、参考任务可满足性、CLI 纯模式。
"""

from __future__ import annotations

import copy
import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

_BENCH_DIR = Path(__file__).resolve().parents[1] / "benchmarks"
if str(_BENCH_DIR) not in sys.path:
    sys.path.insert(0, str(_BENCH_DIR))

import ui_gallery as ug  # noqa: E402


def _target(layout: dict, tid: str) -> dict:
    for t in layout["targets"] + layout["dropdown_menu"]["targets"] + layout["popup"]["targets"]:
        if t["id"] == tid:
            return t
    raise AssertionError(f"target not found: {tid}")


def _rects_overlap(a, b) -> bool:
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


# ---------------------------------------------------------------------------
# 纯几何解析 / CLI
# ---------------------------------------------------------------------------


class TestGeometryAndCli(unittest.TestCase):
    def test_parse_geometry_default_and_explicit(self):
        g = ug.parse_geometry("1000x620+80+60")
        self.assertEqual((g.width, g.height), (1000, 620))
        self.assertEqual(g.position, "+80+60")
        self.assertEqual(g.tk_geometry(), "1000x620+80+60")

    def test_parse_geometry_centered(self):
        g = ug.parse_geometry("1200x760")
        self.assertEqual((g.width, g.height), (1200, 760))
        self.assertIsNone(g.position)
        self.assertEqual(g.tk_geometry(), "1200x760")

    def test_parse_geometry_rejects_garbage_and_small(self):
        for bad in ("", "1000", "1000x620+abc+1", "1000x620+80", "abcx620", "1000*620"):
            with self.subTest(bad=bad):
                with self.assertRaises(ug.GalleryError):
                    ug.parse_geometry(bad)
        for bad in ("759x620", "1000x479", "100x100"):
            with self.subTest(bad=bad):
                with self.assertRaises(ug.GalleryError):
                    ug.parse_geometry(bad)

    def test_list_groundtruth_cli_is_pure_and_valid(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = ug.main(["--list-groundtruth", "--seed", "2026", "--geometry", "1000x620+80+60"])
        self.assertEqual(rc, 0, err.getvalue())
        gt = json.loads(out.getvalue())
        self.assertEqual(gt["schema"], ug.SCHEMA_GROUNDTRUTH)
        self.assertEqual(gt["seed"], 2026)
        self.assertEqual(gt["summary"]["static_target_count"], 31)
        self.assertEqual(gt["summary"]["dropdown_option_count"], 3)
        self.assertEqual(gt["summary"]["popup_target_count"], 2)
        self.assertEqual(gt["summary"]["total_target_count"], 36)
        self.assertEqual(len(gt["targets"]), 31)
        self.assertEqual(len(gt["dropdown_menu"]["targets"]), 3)
        self.assertGreaterEqual(len(gt["targets"]), 24)
        self.assertIsNone(gt["window"]["client_origin_on_screen"])
        self.assertTrue(all(t["screen_bbox"] is None and t["screen_center"] is None for t in gt["targets"]))
        self.assertTrue(all(t["screen_bbox"] is None and t["screen_center"] is None for t in gt["dropdown_menu"]["targets"]))
        self.assertIsNone(gt["dropdown_menu"]["screen_panel_bbox"])
        expected = json.loads(json.dumps(ug.build_groundtruth(ug.build_layout(2026, 1000, 620))))
        self.assertEqual(gt, expected)
        self.assertEqual([t["id"] for t in gt["tasks"]], [t["id"] for t in ug.TASKS])

    def test_list_groundtruth_respects_seed_and_size(self):
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            rc = ug.main(["--list-groundtruth", "--seed", "7", "--geometry", "1200x760"])
        self.assertEqual(rc, 0)
        gt = json.loads(out.getvalue())
        self.assertEqual(gt["seed"], 7)
        self.assertEqual(gt["window"]["width"], 1200)
        self.assertEqual(gt["window"]["height"], 760)
        self.assertNotEqual([t["bbox"] for t in gt["targets"]], [t["bbox"] for t in ug.build_groundtruth(ug.build_layout(2026, 1000, 620))["targets"]])

    def test_self_test_cli_ok(self):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = ug.main(["--self-test"])
        self.assertEqual(rc, 0, err.getvalue())
        report = json.loads(out.getvalue())
        self.assertTrue(report["ok"])
        self.assertEqual(report["failed"], [])
        self.assertIn("SELF-TEST: OK", err.getvalue())
        self.assertGreaterEqual(report["targets"]["static"], 24)
        self.assertGreaterEqual(len(report["checks"]), 30)
        self.assertTrue(all(c["ok"] for c in report["checks"]))

    def test_cli_error_exit_codes(self):
        with redirect_stderr(io.StringIO()):
            self.assertEqual(ug.main(["--list-groundtruth", "--geometry", "10x10"]), 2)
            self.assertEqual(ug.main(["--list-groundtruth", "--auto-close-after", "-1"]), 2)

    def test_self_test_report_alternate_seed(self):
        rep = ug.run_self_test(seed=7, sizes=((1000, 620), (900, 600)))
        self.assertTrue(rep["ok"], rep["failed"])
        self.assertEqual(rep["seed"], 7)


# ---------------------------------------------------------------------------
# 布局 / groundtruth 不变式
# ---------------------------------------------------------------------------


class TestLayout(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.seed = 2026
        cls.layout = ug.build_layout(cls.seed, 1000, 620)
        cls.gt = ug.build_groundtruth(cls.layout, (100, 50))

    def test_target_count_at_least_24(self):
        self.assertGreaterEqual(len(self.layout["targets"]), 24)
        self.assertEqual(len(self.layout["targets"]), 31)
        self.assertEqual(len(self.layout["dropdown_menu"]["targets"]), 3)
        self.assertEqual(len(self.layout["popup"]["targets"]), 2)

    def test_composition_multi_row_multi_column(self):
        targets = self.layout["targets"]
        kinds = {t["kind"] for t in targets}
        self.assertTrue({"icon", "icon_label", "text_button", "link", "entry", "checkbox", "dropdown"} <= kinds)
        self.assertEqual(sum(1 for t in targets if t["kind"] == "icon"), 6)
        self.assertEqual(sum(1 for t in targets if t["kind"] == "icon_label"), 6)
        self.assertEqual(sum(1 for t in targets if t["kind"] == "text_button"), 9)  # 5 tonal + 4 actions
        self.assertEqual(sum(1 for t in targets if t["kind"] == "link"), 4)
        self.assertEqual(sum(1 for t in targets if t["kind"] == "entry"), 2)
        self.assertEqual(sum(1 for t in targets if t["kind"] == "checkbox"), 3)
        self.assertEqual(sum(1 for t in targets if t["kind"] == "dropdown"), 1)
        menu = self.layout["dropdown_menu"]
        self.assertEqual(len(menu["targets"]), 3)
        self.assertEqual({t["kind"] for t in menu["targets"]}, {"dropdown_option"})
        self.assertEqual({t["value"] for t in menu["targets"]}, {"每天", "每周", "从不"})
        popup_kinds = {t["kind"] for t in self.layout["popup"]["targets"]}
        self.assertEqual(popup_kinds, {"popup_button"})
        # 多行：至少 4 个不同的 y 起点
        self.assertGreaterEqual(len({t["bbox"][1] for t in targets}), 4)

    def test_ids_unique_and_kinds_allowed(self):
        all_t = self.layout["targets"] + self.layout["dropdown_menu"]["targets"] + self.layout["popup"]["targets"]
        ids = [t["id"] for t in all_t]
        self.assertEqual(len(ids), len(set(ids)))
        for t in all_t:
            self.assertIn(t["kind"], ug.ALLOWED_KINDS, t["id"])
            self.assertTrue(t["label"], t["id"])

    def test_all_bboxes_within_window(self):
        for t in self.layout["targets"]:
            x, y, w, h = t["bbox"]
            self.assertGreater(w, 0, t["id"])
            self.assertGreater(h, 0, t["id"])
            self.assertGreaterEqual(x, 0, t["id"])
            self.assertGreaterEqual(y, 0, t["id"])
            self.assertLessEqual(x + w, 1000, t["id"])
            self.assertLessEqual(y + h, 620, t["id"])

    def test_all_bboxes_mutually_non_overlapping(self):
        targets = self.layout["targets"]
        for i in range(len(targets)):
            for j in range(i + 1, len(targets)):
                a, b = targets[i], targets[j]
                self.assertFalse(
                    _rects_overlap(a["bbox"], b["bbox"]),
                    f"overlap: {a['id']} {a['bbox']} <-> {b['id']} {b['bbox']}",
                )

    def test_popup_targets_within_popup_and_non_overlapping(self):
        popup = self.layout["popup"]
        for t in popup["targets"]:
            x, y, w, h = t["bbox"]
            self.assertGreaterEqual(x, 0)
            self.assertGreaterEqual(y, 0)
            self.assertLessEqual(x + w, popup["width"])
            self.assertLessEqual(y + h, popup["height"])
            self.assertEqual(t["visible_when"], {"dialog_open": True})
        apply_t, cancel_t = popup["targets"]
        self.assertEqual((apply_t["role"], cancel_t["role"]), ("apply", "cancel"))
        self.assertEqual(apply_t["expected"]["result"], "applied")
        self.assertEqual(cancel_t["expected"]["result"], "cancelled")
        self.assertFalse(_rects_overlap(apply_t["bbox"], cancel_t["bbox"]))

    def test_center_equals_bbox_center(self):
        for t in self.layout["targets"] + self.layout["dropdown_menu"]["targets"] + self.layout["popup"]["targets"]:
            x, y, w, h = t["bbox"]
            self.assertEqual(len(t["center"]), 2)
            self.assertAlmostEqual(t["center"][0], x + w / 2.0, places=9, msg=t["id"])
            self.assertAlmostEqual(t["center"][1], y + h / 2.0, places=9, msg=t["id"])

    def test_dropdown_menu_layout(self):
        menu = self.layout["dropdown_menu"]
        trigger = _target(self.layout, "dropdown_frequency")
        self.assertEqual(menu["id"], "dropdown_frequency_menu")
        self.assertEqual(menu["owner"], trigger["id"])
        self.assertEqual(menu["visible_when"], {"dropdown_open": True})
        self.assertEqual(trigger["menu_id"], menu["id"])
        px, py, pw, ph = menu["panel_bbox"]
        self.assertTrue(0 <= px and 0 <= py and px + pw <= 1000 and py + ph <= 620)
        rows = menu["targets"]
        for i, t in enumerate(rows):
            x, y, w, h = t["bbox"]
            # 行完全落在浮层面板内、窗口内
            self.assertTrue(px <= x and py <= y and x + w <= px + pw and y + h <= py + ph, t["id"])
            self.assertTrue(0 <= x and 0 <= y and x + w <= 1000 and y + h <= 620, t["id"])
            self.assertEqual(t["kind"], "dropdown_option")
            self.assertEqual(t["owner"], "dropdown_frequency")
            self.assertEqual(t["visible_when"], {"dropdown_open": True})
            self.assertEqual(t["label"], t["value"])
            self.assertEqual(t["visible_text"], t["value"])
            self.assertEqual(t["expected"], {"action": "click", "effect": "select_option", "state_key": "selected_option", "value": t["value"]})
            self.assertEqual(t["count_key"], f"click_counts.{t['id']}")
            self.assertEqual(t["slot"], i)
            self.assertEqual(t["center"], [x + w / 2.0, y + h / 2.0])
        for i in range(len(rows)):
            for j in range(i + 1, len(rows)):
                self.assertFalse(_rects_overlap(rows[i]["bbox"], rows[j]["bbox"]))
        self.assertEqual([t["value"] for t in rows], ["每天", "每周", "从不"])
        self.assertEqual([t["id"] for t in rows], ["option_daily", "option_weekly", "option_never"])
        # 下拉菜单在主窗口静态布局中位于 dropdown 正下方
        self.assertGreaterEqual(min(t["bbox"][1] for t in rows), trigger["bbox"][1] + trigger["bbox"][3])
        # 浮层有意覆盖下方控件（打开确认对话框按钮 + 状态卡区域）；layout_checks 只要求菜单自身不重叠
        overlaps_static = [s["id"] for s in self.layout["targets"] if _rects_overlap(s["bbox"], menu["panel_bbox"])]
        self.assertEqual(overlaps_static, ["btn_open_dialog"])
        self.assertTrue(py < 596 and px + pw > 640, "menu panel should also cover part of the status card area")

    def test_every_clickable_target_has_center_inside_its_bbox(self):
        for t in self.layout["targets"] + self.layout["dropdown_menu"]["targets"] + self.layout["popup"]["targets"]:
            x, y, w, h = t["bbox"]
            cx, cy = t["center"]
            self.assertTrue(x <= cx <= x + w, t["id"])
            self.assertTrue(y <= cy <= y + h, t["id"])

    def test_layout_checks_empty_for_default(self):
        self.assertEqual(ug.layout_checks(self.layout), [])

    def test_layout_checks_empty_across_seeds_and_sizes(self):
        for seed in (0, 1, 7, 42, 2026, 99999):
            for w, h in ((1000, 620), (1200, 760), (800, 500), (900, 600), (1400, 620), (760, 480), (1000, 760)):
                with self.subTest(seed=seed, w=w, h=h):
                    lay = ug.build_layout(seed, w, h)
                    self.assertEqual(ug.layout_checks(lay), [])
                    self.assertEqual(len(lay["targets"]), 31)
                    self.assertEqual(len(lay["popup"]["targets"]), 2)

    def test_layout_checks_catches_corruption(self):
        bad = copy.deepcopy(self.layout)
        bad["targets"][0]["bbox"][0] = -5
        self.assertTrue(any("out of bounds" in p for p in ug.layout_checks(bad)))

        bad = copy.deepcopy(self.layout)
        bad["targets"][1]["bbox"] = list(bad["targets"][0]["bbox"])
        bad["targets"][1]["center"] = list(bad["targets"][0]["center"])
        self.assertTrue(any("overlap" in p for p in ug.layout_checks(bad)))

        bad = copy.deepcopy(self.layout)
        bad["targets"][0]["center"][0] += 1
        self.assertTrue(any("center" in p for p in ug.layout_checks(bad)))

        bad = copy.deepcopy(self.layout)
        bad["targets"] = bad["targets"][:20]
        self.assertTrue(any(">= 24" in p for p in ug.layout_checks(bad)))

        bad = copy.deepcopy(self.layout)
        bad["targets"][0]["id"] = bad["targets"][1]["id"]
        self.assertTrue(any("duplicate" in p for p in ug.layout_checks(bad)))

        bad = copy.deepcopy(self.layout)
        bad["targets"][0]["expected"]["state_key"] = "no.such.key"
        self.assertTrue(any("state_key" in p for p in ug.layout_checks(bad)))

        bad = copy.deepcopy(self.layout)
        bad["dropdown_menu"]["targets"][0]["bbox"][0] = -3
        bad["dropdown_menu"]["targets"][0]["center"][0] = -3 + bad["dropdown_menu"]["targets"][0]["bbox"][2] / 2.0
        self.assertTrue(any("out of bounds" in p for p in ug.layout_checks(bad)))

        bad = copy.deepcopy(self.layout)
        bad["dropdown_menu"]["targets"][1]["bbox"] = list(bad["dropdown_menu"]["targets"][0]["bbox"])
        bad["dropdown_menu"]["targets"][1]["center"] = list(bad["dropdown_menu"]["targets"][0]["center"])
        self.assertTrue(any("dropdown targets overlap" in p for p in ug.layout_checks(bad)))

        bad = copy.deepcopy(self.layout)
        bad["dropdown_menu"]["targets"][0]["value"] = "每年"
        self.assertTrue(any("option values" in p for p in ug.layout_checks(bad)))

        bad = copy.deepcopy(self.layout)
        bad["popup"]["targets"][0]["bbox"][0] = 9999
        self.assertTrue(any("popup_target" in p and "out of bounds" in p for p in ug.layout_checks(bad)))

        bad = copy.deepcopy(self.layout)
        bad_entry = next(t for t in bad["targets"] if t["kind"] == "entry")
        bad_entry["input_bbox"] = [1, 2]  # 畸形 input_bbox 不应让 layout_checks 抛异常
        self.assertTrue(any("input_bbox" in p for p in ug.layout_checks(bad)))

        bad = copy.deepcopy(self.layout)
        bad["targets"] = [t for t in bad["targets"] if t["kind"] != "dropdown"]
        self.assertTrue(any("dropdown_menu" in p for p in ug.layout_checks(bad)))

    def test_seed_reproducible(self):
        a = ug.build_layout(2026, 1000, 620)
        b = ug.build_layout(2026, 1000, 620)
        self.assertEqual(a, b)
        self.assertEqual(a["slot_order"], b["slot_order"])
        self.assertEqual(ug.build_layout(2026, 1200, 760), ug.build_layout(2026, 1200, 760))

    def test_different_seed_changes_layout(self):
        a = ug.build_layout(2026, 1000, 620)
        sig = lambda lay: tuple((t["id"], tuple(t["bbox"])) for t in lay["targets"])
        self.assertNotEqual(sig(a), sig(ug.build_layout(2027, 1000, 620)))
        self.assertNotEqual(a["slot_order"], ug.build_layout(2027, 1000, 620)["slot_order"])
        # 内容（id -> label）不随 seed 改变
        self.assertEqual({t["id"]: t["label"] for t in a["targets"]}, {t["id"]: t["label"] for t in ug.build_layout(99, 1000, 620)["targets"]})

    def test_slot_order_is_a_permutation(self):
        lay = self.layout
        groups = {
            "icons": [t for t in lay["targets"] if t["kind"] == "icon"],
            "apps": [t for t in lay["targets"] if t["kind"] == "icon_label"],
            "text_buttons": [t for t in lay["targets"] if t["kind"] == "text_button" and t["group"] == "text_buttons"],
            "links": [t for t in lay["targets"] if t["kind"] == "link"],
            "entries": [t for t in lay["targets"] if t["kind"] == "entry"],
            "checkboxes": [t for t in lay["targets"] if t["kind"] == "checkbox"],
        }
        for group, members in groups.items():
            order = lay["slot_order"][group]
            self.assertEqual(sorted(order), sorted(t["id"] for t in members), group)
            self.assertEqual(len(set(order)), len(order), group)
            for t in members:
                self.assertEqual(order[t["slot"]], t["id"], f"{group}:{t['id']}")
                self.assertEqual(len({m["bbox"][1] for m in members}), 1, f"{group} should be one row")
                if group not in ("entries",):
                    xs = [m["bbox"][0] for m in members]
                    self.assertEqual(len(xs), len(set(xs)), group)

    def test_scaled_layouts_are_consistent(self):
        base_ids = [t["id"] for t in self.layout["targets"]]
        for w, h in ((1200, 760), (800, 500), (1400, 700), (760, 480)):
            with self.subTest(w=w, h=h):
                lay = ug.build_layout(2026, w, h)
                self.assertEqual(lay["window"]["width"], w)
                self.assertEqual(lay["window"]["height"], h)
                self.assertAlmostEqual(lay["window"]["scale"], min(w / 1000.0, h / 620.0), places=5)
                self.assertEqual([t["id"] for t in lay["targets"]], base_ids)
                self.assertEqual(ug.layout_checks(lay), [])
                # 等比缩放并居中：内容边界不超过窗口；左右/上下留白对称
                xs = [t["bbox"][0] for t in lay["targets"]]
                xe = [t["bbox"][0] + t["bbox"][2] for t in lay["targets"]]
                self.assertGreaterEqual(min(xs), 0)
                self.assertLessEqual(max(xe), w)
                self.assertLessEqual(max(xe), lay["window"]["width"])

    def test_minimum_size_rejected(self):
        with self.assertRaises(ug.GalleryError):
            ug.build_layout(2026, 759, 620)
        with self.assertRaises(ug.GalleryError):
            ug.build_layout(2026, 1000, 479)

    def test_entry_geometry(self):
        entries = [t for t in self.layout["targets"] if t["kind"] == "entry"]
        self.assertEqual(len(entries), 2)
        for t in entries:
            self.assertEqual(t["bbox"], t["input_bbox"])
            self.assertEqual(t["center"], t["input_center"])
            self.assertEqual(t["visible_text"], "")
            self.assertIn(t["caption"], ("备注", "搜索"))
            self.assertIn(t["expected"]["state_key"], ("entry_text.note", "entry_text.search"))
            self.assertNotIn("count_key", t)
            # 点击 bbox 中心必须落在可输入的字段内
            x, y, w, h = t["bbox"]
            ix, iy, iw, ih = t["input_bbox"]
            self.assertTrue(ix <= t["center"][0] <= ix + iw)
            self.assertTrue(iy <= t["center"][1] <= iy + ih)

    def test_expected_effects(self):
        eff = {
            t["id"]: t["expected"]
            for t in self.layout["targets"] + self.layout["dropdown_menu"]["targets"] + self.layout["popup"]["targets"]
        }
        self.assertEqual(eff["icon_red_circle"]["state_key"], "click_counts.icon_red_circle")
        self.assertEqual(eff["checkbox_notify"], {"action": "click", "effect": "toggle", "state_key": "checkboxes.notify", "initial": False})
        self.assertEqual(eff["entry_note"]["action"], "type")
        self.assertEqual(eff["entry_note"]["state_key"], "entry_text.note")
        self.assertEqual(
            eff["dropdown_frequency"],
            {"action": "click", "effect": "toggle_menu", "state_key": "dropdown_open", "initial": False, "options": ["每天", "每周", "从不"]},
        )
        self.assertEqual(eff["dropdown_frequency"]["options"], ["每天", "每周", "从不"])
        self.assertEqual(eff["option_weekly"], {"action": "click", "effect": "select_option", "state_key": "selected_option", "value": "每周"})
        self.assertEqual(eff["btn_save"]["effect"], "save_snapshot")
        self.assertEqual(eff["btn_save"]["file"], "saved.json")
        self.assertEqual(eff["btn_reset"]["effect"], "reset_form")
        self.assertEqual(eff["btn_open_dialog"]["effect"], "open_dialog")
        self.assertEqual(eff["popup_apply"]["result"], "applied")
        self.assertEqual(eff["popup_cancel"]["result"], "cancelled")

    def test_groundtruth_without_origin(self):
        gt = ug.build_groundtruth(self.layout)
        self.assertEqual(gt["schema"], ug.SCHEMA_GROUNDTRUTH)
        self.assertEqual(gt["coordinate_space"], "window_client_px")
        self.assertIsNone(gt["window"]["client_origin_on_screen"])
        for t in gt["targets"]:
            self.assertIsNone(t["screen_bbox"])
            self.assertIsNone(t["screen_center"])
        for t in gt["popup"]["targets"]:
            self.assertIsNone(t["screen_bbox"])
            self.assertIsNone(t["screen_center"])
        for t in gt["dropdown_menu"]["targets"]:
            self.assertIsNone(t["screen_bbox"])
            self.assertIsNone(t["screen_center"])
        self.assertIsNone(gt["dropdown_menu"]["screen_panel_bbox"])
        self.assertIsNone(gt["popup"]["client_origin_on_screen"])
        self.assertEqual(gt["summary"]["static_target_count"], 31)
        self.assertEqual(gt["summary"]["dropdown_option_count"], 3)
        self.assertEqual(gt["summary"]["popup_target_count"], 2)
        self.assertEqual(gt["summary"]["total_target_count"], 36)
        self.assertEqual(len(gt["tasks"]), 6)
        self.assertEqual(gt["window"]["width"], 1000)

    def test_groundtruth_with_origin(self):
        gt = self.gt
        ox, oy = 100, 50
        self.assertEqual(gt["window"]["client_origin_on_screen"], [ox, oy])
        for t in gt["targets"]:
            x, y, w, h = t["bbox"]
            self.assertEqual(t["screen_bbox"], [ox + x, oy + y, w, h], t["id"])
            self.assertEqual(t["screen_center"], [ox + t["center"][0], oy + t["center"][1]], t["id"])
            # 屏幕中心 = 屏幕 bbox 中心
            sx, sy, sw, sh = t["screen_bbox"]
            self.assertAlmostEqual(t["screen_center"][0], sx + sw / 2.0, places=9)
            self.assertAlmostEqual(t["screen_center"][1], sy + sh / 2.0, places=9)
        # popup 的 screen 字段在打开前仍为 null
        for t in gt["popup"]["targets"]:
            self.assertIsNone(t["screen_bbox"])
            self.assertIsNone(t["screen_center"])
        # 下拉菜单选项：同为主窗口客户区坐标 + 原点
        for t in gt["dropdown_menu"]["targets"]:
            x, y, w, h = t["bbox"]
            self.assertEqual(t["screen_bbox"], [ox + x, oy + y, w, h], t["id"])
            self.assertEqual(t["screen_center"], [ox + t["center"][0], oy + t["center"][1]], t["id"])
        px, py, pw, ph = gt["dropdown_menu"]["panel_bbox"]
        self.assertEqual(gt["dropdown_menu"]["screen_panel_bbox"], [ox + px, oy + py, pw, ph])
        # JSON 可序列化并可往返
        self.assertEqual(json.loads(json.dumps(gt, ensure_ascii=False)), gt)

    def test_attach_popup_origin_is_pure_and_maps_all_popup_targets(self):
        before = copy.deepcopy(self.gt)
        attached = ug.attach_popup_origin(self.gt, (700, 420))
        self.assertEqual(self.gt, before, "attach_popup_origin must not mutate input")
        self.assertEqual(attached["popup"]["client_origin_on_screen"], [700, 420])
        for t in attached["popup"]["targets"]:
            x, y, w, h = t["bbox"]
            self.assertEqual(t["screen_bbox"], [700 + x, 420 + y, w, h], t["id"])
            self.assertEqual(t["screen_center"], [700 + t["center"][0], 420 + t["center"][1]], t["id"])
            sx, sy, sw, sh = t["screen_bbox"]
            self.assertTrue(0 <= sx < 2560 and 0 <= sy < 1600)
            self.assertAlmostEqual(t["screen_center"][0], sx + sw / 2.0, places=9)

    def test_groundtruth_expected_state_keys_exist(self):
        state0 = ug.initial_state(2026)
        for t in self.gt["targets"] + self.gt["dropdown_menu"]["targets"] + self.gt["popup"]["targets"]:
            self.assertIsNot(ug.get_state_path(state0, t["expected"]["state_key"]), ug._MISSING, t["id"])
            if t["kind"] != "entry":
                self.assertIsNot(ug.get_state_path(state0, t["count_key"]), ug._MISSING, t["id"])

    def test_viewport_reproducible_gt_equality(self):
        a = ug.build_groundtruth(ug.build_layout(31, 900, 600), (10, 20))
        b = ug.build_groundtruth(ug.build_layout(31, 900, 600), (10, 20))
        self.assertEqual(a, b)


# ---------------------------------------------------------------------------
# 纯状态机
# ---------------------------------------------------------------------------


class TestStateMachine(unittest.TestCase):
    seed = 2026

    def setUp(self):
        self.lay = ug.build_layout(self.seed, 1000, 620)

    def fresh(self):
        return ug.GalleryModel(self.seed)

    # -- 初始状态 ----------------------------------------------------------

    def test_initial_state(self):
        st = ug.GalleryModel(self.seed).state
        self.assertEqual(st["schema"], ug.SCHEMA_STATE)
        self.assertEqual(st["seed"], self.seed)
        self.assertEqual(set(st["click_counts"]), set(ug.CLICKABLE_TARGET_IDS))
        self.assertTrue(all(v == 0 for v in st["click_counts"].values()))
        self.assertFalse(st["dialog_open"])
        self.assertFalse(st["dropdown_open"])
        self.assertIsNone(st["dialog_result"])
        self.assertIsNone(st["selected_option"])
        self.assertIsNone(st["saved_snapshot"])
        self.assertFalse(st["dirty"])
        self.assertEqual(st["reset_count"], 0)
        self.assertEqual(st["entry_text"], {"note": "", "search": ""})
        self.assertEqual(st["checkboxes"], {"notify": False, "auto_backup": False, "show_hints": False})
        self.assertIsNone(st["last_action"])
        self.assertEqual(st["action_log"], [])
        self.assertEqual(json.loads(json.dumps(st)), st)
        for tid in ug.ENTRY_TARGET_IDS:
            self.assertNotIn(tid, st["click_counts"])
        for tid in ug.DROPDOWN_OPTION_IDS:
            self.assertIn(tid, st["click_counts"], "dropdown options are counted separately")
        self.assertEqual(len(st["click_counts"]), 34)

    def test_snapshot_is_copy(self):
        m = self.fresh()
        s = m.state
        s["click_counts"]["icon_red_circle"] = 999
        s["entry_text"]["note"] = "hacked"
        self.assertEqual(m.state["click_counts"]["icon_red_circle"], 0)
        self.assertEqual(m.state["entry_text"]["note"], "")

    # -- 单目标点击 --------------------------------------------------------

    def test_simple_clicks_increment_counts(self):
        simple = [
            t["id"]
            for t in self.lay["targets"]
            if t["kind"] in ("icon", "icon_label", "link")
            or (t["kind"] == "text_button" and t["role"] in ("copy", "new", "refresh", "export", "share", "confirm"))
        ]
        self.assertEqual(len(simple), 6 + 6 + 4 + 5 + 1)
        m = self.fresh()
        for tid in simple:
            before = m.state["click_counts"][tid]
            m.activate(tid)
            st = m.state
            self.assertEqual(st["click_counts"][tid], before + 1, tid)
            self.assertFalse(st["dirty"], f"pure click {tid} must not dirty the form")
            self.assertEqual(st["last_action"]["target_id"], tid)
            self.assertEqual(st["last_action"]["action"], "click")
        self.assertEqual(len(m.state["action_log"]), len(simple))
        self.assertEqual([r["seq"] for r in m.state["action_log"]], list(range(1, len(simple) + 1)))
        # 所有其他计数都还是 0
        for tid, n in m.state["click_counts"].items():
            self.assertEqual(n, 1 if tid in simple else 0, tid)

    def test_click_same_icon_twice(self):
        m = self.fresh()
        m.activate("icon_red_circle")
        m.activate("icon_red_circle")
        self.assertEqual(m.state["click_counts"]["icon_red_circle"], 2)
        self.assertEqual(len(m.state["action_log"]), 2)

    def test_unknown_target_rejected(self):
        m = self.fresh()
        with self.assertRaises(ug.InvalidActionError):
            m.activate("no_such_target")
        with self.assertRaises(ug.InvalidActionError):
            m.set_entry("no_such_target", "x")
        self.assertEqual(m.state["action_log"], [])

    # -- 复选框 ------------------------------------------------------------

    def test_checkbox_toggle_and_dirty(self):
        m = self.fresh()
        m.activate("checkbox_notify")
        st = m.state
        self.assertIs(st["checkboxes"]["notify"], True)
        self.assertIs(st["dirty"], True, "toggling away from empty form marks dirty")
        self.assertEqual(st["click_counts"]["checkbox_notify"], 1)
        self.assertIn("checked", st["last_action"])
        self.assertIs(st["last_action"]["checked"], True)
        m.activate("checkbox_notify")
        st = m.state
        self.assertIs(st["checkboxes"]["notify"], False)
        self.assertIs(st["dirty"], False, "toggling back to initial form clears dirty when nothing saved")
        self.assertEqual(st["click_counts"]["checkbox_notify"], 2)
        self.assertIs(st["last_action"]["checked"], False)

    def test_all_checkboxes_independent(self):
        m = self.fresh()
        m.activate("checkbox_notify")
        m.activate("checkbox_auto_backup")
        m.activate("checkbox_show_hints")
        self.assertEqual(m.state["checkboxes"], {"notify": True, "auto_backup": True, "show_hints": True})
        m.activate("checkbox_auto_backup")
        self.assertEqual(m.state["checkboxes"], {"notify": True, "auto_backup": False, "show_hints": True})

    # -- 输入框 ------------------------------------------------------------

    def test_entry_set_and_dirty(self):
        m = self.fresh()
        m.set_entry("entry_note", "你好 world")
        st = m.state
        self.assertEqual(st["entry_text"]["note"], "你好 world")
        self.assertEqual(st["entry_text"]["search"], "")
        self.assertIs(st["dirty"], True)
        self.assertEqual(st["action_log"], [], "typing is observed via entry_text, not action_log")
        self.assertIsNone(st["last_action"])
        # 设置相同文本是 no-op
        before = copy.deepcopy(st)
        m.set_entry("entry_note", "你好 world")
        self.assertEqual(m.state, before)
        # 清空回到初始 -> 不 dirty
        m.set_entry("entry_note", "")
        self.assertIs(m.state["dirty"], False)

    def test_entry_single_line_normalization(self):
        m = self.fresh()
        m.set_entry("entry_search", "a\nb\r\nc")
        self.assertEqual(m.state["entry_text"]["search"], "a b  c")
        self.assertEqual(m.state["dirty"], True)

    def test_entry_argument_validation(self):
        m = self.fresh()
        with self.assertRaises(ug.InvalidActionError):
            m.set_entry("icon_red_circle", "x")
        with self.assertRaises(ug.InvalidActionError):
            m.set_entry("entry_note", 123)  # type: ignore[arg-type]
        with self.assertRaises(ug.InvalidActionError):
            m.activate("entry_note")
        with self.assertRaises(ug.InvalidActionError):
            m.activate("entry_note", option="x")
        self.assertEqual(m.state["entry_text"], {"note": "", "search": ""})

    def test_entries_independent(self):
        m = self.fresh()
        m.set_entry("entry_note", "N")
        m.set_entry("entry_search", "S")
        self.assertEqual(m.state["entry_text"], {"note": "N", "search": "S"})
        self.assertEqual(len(m.state["action_log"]), 0)

    # -- 下拉选择 ----------------------------------------------------------

    def test_dropdown_trigger_toggles_menu(self):
        m = self.fresh()
        m.activate("dropdown_frequency")
        st = m.state
        self.assertIs(st["dropdown_open"], True)
        self.assertIsNone(st["selected_option"])
        self.assertEqual(st["click_counts"]["dropdown_frequency"], 1)
        self.assertIs(st["dirty"], False, "opening a menu does not change form data")
        self.assertEqual(st["last_action"]["action"], "click")
        self.assertEqual(st["last_action"]["target_id"], "dropdown_frequency")
        self.assertIs(st["last_action"]["menu_open"], True)
        m.activate("dropdown_frequency")  # 再点一次触发按钮 -> 收起
        st = m.state
        self.assertIs(st["dropdown_open"], False)
        self.assertIsNone(st["selected_option"])
        self.assertEqual(st["click_counts"]["dropdown_frequency"], 2)
        self.assertIs(st["last_action"]["menu_open"], False)
        self.assertIs(st["dirty"], False)

    def test_dropdown_options_require_open_menu(self):
        m = self.fresh()
        for oid in ug.DROPDOWN_OPTION_IDS:
            with self.assertRaises(ug.InvalidActionError):
                m.activate(oid)
        self.assertIsNone(m.state["selected_option"])
        self.assertEqual([m.state["click_counts"][oid] for oid in ug.DROPDOWN_OPTION_IDS], [0, 0, 0])
        self.assertEqual(m.state["click_counts"]["dropdown_frequency"], 0)
        with self.assertRaises(ug.InvalidActionError):
            m.activate("option_weekly", option="每周")  # 选项不接受 option 参数
        self.assertEqual(m.state["action_log"], [])

    def test_dropdown_select_updates_state(self):
        m = self.fresh()
        m.activate("dropdown_frequency")
        m.activate("option_weekly")
        st = m.state
        self.assertEqual(st["selected_option"], "每周")
        self.assertIs(st["dropdown_open"], False, "choosing an option closes the menu")
        self.assertEqual(st["click_counts"]["dropdown_frequency"], 1)
        self.assertEqual(st["click_counts"]["option_weekly"], 1)
        self.assertIs(st["dirty"], True)
        self.assertEqual(st["last_action"]["action"], "select_option")
        self.assertEqual(st["last_action"]["target_id"], "option_weekly")
        self.assertEqual(st["last_action"]["kind"], "dropdown_option")
        self.assertEqual(st["last_action"]["option"], "每周")
        self.assertEqual(st["last_action"]["label"], "每周")

        # 再选一次：触发 + 选项各计一次
        m.activate("dropdown_frequency")
        m.activate("option_weekly")
        self.assertEqual(m.state["click_counts"]["dropdown_frequency"], 2)
        self.assertEqual(m.state["click_counts"]["option_weekly"], 2)
        self.assertEqual(len(m.state["action_log"]), 4)
        # 换选另一个选项
        m.select_option("每天")  # 便捷方法 = 展开 + 点选项
        self.assertEqual(m.state["selected_option"], "每天")
        self.assertIs(m.state["dropdown_open"], False)
        self.assertEqual(m.state["click_counts"]["dropdown_frequency"], 3)
        self.assertEqual(m.state["click_counts"]["option_daily"], 1)
        # 选中项保留：可通过重置清空
        m.activate("btn_reset")
        self.assertIsNone(m.state["selected_option"])
        self.assertIs(m.state["dirty"], False)
        self.assertEqual(m.state["click_counts"]["dropdown_frequency"], 3)

    def test_dropdown_blocks_other_targets_while_open(self):
        m = self.fresh()
        m.activate("dropdown_frequency")
        for fn in (
            lambda: m.activate("icon_red_circle"),
            lambda: m.activate("checkbox_notify"),
            lambda: m.activate("btn_save"),
            lambda: m.activate("btn_reset"),
            lambda: m.activate("btn_open_dialog"),
            lambda: m.activate("popup_apply"),
            lambda: m.set_entry("entry_note", "x"),
        ):
            with self.assertRaises(ug.InvalidActionError):
                fn()
        st = m.state
        self.assertIs(st["dropdown_open"], True)
        self.assertIs(st["dialog_open"], False)
        self.assertEqual(st["entry_text"], {"note": "", "search": ""})
        self.assertEqual(len(st["action_log"]), 1, "blocked attempts must not be logged")
        # 选一个选项后其他目标恢复可点
        m.activate("option_daily")
        m.activate("icon_red_circle")
        self.assertEqual(m.state["click_counts"]["icon_red_circle"], 1)

    def test_close_dropdown_is_not_a_click(self):
        m = self.fresh()
        m.activate("dropdown_frequency")
        before = copy.deepcopy(m.state["click_counts"])
        m.close_dropdown()
        st = m.state
        self.assertIs(st["dropdown_open"], False)
        self.assertIsNone(st["selected_option"])
        self.assertEqual(st["click_counts"], before)
        self.assertEqual(st["last_action"]["action"], "close_dropdown")
        self.assertIsNone(st["last_action"]["target_id"])
        self.assertEqual(st["last_action"]["kind"], "dropdown")
        self.assertEqual(len(st["action_log"]), 2)
        with self.assertRaises(ug.InvalidActionError):
            m.close_dropdown()

    def test_dropdown_invalid_option_helper(self):
        m = self.fresh()
        with self.assertRaises(ug.InvalidActionError):
            m.select_option("每年")
        self.assertIsNone(m.state["selected_option"])
        self.assertEqual(m.state["click_counts"]["dropdown_frequency"], 0)
        self.assertEqual(m.state["action_log"], [])

    # -- 保存 --------------------------------------------------------------

    def test_save_snapshot(self):
        m = self.fresh()
        m.set_entry("entry_note", "落子")
        m.activate("checkbox_auto_backup")
        m.select_option("每周")
        self.assertIs(m.state["dirty"], True)
        self.assertIsNone(m.state["saved_snapshot"])
        m.activate("btn_save")
        st = m.state
        self.assertEqual(st["click_counts"]["btn_save"], 1)
        self.assertIs(st["dirty"], False)
        self.assertEqual(
            st["saved_snapshot"],
            {"entry_text": {"note": "落子", "search": ""}, "checkboxes": {"notify": False, "auto_backup": True, "show_hints": False}, "selected_option": "每周"},
        )
        self.assertEqual(st["last_action"]["role"], "save")
        self.assertEqual(st["last_action"]["target_id"], "btn_save")

    def test_save_snapshot_is_independent_copy(self):
        m = self.fresh()
        m.set_entry("entry_note", "A")
        m.activate("btn_save")
        snap_before = copy.deepcopy(m.state["saved_snapshot"])
        m.set_entry("entry_note", "B")
        st = m.state
        self.assertEqual(st["entry_text"]["note"], "B")
        self.assertEqual(st["saved_snapshot"], snap_before)
        self.assertIs(st["dirty"], True)
        m.activate("btn_save")
        self.assertEqual(m.state["saved_snapshot"]["entry_text"]["note"], "B")
        self.assertIs(m.state["dirty"], False)
        self.assertEqual(m.state["click_counts"]["btn_save"], 2)

    def test_saved_document(self):
        m = self.fresh()
        with self.assertRaises(ug.GalleryError):
            ug.saved_document(m.state, self.seed)
        m.set_entry("entry_search", "视觉基准")
        m.activate("checkbox_notify")
        m.activate("btn_save")
        doc = ug.saved_document(m.state, self.seed)
        self.assertEqual(doc["schema"], ug.SCHEMA_SAVED)
        self.assertEqual(doc["seed"], self.seed)
        self.assertEqual(doc["entry_text"], {"note": "", "search": "视觉基准"})
        self.assertEqual(doc["checkboxes"], {"notify": True, "auto_backup": False, "show_hints": False})
        self.assertIsNone(doc["selected_option"])
        self.assertEqual(json.loads(json.dumps(doc)), doc)
        # doc 是副本
        doc["entry_text"]["search"] = "mutated"
        self.assertEqual(m.state["saved_snapshot"]["entry_text"]["search"], "视觉基准")

    # -- 重置（纠错恢复） ---------------------------------------------------

    def test_reset_preserves_history_and_saved_snapshot(self):
        m = self.fresh()
        m.set_entry("entry_note", "abc")
        m.activate("checkbox_auto_backup")
        m.select_option("每周")
        m.activate("btn_save")
        m.set_entry("entry_note", "abcd")
        m.activate("icon_red_circle")
        saved_before = copy.deepcopy(m.state["saved_snapshot"])
        log_before = copy.deepcopy(m.state["action_log"])
        log_len_before = len(log_before)
        counts_before = copy.deepcopy(m.state["click_counts"])
        m.activate("btn_reset")
        st = m.state
        self.assertEqual(st["entry_text"], {"note": "", "search": ""})
        self.assertEqual(st["checkboxes"], {"notify": False, "auto_backup": False, "show_hints": False})
        self.assertIsNone(st["selected_option"])
        self.assertIs(st["dropdown_open"], False)
        self.assertIs(st["dialog_open"], False)
        self.assertIsNone(st["dialog_result"])
        self.assertEqual(st["reset_count"], 1)
        self.assertEqual(st["saved_snapshot"], saved_before, "reset must not clear saved snapshot")
        self.assertIs(st["dirty"], True, "after reset the form differs from the saved snapshot")
        # 点击计数/日志保留，仅累计
        self.assertEqual(st["action_log"][:log_len_before], log_before)
        self.assertEqual(len(st["action_log"]), log_len_before + 1)
        self.assertEqual(st["last_action"]["target_id"], "btn_reset")
        self.assertEqual(st["click_counts"]["icon_red_circle"], counts_before["icon_red_circle"])
        self.assertEqual(st["click_counts"]["btn_save"], counts_before["btn_save"])
        self.assertEqual(st["click_counts"]["btn_reset"], 1)

    def test_reset_without_save_is_clean(self):
        m = self.fresh()
        m.set_entry("entry_search", "旧内容")
        m.activate("checkbox_notify")
        m.select_option("从不")
        self.assertIs(m.state["dirty"], True)
        m.activate("btn_reset")
        st = m.state
        self.assertIs(st["dirty"], False)
        self.assertIs(st["dropdown_open"], False)
        self.assertIsNone(st["saved_snapshot"])
        self.assertEqual(st["reset_count"], 1)
        self.assertEqual(st["click_counts"]["btn_reset"], 1)
        self.assertEqual(st["click_counts"]["checkbox_notify"], 1)
        m.activate("btn_reset")
        self.assertEqual(m.state["reset_count"], 2)
        self.assertEqual(m.state["click_counts"]["btn_reset"], 2)

    def test_reset_after_saving_empty_form_is_not_dirty(self):
        m = self.fresh()
        m.activate("btn_save")
        self.assertIs(m.state["dirty"], False)
        m.set_entry("entry_note", "x")
        m.activate("btn_reset")
        self.assertEqual(m.state["saved_snapshot"], {"entry_text": {"note": "", "search": ""}, "checkboxes": {"notify": False, "auto_backup": False, "show_hints": False}, "selected_option": None})
        self.assertIs(m.state["dirty"], False)

    # -- 弹窗 --------------------------------------------------------------

    def test_dialog_open_blocks_main_targets_and_entries(self):
        m = self.fresh()
        m.activate("btn_open_dialog")
        st = m.state
        self.assertIs(st["dialog_open"], True)
        self.assertIs(st["dropdown_open"], False)
        self.assertEqual(st["click_counts"]["btn_open_dialog"], 1)
        for fn in (
            lambda: m.activate("icon_red_circle"),
            lambda: m.activate("link_help"),
            lambda: m.activate("btn_save"),
            lambda: m.activate("btn_reset"),
            lambda: m.activate("btn_confirm"),
            lambda: m.activate("checkbox_notify"),
            lambda: m.select_option("每天"),
            lambda: m.activate("option_weekly"),
            lambda: m.activate("dropdown_frequency"),
            lambda: m.set_entry("entry_note", "x"),
            lambda: m.close_dropdown(),
        ):
            with self.assertRaises(ug.InvalidActionError):
                fn()
        self.assertEqual(m.state["action_log"][-1]["target_id"], "btn_open_dialog")
        self.assertEqual(len(m.state["action_log"]), 1)

    def test_dialog_cannot_open_while_dropdown_open(self):
        m = self.fresh()
        m.activate("dropdown_frequency")
        with self.assertRaises(ug.InvalidActionError):
            m.activate("btn_open_dialog")
        self.assertIs(m.state["dialog_open"], False)
        self.assertIs(m.state["dropdown_open"], True)
        m.close_dropdown()
        m.activate("btn_open_dialog")
        self.assertIs(m.state["dialog_open"], True)

    def test_popup_targets_require_open_dialog(self):
        m = self.fresh()
        for tid in ("popup_apply", "popup_cancel"):
            with self.assertRaises(ug.InvalidActionError):
                m.activate(tid)
        self.assertEqual(m.state["click_counts"]["popup_apply"], 0)
        self.assertEqual(m.state["click_counts"]["popup_cancel"], 0)
        self.assertIsNone(m.state["dialog_result"])
        with self.assertRaises(ug.InvalidActionError):
            m.dismiss_dialog()

    def test_dialog_apply_flow(self):
        m = self.fresh()
        m.set_entry("entry_note", "保留")
        m.activate("btn_open_dialog")
        m.activate("popup_apply")
        st = m.state
        self.assertIs(st["dialog_open"], False)
        self.assertEqual(st["dialog_result"], "applied")
        self.assertEqual(st["click_counts"]["popup_apply"], 1)
        self.assertEqual(st["click_counts"]["popup_cancel"], 0)
        self.assertEqual(st["entry_text"]["note"], "保留", "dialog apply must not change the form")
        self.assertEqual(st["last_action"]["target_id"], "popup_apply")
        self.assertIs(st["dirty"], True)
        # 再次应用必须重新打开弹窗
        with self.assertRaises(ug.InvalidActionError):
            m.activate("popup_apply")
        m.activate("btn_open_dialog")
        self.assertIs(m.state["dialog_open"], True)
        m.activate("popup_cancel")
        st = m.state
        self.assertEqual(st["dialog_result"], "cancelled")
        self.assertIs(st["dialog_open"], False)
        self.assertEqual(st["click_counts"]["popup_apply"], 1)
        self.assertEqual(st["click_counts"]["popup_cancel"], 1)
        self.assertEqual(st["click_counts"]["btn_open_dialog"], 2)

    def test_dialog_dismiss_is_not_a_click(self):
        m = self.fresh()
        m.activate("btn_open_dialog")
        m.dismiss_dialog()
        st = m.state
        self.assertIs(st["dialog_open"], False)
        self.assertEqual(st["dialog_result"], "cancelled")
        self.assertEqual(st["click_counts"]["popup_cancel"], 0)
        self.assertEqual(st["click_counts"]["popup_apply"], 0)
        self.assertEqual(st["last_action"]["action"], "dismiss_dialog")
        self.assertIsNone(st["last_action"]["target_id"])
        self.assertEqual(len(st["action_log"]), 2)
        # dismiss 不算点击，但也无法替代 “点击取消” 的 click_counts（评测以 state 双字段为准）
        self.assertEqual(m.state["click_counts"]["btn_open_dialog"], 1)

    def test_reset_is_blocked_while_dialog_open_but_reset_clears_dialog_result(self):
        m = self.fresh()
        m.activate("btn_open_dialog")
        with self.assertRaises(ug.InvalidActionError):
            m.activate("btn_reset")
        m.activate("popup_cancel")
        self.assertEqual(m.state["dialog_result"], "cancelled")
        m.activate("btn_reset")
        self.assertIsNone(m.state["dialog_result"])
        self.assertIs(m.state["dialog_open"], False)

    def test_reset_after_dialog_apply_without_save(self):
        m = self.fresh()
        m.activate("btn_open_dialog")
        m.activate("popup_apply")
        m.activate("btn_reset")
        st = m.state
        self.assertEqual(st["dialog_result"], None)
        self.assertEqual(st["click_counts"]["popup_apply"], 1)
        self.assertEqual(st["reset_count"], 1)
        self.assertIs(st["dirty"], False)

    def test_reset_requires_closing_dropdown_first(self):
        m = self.fresh()
        m.activate("dropdown_frequency")
        with self.assertRaises(ug.InvalidActionError):
            m.activate("btn_reset")
        self.assertIs(m.state["dropdown_open"], True)
        self.assertEqual(m.state["reset_count"], 0)
        m.close_dropdown()
        m.activate("btn_reset")
        st = m.state
        self.assertIs(st["dropdown_open"], False)
        self.assertEqual(st["reset_count"], 1)
        self.assertIsNone(st["selected_option"])
        self.assertIs(st["dirty"], False)
        # 触发按钮的点击计数保留
        self.assertEqual(st["click_counts"]["dropdown_frequency"], 1)
        self.assertEqual(st["last_action"]["target_id"], "btn_reset")

    # -- 任务评测 ----------------------------------------------------------

    def test_all_tasks_false_initially(self):
        st = self.fresh().state
        results = ug.evaluate_tasks(st)
        self.assertEqual(set(results), {t["id"] for t in ug.TASKS})
        self.assertTrue(all(v is False for v in results.values()), results)

    def test_every_task_is_satisfied_by_its_reference_actions(self):
        for task in ug.TASKS:
            with self.subTest(task=task["id"]):
                m = self.fresh()
                ug.replay_reference_actions(m, task["reference_actions"])
                st = m.state
                self.assertTrue(ug.evaluate_task(st, task), f"{task['id']} checks failed on {json.dumps({c['path']: ug.get_state_path(st, c['path']) for c in task['checks']}, ensure_ascii=False, default=str)}")
                self.assertTrue(ug.evaluate_task(st, task["id"]))
                self.assertTrue(ug.evaluate_tasks(st)[task["id"]])
                self.assertEqual(st["action_log"][-1]["seq"], len(st["action_log"]))

    def test_tasks_are_not_trivially_satisfied_by_wrong_actions(self):
        m = self.fresh()
        m.activate("icon_red_circle")
        res = ug.evaluate_tasks(m.state)
        self.assertTrue(res["single_icon"])
        for tid in ("single_link", "dialog_apply", "form_save", "cancel_recovery", "edit_reset_recover"):
            self.assertFalse(res[tid], tid)

        # 只点保存但表单为空，不满足 form_save
        m = self.fresh()
        m.activate("btn_save")
        self.assertFalse(ug.evaluate_task(m.state, "form_save"))
        # 弹窗只打开未选，不满足 dialog_apply
        m = self.fresh()
        m.activate("btn_open_dialog")
        self.assertFalse(ug.evaluate_task(m.state, "dialog_apply"))
        # 取消后不重置，不满足 cancel_recovery（reset_count 必须 >= 1）
        m = self.fresh()
        m.activate("btn_open_dialog")
        m.activate("popup_cancel")
        self.assertFalse(ug.evaluate_task(m.state, "cancel_recovery"))
        m.activate("btn_reset")
        self.assertTrue(ug.evaluate_task(m.state, "cancel_recovery"))
        # edit_reset_recover：不重置 / 不输入都失败
        m = self.fresh()
        m.set_entry("entry_search", "视觉基准")
        m.activate("btn_confirm")
        self.assertFalse(ug.evaluate_task(m.state, "edit_reset_recover"))
        m = self.fresh()
        m.activate("btn_reset")
        m.set_entry("entry_search", "视觉基准")
        m.activate("btn_confirm")
        self.assertTrue(ug.evaluate_task(m.state, "edit_reset_recover"))

    def test_form_save_requires_snapshot_not_only_form(self):
        m = self.fresh()
        m.set_entry("entry_note", "落子")
        m.activate("checkbox_auto_backup")
        m.select_option("每周")
        self.assertFalse(ug.evaluate_task(m.state, "form_save"), "not saved yet")
        m.activate("btn_save")
        self.assertTrue(ug.evaluate_task(m.state, "form_save"))
        # 保存后继续修改 -> dirty True -> form_save 失败（要求最终状态已保存无改动）
        m.set_entry("entry_search", "额外")
        self.assertFalse(ug.evaluate_task(m.state, "form_save"))

    def test_task_evaluator_operators(self):
        st = self.fresh().state
        self.assertTrue(ug.evaluate_task(st, {"checks": [{"path": "dirty", "op": "==", "value": False}]}))
        self.assertTrue(ug.evaluate_task(st, {"checks": [{"path": "reset_count", "op": ">=", "value": 0}]}))
        self.assertTrue(ug.evaluate_task(st, {"checks": [{"path": "selected_option", "op": "==", "value": None}]}))
        self.assertTrue(ug.evaluate_task(st, {"checks": [{"path": "dialog_result", "op": "!=", "value": "applied"}]}))
        self.assertTrue(ug.evaluate_task(st, {"checks": [{"path": "seed", "op": "in", "value": [2026, 7]}]}))
        self.assertTrue(ug.evaluate_task(st, {"checks": [{"path": "seed", "op": "not_in", "value": [1, 2]}]}))
        self.assertFalse(ug.evaluate_task(st, {"checks": [{"path": "dirty", "op": "==", "value": True}]}))
        self.assertFalse(ug.evaluate_task(st, {"checks": [{"path": "missing.path", "op": "==", "value": None}]}))
        self.assertFalse(ug.evaluate_task(st, {"checks": [{"path": "dirty", "op": ">=", "value": 0}]}), "bool is not a numeric counter")
        with self.assertRaises(ug.GalleryError):
            ug.evaluate_task(st, {"checks": [{"path": "seed", "op": "~=", "value": 1}]})
        self.assertTrue(ug.evaluate_task(st, {"checks": []}))


# ---------------------------------------------------------------------------
# 自检
# ---------------------------------------------------------------------------


class TestSelfTest(unittest.TestCase):
    def test_run_self_test_full(self):
        rep = ug.run_self_test()
        self.assertTrue(rep["ok"], rep["failed"])
        self.assertEqual(rep["failed"], [])
        self.assertEqual(rep["targets"], {"static": 31, "dropdown_options": 3, "popup": 2, "total": 36})
        names = {c["name"] for c in rep["checks"]}
        self.assertIn("target_count", names)
        self.assertIn("seed_reproducible", names)
        self.assertIn("dialog_modal_blocking", names)
        self.assertIn("dropdown_select", names)
        self.assertIn("dropdown_menu_screen_mapping", names)
        for task in ug.TASKS:
            self.assertIn(f"task_{task['id']}_reference", names)
            self.assertIn(f"task_{task['id']}_initially_false", names)
        self.assertTrue(all(c["ok"] for c in rep["checks"]))

    def test_run_self_test_with_alternate_sizes(self):
        rep = ug.run_self_test(seed=42, sizes=((1000, 620), (760, 480)))
        self.assertTrue(rep["ok"], rep["failed"])

    def test_check_constants_match_groundtruth(self):
        gt = ug.build_groundtruth(ug.build_layout(ug.DEFAULT_SEED))
        self.assertEqual(gt["summary"]["kinds"]["icon"], 6)
        self.assertEqual(gt["summary"]["kinds"]["icon_label"], 6)
        self.assertEqual(gt["summary"]["kinds"]["dropdown_option"], 3)
        self.assertEqual(gt["summary"]["kinds"]["popup_button"], 2)
        self.assertEqual(gt["summary"]["kinds"]["dropdown"], 1)
        self.assertEqual(gt["summary"]["kinds"]["entry"], 2)
        self.assertEqual(gt["summary"]["kinds"]["checkbox"], 3)
        self.assertEqual(gt["summary"]["kinds"]["link"], 4)
        self.assertEqual(gt["summary"]["kinds"]["text_button"], 9)
        self.assertEqual(gt["window"]["design_width"], ug.DESIGN_WIDTH)
        self.assertEqual(gt["window"]["design_height"], ug.DESIGN_HEIGHT)
        self.assertEqual(gt["benchmark"], ug.BENCHMARK_NAME)
        self.assertEqual(gt["version"], ug.BENCHMARK_VERSION)


if __name__ == "__main__":
    unittest.main(verbosity=2)

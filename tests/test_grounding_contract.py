"""落子 v2.0 纯视觉 grounding 契约 + 解析器 + 适配器（mock）测试。

运行（在 luozi 根目录；无需 torch、无需下载模型）::

    python -m unittest discover -s tests -p "test_grounding*.py" -v
    # 或
    python tests/test_grounding_contract.py

真实模型推理的端到端脚本见 ``research/grounding/run_grounding_eval.py``；
本文件只验证**契约、坐标换算、解析器、错误处理**——不把 mock 当模型成绩。
"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
import logging
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from grounding.base import (  # noqa: E402
    COORD_SCREEN_PX,
    BaseGrounder,
    Grounder,
    GroundingRequest,
    GroundingResult,
    clip_to_screen,
    make_request,
    map_local_to_screen,
    screenshot_size,
    to_pil_rgb,
)
from grounding.hf_grounder import (  # noqa: E402
    DEFAULT_MODEL_ID,
    PROFILES,
    HFGrounder,
    ParsedGrounding,
    guess_family,
    parse_grounding_output,
)

# 错误路径测试会主动触发适配器的 logger.error；静音以免测试输出被误认为失败。
logging.getLogger("luozi.grounding.hf").setLevel(logging.CRITICAL)

try:  # PIL 在目标 venv 中已安装；没有 PIL 时仅跳过图像相关测试
    from PIL import Image
except Exception:  # pragma: no cover
    Image = None  # type: ignore[assignment]

try:
    import numpy as np
except Exception:  # pragma: no cover
    np = None  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# 测试替身
# ---------------------------------------------------------------------------
class FakeHFGrounder(HFGrounder):
    """不加载 torch / 权重：覆盖 _load 与 _generate，验证 ground() 的状态机。"""

    def __init__(self, text: str | Exception = '{"bbox_2d": [100, 200, 300, 400], "label": "ok"}',
                 confidence: float | None = 0.9, **kwargs):
        kwargs.setdefault("model_path", "fake/Qwen3-VL-2B-Instruct")
        super().__init__(**kwargs)
        self._fake_text = text
        self._fake_confidence = confidence
        self.load_calls = 0
        self.generate_calls = 0
        self.fail_load: Exception | None = None

    def _load(self) -> None:  # type: ignore[override]
        self.load_calls += 1
        if self.fail_load is not None:
            raise self.fail_load
        self._model = object()
        self._load_ms = 1.0
        self._resolved_device = "fake"
        self._dtype_name = "fake"
        self._quant_mode = "none"

    def _generate(self, image, instruction, extra=None):  # type: ignore[override]
        self.generate_calls += 1
        if isinstance(self._fake_text, Exception):
            raise self._fake_text
        if extra is not None:
            extra["_prompt"] = f"mock prompt for {instruction}"
            extra["_input_mode"] = "mock"
            extra["_generated_tokens"] = 12
            if self._fake_confidence is not None:
                extra["_mean_token_prob"] = self._fake_confidence
        return self._fake_text, self._fake_confidence


class DummyGrounder:
    """只实现 ground 的最小定位器，用来验证 @runtime_checkable 协议。"""

    name = "dummy"

    def __init__(self) -> None:
        self.seen: list[GroundingRequest] = []

    def ground(self, request: GroundingRequest) -> GroundingResult:
        self.seen.append(request)
        return GroundingResult(ok=True, x=10.0, y=20.0, bbox=(0.0, 0.0, 20.0, 40.0),
                               confidence=0.5, raw="dummy", backend="dummy", latency_ms=0.1)


def _img(w: int = 1024, h: int = 640, color=(240, 240, 240)):
    return Image.new("RGB", (w, h), color)


# ---------------------------------------------------------------------------
# 1. 契约：GroundingRequest
# ---------------------------------------------------------------------------
class TestRequestContract(unittest.TestCase):
    def test_accepts_pil_numpy_path(self):
        with tempfile.TemporaryDirectory() as td:
            p = os.path.join(td, "frame.png")
            _img(320, 200).save(p)
            self.assertEqual(screenshot_size(p), (320, 200))
            req = make_request(p, "保存按钮")
            self.assertEqual(req.frame_size(), (320, 200))
            self.assertEqual(req.resolved_screen_size(), (320, 200))
            self.assertTrue(req.is_fullscreen)
            self.assertEqual(req.screen_origin, (0, 0))
            self.assertIsInstance(to_pil_rgb(p), Image.Image)
        if np is not None:
            arr = np.zeros((200, 320, 3), dtype=np.uint8)
            self.assertEqual(screenshot_size(arr), (320, 200))
            self.assertEqual(to_pil_rgb(arr).size, (320, 200))
            rgba = np.zeros((200, 320, 4), dtype=np.uint8)
            self.assertEqual(to_pil_rgb(rgba).mode, "RGB")
            gray = np.zeros((200, 320), dtype=np.uint8)
            self.assertEqual(to_pil_rgb(gray).mode, "RGB")

    def test_origin_and_crop_resolution(self):
        req = make_request(_img(500, 500), "x", screen_origin=(1000, 500))
        self.assertEqual(req.frame_size(), (500, 500))
        self.assertEqual(req.resolved_screen_size(), (1500, 1000))
        self.assertFalse(req.is_fullscreen)
        req2 = make_request(_img(500, 500), "x", screen_origin=(1000, 500), screen_size=(2560, 1600))
        self.assertEqual(req2.resolved_screen_size(), (2560, 1600))

    def test_frame_scale_for_downscaled_frame(self):
        # 1024x640 整屏被缩成 768x480 帧再定位
        req = make_request(_img(768, 480), "x", frame_scale=(1024 / 768, 640 / 480))
        self.assertEqual(req.resolved_screen_size(), (1024, 640))
        self.assertTrue(req.is_fullscreen)
        self.assertEqual(req.frame_scale, (1024 / 768, 640 / 480))
        self.assertEqual(map_local_to_screen(10, 20, (0, 0), (1024, 640), frame_scale=(2.0, 2.0)), (20.0, 40.0))

    def test_validation(self):
        with self.assertRaises(ValueError):
            GroundingRequest(screenshot=None, instruction="x")  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            GroundingRequest(screenshot=_img(), instruction=123)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            GroundingRequest(screenshot=_img(), instruction="x", screen_origin=(-1, 0))
        with self.assertRaises(ValueError):
            GroundingRequest(screenshot=_img(), instruction="x", screen_size=(0, 100))
        with self.assertRaises(TypeError):
            GroundingRequest(screenshot=_img(), instruction="x", extra=[])  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            GroundingRequest(screenshot=_img(), instruction="x", frame_scale=(0, 1))
        with self.assertRaises(ValueError):
            GroundingRequest(screenshot=_img(), instruction="x", frame_scale=("a", 1))  # type: ignore[arg-type]

    def test_unsupported_screenshot_type(self):
        with self.assertRaises(TypeError):
            screenshot_size(object())
        with self.assertRaises(TypeError):
            to_pil_rgb(object())

    def test_helpers(self):
        self.assertEqual(clip_to_screen(-5, 500, (100, 200)), (0.0, 199.0))
        self.assertEqual(clip_to_screen(500.5, -2, (100, 200)), (99.0, 0.0))
        self.assertEqual(map_local_to_screen(10, 20, (1000, 500), (2000, 1500)), (1010.0, 520.0))
        # 超出屏幕右下角时裁剪到 sw-1 / sh-1
        self.assertEqual(map_local_to_screen(10, 20, (1000, 500), (1005, 505)), (1004.0, 504.0))


# ---------------------------------------------------------------------------
# 2. 契约：GroundingResult
# ---------------------------------------------------------------------------
class TestResultContract(unittest.TestCase):
    def test_field_order_and_defaults(self):
        names = list(GroundingResult.__dataclass_fields__.keys())
        self.assertEqual(names[:8], ["ok", "x", "y", "bbox", "confidence", "raw", "backend", "latency_ms"])
        for required in ("error", "coord_space", "target", "request_id", "extra"):
            self.assertIn(required, names)
        r = GroundingResult(ok=True, x=1.4, y=2.6, bbox=[0, 0, 10, 20], confidence=1.7)
        self.assertEqual(r.x, 1.4)
        self.assertEqual(r.bbox, (0.0, 0.0, 10.0, 20.0))
        self.assertEqual(r.confidence, 1.0)  # clamp
        self.assertEqual(r.coord_space, COORD_SCREEN_PX)
        self.assertEqual(r.point, (1.4, 2.6))
        self.assertEqual(r.center, (1.4, 2.6))
        self.assertEqual(r.click_point, (1, 3))
        self.assertIsNone(r.error)

    def test_failure(self):
        r = GroundingResult.failure("boom", backend="x", latency_ms=12.5, raw="raw", target="t")
        self.assertFalse(r.ok)
        self.assertIsNone(r.x)
        self.assertIsNone(r.y)
        self.assertIsNone(r.bbox)
        self.assertIsNone(r.point)
        self.assertIsNone(r.click_point)
        self.assertEqual(r.error, "boom")
        self.assertEqual(r.raw, "raw")
        self.assertEqual(r.target, "t")
        self.assertEqual(r.backend, "x")
        self.assertEqual(r.latency_ms, 12.5)

    def test_dict_compat_and_serialization(self):
        r = GroundingResult(ok=True, x=3.0, y=4.0, confidence=0.8, backend="b")
        self.assertEqual(r["x"], 3.0)
        self.assertEqual(r["score"], 0.8)
        self.assertEqual(r.get("missing", "d"), "d")
        self.assertEqual(r["point"], (3.0, 4.0))
        d = r.to_dict()
        self.assertEqual(d["x"], 3.0)
        self.assertEqual(d["confidence"], 0.8)
        self.assertEqual(d["ok"], True)
        self.assertEqual(d["coord_space"], "screen_px")
        self.assertIsInstance(d["extra"], dict)
        self.assertEqual(r.as_dict(), d)

    def test_confidence_none_allowed(self):
        r = GroundingResult(ok=True, x=1.0, y=2.0, confidence=None, backend="b")
        self.assertIsNone(r.confidence)
        self.assertEqual(r.to_dict()["confidence"], None)


# ---------------------------------------------------------------------------
# 3. 协议与 BaseGrounder
# ---------------------------------------------------------------------------
class TestGrounderProtocol(unittest.TestCase):
    def test_protocol_runtime_checkable(self):
        self.assertIsInstance(DummyGrounder(), Grounder)
        self.assertIsInstance(FakeHFGrounder(), Grounder)
        self.assertIsInstance(HFGrounder(model_path="fake/Qwen3-VL-2B-Instruct"), Grounder)
        self.assertNotIsInstance(object(), Grounder)

    def test_dummy_grounder(self):
        g = DummyGrounder()
        res = g.ground(make_request(_img(), "保存"))
        self.assertTrue(res.ok)
        self.assertEqual(res.point, (10.0, 20.0))
        self.assertEqual(g.seen[0].instruction, "保存")

    def test_base_locate_wrapper_and_bad_request(self):
        class Echo(BaseGrounder):
            name = "echo"

            def ground(self, request):
                return GroundingResult(ok=True, x=float(len(request.instruction)), y=0.0,
                                       backend=self.name, target=request.instruction)

        g = Echo()
        res = g.locate(_img(), "保存按钮")
        self.assertTrue(res.ok)
        self.assertEqual(res.x, 4.0)
        self.assertEqual(res.target, "保存按钮")
        bad = g.locate(_img(), 123)  # type: ignore[arg-type]
        self.assertFalse(bad.ok)
        self.assertIn("invalid grounding request", bad.error or "")
        self.assertEqual(bad.backend, "echo")
        with g as ctx:
            self.assertIs(ctx, g)
        self.assertTrue(g.warmup().ok)


# ---------------------------------------------------------------------------
# 4. 解析器（纯函数）
# ---------------------------------------------------------------------------
class TestParserQwen3VL(unittest.TestCase):
    def test_json_bbox_2d_norm1000(self):
        p = parse_grounding_output('{"bbox_2d": [100, 200, 300, 400], "label": "保存"}', (1000, 500))
        self.assertTrue(p.ok, p.error)
        self.assertEqual(p.bbox, (100.0, 100.0, 300.0, 200.0))
        self.assertEqual((p.x, p.y), (200.0, 150.0))
        self.assertIsNone(p.confidence)
        self.assertEqual(p.extra["source"], "json:bbox_2d")
        self.assertEqual(p.extra["parsed_coord_space"], "norm_1000")
        self.assertEqual(p.extra["candidate_count"], 1)

    def test_json_bbox_actual_frame(self):
        p = parse_grounding_output('{"bbox_2d": [100, 200, 300, 400], "label": "ok"}', (1024, 640))
        self.assertTrue(p.ok)
        self.assertAlmostEqual(p.bbox[0], 102.4, places=6)
        self.assertAlmostEqual(p.bbox[1], 128.0, places=6)
        self.assertAlmostEqual(p.bbox[2], 307.2, places=6)
        self.assertAlmostEqual(p.bbox[3], 256.0, places=6)
        self.assertAlmostEqual(p.x, 204.8, places=6)
        self.assertAlmostEqual(p.y, 192.0, places=6)

    def test_markdown_fenced_json(self):
        text = '```json\n{"bbox_2d": [100, 200, 300, 400], "label": "保存"}\n```'
        p = parse_grounding_output(text, (1000, 500))
        self.assertTrue(p.ok)
        self.assertEqual((p.x, p.y), (200.0, 150.0))

    def test_trailing_comma_and_whitespace(self):
        p = parse_grounding_output('{"bbox_2d": [100, 200, 300, 400,], "label": "x"}', (1000, 500))
        self.assertTrue(p.ok)
        self.assertEqual(p.bbox, (100.0, 100.0, 300.0, 200.0))

    def test_explicit_confidence(self):
        p = parse_grounding_output('{"bbox_2d": [100,200,300,400], "confidence": 0.87}', (1000, 500))
        self.assertEqual(p.confidence, 0.87)
        p2 = parse_grounding_output('{"bbox_2d": [100,200,300,400], "confidence": 87%}', (1000, 500))
        self.assertAlmostEqual(p2.confidence, 0.87)
        p3 = parse_grounding_output('{"bbox_2d": [100,200,300,400], "confidence": 87}', (1000, 500))
        self.assertAlmostEqual(p3.confidence, 0.87)
        p4 = parse_grounding_output('{"bbox_2d": [100,200,300,400], "confidence": 1.5}', (1000, 500))
        self.assertEqual(p4.confidence, 0.015)  # 1.5 视为百分数（文档化行为）

    def test_inverted_bbox_is_sorted(self):
        p = parse_grounding_output('{"bbox_2d": [300, 400, 100, 200]}', (1000, 500))
        self.assertTrue(p.ok)
        self.assertEqual(p.bbox, (100.0, 100.0, 300.0, 200.0))

    def test_degenerate_bbox_flag(self):
        p = parse_grounding_output('{"bbox_2d": [100, 200, 100, 200]}', (1000, 500))
        self.assertTrue(p.ok)
        self.assertTrue(p.extra.get("degenerate_bbox"))
        self.assertEqual((p.x, p.y), (100.0, 100.0))

    def test_out_of_range_fails(self):
        p = parse_grounding_output('{"bbox_2d": [2000, 0, 3000, 1000]}', (1000, 500))
        self.assertFalse(p.ok)
        self.assertIn("out of range", p.error or "")
        self.assertEqual(p.extra.get("reason"), "out_of_range")

    def test_slightly_out_of_bounds_clamped(self):
        p = parse_grounding_output('{"bbox_2d": [-10, -10, 1010, 1010]}', (1000, 500))
        self.assertTrue(p.ok)
        self.assertEqual(p.bbox, (0.0, 0.0, 999.0, 499.0))

    def test_origin_crop_mapping_and_clip(self):
        # 500x500 裁剪，位于整屏 (1000,500)，整屏 2000x1500
        p = parse_grounding_output('{"bbox_2d": [0, 0, 1000, 1000]}', (500, 500),
                                   screen_origin=(1000, 500), screen_size=(2000, 1500))
        self.assertTrue(p.ok)
        # 整屏 2000x1500 比裁剪区域大，因此落在裁剪区域右下边界 (1500,1000) 不被裁剪
        self.assertEqual(p.bbox, (1000.0, 500.0, 1500.0, 1000.0))
        self.assertEqual((p.x, p.y), (1250.0, 750.0))
        # 超出裁剪区域右侧/下侧的框按整屏裁剪
        p2 = parse_grounding_output('{"bbox_2d": [900, 900, 1000, 1000]}', (500, 500),
                                    screen_origin=(1000, 500), screen_size=(2000, 1500))
        self.assertEqual(p2.bbox, (1450.0, 950.0, 1500.0, 1000.0))

    def test_origin_point_mapping(self):
        p = parse_grounding_output('{"point_2d": [500, 500]}', (1024, 640),
                                   screen_origin=(1000, 500), screen_size=(2560, 1600))
        self.assertTrue(p.ok)
        self.assertEqual((p.x, p.y), (1512.0, 820.0))
        self.assertIsNone(p.bbox)

    def test_frame_scale_mapping(self):
        # 768x480 帧（整屏 1024x640 的缩放版）：归一化输出应还原到 1024x640 整屏坐标
        p = parse_grounding_output('{"bbox_2d": [100, 200, 300, 400]}', (768, 480),
                                   frame_scale=(1024 / 768, 640 / 480))
        self.assertTrue(p.ok, p.error)
        self.assertAlmostEqual(p.x, 204.8, places=6)
        self.assertAlmostEqual(p.y, 192.0, places=6)
        self.assertAlmostEqual(p.bbox[0], 102.4, places=6)
        self.assertAlmostEqual(p.bbox[2], 307.2, places=6)
        # raw_px：模型输出的是 768x480 帧内像素，需乘 scale 回到整屏
        p2 = parse_grounding_output('{"point_2d": [768, 480]}', (768, 480),
                                    coord_space="raw_px", frame_scale=(1024 / 768, 640 / 480))
        self.assertTrue(p2.ok, p2.error)
        self.assertEqual((p2.x, p2.y), (1023.0, 639.0))  # 右下边界裁剪到 sw-1 / sh-1
        # 裁剪 + 缩放：384x240 帧是整屏 (2048x1024) 中位于 (1024, 512) 的 768x480 区域的 2x 缩小
        p3 = parse_grounding_output('{"point_2d": [500, 500]}', (384, 240),
                                    screen_origin=(1024, 512), frame_scale=(2.0, 2.0))
        self.assertTrue(p3.ok, p3.error)
        self.assertEqual((p3.x, p3.y), (1408.0, 752.0))
        # 非法 scale
        p4 = parse_grounding_output('{"bbox_2d": [1,2,3,4]}', (768, 480), frame_scale=(0, 1))
        self.assertFalse(p4.ok)
        self.assertIn("invalid frame_scale", p4.error or "")


class TestParserOtherFormats(unittest.TestCase):
    def test_qwen2_box_markup(self):
        p = parse_grounding_output('<|box_start|>(100,200),(300,400)<|box_end|>', (1000, 500))
        self.assertTrue(p.ok, p.error)
        self.assertEqual(p.bbox, (100.0, 100.0, 300.0, 200.0))
        self.assertEqual(p.extra["source"], "box_markup")

    def test_qwen2_tuple_pair(self):
        p = parse_grounding_output('The element is at (100, 200), (300, 400).', (1000, 500))
        self.assertTrue(p.ok, p.error)
        self.assertEqual(p.bbox, (100.0, 100.0, 300.0, 200.0))
        self.assertEqual(p.extra["source"], "tuple_pair")

    def test_uitars_point_markup(self):
        p = parse_grounding_output("click(start_box='<|box_start|>(500, 500)<|box_end|>')", (1000, 500))
        self.assertTrue(p.ok, p.error)
        self.assertEqual((p.x, p.y), (500.0, 250.0))
        self.assertIsNone(p.bbox)

    def test_uitars_plain_start_box(self):
        p = parse_grounding_output("click(start_box='(250, 750)')", (1000, 500))
        self.assertTrue(p.ok, p.error)
        self.assertEqual((p.x, p.y), (250.0, 375.0))

    def test_uground_point_tuple(self):
        p = parse_grounding_output("(500, 500)", (1024, 640))
        self.assertTrue(p.ok, p.error)
        self.assertEqual((p.x, p.y), (512.0, 320.0))
        self.assertEqual(p.extra["source"], "tuple_point")

    def test_point_json(self):
        p = parse_grounding_output('{"point_2d": [500, 500], "label": "保存"}', (1000, 500))
        self.assertTrue(p.ok)
        self.assertEqual((p.x, p.y), (500.0, 250.0))
        self.assertIsNone(p.bbox)

    def test_bracket_formats(self):
        p = parse_grounding_output("[100, 200, 300, 400]", (1000, 500))
        self.assertTrue(p.ok)
        self.assertEqual(p.bbox, (100.0, 100.0, 300.0, 200.0))
        p2 = parse_grounding_output("[500, 500]", (1000, 500))
        self.assertTrue(p2.ok)
        self.assertEqual((p2.x, p2.y), (500.0, 250.0))

    def test_xy_equals(self):
        p = parse_grounding_output("x=500, y=500", (1000, 500))
        self.assertTrue(p.ok)
        self.assertEqual((p.x, p.y), (500.0, 250.0))

    def test_norm1_auto(self):
        p = parse_grounding_output('{"point_2d": [0.25, 0.5]}', (1024, 640))
        self.assertTrue(p.ok, p.error)
        self.assertEqual(p.extra["parsed_coord_space"], "norm_1")
        self.assertEqual((p.x, p.y), (256.0, 320.0))
        p2 = parse_grounding_output('{"bbox_2d": [0.1, 0.25, 0.5, 0.75]}', (1000, 400))
        self.assertTrue(p2.ok, p2.error)
        self.assertEqual(p2.extra["parsed_coord_space"], "norm_1")
        self.assertEqual(p2.bbox, (100.0, 100.0, 500.0, 300.0))

    def test_raw_px_space(self):
        p = parse_grounding_output('{"bbox_2d": [100, 100, 300, 200]}', (1024, 640), coord_space="raw_px")
        self.assertTrue(p.ok)
        self.assertEqual(p.bbox, (100.0, 100.0, 300.0, 200.0))
        p2 = parse_grounding_output('{"bbox_2d": [100, 100, 300, 200]}', (1024, 640), coord_space="norm_1000")
        self.assertEqual(p2.bbox, (102.4, 64.0, 307.2, 128.0))

    def test_multiple_candidates_first_top_priority(self):
        text = '{"bbox_2d": [100, 200, 300, 400]}, {"bbox_2d": [10, 20, 30, 40]}'
        p = parse_grounding_output(text, (1000, 500))
        self.assertTrue(p.ok)
        self.assertEqual(p.bbox, (100.0, 100.0, 300.0, 200.0))
        self.assertEqual(p.extra["candidate_count"], 2)
        self.assertEqual(len(p.extra["candidates"]), 2)

    def test_json_array_of_boxes(self):
        p = parse_grounding_output('[[100, 200, 300, 400], [10, 20, 30, 40]]', (1000, 500))
        self.assertTrue(p.ok)
        self.assertEqual(p.bbox, (100.0, 100.0, 300.0, 200.0))

    def test_json_bbox_beats_surrounding_prose_numbers(self):
        text = "Coordinates are normalized to [0, 1000]. Answer: {\"bbox_2d\": [100, 200, 300, 400]}"
        p = parse_grounding_output(text, (1000, 500))
        self.assertTrue(p.ok)
        self.assertEqual(p.bbox, (100.0, 100.0, 300.0, 200.0))

    def test_think_tail_preferred(self):
        text = '<think>Maybe [10, 20, 30, 40] but not sure.</think>{"bbox_2d": [100, 200, 300, 400]}'
        p = parse_grounding_output(text, (1000, 500))
        self.assertTrue(p.ok)
        self.assertEqual(p.bbox, (100.0, 100.0, 300.0, 200.0))


class TestParserFailures(unittest.TestCase):
    def test_empty(self):
        for text in (None, "", "   \n"):
            p = parse_grounding_output(text, (1000, 500))
            self.assertFalse(p.ok)
            self.assertIn("empty", p.error or "")

    def test_null_bbox(self):
        p = parse_grounding_output('{"bbox_2d": null}', (1000, 500))
        self.assertFalse(p.ok)
        self.assertIn("null", p.error or "")
        self.assertEqual(p.extra["reason"], "null_coordinates")

    def test_refusal(self):
        for text in ("I cannot find the target in the screenshot.",
                     "The target is not visible.",
                     "抱歉，画面中没有找到该按钮。"):
            p = parse_grounding_output(text, (1000, 500))
            self.assertFalse(p.ok, text)
            self.assertEqual(p.extra["reason"], "refusal", text)

    def test_unparseable(self):
        p = parse_grounding_output("I think the save button is somewhere near the top right.", (1000, 500))
        self.assertFalse(p.ok)
        self.assertEqual(p.extra["reason"], "unparseable")
        self.assertIn("no coordinates", p.error or "")

    def test_invalid_frame_size(self):
        p = parse_grounding_output('{"bbox_2d": [100,200,300,400]}', (0, 500))
        self.assertFalse(p.ok)
        self.assertIn("invalid frame_size", p.error or "")

    def test_parse_result_is_dataclass(self):
        p = parse_grounding_output('{"bbox_2d": [100,200,300,400]}', (1000, 500))
        self.assertIsInstance(p, ParsedGrounding)


# ---------------------------------------------------------------------------
# 5. HFGrounder（mock 推理，不加载权重）
# ---------------------------------------------------------------------------
class TestHFGrounderMock(unittest.TestCase):
    def setUp(self):
        self.frame = _img(1024, 640)

    def test_lazy_construction_and_backend(self):
        g = HFGrounder(model_path="fake/Qwen3-VL-2B-Instruct")
        self.assertFalse(g.is_loaded)
        self.assertEqual(g.family, "qwen3vl")
        self.assertEqual(g.backend, "hf:qwen3vl:fake/Qwen3-VL-2B-Instruct")
        d = g.describe()
        self.assertFalse(d["loaded"])
        self.assertEqual(d["family"], "qwen3vl")
        self.assertEqual(d["profile_coord_space"], "norm_1000")
        # 构造不触发任何加载
        self.assertIsNone(g._model)

    def test_ground_success_json_with_logprob_confidence(self):
        g = FakeHFGrounder()
        res = g.ground(make_request(self.frame, "保存按钮"))
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.backend, "hf:qwen3vl:fake/Qwen3-VL-2B-Instruct")
        self.assertEqual(res.coord_space, "screen_px")
        self.assertEqual(res.point, (204.8, 192.0))
        self.assertEqual(res.bbox, (102.4, 128.0, 307.2, 256.0))
        self.assertAlmostEqual(res.confidence, 0.9)
        self.assertEqual(res.extra["confidence_source"], "mean_token_prob")
        self.assertEqual(res.extra["coord_source"], "json:bbox_2d")
        self.assertEqual(res.raw, '{"bbox_2d": [100, 200, 300, 400], "label": "ok"}')
        self.assertEqual(res.target, "保存按钮")
        self.assertIsNone(res.error)
        self.assertGreaterEqual(res.latency_ms, 0.0)
        self.assertEqual(g.load_calls, 1)
        self.assertEqual(g.generate_calls, 1)
        self.assertEqual(res.extra["stage"], "done")
        self.assertEqual(res.extra["parsed_coord_space"], "norm_1000")
        self.assertEqual(res.extra["device"], "fake")

    def test_lazy_load_only_once(self):
        g = FakeHFGrounder()
        g.ground(make_request(self.frame, "a"))
        g.ground(make_request(self.frame, "b"))
        self.assertEqual(g.load_calls, 1)
        self.assertEqual(g.generate_calls, 2)

    def test_explicit_confidence_wins(self):
        g = FakeHFGrounder(text='{"bbox_2d": [100,200,300,400], "confidence": 0.42}', confidence=0.99)
        res = g.ground(make_request(self.frame, "保存"))
        self.assertTrue(res.ok)
        self.assertAlmostEqual(res.confidence, 0.42)
        self.assertEqual(res.extra["confidence_source"], "model_explicit")

    def test_no_confidence_available(self):
        g = FakeHFGrounder(confidence=None)
        res = g.ground(make_request(self.frame, "保存"))
        self.assertTrue(res.ok)
        self.assertIsNone(res.confidence)
        self.assertEqual(res.extra["confidence_source"], "unavailable")

    def test_ground_maps_crop_origin_and_clips(self):
        g = FakeHFGrounder(text='{"bbox_2d": [0, 0, 1000, 1000]}')
        res = g.ground(make_request(_img(500, 500), "x", screen_origin=(1000, 500), screen_size=(2000, 1500)))
        self.assertTrue(res.ok)
        self.assertEqual(res.bbox, (1000.0, 500.0, 1500.0, 1000.0))
        self.assertEqual(res.point, (1250.0, 750.0))

    def test_ground_maps_downscaled_frame(self):
        g = FakeHFGrounder(text='{"bbox_2d": [100, 200, 300, 400]}')
        res = g.ground(make_request(_img(768, 480), "保存", frame_scale=(1024 / 768, 640 / 480)))
        self.assertTrue(res.ok, res.error)
        self.assertAlmostEqual(res.x, 204.8, places=6)
        self.assertAlmostEqual(res.y, 192.0, places=6)
        self.assertEqual(res.extra["frame_scale"], [1024 / 768, 640 / 480])

    def test_parse_failure_keeps_raw(self):
        g = FakeHFGrounder(text='{"bbox_2d": null}', confidence=0.3)
        res = g.ground(make_request(self.frame, "不存在的按钮"))
        self.assertFalse(res.ok)
        self.assertIsNone(res.x)
        self.assertIsNone(res.bbox)
        self.assertIn("parse failed", res.error or "")
        self.assertIn("null", res.error or "")
        self.assertEqual(res.raw, '{"bbox_2d": null}')
        self.assertEqual(res.extra["stage"], "parse")
        self.assertEqual(res.extra["parse"]["reason"], "null_coordinates")
        self.assertIsNone(res.extra["parse"].get("candidate_count"))

    def test_inference_exception_becomes_failure_result(self):
        g = FakeHFGrounder(text=RuntimeError("boom"))
        res = g.ground(make_request(self.frame, "保存"))
        self.assertFalse(res.ok)
        self.assertIn("inference failed", res.error or "")
        self.assertIn("boom", res.error or "")
        self.assertEqual(res.extra["stage"], "infer")
        self.assertIsNone(res.raw)
        self.assertEqual(res.backend, "hf:qwen3vl:fake/Qwen3-VL-2B-Instruct")

    def test_oom_hint(self):
        g = FakeHFGrounder(text=RuntimeError("CUDA out of memory. Tried to allocate 1 GiB"))
        res = g.ground(make_request(self.frame, "保存"))
        self.assertFalse(res.ok)
        self.assertIn("hint", res.extra)
        self.assertIn("4bit", res.extra["hint"])

    def test_load_exception_becomes_failure_result(self):
        g = FakeHFGrounder()
        g.fail_load = RuntimeError("weights not found")
        res = g.ground(make_request(self.frame, "保存"))
        self.assertFalse(res.ok)
        self.assertIn("model load failed", res.error or "")
        self.assertIn("weights not found", res.error or "")
        self.assertEqual(res.extra["stage"], "load")
        self.assertEqual(g.generate_calls, 0)
        # 加载失败不应把 ground 变成抛异常；第二次仍可重试加载
        g.fail_load = None
        res2 = g.ground(make_request(self.frame, "保存"))
        self.assertTrue(res2.ok)

    def test_bad_arguments_do_not_load_model(self):
        g = FakeHFGrounder()
        res = g.ground(make_request(object(), "保存"))  # type: ignore[arg-type]
        self.assertFalse(res.ok)
        self.assertIn("invalid screenshot", res.error or "")
        self.assertEqual(g.load_calls, 0)
        res2 = g.ground(make_request(self.frame, "   "))
        self.assertFalse(res2.ok)
        self.assertIn("instruction is empty", res2.error or "")
        self.assertEqual(g.load_calls, 0)

    def test_locate_convenience(self):
        g = FakeHFGrounder()
        res = g.locate(self.frame, "保存", request_id="r-1", max_new_tokens=32)
        self.assertTrue(res.ok)
        self.assertEqual(res.request_id, "r-1")
        self.assertEqual(res.target, "保存")
        self.assertEqual(res.x, 204.8)
        bad = g.locate(object(), "x")  # type: ignore[arg-type]
        self.assertFalse(bad.ok)
        self.assertEqual(bad.backend, "hf:qwen3vl:fake/Qwen3-VL-2B-Instruct")

    def test_warmup_and_close(self):
        g = FakeHFGrounder()
        w = g.warmup()
        self.assertTrue(w.ok)
        self.assertTrue(g.is_loaded)
        self.assertEqual(g.load_calls, 1)
        self.assertTrue(g.ground(make_request(self.frame, "a")).ok)
        self.assertEqual(g.load_calls, 1)
        g.close()
        self.assertFalse(g.is_loaded)
        self.assertTrue(g.ground(make_request(self.frame, "a")).ok)
        self.assertEqual(g.load_calls, 2)

    def test_warmup_failure_is_result(self):
        g = FakeHFGrounder()
        g.fail_load = RuntimeError("no torch")
        w = g.warmup()
        self.assertFalse(w.ok)
        self.assertIn("no torch", w.error or "")
        self.assertFalse(g.is_loaded)

    def test_prompts(self):
        g = HFGrounder(model_path="fake/Qwen3-VL-2B-Instruct")
        prompt = g.prompt_for("点击保存按钮")
        self.assertIn("点击保存按钮", prompt)
        self.assertIn("bbox_2d", prompt)
        self.assertIn("0-1000", prompt)  # 默认 auto → 低延迟 bbox-only 模板
        self.assertIn('"bbox_2d": null', prompt)
        self.assertNotIn("{instruction}", prompt)
        self.assertEqual(g.prompt_variant, "auto")
        self.assertEqual(g.max_new_tokens, 32)  # bbox-only 默认 32（24 会截断）
        self.assertNotIn("label\\\":", prompt.replace(" ", ""))
        # 带 label 的官方模板：显式 prompt_variant="label"；默认生成上限 96
        g_label = HFGrounder(model_path="fake/Qwen3-VL-2B-Instruct", prompt_variant="label")
        p_label = g_label.prompt_for("点击保存按钮")
        self.assertIn('"label"', p_label)
        self.assertIn("0, 1000", p_label)
        self.assertIn('"bbox_2d": null', p_label)
        self.assertEqual(g_label.max_new_tokens, 96)
        # 显式 max_new_tokens 优先于推荐值
        self.assertEqual(HFGrounder(model_path="fake/Qwen3-VL-2B-Instruct", max_new_tokens=48).max_new_tokens, 48)
        self.assertEqual(HFGrounder(model_path="fake/Qwen3-VL-2B-Instruct",
                                    prompt_variant="label").max_new_tokens, 96)
        with self.assertRaises(ValueError):
            HFGrounder(model_path="fake/Qwen3-VL-2B-Instruct", prompt_variant="bogus")
        g2 = HFGrounder(model_path="fake/Qwen3-VL-2B-Instruct", prompt_template="Find: {instruction}")
        self.assertEqual(g2.prompt_for("保存"), "Find: 保存")
        self.assertEqual(g2.max_new_tokens, 96)  # 自定义模板保守给 96
        g3 = HFGrounder(model_path="fake/uground", prompt_template="Locate only")
        self.assertEqual(g3.prompt_for("保存"), "Locate only\n\nTarget: 保存")
        g4 = HFGrounder(model_path="fake/uground")
        self.assertEqual(g4.family, "uground")
        self.assertEqual(g4.prompt_for("保存").count("Description: 保存"), 1)
        self.assertIn("(x, y)", g4.prompt_for("保存"))
        self.assertEqual(g4.max_new_tokens, 32)
        # 显式 bbox_only 模板对任何家族生效
        g5 = HFGrounder(model_path="fake/uground", prompt_variant="bbox_only")
        self.assertIn("bbox_2d", g5.prompt_for("保存"))
        self.assertNotIn("Description:", g5.prompt_for("保存"))

    def test_env_config_and_precedence(self):
        env_names = [
            "LUOZI_GROUNDER_DEVICE", "LUOZI_GROUNDER_QUANTIZATION", "LUOZI_GROUNDER_DTYPE",
            "LUOZI_GROUNDER_COORD_SPACE", "LUOZI_GROUNDER_FAMILY", "LUOZI_GROUNDER_PROMPT_VARIANT",
            "LUOZI_GROUNDER_MAX_NEW_TOKENS", "LUOZI_GROUNDER_LOGPROB", "LUOZI_GROUNDER_LOCAL_ONLY",
        ]
        old = {k: os.environ.pop(k, None) for k in env_names}
        try:
            os.environ.update({
                "LUOZI_GROUNDER_DEVICE": "cpu",
                "LUOZI_GROUNDER_QUANTIZATION": "none",
                "LUOZI_GROUNDER_DTYPE": "bfloat16",
                "LUOZI_GROUNDER_COORD_SPACE": "norm_1",
                "LUOZI_GROUNDER_PROMPT_VARIANT": "label",
                "LUOZI_GROUNDER_MAX_NEW_TOKENS": "24",
                "LUOZI_GROUNDER_LOGPROB": "0",
                "LUOZI_GROUNDER_LOCAL_ONLY": "1",
            })
            g = HFGrounder(model_path="fake/Qwen3-VL-2B-Instruct")
            self.assertEqual(g.device_arg, "cpu")
            self.assertEqual(g.quantization_arg, "none")
            self.assertEqual(g.dtype_arg, "bfloat16")
            self.assertEqual(g.coord_space, "norm_1")
            self.assertEqual(g.prompt_variant, "label")
            self.assertEqual(g.max_new_tokens, 24)
            self.assertFalse(g.use_logprob_confidence)
            self.assertTrue(g.local_files_only)
            self.assertIn('"label"', g.prompt_for("保存"))
            # 显式参数优先于环境变量
            g2 = HFGrounder(model_path="fake/Qwen3-VL-2B-Instruct", device="cuda",
                            quantization="4bit", dtype="float16", coord_space="auto",
                            prompt_variant="bbox_only", max_new_tokens=32,
                            use_logprob_confidence=True, local_files_only=False)
            self.assertEqual((g2.device_arg, g2.quantization_arg, g2.dtype_arg), ("cuda", "4bit", "float16"))
            self.assertEqual(g2.coord_space, "auto")
            self.assertEqual(g2.prompt_variant, "bbox_only")
            self.assertEqual(g2.max_new_tokens, 32)
            self.assertTrue(g2.use_logprob_confidence)
            # LUOZI_GROUNDER_LOCAL_ONLY=1 是“离线安全开关”：显式 False 不能把 env 的 1 关掉
            self.assertTrue(g2.local_files_only)
            self.assertIn("0-1000", g2.prompt_for("保存"))
        finally:
            for k in env_names:
                os.environ.pop(k, None)
            for k, v in old.items():
                if v is not None:
                    os.environ[k] = v

    def test_family_guessing(self):
        cases = {
            "Qwen/Qwen3-VL-2B-Instruct": "qwen3vl",
            "Qwen/Qwen2.5-VL-3B-Instruct": "qwen2_5vl",
            "Qwen/Qwen2-VL-2B-Instruct": "qwen2vl",
            "osunlp/UGround-V1-2B": "uground",
            "ByteDance-Seed/UI-TARS-2B-SFT": "uitars",
            "Hcompany/Holo1.5-3B": "holo",
            "some/unknown-model": "generic",
        }
        for path, fam in cases.items():
            self.assertEqual(guess_family(path), fam, path)
            self.assertEqual(HFGrounder(model_path=path).family, fam, path)
        self.assertEqual(HFGrounder(model_path="fake/Qwen3-VL-2B-Instruct", family="generic").family, "generic")

    def test_default_model_path_and_env(self):
        old = os.environ.pop("LUOZI_GROUNDER_MODEL", None)
        try:
            g = HFGrounder()
            self.assertEqual(g.model_path, DEFAULT_MODEL_ID)
            self.assertEqual(g.family, "qwen3vl")
            self.assertEqual(DEFAULT_MODEL_ID, "Qwen/Qwen3-VL-2B-Instruct")
            os.environ["LUOZI_GROUNDER_MODEL"] = "fake/custom-qwen3"
            g2 = HFGrounder()
            self.assertEqual(g2.model_path, "fake/custom-qwen3")
            self.assertEqual(g2.backend, "hf:qwen3vl:env:LUOZI_GROUNDER_MODEL")
        finally:
            if old is None:
                os.environ.pop("LUOZI_GROUNDER_MODEL", None)
            else:
                os.environ["LUOZI_GROUNDER_MODEL"] = old

    def test_coord_space_override_passthrough(self):
        g = FakeHFGrounder(text='{"bbox_2d": [100, 100, 300, 200]}', coord_space="raw_px")
        res = g.ground(make_request(self.frame, "x"))
        self.assertTrue(res.ok)
        self.assertEqual(res.bbox, (100.0, 100.0, 300.0, 200.0))

    def test_profiles_have_prompt_and_space(self):
        for name, prof in PROFILES.items():
            self.assertIn("{instruction}", prof.prompt, name)
            self.assertEqual(prof.family, name)
            self.assertIn(prof.coordinate_space, ("norm_1000", "norm_1", "raw_px"), name)


# ---------------------------------------------------------------------------
# 6. 端到端 mock：合成 UI 图（不调真实模型）
# ---------------------------------------------------------------------------
@unittest.skipIf(Image is None, "Pillow not installed")
class TestMockPipeline(unittest.TestCase):
    def test_mock_grounder_on_synthetic_canvas(self):
        """用 PIL 画一个带按钮的简单 UI，验证 PIL 输入 -> 坐标 -> 命中 bbox 的链路。"""
        img = Image.new("RGB", (800, 480), (250, 250, 250))
        for x in range(600, 740):
            for y in range(380, 430):
                img.putpixel((x, y), (40, 110, 220))
        # 模型（mock）输出的 bbox 是 0..1000 归一化（对应按钮 600..740, 380..430）
        g = FakeHFGrounder(text='{"bbox_2d": [750, 792, 925, 896], "label": "确认"}')
        res = g.ground(make_request(img, "确认按钮"))
        self.assertTrue(res.ok, res.error)
        # 归一化 -> 像素：x 750/1000*800=600, y 792/1000*480=380.16 ...
        self.assertAlmostEqual(res.bbox[0], 600.0, delta=1.5)
        self.assertAlmostEqual(res.bbox[1], 380.16, delta=1.0)
        px, py = res.click_point  # type: ignore[misc]
        self.assertTrue(600 <= px <= 740 and 380 <= py <= 430, (px, py))
        self.assertEqual(res.coord_space, "screen_px")


if __name__ == "__main__":
    unittest.main(verbosity=2)

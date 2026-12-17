"""Contract + latency tests for the optional online API fast-eye (no real network).

The original six contract tests are kept verbatim; the additional tests cover
the v2.0.3-dev latency work in ``grounding/api_grounder.py``:

* persistent ``requests.Session`` keep-alive + token-less ``GET /models`` warmup
* short-TTL LRU result cache (hit / expiry / failure-not-cached / LRU)
* conservative ROI derivation from spatial words, crop -> full-screen mapping,
  and single full-frame fallback on ROI failure
* env defaults/overrides; no test needs real network (a throw-away localhost
  HTTP server is used in two tests to prove real keep-alive reuse).
"""
from __future__ import annotations

import base64
import io
import json
import os
import sys
import threading
import unittest
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from PIL import Image
from PIL.ImageDraw import Draw

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from grounding.api_grounder import ApiGrounder, RoiSpec, derive_roi, roi_box_px
from grounding.base import make_request

DEFAULT_BBOX = '{"bbox_2d": [250, 250, 750, 750]}'

# Every env knob that can change ApiGrounder behaviour; cleared per test so
# ambient shell settings never make the suite network-dependent or flaky.
_ENV_NAMES = (
    "DASHSCOPE_API_KEY",
    "LUOZI_GROUNDER_API_KEY",
    "LUOZI_GROUNDER_API_MODEL",
    "LUOZI_GROUNDER_API_BASE",
    "LUOZI_GROUNDER_API_TIMEOUT",
    "LUOZI_GROUNDER_API_MAX_WIDTH",
    "LUOZI_GROUNDER_API_CONFIDENCE",
    "LUOZI_API_GROUNDER_PROMPT",
    "LUOZI_GROUNDER_API_KEEPALIVE",
    "LUOZI_GROUNDER_API_WARMUP",
    "LUOZI_GROUNDER_API_CACHE",
    "LUOZI_GROUNDER_API_CACHE_TTL",
    "LUOZI_GROUNDER_API_CACHE_SIZE",
    "LUOZI_GROUNDER_API_ROI",
)


class FakeResp:
    def __init__(self, status=200, content=None, usage=None, text=""):
        self.status_code = status
        self._data = {
            "choices": [{"message": {"content": content}}],
            "usage": usage or {},
        }
        self.text = text

    def json(self):
        return self._data


def image(w=1024, h=640):
    img = Image.new("RGB", (w, h), "white")
    Draw(img).rectangle((50, 50, 150, 100), fill="red")
    return img


def upload_dimensions(payload):
    """Decode the JPEG actually uploaded in a recorded payload -> (w, h)."""
    url = payload["messages"][0]["content"][0]["image_url"]["url"]
    raw = base64.b64decode(url.split(",", 1)[1])
    with Image.open(io.BytesIO(raw)) as im:
        return im.size


def make_post(responses=None, bbox=DEFAULT_BBOX):
    """Build a ``post_fn`` that records calls; never touches the network.

    ``responses`` may be a callable ``(index, payload) -> FakeResp|Exception``
    or a list of those (the last item repeats).
    """
    calls = []

    def post(url, payload, timeout, key):
        idx = len(calls)
        calls.append({"url": url, "payload": payload, "timeout": timeout, "key": key})
        if callable(responses):
            reply = responses(idx, payload)
        elif responses is not None:
            reply = responses[min(idx, len(responses) - 1)]
        else:
            reply = FakeResp(content=bbox)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    return calls, post


class FakeSession:
    """requests.Session-like test double: records posts/gets and close()."""

    def __init__(self, post_reply=None, get_reply=None):
        self.posts = []
        self.gets = []
        self.closed = False
        self._post_reply = post_reply
        self._get_reply = get_reply

    def post(self, url, headers=None, json=None, timeout=None, **kwargs):  # noqa: A002
        self.posts.append({"url": url, "headers": dict(headers or {}), "json": json, "timeout": timeout})
        reply = self._post_reply
        if reply is None:
            reply = FakeResp(content=DEFAULT_BBOX)
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def get(self, url, headers=None, timeout=None, **kwargs):
        self.gets.append({"url": url, "headers": dict(headers or {}), "timeout": timeout})
        reply = self._get_reply
        if reply is None:
            reply = FakeResp(status=200, content=None, text='{"data": []}')
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def close(self):
        self.closed = True


class _KeepAliveHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002 - keep test output quiet
        return

    def _handle(self, method):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self.server.records.append(  # type: ignore[attr-defined]
            {
                "method": method,
                "path": self.path,
                "port": self.client_address[1],
                "authorization": self.headers.get("Authorization"),
            }
        )
        if self.path.endswith("/models"):
            payload = {"object": "list", "data": []}
        else:
            payload = {
                "choices": [{"message": {"content": DEFAULT_BBOX}}],
                "usage": {"total_tokens": 42},
            }
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):  # noqa: N802
        self._handle("GET")

    def do_POST(self):  # noqa: N802
        self._handle("POST")


@contextmanager
def local_api_server():
    """Throw-away 127.0.0.1 HTTP/1.1 server that keeps connections alive."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _KeepAliveHandler)
    server.daemon_threads = True
    server.records = []  # type: ignore[attr-defined]
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


class _EnvIsolatedTestCase(unittest.TestCase):
    def setUp(self):
        self._saved_env = {name: os.environ.get(name) for name in _ENV_NAMES}
        for name in _ENV_NAMES:
            os.environ.pop(name, None)

    def tearDown(self):
        for name, value in self._saved_env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value


class ApiGrounderTests(_EnvIsolatedTestCase):
    def test_parses_bbox_and_maps_norm_coords_to_frame_pixels(self):
        calls = []

        def post(url, payload, timeout, key):
            calls.append((url, payload, timeout, key))
            return FakeResp(content='{"bbox_2d": [230, 31, 284, 89]}', usage={"total_tokens": 754})

        g = ApiGrounder(api_key="test-secret-key", post_fn=post)
        res = g.ground(make_request(image(), "点击财经链接"))
        self.assertTrue(res.ok)
        self.assertAlmostEqual(res.x, 257 / 1000 * 1024, places=1)
        self.assertAlmostEqual(res.y, 60 / 1000 * 640, places=1)
        self.assertEqual(res.backend, "api:qwen3-vl-plus")
        self.assertAlmostEqual(res.confidence, 0.85)
        self.assertEqual(calls[0][0], "https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions")
        self.assertEqual(calls[0][1]["model"], "qwen3-vl-plus")
        self.assertEqual(calls[0][3], "test-secret-key")
        self.assertNotIn("test-secret-key", str(res.raw))

    def test_resize_keeps_full_screen_coordinate_mapping(self):
        seen = {}

        def post(url, payload, timeout, key):
            seen["payload"] = payload
            return FakeResp(content='{"bbox_2d": [250, 250, 750, 750]}')

        g = ApiGrounder(api_key="test", post_fn=post, max_width=1024)
        img = image(2560, 1600)
        res = g.ground(make_request(img, "红色方块"))
        self.assertTrue(res.ok)
        self.assertAlmostEqual(res.x, 1280, places=0)
        self.assertAlmostEqual(res.y, 800, places=0)
        self.assertAlmostEqual(res.bbox[0], 640, places=0)
        self.assertAlmostEqual(res.bbox[2], 1920, places=0)
        # The model received a downscaled payload, but result maps back to native frame.
        url = seen["payload"]["messages"][0]["content"][0]["image_url"]["url"]
        self.assertTrue(url.startswith("data:image/jpeg;base64,"))
        self.assertEqual(res.extra["original_frame"], [2560, 1600])
        self.assertEqual(res.extra["resized_frame"], [1024, 640])

    def test_omni_model_disables_thinking(self):
        seen = {}

        def post(url, payload, timeout, key):
            seen["payload"] = payload
            return FakeResp(content='{"bbox_2d": [100, 100, 200, 200]}')

        g = ApiGrounder(api_key="test", model="qwen3.8-omni-flash", post_fn=post)
        res = g.ground(make_request(image(), "目标"))
        self.assertTrue(res.ok)
        self.assertIs(seen["payload"].get("enable_thinking"), False)
        self.assertEqual(seen["payload"].get("reasoning_effort"), "none")

    def test_http_error_returns_failed_result_without_leaking_key(self):
        g = ApiGrounder(
            api_key="test-secret-key",
            post_fn=lambda *a: FakeResp(status=401, text='{"error":"Invalid API key test-secret-key"}'),
        )
        res = g.ground(make_request(image(), "目标"))
        self.assertFalse(res.ok)
        self.assertIn("401", res.error or "")
        self.assertNotIn("test-secret-key", res.error or "")

    def test_missing_key_raises_value_error(self):
        with self.assertRaises(ValueError):
            ApiGrounder(api_key="", post_fn=lambda *a: FakeResp())

    def test_warmup_is_offline_and_succeeds(self):
        g = ApiGrounder(api_key="test", post_fn=lambda *a: (_ for _ in ()).throw(AssertionError("network called")))
        r = g.warmup(run_inference=True)
        self.assertTrue(r.ok)
        self.assertEqual(r.backend, "api:qwen3-vl-plus")


class ApiGrounderKeepAliveTests(_EnvIsolatedTestCase):
    def test_keepalive_reuses_injected_session_and_close_releases_it(self):
        sess = FakeSession()
        g = ApiGrounder(
            api_key="test-key", session=sess, keepalive=True, warmup_connection=False,
            cache_enabled=False, roi_enabled=False,
        )
        r1 = g.ground(make_request(image(), "红色方块"))
        r2 = g.ground(make_request(image(), "蓝色按钮"))
        self.assertTrue(r1.ok)
        self.assertTrue(r2.ok)
        # Both calls went through the one injected session (same pool/connection).
        self.assertEqual(len(sess.posts), 2)
        self.assertEqual(len(sess.gets), 0)
        self.assertEqual(sess.posts[0]["headers"]["Authorization"], "Bearer test-key")
        self.assertEqual(
            sess.posts[0]["url"],
            "https://maas.qianwenaiapi.com/compatible-mode/v1/chat/completions",
        )
        self.assertIs(g._get_session(), sess)
        g.close()
        self.assertTrue(sess.closed)
        self.assertIsNone(g._session)
        # Cache is dropped on close as well.
        self.assertEqual(g.cache_info()["size"], 0)

    def test_real_keepalive_reuses_one_tcp_connection_and_warmup_sends_no_token(self):
        try:
            import requests
        except ImportError:  # pragma: no cover - requests is a production dependency
            self.skipTest("requests not installed")
        with local_api_server() as server:
            port = server.server_address[1]
            sess = requests.Session()
            sess.trust_env = False  # never route localhost through an ambient proxy
            g = ApiGrounder(
                api_key="test-secret-key",
                base_url=f"http://127.0.0.1:{port}/v1",
                session=sess,
                keepalive=True,
                warmup_connection=True,
                cache_enabled=False,
                roi_enabled=False,
                timeout=5.0,
            )
            try:
                w = g.warmup(run_inference=True)
                self.assertTrue(w.ok)
                self.assertEqual(w.extra.get("warmup"), "ok")
                self.assertEqual(w.extra.get("warmup_status"), 200)
                r1 = g.ground(make_request(image(), "红色方块"))
                r2 = g.ground(make_request(image(), "蓝色按钮"))
                self.assertTrue(r1.ok)
                self.assertTrue(r2.ok)
            finally:
                g.close()
            records = list(server.records)
        self.assertEqual([rec["method"] for rec in records], ["GET", "POST", "POST"])
        self.assertEqual(records[0]["path"], "/v1/models")
        # Warmup is token-less; real calls carry the bearer token.
        self.assertIsNone(records[0]["authorization"])
        self.assertEqual(records[1]["authorization"], "Bearer test-secret-key")
        self.assertEqual(records[2]["authorization"], "Bearer test-secret-key")
        # Same client port for the GET and both POSTs => one reused keep-alive
        # TCP connection (warmup really pre-opened the connection used later).
        ports = {rec["port"] for rec in records}
        self.assertEqual(len(ports), 1, f"expected one reused TCP connection, got {records}")

    def test_keepalive_disabled_does_not_reuse_connections_and_skips_warmup(self):
        try:
            import requests  # noqa: F401
        except ImportError:  # pragma: no cover
            self.skipTest("requests not installed")
        with mock.patch.dict(os.environ, {"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}):
            with local_api_server() as server:
                port = server.server_address[1]
                g = ApiGrounder(
                    api_key="test-key",
                    base_url=f"http://127.0.0.1:{port}/v1",
                    keepalive=False,
                    warmup_connection=True,
                    cache_enabled=False,
                    roi_enabled=False,
                    timeout=5.0,
                )
                try:
                    w = g.warmup(run_inference=True)
                    self.assertTrue(w.ok)
                    # No pool to warm => the preheat GET is skipped.
                    self.assertEqual(w.extra.get("warmup"), "disabled")
                    self.assertFalse(g.warmup_connection)
                    r1 = g.ground(make_request(image(), "红色方块"))
                    r2 = g.ground(make_request(image(), "蓝色按钮"))
                    self.assertTrue(r1.ok)
                    self.assertTrue(r2.ok)
                finally:
                    g.close()
                records = list(server.records)
        self.assertEqual([rec["method"] for rec in records], ["POST", "POST"])
        # One-shot requests.post opens a fresh connection per call.
        self.assertEqual(len({rec["port"] for rec in records}), 2, records)


class ApiGrounderWarmupTests(_EnvIsolatedTestCase):
    def test_warmup_get_is_tokenless_and_reports_status(self):
        sess = FakeSession(get_reply=FakeResp(status=200, content=None, text='{"data": []}'))
        g = ApiGrounder(
            api_key="test-secret-key", session=sess, keepalive=True, warmup_connection=True,
            cache_enabled=False, roi_enabled=False,
        )
        w = g.warmup(run_inference=True)
        self.assertTrue(w.ok)
        self.assertEqual(w.backend, "api:qwen3-vl-plus")
        self.assertEqual(w.extra.get("warmup"), "ok")
        self.assertEqual(w.extra.get("warmup_status"), 200)
        self.assertEqual(len(sess.gets), 1)
        got = sess.gets[0]
        self.assertEqual(got["url"], "https://maas.qianwenaiapi.com/compatible-mode/v1/models")
        self.assertEqual(got["headers"], {"Accept": "application/json"})
        self.assertNotIn("Authorization", got["headers"])
        self.assertNotIn("test-secret-key", repr(got))
        self.assertEqual(len(sess.posts), 0)  # warmup never spends a model call

    def test_warmup_failure_is_tolerated_redacted_and_ground_still_works(self):
        class BoomSession(FakeSession):
            def get(self, url, headers=None, timeout=None, **kwargs):
                self.gets.append({"url": url, "headers": dict(headers or {}), "timeout": timeout})
                raise ConnectionError("dns failed while using test-secret-key")

        sess = BoomSession()
        g = ApiGrounder(
            api_key="test-secret-key", session=sess, keepalive=True, warmup_connection=True,
            cache_enabled=False, roi_enabled=False,
        )
        w = g.warmup(run_inference=True)
        # Readiness is unaffected by a failed preheat.
        self.assertTrue(w.ok)
        self.assertEqual(w.extra.get("warmup"), "failed")
        self.assertIn("ConnectionError", w.extra.get("warmup_error", ""))
        self.assertNotIn("test-secret-key", w.extra.get("warmup_error", ""))
        self.assertNotIn("test-secret-key", json.dumps(w.to_dict(), ensure_ascii=False, default=str))
        # The real grounding path still uses the session normally.
        res = g.ground(make_request(image(), "红色方块"))
        self.assertTrue(res.ok)
        self.assertEqual(len(sess.posts), 1)

    def test_warmup_skipped_when_disabled_or_factory_transport(self):
        # Explicit disable.
        sess = FakeSession()
        g = ApiGrounder(
            api_key="test", session=sess, keepalive=True, warmup_connection=False,
            cache_enabled=False, roi_enabled=False,
        )
        w = g.warmup(True)
        self.assertTrue(w.ok)
        self.assertEqual(w.extra.get("warmup"), "disabled")
        self.assertEqual(len(sess.gets), 0)

        # Env disable.
        with mock.patch.dict(os.environ, {"LUOZI_GROUNDER_API_WARMUP": "0"}):
            g2 = ApiGrounder(api_key="test", session=FakeSession(), cache_enabled=False, roi_enabled=False)
        self.assertFalse(g2.warmup_connection)
        self.assertFalse(g2._session.gets)
        self.assertEqual(g2.warmup(True).extra.get("warmup"), "disabled")

        # Factory post_fn without a session stays fully offline (old contract).
        calls, post = make_post()
        g3 = ApiGrounder(api_key="test", post_fn=post)
        w3 = g3.warmup(True)
        self.assertTrue(w3.ok)
        self.assertEqual(w3.extra.get("warmup"), "skipped_injected_transport")
        self.assertEqual(len(calls), 0)


class ApiGrounderEnvConfigTests(_EnvIsolatedTestCase):
    def test_latency_env_defaults_and_explicit_overrides(self):
        _, post = make_post()
        g = ApiGrounder(api_key="test", post_fn=post)
        self.assertTrue(g.keepalive)
        self.assertTrue(g.warmup_connection)
        self.assertTrue(g.cache_enabled)
        self.assertEqual(g.cache_ttl, 8.0)
        self.assertEqual(g.cache_size, 32)
        # v2.1 product default is OFF (real-gallery E2E mis-crop risk; no
        # latency gain in benchmark). Explicit ROI=1 remains opt-in.
        self.assertFalse(g.roi_enabled)

        env_off = {
            "LUOZI_GROUNDER_API_KEEPALIVE": "0",
            "LUOZI_GROUNDER_API_WARMUP": "0",
            "LUOZI_GROUNDER_API_CACHE": "0",
            "LUOZI_GROUNDER_API_CACHE_TTL": "2.5",
            "LUOZI_GROUNDER_API_CACHE_SIZE": "4",
            "LUOZI_GROUNDER_API_ROI": "0",
        }
        with mock.patch.dict(os.environ, env_off):
            g2 = ApiGrounder(api_key="test", post_fn=post)
            self.assertFalse(g2.keepalive)
            self.assertFalse(g2.warmup_connection)
            self.assertFalse(g2.cache_enabled)
            self.assertEqual(g2.cache_ttl, 2.5)
            self.assertEqual(g2.cache_size, 4)
            self.assertFalse(g2.roi_enabled)
            # Explicit constructor args win over env.
            g3 = ApiGrounder(
                api_key="test", post_fn=post, keepalive=True, warmup_connection=True,
                cache_enabled=True, cache_ttl=3.0, cache_size=5, roi_enabled=True,
            )
            self.assertTrue(g3.keepalive)
            self.assertTrue(g3.warmup_connection)
            self.assertTrue(g3.cache_enabled)
            self.assertEqual(g3.cache_ttl, 3.0)
            self.assertEqual(g3.cache_size, 5)
            self.assertTrue(g3.roi_enabled)

        # Bad values fall back to defaults; TTL/size <= 0 disable the cache.
        with mock.patch.dict(
            os.environ,
            {"LUOZI_GROUNDER_API_CACHE_TTL": "not-a-number", "LUOZI_GROUNDER_API_CACHE_SIZE": "oops"},
        ):
            g4 = ApiGrounder(api_key="test", post_fn=post)
            self.assertEqual(g4.cache_ttl, 8.0)
            self.assertEqual(g4.cache_size, 32)
        with mock.patch.dict(os.environ, {"LUOZI_GROUNDER_API_CACHE_TTL": "0"}):
            g5 = ApiGrounder(api_key="test", post_fn=post)
            self.assertFalse(g5.cache_enabled)
        with mock.patch.dict(os.environ, {"LUOZI_GROUNDER_API_CACHE_SIZE": "0"}):
            g6 = ApiGrounder(api_key="test", post_fn=post)
            self.assertFalse(g6.cache_enabled)


class ApiGrounderCacheTests(_EnvIsolatedTestCase):
    def test_cache_hit_returns_independent_copy_with_cached_flag(self):
        calls, post = make_post()
        g = ApiGrounder(
            api_key="test-secret-key", post_fn=post,
            cache_enabled=True, cache_ttl=30.0, cache_size=8, roi_enabled=False,
        )
        img = image()
        r1 = g.ground(make_request(img, "红色方块", request_id="r-1"))
        self.assertTrue(r1.ok)
        self.assertEqual(len(calls), 1)
        self.assertIs(r1.extra.get("cached"), False)
        self.assertAlmostEqual(r1.x, 512.0, places=3)

        r2 = g.ground(make_request(img, "红色方块", request_id="r-2"))
        self.assertTrue(r2.ok)
        self.assertEqual(len(calls), 1)  # no second API call
        self.assertIs(r2.extra.get("cached"), True)
        self.assertEqual(r2.request_id, "r-2")  # trace fields follow this call
        self.assertEqual(r1.request_id, "r-1")
        self.assertEqual(r1.target, "红色方块")
        self.assertAlmostEqual(r2.x, r1.x, places=6)
        self.assertAlmostEqual(r2.y, r1.y, places=6)
        self.assertEqual(r2.bbox, r1.bbox)
        self.assertEqual(r2.raw, r1.raw)
        self.assertEqual(r2.backend, r1.backend)
        self.assertAlmostEqual(r2.confidence, r1.confidence)
        self.assertIn("cache_age_ms", r2.extra)
        self.assertEqual(r2.extra["cache_ttl_s"], 30.0)
        self.assertEqual(r2.extra["cache_original_latency_ms"], r1.latency_ms)
        self.assertGreaterEqual(r2.latency_ms, 0.0)
        self.assertLess(r2.latency_ms, r1.latency_ms + 5.0)  # hit is ~free; sanity only
        # A hit returns a copy: mutating it must not corrupt cached data.
        self.assertIsNot(r1, r2)
        self.assertIsNot(r1.extra, r2.extra)
        r2.extra["mutated"] = True
        r2.extra["roi"]["applied"] = "tampered"
        r3 = g.ground(make_request(img, "红色方块", request_id="r-3"))
        self.assertTrue(r3.extra["cached"])
        self.assertNotIn("mutated", r3.extra)
        self.assertIs(r3.extra["roi"]["applied"], False)
        self.assertEqual(len(calls), 1)
        info = g.cache_info()
        self.assertEqual(info["hits"], 2)
        self.assertEqual(info["misses"], 1)
        self.assertEqual(info["stores"], 1)
        self.assertEqual(info["size"], 1)

        # Applies to ROI results + rich metadata too.
        calls2, post2 = make_post(bbox='{"bbox_2d": [100, 100, 300, 300]}')
        g2 = ApiGrounder(api_key="test", post_fn=post2, cache_enabled=True, cache_ttl=30.0, roi_enabled=True)
        a = g2.ground(make_request(image(), "点击右侧的保存按钮"))
        b = g2.ground(make_request(image(), "点击右侧的保存按钮"))
        self.assertEqual(len(calls2), 1)
        self.assertTrue(a.ok and b.ok)
        self.assertIs(a.extra["cached"], False)
        self.assertIs(b.extra["cached"], True)
        self.assertIs(b.extra["roi"]["applied"], True)
        self.assertEqual(b.extra["roi"]["box_px"], [358, 0, 1024, 640])
        self.assertEqual(b.x, a.x)
        self.assertEqual(b.y, a.y)
        self.assertAlmostEqual(a.x, 491.2, places=3)
        self.assertAlmostEqual(a.y, 128.0, places=3)

    def test_cache_key_includes_image_instruction_and_screen_metadata(self):
        calls, post = make_post()
        g = ApiGrounder(
            api_key="test", post_fn=post, cache_enabled=True, cache_ttl=30.0,
            cache_size=16, roi_enabled=False,
        )
        img = image()

        def n():
            return len(calls)

        a = g.ground(make_request(img, "红色方块"))
        self.assertTrue(a.ok)
        self.assertIs(a.extra["cached"], False)
        self.assertEqual(n(), 1)

        # Same pixels (a freshly decoded, equal image), same everything -> hit.
        b = g.ground(make_request(image(), "红色方块"))
        self.assertTrue(b.extra["cached"])
        self.assertEqual(n(), 1)

        # Different instruction -> miss.
        c = g.ground(make_request(img, "蓝色方块"))
        self.assertIs(c.extra["cached"], False)
        self.assertEqual(n(), 2)

        # Different image content (same size/instruction) -> miss.
        img2 = image()
        Draw(img2).rectangle((500, 300, 620, 380), fill="blue")
        d = g.ground(make_request(img2, "红色方块"))
        self.assertIs(d.extra["cached"], False)
        self.assertEqual(n(), 3)

        # Different screen origin (changes resolved screen) -> miss, repeat -> hit.
        e1 = g.ground(make_request(img, "红色方块", screen_origin=(32, 0)))
        e2 = g.ground(make_request(img, "红色方块", screen_origin=(32, 0)))
        self.assertIs(e1.extra["cached"], False)
        self.assertIs(e2.extra["cached"], True)
        self.assertEqual(n(), 4)

        # Different frame_scale -> miss.
        f1 = g.ground(make_request(img, "红色方块", frame_scale=(2.0, 2.0)))
        self.assertIs(f1.extra["cached"], False)
        self.assertEqual(n(), 5)

        # Explicit screen_size (even when numerically equal to the default) is
        # part of the key -> miss.
        g1 = g.ground(make_request(img, "红色方块", screen_size=(1024, 640)))
        self.assertIs(g1.extra["cached"], False)
        self.assertEqual(n(), 6)

        # request_id alone must NOT be part of the key.
        h = g.ground(make_request(img, "红色方块", request_id="whatever"))
        self.assertTrue(h.extra["cached"])
        self.assertEqual(n(), 6)

    def test_cache_ttl_expiry_uses_clock(self):
        calls, post = make_post()
        now = {"t": 1000.0}
        g = ApiGrounder(
            api_key="test", post_fn=post, cache_enabled=True, cache_ttl=5.0,
            cache_size=8, roi_enabled=False, clock=lambda: now["t"],
        )
        img = image()
        r1 = g.ground(make_request(img, "红色方块"))
        self.assertEqual(len(calls), 1)
        now["t"] += 4.9  # inside TTL
        r2 = g.ground(make_request(img, "红色方块"))
        self.assertIs(r2.extra["cached"], True)
        self.assertEqual(len(calls), 1)
        self.assertAlmostEqual(r2.extra["cache_age_ms"], 4900.0, places=1)
        now["t"] += 0.2  # age 5.1s > ttl 5.0s -> expired
        r3 = g.ground(make_request(img, "红色方块"))
        self.assertIs(r3.extra["cached"], False)
        self.assertEqual(len(calls), 2)
        # The expired entry was dropped and replaced by the fresh one.
        now["t"] += 1.0
        r4 = g.ground(make_request(img, "红色方块"))
        self.assertIs(r4.extra["cached"], True)
        self.assertEqual(len(calls), 2)
        info = g.cache_info()
        self.assertEqual(info["hits"], 2)
        self.assertEqual(info["misses"], 2)
        self.assertEqual(info["stores"], 2)
        self.assertEqual(info["size"], 1)

    def test_cache_does_not_store_failures(self):
        responses = [
            FakeResp(status=500, text="upstream busy"),
            FakeResp(content="I could not find any match in this screenshot."),
            FakeResp(content=DEFAULT_BBOX),
        ]
        calls, post = make_post(responses=responses)
        g = ApiGrounder(
            api_key="test", post_fn=post, cache_enabled=True, cache_ttl=30.0,
            cache_size=8, roi_enabled=False,
        )
        img = image()
        r1 = g.ground(make_request(img, "红色方块"))
        self.assertFalse(r1.ok)
        self.assertEqual(len(calls), 1)
        self.assertIs(r1.extra.get("cached"), False)
        self.assertEqual(g.cache_info()["stores"], 0)

        r2 = g.ground(make_request(img, "红色方块"))
        self.assertFalse(r2.ok)
        self.assertEqual(len(calls), 2)  # failure was not cached
        self.assertEqual(g.cache_info()["stores"], 0)

        r3 = g.ground(make_request(img, "红色方块"))
        self.assertTrue(r3.ok)
        self.assertEqual(len(calls), 3)  # success attempted only now
        self.assertIs(r3.extra.get("cached"), False)
        self.assertEqual(g.cache_info()["stores"], 1)
        self.assertEqual(g.cache_info()["size"], 1)

        r4 = g.ground(make_request(img, "红色方块"))
        self.assertTrue(r4.ok)
        self.assertIs(r4.extra.get("cached"), True)
        self.assertEqual(len(calls), 3)  # ok result is what gets cached

    def test_cache_lru_evicts_least_recently_used(self):
        calls, post = make_post()
        g = ApiGrounder(
            api_key="test", post_fn=post, cache_enabled=True, cache_ttl=60.0,
            cache_size=2, roi_enabled=False,
        )
        img = image()
        g.ground(make_request(img, "目标A"))
        g.ground(make_request(img, "目标B"))
        self.assertEqual(len(calls), 2)
        # Touch A so B becomes the least-recently-used entry.
        hit_a = g.ground(make_request(img, "目标A"))
        self.assertIs(hit_a.extra["cached"], True)
        self.assertEqual(len(calls), 2)
        g.ground(make_request(img, "目标C"))
        self.assertEqual(len(calls), 3)  # C is a miss and must evict B, not A
        info = g.cache_info()
        self.assertEqual(info["size"], 2)
        self.assertEqual(info["evictions"], 1)
        hit_a2 = g.ground(make_request(img, "目标A"))
        self.assertIs(hit_a2.extra["cached"], True)
        self.assertEqual(len(calls), 3)  # A survived the eviction
        miss_b = g.ground(make_request(img, "目标B"))
        self.assertIs(miss_b.extra["cached"], False)
        self.assertEqual(len(calls), 4)  # B was the LRU entry and got evicted
        info = g.cache_info()
        self.assertEqual(info["size"], 2)
        self.assertEqual(info["evictions"], 2)

    def test_cache_can_be_disabled_by_arg_or_env(self):
        calls, post = make_post()
        g = ApiGrounder(api_key="test", post_fn=post, cache_enabled=False, roi_enabled=False)
        img = image()
        a = g.ground(make_request(img, "红色方块"))
        b = g.ground(make_request(img, "红色方块"))
        self.assertTrue(a.ok and b.ok)
        self.assertEqual(len(calls), 2)
        self.assertIs(a.extra["cached"], False)
        self.assertIs(b.extra["cached"], False)
        self.assertFalse(g.cache_info()["enabled"])

        with mock.patch.dict(os.environ, {"LUOZI_GROUNDER_API_CACHE": "0"}):
            g2 = ApiGrounder(api_key="test", post_fn=post, roi_enabled=False)
            self.assertFalse(g2.cache_enabled)
            c = g2.ground(make_request(img, "红色方块"))
            d = g2.ground(make_request(img, "红色方块"))
            self.assertEqual(len(calls), 4)
            self.assertIs(c.extra["cached"], False)
            self.assertIs(d.extra["cached"], False)


class RoiDerivationTests(unittest.TestCase):
    def test_derive_roi_cues_for_chinese_and_english(self):
        cases = [
            ("点击左侧的保存按钮", "left", None, None),
            ("点击右边的发送按钮", "right", None, None),
            ("点击屏幕顶部的搜索框", None, "top", None),
            ("点击底部导航栏的首页", None, "bottom", None),
            ("点击中间的按钮", "center", None, None),
            ("点击上方中间的通知", "center", "top", None),
            ("点击中间偏下的输入框", "center", "bottom", None),
            ("点击右上角的关闭按钮", "right", "top", "top_right"),
            ("点击左下角的开始菜单", "left", "bottom", "bottom_left"),
            ("点击左上角的头像", "left", "top", "top_left"),
            ("点击右下角的按钮", "right", "bottom", "bottom_right"),
            ("click the top-left corner button", "left", "top", "top_left"),
            ("click the bottom right button", "right", "bottom", "bottom_right"),
            ("click the upper left icon", "left", "top", "top_left"),
            ("click the left sidebar item", "left", None, None),
            ("click the search box at the top", None, "top", None),
            ("click the center button", "center", None, None),
            ("click the button in the middle", "center", None, None),
            ("click the button on the right side", "right", None, None),
            ("the button at the bottom of the dialog", None, "bottom", None),
            ("click the vertically centered button", None, "center", None),
            ("点击垂直居中的按钮", None, "center", None),
            ("点击导航栏中间的那个", "center", None, None),
            ("点击顶部导航栏中间的那个", "center", "top", None),
            ("点击右侧上方按钮", "right", "top", None),
            ("点击中间偏上的搜索框", "center", "top", None),
            ("点击屏幕中心的按钮", "center", None, None),
            ("点击中心的按钮", "center", None, None),
            ("点击页面中心的搜索框", "center", None, None),
            ("将图标放在正中心", "center", None, None),
            ("click the center of the top bar", "center", "top", None),
            ("click the settings icon in the center", "center", None, None),
            ("点击个人中心右上角的设置图标", "right", "top", "top_right"),
            ("点击数据中心右上角的排序按钮", "right", "top", "top_right"),
            ("click the user center icon at the top right", "right", "top", "top_right"),
            ("点击右上角偏左一点的按钮", None, None, None),  # contradictory -> full frame
            ("点击左上角的按钮，不要点右下角", None, None, None),
            ("点击左边或右边的按钮", None, None, None),
            ("click the left or right button", None, None, None),
            ("click the top or bottom button", None, None, None),
            ("点击顶部和底部的按钮", None, None, None),
        ]
        for text, ex, ey, eq in cases:
            with self.subTest(text=text):
                spec = derive_roi(text)
                if ex is None and ey is None and eq is None:
                    # Truly non-spatial or ambiguous: no ROI at all.
                    self.assertIsNone(spec)
                    continue
                self.assertIsInstance(spec, RoiSpec)
                self.assertEqual(spec.x, ex)
                self.assertEqual(spec.y, ey)
                self.assertEqual(spec.quadrant, eq)
                x0, y0, x1, y1 = spec.rect
                # Safety invariants: inside the frame, each axis >= half,
                # total area >= ~half of the frame.
                self.assertGreaterEqual(x0, 0.0)
                self.assertGreaterEqual(y0, 0.0)
                self.assertLessEqual(x1, 1.0)
                self.assertLessEqual(y1, 1.0)
                self.assertGreaterEqual(x1 - x0, 0.5 - 1e-9)
                self.assertGreaterEqual(y1 - y0, 0.5 - 1e-9)
                self.assertGreaterEqual((x1 - x0) * (y1 - y0), 0.5 - 1e-9)
                self.assertTrue(spec.hits)
                if ex == "left":
                    self.assertLessEqual(x0, 0.01)
                    self.assertGreaterEqual(x1, 0.5)  # covers the whole left half + margin
                    self.assertLessEqual(x1, 0.75)
                elif ex == "right":
                    self.assertGreaterEqual(x1, 0.99)
                    self.assertLessEqual(x0, 0.5)
                    self.assertGreaterEqual(x0, 0.25)
                elif ex == "center":
                    self.assertLessEqual(x0, 0.2)
                    self.assertGreaterEqual(x1, 0.8)
                if ey == "top":
                    self.assertLessEqual(y0, 0.01)
                    self.assertGreaterEqual(y1, 0.5)
                    self.assertLessEqual(y1, 0.75)
                elif ey == "bottom":
                    self.assertGreaterEqual(y1, 0.99)
                    self.assertLessEqual(y0, 0.5)
                    self.assertGreaterEqual(y0, 0.25)
                elif ey == "center":
                    self.assertLessEqual(y0, 0.2)
                    self.assertGreaterEqual(y1, 0.8)

    def test_derive_roi_none_without_spatial_cues_or_action_words(self):
        for text in [
            "",
            "   ",
            "点击保存按钮",
            "click the submit button",
            "点击下载按钮",          # 下载 is not "down"
            "点击上传按钮",          # 上传 is not "up"
            "点击下一步",            # 下一步 is a button label, not "bottom"
            "点击上一个",
            "点击上一个按钮",
            "click the next button",
            "right-click the desktop icon",  # right-click action, not right side
            "点击右键菜单中的刷新",
            "点击左键",
            "按鼠标右键",
            "点击更多选项",
            "click the settings icon",
            "click the OK button",
            # "中心"/"center" as a compound noun is a place, not a position.
            "点击用户中心的头像",
            "点击个人中心的设置按钮",
            "点击控制中心的 WiFi 图标",
            "点击帮助中心",
            "点击设置中心的返回按钮",
            "点击安全中心的隐私选项",
            "click the user center icon",
            "open the control center",
            "click the notification center button",
            "click the help center link",
            "go to the account center page",
            "click the personal center icon",
            "open the medical center page",
            # "中间"/"中央" inside non-positional compounds are not positions.
            "点击中间件配置",
            "点击中央处理器状态",
        ]:
            with self.subTest(text=text):
                self.assertIsNone(derive_roi(text))

    def test_roi_rect_is_conservative_and_contains_its_cue_region(self):
        cases = [
            ("点击左侧的保存按钮", lambda r: r[0] == 0.0 and r[2] >= 0.6),
            ("点击右侧的保存按钮", lambda r: r[2] == 1.0 and r[0] <= 0.4),
            ("点击顶部的搜索框", lambda r: r[1] == 0.0 and r[3] >= 0.6),
            ("点击底部的按钮", lambda r: r[3] == 1.0 and r[1] <= 0.4),
            # Quadrant ROIs contain the full quadrant plus a safety margin.
            ("点击左上角的按钮", lambda r: r[0] == 0.0 and r[1] == 0.0 and r[2] >= 0.7 and r[3] >= 0.7),
            ("点击右上角的按钮", lambda r: r[2] == 1.0 and r[1] == 0.0 and r[0] <= 0.3 and r[3] >= 0.7),
            ("点击左下角的按钮", lambda r: r[0] == 0.0 and r[3] == 1.0 and r[2] >= 0.7 and r[1] <= 0.3),
            ("点击右下角的按钮", lambda r: r[2] == 1.0 and r[3] == 1.0 and r[0] <= 0.3 and r[1] <= 0.3),
        ]
        for text, check in cases:
            with self.subTest(text=text):
                spec = derive_roi(text)
                self.assertIsNotNone(spec)
                self.assertTrue(check(spec.rect), f"{text}: {spec.rect}")
        # "中间" keeps the full height on purpose: "导航栏中间的那个" must not
        # be cut off vertically just because the target says "middle".
        self.assertEqual(derive_roi("点击导航栏中间的那个").rect, (0.15, 0.0, 0.85, 1.0))

    def test_roi_box_px(self):
        self.assertEqual(roi_box_px((0.0, 0.0, 0.5, 0.5), 1024, 640), (0, 0, 512, 320))
        self.assertEqual(roi_box_px((0.5, 0.5, 1.0, 1.0), 1024, 640), (512, 320, 1024, 640))
        self.assertEqual(roi_box_px((0.0, 0.0, 0.65, 1.0), 1024, 640), (0, 0, 666, 640))
        # Tiny frames still yield a valid non-empty box.
        bx0, by0, bx1, by1 = roi_box_px((0.0, 0.0, 0.65, 0.65), 2, 2)
        self.assertTrue(0 <= bx0 < bx1 <= 2 and 0 <= by0 < by1 <= 2)


class ApiGrounderRoiTests(_EnvIsolatedTestCase):
    def test_roi_crops_upload_and_maps_result_to_full_screen(self):
        calls, post = make_post(bbox='{"bbox_2d": [100, 100, 300, 300]}')
        g = ApiGrounder(api_key="test", post_fn=post, cache_enabled=False, roi_enabled=True)
        res = g.ground(make_request(image(), "点击左侧的红色按钮"))
        self.assertTrue(res.ok)
        self.assertEqual(len(calls), 1)
        # The model only saw the left 65% crop (0..666 of 1024 px).
        self.assertEqual(upload_dimensions(calls[0]["payload"]), (666, 640))
        self.assertIn("点击左侧的红色按钮", calls[0]["payload"]["messages"][0]["content"][1]["text"])
        # bbox [100,100,300,300] within the 666x640 crop -> full-screen px.
        self.assertAlmostEqual(res.x, 133.2, places=3)
        self.assertAlmostEqual(res.y, 128.0, places=3)
        self.assertAlmostEqual(res.bbox[0], 66.6, places=3)
        self.assertAlmostEqual(res.bbox[1], 64.0, places=3)
        self.assertAlmostEqual(res.bbox[2], 199.8, places=3)
        self.assertAlmostEqual(res.bbox[3], 192.0, places=3)
        self.assertEqual(res.extra["original_frame"], [1024, 640])
        self.assertEqual(res.extra["base_frame"], [1024, 640])
        self.assertEqual(res.extra["resized_frame"], [666, 640])
        self.assertEqual(res.extra["upload_frame"], [666, 640])
        roi = res.extra["roi"]
        self.assertTrue(roi["enabled"])
        self.assertTrue(roi["requested"])
        self.assertTrue(roi["applied"])
        self.assertFalse(roi["fallback_full"])
        self.assertEqual(roi["hits"], ["x:left"])
        self.assertEqual(roi["rect_norm"], [0.0, 0.0, 0.65, 1.0])
        self.assertEqual(roi["box_px"], [0, 0, 666, 640])
        self.assertEqual(roi["upload_frame"], [666, 640])
        self.assertEqual([a["scope"] for a in res.extra["attempts"]], ["roi"])
        self.assertTrue(res.extra["attempts"][0]["ok"])
        self.assertIs(res.extra["cached"], False)
        self.assertAlmostEqual(res.confidence, 0.85)

    def test_roi_quadrant_offset_maps_back_to_full_screen(self):
        calls, post = make_post(bbox='{"bbox_2d": [200, 200, 600, 600]}')
        g = ApiGrounder(api_key="test", post_fn=post, cache_enabled=False, roi_enabled=True)
        res = g.ground(make_request(image(), "点击右上角的关闭按钮"))
        self.assertTrue(res.ok)
        self.assertEqual(len(calls), 1)
        # top-right quadrant ROI: x 299..1024, y 0..453 of the 1024x640 frame.
        self.assertEqual(upload_dimensions(calls[0]["payload"]), (725, 453))
        roi = res.extra["roi"]
        self.assertEqual(roi["hits"], ["quadrant:top_right"])
        self.assertEqual(roi["box_px"], [299, 0, 1024, 453])
        self.assertTrue(roi["applied"])
        cx0, cy0 = roi["rect_norm"][0], roi["rect_norm"][1]
        self.assertAlmostEqual(cx0, 0.29254, delta=0.002)
        self.assertAlmostEqual(cy0, 0.0, places=6)
        # Crop-local bbox [200..600] -> base (444..734, 90.6..271.8) -> screen.
        self.assertAlmostEqual(res.x, 589.0, places=3)
        self.assertAlmostEqual(res.y, 181.2, places=3)
        self.assertAlmostEqual(res.bbox[0], 444.0, places=3)
        self.assertAlmostEqual(res.bbox[1], 90.6, places=3)
        self.assertAlmostEqual(res.bbox[2], 734.0, places=3)
        self.assertAlmostEqual(res.bbox[3], 271.8, places=3)

    def test_roi_maps_back_when_full_frame_was_downscaled(self):
        calls, post = make_post(bbox='{"bbox_2d": [200, 200, 600, 600]}')
        g = ApiGrounder(api_key="test", post_fn=post, max_width=1024, cache_enabled=False, roi_enabled=True)
        # Native 2560x1600 screenshot, base frame downscaled to 1024x640 (2.5x).
        res = g.ground(make_request(image(2560, 1600), "点击右侧的按钮"))
        self.assertTrue(res.ok)
        self.assertEqual(len(calls), 1)
        self.assertEqual(upload_dimensions(calls[0]["payload"]), (666, 640))
        roi = res.extra["roi"]
        self.assertEqual(roi["box_px"], [358, 0, 1024, 640])
        self.assertEqual(res.extra["original_frame"], [2560, 1600])
        self.assertEqual(res.extra["base_frame"], [1024, 640])
        self.assertEqual(res.extra["resized_frame"], [666, 640])
        self.assertEqual(res.extra["upload_frame"], [666, 640])
        self.assertEqual(res.extra["frame_scale"], [2.5, 2.5])
        # base (424.6..557.8, 64..192) * 2.5 -> screen (1061.5..1394.5, 160..480)
        self.assertAlmostEqual(res.x, 1561.0, places=3)
        self.assertAlmostEqual(res.y, 640.0, places=3)
        self.assertAlmostEqual(res.bbox[0], 1228.0, places=3)
        self.assertAlmostEqual(res.bbox[1], 320.0, places=3)
        self.assertAlmostEqual(res.bbox[2], 1894.0, places=3)
        self.assertAlmostEqual(res.bbox[3], 960.0, places=3)

    def test_roi_failure_falls_back_to_full_frame_once(self):
        modes = {
            "null_target": lambda: FakeResp(content='{"bbox_2d": null}'),
            "parse_failure": lambda: FakeResp(content="I cannot find that element."),
            "http_500": lambda: FakeResp(status=500, text="upstream busy"),
            "network_timeout": lambda: TimeoutError("read timed out"),
        }
        for mode, first_reply in modes.items():
            with self.subTest(mode=mode):
                calls, post = make_post(
                    responses=lambda idx, payload, _reply=first_reply: (
                        _reply() if idx == 0 else FakeResp(content=DEFAULT_BBOX)
                    )
                )
                g = ApiGrounder(api_key="test", post_fn=post, cache_enabled=True, roi_enabled=True)
                res = g.ground(make_request(image(), "点击右上角的保存按钮"))
                self.assertTrue(res.ok)
                # Exactly one ROI attempt + one full-frame retry.
                self.assertEqual(len(calls), 2)
                self.assertEqual(upload_dimensions(calls[0]["payload"]), (725, 453))
                self.assertEqual(upload_dimensions(calls[1]["payload"]), (1024, 640))
                # Full-frame mapping of [250,250,750,750] on 1024x640.
                self.assertAlmostEqual(res.x, 512.0, places=3)
                self.assertAlmostEqual(res.y, 320.0, places=3)
                roi = res.extra["roi"]
                self.assertTrue(roi["requested"])
                self.assertFalse(roi["applied"])
                self.assertTrue(roi["fallback_full"])
                self.assertEqual(roi["box_px"], [299, 0, 1024, 453])
                reason = roi.get("fallback_reason") or ""
                if mode in ("null_target", "parse_failure"):
                    self.assertIn("parse failed", reason)
                elif mode == "http_500":
                    self.assertIn("500", reason)
                else:
                    self.assertIn("TimeoutError", reason)
                attempts = res.extra["attempts"]
                self.assertEqual([a["scope"] for a in attempts], ["roi", "full"])
                self.assertIs(attempts[0]["ok"], False)
                self.assertIs(attempts[1]["ok"], True)
                self.assertTrue(attempts[0]["error"])
                self.assertIs(res.extra["cached"], False)
                # A successful fallback result is still cacheable.
                again = g.ground(make_request(image(), "点击右上角的保存按钮"))
                self.assertTrue(again.ok)
                self.assertIs(again.extra["cached"], True)
                self.assertEqual(len(calls), 2)

    def test_roi_and_full_frame_failure_is_not_cached(self):
        calls, post = make_post(
            responses=[FakeResp(content='{"bbox_2d": null}'), FakeResp(status=503, text="unavailable")]
        )
        g = ApiGrounder(api_key="test", post_fn=post, cache_enabled=True, roi_enabled=True)
        img = image()
        r1 = g.ground(make_request(img, "点击右下角的保存按钮"))
        self.assertFalse(r1.ok)
        self.assertEqual(len(calls), 2)
        self.assertIn("503", r1.error or "")
        self.assertEqual([a["scope"] for a in r1.extra["attempts"]], ["roi", "full"])
        self.assertFalse(r1.extra["attempts"][0]["ok"])
        self.assertFalse(r1.extra["attempts"][1]["ok"])
        self.assertTrue(r1.extra["roi"]["fallback_full"])
        self.assertFalse(r1.extra["roi"]["applied"])
        self.assertIs(r1.extra["cached"], False)
        self.assertEqual(g.cache_info()["stores"], 0)
        self.assertEqual(g.cache_info()["size"], 0)
        # Both failed -> nothing cached -> retried on the next call.
        r2 = g.ground(make_request(img, "点击右下角的保存按钮"))
        self.assertFalse(r2.ok)
        self.assertEqual(len(calls), 4)

    def test_roi_can_be_disabled_by_arg_or_env(self):
        for via in ("arg", "env"):
            with self.subTest(via=via):
                calls, post = make_post()
                if via == "arg":
                    g = ApiGrounder(api_key="test", post_fn=post, roi_enabled=False, cache_enabled=False)
                else:
                    with mock.patch.dict(os.environ, {"LUOZI_GROUNDER_API_ROI": "0"}):
                        g = ApiGrounder(api_key="test", post_fn=post, cache_enabled=False)
                res = g.ground(make_request(image(), "点击左侧的保存按钮"))
                self.assertTrue(res.ok)
                self.assertEqual(len(calls), 1)
                self.assertEqual(upload_dimensions(calls[0]["payload"]), (1024, 640))
                self.assertAlmostEqual(res.x, 512.0, places=3)
                self.assertAlmostEqual(res.y, 320.0, places=3)
                roi = res.extra["roi"]
                self.assertIs(roi["enabled"], False)
                self.assertIs(roi["requested"], False)
                self.assertIs(roi["applied"], False)
                self.assertIs(roi["fallback_full"], False)
                self.assertEqual([a["scope"] for a in res.extra["attempts"]], ["full"])

    def test_roi_keeps_omni_flags_and_model_configuration(self):
        calls, post = make_post(bbox='{"bbox_2d": [100, 100, 300, 300]}')
        g = ApiGrounder(
            api_key="test", model="qwen3.8-omni-flash", post_fn=post,
            cache_enabled=False, roi_enabled=True, default_confidence=0.7,
        )
        res = g.ground(make_request(image(), "点击右上角的保存按钮"))
        self.assertTrue(res.ok)
        self.assertEqual(res.backend, "api:qwen3.8-omni-flash")
        self.assertEqual(res.extra["model"], "qwen3.8-omni-flash")
        payload = calls[0]["payload"]
        self.assertEqual(payload["model"], "qwen3.8-omni-flash")
        self.assertIs(payload.get("enable_thinking"), False)
        self.assertEqual(payload.get("reasoning_effort"), "none")
        self.assertAlmostEqual(res.confidence, 0.7)
        self.assertEqual(res.extra["confidence_source"], "api_default_heuristic")
        self.assertEqual(upload_dimensions(payload), (725, 453))

    def test_roi_and_cache_error_paths_redact_api_key(self):
        # ROI 401 -> full retry 401: neither error nor attempts may leak the key.
        calls, post = make_post(
            responses=lambda idx, payload: FakeResp(
                status=401, text='{"error":"Invalid API key test-secret-key"}'
            )
        )
        g = ApiGrounder(api_key="test-secret-key", post_fn=post, cache_enabled=True, roi_enabled=True)
        res = g.ground(make_request(image(), "点击右上角的保存按钮"))
        self.assertFalse(res.ok)
        self.assertEqual(len(calls), 2)
        self.assertIn("401", res.error or "")
        blob = json.dumps(
            {"error": res.error, "extra": res.extra, "raw": res.raw},
            ensure_ascii=False, default=str,
        )
        self.assertNotIn("test-secret-key", blob)
        self.assertNotIn("test-secret-key", res.error or "")

        # Successful ROI result + its cached replay keep the key out of every
        # returned field as well (the key only travels in the Authorization header).
        calls2, post2 = make_post(bbox='{"bbox_2d": [250, 250, 750, 750]}')
        g2 = ApiGrounder(api_key="test-secret-key", post_fn=post2, cache_enabled=True, roi_enabled=True)
        a = g2.ground(make_request(image(), "点击右上角的保存按钮"))
        b = g2.ground(make_request(image(), "点击右上角的保存按钮"))
        self.assertTrue(a.ok and b.ok)
        self.assertIs(b.extra["cached"], True)
        blob2 = json.dumps({"a": a.to_dict(), "b": b.to_dict()}, ensure_ascii=False, default=str)
        self.assertNotIn("test-secret-key", blob2)
        self.assertNotIn("test-secret-key", json.dumps(calls2[0]["payload"], ensure_ascii=False, default=str))


if __name__ == "__main__":
    unittest.main()

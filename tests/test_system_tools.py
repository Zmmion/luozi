# -*- coding: utf-8 -*-
"""Tests for system_tools (v0.6 structured Windows tools).

Every OS / UIA / clipboard / browser interaction is mocked: these tests never
enumerate a real window, never read a real clipboard, never touch UI Automation
and never open a browser.  They are safe to run on a headless or locked session.
"""

from __future__ import annotations

import ctypes
import json
import os
import sys
import threading
import time
import types
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import system_tools as st


# --------------------------------------------------------------------------- #
# Fakes
# --------------------------------------------------------------------------- #

def make_window(
    hwnd: int,
    title: str,
    pid: int = 1000,
    *,
    visible: bool = True,
    tool: bool = False,
    iconic: bool = False,
    bounds: dict | None = None,
) -> dict:
    return {
        "hwnd": int(hwnd),
        "title": title,
        "pid": int(pid),
        "visible": bool(visible),
        "tool": bool(tool),
        "iconic": bool(iconic),
        "bounds": dict(bounds) if bounds is not None else {"x": 10, "y": 20, "width": 300, "height": 200},
    }


class FakeWinApi:
    """In-memory stand-in for ``_CtypesWinApi`` (no ctypes, no Win32 calls)."""

    def __init__(self, windows=(), foreground: int | None = None):
        self.windows = {int(w["hwnd"]): dict(w) for w in windows}
        self.order = [int(w["hwnd"]) for w in windows]
        self.foreground = 0 if foreground is None else int(foreground)
        self.calls: list[tuple] = []
        self.enum_error: BaseException | None = None
        self.set_works = True
        self.force_works = False

    # helpers used by tests
    def call_names(self) -> list[str]:
        return [call[0] for call in self.calls]

    def _win(self, hwnd):
        return self.windows.get(int(hwnd))

    def enum_top_windows(self):
        self.calls.append(("enum_top_windows",))
        if self.enum_error is not None:
            raise self.enum_error
        return list(self.order)

    def foreground_hwnd(self):
        self.calls.append(("foreground_hwnd",))
        return self.foreground

    def is_window_visible(self, hwnd):
        window = self._win(hwnd)
        return bool(window and window["visible"])

    def is_window(self, hwnd):
        return int(hwnd) in self.windows

    def is_iconic(self, hwnd):
        window = self._win(hwnd)
        return bool(window and window["iconic"])

    def window_title(self, hwnd):
        window = self._win(hwnd)
        return window["title"] if window else ""

    def window_pid(self, hwnd):
        window = self._win(hwnd)
        return window["pid"] if window else 0

    def window_bounds(self, hwnd):
        window = self._win(hwnd)
        return dict(window["bounds"]) if window else dict(st._EMPTY_BOUNDS)

    def is_tool_window(self, hwnd):
        window = self._win(hwnd)
        return bool(window and window["tool"])

    def show_window(self, hwnd, cmd):
        self.calls.append(("show_window", int(hwnd), int(cmd)))
        window = self._win(hwnd)
        if window is not None and int(cmd) == st.SW_RESTORE:
            window["iconic"] = False
            return True
        return window is not None

    def bring_window_to_top(self, hwnd):
        self.calls.append(("bring_window_to_top", int(hwnd)))
        return True

    def set_foreground_window(self, hwnd):
        self.calls.append(("set_foreground_window", int(hwnd)))
        if self.set_works and int(hwnd) in self.windows:
            self.foreground = int(hwnd)
            return True
        return False

    def force_foreground(self, hwnd):
        self.calls.append(("force_foreground", int(hwnd)))
        if self.force_works and int(hwnd) in self.windows:
            self.foreground = int(hwnd)
            return True
        return False


class FakePyperclip:
    def __init__(self, text="", paste_exc=None, copy_exc=None):
        self.text = text
        self.paste_exc = paste_exc
        self.copy_exc = copy_exc
        self.copied: list[str] = []
        self.paste_calls = 0

    def paste(self):
        self.paste_calls += 1
        if self.paste_exc is not None:
            raise self.paste_exc
        return self.text

    def copy(self, text):
        if self.copy_exc is not None:
            raise self.copy_exc
        self.copied.append(text)
        self.text = text


class FakePatternId:
    ValuePattern = 10002
    TextPattern = 10014
    LegacyIAccessiblePattern = 10018


class FakeValuePattern:
    def __init__(self, value):
        self.Value = value


class FakeTextRange:
    def __init__(self, text):
        self._text = text

    def GetText(self, maxLength=-1):
        if maxLength is None or int(maxLength) < 0:
            return self._text
        return self._text[: int(maxLength)]


class FakeTextPattern:
    def __init__(self, text):
        self.DocumentRange = FakeTextRange(text)


class FakeControl:
    """Minimal UIA control: Name / IsPassword / ValuePattern / TextPattern / Legacy."""

    def __init__(
        self,
        name: str = "",
        control_type: str = "PaneControl",
        *,
        value=None,
        text=None,
        legacy=None,
        password: bool = False,
        children=None,
    ):
        self._name = name
        self.ControlTypeName = control_type
        self._value = value
        self._text = text
        self._legacy = legacy
        self._password = password
        self._children = list(children or [])
        self.reads: list[str] = []

    @property
    def Name(self):
        self.reads.append("Name")
        return self._name

    @property
    def IsPassword(self):
        self.reads.append("IsPassword")
        return self._password

    def GetPattern(self, pattern_id):
        self.reads.append("GetPattern")
        if pattern_id == FakePatternId.ValuePattern and self._value is not None:
            return FakeValuePattern(self._value)
        if pattern_id == FakePatternId.TextPattern and self._text is not None:
            return FakeTextPattern(self._text)
        if pattern_id == FakePatternId.LegacyIAccessiblePattern and self._legacy is not None:
            return FakeValuePattern(self._legacy)
        return None


class SneakyControl(FakeControl):
    """IsPassword raises: extraction must fail closed and skip the subtree."""

    @property
    def IsPassword(self):
        self.reads.append("IsPassword")
        raise RuntimeError("IsPassword unavailable")


class BrokenControl(FakeControl):
    """Name and GetPattern raise: extraction must keep walking other controls."""

    @property
    def Name(self):
        self.reads.append("Name")
        raise RuntimeError("Name unavailable")

    def GetPattern(self, pattern_id):
        self.reads.append("GetPattern")
        raise RuntimeError("GetPattern unavailable")


class FakeUia:
    """Fake ``uiautomation`` module used by ``_uia_extract``/worker tests."""

    PatternId = FakePatternId

    def __init__(self, root=None, roots=None, *, block_event=None, started_event=None):
        self.root = root
        self.roots = dict(roots or {})
        self.block_event = block_event
        self.started_event = started_event
        self.walk_error_after: int | None = None
        self.calls: list[tuple] = []
        self.walk_calls: list[dict] = []
        self.init_calls = 0
        self.uninit_calls = 0
        self.timeout_values: list[float] = []

    def ControlFromHandle(self, hwnd):
        self.calls.append(("ControlFromHandle", int(hwnd)))
        if self.started_event is not None:
            self.started_event.set()
        if self.block_event is not None:
            self.block_event.wait(5.0)
        if int(hwnd) in self.roots:
            return self.roots[int(hwnd)]
        return self.root

    def InitializeUIAutomationInCurrentThread(self):
        self.init_calls += 1

    def UninitializeUIAutomationInCurrentThread(self):
        self.uninit_calls += 1

    def SetGlobalSearchTimeout(self, seconds):
        self.timeout_values.append(seconds)

    def WalkControl(self, root, includeTop=False, maxDepth=0xFFFFFFFF):
        self.walk_calls.append({"includeTop": includeTop, "maxDepth": maxDepth})
        counter = [0]

        def _walk(children, depth):
            for child in children:
                if self.walk_error_after is not None and counter[0] >= self.walk_error_after:
                    raise RuntimeError("UIA provider crashed")
                counter[0] += 1
                yield child, depth
                yield from _walk(child._children, depth + 1)

        yield from _walk(root._children, 1)


@contextmanager
def use_uia(fake_uia):
    with mock.patch.dict(st._UIA_CACHE, {"module": fake_uia, "attempted": True, "error": ""}):
        yield fake_uia


@contextmanager
def use_win_api(api):
    with mock.patch.object(st, "_WIN_API", api):
        yield api


@contextmanager
def use_pyperclip(fake):
    with mock.patch.dict(sys.modules, {"pyperclip": fake}):
        yield fake


class _WorkerTestCase(unittest.TestCase):
    """Stops the module-level UIA worker after every test."""

    def setUp(self):
        st._stop_uia_worker(0.5)
        self.addCleanup(st._stop_uia_worker, 1.0)


# --------------------------------------------------------------------------- #
# Schemas
# --------------------------------------------------------------------------- #

class ToolSchemaTests(unittest.TestCase):
    def test_tool_names_exact_and_ordered(self):
        names = [tool["function"]["name"] for tool in st.STRUCTURED_TOOLS]
        self.assertEqual(
            names,
            ["get_windows", "focus_window", "read_clipboard", "write_clipboard", "read_window", "open_url"],
        )
        self.assertEqual(tuple(names), st.TOOL_NAMES)

    def test_schema_shape_is_openai_function_format(self):
        self.assertIsInstance(st.STRUCTURED_TOOLS, list)
        self.assertEqual(len(st.STRUCTURED_TOOLS), 6)
        for tool in st.STRUCTURED_TOOLS:
            self.assertEqual(set(tool.keys()), {"type", "function"})
            self.assertEqual(tool["type"], "function")
            fn = tool["function"]
            self.assertTrue(isinstance(fn["name"], str) and fn["name"])
            self.assertTrue(isinstance(fn["description"], str) and len(fn["description"]) > 10)
            params = fn["parameters"]
            self.assertEqual(params["type"], "object")
            self.assertIsInstance(params["properties"], dict)
            self.assertIs(params["additionalProperties"], False)
            for required in params.get("required", []):
                self.assertIn(required, params["properties"])
            # descriptions should be Chinese-friendly for the local model
            self.assertTrue(any("\u4e00" <= ch <= "\u9fff" for ch in fn["description"]))

    def test_required_arguments(self):
        by_name = {tool["function"]["name"]: tool["function"] for tool in st.STRUCTURED_TOOLS}
        self.assertEqual(by_name["focus_window"]["parameters"]["required"], ["target"])
        self.assertEqual(by_name["write_clipboard"]["parameters"]["required"], ["text"])
        self.assertEqual(by_name["open_url"]["parameters"]["required"], ["url"])
        self.assertNotIn("required", by_name["get_windows"]["parameters"])
        self.assertNotIn("required", by_name["read_clipboard"]["parameters"])
        # read_window target is optional (None = foreground window)
        self.assertNotIn("target", by_name["read_window"]["parameters"].get("required", []))
        self.assertIn("target", by_name["read_window"]["parameters"]["properties"])
        self.assertIn("max_chars", by_name["read_window"]["parameters"]["properties"])

    def test_parameter_types_and_limits(self):
        by_name = {tool["function"]["name"]: tool["function"] for tool in st.STRUCTURED_TOOLS}
        include_own = by_name["get_windows"]["parameters"]["properties"]["include_own"]
        self.assertEqual(include_own["type"], "boolean")
        self.assertIs(include_own["default"], True)
        self.assertEqual(
            {item["type"] for item in by_name["focus_window"]["parameters"]["properties"]["target"]["anyOf"]},
            {"string", "integer"},
        )
        max_chars = by_name["read_window"]["parameters"]["properties"]["max_chars"]
        self.assertEqual(max_chars["type"], "integer")
        self.assertEqual(max_chars["default"], st.DEFAULT_WINDOW_TEXT_CHARS)
        self.assertEqual(max_chars["maximum"], st.MAX_WINDOW_TEXT_CHARS)
        self.assertEqual(by_name["read_clipboard"]["parameters"]["properties"], {})

    def test_schemas_are_json_serializable(self):
        dumped = json.dumps(st.STRUCTURED_TOOLS, ensure_ascii=False)
        self.assertIsInstance(dumped, str)
        self.assertEqual(json.loads(dumped), st.STRUCTURED_TOOLS)


# --------------------------------------------------------------------------- #
# Clipboard
# --------------------------------------------------------------------------- #

class ClipboardTests(unittest.TestCase):
    def test_read_clipboard_returns_text(self):
        fake = FakePyperclip("你好，剪贴板\nline2")
        with use_pyperclip(fake):
            self.assertEqual(st.read_clipboard(), "你好，剪贴板\nline2")
        self.assertEqual(fake.paste_calls, 1)

    def test_read_clipboard_none_becomes_empty_string(self):
        with use_pyperclip(FakePyperclip(None)):
            self.assertEqual(st.read_clipboard(), "")

    def test_read_clipboard_non_string_is_coerced(self):
        with use_pyperclip(FakePyperclip(12345)):
            self.assertEqual(st.read_clipboard(), "12345")

    def test_read_clipboard_failure_raises_clear_error(self):
        fake = FakePyperclip(paste_exc=RuntimeError("clipboard locked"))
        with use_pyperclip(fake):
            with self.assertRaises(st.SystemToolError) as ctx:
                st.read_clipboard()
        self.assertIn("读取剪贴板失败", str(ctx.exception))
        self.assertIn("clipboard locked", str(ctx.exception))

    def test_write_clipboard_copies_exact_text_and_returns_true(self):
        fake = FakePyperclip("old")
        with use_pyperclip(fake):
            self.assertIs(st.write_clipboard("新内容\n第二行 “引号”"), True)
        self.assertEqual(fake.copied, ["新内容\n第二行 “引号”"])

    def test_write_clipboard_empty_and_coercion(self):
        fake = FakePyperclip()
        with use_pyperclip(fake):
            self.assertIs(st.write_clipboard(""), True)
            self.assertIs(st.write_clipboard(None), True)
            self.assertIs(st.write_clipboard(123), True)
        self.assertEqual(fake.copied, ["", "", "123"])

    def test_write_clipboard_failure_raises_clear_error(self):
        fake = FakePyperclip(copy_exc=OSError("clipboard busy"))
        with use_pyperclip(fake):
            with self.assertRaises(st.SystemToolError) as ctx:
                st.write_clipboard("x")
        self.assertIn("写入剪贴板失败", str(ctx.exception))
        self.assertIn("clipboard busy", str(ctx.exception))

    def test_missing_pyperclip_raises_readable_error(self):
        with mock.patch.dict(sys.modules, {"pyperclip": None}):
            with self.assertRaises(st.SystemToolError) as ctx:
                st.read_clipboard()
            self.assertIn("pyperclip", str(ctx.exception))
            with self.assertRaises(st.SystemToolError) as ctx2:
                st.write_clipboard("x")
            self.assertIn("pyperclip", str(ctx2.exception))


# --------------------------------------------------------------------------- #
# Window enumeration / foreground window
# --------------------------------------------------------------------------- #

class WindowListingTests(unittest.TestCase):
    def test_filters_and_fields(self):
        own_pid = os.getpid()
        windows = [
            make_window(501, "记事本 - 草稿.txt", pid=2001, bounds={"x": 1, "y": 2, "width": 640, "height": 480}),
            make_window(502, "浏览器 - 示例", pid=2002, bounds={"x": -8, "y": 0, "width": 1920, "height": 1040}),
            make_window(503, "隐藏窗口", pid=2003, visible=False),
            make_window(504, "", pid=2004),
            make_window(505, "   ", pid=2005),
            make_window(506, "工具浮窗", pid=2006, tool=True),
            make_window(507, "Luozi Overlay", pid=own_pid, tool=True),
            make_window(508, "Luozi 自身普通窗口", pid=own_pid),
        ]
        api = FakeWinApi(windows, foreground=501)
        with use_win_api(api):
            result = st.list_windows()
        self.assertEqual([w["hwnd"] for w in result], [501, 502, 508])
        self.assertEqual(
            [w["title"] for w in result],
            ["记事本 - 草稿.txt", "浏览器 - 示例", "Luozi 自身普通窗口"],
        )
        first = result[0]
        self.assertEqual(
            set(first.keys()), {"hwnd", "title", "pid", "bounds", "is_foreground"}
        )
        self.assertIsInstance(first["hwnd"], int)
        self.assertIsInstance(first["title"], str)
        self.assertIsInstance(first["pid"], int)
        self.assertIs(first["is_foreground"], True)
        self.assertIs(result[1]["is_foreground"], False)
        self.assertEqual(first["bounds"], {"x": 1, "y": 2, "width": 640, "height": 480})
        self.assertEqual(result[1]["bounds"], {"x": -8, "y": 0, "width": 1920, "height": 1040})
        self.assertEqual(result[0]["pid"], 2001)

    def test_include_own_false_filters_current_process(self):
        own_pid = os.getpid()
        windows = [
            make_window(601, "Luozi 面板", pid=own_pid),
            make_window(602, "其他应用", pid=own_pid + 1, ),
            make_window(603, "Luozi 浮层", pid=own_pid, tool=True),
        ]
        api = FakeWinApi(windows, foreground=602)
        with use_win_api(api):
            with_own = st.list_windows(include_own=True)
            without_own = st.list_windows(include_own=False)
            without_own_str = st.list_windows(include_own="false")
        self.assertEqual([w["hwnd"] for w in with_own], [602, 601])
        self.assertEqual([w["hwnd"] for w in without_own], [602])
        self.assertEqual([w["hwnd"] for w in without_own_str], [602])

    def test_foreground_first_even_when_enumerated_late_and_exactly_once(self):
        windows = [
            make_window(701, "窗口 A", pid=1),
            make_window(702, "窗口 B", pid=2),
            make_window(703, "窗口 C", pid=3),
        ]
        api = FakeWinApi(windows, foreground=703)
        with use_win_api(api):
            result = st.list_windows()
        self.assertEqual([w["hwnd"] for w in result], [703, 701, 702])
        self.assertEqual([w["is_foreground"] for w in result], [True, False, False])

    def test_minimized_window_kept_with_its_bounds(self):
        bounds = {"x": -32000, "y": -32000, "width": 160, "height": 28}
        windows = [
            make_window(801, "主窗口", pid=1),
            make_window(802, "最小化的微信", pid=2, iconic=True, bounds=bounds),
        ]
        api = FakeWinApi(windows, foreground=801)
        with use_win_api(api):
            result = st.list_windows()
        self.assertEqual([w["hwnd"] for w in result], [801, 802])
        self.assertEqual(result[1]["bounds"], bounds)

    def test_limit_is_about_fifty_windows(self):
        windows = [make_window(1000 + i, f"窗口 {i}", pid=3000 + i) for i in range(60)]
        api = FakeWinApi(windows, foreground=1000)
        with use_win_api(api):
            result = st.list_windows()
        self.assertEqual(len(result), st.MAX_WINDOWS)
        self.assertEqual(len(result), 50)
        self.assertEqual(result[0]["hwnd"], 1000)
        self.assertEqual(len({w["hwnd"] for w in result}), 50)

    def test_large_64bit_hwnd_is_preserved_as_int(self):
        big = 0x1_2345_6789
        windows = [make_window(big, "大句柄窗口", pid=42)]
        api = FakeWinApi(windows, foreground=big)
        with use_win_api(api):
            result = st.list_windows()
        self.assertEqual(result[0]["hwnd"], big)
        self.assertIsInstance(result[0]["hwnd"], int)
        self.assertIs(result[0]["is_foreground"], True)

    def test_empty_desktop_returns_empty_list(self):
        api = FakeWinApi([], foreground=0)
        with use_win_api(api):
            self.assertEqual(st.list_windows(), [])

    def test_enum_failure_raises_system_tool_error(self):
        api = FakeWinApi([], foreground=0)
        api.enum_error = RuntimeError("access denied")
        with use_win_api(api):
            with self.assertRaises(st.SystemToolError) as ctx:
                st.list_windows()
        self.assertIn("枚举窗口失败", str(ctx.exception))

    def test_get_foreground_window_none_when_no_foreground(self):
        api = FakeWinApi([make_window(901, "某窗口", pid=1)], foreground=0)
        with use_win_api(api):
            self.assertIsNone(st.get_foreground_window())

    def test_get_foreground_window_returns_actual_foreground_even_if_tool_or_untitled(self):
        tool_win = make_window(902, "Luozi Overlay", pid=7, tool=True)
        api = FakeWinApi([tool_win, make_window(903, "其他窗口", pid=8)], foreground=902)
        with use_win_api(api):
            fg = st.get_foreground_window()
            listed = st.list_windows()
        self.assertIsNotNone(fg)
        self.assertEqual(fg["hwnd"], 902)
        self.assertEqual(fg["title"], "Luozi Overlay")
        self.assertIs(fg["is_foreground"], True)
        self.assertEqual(set(fg.keys()), {"hwnd", "title", "pid", "bounds", "is_foreground"})
        # list_windows still excludes the tool window
        self.assertEqual([w["hwnd"] for w in listed], [903])

    def test_get_foreground_window_handles_empty_title(self):
        api = FakeWinApi([make_window(904, "", pid=9)], foreground=904)
        with use_win_api(api):
            fg = st.get_foreground_window()
        self.assertEqual(fg["hwnd"], 904)
        self.assertEqual(fg["title"], "")

    def test_get_foreground_window_stale_handle_returns_none(self):
        api = FakeWinApi([make_window(905, "有效窗口", pid=1)], foreground=999)
        with use_win_api(api):
            self.assertIsNone(st.get_foreground_window())


class CtypesLayerTests(unittest.TestCase):
    """Exercise the real ctypes wrapper only against fake DLL objects."""

    @staticmethod
    def _fake_func(name):
        def func(*args, **kwargs):  # pragma: no cover - never called in these tests
            return 0

        func.__name__ = name
        return func

    def _fake_dll(self, *, include_ptr=True):
        names = [
            "EnumWindows", "IsWindowVisible", "IsWindow", "IsIconic", "GetWindowTextLengthW",
            "GetWindowTextW", "GetWindowThreadProcessId", "GetWindowRect", "GetForegroundWindow",
            "ShowWindow", "SetForegroundWindow", "BringWindowToTop", "AttachThreadInput",
            "GetWindowLongW", "GetCurrentThreadId",
        ]
        if include_ptr:
            names.append("GetWindowLongPtrW")
        return types.SimpleNamespace(**{name: self._fake_func(name) for name in names})

    def test_prototypes_use_pointer_sized_handles_and_long_ptr(self):
        user32 = self._fake_dll(include_ptr=True)
        kernel32 = self._fake_dll(include_ptr=False)
        api = st._CtypesWinApi()
        api._configure_user32(user32, kernel32)
        self.assertIs(user32.GetForegroundWindow.restype, st._wintypes.HWND)
        self.assertIs(user32.GetWindowTextW.argtypes[0], st._wintypes.HWND)
        self.assertIs(user32.GetWindowTextW.argtypes[1], st._wintypes.LPWSTR)
        self.assertIs(user32.GetWindowLongPtrW.argtypes[0], st._wintypes.HWND)
        self.assertIs(user32.GetWindowLongPtrW.restype, ctypes.c_ssize_t)
        self.assertIs(kernel32.GetCurrentThreadId.restype, st._wintypes.DWORD)
        self.assertIs(api._get_window_long, user32.GetWindowLongPtrW)

    def test_32bit_fallback_uses_get_window_long_w(self):
        user32 = self._fake_dll(include_ptr=False)
        kernel32 = self._fake_dll(include_ptr=False)
        api = st._CtypesWinApi()
        api._configure_user32(user32, kernel32)
        self.assertIs(api._get_window_long, user32.GetWindowLongW)
        self.assertIs(user32.GetWindowLongW.restype, ctypes.c_ssize_t)

    def test_enum_windows_callback_keeps_64bit_handles(self):
        big = 0x1_2345_6789
        api = st._CtypesWinApi()
        seen_callbacks = []

        def fake_enum_windows(callback, lparam):
            seen_callbacks.append(callback)
            # Callback must be a live ctypes thunk during EnumWindows; invoking it
            # synchronously also proves it is callable and returns a truthy BOOL.
            self.assertTrue(callback(big, 0))
            self.assertTrue(callback(0, 0))  # NULL hwnd is ignored
            self.assertTrue(callback(42, 0))
            return 1

        fake_user32 = types.SimpleNamespace(EnumWindows=fake_enum_windows)
        with mock.patch.object(api, "_load", return_value=fake_user32):
            hwnds = api.enum_top_windows()
        self.assertEqual(hwnds, [big, 42])
        self.assertEqual(len(seen_callbacks), 1)
        self.assertTrue(callable(seen_callbacks[0]))

    def test_foreground_hwnd_returns_full_int(self):
        big = 0x1_2345_6789
        api = st._CtypesWinApi()
        fake_user32 = types.SimpleNamespace(GetForegroundWindow=lambda: big)
        with mock.patch.object(api, "_load", return_value=fake_user32):
            self.assertEqual(api.foreground_hwnd(), big)

    def test_load_reports_non_windows_environment(self):
        api = st._CtypesWinApi()
        with mock.patch.object(st.os, "name", "posix"):
            with self.assertRaises(st.SystemToolError) as ctx:
                api._load()
        self.assertIn("Windows", str(ctx.exception))


# --------------------------------------------------------------------------- #
# focus_window
# --------------------------------------------------------------------------- #

class FocusWindowTests(unittest.TestCase):
    def setUp(self):
        self.windows = [
            make_window(100, "Notepad - 草稿", pid=1),
            make_window(200, "Notepad", pid=2),
            make_window(300, "记事本 - 无标题", pid=3, iconic=True),
            make_window(400, "Visual Studio Code", pid=4),
            make_window(500, "WeChat", pid=5),
        ]
        self.api = FakeWinApi(self.windows, foreground=100)
        self.enter = mock.patch.object(st, "_WIN_API", self.api)
        self.enter.start()
        self.addCleanup(self.enter.stop)
        # avoid real 30ms sleeps in the foreground polling loop
        sleep_patcher = mock.patch.object(st.time, "sleep", return_value=None)
        sleep_patcher.start()
        self.addCleanup(sleep_patcher.stop)

    def _switch_calls(self):
        return [name for name in self.api.call_names() if name in
                ("show_window", "bring_window_to_top", "set_foreground_window", "force_foreground")]

    def test_already_foreground_returns_ok_without_switching(self):
        result = st.focus_window("Notepad - 草稿")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["window"]["hwnd"], 100)
        self.assertIs(result["window"]["is_foreground"], True)
        self.assertNotIn("error", result)
        self.assertEqual(self._switch_calls(), [])
        self.assertEqual(self.api.foreground, 100)

    def test_exact_title_beats_earlier_substring_match(self):
        result = st.focus_window("Notepad")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["window"]["hwnd"], 200)
        self.assertEqual(result["window"]["title"], "Notepad")
        self.assertIs(result["window"]["is_foreground"], True)
        self.assertEqual(self.api.foreground, 200)
        self.assertEqual(self._switch_calls(), ["show_window", "bring_window_to_top", "set_foreground_window"])
        self.assertIn(("set_foreground_window", 200), self.api.calls)

    def test_case_insensitive_exact_beats_substring(self):
        api = FakeWinApi(
            [
                make_window(11, "Google Chrome", pid=1),
                make_window(12, "Chrome", pid=2),
                make_window(13, "主窗口", pid=3),
            ],
            foreground=13,
        )
        with use_win_api(api):
            result = st.focus_window("chrome")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["window"]["hwnd"], 12)
        self.assertEqual(api.foreground, 12)

    def test_case_insensitive_substring_match(self):
        result = st.focus_window("visual studio")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["window"]["hwnd"], 400)
        self.assertEqual(result["window"]["title"], "Visual Studio Code")
        self.assertEqual(self.api.foreground, 400)

    def test_int_hwnd_restores_minimized_window(self):
        result = st.focus_window(300)
        self.assertIs(result["ok"], True)
        self.assertEqual(result["window"]["hwnd"], 300)
        self.assertIs(result["window"]["is_foreground"], True)
        self.assertEqual(self.api.foreground, 300)
        self.assertIn(("show_window", 300, st.SW_RESTORE), self.api.calls)
        self.assertNotIn(("show_window", 300, st.SW_SHOW), self.api.calls)
        self.assertIn(("set_foreground_window", 300), self.api.calls)
        self.assertFalse(self.api.windows[300]["iconic"])

    def test_non_minimized_window_uses_show_not_restore(self):
        result = st.focus_window(400)
        self.assertIs(result["ok"], True)
        self.assertIn(("show_window", 400, st.SW_SHOW), self.api.calls)
        self.assertNotIn(("show_window", 400, st.SW_RESTORE), self.api.calls)

    def test_force_foreground_fallback_succeeds(self):
        self.api.set_works = False
        self.api.force_works = True
        result = st.focus_window("WeChat")
        self.assertIs(result["ok"], True)
        self.assertEqual(result["window"]["hwnd"], 500)
        self.assertIs(result["window"]["is_foreground"], True)
        self.assertEqual(self.api.foreground, 500)
        self.assertIn(("set_foreground_window", 500), self.api.calls)
        self.assertIn(("force_foreground", 500), self.api.calls)

    def test_focus_refused_reports_failure_and_current_foreground(self):
        self.api.set_works = False
        self.api.force_works = False
        result = st.focus_window("Visual Studio Code")
        self.assertIs(result["ok"], False)
        self.assertIsNotNone(result["window"])
        self.assertEqual(result["window"]["hwnd"], 400)
        self.assertIs(result["window"]["is_foreground"], False)
        self.assertIn("error", result)
        self.assertIn("未能将窗口切到前台", result["error"])
        self.assertIn("100", result["error"])
        self.assertEqual(self.api.foreground, 100)
        self.assertEqual(self.api.call_names().count("force_foreground"), 1)
        json.dumps(result, ensure_ascii=False)

    def test_no_match_returns_ok_false_without_raising_or_switching(self):
        for target in ("不存在的窗口", "300", 999, "", "   ", None, True, 1.5, ["x"]):
            with self.subTest(target=target):
                calls_before = len(self.api.calls)
                result = st.focus_window(target)
                self.assertIs(result["ok"], False)
                self.assertIsNone(result["window"])
                self.assertIn("error", result)
                self.assertTrue(result["error"])
                self.assertEqual(
                    [name for name in self.api.call_names()[calls_before:] if name in
                     ("show_window", "bring_window_to_top", "set_foreground_window", "force_foreground")],
                    [],
                )
        self.assertEqual(self.api.foreground, 100)

    def test_not_found_error_messages(self):
        self.assertIn("999", st.focus_window(999)["error"])
        self.assertIn("不存在", st.focus_window("不存在")["error"])
        self.assertIn("hWnd".lower(), st.focus_window(None)["error"].lower())

    def test_lookup_failure_is_reported(self):
        self.api.enum_error = RuntimeError("user32 exploded")
        result = st.focus_window("Notepad")
        self.assertIs(result["ok"], False)
        self.assertIsNone(result["window"])
        self.assertIn("查找窗口失败", result["error"])
        self.assertIn("user32 exploded", result["error"])

    def test_hwnd_int_is_not_confused_with_same_numeric_title(self):
        api = FakeWinApi(
            [
                make_window(70, "70", pid=1),
                make_window(71, "目标窗口", pid=2),
            ],
            foreground=71,
        )
        with use_win_api(api):
            by_title = st.focus_window("70")
            self.assertIs(by_title["ok"], True)
            self.assertEqual(by_title["window"]["hwnd"], 70)
            by_hwnd = st.focus_window(71)
            self.assertIs(by_hwnd["ok"], True)
            self.assertEqual(by_hwnd["window"]["hwnd"], 71)


# --------------------------------------------------------------------------- #
# UI Automation text extraction (pure, no threads)
# --------------------------------------------------------------------------- #

class UiaExtractionTests(unittest.TestCase):
    def _extract(self, root, max_chars=12000, fake=None):
        fake = fake or FakeUia(root=root)
        return st._uia_extract(fake, 4242, max_chars), fake

    def test_name_value_text_in_order_deduped(self):
        root = FakeControl(
            "根窗口",
            "WindowControl",
            children=[
                FakeControl(
                    "Main",
                    "PaneControl",
                    children=[
                        FakeControl("Hello", "TextControl"),
                        FakeControl("World", "TextControl"),
                        FakeControl("Search", "EditControl", value="Hello", text="Hello"),
                    ],
                ),
                FakeControl("OK", "ButtonControl"),
                FakeControl("World", "TextControl"),
            ],
        )
        text, fake = self._extract(root)
        self.assertEqual(text, "Main\nHello\nWorld\nSearch\nOK")
        self.assertEqual(fake.calls, [("ControlFromHandle", 4242)])
        self.assertEqual(fake.walk_calls[0]["includeTop"], False)
        self.assertEqual(fake.walk_calls[0]["maxDepth"], st.UIA_MAX_DEPTH)

    def test_document_text_preserved_including_repeated_lines(self):
        root = FakeControl(
            "Editor",
            "WindowControl",
            children=[
                FakeControl("", "DocumentControl", text="alpha\nbeta\nalpha"),
                FakeControl("beta", "TextControl"),
                FakeControl("gamma", "TextControl"),
            ],
        )
        text, _ = self._extract(root)
        # The window root itself is not emitted (its title is returned separately).
        self.assertEqual(text, "alpha\nbeta\nalpha\ngamma")

    def test_value_pattern_and_legacy_fallback(self):
        root = FakeControl(
            "Root",
            "WindowControl",
            children=[
                FakeControl("Search", "EditControl", value="query"),
                FakeControl("Legacy", "EditControl", value=None, legacy="old value"),
                FakeControl("LegacyNameOnly", "EditControl", value="", legacy=""),
            ],
        )
        text, _ = self._extract(root)
        self.assertEqual(text, "Search\nquery\nLegacy\nold value\nLegacyNameOnly")

    def test_value_pattern_preferred_over_legacy(self):
        root = FakeControl(
            "Root",
            children=[FakeControl("Field", "EditControl", value="modern", legacy="stale-legacy")],
        )
        text, _ = self._extract(root)
        self.assertEqual(text, "Field\nmodern")
        self.assertNotIn("stale-legacy", text)

    def test_password_control_is_never_read_and_subtree_skipped(self):
        password = FakeControl(
            "密码",
            "EditControl",
            value="s3cr3t-value",
            text="s3cr3t-text",
            legacy="s3cr3t-legacy",
            password=True,
            children=[FakeControl("s3cr3t-child", "TextControl", value="s3cr3t-child-value")],
        )
        username = FakeControl("用户名", "EditControl", value="alice")
        root = FakeControl("登录窗口", "WindowControl", children=[password, FakeControl("登录", "ButtonControl"), username])
        text, _ = self._extract(root)
        self.assertEqual(text, "登录\n用户名\nalice")
        for marker in ("s3cr3t", "密码"):
            self.assertNotIn(marker, text)
        # Only IsPassword was touched on the password control; Name/GetPattern never.
        self.assertEqual(password.reads, ["IsPassword"])
        self.assertEqual(password._children[0].reads, [])

    def test_is_password_failure_fails_closed_and_skips_subtree(self):
        sneaky = SneakyControl(
            "可疑容器",
            "GroupControl",
            children=[FakeControl("secret-child", "TextControl", value="top-secret")],
        )
        visible = FakeControl("visible", "TextControl")
        root = FakeControl("Root", children=[sneaky, visible])
        text, _ = self._extract(root)
        self.assertEqual(text, "visible")
        self.assertNotIn("top-secret", text)
        self.assertNotIn("可疑容器", text)
        self.assertEqual(sneaky.reads, ["IsPassword"])
        self.assertEqual(sneaky._children[0].reads, [])

    def test_fail_closed_does_not_skip_siblings_after_subtree(self):
        sneaky = SneakyControl("bad", "PaneControl", children=[FakeControl("hidden", "TextControl", value="no")])
        sibling = FakeControl("sibling", "TextControl")
        root = FakeControl("Root", children=[sneaky, sibling])
        text, _ = self._extract(root)
        self.assertEqual(text, "sibling")

    def test_broken_control_properties_do_not_abort(self):
        broken = BrokenControl("broken", "CustomControl", value="never", text="never")
        normal = FakeControl("normal", "TextControl")
        root = FakeControl("Root", children=[broken, normal])
        text, _ = self._extract(root)
        self.assertEqual(text, "normal")

    def test_truncates_to_max_chars(self):
        root = FakeControl("Root", children=[FakeControl("A" * 50, "TextControl"), FakeControl("B" * 50, "TextControl")])
        text, _ = self._extract(root, max_chars=60)
        self.assertEqual(len(text), 60)
        self.assertEqual(text, "A" * 50 + "\n" + "B" * 9)

    def test_default_and_hard_limit_for_huge_text(self):
        root = FakeControl("Root", children=[FakeControl("x" * 25000, "TextControl")])
        text, _ = self._extract(root, max_chars=999999)
        self.assertEqual(len(text), st.MAX_WINDOW_TEXT_CHARS)
        self.assertEqual(len(text), 20000)
        self.assertEqual(text, "x" * 20000)

    def test_zero_max_chars_returns_empty_after_control_lookup(self):
        root = FakeControl("Root", children=[FakeControl("Hello", "TextControl")])
        text, fake = self._extract(root, max_chars=0)
        self.assertEqual(text, "")
        self.assertEqual(fake.calls, [("ControlFromHandle", 4242)])

    def test_element_limit_stops_traversal(self):
        root = FakeControl(
            "Root",
            children=[FakeControl("one", "TextControl"), FakeControl("two", "TextControl"),
                      FakeControl("three", "TextControl"), FakeControl("four", "TextControl")],
        )
        with mock.patch.object(st, "UIA_MAX_ELEMENTS", 2):
            text, _ = self._extract(root)
        self.assertEqual(text, "one\ntwo")

    def test_root_none_raises_extraction_error(self):
        fake = FakeUia(root=None)
        with self.assertRaises(st._UiaExtractionError) as ctx:
            st._uia_extract(fake, 1, 100)
        self.assertIn("根控件", str(ctx.exception))
        self.assertEqual(fake.walk_calls, [])

    def test_traversal_error_before_any_text_raises(self):
        root = FakeControl("Root", children=[FakeControl("first", "TextControl")])
        fake = FakeUia(root=root)
        fake.walk_error_after = 0
        with self.assertRaises(st._UiaExtractionError) as ctx:
            st._uia_extract(fake, 1, 100)
        self.assertIn("遍历窗口控件失败", str(ctx.exception))

    def test_traversal_error_after_partial_text_returns_partial(self):
        root = FakeControl("Root", children=[FakeControl("first", "TextControl"), FakeControl("second", "TextControl")])
        fake = FakeUia(root=root)
        fake.walk_error_after = 1  # yields "first", then raises on "second"
        text = st._uia_extract(fake, 1, 100)
        self.assertEqual(text, "first")

    def test_empty_window_returns_empty_string(self):
        root = FakeControl("", "WindowControl")
        text, _ = self._extract(root)
        self.assertEqual(text, "")

    def test_whitespace_normalized_dedupe(self):
        root = FakeControl(
            "Root",
            children=[FakeControl("Hello   World", "TextControl"), FakeControl("Hello World", "TextControl")],
        )
        text, _ = self._extract(root)
        self.assertEqual(text, "Hello   World")

    def test_control_with_all_patterns_unsupported_only_name(self):
        root = FakeControl("Root", children=[FakeControl("仅名称", "CustomControl")])
        text, _ = self._extract(root)
        self.assertEqual(text, "仅名称")


# --------------------------------------------------------------------------- #
# read_window_text end-to-end with fake Win32 + fake UIA worker
# --------------------------------------------------------------------------- #

class ReadWindowTextTests(_WorkerTestCase):
    def setUp(self):
        super().setUp()
        self.windows = [
            make_window(700, "记事本 - demo.txt", pid=4001),
            make_window(701, "微信", pid=4002),
            make_window(702, "隐藏", pid=4003, visible=False),
        ]
        self.api = FakeWinApi(self.windows, foreground=700)

    def test_reads_foreground_window_by_default(self):
        root = FakeControl(
            "记事本 - demo.txt",
            "WindowControl",
            children=[
                FakeControl("菜单栏", "MenuBarControl"),
                FakeControl("", "EditControl", value="Hello from UIA", text="Hello from UIA"),
                FakeControl("保存", "ButtonControl"),
            ],
        )
        fake = FakeUia(roots={700: root})
        with use_uia(fake), use_win_api(self.api):
            result = st.read_window_text()
            self.assertEqual(result["ok"], True)
            self.assertEqual(result["title"], "记事本 - demo.txt")
            self.assertEqual(result["hwnd"], 700)
            self.assertEqual(result["source"], "uiautomation")
            self.assertNotIn("error", result)
            self.assertEqual(result["text"], "菜单栏\nHello from UIA\n保存")
            self.assertEqual(fake.calls, [("ControlFromHandle", 700)])
            self.assertEqual(fake.init_calls, 1)
            self.assertEqual(fake.timeout_values, [st.UIA_SEARCH_TIMEOUT_SECONDS])
            st._stop_uia_worker(1.0)
            self.assertEqual(fake.uninit_calls, 1)
        json.dumps(result, ensure_ascii=False)

    def test_reads_window_targeted_by_title_or_hwnd_and_reuses_worker(self):
        fake = FakeUia(
            roots={
                700: FakeControl("root", children=[FakeControl("foreground text", "TextControl")]),
                701: FakeControl("微信", children=[FakeControl("微信消息列表", "TextControl")]),
            }
        )
        with use_uia(fake), use_win_api(self.api):
            by_title = st.read_window_text("微信")
            by_hwnd = st.read_window_text(701)
            by_case = st.read_window_text("微信")
            self.assertEqual(by_title["ok"], True)
            self.assertEqual(by_title["hwnd"], 701)
            self.assertEqual(by_title["title"], "微信")
            self.assertEqual(by_title["text"], "微信消息列表")
            self.assertEqual(by_hwnd["hwnd"], 701)
            self.assertEqual(by_hwnd["text"], "微信消息列表")
            self.assertEqual(by_case["hwnd"], 701)
            self.assertEqual(fake.init_calls, 1)  # single long-lived worker thread
            self.assertEqual([c[1] for c in fake.calls], [701, 701, 701])

    def test_target_not_found_returns_error_without_reading(self):
        fake = FakeUia(root=FakeControl("x", children=[FakeControl("should not read", "TextControl")]))
        with use_uia(fake), use_win_api(self.api):
            result = st.read_window_text("不存在的窗口")
            by_hwnd = st.read_window_text(999)
        self.assertEqual(result["ok"], False)
        self.assertEqual(result["title"], "")
        self.assertEqual(result["hwnd"], 0)
        self.assertEqual(result["text"], "")
        self.assertEqual(result["source"], "uiautomation")
        self.assertIn("未找到", result["error"])
        self.assertIn("不存在的窗口", result["error"])
        self.assertEqual(by_hwnd["ok"], False)
        self.assertIn("999", by_hwnd["error"])
        self.assertEqual(fake.calls, [])
        st._stop_uia_worker(1.0)
        self.assertEqual(fake.init_calls, 0)

    def test_no_foreground_window_returns_error(self):
        api = FakeWinApi(self.windows, foreground=0)
        fake = FakeUia(root=FakeControl("x"))
        with use_uia(fake), use_win_api(api):
            result = st.read_window_text()
        self.assertEqual(result["ok"], False)
        self.assertEqual(result["hwnd"], 0)
        self.assertIn("未找到前台窗口", result["error"])
        self.assertEqual(fake.calls, [])

    def test_true_root_none_returns_error_envelope(self):
        fake = FakeUia(roots={700: None, 701: None})
        with use_uia(fake), use_win_api(self.api):
            result = st.read_window_text()
        self.assertEqual(result["ok"], False)
        self.assertEqual(result["title"], "记事本 - demo.txt")
        self.assertEqual(result["hwnd"], 700)
        self.assertEqual(result["source"], "uiautomation")
        self.assertEqual(result["text"], "")
        self.assertIn("根控件", result["error"])

    def test_partial_text_on_traversal_error_is_ok(self):
        root = FakeControl("Root", children=[FakeControl("first", "TextControl"), FakeControl("second", "TextControl")])
        fake = FakeUia(roots={700: root})
        fake.walk_error_after = 1
        with use_uia(fake), use_win_api(self.api):
            result = st.read_window_text()
        self.assertEqual(result["ok"], True)
        self.assertEqual(result["text"], "first")

    def test_password_excluded_end_to_end(self):
        pwd = FakeControl("密码", "EditControl", value="hunter2", text="hunter2", password=True)
        root = FakeControl(
            "登录",
            "WindowControl",
            children=[FakeControl("账号", "TextControl"), FakeControl("账号输入", "EditControl", value="bob"), pwd,
                      FakeControl("确定", "ButtonControl")],
        )
        fake = FakeUia(roots={700: root})
        with use_uia(fake), use_win_api(self.api):
            result = st.read_window_text()
        self.assertEqual(result["ok"], True)
        self.assertNotIn("hunter2", result["text"])
        self.assertNotIn("密码", result["text"])
        self.assertIn("bob", result["text"])
        self.assertIn("确定", result["text"])
        self.assertEqual(pwd.reads, ["IsPassword"])

    def test_max_chars_default_clamp_and_override(self):
        root = FakeControl("Root", children=[FakeControl("x" * 25000, "TextControl")])
        fake = FakeUia(roots={700: root})
        with use_uia(fake), use_win_api(self.api):
            default_result = st.read_window_text()
            small = st.read_window_text(max_chars=50)
            clamped = st.read_window_text(max_chars=999999)
            invalid = st.read_window_text(max_chars="not-a-number")
        self.assertEqual(default_result["ok"], True)
        self.assertEqual(len(default_result["text"]), st.DEFAULT_WINDOW_TEXT_CHARS)
        self.assertEqual(len(default_result["text"]), 12000)
        self.assertEqual(len(small["text"]), 50)
        self.assertEqual(len(clamped["text"]), st.MAX_WINDOW_TEXT_CHARS)
        self.assertEqual(len(clamped["text"]), 20000)
        self.assertEqual(len(invalid["text"]), 12000)

    def test_unavailable_when_import_fails_gracefully(self):
        boom_api = mock.MagicMock(side_effect=AssertionError("Win32 must not be touched when UIA is unavailable"))
        with mock.patch.dict(st._UIA_CACHE, {"module": None, "attempted": False, "error": ""}), \
                mock.patch.dict(sys.modules, {"uiautomation": None}), \
                mock.patch.object(st, "_api", boom_api):
            first = st.read_window_text()
            second = st.read_window_text(target=12345)
            via_dispatch = st.dispatch("read_window", {})
        self.assertEqual(first["ok"], False)
        self.assertEqual(first["source"], "unavailable")
        self.assertEqual(first["text"], "")
        self.assertEqual(first["title"], "")
        self.assertEqual(first["hwnd"], 0)
        self.assertIn("uiautomation", first["error"])
        self.assertIn("未安装", first["error"])
        self.assertEqual(second["ok"], False)
        self.assertEqual(second["source"], "unavailable")
        self.assertEqual(second["hwnd"], 12345)
        self.assertEqual(via_dispatch["ok"], False)
        self.assertEqual(via_dispatch["source"], "unavailable")
        json.dumps(via_dispatch, ensure_ascii=False)
        boom_api.assert_not_called()

    def test_cached_unavailable_error_is_reused(self):
        with mock.patch.dict(st._UIA_CACHE, {"module": None, "attempted": True, "error": "未安装 uiautomation（缓存）"}):
            with mock.patch.object(st, "_api", mock.MagicMock(side_effect=AssertionError("no OS"))):
                result = st.read_window_text()
        self.assertEqual(result["ok"], False)
        self.assertEqual(result["source"], "unavailable")
        self.assertIn("缓存", result["error"])

    def test_worker_startup_failure_returns_error(self):
        class FailingInitUia(FakeUia):
            def InitializeUIAutomationInCurrentThread(self):
                self.init_calls += 1
                raise RuntimeError("COM init failed")

        fake = FailingInitUia(roots={700: FakeControl("Root", children=[FakeControl("x", "TextControl")])})
        with use_uia(fake), use_win_api(self.api):
            result = st.read_window_text()
        self.assertEqual(result["ok"], False)
        self.assertEqual(result["title"], "记事本 - demo.txt")
        self.assertEqual(result["hwnd"], 700)
        self.assertEqual(result["source"], "uiautomation")
        self.assertEqual(result["text"], "")
        self.assertIn("COM init failed", result["error"])
        self.assertEqual(fake.init_calls, 1)

    def test_timeout_returns_quickly_then_busy_then_recovers(self):
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        root = FakeControl("Root", children=[FakeControl("Slow text", "TextControl")])
        fake = FakeUia(roots={700: root}, block_event=release, started_event=started)
        api = self.api
        with use_uia(fake), use_win_api(api), mock.patch.object(st, "UIA_TIMEOUT_SECONDS", 0.25):
            begin = time.monotonic()
            timed_out = st.read_window_text()
            elapsed = time.monotonic() - begin
            self.assertIs(timed_out["ok"], False)
            self.assertEqual(timed_out["title"], "记事本 - demo.txt")
            self.assertEqual(timed_out["hwnd"], 700)
            self.assertEqual(timed_out["source"], "uiautomation")
            self.assertEqual(timed_out["text"], "")
            self.assertIn("超时", timed_out["error"])
            self.assertLess(elapsed, 2.0)
            # The worker is still blocked on the first request: fail fast, do not queue.
            busy_begin = time.monotonic()
            busy = st.read_window_text()
            busy_elapsed = time.monotonic() - busy_begin
            self.assertIs(busy["ok"], False)
            self.assertIn("正忙", busy["error"])
            self.assertLess(busy_elapsed, 1.0)
            self.assertEqual([c[1] for c in fake.calls], [700])
            # Let the abandoned request finish; the worker becomes usable again.
            release.set()
            worker = st._UIA_WORKER
            self.assertIsNotNone(worker)
            deadline = time.monotonic() + 3.0
            while worker._busy and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(worker._busy)
            recovered = st.read_window_text()
            self.assertIs(recovered["ok"], True)
            self.assertEqual(recovered["text"], "Slow text")
            self.assertEqual([c[1] for c in fake.calls], [700, 700])


# --------------------------------------------------------------------------- #
# open_url
# --------------------------------------------------------------------------- #

class OpenUrlTests(unittest.TestCase):
    def setUp(self):
        opener = mock.patch.object(st.webbrowser, "open", return_value=True)
        self.open_mock = opener.start()
        self.addCleanup(opener.stop)

    def test_accepts_http_and_https(self):
        urls = [
            "https://example.com",
            "http://example.com/path?q=1&x=2#frag",
            "HTTPS://Example.com/MixedCase",
            "https://example.com:8443/a/b",
            "https://example.com/路径?q=中文",
        ]
        for url in urls:
            with self.subTest(url=url):
                self.open_mock.reset_mock()
                result = st.open_url(url)
                self.assertIs(result["ok"], True)
                self.assertEqual(result["url"], url)
                self.assertNotIn("error", result)
                self.open_mock.assert_called_once_with(url)

    def test_url_is_trimmed_before_opening(self):
        result = st.open_url("   https://example.com/x   ")
        self.assertEqual(result, {"ok": True, "url": "https://example.com/x"})
        self.open_mock.assert_called_once_with("https://example.com/x")

    def test_rejects_non_http_schemes_and_malformed_urls(self):
        bad = [
            "", "   ", "example.com", "www.example.com", "ftp://example.com/a",
            "file:///C:/Windows/win.ini", "javascript:alert(1)", "mailto:a@example.com",
            "data:text/html,<h1>x</h1>", "http://", "https:///path", "https://",
            "https://exa mple.com", "https://example.com/\nnext", "https://example.com/a\tb",
            "https://example.com\\@evil.com", "//example.com", "http:example.com",
        ]
        for url in bad:
            with self.subTest(url=url):
                self.open_mock.reset_mock()
                result = st.open_url(url)
                self.assertIs(result["ok"], False)
                self.assertEqual(result["url"], url.strip() if isinstance(url, str) else "")
                self.assertIn("error", result)
                self.open_mock.assert_not_called()

    def test_rejects_non_string(self):
        for value in (None, 123, ["https://example.com"], {"url": "https://example.com"}):
            with self.subTest(value=value):
                result = st.open_url(value)
                self.assertIs(result["ok"], False)
                self.assertEqual(result["url"], "")
                self.assertIn("error", result)
                self.open_mock.assert_not_called()

    def test_browser_returning_false_is_failure(self):
        self.open_mock.return_value = False
        result = st.open_url("https://example.com")
        self.assertIs(result["ok"], False)
        self.assertEqual(result["url"], "https://example.com")
        self.assertIn("error", result)

    def test_browser_returning_none_is_treated_as_handed_off(self):
        self.open_mock.return_value = None
        result = st.open_url("https://example.com")
        self.assertIs(result["ok"], True)

    def test_browser_exception_is_caught(self):
        self.open_mock.side_effect = RuntimeError("no browser")
        result = st.open_url("https://example.com")
        self.assertIs(result["ok"], False)
        self.assertEqual(result["url"], "https://example.com")
        self.assertIn("打开网址失败", result["error"])
        self.assertIn("no browser", result["error"])
        json.dumps(result, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# dispatch
# --------------------------------------------------------------------------- #

class DispatchTests(unittest.TestCase):
    def test_get_windows_success_and_include_own_coercion(self):
        windows = [
            {"hwnd": 1, "title": "A", "pid": 11, "bounds": {"x": 0, "y": 0, "width": 10, "height": 10}, "is_foreground": True},
            {"hwnd": 2, "title": "B", "pid": 12, "bounds": {"x": 0, "y": 0, "width": 20, "height": 20}, "is_foreground": False},
        ]
        with mock.patch.object(st, "list_windows", return_value=windows) as mocked:
            default = st.dispatch("get_windows", {})
            excluded = st.dispatch("get_windows", {"include_own": False})
            excluded_str = st.dispatch("get_windows", {"include_own": "false"})
            included = st.dispatch("get_windows", {"include_own": True})
            no_args = st.dispatch("get_windows")
        self.assertEqual(default, {"ok": True, "count": 2, "windows": windows})
        self.assertEqual(excluded["ok"], True)
        self.assertEqual(excluded["count"], 2)
        self.assertEqual(excluded_str["ok"], True)
        self.assertEqual(included["ok"], True)
        self.assertEqual(no_args["ok"], True)
        self.assertEqual(
            [call.kwargs.get("include_own") for call in mocked.call_args_list],
            [True, False, False, True, True],
        )
        json.dumps(default, ensure_ascii=False)

    def test_read_clipboard_truncates_at_20000(self):
        cases = [
            ("x" * 25000, 20000, 25000, True),
            ("y" * 20000, 20000, 20000, False),
            ("short", 5, 5, False),
            ("", 0, 0, False),
        ]
        for text, expected_text_len, length, truncated in cases:
            with self.subTest(length=length):
                with mock.patch.object(st, "read_clipboard", return_value=text):
                    result = st.dispatch("read_clipboard", {})
                self.assertIs(result["ok"], True)
                self.assertEqual(len(result["text"]), expected_text_len)
                self.assertEqual(result["length"], length)
                self.assertIs(result["truncated"], truncated)
                json.dumps(result, ensure_ascii=False)

    def test_write_clipboard_dispatch(self):
        with mock.patch.object(st, "write_clipboard", return_value=True) as mocked:
            ok = st.dispatch("write_clipboard", {"text": "你好"})
            empty = st.dispatch("write_clipboard", {"text": ""})
            exact = st.dispatch("write_clipboard", {"text": "z" * 20000})
        self.assertEqual(ok, {"ok": True, "length": 2})
        self.assertEqual(empty, {"ok": True, "length": 0})
        self.assertEqual(exact, {"ok": True, "length": 20000})
        self.assertEqual([c.args[0] for c in mocked.call_args_list], ["你好", "", "z" * 20000])

    def test_write_clipboard_rejects_bad_or_oversized_args(self):
        with mock.patch.object(st, "write_clipboard", return_value=True) as mocked:
            missing = st.dispatch("write_clipboard", {})
            wrong_type = st.dispatch("write_clipboard", {"text": 123})
            too_long = st.dispatch("write_clipboard", {"text": "z" * 20001})
        for result in (missing, wrong_type, too_long):
            self.assertIs(result["ok"], False)
            self.assertIn("error", result)
            json.dumps(result, ensure_ascii=False)
        self.assertIn("20000", too_long["error"])
        mocked.assert_not_called()

    def test_write_clipboard_false_return_reports_not_ok(self):
        with mock.patch.object(st, "write_clipboard", return_value=False):
            result = st.dispatch("write_clipboard", {"text": "hello"})
        self.assertIs(result["ok"], False)

    def test_focus_window_dispatch(self):
        envelope = {"ok": True, "window": {"hwnd": 12, "title": "微信", "pid": 1, "bounds": {}, "is_foreground": True}}
        with mock.patch.object(st, "focus_window", return_value=envelope) as mocked:
            by_title = st.dispatch("focus_window", {"target": "微信"})
            by_hwnd = st.dispatch("focus_window", {"target": 12})
            missing = st.dispatch("focus_window", {})
            failed = st.dispatch("focus_window", {"target": "不存在"})
        self.assertEqual(by_title, envelope)
        self.assertEqual(by_hwnd, envelope)
        self.assertEqual(missing, envelope)
        self.assertEqual(failed, envelope)
        self.assertEqual([c.args[0] for c in mocked.call_args_list], ["微信", 12, None, "不存在"])
        json.dumps(by_title, ensure_ascii=False)

    def test_read_window_dispatch_args_and_clamping(self):
        envelope = {"ok": True, "title": "T", "hwnd": 5, "text": "abc", "source": "uiautomation"}
        with mock.patch.object(st, "read_window_text", return_value=envelope) as mocked:
            default = st.dispatch("read_window", {})
            with_target = st.dispatch("read_window", {"target": "微信", "max_chars": "500"})
            with_hwnd = st.dispatch("read_window", {"target": 700})
            clamped = st.dispatch("read_window", {"max_chars": 999999})
            invalid = st.dispatch("read_window", {"max_chars": "abc"})
            negative = st.dispatch("read_window", {"max_chars": -5})
        for result in (default, with_target, with_hwnd, clamped, invalid, negative):
            self.assertEqual(result, envelope)
            json.dumps(result, ensure_ascii=False)
        self.assertEqual(
            [call.kwargs for call in mocked.call_args_list],
            [
                {"target": None, "max_chars": 12000},
                {"target": "微信", "max_chars": 500},
                {"target": 700, "max_chars": 12000},
                {"target": None, "max_chars": 20000},
                {"target": None, "max_chars": 12000},
                {"target": None, "max_chars": 0},
            ],
        )

    def test_open_url_dispatch(self):
        with mock.patch.object(st, "open_url", return_value={"ok": True, "url": "https://example.com"}) as mocked:
            ok = st.dispatch("open_url", {"url": "https://example.com"})
            missing = st.dispatch("open_url", {})
            wrong = st.dispatch("open_url", {"url": 42})
        self.assertEqual(ok, {"ok": True, "url": "https://example.com"})
        self.assertIs(missing["ok"], False)
        self.assertIs(wrong["ok"], False)
        mocked.assert_called_once_with("https://example.com")

    def test_unknown_tool_returns_error(self):
        for name in ("delete_everything", "", None, 123, "READ_CLIPBOARD"):
            with self.subTest(name=name):
                result = st.dispatch(name, {})
                self.assertIs(result["ok"], False)
                self.assertIn("error", result)
                json.dumps(result, ensure_ascii=False)

    def test_args_coercion_json_string_none_and_invalid(self):
        with mock.patch.object(st, "list_windows", return_value=[]) as mocked:
            from_none = st.dispatch("get_windows", None)
            from_json = st.dispatch("get_windows", '{"include_own": false}')
        self.assertEqual(from_none, {"ok": True, "count": 0, "windows": []})
        self.assertEqual(from_json, {"ok": True, "count": 0, "windows": []})
        self.assertEqual([c.kwargs.get("include_own") for c in mocked.call_args_list], [True, False])
        for bad in ("not json", "[1,2,3]", 77, ["x"]):
            with self.subTest(bad=bad):
                result = st.dispatch("get_windows", bad)
                self.assertIs(result["ok"], False)
                self.assertIn("error", result)
                json.dumps(result, ensure_ascii=False)
        mocked.assert_called()
        self.assertEqual(mocked.call_count, 2)

    def test_every_tool_exception_is_caught_and_serializable(self):
        cases = [
            ("get_windows", {}, "list_windows"),
            ("focus_window", {"target": "x"}, "focus_window"),
            ("read_clipboard", {}, "read_clipboard"),
            ("write_clipboard", {"text": "x"}, "write_clipboard"),
            ("read_window", {}, "read_window_text"),
            ("open_url", {"url": "https://example.com"}, "open_url"),
        ]
        for name, args, attr in cases:
            with self.subTest(tool=name):
                with mock.patch.object(st, attr, side_effect=RuntimeError("boom-" + name)):
                    result = st.dispatch(name, args)
                self.assertIs(result["ok"], False)
                self.assertIn(name, result["error"])
                self.assertIn("boom-" + name, result["error"])
                json.dumps(result, ensure_ascii=False)

    def test_non_serializable_values_are_made_json_safe(self):
        with mock.patch.object(st, "open_url", return_value={"ok": True, "url": "https://example.com", "weird": {1, 2}}):
            result = st.dispatch("open_url", {"url": "https://example.com"})
        self.assertIs(result["ok"], True)
        self.assertIsInstance(result["weird"], str)
        json.dumps(result, ensure_ascii=False)

    def test_dispatch_success_results_are_json_objects(self):
        window = {"hwnd": 1, "title": "A", "pid": 2, "bounds": {"x": 0, "y": 0, "width": 5, "height": 5}, "is_foreground": True}
        with mock.patch.object(st, "list_windows", return_value=[window]), \
                mock.patch.object(st, "focus_window", return_value={"ok": True, "window": window}), \
                mock.patch.object(st, "read_clipboard", return_value="hello"), \
                mock.patch.object(st, "write_clipboard", return_value=True), \
                mock.patch.object(st, "read_window_text", return_value={"ok": True, "title": "A", "hwnd": 1, "text": "t", "source": "uiautomation"}), \
                mock.patch.object(st, "open_url", return_value={"ok": True, "url": "https://example.com"}):
            results = [
                st.dispatch("get_windows", {}),
                st.dispatch("focus_window", {"target": "A"}),
                st.dispatch("read_clipboard", {}),
                st.dispatch("write_clipboard", {"text": "hi"}),
                st.dispatch("read_window", {}),
                st.dispatch("open_url", {"url": "https://example.com"}),
            ]
        for result in results:
            self.assertIsInstance(result, dict)
            self.assertIs(result["ok"], True)
            json.dumps(result, ensure_ascii=False)


# --------------------------------------------------------------------------- #
# try_structured_command: pure parsing (dispatch/list_windows mocked)
# --------------------------------------------------------------------------- #

_PARSE_WINDOWS = [
    {"hwnd": 1001, "title": "记事本 - 无标题"},
    {"hwnd": 1002, "title": "微信"},
    {"hwnd": 1003, "title": "WeChat"},
    {"hwnd": 1004, "title": "Notepad"},
    {"hwnd": 1005, "title": "DeepSeek Harness"},
]


class StructuredCommandParsingTests(unittest.TestCase):
    def setUp(self):
        self.dispatched: list[tuple] = []

        def fake_dispatch(name, args=None):
            self.dispatched.append((name, args))
            return {"ok": True, "tool": name, "echo": args}

        patchers = [
            mock.patch.object(st, "list_windows", return_value=_PARSE_WINDOWS),
            mock.patch.object(st, "dispatch", side_effect=fake_dispatch),
        ]
        for patcher in patchers:
            patcher.start()
            self.addCleanup(patcher.stop)

    def assertCommand(self, text, name, args):
        result = st.try_structured_command(text)
        self.assertIsNotNone(result, f"expected command for {text!r}")
        self.assertEqual(set(result.keys()), {"name", "args", "result"})
        self.assertEqual(result["name"], name)
        self.assertEqual(result["args"], args)
        self.assertEqual(result["result"], {"ok": True, "tool": name, "echo": args})
        self.assertEqual(self.dispatched[-1], (name, args))
        json.dumps(result, ensure_ascii=False)

    def test_chinese_list_windows_commands(self):
        cases = [
            "列出所有窗口", "列出窗口", "列一下窗口", "显示窗口列表", "显示所有窗口", "查看窗口列表",
            "查看所有窗口", "查看当前窗口列表", "帮我看看现在有哪些窗口", "看看当前有哪些窗口",
            "当前打开了哪些窗口？", "现在打开了什么窗口", "有哪些窗口", "当前有哪些窗口", "列窗口",
        ]
        for text in cases:
            with self.subTest(text=text):
                self.dispatched.clear()
                self.assertCommand(text, "get_windows", {})

    def test_english_list_windows_commands(self):
        for text in ("list windows", "list windows.", "list all windows", "list all open windows",
                     "show me all open windows", "show windows", "display the windows",
                     "what windows are open?", "which windows are running?", "please list windows"):
            with self.subTest(text=text):
                self.dispatched.clear()
                self.assertCommand(text, "get_windows", {})

    def test_chinese_read_clipboard_commands(self):
        for text in ("读取剪贴板", "读剪贴板", "读一下剪贴板", "读取剪贴板内容", "读取系统剪贴板的内容",
                     "剪贴板里有什么？", "剪贴板内容是什么", "剪贴板里有什么内容", "剪贴板上是什么",
                     "看看剪贴板里有什么", "查看剪贴板内容", "把剪贴板内容读出来", "把剪贴板里的内容读出来",
                     "帮我读一下剪贴板", "显示剪贴板"):
            with self.subTest(text=text):
                self.dispatched.clear()
                self.assertCommand(text, "read_clipboard", {})

    def test_english_read_clipboard_commands(self):
        for text in ("read clipboard", "read the clipboard", "read clipboard contents",
                     "show me the clipboard contents", "show the clipboard", "check the clipboard",
                     "what's in the clipboard?", "what is on my clipboard?", "what's on the clipboard right now?",
                     "tell me what's in the clipboard"):
            with self.subTest(text=text):
                self.dispatched.clear()
                self.assertCommand(text, "read_clipboard", {})

    def test_chinese_write_clipboard_commands(self):
        cases = [
            ("把你好世界复制到剪贴板", "你好世界"),
            ("请把“今天天气不错”复制到剪贴板。", "今天天气不错"),
            ("将 Hello World 写入剪贴板", "Hello World"),
            ("把 hello 写到剪贴板", "hello"),
            ("将abc放入剪贴板", "abc"),
            ("把 hello 复制到剪贴板吧", "hello"),
            ("复制到剪贴板：测试文本", "测试文本"),
            ("复制到剪贴板 你好", "你好"),
            ("写入剪贴板: hello", "hello"),
            ("设置剪贴板为 abc", "abc"),
            ("设置剪贴板内容为 abc", "abc"),
            ("把剪贴板内容设置为 abc", "abc"),
            ("把剪贴板设置为“abc”", "abc"),
            ("将\"a b\"复制到剪贴板", "a b"),
            ("把“总结一下”复制到剪贴板", "总结一下"),
            ("把“translate this”复制到剪贴板", "translate this"),
            ("请把“今天天气不错”复制到剪贴板", "今天天气不错"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.dispatched.clear()
                self.assertCommand(text, "write_clipboard", {"text": expected})

    def test_english_write_clipboard_commands(self):
        cases = [
            ("copy hello world to clipboard", "hello world"),
            ("write 'hello' to the clipboard", "hello"),
            ("copy \"hello, world\" to clipboard", "hello, world"),
            ("set clipboard to hello", "hello"),
            ("set the clipboard content to abc", "abc"),
            ("write to clipboard: hello", "hello"),
            ("write to the clipboard: hello", "hello"),
            ("put hello into the clipboard", "hello"),
            ("please copy hello to the clipboard", "hello"),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.dispatched.clear()
                self.assertCommand(text, "write_clipboard", {"text": expected})

    def test_clear_clipboard_commands_write_empty_string(self):
        for text in ("清空剪贴板", "清空系统剪贴板", "把剪贴板清空", "清除剪贴板内容", "clear the clipboard",
                     "empty clipboard", "clear the clipboard contents"):
            with self.subTest(text=text):
                self.dispatched.clear()
                self.assertCommand(text, "write_clipboard", {"text": ""})

    def test_chinese_focus_window_commands(self):
        cases = [
            ("切换到记事本窗口", "记事本"),
            ("帮我切到微信窗口", "微信"),
            ("切换到微信", "微信"),
            ("切到记事本", "记事本"),
            ("把微信窗口切到前台", "微信"),
            ("把微信切到前台", "微信"),
            ("把“会议”窗口切到前台", "会议"),
            ("把记事本窗口激活到前台", "记事本"),
            ("请把微信窗口切换到前台", "微信"),
            ("微信窗口切到前台", "微信"),
            ("激活窗口：微信", "微信"),
            ("切换到窗口 微信", "微信"),
            ("切换窗口到微信", "微信"),
            ("切换窗口 微信", "微信"),
            ("聚焦窗口：微信", "微信"),
            ("切换到标题为“会议”的窗口", "会议"),
            ("切换到标题为微信的窗口", "微信"),
        ]
        for text, target in cases:
            with self.subTest(text=text):
                self.dispatched.clear()
                self.assertCommand(text, "focus_window", {"target": target})

    def test_english_focus_window_commands(self):
        cases = [
            ("switch to the Notepad window", "Notepad"),
            ("switch to the WeChat window", "WeChat"),
            ("focus the WeChat window", "WeChat"),
            ("bring WeChat to the front", "WeChat"),
            ("bring the Notepad window to the front", "Notepad"),
            ("activate window Notepad", "Notepad"),
            ("focus window Notepad", "Notepad"),
            ("switch to window Notepad", "Notepad"),
            ("switch to the window titled Notepad", "Notepad"),
            ("switch to WeChat", "WeChat"),
            ("please switch to the Notepad window", "Notepad"),
        ]
        for text, target in cases:
            with self.subTest(text=text):
                self.dispatched.clear()
                self.assertCommand(text, "focus_window", {"target": target})

    def test_chinese_read_window_commands(self):
        for text in ("读取当前窗口的文字", "读取当前窗口文字", "读一下当前窗口的内容", "读当前窗口",
                     "看看当前窗口", "看看当前窗口写了什么", "帮我看看当前窗口写了什么", "当前窗口的内容是什么？",
                     "当前窗口里有什么文字", "当前窗口有什么", "读取前台窗口文字", "读取活动窗口内容",
                     "读取这个窗口的文字", "把当前窗口的文字读出来", "帮我读一下当前窗口写了什么"):
            with self.subTest(text=text):
                self.dispatched.clear()
                self.assertCommand(text, "read_window", {})

    def test_english_read_window_commands(self):
        for text in ("read the current window", "read the current window text", "read the active window",
                     "read this window", "read the window", "show current window", "show me the current window text",
                     "extract text from the active window", "read the text of the current window",
                     "show the current window's text", "what's in the current window?", "what is in the current window?",
                     "what's in this window?"):
            with self.subTest(text=text):
                self.dispatched.clear()
                self.assertCommand(text, "read_window", {})

    def test_open_url_commands(self):
        cases = [
            ("打开网址 https://example.com", "https://example.com"),
            ("打开 https://example.com", "https://example.com"),
            ("帮我打开 https://example.com", "https://example.com"),
            ("在浏览器打开 https://example.com/a?b=1#x", "https://example.com/a?b=1#x"),
            ("用浏览器打开网页 https://example.com。", "https://example.com"),
            ("访问 http://example.com", "http://example.com"),
            ("打开网页 https://example.com/a/b?x=1", "https://example.com/a/b?x=1"),
            ("open https://example.com", "https://example.com"),
            ("open https://example.com.", "https://example.com"),
            ("open the website https://example.com.", "https://example.com"),
            ("visit http://example.com/path", "http://example.com/path"),
            ("please open https://example.com", "https://example.com"),
            ("open https://example.com/a(1)", "https://example.com/a(1)"),
        ]
        for text, url in cases:
            with self.subTest(text=text):
                self.dispatched.clear()
                self.assertCommand(text, "open_url", {"url": url})

    def test_ambiguous_or_natural_language_returns_none(self):
        negatives = [
            "今天天气怎么样？",
            "帮我写一首关于春天的诗",
            "打开微信",
            "打开百度",
            "把这段话翻译成英文",
            "把这段文字翻译成英文并复制到剪贴板",
            "把刚才说的复制到剪贴板",
            "复制这段文字到剪贴板",
            "把 1+1 的结果复制到剪贴板",
            "把窗口内容复制到剪贴板",
            "把这份文件复制到剪贴板",
            "把文件复制到剪贴板",
            "把链接复制到剪贴板",
            "把密码复制到剪贴板",
            "把标题复制到剪贴板",
            "把剪贴板内容复制到剪贴板",
            "把剪贴板内容复制到记事本",
            "把剪贴板里的内容复制到记事本",
            "把 hello 复制到剪贴板并打开微信",
            "把 1+1 的结果复制到剪贴板",
            "切换到专注模式",
            "切换到英文输入法",
            "切换窗口",
            "切换到下一个窗口",
            "切换窗口到微信并最大化",
            "把微信窗口切到前台并截图",
            "读取当前窗口文字并总结一下",
            "读取当前窗口的文字。谢谢",
            "读取当前窗口的标题",
            "当前窗口的大小是多少",
            "读取剪贴板然后翻译",
            "读取剪贴板的内容然后写到文件",
            "不要读取剪贴板",
            "你能读取剪贴板吗？",
            "读一下",
            "帮我看看",
            "剪贴板",
            "窗口",
            "列表",
            "复制",
            "copy",
            "切换",
            "显示桌面",
            "清空回收站",
            "把内容清空",
            "把 text 复制到记事本",
            "复制 hello 到文件",
            "打开剪贴板",
            "打开网址",
            "打开 https://example.com 的文档",
            "打开 https://example.com 并总结",
            "打开 ftp://example.com",
            "打开 javascript:alert(1)",
            "读取记事本窗口的文字",
            "list all files in the folder",
            "how do I switch to another window?",
            "open the pod bay doors",
            "open https://example.com and summarize it",
            "read the current window and summarize it",
            "show me the current window text and summarize",
            "what is the clipboard?",
            "list current window",
            "what is the current window size?",
            "switch to dark mode",
            "switch to WeChat and read messages",
            "close the current window",
            "关闭当前窗口",
            "copy this to clipboard",
            "copy the result to clipboard",
            "copy the file to clipboard",
            "copy my password to clipboard",
            "copy the text to clipboard",
            "copy that to clipboard",
            "copy hello to clipboard please",
            "set clipboard",
            "write to clipboard",
            "set the clipboard content to the result",
            "translate this sentence to English and copy it to clipboard",
        ]
        for text in negatives:
            with self.subTest(text=text):
                self.dispatched.clear()
                self.assertIsNone(st.try_structured_command(text), f"should not match: {text!r}")
                self.assertEqual(self.dispatched, [], f"must not execute anything for: {text!r}")

    def test_non_string_empty_and_oversized_inputs(self):
        for value in (None, 123, 1.5, ["list windows"], {"text": "list windows"}, "", "   ", "\n\t"):
            with self.subTest(value=value):
                self.assertIsNone(st.try_structured_command(value))
        self.assertIsNone(st.try_structured_command("a" * 20001))
        self.assertEqual(self.dispatched, [])

    def test_implicit_switch_requires_existing_window(self):
        self.dispatched.clear()
        self.assertIsNone(st.try_structured_command("切换到不存在"))
        self.assertIsNone(st.try_structured_command("switch to MissingApp"))
        self.assertEqual(self.dispatched, [])
        self.assertCommand("切换到微信", "focus_window", {"target": "微信"})
        self.assertCommand("switch to Notepad", "focus_window", {"target": "Notepad"})

    def test_list_windows_failure_during_implicit_switch_returns_none(self):
        with mock.patch.object(st, "list_windows", side_effect=RuntimeError("enum failed")):
            self.assertIsNone(st.try_structured_command("切换到微信"))
            # Explicit "窗口" commands do not need the existence check.
            self.assertCommand("切换到微信窗口", "focus_window", {"target": "微信"})

    def test_dispatch_exception_inside_fast_path_is_caught(self):
        with mock.patch.object(st, "dispatch", side_effect=RuntimeError("dispatch exploded")):
            result = st.try_structured_command("列出所有窗口")
        self.assertIsNotNone(result)
        self.assertEqual(result["name"], "get_windows")
        self.assertEqual(result["args"], {})
        self.assertIs(result["result"]["ok"], False)
        self.assertIn("dispatch exploded", result["result"]["error"])
        json.dumps(result, ensure_ascii=False)

    def test_unexpected_parser_exception_returns_none(self):
        with mock.patch.object(st, "_COMMAND_PARSERS", (mock.Mock(side_effect=RuntimeError("boom")),)):
            self.assertIsNone(st.try_structured_command("列出所有窗口"))
        self.assertEqual(self.dispatched, [])


# --------------------------------------------------------------------------- #
# try_structured_command: end-to-end with fake Win32/clipboard/browser backends
# --------------------------------------------------------------------------- #

class StructuredCommandExecutionTests(unittest.TestCase):
    def setUp(self):
        self.windows = [
            make_window(1101, "记事本 - 无标题", pid=5001),
            make_window(1102, "微信", pid=5002),
            make_window(1103, "DeepSeek Harness", pid=5003),
            make_window(1104, "隐藏窗口", pid=5004, visible=False),
            make_window(1105, "工具浮窗", pid=5005, tool=True),
            make_window(1106, "临时提示", pid=5006, iconic=True),
        ]
        self.api = FakeWinApi(self.windows, foreground=1103)
        self.pyperclip = FakePyperclip("剪贴板原文")
        self.read_window_mock = mock.MagicMock(
            return_value={"ok": True, "title": "DeepSeek Harness", "hwnd": 1103, "text": "窗口正文", "source": "uiautomation"}
        )
        self.webbrowser_mock = mock.MagicMock(return_value=True)
        patches = [
            mock.patch.object(st, "_WIN_API", self.api),
            mock.patch.dict(sys.modules, {"pyperclip": self.pyperclip}),
            mock.patch.object(st, "read_window_text", self.read_window_mock),
            mock.patch.object(st.webbrowser, "open", self.webbrowser_mock),
            mock.patch.object(st.time, "sleep", return_value=None),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_list_windows_end_to_end(self):
        result = st.try_structured_command("列出所有窗口")
        self.assertIsNotNone(result)
        self.assertEqual(result["name"], "get_windows")
        self.assertEqual(result["args"], {})
        self.assertIs(result["result"]["ok"], True)
        self.assertEqual(result["result"]["count"], 4)
        self.assertEqual(
            [w["title"] for w in result["result"]["windows"]],
            ["DeepSeek Harness", "记事本 - 无标题", "微信", "临时提示"],
        )
        self.assertIs(result["result"]["windows"][0]["is_foreground"], True)
        json.dumps(result, ensure_ascii=False)

    def test_read_clipboard_end_to_end(self):
        result = st.try_structured_command("剪贴板里有什么？")
        self.assertEqual(result["name"], "read_clipboard")
        self.assertEqual(result["args"], {})
        self.assertEqual(result["result"], {"ok": True, "text": "剪贴板原文", "length": 5, "truncated": False})
        self.assertEqual(self.pyperclip.paste_calls, 1)

    def test_write_clipboard_end_to_end(self):
        result = st.try_structured_command("把你好世界复制到剪贴板")
        self.assertEqual(result["name"], "write_clipboard")
        self.assertEqual(result["args"], {"text": "你好世界"})
        self.assertEqual(result["result"], {"ok": True, "length": 4})
        self.assertEqual(self.pyperclip.copied, ["你好世界"])
        # Quoted literal containing a "computed"-looking phrase is still literal.
        quoted = st.try_structured_command("把“总结一下”复制到剪贴板")
        self.assertEqual(quoted["args"], {"text": "总结一下"})
        self.assertEqual(self.pyperclip.copied, ["你好世界", "总结一下"])

    def test_clear_clipboard_end_to_end(self):
        result = st.try_structured_command("清空剪贴板")
        self.assertEqual(result["name"], "write_clipboard")
        self.assertEqual(result["args"], {"text": ""})
        self.assertEqual(self.pyperclip.copied, [""])
        self.assertIs(result["result"]["ok"], True)

    def test_focus_window_end_to_end(self):
        result = st.try_structured_command("切换到微信窗口")
        self.assertEqual(result["name"], "focus_window")
        self.assertEqual(result["args"], {"target": "微信"})
        self.assertIs(result["result"]["ok"], True)
        self.assertEqual(result["result"]["window"]["hwnd"], 1102)
        self.assertEqual(self.api.foreground, 1102)
        self.assertIn(("set_foreground_window", 1102), self.api.calls)
        json.dumps(result, ensure_ascii=False)

    def test_implicit_focus_window_end_to_end(self):
        result = st.try_structured_command("切换到微信")
        self.assertIsNotNone(result)
        self.assertEqual(result["args"], {"target": "微信"})
        self.assertIs(result["result"]["ok"], True)
        self.assertEqual(self.api.foreground, 1102)

    def test_focus_refused_end_to_end_returns_error_result(self):
        self.api.set_works = False
        self.api.force_works = False
        result = st.try_structured_command("切换到记事本窗口")
        self.assertIsNotNone(result)
        self.assertEqual(result["name"], "focus_window")
        self.assertIs(result["result"]["ok"], False)
        self.assertIn("未能将窗口切到前台", result["result"]["error"])
        self.assertIsNotNone(result["result"]["window"])
        self.assertEqual(self.api.foreground, 1103)
        json.dumps(result, ensure_ascii=False)

    def test_read_window_end_to_end(self):
        result = st.try_structured_command("读取当前窗口的文字")
        self.assertEqual(result["name"], "read_window")
        self.assertEqual(result["args"], {})
        self.assertEqual(result["result"]["text"], "窗口正文")
        self.read_window_mock.assert_called_once_with(target=None, max_chars=st.DEFAULT_WINDOW_TEXT_CHARS)

    def test_open_url_end_to_end(self):
        result = st.try_structured_command("打开网址 https://example.com/a?b=1")
        self.assertEqual(result["name"], "open_url")
        self.assertEqual(result["args"], {"url": "https://example.com/a?b=1"})
        self.assertEqual(result["result"], {"ok": True, "url": "https://example.com/a?b=1"})
        self.webbrowser_mock.assert_called_once_with("https://example.com/a?b=1")

    def test_negative_commands_have_no_side_effects(self):
        negatives = [
            "把这段文字翻译成英文并复制到剪贴板",
            "把刚才说的复制到剪贴板",
            "把 1+1 的结果复制到剪贴板",
            "切换到专注模式",
            "切换到英文输入法",
            "读取当前窗口文字并总结一下",
            "不要读取剪贴板",
            "打开微信",
            "打开 https://example.com 并总结",
            "把 hello 复制到剪贴板并打开微信",
            "copy the result to clipboard",
            "open the pod bay doors",
            "switch to dark mode",
            "read the current window and summarize it",
        ]
        for text in negatives:
            with self.subTest(text=text):
                self.assertIsNone(st.try_structured_command(text))
        self.assertEqual(self.pyperclip.copied, [])
        self.assertEqual(self.pyperclip.paste_calls, 0)
        self.read_window_mock.assert_not_called()
        self.webbrowser_mock.assert_not_called()
        self.assertNotIn("set_foreground_window", self.api.call_names())
        self.assertEqual(self.api.foreground, 1103)


if __name__ == "__main__":
    unittest.main(verbosity=2)

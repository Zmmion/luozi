# -*- coding: utf-8 -*-
"""Structured Windows system tools for Luozi (v0.6).

This module intentionally has **no import-time dependency on Win32/UIA/desktop**:

* clipboard access is delegated to ``pyperclip`` (imported lazily);
* window enumeration/focusing goes through a thin, lazily loaded ctypes
  ``user32`` facade (``_CtypesWinApi``); unit tests replace the facade with a
  fake, so no real window is ever touched by the test-suite;
* window text is read through Windows UI Automation (the ``uiautomation``
  package).  It is optional: if the package cannot be imported,
  :func:`read_window_text` returns ``{"ok": False, "source": "unavailable",
  "error": ...}`` instead of raising.  UIA calls run on a single dedicated
  daemon worker thread and callers wait for a bounded time, because a hung UIA
  provider must never hang the server.  Password controls are never read.

Public API (see ``__all__``)::

    read_clipboard() -> str
    write_clipboard(text) -> bool
    list_windows(include_own=True) -> list[dict]
    get_foreground_window() -> dict | None
    focus_window(target: str | int) -> dict          # {ok, window, error?}
    read_window_text(target=None, max_chars=12000) -> dict
    open_url(url) -> dict                            # {ok, url, error?}
    STRUCTURED_TOOLS                                 # OpenAI function schemas
    dispatch(name, args) -> dict                     # catches every exception
    try_structured_command(text) -> dict | None      # {name, args, result}

Only explicit, unambiguous system commands are handled by
:func:`try_structured_command`; every other utterance returns ``None`` so the
normal realtime model keeps ownership of natural-language tasks.
"""

from __future__ import annotations

import ctypes
import json
import os
import queue
import re
import threading
import time
import urllib.parse
import webbrowser
from typing import Any

try:  # pragma: no cover - always available on Windows
    from ctypes import wintypes as _wintypes
except Exception:  # pragma: no cover - non-Windows import safety
    _wintypes = None  # type: ignore[assignment]

try:  # pragma: no cover - Windows only
    _WNDENUMPROC = (
        ctypes.WINFUNCTYPE(_wintypes.BOOL, _wintypes.HWND, _wintypes.LPARAM)
        if _wintypes is not None and hasattr(ctypes, "WINFUNCTYPE")
        else None
    )
except Exception:  # pragma: no cover
    _WNDENUMPROC = None


# --------------------------------------------------------------------------- #
# Constants
# --------------------------------------------------------------------------- #

MAX_WINDOWS = 50
MAX_CLIPBOARD_CHARS = 20000
DEFAULT_WINDOW_TEXT_CHARS = 12000
MAX_WINDOW_TEXT_CHARS = 20000

#: UI Automation: hard wall-clock budget for one window read, plus traversal
#: limits that keep huge accessibility trees from taking forever.
UIA_TIMEOUT_SECONDS = 6.0
UIA_SEARCH_TIMEOUT_SECONDS = 3.0
UIA_MAX_DEPTH = 14
UIA_MAX_ELEMENTS = 400

SW_SHOW = 5
SW_RESTORE = 9
_GWL_EXSTYLE = -20
_WS_EX_TOOLWINDOW = 0x00000080

# Foreground switching is asynchronous (the shell updates focus after the
# call); poll a few times rather than sleeping once for a long time.
_FOCUS_ATTEMPTS = 10
_FOCUS_FALLBACK_ATTEMPTS = 14
_FOCUS_INTERVAL_SECONDS = 0.03

SOURCE_UIA = "uiautomation"
SOURCE_UNAVAILABLE = "unavailable"

TOOL_NAMES = (
    "get_windows",
    "focus_window",
    "read_clipboard",
    "write_clipboard",
    "read_window",
    "open_url",
)

_EMPTY_BOUNDS = {"x": 0, "y": 0, "width": 0, "height": 0}


class SystemToolError(RuntimeError):
    """A structured system-tool operation failed; the message is user-readable."""


class _UiaUnavailableError(SystemToolError):
    """``uiautomation`` is not importable (missing package or non-Windows)."""


class _UiaTimeoutError(SystemToolError):
    """The UIA worker did not answer within the configured time budget."""


class _UiaBusyError(SystemToolError):
    """A previous UIA read is still stuck in the worker thread."""


class _UiaExtractionError(SystemToolError):
    """UIA was available but the window tree could not be obtained."""


# --------------------------------------------------------------------------- #
# Clipboard (pyperclip, imported lazily so tests can substitute it)
# --------------------------------------------------------------------------- #

def _import_pyperclip() -> Any:
    try:
        import pyperclip  # type: ignore[import-not-found]
    except Exception as exc:  # pragma: no cover - depends on environment
        raise SystemToolError(f"剪贴板功能不可用：未安装 pyperclip 或导入失败（{exc}）") from exc
    return pyperclip


def read_clipboard() -> str:
    """Return the current clipboard text.

    Raises :class:`SystemToolError` with a readable message when the clipboard
    cannot be read (no pyperclip, clipboard locked by another process, ...).
    """

    pyperclip = _import_pyperclip()
    try:
        text = pyperclip.paste()
    except Exception as exc:
        raise SystemToolError(f"读取剪贴板失败：{exc}") from exc
    if text is None:
        return ""
    if isinstance(text, str):
        return text
    try:
        return str(text)
    except Exception:  # pragma: no cover - extremely defensive
        return ""


def write_clipboard(text: str) -> bool:
    """Write ``text`` to the clipboard and return ``True``.

    Raises :class:`SystemToolError` on failure.  Non-string input is coerced
    with ``str``; ``None`` becomes the empty string.
    """

    if text is None:
        value = ""
    elif isinstance(text, str):
        value = text
    else:
        value = str(text)
    pyperclip = _import_pyperclip()
    try:
        pyperclip.copy(value)
    except Exception as exc:
        raise SystemToolError(f"写入剪贴板失败：{exc}") from exc
    return True


# --------------------------------------------------------------------------- #
# Window access: lazily loaded ctypes user32 facade
# --------------------------------------------------------------------------- #

class _CtypesWinApi:
    """Thin wrapper around the handful of user32/kernel32 calls we need.

    Loading and configuring the DLL is lazy, so importing this module on any
    platform is safe and unit tests never load user32.  All HWND values are
    handled as Python ``int`` with pointer-sized ctypes prototypes, which is
    essential for 64-bit handles.  Per-window getters swallow individual
    Win32 errors (returning empty values) so one dead window cannot abort an
    enumeration; :meth:`enum_top_windows` raises :class:`SystemToolError` when
    user32 itself is unavailable.
    """

    def __init__(self) -> None:
        self._user32: Any = None
        self._kernel32: Any = None
        self._get_window_long: Any = None
        self._lock = threading.Lock()

    # -- loading / prototypes -------------------------------------------------
    def _configure_user32(self, user32: Any, kernel32: Any) -> None:
        wt = _wintypes
        assert wt is not None
        user32.EnumWindows.argtypes = [_WNDENUMPROC, wt.LPARAM]
        user32.EnumWindows.restype = wt.BOOL
        user32.IsWindowVisible.argtypes = [wt.HWND]
        user32.IsWindowVisible.restype = wt.BOOL
        user32.IsWindow.argtypes = [wt.HWND]
        user32.IsWindow.restype = wt.BOOL
        user32.IsIconic.argtypes = [wt.HWND]
        user32.IsIconic.restype = wt.BOOL
        user32.GetWindowTextLengthW.argtypes = [wt.HWND]
        user32.GetWindowTextLengthW.restype = ctypes.c_int
        user32.GetWindowTextW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
        user32.GetWindowTextW.restype = ctypes.c_int
        user32.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.POINTER(wt.DWORD)]
        user32.GetWindowThreadProcessId.restype = wt.DWORD
        user32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        user32.GetWindowRect.restype = wt.BOOL
        user32.GetForegroundWindow.argtypes = []
        user32.GetForegroundWindow.restype = wt.HWND
        user32.ShowWindow.argtypes = [wt.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wt.BOOL
        user32.SetForegroundWindow.argtypes = [wt.HWND]
        user32.SetForegroundWindow.restype = wt.BOOL
        user32.BringWindowToTop.argtypes = [wt.HWND]
        user32.BringWindowToTop.restype = wt.BOOL
        user32.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]
        user32.AttachThreadInput.restype = wt.BOOL
        kernel32.GetCurrentThreadId.argtypes = []
        kernel32.GetCurrentThreadId.restype = wt.DWORD
        # GetWindowLongPtrW only exists as an export on 64-bit Windows; on
        # 32-bit Windows GetWindowLongW is the pointer-sized variant.
        get_window_long = getattr(user32, "GetWindowLongPtrW", None) or user32.GetWindowLongW
        get_window_long.argtypes = [wt.HWND, ctypes.c_int]
        get_window_long.restype = ctypes.c_ssize_t
        self._get_window_long = get_window_long

    def _load(self) -> Any:
        if self._user32 is not None:
            return self._user32
        with self._lock:
            if self._user32 is not None:
                return self._user32
            if os.name != "nt":
                raise SystemToolError("窗口相关功能仅支持 Windows 系统")
            try:
                user32 = ctypes.WinDLL("user32", use_last_error=True)
                kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            except Exception as exc:
                raise SystemToolError(f"加载 Windows user32/kernel32 失败：{exc}") from exc
            self._configure_user32(user32, kernel32)
            self._kernel32 = kernel32
            self._user32 = user32
            return user32

    # -- enumeration ----------------------------------------------------------
    def enum_top_windows(self) -> list[int]:
        """Return HWNDs of all top-level windows in Z order (unfiltered)."""

        user32 = self._load()
        if _WNDENUMPROC is None:  # pragma: no cover - non-Windows guard
            raise SystemToolError("当前环境不支持 EnumWindows")
        collected: list[int] = []

        def _on_window(hwnd: Any, _lparam: Any) -> bool:
            try:
                value = int(hwnd or 0)
            except Exception:  # pragma: no cover - defensive
                return True
            if value:
                collected.append(value)
            return True

        # Keep one strong reference to the callback for the whole native call
        # and release it explicitly afterwards: letting ctypes garbage-collect
        # a thunk while user32 is still invoking it would crash the process.
        callback = _WNDENUMPROC(_on_window)
        try:
            ok = user32.EnumWindows(callback, 0)
        finally:
            del callback
        if not ok and not collected:
            raise SystemToolError("枚举窗口失败：EnumWindows 返回 0")
        return collected

    # -- single-window getters (never raise) ----------------------------------
    def foreground_hwnd(self) -> int:
        user32 = self._load()
        try:
            hwnd = user32.GetForegroundWindow()
        except Exception as exc:
            raise SystemToolError(f"获取前台窗口失败：{exc}") from exc
        return int(hwnd or 0)

    def is_window_visible(self, hwnd: int) -> bool:
        user32 = self._load()
        try:
            return bool(user32.IsWindowVisible(int(hwnd)))
        except Exception:
            return False

    def is_window(self, hwnd: int) -> bool:
        user32 = self._load()
        try:
            return bool(user32.IsWindow(int(hwnd)))
        except Exception:
            return False

    def is_iconic(self, hwnd: int) -> bool:
        user32 = self._load()
        try:
            return bool(user32.IsIconic(int(hwnd)))
        except Exception:
            return False

    def window_title(self, hwnd: int) -> str:
        user32 = self._load()
        try:
            handle = int(hwnd)
            length = int(user32.GetWindowTextLengthW(handle))
            if length <= 0:
                return ""
            # Cap the buffer: a bogus title length must not allocate gigabytes.
            length = min(length, 4096)
            buffer = ctypes.create_unicode_buffer(length + 1)
            copied = int(user32.GetWindowTextW(handle, buffer, length + 1))
            if copied > 0:
                return buffer.value[:copied]
            return buffer.value
        except Exception:
            return ""

    def window_pid(self, hwnd: int) -> int:
        user32 = self._load()
        try:
            pid = _wintypes.DWORD(0)
            user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid))
            return int(pid.value)
        except Exception:
            return 0

    def window_bounds(self, hwnd: int) -> dict:
        user32 = self._load()
        try:
            rect = _wintypes.RECT()
            if not user32.GetWindowRect(int(hwnd), ctypes.byref(rect)):
                return dict(_EMPTY_BOUNDS)
            return {
                "x": int(rect.left),
                "y": int(rect.top),
                "width": int(rect.right - rect.left),
                "height": int(rect.bottom - rect.top),
            }
        except Exception:
            return dict(_EMPTY_BOUNDS)

    def is_tool_window(self, hwnd: int) -> bool:
        self._load()
        try:
            exstyle = int(self._get_window_long(int(hwnd), _GWL_EXSTYLE))
            return bool(exstyle & _WS_EX_TOOLWINDOW)
        except Exception:
            return False

    # -- focus primitives (never raise) ---------------------------------------
    def show_window(self, hwnd: int, cmd: int) -> bool:
        user32 = self._load()
        try:
            return bool(user32.ShowWindow(int(hwnd), int(cmd)))
        except Exception:
            return False

    def set_foreground_window(self, hwnd: int) -> bool:
        user32 = self._load()
        try:
            return bool(user32.SetForegroundWindow(int(hwnd)))
        except Exception:
            return False

    def bring_window_to_top(self, hwnd: int) -> bool:
        user32 = self._load()
        try:
            return bool(user32.BringWindowToTop(int(hwnd)))
        except Exception:
            return False

    def force_foreground(self, hwnd: int) -> bool:
        """Best-effort foreground switch that works around the foreground lock.

        ``SetForegroundWindow`` may be refused when the caller does not own the
        foreground.  Temporarily attaching our input queue to the foreground
        thread and the target thread lifts that restriction for most desktop
        apps.  The attachment is always undone; failures are swallowed.
        """

        try:
            user32 = self._load()
            kernel32 = self._kernel32
            target = int(hwnd)
            current_tid = int(kernel32.GetCurrentThreadId())
            fg = int(user32.GetForegroundWindow() or 0)
            fg_tid = int(user32.GetWindowThreadProcessId(fg, None)) if fg else 0
            target_tid = int(user32.GetWindowThreadProcessId(target, None))
            attached: list[int] = []
            for tid in (fg_tid, target_tid):
                if not tid or tid == current_tid or tid in attached:
                    continue
                try:
                    if user32.AttachThreadInput(current_tid, tid, True):
                        attached.append(tid)
                except Exception:
                    pass
            try:
                try:
                    user32.BringWindowToTop(target)
                except Exception:
                    pass
                ok = bool(user32.SetForegroundWindow(target))
            finally:
                for tid in attached:
                    try:
                        user32.AttachThreadInput(current_tid, tid, False)
                    except Exception:
                        pass
            return ok
        except Exception:
            return False


#: Module-level facade instance; tests monkeypatch it with a fake.
_WIN_API: Any = None
_WIN_API_LOCK = threading.Lock()


def _api() -> Any:
    global _WIN_API
    if _WIN_API is not None:
        return _WIN_API
    with _WIN_API_LOCK:
        if _WIN_API is None:
            _WIN_API = _CtypesWinApi()
    return _WIN_API


def _empty_bounds() -> dict:
    return dict(_EMPTY_BOUNDS)


# --------------------------------------------------------------------------- #
# Window listing / matching / focusing
# --------------------------------------------------------------------------- #

def _as_bool(value: Any, default: bool = True) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        token = value.strip().lower()
        if token in ("1", "true", "yes", "y", "on", "是", "包含", "包括"):
            return True
        if token in ("0", "false", "no", "n", "off", "否", "不包含", "不包括"):
            return False
    return default


def _window_info(
    api: Any,
    hwnd: int,
    foreground_hwnd: int,
    exclude_pid: int | None = None,
) -> dict | None:
    """Build the public window record for ``hwnd`` (no visibility filtering)."""

    handle = int(hwnd)
    try:
        pid = int(api.window_pid(handle))
    except Exception:
        pid = 0
    if exclude_pid is not None and pid == exclude_pid:
        return None
    try:
        title = api.window_title(handle)
    except Exception:
        title = ""
    if not isinstance(title, str):
        title = "" if title is None else str(title)
    title = title.strip()
    try:
        raw_bounds = api.window_bounds(handle) or {}
        bounds = {
            "x": int(raw_bounds.get("x", 0)),
            "y": int(raw_bounds.get("y", 0)),
            "width": int(raw_bounds.get("width", 0)),
            "height": int(raw_bounds.get("height", 0)),
        }
    except Exception:
        bounds = _empty_bounds()
    return {
        "hwnd": handle,
        "title": title,
        "pid": pid,
        "bounds": bounds,
        "is_foreground": handle == int(foreground_hwnd or 0),
    }


def _describe_listed_window(
    api: Any,
    hwnd: int,
    foreground_hwnd: int,
    exclude_pid: int | None = None,
) -> dict | None:
    """Apply the list_windows filters: visible, non-empty title, not a tool window."""

    handle = int(hwnd)
    if handle <= 0:
        return None
    try:
        if not api.is_window_visible(handle):
            return None
    except Exception:
        return None
    try:
        if api.is_tool_window(handle):
            return None
    except Exception:
        pass  # cannot determine; keep the window rather than hiding it
    info = _window_info(api, handle, foreground_hwnd, exclude_pid)
    if info is None or not info["title"]:
        return None
    return info


def _collect_windows(api: Any, include_own: bool = True, limit: int | None = MAX_WINDOWS) -> list[dict]:
    """Enumerate visible titled top-level windows, foreground window first."""

    try:
        foreground = int(api.foreground_hwnd() or 0)
    except SystemToolError:
        raise
    except Exception:
        foreground = 0
    try:
        hwnds = api.enum_top_windows()
    except SystemToolError:
        raise
    except Exception as exc:
        raise SystemToolError(f"枚举窗口失败：{exc}") from exc

    exclude_pid = None if include_own else os.getpid()
    ordered: list[int] = []
    if foreground:
        ordered.append(foreground)
    seen: set[int] = set()
    for raw in hwnds:
        try:
            handle = int(raw)
        except Exception:
            continue
        if handle > 0 and handle not in seen:
            seen.add(handle)
            ordered.append(handle)
    # The foreground handle may not be in the enumeration list; de-duplicate.
    deduped: list[int] = []
    seen = set()
    for handle in ordered:
        if handle not in seen:
            seen.add(handle)
            deduped.append(handle)

    windows: list[dict] = []
    for handle in deduped:
        record = _describe_listed_window(api, handle, foreground, exclude_pid)
        if record is None:
            continue
        windows.append(record)
        if limit is not None and len(windows) >= limit:
            break
    return windows


def list_windows(include_own: bool = True) -> list[dict]:
    """List visible top-level windows that have a non-empty title.

    Each record is ``{"hwnd": int, "title": str, "pid": int,
    "bounds": {"x", "y", "width", "height"}, "is_foreground": bool}``.
    The current foreground window is placed first; hidden windows, empty
    titles and ``WS_EX_TOOLWINDOW`` windows are excluded.  At most
    :data:`MAX_WINDOWS` records are returned.  Minimized windows remain
    visible to Win32 and are kept (their bounds may be negative/off-screen),
    so they can still be targeted by :func:`focus_window`.

    ``include_own=False`` filters out windows belonging to this Python process.
    Raises :class:`SystemToolError` when Win32 window access is unavailable.
    """

    api = _api()
    return _collect_windows(
        api,
        include_own=_as_bool(include_own, True),
        limit=MAX_WINDOWS,
    )


def _foreground_window(api: Any) -> dict | None:
    try:
        handle = int(api.foreground_hwnd() or 0)
    except SystemToolError:
        raise
    except Exception as exc:
        raise SystemToolError(f"获取前台窗口失败：{exc}") from exc
    if handle <= 0:
        return None
    try:
        if not api.is_window(handle):
            return None
    except Exception:
        pass
    return _window_info(api, handle, handle)


def get_foreground_window() -> dict | None:
    """Return the current foreground window record, or ``None`` if unknown.

    Unlike :func:`list_windows` this does not filter out tool windows or
    empty titles: the actual foreground window is reported.
    """

    return _foreground_window(_api())


def _choose_window(windows: list[dict], query: str) -> dict | None:
    """Pick a window by title: exact first, then case-insensitive exact, then substring."""

    q = query.strip()
    if not q:
        return None
    for window in windows:
        if window.get("title") == q:
            return window
    folded = q.casefold()
    for window in windows:
        if str(window.get("title", "")).casefold() == folded:
            return window
    for window in windows:
        if folded in str(window.get("title", "")).casefold():
            return window
    return None


def _find_window(api: Any, target: Any) -> dict | None:
    """Resolve ``target`` (hwnd int or title str) to a visible window record."""

    if target is None or isinstance(target, bool):
        return None
    if isinstance(target, int):
        if target <= 0:
            return None
        for window in _collect_windows(api, include_own=True, limit=None):
            if int(window["hwnd"]) == int(target):
                return window
        return None
    if not isinstance(target, str):
        return None
    if not target.strip():
        return None
    windows = _collect_windows(api, include_own=True, limit=None)
    return _choose_window(windows, target)


def _window_not_found_message(target: Any) -> str:
    if target is None:
        return "未指定目标窗口：请提供窗口标题或 hwnd"
    if isinstance(target, bool):
        return "target 必须是窗口标题（字符串）或 hwnd（整数）"
    if isinstance(target, int):
        return f"未找到 hwnd={target} 的可见顶层窗口"
    if isinstance(target, str):
        query = target.strip()
        if not query:
            return "窗口标题不能为空"
        return f"未找到标题匹配“{query}”的可见顶层窗口"
    return "target 必须是窗口标题（字符串）或 hwnd（整数）"


def _wait_for_foreground(api: Any, hwnd: int, attempts: int, interval: float) -> bool:
    """Poll the foreground handle; return True as soon as it equals ``hwnd``."""

    for index in range(max(1, int(attempts))):
        try:
            if int(api.foreground_hwnd() or 0) == int(hwnd):
                return True
        except Exception:
            pass
        if index + 1 < attempts:
            time.sleep(interval)
    return False


def focus_window(target: str | int) -> dict:
    """Bring the window matching ``target`` to the foreground.

    ``target`` is either an ``int`` hwnd or a title string.  Titles are matched
    exact first, then case-insensitively exact, then case-insensitive
    substring (foreground/Z order breaks ties).  Never raises for a missing
    window or a refused focus request; returns ``{"ok": bool, "window":
    dict | None, "error"?: str}``.
    """

    try:
        api = _api()
    except Exception as exc:  # pragma: no cover - defensive
        return {"ok": False, "window": None, "error": f"窗口功能不可用：{exc}"}
    try:
        window = _find_window(api, target)
    except SystemToolError as exc:
        return {"ok": False, "window": None, "error": f"查找窗口失败：{exc}"}
    except Exception as exc:
        return {"ok": False, "window": None, "error": f"查找窗口失败：{exc}"}
    if window is None:
        return {"ok": False, "window": None, "error": _window_not_found_message(target)}

    hwnd = int(window["hwnd"])
    if window.get("is_foreground"):
        return {"ok": True, "window": window}

    # Restore minimized windows; otherwise show (activate) at the current size.
    try:
        if api.is_iconic(hwnd):
            api.show_window(hwnd, SW_RESTORE)
        else:
            api.show_window(hwnd, SW_SHOW)
        api.bring_window_to_top(hwnd)
        api.set_foreground_window(hwnd)
    except Exception as exc:
        return {"ok": False, "window": window, "error": f"切换窗口失败：{exc}"}

    if _wait_for_foreground(api, hwnd, _FOCUS_ATTEMPTS, _FOCUS_INTERVAL_SECONDS):
        switched = dict(window)
        switched["is_foreground"] = True
        return {"ok": True, "window": switched}

    # The shell's foreground lock refused the plain call: retry with input
    # queues attached to the foreground/target threads.
    try:
        api.force_foreground(hwnd)
    except Exception:
        pass
    if _wait_for_foreground(api, hwnd, _FOCUS_FALLBACK_ATTEMPTS, _FOCUS_INTERVAL_SECONDS):
        switched = dict(window)
        switched["is_foreground"] = True
        return {"ok": True, "window": switched}

    current: Any = None
    try:
        current = api.foreground_hwnd()
    except Exception:
        pass
    return {
        "ok": False,
        "window": window,
        "error": (
            "未能将窗口切到前台"
            f"（当前前台 hwnd={current}）；目标窗口可能被系统前台锁定或权限更高，"
            "可手动点击其任务栏图标后重试"
        ),
    }


# --------------------------------------------------------------------------- #
# Window text via UI Automation
# --------------------------------------------------------------------------- #

#: Import cache: {"module": module|None, "attempted": bool, "error": str}.
#: Tests inject a fake module with ``unittest.mock.patch.dict``.
_UIA_CACHE: dict[str, Any] = {"module": None, "attempted": False, "error": ""}


def _load_uia() -> Any:
    """Import ``uiautomation`` lazily; cache success and failure."""

    module = _UIA_CACHE.get("module")
    if module is not None:
        return module
    if _UIA_CACHE.get("attempted"):
        raise _UiaUnavailableError(str(_UIA_CACHE.get("error") or "未安装 uiautomation"))
    _UIA_CACHE["attempted"] = True
    try:
        import uiautomation as uia  # type: ignore[import-not-found]
    except Exception as exc:
        message = (
            "窗口文字读取不可用：未安装或无法导入 uiautomation"
            f"（{exc}）；可在项目虚拟环境执行 pip install uiautomation 后重试"
        )
        _UIA_CACHE["error"] = message
        raise _UiaUnavailableError(message) from exc
    _UIA_CACHE["module"] = uia
    _UIA_CACHE["error"] = ""
    return uia


def _normalize_ws(value: Any) -> str:
    try:
        return " ".join(str(value).split())
    except Exception:  # pragma: no cover - defensive
        return ""


class _TextCollector:
    """Ordered, de-duplicating text collector bounded by ``max_chars``.

    * Identical text blocks are dropped.
    * A candidate whose every line already appeared in earlier blocks is
      dropped (e.g. a child Text control repeating its parent's Document text).
    * Repeated lines *inside* one block are preserved (documents/code keep
      their content); this is why dedupe is block/line-containment based
      rather than line-by-line.
    """

    def __init__(self, max_chars: int) -> None:
        self.max_chars = max(0, int(max_chars))
        self.blocks: list[str] = []
        self._block_keys: set[str] = set()
        self._seen_lines: set[str] = set()
        self.total = 0

    def is_full(self) -> bool:
        return self.total >= self.max_chars

    def add(self, raw: Any) -> bool:
        if raw is None:
            return False
        try:
            text = str(raw).strip()
        except Exception:  # pragma: no cover - defensive
            return False
        if not text:
            return False
        norm = _normalize_ws(text)
        if not norm or norm in self._block_keys:
            return False
        lines = [_normalize_ws(line) for line in text.splitlines()]
        lines = [line for line in lines if line]
        if lines and all(line in self._seen_lines for line in lines):
            return False
        self.blocks.append(text)
        self._block_keys.add(norm)
        self._seen_lines.update(lines)
        self.total += len(text) + (1 if len(self.blocks) > 1 else 0)
        return True

    def text(self) -> str:
        if self.max_chars <= 0:
            return ""
        return "\n".join(self.blocks)[: self.max_chars]


def _get_pattern(ctrl: Any, uia: Any, pattern_name: str) -> Any:
    pattern_id_cls = getattr(uia, "PatternId", None)
    pattern_id = getattr(pattern_id_cls, pattern_name, None)
    if pattern_id is None:
        return None
    getter = getattr(ctrl, "GetPattern", None)
    if not callable(getter):
        return None
    try:
        return getter(pattern_id)
    except Exception:
        return None


def _pattern_value(ctrl: Any, uia: Any, pattern_name: str) -> str:
    pattern = _get_pattern(ctrl, uia, pattern_name)
    if pattern is None:
        return ""
    try:
        value = pattern.Value
    except Exception:
        return ""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    try:
        return str(value).strip()
    except Exception:  # pragma: no cover - defensive
        return ""


def _pattern_text(ctrl: Any, uia: Any, read_limit: int) -> str:
    pattern = _get_pattern(ctrl, uia, "TextPattern")
    if pattern is None:
        return ""
    try:
        document_range = pattern.DocumentRange
        getter = getattr(document_range, "GetText", None)
        if not callable(getter):
            return ""
        raw = getter(int(read_limit))
    except Exception:
        return ""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    try:
        return str(raw)
    except Exception:  # pragma: no cover - defensive
        return ""


def _consume_control(ctrl: Any, uia: Any, collector: _TextCollector, read_limit: int) -> None:
    """Append a control's Name / Value / Text (and legacy Value) to collector."""

    try:
        name = ctrl.Name
    except Exception:
        name = ""
    if name is not None:
        try:
            if str(name).strip():
                collector.add(name)
        except Exception:  # pragma: no cover - defensive
            pass
    if collector.is_full():
        return
    value = _pattern_value(ctrl, uia, "ValuePattern")
    if value:
        collector.add(value)
    if collector.is_full():
        return
    text = _pattern_text(ctrl, uia, read_limit)
    if text:
        collector.add(text)
    if collector.is_full():
        return
    if not value:
        # LegacyIAccessible.Value is a useful fallback for old Win32 controls
        # that do not expose ValuePattern.  The password check already
        # happened before this function is called.
        legacy = _pattern_value(ctrl, uia, "LegacyIAccessiblePattern")
        if legacy:
            collector.add(legacy)


def _uia_extract(uia: Any, hwnd: int, max_chars: int) -> str:
    """Walk a window's UIA tree in display order and return bounded plain text.

    Raises :class:`_UiaExtractionError` when the root control cannot be
    obtained or traversal fails before any text was collected.  If traversal
    breaks after some text was collected, the partial text is returned.
    Password controls (and their subtrees) are skipped without reading their
    Name/Value/Text; if ``IsPassword`` itself cannot be evaluated the control
    is treated as sensitive and skipped (fail closed).
    """

    root = uia.ControlFromHandle(int(hwnd))
    if root is None:
        raise _UiaExtractionError(
            "无法获取窗口的 UI Automation 根控件（窗口可能已关闭、权限不足或拒绝访问）"
        )
    try:
        limit = max(0, min(int(max_chars), MAX_WINDOW_TEXT_CHARS))
    except Exception:
        limit = DEFAULT_WINDOW_TEXT_CHARS
    if limit <= 0:
        return ""
    collector = _TextCollector(limit)
    read_limit = min(limit + 1, MAX_WINDOW_TEXT_CHARS + 1)
    visited = 0
    skip_depth: int | None = None
    try:
        walker = uia.WalkControl(root, includeTop=False, maxDepth=UIA_MAX_DEPTH)
        for ctrl, depth in walker:
            if collector.is_full() or visited >= UIA_MAX_ELEMENTS:
                break
            visited += 1
            try:
                depth_int = int(depth)
            except Exception:
                depth_int = 0
            if skip_depth is not None:
                if depth_int > skip_depth:
                    continue
                skip_depth = None
            try:
                is_password = bool(ctrl.IsPassword)
            except Exception:
                # Cannot prove this is not a password field: skip it and its subtree.
                skip_depth = depth_int
                continue
            if is_password:
                skip_depth = depth_int
                continue
            _consume_control(ctrl, uia, collector, read_limit)
    except Exception as exc:
        if not collector.blocks:
            raise _UiaExtractionError(f"遍历窗口控件失败：{exc}") from exc
        # Partial text is still useful; stop walking and return what we have.
    return collector.text()


class _UiaJob:
    __slots__ = ("hwnd", "max_chars", "done", "text", "error")

    def __init__(self, hwnd: int, max_chars: int) -> None:
        self.hwnd = hwnd
        self.max_chars = max_chars
        self.done = threading.Event()
        self.text = ""
        self.error: BaseException | None = None


class _UiaWorker:
    """Single daemon thread that owns every UIA/COM call.

    UIA providers can block for seconds or forever.  All access happens on
    this one thread (the same thread that initialised COM/UIA), while callers
    wait on an ``Event`` with a timeout.  A stuck request therefore costs the
    caller at most ``timeout`` seconds; subsequent calls fail fast with
    :class:`_UiaBusyError` until the worker recovers.
    """

    def __init__(self) -> None:
        self._queue: "queue.Queue[_UiaJob | None]" = queue.Queue()
        self._lock = threading.Lock()
        self._busy = False
        self._thread = threading.Thread(target=self._run, name="luozi-uia-reader", daemon=True)
        self._thread.start()

    def alive(self) -> bool:
        return self._thread.is_alive()

    def submit(self, hwnd: int, max_chars: int, timeout: float) -> str:
        with self._lock:
            if self._busy:
                raise _UiaBusyError(
                    "UIA 读取线程正忙：上一次窗口文字读取尚未返回，已跳过本次读取"
                )
            self._busy = True
        job = _UiaJob(hwnd, max_chars)
        self._queue.put(job)
        finished = job.done.wait(max(0.01, float(timeout)))
        if not finished:
            raise _UiaTimeoutError(
                f"读取窗口文字超时（超过 {float(timeout):g} 秒未返回），目标窗口可能无响应"
            )
        if job.error is not None:
            raise job.error
        return job.text

    def _release(self) -> None:
        with self._lock:
            self._busy = False

    def close(self, timeout: float = 1.0) -> None:
        try:
            self._queue.put_nowait(None)
        except Exception:  # pragma: no cover - defensive
            pass
        if self._thread.is_alive():
            self._thread.join(timeout)

    def _run(self) -> None:
        uia: Any = None
        initialized = False
        fatal: BaseException | None = None
        try:
            try:
                uia = _load_uia()
                init = getattr(uia, "InitializeUIAutomationInCurrentThread", None)
                if callable(init):
                    init()
                    initialized = True
                set_timeout = getattr(uia, "SetGlobalSearchTimeout", None)
                if callable(set_timeout):
                    set_timeout(UIA_SEARCH_TIMEOUT_SECONDS)
            except BaseException as exc:  # noqa: BLE001 - forward any init failure to callers
                fatal = exc
            while True:
                job = self._queue.get()
                if job is None:
                    break
                try:
                    if fatal is not None:
                        job.error = fatal
                    else:
                        job.text = _uia_extract(uia, job.hwnd, job.max_chars)
                except BaseException as exc:  # noqa: BLE001 - never let the worker die silently
                    job.error = exc
                finally:
                    # Clear busy *before* waking the caller so an immediate
                    # follow-up call does not race into a spurious "busy".
                    self._release()
                    job.done.set()
        finally:
            self._release()
            if initialized and uia is not None:
                uninit = getattr(uia, "UninitializeUIAutomationInCurrentThread", None)
                if callable(uninit):
                    try:
                        uninit()
                    except Exception:
                        pass


_UIA_WORKER: _UiaWorker | None = None
_UIA_WORKER_LOCK = threading.Lock()


def _get_uia_worker() -> _UiaWorker:
    global _UIA_WORKER
    with _UIA_WORKER_LOCK:
        worker = _UIA_WORKER
        if worker is None or not worker.alive():
            worker = _UiaWorker()
            _UIA_WORKER = worker
        return worker


def _stop_uia_worker(timeout: float = 1.0) -> None:
    """Stop the background UIA reader thread (used by tests / shutdown)."""

    global _UIA_WORKER
    with _UIA_WORKER_LOCK:
        worker = _UIA_WORKER
        _UIA_WORKER = None
    if worker is not None:
        worker.close(timeout)


def _clamp_window_text_chars(value: Any, default: int = DEFAULT_WINDOW_TEXT_CHARS) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        number = int(value)
    except (TypeError, ValueError, OverflowError):
        return default
    if number < 0:
        return 0
    return min(number, MAX_WINDOW_TEXT_CHARS)


def _target_hwnd(target: Any) -> int:
    if isinstance(target, int) and not isinstance(target, bool) and target > 0:
        return int(target)
    return 0


def _read_error(title: str, hwnd: int, source: str, error: str, text: str = "") -> dict:
    return {
        "ok": False,
        "title": title,
        "hwnd": int(hwnd),
        "text": text,
        "source": source,
        "error": error,
    }


def read_window_text(target: str | int | None = None, max_chars: int = DEFAULT_WINDOW_TEXT_CHARS) -> dict:
    """Read the visible text of a window using Windows UI Automation.

    ``target`` is a window title, an ``int`` hwnd, or ``None`` for the current
    foreground window.  Returns ``{"ok", "title", "hwnd", "text", "source",
    "error"?}`` and never raises for expected failures:

    * package missing / non-Windows -> ``source="unavailable"``;
    * window not found, UIA timeout, provider error -> ``ok=False`` with error;
    * success -> ``ok=True``, ``source="uiautomation"``, text bounded by
      ``max_chars`` (clamped to ``MAX_WINDOW_TEXT_CHARS``).  An empty ``text``
      with ``ok=True`` means UIA worked but the window exposes no text
      (common for games / canvas / custom-drawn UIs).
    """

    limit = _clamp_window_text_chars(max_chars, DEFAULT_WINDOW_TEXT_CHARS)
    hwnd_hint = _target_hwnd(target)

    # Check UIA availability *before* touching Win32, so an unavailable
    # install degrades gracefully even when no window can be resolved.
    try:
        _load_uia()
    except _UiaUnavailableError as exc:
        return _read_error("", hwnd_hint, SOURCE_UNAVAILABLE, str(exc))
    except Exception as exc:  # pragma: no cover - unexpected import failure
        return _read_error("", hwnd_hint, SOURCE_UNAVAILABLE, f"窗口文字读取不可用：{exc}")

    try:
        api = _api()
        if target is None:
            window = _foreground_window(api)
        else:
            window = _find_window(api, target)
    except Exception as exc:
        return _read_error("", hwnd_hint, SOURCE_UIA, f"查找目标窗口失败：{exc}")
    if window is None:
        message = "未找到前台窗口" if target is None else _window_not_found_message(target)
        return _read_error("", hwnd_hint, SOURCE_UIA, message)

    hwnd = int(window.get("hwnd") or 0)
    title = str(window.get("title") or "")
    try:
        text = _get_uia_worker().submit(hwnd, limit, UIA_TIMEOUT_SECONDS)
    except _UiaTimeoutError as exc:
        return _read_error(title, hwnd, SOURCE_UIA, str(exc))
    except _UiaBusyError as exc:
        return _read_error(title, hwnd, SOURCE_UIA, str(exc))
    except _UiaUnavailableError as exc:
        return _read_error(title, hwnd, SOURCE_UNAVAILABLE, str(exc))
    except Exception as exc:
        return _read_error(title, hwnd, SOURCE_UIA, f"读取窗口文字失败：{exc}")
    return {
        "ok": True,
        "title": title,
        "hwnd": hwnd,
        "text": text if isinstance(text, str) else str(text),
        "source": SOURCE_UIA,
    }


# --------------------------------------------------------------------------- #
# URL opening
# --------------------------------------------------------------------------- #

def open_url(url: str) -> dict:
    """Open an ``http``/``https`` URL in the system default browser.

    Only ``http`` and ``https`` URLs with a host are accepted; every other
    scheme (``file:``, ``javascript:``, ``mailto:``, ...) is rejected before
    ``webbrowser.open`` is called.  Returns ``{"ok", "url", "error"?}``.
    """

    if not isinstance(url, str):
        return {"ok": False, "url": "", "error": "URL 必须是字符串"}
    candidate = url.strip()
    if not candidate:
        return {"ok": False, "url": candidate, "error": "URL 不能为空"}
    if any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in candidate) or "\\" in candidate:
        return {"ok": False, "url": candidate, "error": "URL 含有空白或控制字符，已拒绝打开"}
    try:
        parsed = urllib.parse.urlsplit(candidate)
        scheme = parsed.scheme.lower()
        host = parsed.hostname
    except Exception as exc:
        return {"ok": False, "url": candidate, "error": f"URL 格式无效：{exc}"}
    if scheme not in ("http", "https"):
        return {"ok": False, "url": candidate, "error": "仅允许打开 http:// 或 https:// 网址"}
    if not parsed.netloc or not host:
        return {"ok": False, "url": candidate, "error": "URL 缺少主机名（例如 https://example.com）"}
    try:
        opened = webbrowser.open(candidate)
    except Exception as exc:
        return {"ok": False, "url": candidate, "error": f"打开网址失败：{exc}"}
    if opened is False:
        return {"ok": False, "url": candidate, "error": "系统未能打开默认浏览器"}
    return {"ok": True, "url": candidate}


# --------------------------------------------------------------------------- #
# OpenAI function-tool schemas
# --------------------------------------------------------------------------- #

_TARGET_SCHEMA = {
    "anyOf": [
        {"type": "string", "description": "窗口标题（精确匹配优先，其次不区分大小写的子串匹配）"},
        {"type": "integer", "description": "窗口句柄 hwnd（来自 get_windows 的结果）"},
    ],
}

STRUCTURED_TOOLS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "get_windows",
            "description": (
                "列出当前桌面上可见且带标题的顶层窗口，返回 hwnd、标题 title、进程 pid、位置大小 bounds "
                "以及是否为前台窗口 is_foreground；前台窗口排在最前（最多约 50 个）。"
                "当用户询问“有哪些窗口/打开了什么窗口”或需要窗口句柄时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "include_own": {
                        "type": "boolean",
                        "description": "是否包含 Luozi 自身进程的窗口，默认 true。",
                        "default": True,
                    }
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "focus_window",
            "description": (
                "把指定窗口切换到前台（必要时会先恢复最小化的窗口）。target 可以是窗口标题"
                "（精确优先，其次不区分大小写的子串，取第一个匹配）或 get_windows 返回的整数 hwnd。"
                "当用户说“切换到 XX 窗口/把 XX 窗口切到前台”时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "anyOf": _TARGET_SCHEMA["anyOf"],
                        "description": "要切换到的窗口：标题字符串或整数 hwnd。",
                    }
                },
                "required": ["target"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_clipboard",
            "description": (
                "读取系统剪贴板当前的文本内容。返回 {ok, text, length, truncated}，"
                "text 最多返回 20000 个字符（超出时 truncated=true）。"
                "当用户问“剪贴板里有什么/读一下剪贴板”时调用。"
            ),
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_clipboard",
            "description": (
                "把一段文本写入系统剪贴板（会覆盖原内容）。当用户明确要求“把 XXX 复制/写入剪贴板”时调用；"
                "最多写入 20000 个字符。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "text": {"type": "string", "description": "要写入剪贴板的文本（最多 20000 字）。"}
                },
                "required": ["text"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_window",
            "description": (
                "用 Windows UI Automation 读取一个窗口内控件的文字（Name/Value/Text，按显示顺序去重拼接），"
                "不会读取密码框。target 省略时读取当前前台窗口；也可以用标题或 hwnd 指定窗口。"
                "返回 {ok, title, hwnd, text, source, error?}；source='unavailable' 表示未安装 UIA，"
                "text 为空可能是自绘界面。读取最长约 6 秒，超时返回 ok=false。"
                "当用户说“读一下当前窗口的文字/看看当前窗口写了什么”时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {
                        "anyOf": _TARGET_SCHEMA["anyOf"],
                        "description": "可选：目标窗口标题或 hwnd；省略（或 null）表示当前前台窗口。",
                    },
                    "max_chars": {
                        "type": "integer",
                        "description": "最多返回的字符数，默认 12000，最大 20000。",
                        "minimum": 1,
                        "maximum": MAX_WINDOW_TEXT_CHARS,
                        "default": DEFAULT_WINDOW_TEXT_CHARS,
                    },
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "open_url",
            "description": (
                "用系统默认浏览器打开一个网址。仅允许 http:// 或 https:// 开头的完整 URL；"
                "当用户明确给出网址并要求“打开网址/访问该链接”时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "要打开的完整网址，必须以 http:// 或 https:// 开头。",
                    }
                },
                "required": ["url"],
                "additionalProperties": False,
            },
        },
    },
]


# --------------------------------------------------------------------------- #
# dispatch
# --------------------------------------------------------------------------- #

def _json_safe(value: Any) -> Any:
    """Round-trip through JSON so every dispatch result is serializable."""

    try:
        return json.loads(json.dumps(value, ensure_ascii=False, default=str))
    except Exception:
        return {"ok": False, "error": "工具结果无法序列化为 JSON"}


def _coerce_args(name: str, args: Any) -> tuple[dict | None, dict | None]:
    """Return ``(args_dict, error_result)``."""

    if args is None:
        return {}, None
    if isinstance(args, str):
        try:
            args = json.loads(args)
        except Exception:
            return None, {"ok": False, "error": f"{name} 的工具参数不是合法 JSON"}
    if not isinstance(args, dict):
        return None, {"ok": False, "error": f"{name} 的工具参数必须是 JSON 对象"}
    return args, None


def dispatch(name: str, args: dict | None = None) -> dict:
    """Execute a structured tool by name, catching every exception.

    Always returns a JSON-serializable dict.  Success results include
    ``ok: True``; failures include ``ok: False`` plus a readable ``error``.
    ``args`` may be a dict, ``None`` or a JSON-object string.  Large results
    are truncated: clipboard reads at 20000 chars, window text at
    ``max_chars`` (default 12000 / max 20000), window lists at 50 entries.
    """

    try:
        if not isinstance(name, str) or name not in TOOL_NAMES:
            return {"ok": False, "error": f"未知工具：{name!r}"}
        parsed_args, arg_error = _coerce_args(name, args)
        if arg_error is not None:
            return arg_error
        assert parsed_args is not None

        if name == "get_windows":
            include_own = _as_bool(parsed_args.get("include_own", True), True)
            windows = list_windows(include_own=include_own)
            result: dict = {"ok": True, "count": len(windows), "windows": windows}
        elif name == "focus_window":
            target = parsed_args.get("target")
            result = focus_window(target)
        elif name == "read_clipboard":
            text = read_clipboard()
            if not isinstance(text, str):
                text = "" if text is None else str(text)
            truncated = len(text) > MAX_CLIPBOARD_CHARS
            result = {
                "ok": True,
                "text": text[:MAX_CLIPBOARD_CHARS],
                "length": len(text),
                "truncated": truncated,
            }
        elif name == "write_clipboard":
            text = parsed_args.get("text")
            if not isinstance(text, str):
                return {"ok": False, "error": "write_clipboard 需要字符串参数 text"}
            if len(text) > MAX_CLIPBOARD_CHARS:
                return {
                    "ok": False,
                    "error": f"剪贴板内容过长（{len(text)} 字），最多写入 {MAX_CLIPBOARD_CHARS} 字",
                }
            ok = write_clipboard(text)
            result = {"ok": bool(ok), "length": len(text)}
        elif name == "read_window":
            target = parsed_args.get("target")
            max_chars = _clamp_window_text_chars(
                parsed_args.get("max_chars", DEFAULT_WINDOW_TEXT_CHARS),
                DEFAULT_WINDOW_TEXT_CHARS,
            )
            result = read_window_text(target=target, max_chars=max_chars)
        elif name == "open_url":
            url = parsed_args.get("url")
            if not isinstance(url, str):
                return {"ok": False, "url": "", "error": "open_url 需要字符串参数 url"}
            result = open_url(url)
        else:  # pragma: no cover - guarded by TOOL_NAMES above
            return {"ok": False, "error": f"未知工具：{name!r}"}
    except Exception as exc:
        return {"ok": False, "error": f"{name} 执行失败：{exc}"}
    return _json_safe(result)


# --------------------------------------------------------------------------- #
# Explicit-command fast path (try_structured_command)
# --------------------------------------------------------------------------- #
# Philosophy: only *complete, imperative, unambiguous* commands are matched
# (anchored full-string regexes).  Anything that needs the realtime model
# (summaries, translations, references like "这段文字"/"this", compound
# instructions, app launching, non-http URLs, ...) returns None.  For terse
# "switch to X" commands without the word "window", X must match an actually
# existing visible window title before we claim the command.

_ZH_PREFIX = r"(?:(?:请|麻烦|劳驾|你|您|帮我|帮忙|给我|能不能|能否|可以|可不可以|麻烦你|请你|我想|我要|我需要|让|一下)\s*)*"
_EN_PREFIX = r"(?:(?:please|kindly|can\s+you|could\s+you|would\s+you|will\s+you|help\s+me|i\s+want\s+to|i'd\s+like\s+to|i\s+would\s+like\s+to)\s+)*"
_ZH_TAIL = r"[吧呗呀啊哦呢吗]*[。.!！?？~～]*"
_EN_TAIL = r"[.!?]*"

_URL_CHARS = r"[A-Za-z0-9\-._~:/?#\[\]@!$&()*+,;=%]+"
_URL_PATTERN = rf"https?://{_URL_CHARS}"

# ---- open URL --------------------------------------------------------------
_ZH_OPEN_URL = re.compile(
    rf"{_ZH_PREFIX}(?:(?:在|用)?浏览器(?:中|里|上)?\s*)?(?:打开|访问|浏览|前往|进入|跳转到?)(?:一下)?\s*"
    rf"(?:网址|网页|链接|网站|页面|url|URL)?\s*[:：]?\s*(?P<url>{_URL_PATTERN})\s*{_ZH_TAIL}"
)
_EN_OPEN_URL = re.compile(
    rf"{_EN_PREFIX}(?:open|visit|browse|go\s+to|navigate\s+to|load)\s+(?:(?:the|this|that)\s+)?"
    rf"(?:(?:web\s*)?(?:site|page|link|url|address)\s+)?(?P<url>{_URL_PATTERN}){_EN_TAIL}",
    re.IGNORECASE,
)


def _clean_url(url: str) -> str:
    value = url.strip()
    while value and value[-1] in ".,;:!?":
        value = value[:-1]
    while value.endswith(")") and value.count(")") > value.count("("):
        value = value[:-1]
    return value


def _parse_open_url(text: str) -> tuple[str, dict] | None:
    for rx in (_ZH_OPEN_URL, _EN_OPEN_URL):
        match = rx.fullmatch(text)
        if match:
            return ("open_url", {"url": _clean_url(match.group("url"))})
    return None


# ---- clipboard read --------------------------------------------------------
_ZH_READ_CLIP = re.compile(
    rf"{_ZH_PREFIX}(?:"
    r"(?:读取|读一下|读下|读出来|读出|读|查看|看看|看一下|看下|显示|获取|取得|打印|复制出来|粘贴出来)(?:一下)?\s*"
    r"(?:系统|电脑|Windows)?\s*剪贴板(?:里|中|里面|上|上面)?(?:的)?(?:内容|文字|文本)?"
    r"(?:是什么|有什么|是啥|写了什么|写了啥)?"
    r"|(?:系统)?剪贴板(?:里|中|里面|上|上面)?(?:的)?(?:内容|文字|文本)?(?:是什么|有什么|是啥|写了什么|写了啥)(?:内容|文字|文本)?"
    r"|(?:系统)?剪贴板(?:内容|文字|文本)"
    r"|(?:把|将)(?:系统)?剪贴板(?:里|中|里面)?(?:的)?(?:内容|文字|文本)?"
    r"(?:读出来|读出|读一下|读下|读给我听|念出来|打印出来|显示出来|显示一下)"
    rf"){_ZH_TAIL}"
)
_EN_READ_CLIP = re.compile(
    rf"{_EN_PREFIX}(?:"
    r"(?:read|show|display|get|check|view|print|fetch|see)\s+(?:me\s+)?(?:the\s+|my\s+)?(?:system\s+)?clipboard(?:\s+(?:contents?|text|data))?"
    r"|(?:what(?:'s| is| are)|tell\s+me\s+what(?:'s| is)|whats)\s+(?:in|on)\s+(?:the\s+|my\s+)?clipboard(?:\s+right\s+now)?"
    rf"){_EN_TAIL}",
    re.IGNORECASE,
)


def _parse_read_clipboard(text: str) -> tuple[str, dict] | None:
    if _ZH_READ_CLIP.fullmatch(text) or _EN_READ_CLIP.fullmatch(text):
        return ("read_clipboard", {})
    return None


# ---- clipboard write -------------------------------------------------------
_ZH_WRITE_PUT = re.compile(
    rf"{_ZH_PREFIX}(?:把|将)\s*(?P<text>.+?)\s*"
    r"(?:复制|写入|写到|写进|放到|放进|放入|放置|粘贴|粘贴到|保存|存到|存进|加到|添加|加入|放)"
    r"(?:到|进|入|至|在)?\s*(?:系统|电脑|Windows)?\s*剪贴板(?:里|中|里面|内|上面|上)?\s*" + _ZH_TAIL
)
_ZH_WRITE_COLON = re.compile(
    rf"{_ZH_PREFIX}(?:复制|写入|写到|写进|写|放|放置|粘贴|保存|添加|存)(?:到|进|入|至)?\s*(?:系统)?\s*剪贴板(?:里|中|里面|内)?"
    r"(?:\s*[:：,，]\s*|\s+)(?P<text>.+?)\s*" + _ZH_TAIL
)
_ZH_WRITE_SET = re.compile(
    rf"{_ZH_PREFIX}(?:把|将)?\s*(?:系统)?\s*剪贴板(?:的)?(?:内容|文字|文本)?\s*"
    r"(?:设置|设定|设|改|修改|换|替换)(?:为|成|到|内容为|内容是)?\s*[:：]?\s*(?P<text>.+?)\s*" + _ZH_TAIL
)
_ZH_WRITE_SET2 = re.compile(
    rf"{_ZH_PREFIX}(?:设置|设定|设|修改|改|换|替换)\s*(?:系统)?\s*剪贴板(?:的)?(?:内容|文字|文本)?\s*"
    r"(?:为|成|到|内容为|内容是)\s*[:：]?\s*(?P<text>.+?)\s*" + _ZH_TAIL
)
_ZH_WRITE_CLEAR = re.compile(
    rf"{_ZH_PREFIX}(?:"
    r"(?:清空|清除|清理|清掉|清一下|删除|删掉)(?:系统)?剪贴板(?:的)?(?:所有)?(?:内容|文字|文本)?"
    r"|(?:把|将)(?:系统)?剪贴板(?:的)?(?:内容|文字|文本)?(?:清空|清除|清理|清掉)"
    rf"){_ZH_TAIL}"
)
_EN_WRITE_VERB = r"(?:copy|write|put|place|paste|save|add|set)"
_EN_WRITE = [
    re.compile(
        rf"{_EN_PREFIX}{_EN_WRITE_VERB}\s+(?P<text>.+?)\s+(?:to|into|in|on|onto)\s+(?:the\s+|my\s+)?(?:system\s+)?clipboard{_EN_TAIL}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"{_EN_PREFIX}{_EN_WRITE_VERB}\s+(?:to|into|in|on|onto)\s+(?:the\s+|my\s+)?(?:system\s+)?clipboard(?:\s*[:,-]\s*|\s+)(?P<text>.+?){_EN_TAIL}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"{_EN_PREFIX}set\s+(?:the\s+|my\s+)?(?:system\s+)?clipboard\s+(?:to|as|=|:)\s*(?P<text>.+?){_EN_TAIL}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"{_EN_PREFIX}(?:write|put|place|set)\s+(?:the\s+|my\s+)?(?:system\s+)?clipboard\s+(?:content|text)\s+(?:to|as|=|:)\s*(?P<text>.+?){_EN_TAIL}",
        re.IGNORECASE,
    ),
]
_EN_WRITE_CLEAR = re.compile(
    rf"{_EN_PREFIX}(?:clear|empty|wipe|reset)\s+(?:the\s+|my\s+)?(?:system\s+)?clipboard(?:\s+(?:contents?|text))?{_EN_TAIL}",
    re.IGNORECASE,
)

_QUOTE_PAIRS = (
    ('"', '"'),
    ("'", "'"),
    ("“", "”"),
    ("‘", "’"),
    ("「", "」"),
    ("『", "』"),
    ("`", "`"),
    ("《", "》"),
)
# Unquoted clipboard text that looks computed/referential is left to the
# realtime model; quoted literals bypass these guards.
_ZH_UNSAFE_TEXT_RE = re.compile(
    r"翻译|总结|概括|摘要|改写|润色|扩写|续写|生成|撰写|编写|整理|提取|识别|解释|回答|计算|算一下|算出来|结果|答案|"
    r"这段|这句|这篇|这个|那个|这些|那些|这份|那份|这种|那种|这里|那里|上面|下面|前面|刚才|之前|以上|以下|它|"
    r"改成|转成|转换为|变成|换成|写成|查一下|搜索|找一下|剪贴板|窗口|页面|内容|正文|全文|原文|材料|文章|今天|当前|现在|"
    r"文件|图片|截图|邮件|密码|链接|网址|标题|路径"
)
_EN_UNSAFE_TEXT_RE = re.compile(
    r"\b(?:this|that|these|those|it|them|the\s+(?:text|content|contents|sentence|paragraph|message|result|answer|translation|summary|above|following|previous)|"
    r"result|answer|translation|summary|translate|summari[sz]e|rewrite|generate|write|explain|compute|calculate|above|previous|following|what\s+i\s+said)\b",
    re.IGNORECASE,
)
_EN_REFERENTIAL_PREFIX_RE = re.compile(r"^(?:the|my|our|this|that|these|those|its)\b", re.IGNORECASE)


def _strip_wrapping_quotes(text: str) -> tuple[str, bool]:
    """Strip one matching pair of wrapping quotes; report whether it was quoted."""

    value = text.strip()
    for left, right in _QUOTE_PAIRS:
        if len(value) >= 2 and value.startswith(left) and value.endswith(right):
            inner = value[len(left): len(value) - len(right)].strip()
            if inner and left not in inner and right not in inner:
                return inner, True
            if inner:
                return value, True
    return value, False


def _finalize_clipboard_text(raw: str) -> str | None:
    value, quoted = _strip_wrapping_quotes(raw.strip())
    value = value.strip()
    if not value:
        return None
    if len(value) > MAX_CLIPBOARD_CHARS:
        return None
    if not quoted and (
        _ZH_UNSAFE_TEXT_RE.search(value)
        or _EN_UNSAFE_TEXT_RE.search(value)
        or _EN_REFERENTIAL_PREFIX_RE.search(value)
    ):
        return None
    return value


def _parse_write_clipboard(text: str) -> tuple[str, dict] | None:
    if _ZH_WRITE_CLEAR.fullmatch(text) or _EN_WRITE_CLEAR.fullmatch(text):
        return ("write_clipboard", {"text": ""})
    for rx in (_ZH_WRITE_PUT, _ZH_WRITE_COLON, _ZH_WRITE_SET, _ZH_WRITE_SET2):
        match = rx.fullmatch(text)
        if match:
            value = _finalize_clipboard_text(match.group("text"))
            if value is not None:
                return ("write_clipboard", {"text": value})
            return None
    for rx in _EN_WRITE:
        match = rx.fullmatch(text)
        if match:
            value = _finalize_clipboard_text(match.group("text"))
            if value is not None:
                return ("write_clipboard", {"text": value})
            return None
    return None


# ---- list windows ----------------------------------------------------------
_LIST_MARK = r"(?:(?:当前|现在|目前|所有|全部|打开的|已打开的|正在运行的|可见的|桌面上的|桌面上|的)\s*)*"
_ZH_LIST_WINDOWS = re.compile(
    rf"{_ZH_PREFIX}(?:"
    r"(?:列出|列一下|列下|列出来|列举|枚举|列|显示)(?:一下)?\s*" + _LIST_MARK + r"窗口(?:列表)?"
    r"|(?:查看|看看|看一下|看下|查一下|查下|给我看看|给我看下)(?:一下)?\s*(?:当前|现在|目前)?\s*(?:的)?窗口列表"
    r"|(?:查看|看看|看一下|看下|查一下|查下)(?:一下)?\s*(?:当前|现在|目前)?\s*"
    r"(?:所有|全部|打开的|已打开的|正在运行的|可见的|桌面上的|桌面上)(?:(?:的|打开的|已打开的|正在运行的|可见的)\s*)*窗口(?:列表)?"
    r"|(?:看看|看一下|看下|查看|查一下|列一下|列下|列出)?(?:当前|现在|目前)?(?:都)?(?:有哪些|有什么|有多少个?)(?:打开的|开着的|可见的)?窗口"
    r"|(?:当前|现在|目前)?(?:都)?(?:打开了|开着|有)(?:哪些|什么|几个)窗口"
    rf"){_ZH_TAIL}"
)
_EN_LIST_WINDOWS = re.compile(
    rf"{_EN_PREFIX}(?:"
    r"(?:list|show|display|enumerate|get|see|view|check)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?(?:open\s+|opened\s+|visible\s+|current\s+)?"
    r"(?:windows(?:\s+list)?|window\s+list)(?:\s+(?:on\s+the\s+screen|right\s+now|currently))?"
    r"|(?:what|which)\s+(?:windows?|apps?)\s+(?:are\s+)?(?:currently\s+)?(?:open|opened|running)(?:\s+right\s+now)?"
    rf"){_EN_TAIL}",
    re.IGNORECASE,
)


def _parse_list_windows(text: str) -> tuple[str, dict] | None:
    if _ZH_LIST_WINDOWS.fullmatch(text) or _EN_LIST_WINDOWS.fullmatch(text):
        return ("get_windows", {})
    return None


# ---- read current window text ----------------------------------------------
_ZH_WIN_REF = r"(?:当前|前台|活动|这个|现在的?|正在使用的?)"
_ZH_READ_WINDOW = re.compile(
    rf"{_ZH_PREFIX}(?:"
    r"(?:读取|读一下|读下|读出来|读出|读|查看|看看|看一下|看下|获取|提取|识别|显示|念出|念一下)(?:一下)?\s*"
    + _ZH_WIN_REF + r"(?:的)?\s*窗口(?:里|中|上|里面)?(?:的)?\s*(?:所有|全部|主要)?\s*"
    r"(?:文字|文本|内容|信息|写了什么|写了啥|写的内容)?(?:是什么|有什么|是啥|写了什么|写了啥)?"
    r"|" + _ZH_WIN_REF + r"(?:的)?\s*窗口(?:里|中|上|里面)?(?:的)?\s*(?:文字|文本|内容)(?:是什么|有什么|是啥|写了什么|写了啥)?"
    r"|" + _ZH_WIN_REF + r"(?:的)?\s*窗口(?:里|中|上|里面)?(?:都)?(?:写了什么|写了啥|有什么文字|有什么内容|有什么|是什么|显示的是什么|显示什么)"
    r"|(?:把|将)" + _ZH_WIN_REF + r"(?:的)?\s*窗口(?:里|中|里面)?(?:的)?\s*(?:文字|文本|内容)(?:读出来|读出|读一下|读下|提取出来|提取|打印出来|显示出来)"
    rf"){_ZH_TAIL}"
)
_EN_READ_WINDOW = re.compile(
    rf"{_EN_PREFIX}(?:"
    r"(?:read|show|get|extract|display|dump|print|view|see|capture)(?:\s+me)?\s+(?:(?:the|all|the\s+whole)\s+)?"
    r"(?:(?:text|contents?|content|words?)\s+)?(?:(?:of|from|in|on)\s+)?(?:the\s+|this\s+|my\s+)?"
    r"(?:current|active|foreground|focused|front|this|the)\s+window(?:['’]s)?(?:\s+(?:text|contents?|content|words?))?"
    r"|what(?:'s| is)\s+(?:in|on)\s+(?:the\s+|my\s+)?(?:current|active|foreground|front|this)\s+window"
    rf"){_EN_TAIL}",
    re.IGNORECASE,
)


def _parse_read_window(text: str) -> tuple[str, dict] | None:
    if _ZH_READ_WINDOW.fullmatch(text) or _EN_READ_WINDOW.fullmatch(text):
        return ("read_window", {})
    return None


# ---- focus window ----------------------------------------------------------
_ZH_SWITCH_VERB = r"(?:切换|切回|切(?!换)|转回|转到|转|跳转|回到|返回|激活|聚焦|调出|唤出|唤醒|显示)"
_ZH_FOCUS_EXPLICIT = [
    # 切换到标题为 X 的窗口 / 激活名为 X 的窗口
    re.compile(
        rf"{_ZH_PREFIX}{_ZH_SWITCH_VERB}(?:到|至|回)?\s*(?:窗口\s*)?(?:的)?\s*(?:标题为|标题是|名为|名字叫|名字是|叫做|叫)\s*"
        r"[“\"'「『]?(?P<t>.+?)[”\"'」』]?\s*(?:的)?\s*窗口\s*" + _ZH_TAIL
    ),
    # 切换到窗口 X / 激活窗口：X / 切换窗口到 X
    re.compile(
        rf"{_ZH_PREFIX}{_ZH_SWITCH_VERB}(?:到|至|回)?\s*窗口\s*(?:到|至|为|成)?\s*[:：]?\s*[“\"'「『]?(?P<t>.+?)[”\"'」』]?\s*{_ZH_TAIL}"
    ),
    # 切换到 X 窗口 / 激活 X 窗口
    re.compile(
        rf"{_ZH_PREFIX}{_ZH_SWITCH_VERB}(?:到|至|回)?\s*[“\"'「『]?(?P<t>.+?)[”\"'」』]?\s*(?:这个|那个|的)?\s*窗口(?:上|中|里)?(?:来|去)?\s*{_ZH_TAIL}"
    ),
    # 切换窗口到 X / 切换窗口 X
    re.compile(
        rf"{_ZH_PREFIX}(?:切换|切|转)\s*窗口\s*(?:到|至|为|成)?\s*[:：]?\s*[“\"'「『]?(?P<t>.+?)[”\"'」』]?\s*{_ZH_TAIL}"
    ),
    # 把 X 窗口切到前台 / 将 X 切到前台
    re.compile(
        rf"{_ZH_PREFIX}(?:把|将)\s*[“\"'「『]?(?P<t>.+?)[”\"'」』]?\s*(?:这个|那个|的)?\s*(?:窗口|界面|应用)?\s*(?:窗口)?\s*"
        r"(?:切换|切|转|激活|调|置|放|拉|提到|提)?(?:到|至|出)?\s*(?:前台|最前面|最前|前面|顶层|当前)\s*" + _ZH_TAIL
    ),
    # X 窗口切到前台
    re.compile(
        rf"{_ZH_PREFIX}[“\"'「『]?(?P<t>.+?)[”\"'」』]?\s*(?:这个|那个|的)?\s*窗口\s*"
        r"(?:切换|切|转|激活|调到|切到|切换到)(?:到|至)?\s*(?:前台|最前面|最前|前面|顶层)\s*" + _ZH_TAIL
    ),
]
_ZH_FOCUS_IMPLICIT = re.compile(
    rf"{_ZH_PREFIX}{_ZH_SWITCH_VERB}(?:到|至|回)?\s*[“\"'「『]?(?P<t>[^，。！？,.!?]+?)[”\"'」』]?\s*(?:这个|那个)?(?:窗口)?\s*{_ZH_TAIL}"
)
_EN_FOCUS_EXPLICIT = [
    # switch to the X window / focus the X window
    re.compile(
        rf"{_EN_PREFIX}(?:switch|change|go|jump|move|return)(?:\s+over)?\s+to\s+(?:the\s+|this\s+|that\s+)?(?:titled\s+|named\s+|called\s+)?(?P<t>.+?)\s+(?:app\s+)?window{_EN_TAIL}",
        re.IGNORECASE,
    ),
    re.compile(
        rf"{_EN_PREFIX}(?:focus|activate|raise|restore|bring\s+up|show)\s+(?:the\s+|this\s+)?(?:(?:app\s+)?window\s+)?(?:titled\s+|named\s+|called\s+)?(?P<t>.+?)\s+(?:app\s+)?window{_EN_TAIL}",
        re.IGNORECASE,
    ),
    # focus window X / switch to the window titled X
    re.compile(
        rf"{_EN_PREFIX}(?:switch|change|go|jump|move|return|focus|activate|raise|restore|bring\s+up)\s+(?:over\s+)?(?:to\s+)?(?:the\s+)?window\s+"
        rf"(?:titled\s+|named\s+|called\s+)?[“\"'「]?(?P<t>.+?)[”\"'」]?{_EN_TAIL}",
        re.IGNORECASE,
    ),
    # bring X to the front
    re.compile(
        rf"{_EN_PREFIX}(?:bring|pull|move|switch|put|take)\s+(?:the\s+)?[“\"'「]?(?P<t>.+?)[”\"'」]?(?:\s+(?:app\s+)?window)?\s+"
        rf"(?:to\s+the\s+front|to\s+front|forward|to\s+the\s+foreground|to\s+foreground){_EN_TAIL}",
        re.IGNORECASE,
    ),
]
_EN_FOCUS_IMPLICIT = re.compile(
    rf"{_EN_PREFIX}(?:switch|change|go|jump|move|return)(?:\s+over)?\s+to\s+(?:the\s+)?(?P<t>[^,.!?]+?){_EN_TAIL}"
    rf"|{_EN_PREFIX}(?:focus|activate)\s+(?:the\s+)?(?P<t2>[^,.!?]+?){_EN_TAIL}",
    re.IGNORECASE,
)
_FOCUS_REJECT_TARGETS = {
    "下一个", "上一个", "下一个窗口", "上一个窗口", "别的", "别的窗口", "其他", "其他窗口", "另一个", "另一个窗口",
    "next", "next window", "previous", "previous window", "another", "another window", "other", "other window",
    "last", "last window", "桌面", "desktop", "专注模式", "focus mode",
}
_FOCUS_TARGET_BREAK_RE = re.compile(r"[，,。；;]|并|然后|同时|顺便|再|以及")


def _is_quoted(raw: str) -> bool:
    value = raw.strip()
    return any(
        len(value) >= 2 and value.startswith(left) and value.endswith(right)
        for left, right in (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"), ("「", "」"), ("『", "』"))
    )


def _clean_focus_target(raw: str) -> str:
    target = (raw or "").strip()
    for left, right in (('"', '"'), ("'", "'"), ("“", "”"), ("‘", "’"), ("「", "」"), ("『", "』")):
        if len(target) >= 2 and target.startswith(left) and target.endswith(right):
            target = target[1:-1].strip()
            break
    target = re.sub(r"\s*(?:这个|那个)?\s*窗口$", "", target).strip()
    target = re.sub(r"^(?:the|a|an)\s+", "", target, flags=re.IGNORECASE).strip()
    target = re.sub(r"\s+(?:app|window)$", "", target, flags=re.IGNORECASE).strip()
    target = target.strip("“”\"'‘’「」『』 ").strip()
    return target


def _window_exists(query: str) -> bool:
    """True when ``query`` matches an actually existing visible window title."""

    try:
        windows = list_windows(include_own=True)
    except Exception:
        return False
    return _choose_window(windows, query) is not None


def _accept_focus_target(raw: str) -> tuple[str, dict] | None:
    quoted = _is_quoted(raw)
    target = _clean_focus_target(raw)
    if not target or target.casefold() in _FOCUS_REJECT_TARGETS:
        return None
    # Unquoted targets containing instruction connectors/punctuation are
    # compound requests ("切换到微信并最大化"); leave them to the realtime model.
    if not quoted and _FOCUS_TARGET_BREAK_RE.search(target):
        return None
    return ("focus_window", {"target": target})


def _parse_focus_window(text: str) -> tuple[str, dict] | None:
    for rx in _ZH_FOCUS_EXPLICIT:
        match = rx.fullmatch(text)
        if match:
            return _accept_focus_target(match.group("t"))
    for rx in _EN_FOCUS_EXPLICIT:
        match = rx.fullmatch(text)
        if match:
            return _accept_focus_target(match.group("t"))
    match = _ZH_FOCUS_IMPLICIT.fullmatch(text)
    if match:
        accepted = _accept_focus_target(match.group("t"))
        if accepted is not None and _window_exists(accepted[1]["target"]):
            return accepted
        return None
    match = _EN_FOCUS_IMPLICIT.fullmatch(text)
    if match:
        raw = match.group("t") or match.group("t2") or ""
        accepted = _accept_focus_target(raw)
        if accepted is not None and _window_exists(accepted[1]["target"]):
            return accepted
        return None
    return None


_COMMAND_PARSERS = (
    _parse_open_url,
    _parse_write_clipboard,
    _parse_read_clipboard,
    _parse_list_windows,
    _parse_read_window,
    _parse_focus_window,
)


def _parse_structured_command(raw: str) -> tuple[str, dict] | None:
    for parser in _COMMAND_PARSERS:
        parsed = parser(raw)
        if parsed is not None:
            return parsed
    return None


def try_structured_command(text: str) -> dict | None:
    """Fast-path parser for explicit system commands.

    Recognises only complete, unambiguous commands for the six structured
    tools: list windows, read/write/clear clipboard, switch to a window, read
    the current window's text, and open an http(s) URL.  Returns
    ``{"name", "args", "result"}`` (``result`` is the :func:`dispatch` output)
    or ``None`` when the utterance is not one of those commands.  Ambiguous,
    referential, compound or natural-language requests always return ``None``
    so they stay with the realtime model.  This function never raises.
    """

    if not isinstance(text, str):
        return None
    raw = text.strip()
    if not raw or len(raw) > MAX_CLIPBOARD_CHARS:
        return None
    try:
        parsed = _parse_structured_command(raw)
    except Exception:
        return None
    if parsed is None:
        return None
    name, args = parsed
    try:
        result = dispatch(name, args)
    except Exception as exc:  # dispatch already catches; belt and braces
        result = {"ok": False, "error": f"{name} 执行失败：{exc}"}
    if not isinstance(result, dict):
        result = {"ok": False, "error": f"{name} 返回了意外的结果类型"}
    return {"name": name, "args": args, "result": _json_safe(result)}


__all__ = [
    "SystemToolError",
    "MAX_WINDOWS",
    "MAX_CLIPBOARD_CHARS",
    "DEFAULT_WINDOW_TEXT_CHARS",
    "MAX_WINDOW_TEXT_CHARS",
    "UIA_TIMEOUT_SECONDS",
    "SOURCE_UIA",
    "SOURCE_UNAVAILABLE",
    "TOOL_NAMES",
    "STRUCTURED_TOOLS",
    "read_clipboard",
    "write_clipboard",
    "list_windows",
    "get_foreground_window",
    "focus_window",
    "read_window_text",
    "open_url",
    "dispatch",
    "try_structured_command",
]

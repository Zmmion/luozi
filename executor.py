"""Real Windows mouse/keyboard executor for Realtime Deck.

All coordinates exposed to the model are normalized to 0..1000 on the
captured primary monitor. This module converts them to physical pixels and
uses PyAutoGUI / Win32 SendInput to perform the real action.

The executor deliberately checks an abort event between chars/steps so the
user's Stop button (or Esc twice) interrupts a running action promptly.
"""

from __future__ import annotations

import ctypes
import os
import re
import threading
import time
from ctypes import wintypes
from typing import Any

if os.name == "nt":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # per-monitor DPI aware
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

import pyautogui

pyautogui.FAILSAFE = True
pyautogui.PAUSE = 0.06


class ActionAborted(RuntimeError):
    pass


KEY_ALIASES = {
    "control": "ctrl",
    "cmd": "win",
    "command": "win",
    "super": "win",
    "windows": "win",
    "win": "win",
    "option": "alt",
    "return": "enter",
    "esc": "escape",
    "del": "delete",
    "ins": "insert",
    "pgup": "pageup",
    "pgdn": "pagedown",
    "spacebar": "space",
}

ACTION_NAMES = {
    "mouse_move",
    "click",
    "click_here",
    "click_text",
    "open_app",
    "type_text",
    "press_key",
    "scroll",
    "drag",
    "wait",
    "finish",
}


class _Keyboard(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _Mouse(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _InputUnion(ctypes.Union):
    _fields_ = [("ki", _Keyboard), ("mi", _Mouse)]


class _Input(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wintypes.DWORD), ("u", _InputUnion)]


KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
INPUT_KEYBOARD = 1


def _send_unicode_text(text: str, abort: threading.Event | None = None) -> None:
    """Type arbitrary Unicode text as KEYEVENTF_UNICODE input (no clipboard)."""
    if os.name != "nt":
        pyautogui.write(text, interval=0.01)
        return
    user32 = ctypes.windll.user32
    pending: list[_Input] = []

    def flush() -> None:
        nonlocal pending
        if pending:
            arr = (_Input * len(pending))(*pending)
            user32.SendInput(len(pending), arr, ctypes.sizeof(_Input))
            pending = []

    for ch in text:
        if abort is not None and abort.is_set():
            raise ActionAborted("用户已停止执行")
        if ch == "\n":
            flush()
            pyautogui.press("enter")
            continue
        if ch == "\r":
            continue
        if ch == "\t":
            flush()
            pyautogui.press("tab")
            continue
        units = ch.encode("utf-16-le")
        for i in range(0, len(units), 2):
            code = int.from_bytes(units[i : i + 2], "little")
            down = _Input(type=INPUT_KEYBOARD, ki=_Keyboard(0, code, KEYEVENTF_UNICODE, 0, 0))
            up = _Input(type=INPUT_KEYBOARD, ki=_Keyboard(0, code, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP, 0, 0))
            pending.extend((down, up))
            if len(pending) >= 64:
                flush()
        time.sleep(0.001)
    flush()


def _paste_text(text: str, abort: threading.Event | None = None) -> None:
    """Insert text atomically via clipboard paste.

    WinUI Notepad can reorder/drop simulated KEYEVENTF_UNICODE characters
    that arrive without delays. Clipboard paste is immediate and keeps the
    exact text, including Chinese. The previous text clipboard is restored
    after a short delay so the user's clipboard is not left overwritten.
    """
    import pyperclip

    old: str | None = None
    had_old = False
    try:
        old = pyperclip.paste()
        had_old = isinstance(old, str)
    except Exception:
        had_old = False
    try:
        pyperclip.copy(text)
        time.sleep(0.05)
        if abort is not None and abort.is_set():
            raise ActionAborted("用户已停止执行")
        pyautogui.hotkey("ctrl", "v")
        # Let the target app consume the clipboard before restoring it.
        time.sleep(max(0.22, min(1.0, len(text) * 0.006)))
    finally:
        if had_old and old is not None:
            try:
                pyperclip.copy(old)
            except Exception:
                pass


class WindowsActionExecutor:
    def __init__(self) -> None:
        self.monitor_left = 0
        self.monitor_top = 0
        self.monitor_width = 2560
        self.monitor_height = 1600
        self.actions_done = 0
        self.last_action = ""

    def set_monitor(self, left: int, top: int, width: int, height: int) -> None:
        self.monitor_left = int(left)
        self.monitor_top = int(top)
        self.monitor_width = max(1, int(width))
        self.monitor_height = max(1, int(height))

    def _abspoint(self, x: Any, y: Any) -> tuple[int, int]:
        try:
            nx = float(x)
            ny = float(y)
        except (TypeError, ValueError):
            raise ValueError("x and y must be numbers in 0..1000")
        nx = max(0.0, min(1000.0, nx))
        ny = max(0.0, min(1000.0, ny))
        return (
            self.monitor_left + round(nx / 1000.0 * self.monitor_width),
            self.monitor_top + round(ny / 1000.0 * self.monitor_height),
        )

    @staticmethod
    def _sleep(seconds: float, abort: threading.Event | None) -> None:
        end = time.monotonic() + max(0.0, seconds)
        while True:
            if abort is not None and abort.is_set():
                raise ActionAborted("用户已停止执行")
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(0.05, left))

    @staticmethod
    def _key(key: str) -> str:
        k = str(key).strip().lower()
        return KEY_ALIASES.get(k, k)

    def _key_combo(self, combo: str, abort: threading.Event | None) -> None:
        parts = [p.strip() for p in str(combo).split("+") if p.strip()]
        if not parts:
            raise ValueError("key is empty")
        keys = [self._key(p) for p in parts]
        # pyautogui.hotkey handles modifier down/up in order.
        if abort is not None and abort.is_set():
            raise ActionAborted("用户已停止执行")
        pyautogui.hotkey(*keys) if len(keys) > 1 else pyautogui.press(keys[0])

    @staticmethod
    def _known_folder(csidl: int) -> str:
        """Return a Windows known folder (Desktop / Start Menu / Programs)."""
        if os.name != "nt":
            return ""
        try:
            buf = ctypes.create_unicode_buffer(260)
            # SHGetFolderPathW(HWND, CSIDL, token, flags, path)
            if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf) == 0:
                return buf.value
        except Exception:
            pass
        return ""

    @staticmethod
    def _norm_app(text: str) -> str:
        return re.sub(r"[\s_\-.·()（）]+", "", str(text)).lower()

    def _find_shortcut(self, query: str) -> Path | None:
        from pathlib import Path

        q = self._norm_app(query)
        if not q:
            return None
        dirs: list[Path] = []
        # CSIDL_DESKTOPDIRECTORY / CSIDL_COMMON_DESKTOPDIRECTORY /
        # CSIDL_PROGRAMS / CSIDL_COMMON_PROGRAMS.
        for csidl in (0x0010, 0x0019, 0x0002, 0x0017):
            p = self._known_folder(csidl)
            if p:
                dirs.append(Path(p))
        # Also include the current desktop (covers redirected profiles).
        try:
            from pathlib import Path as _P
            for p in (_P.home() / "Desktop", _P(os.environ.get("USERPROFILE", "")) / "Desktop"):
                if p.exists():
                    dirs.append(p)
        except Exception:
            pass
        best: tuple[int, Path] | None = None
        seen: set[str] = set()
        for d in dirs:
            if not d.exists():
                continue
            key = str(d).lower()
            if key in seen:
                continue
            seen.add(key)
            try:
                files = list(d.rglob("*"))
            except Exception:
                continue
            for f in files:
                if f.suffix.lower() not in {".lnk", ".url", ".exe", ".appref-ms"}:
                    continue
                n = self._norm_app(f.stem)
                if not n:
                    continue
                if n == q:
                    score = 0
                elif q in n or n in q:
                    score = abs(len(n) - len(q)) + 1
                else:
                    continue
                if best is None or score < best[0]:
                    best = (score, f)
        return best[1] if best else None

    def _open_app(self, name: str, abort: threading.Event | None = None) -> str:
        """Launch an app named by the user/model.

        Uses the Windows Start search UI via keyboard (Win → type name → Enter).
        This is deliberately NOT a pixel click and NOT ShellExecute: on this
        Windows 11 machine ShellExecute on the MiniMax shortcut silently
        returned while the app did not start, whereas the Start search result
        "MiniMax Code → Enter" launched it reliably. A matching shortcut is
        only used to canonicalize the query (e.g. "MiniMax" → "MiniMax Code").
        """
        name = str(name or "").strip()
        if not name:
            raise ValueError("app name is empty")
        shortcut = self._find_shortcut(name)
        query = shortcut.stem if shortcut is not None else name
        if abort is not None and abort.is_set():
            raise ActionAborted("用户已停止执行")
        pyautogui.press("win")
        self._sleep(0.65, abort)
        _paste_text(query, abort)
        self._sleep(1.35, abort)
        pyautogui.press("enter")
        self._sleep(1.6, abort)
        return f"已通过 Windows 搜索启动应用：{query}。请观察新截图，确认应用窗口是否出现。"

    def run(self, name: str, args: dict[str, Any], abort: threading.Event | None = None) -> dict[str, Any]:
        """Synchronous execution (run in a worker thread). Returns a safe summary."""
        name = str(name)
        if name not in ACTION_NAMES:
            return {"ok": False, "error": f"unknown action {name!r}"}
        if abort is not None and abort.is_set():
            raise ActionAborted("用户已停止执行")
        started = time.monotonic()
        extra: dict[str, Any] = {}
        try:
            if name == "mouse_move":
                ax, ay = self._abspoint(args.get("x"), args.get("y"))
                pyautogui.moveTo(ax, ay, duration=float(args.get("duration", 0.15)))
                detail = f"鼠标移动到 ({ax}, {ay})"
            elif name == "click":
                ax, ay = self._abspoint(args.get("x"), args.get("y"))
                button = str(args.get("button") or "left").lower()
                if button not in {"left", "right", "middle"}:
                    raise ValueError("button must be left/right/middle")
                clicks = max(1, min(3, int(args.get("clicks") or 1)))
                pyautogui.moveTo(ax, ay, duration=float(args.get("duration", 0.12)))
                if abort is not None and abort.is_set():
                    raise ActionAborted("用户已停止执行")
                pyautogui.click(ax, ay, clicks=clicks, interval=0.09, button=button)
                detail = f"{button} 点击 ({ax}, {ay}) ×{clicks}"
            elif name == "click_here":
                # Click at the current pointer position, after the model has
                # visually verified the reticle from mouse_move.
                button = str(args.get("button") or "left").lower()
                if button not in {"left", "right", "middle"}:
                    raise ValueError("button must be left/right/middle")
                clicks = max(1, min(3, int(args.get("clicks") or 1)))
                if abort is not None and abort.is_set():
                    raise ActionAborted("用户已停止执行")
                pos = pyautogui.position()
                pyautogui.click(pos.x, pos.y, clicks=clicks, interval=0.09, button=button)
                detail = f"{button} 点击当前光标位置 ({pos.x}, {pos.y}) ×{clicks}"
            elif name == "open_app":
                app_name = str(args.get("name") or args.get("app") or "").strip()
                detail = self._open_app(app_name, abort)
            elif name == "click_text":
                from grounding import locate_text

                query = str(args.get("text") or "").strip()
                if not query:
                    return {"ok": False, "error": "text query is empty"}
                located = locate_text(query)
                if not located.get("ok"):
                    return {
                        "ok": False,
                        "error": located.get("error", "OCR could not locate text"),
                        "visible_texts": located.get("visible_texts", []),
                    }
                button = str(args.get("button") or "left").lower()
                if button not in {"left", "right", "middle"}:
                    raise ValueError("button must be left/right/middle")
                clicks = max(1, min(3, int(args.get("clicks") or 1)))
                if abort is not None and abort.is_set():
                    raise ActionAborted("用户已停止执行")
                cx, cy = located["center"]
                ax = self.monitor_left + int(round(cx))
                ay = self.monitor_top + int(round(cy))
                self.monitor_width, self.monitor_height = located["native_size"]
                nx = cx / max(1, self.monitor_width) * 1000.0
                ny = cy / max(1, self.monitor_height) * 1000.0
                pyautogui.moveTo(ax, ay, duration=0.12)
                pyautogui.click(ax, ay, clicks=clicks, interval=0.09, button=button)
                extra["point_norm"] = [nx, ny]
                extra["ocr"] = {
                    "matched": located["matched"],
                    "score": located["score"],
                    "elapsed_ms": located["elapsed_ms"],
                }
                detail = (
                    f"OCR定位文字“{located['matched']}”并{button}点击 ×{clicks}"
                    f"（文字中心 {ax}, {ay}）"
                )
            elif name == "type_text":
                text = str(args.get("text") or "")
                if not text:
                    return {"ok": False, "error": "text is empty"}
                _paste_text(text, abort)
                detail = f"输入文本 {text[:80]!r}" + ("…" if len(text) > 80 else "")
            elif name == "press_key":
                key = str(args.get("key") or "")
                self._key_combo(key, abort)
                detail = f"按键 {key}"
            elif name == "scroll":
                amount = int(args.get("amount") or 0)
                if amount == 0:
                    return {"ok": False, "error": "amount must not be 0"}
                if args.get("x") is not None and args.get("y") is not None:
                    ax, ay = self._abspoint(args.get("x"), args.get("y"))
                    pyautogui.moveTo(ax, ay, duration=0.1)
                # Positive amount means scroll DOWN (content moves up).
                pyautogui.scroll(-amount)
                detail = f"滚动 {'向下' if amount > 0 else '向上'} {abs(amount)} 格"
            elif name == "drag":
                x1, y1 = self._abspoint(args.get("from_x"), args.get("from_y"))
                x2, y2 = self._abspoint(args.get("to_x"), args.get("to_y"))
                button = str(args.get("button") or "left").lower()
                pyautogui.moveTo(x1, y1, duration=0.12)
                pyautogui.mouseDown(button=button)
                try:
                    pyautogui.moveTo(x2, y2, duration=float(args.get("duration", 0.3)))
                finally:
                    pyautogui.mouseUp(button=button)
                detail = f"拖动 ({x1}, {y1}) → ({x2}, {y2})"
            elif name == "wait":
                seconds = max(0.0, min(10.0, float(args.get("seconds") or 0.3)))
                self._sleep(seconds, abort)
                detail = f"等待 {seconds:.1f} 秒"
            else:  # finish is handled by the engine, but allow direct use here.
                detail = str(args.get("summary") or "任务完成")
            self.actions_done += 1
            self.last_action = detail
            return {"ok": True, "detail": detail, "elapsed_ms": int((time.monotonic() - started) * 1000), **extra}
        except ActionAborted:
            raise
        except pyautogui.FailSafeException:
            return {"ok": False, "error": "Fail-safe triggered: pointer corner or emergency stop"}
        except Exception as exc:
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

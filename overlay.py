"""落子 Luozi — native always-on-top Windows pure-vision desktop agent overlay.

It connects to the local engine server over WebSocket (127.0.0.1:8766) and
provides the primary desktop UI:

  * frameless, translucent, always-on-top, draggable
  * collapsed compact bar <-> expanded panel
  * start/stop/mute, live status, waveform, transcript
  * visual plan with per-step progress, next-step prediction
  * live execution action feed
  * opens the full browser dashboard on demand

The browser dashboard remains available as a detailed diagnostic view.
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import queue
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable

if os.name == "nt":
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        pass

import tkinter as tk
from tkinter import font as tkfont

from websockets.sync.client import connect as ws_connect

BACKEND = os.environ.get("FREEFALL_DECK_URL", "ws://127.0.0.1:8766/ws")
DASHBOARD = "http://127.0.0.1:8766/"

BG = "#0a1626"
PANEL = "#102337"
PANEL2 = "#0b1b2d"
LINE = "#27445f"
TEXT = "#e9f5ff"
MUTED = "#8eabc7"
Faint = "#5c7b97"
CYAN = "#5be8d2"
BLUE = "#7ea8ff"
VIOLET = "#b3a5ff"
AMBER = "#ffd187"
GREEN = "#7be4ad"
RED = "#ff8796"
TRANSPARENT = "#010203"

PHASE = {
    "idle": ("待机", Faint),
    "connecting": ("连接中", AMBER),
    "listening": ("监听中", CYAN),
    "thinking": ("思考中", VIOLET),
    "planning": ("生成计划", VIOLET),
    "executing": ("自动执行中", AMBER),
    "speaking": ("回答中", BLUE),
    "error": ("连接异常", RED),
    "stopped": ("已停止", MUTED),
    "disconnected": ("等待本地服务", AMBER),
}


def _state_path() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    return Path(base) / "FreefallDeck" / "overlay.json"


class BackendLink:
    def __init__(self, on_event: Callable[[dict[str, Any]], None]) -> None:
        self.on_event = on_event
        self.ws = None
        self.lock = threading.Lock()
        self.stop_evt = threading.Event()
        self.thread = threading.Thread(target=self._run, name="deck-ws", daemon=True)

    def start(self) -> None:
        self.thread.start()

    def _emit(self, ev: dict[str, Any]) -> None:
        self.on_event(ev)

    def _run(self) -> None:
        while not self.stop_evt.is_set():
            try:
                with ws_connect(BACKEND, max_size=32 << 20, open_timeout=4) as ws:
                    with self.lock:
                        self.ws = ws
                    self._emit({"type": "__connected"})
                    while not self.stop_evt.is_set():
                        try:
                            raw = ws.recv(timeout=1.0)
                        except TimeoutError:
                            continue
                        if isinstance(raw, bytes):
                            raw = raw.decode("utf-8", "replace")
                        try:
                            self._emit(json.loads(raw))
                        except Exception:
                            pass
            except Exception:
                with self.lock:
                    self.ws = None
                self._emit({"type": "__disconnected"})
                self.stop_evt.wait(1.2)
            finally:
                with self.lock:
                    self.ws = None

    def send(self, payload: dict[str, Any]) -> bool:
        with self.lock:
            ws = self.ws
            if ws is None:
                return False
            try:
                ws.send(json.dumps(payload, ensure_ascii=False))
                return True
            except Exception:
                return False

    def stop(self) -> None:
        self.stop_evt.set()
        with self.lock:
            ws = self.ws
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass


def rounded(canvas: tk.Canvas, x1: float, y1: float, x2: float, y2: float, r: float, **kw: Any) -> int:
    # True rounded-polygon outline. (Canvas smooth=True on a clipped rectangle
    # bows the straight edges inward and leaves holes in the translucent fill.)
    import math

    r = max(0.0, min(r, (x2 - x1) / 2.0, (y2 - y1) / 2.0))
    points: list[float] = []
    for cx, cy, start in (
        (x2 - r, y1 + r, -90.0),
        (x2 - r, y2 - r, 0.0),
        (x1 + r, y2 - r, 90.0),
        (x1 + r, y1 + r, 180.0),
    ):
        for i in range(8):
            ang = math.radians(start + i * 90.0 / 7.0)
            points.extend((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    return canvas.create_polygon(points, smooth=False, **kw)


class Overlay:
    W = 570
    COLLAPSED_H = 72
    EXPANDED_H = 760

    def __init__(self) -> None:
        self.root = tk.Tk()
        self.root.title("落子 Luozi")
        self.root.overrideredirect(True)
        self.root.configure(bg=TRANSPARENT)
        try:
            self.root.attributes("-transparentcolor", TRANSPARENT)
        except Exception:
            pass
        self.root.attributes("-topmost", True)
        try:
            self.root.attributes("-alpha", 0.985)
        except Exception:
            pass
        self.root.protocol("WM_DELETE_WINDOW", self.close)

        self.canvas = tk.Canvas(self.root, bg=TRANSPARENT, highlightthickness=0, bd=0, relief="flat")
        self.canvas.pack(fill="both", expand=True)
        self.events: "queue.Queue[dict[str, Any]]" = queue.Queue()
        self.link = BackendLink(self.events.put)

        self.status: dict[str, Any] = {"phase": "disconnected", "muted": False, "usage": {}, "actionsDone": 0}
        self.transcripts: list[dict[str, Any]] = []
        self.plan: dict[str, Any] | None = None
        self.prediction: dict[str, Any] | None = None
        self.actions: list[dict[str, Any]] = []
        self.level = 0.0
        self.ws_connected = False
        self.expanded = True
        self.dirty = True
        self.pending_after_drag = False
        self.drag_origin: tuple[int, int] | None = None
        self.bar_items: list[int] = []
        self._anim_t = 0.0
        self._last_phase = None
        self._toast = ""
        self._toast_until = 0.0

        self.font_title = tkfont.Font(family="Microsoft YaHei UI", size=-19, weight="bold")
        self.font_small = tkfont.Font(family="Microsoft YaHei UI", size=-11)
        self.font_body = tkfont.Font(family="Microsoft YaHei UI", size=-13)
        self.font_bold = tkfont.Font(family="Microsoft YaHei UI", size=-14, weight="bold")
        self.font_button = tkfont.Font(family="Microsoft YaHei UI", size=-13, weight="bold")
        self.font_tiny = tkfont.Font(family="Microsoft YaHei UI", size=-10)
        self.font_step = tkfont.Font(family="Microsoft YaHei UI", size=-12, weight="bold")

        # Saved geometry / expanded state.
        saved = self._load_state()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        x = int(saved.get("x", max(20, sw - self.W - 34)))
        y = int(saved.get("y", 90))
        x = max(0, min(sw - self.W, x))
        y = max(0, min(sh - self.COLLAPSED_H, y))
        self.x, self.y = x, y
        self.expanded = bool(saved.get("expanded", True))
        self._apply_geometry()
        self.canvas.bind("<ButtonPress-1>", self.on_press)
        self.canvas.bind("<B1-Motion>", self.on_drag)
        self.canvas.bind("<ButtonRelease-1>", self.on_release)
        self.canvas.bind("<Double-Button-1>", self.on_double)

        self.link.start()
        self.root.after(40, self.poll)
        self._animate()

    # --------------------------------------------------------------- geometry
    def _apply_geometry(self) -> None:
        h = self.EXPANDED_H if self.expanded else self.COLLAPSED_H
        self.root.geometry(f"{self.W}x{h}+{self.x}+{self.y}")
        self.canvas.configure(width=self.W, height=h)

    def _load_state(self) -> dict[str, Any]:
        try:
            return json.loads(_state_path().read_text(encoding="utf-8"))
        except Exception:
            return {}

    def _save_state(self) -> None:
        try:
            p = _state_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps({"x": self.x, "y": self.y, "expanded": self.expanded}), encoding="utf-8")
        except Exception:
            pass

    def _toggle_expand(self, _event: Any = None) -> None:
        self.expanded = not self.expanded
        self._apply_geometry()
        self._save_state()
        self.dirty = True
        return "break"

    # ------------------------------------------------------------------ input
    def _on_button(self, tag: str, event: Any = None) -> str:
        if tag == "startstop":
            if self.status.get("phase") in {"connecting", "listening", "thinking", "planning", "executing", "speaking"}:
                self.link.send({"type": "stop"})
            else:
                self.link.send({"type": "start"})
        elif tag == "mute":
            self.link.send({"type": "mute", "value": not self.status.get("muted")})
        elif tag == "panel":
            webbrowser.open(DASHBOARD)
        elif tag == "collapse":
            self._toggle_expand()
        elif tag == "close":
            self.close()
        self.dirty = True
        return "break"

    def _bind_button(self, tag: str, item: int) -> None:
        self.canvas.tag_bind(item, "<Button-1>", lambda e, t=tag: self._on_button(t, e))
        self.canvas.tag_bind(item, "<Enter>", lambda e: self.canvas.configure(cursor="hand2"))
        self.canvas.tag_bind(item, "<Leave>", lambda e: self.canvas.configure(cursor=""))

    def on_press(self, event: Any) -> None:
        if self._in_drag_zone(event.x, event.y):
            self.drag_origin = (event.x_root - self.x, event.y_root - self.y)
            self.pending_after_drag = False

    def on_drag(self, event: Any) -> None:
        if self.drag_origin is not None:
            self.x = event.x_root - self.drag_origin[0]
            self.y = event.y_root - self.drag_origin[1]
            self.pending_after_drag = True
            self.root.geometry(f"+{self.x}+{self.y}")

    def on_release(self, _event: Any) -> None:
        if self.drag_origin is not None and self.pending_after_drag:
            self._save_state()
        self.drag_origin = None
        self.pending_after_drag = False

    def on_double(self, _event: Any) -> None:
        if not self.expanded:
            self._toggle_expand()

    def _in_drag_zone(self, x: int, y: int) -> bool:
        if y > 50:
            return False
        # Control buttons on the right of the header should not start a drag.
        if x > self.W - 100:
            return False
        return True

    # ----------------------------------------------------------------- events
    def poll(self) -> None:
        changed = False
        try:
            while True:
                ev = self.events.get_nowait()
                if self._handle_event(ev):
                    changed = True
        except queue.Empty:
            pass
        if self._toast and time.time() > self._toast_until:
            self._toast = ""
            changed = True
        if changed or self.dirty:
            self.redraw()
            self.dirty = False
        self.root.after(40, self.poll)

    def _handle_event(self, ev: dict[str, Any]) -> bool:
        kind = ev.get("type", "")
        if kind == "__connected":
            self.ws_connected = True
            self.dirty = True
            return True
        if kind == "__disconnected":
            self.ws_connected = False
            self.status = {**self.status, "phase": "disconnected", "connection": "disconnected"}
            self.dirty = True
            return True
        if kind == "snapshot":
            self.status = ev.get("status") or self.status
            self.transcripts = list(ev.get("transcripts") or [])
            self.plan = ev.get("plan")
            self.prediction = ev.get("prediction")
            self.actions = list(ev.get("actions") or [])
            self.dirty = True
            return True
        if kind == "status":
            self.status = ev.get("status") or self.status
            self.dirty = True
            return True
        if kind == "reset":
            self.transcripts = []
            self.plan = None
            self.prediction = None
            self.actions = []
            self.dirty = True
            return True
        if kind == "transcript":
            item = dict(ev)
            item.pop("type", None)
            idx = next((i for i, x in enumerate(self.transcripts) if x.get("id") == item.get("id")), None)
            if idx is None:
                self.transcripts.append(item)
            else:
                self.transcripts[idx] = item
            self.dirty = True
            return True
        if kind == "plan":
            self.plan = ev.get("plan")
            self.prediction = ev.get("prediction")
            self.dirty = True
            return True
        if kind == "prediction":
            self.prediction = ev.get("prediction")
            self.dirty = True
            return True
        if kind == "level":
            self.level = float(ev.get("value") or 0)
            return False
        if kind == "action":
            a = ev.get("action") or {}
            self.actions.append(a)
            self.actions = self.actions[-30:]
            self.dirty = True
            return True
        if kind == "error":
            self._toast = str(ev.get("message") or "发生错误")[:100]
            self._toast_until = time.time() + 5
            self.dirty = True
            return True
        if kind == "finished":
            self._toast = "任务完成：" + str(ev.get("summary") or "")[:70]
            self._toast_until = time.time() + 4
            self.dirty = True
            return True
        return False

    # ----------------------------------------------------------------- pieces
    def _pill(self, x: int, y: int, label: str, color: str, dot: bool = True) -> int:
        canvas = self.canvas
        font = self.font_small
        tw = font.measure(label)
        w = tw + (30 if dot else 22)
        rounded(canvas, x, y, x + w, y + 26, 13, fill=PANEL2, outline=LINE, width=1)
        if dot:
            canvas.create_oval(x + 11, y + 10, x + 18, y + 17, fill=color, outline="")
        canvas.create_text(x + w - 10, y + 12, text=label, anchor="e", fill=color, font=font)
        return x + w

    def _button(self, tag: str, x1: int, y1: int, x2: int, y2: int, label: str, bg: str, fg: str = "#041b1b", font: tkfont.Font | None = None, outline: str = "") -> None:
        item = rounded(self.canvas, x1, y1, x2, y2, 11, fill=bg, outline=outline or bg, width=1)
        txt = self.canvas.create_text((x1 + x2) / 2, (y1 + y2) / 2, text=label, fill=fg, font=font or self.font_button)
        for i in (item, txt):
            self.canvas.tag_bind(i, "<Button-1>", lambda e, t=tag: self._on_button(t, e))
            self.canvas.tag_bind(i, "<Enter>", lambda e: self.canvas.configure(cursor="hand2"))
            self.canvas.tag_bind(i, "<Leave>", lambda e: self.canvas.configure(cursor=""))

    def _latest(self, role: str) -> str:
        for item in reversed(self.transcripts):
            if item.get("role") == role and item.get("text"):
                return str(item["text"])
        return ""

    def _truncate(self, text: str, n: int) -> str:
        s = " ".join(str(text).split())
        return s if len(s) <= n else s[: n - 1] + "…"

    def _active(self) -> bool:
        return self.status.get("phase") in {"listening", "thinking", "planning", "executing", "speaking"}

    # ---------------------------------------------------------------- drawing
    def redraw(self) -> None:
        c = self.canvas
        c.delete("all")
        self.bar_items = []
        w = self.W
        h = self.EXPANDED_H if self.expanded else self.COLLAPSED_H
        rounded(c, 0, 0, w, h, 19, fill=PANEL2, outline="#315471", width=1)
        # Header drag zone.
        self._draw_logo(18, 15)
        c.create_text(55, 17, text="落子", anchor="w", fill=TEXT, font=self.font_title)
        c.create_text(120, 20, text="LUOZI · LIVE", anchor="w", fill=CYAN, font=self.font_small)
        # Status pill after the title.
        label, color = PHASE.get(self.status.get("phase", "idle"), PHASE["idle"])
        if not self.ws_connected:
            label, color = PHASE["disconnected"]
        self._pill(340, 11, label, color)
        # Header window controls.
        self._draw_header_button("collapse", w - 76, 13, "▾" if self.expanded else "▴", "展开" if self.expanded else "收起")
        self._draw_header_button("close", w - 42, 13, "×", "关闭")
        if self.expanded:
            c.create_line(16, 46, w - 16, 46, fill=LINE, width=1)
            self._draw_expanded(w)
        else:
            self._draw_collapsed(w)
        self._draw_toast(w, h)
        c.tag_raise("toast")

    def _draw_logo(self, x: int, y: int) -> None:
        self.canvas.create_polygon(
            x + 1, y + 2, x + 30, y + 8, x + 19, y + 15, x + 30, y + 22, x + 1, y + 27, x + 8, y + 15,
            fill=CYAN, outline="",
        )

    def _draw_header_button(self, tag: str, x: int, y: int, glyph: str, tip: str) -> None:
        bg = "#1a334b"
        item = rounded(self.canvas, x, y, x + 28, y + 26, 8, fill=bg, outline=bg)
        txt = self.canvas.create_text(x + 14, y + 12, text=glyph, fill="#a9c9e5", font=self.font_bold)
        for i in (item, txt):
            self.canvas.tag_bind(i, "<Button-1>", lambda e, t=tag: self._on_button(t, e))
            self.canvas.tag_bind(i, "<Enter>", lambda e: self.canvas.configure(cursor="hand2"))
            self.canvas.tag_bind(i, "<Leave>", lambda e: self.canvas.configure(cursor=""))

    def _draw_waveform(self, x: int, y: int, w: int, h: int) -> None:
        c = self.canvas
        n = 27
        gap = 5
        bw = 3
        total = n * bw + (n - 1) * gap
        start = x + (w - total) // 2
        mid = y + h // 2
        for i in range(n):
            bx = start + i * (bw + gap)
            bar = c.create_rectangle(bx, mid - 2, bx + bw, mid + 2, fill="#55d9ca", outline="")
            self.bar_items.append(bar)
        self._last_wave = (start, mid, n, bw, gap)

    def _draw_expanded(self, w: int) -> None:
        c = self.canvas
        s = self.status
        phase = s.get("phase", "idle")
        muted = bool(s.get("muted"))
        active = self._active() and not muted
        # Voice stage.
        rounded(c, 16, 56, w - 16, 142, 13, fill="#0a192b", outline="#1c3b55", width=1)
        self._draw_waveform(30, 66, w - 60, 48)
        voice_label = {
            "listening": "正在听你说…", "thinking": "听到了，正在理解…", "planning": "正在整理计划…",
            "executing": "正在操作鼠标键盘…", "speaking": "落子 正在回答…", "connecting": "正在连接实时模型…",
            "error": "连接异常", "stopped": "已停止", "idle": "点击开始，直接说话即可", "disconnected": "正在等待本地服务…",
        }.get(phase, "等待开始")
        if muted and self._active():
            voice_label = "已静音 · 点击“恢复声音”继续"
        c.create_text(w // 2, 127, text=voice_label, fill=CYAN if active else MUTED, font=self.font_small)

        # Latest transcript.
        user = self._truncate(self._latest("user"), 54)
        assistant = self._truncate(self._latest("assistant"), 54)
        c.create_text(20, 158, text="你刚刚说", anchor="w", fill=Faint, font=self.font_tiny)
        c.create_text(20, 176, text=user or "还没有听到语音", anchor="w", fill=TEXT if user else Faint,
                      font=self.font_bold, width=w - 40)
        c.create_text(20, 207, text="落子", anchor="w", fill=Faint, font=self.font_tiny)
        c.create_text(20, 225, text=assistant or "等待模型回应…", anchor="w", fill="#bfd4ea" if assistant else Faint,
                      font=self.font_body, width=w - 40)
        c.create_line(16, 262, w - 16, 262, fill="#203c55", width=1)

        # Plan area.
        y = 274
        p = self.plan
        if p:
            c.create_text(20, y, text="执行计划", anchor="w", fill=TEXT, font=self.font_bold)
            c.create_text(w - 20, y, text=f"v{p.get('rev', 1)} · {len(p.get('steps', []))} 步", anchor="e", fill=CYAN, font=self.font_small)
            y += 24
            goal = str(p.get("goal") or "")
            tid = c.create_text(20, y, text=self._truncate(goal, 42), anchor="nw", fill="#eaf4ff", font=self.font_bold, width=w - 40)
            bbox = c.bbox(tid)
            y = (bbox[3] if bbox else y + 20) + 8
            steps = p.get("steps", [])[:4]
            for i, step in enumerate(steps):
                st = step.get("status", "planned")
                col = GREEN if st == "done" else (AMBER if st == "active" else "#a6c0d8")
                c.create_oval(21, y - 7, 35, y + 7, fill=col, outline="")
                glyph = "✓" if st == "done" else ("▶" if st == "active" else str(step.get("n", i + 1)))
                c.create_text(28, y, text=glyph, fill="#071a1a", font=self.font_tiny)
                title = self._truncate(str(step.get("title") or ""), 31)
                c.create_text(46, y, text=title, anchor="w", fill=col if st in {"done", "active"} else TEXT, font=self.font_step if st == "active" else self.font_body)
                if st == "active":
                    c.create_text(w - 20, y, text="执行中", anchor="e", fill=AMBER, font=self.font_tiny)
                elif st == "done":
                    c.create_text(w - 20, y, text="已完成", anchor="e", fill=GREEN, font=self.font_tiny)
                y += 26
            if len(p.get("steps", [])) > 4:
                c.create_text(w - 20, y - 3, text=f"+ {len(p.get('steps', [])) - 4} 步", anchor="e", fill=Faint, font=self.font_tiny)
                y += 20
        else:
            c.create_text(20, y, text="执行计划", anchor="w", fill=MUTED, font=self.font_bold)
            y += 24
            c.create_text(20, y, text="说一句任务，例如“打开记事本并输入你好世界，不要保存”。", anchor="w", fill=Faint, font=self.font_small)
            y += 26
        # Prediction card.
        pred = self.prediction
        if pred:
            conf = max(0.0, min(1.0, float(pred.get("confidence") or 0)))
            card_y = max(y, 500)
            rounded(c, 16, card_y, w - 16, card_y + 68, 12, fill="#11283a", outline="#28566a", width=1)
            c.create_text(28, card_y + 16, text="下一步预测", anchor="w", fill=CYAN, font=self.font_tiny)
            c.create_text(w - 26, card_y + 16, text=f"{round(conf * 100)}%", anchor="e", fill=CYAN, font=self.font_small)
            c.create_text(28, card_y + 36, text=self._truncate(str(pred.get("action") or ""), 41), anchor="w", fill="#e8fbff", font=self.font_bold)
            if pred.get("target"):
                c.create_text(28, card_y + 56, text=self._truncate("目标：" + str(pred["target"]), 48), anchor="w", fill=MUTED, font=self.font_tiny)
        # Action log.
        ay = 574
        c.create_text(20, ay, text="实时动作", anchor="w", fill=Faint, font=self.font_tiny)
        recent = self.actions[-3:]
        if not recent:
            c.create_text(20, ay + 19, text="暂无执行动作" if not self._active() else "等待模型调用鼠标键盘…", anchor="w", fill=Faint, font=self.font_small)
        else:
            for i, a in enumerate(recent):
                ok = a.get("ok", True)
                text = self._truncate(str(a.get("detail") or a.get("name") or ""), 58)
                c.create_oval(21, ay + 19 + i * 20 - 3, 27, ay + 19 + i * 20 + 3, fill=CYAN if ok else RED, outline="")
                c.create_text(35, ay + 19 + i * 20, text=text, anchor="w", fill="#b4cee5" if ok else RED, font=self.font_small)

        # Footer controls.
        compact_btn = self.font_button
        active = self._active()
        ph = s.get("phase", "idle")
        if active:
            self._button("startstop", 16, 688, 172, 724, "停止监听", "#6d2733", "#ffc5cd", compact_btn, "#92404d")
            mute_label = "恢复声音" if muted else "静音"
            self._button("mute", 180, 688, 286, 724, mute_label, "#1b344b", "#bfdcf2", compact_btn, "#315471")
        else:
            start_label = "连接中…" if ph == "connecting" else ("重新开始" if ph in {"stopped", "error"} else "开始实时监听")
            self._button("startstop", 16, 688, 188, 724, start_label, "#59dcc9" if ph != "connecting" else "#2b5a61", "#04201e" if ph != "connecting" else "#98c6c7", compact_btn)
            self._button("mute", 196, 688, 278, 724, "静音", "#152b40", "#58748e", compact_btn, "#223b51")
        self._button("panel", 376, 688, 480, 724, "完整面板", "#1b344b", "#bfdcf2", compact_btn, "#315471")
        self._button("close", 488, 688, 554, 724, "关闭", "#1b2f42", "#9ab6d0", compact_btn, "#2c4861")
        c.create_text(w // 2, 743, text="拖动标题栏移动 · 双击 Esc 紧急停止 · 语音与屏幕会持续发送给千问", fill=Faint, font=self.font_tiny)

    def _draw_collapsed(self, w: int) -> None:
        c = self.canvas
        s = self.status
        phase = s.get("phase", "idle")
        color = PHASE.get(phase, PHASE["idle"])[1]
        hint = self._truncate(s.get("lastAction") or self._latest("user") or self._latest("assistant") or "直接说话，开始任务", 26)
        c.create_text(61, 46, text=hint, anchor="w", fill=MUTED, font=self.font_tiny)
        if self._active():
            self._button("startstop", w - 152, 22, w - 104, 50, "■", "#6d2733", "#ffc5cd", self.font_button, "#92404d")
        else:
            self._button("startstop", w - 152, 22, w - 104, 50, "▶", "#59dcc9", "#04201e", self.font_button)

    def _draw_toast(self, w: int, h: int) -> None:
        if not self._toast:
            return
        tw = min(w - 40, self.font_small.measure(self._toast) + 30)
        x = (w - tw) // 2
        y = h - 36
        tag = rounded(self.canvas, x, y, x + tw, y + 27, 9, fill="#3b2633", outline="#8f4f5e", width=1)
        txt = self.canvas.create_text(w // 2, y + 13, text=self._toast, fill="#ffd7dc", font=self.font_small)
        for i in (tag, txt):
            self.canvas.addtag_withtag("toast", i)

    # --------------------------------------------------------------- animation
    def _animate(self) -> None:
        self._anim_t += 0.045
        active = self._active() and not self.status.get("muted")
        level = self.level if active else 0.03
        n = len(self.bar_items)
        mid = None
        if self.expanded:
            mid = 90
        else:
            mid = 35
        for i, item in enumerate(self.bar_items):
            try:
                coords = self.canvas.coords(item)
                if len(coords) != 4:
                    continue
                center = 1.0 - abs(i - (n - 1) / 2) / max(1, n / 2) * 0.55
                wave = 0.5 + 0.5 * math_sin(self._anim_t * 3.0 + i * 0.7)
                amp = (0.06 + level * (0.5 + 0.5 * wave) * center + 0.03 * center) if active else (0.05 + 0.02 * (0.5 + 0.5 * math_sin(self._anim_t * 1.8 + i * 0.45)))
                bh = max(3.0, min(26.0 if self.expanded else 18.0, amp * (31 if self.expanded else 23)))
                x0, _, x1, _ = coords
                self.canvas.coords(item, x0, mid - bh, x1, mid + bh)
            except tk.TclError:
                break
        self.root.after(45, self._animate)

    # -------------------------------------------------------------------- exit
    def close(self) -> None:
        try:
            if self._active():
                self.link.send({"type": "stop"})
                time.sleep(0.15)
        except Exception:
            pass
        self.link.stop()
        try:
            self._save_state()
        except Exception:
            pass
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()


def math_sin(x: float) -> float:
    import math

    return math.sin(x)


def main() -> int:
    Overlay().run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Offline test for the real Windows input executor using a local Tk window.

It opens a tiny test window, clicks its input box, types Chinese/ASCII text
with the real Windows input pipeline, then double-clicks a button.
"""

from __future__ import annotations

import threading
import tkinter as tk
from tkinter import ttk

from executor import WindowsActionExecutor


def main() -> int:
    root = tk.Tk()
    root.title("Freefall executor test")
    root.overrideredirect(True)
    root.geometry("620x360+300+300")
    root.attributes("-topmost", True)
    root.configure(bg="#0b1828")
    box = tk.Entry(root, font=("Microsoft YaHei UI", 20), bg="#ffffff", fg="#000000", insertbackground="#000000")
    box.place(x=40, y=70, width=540, height=58)
    result = {"button_clicks": 0, "entry": "", "ok": False}
    btn = tk.Button(root, text="TEST BUTTON", font=("Segoe UI", 16, "bold"), command=lambda: result.__setitem__("button_clicks", result["button_clicks"] + 1))
    btn.place(x=40, y=170, width=280, height=62)
    status = tk.Label(root, text="", font=("Segoe UI", 16), bg="#0b1828", fg="#7eeddf")
    status.place(x=40, y=270)
    root.update_idletasks()
    root.update()
    root.lift()
    root.focus_force()
    print("window geometry", root.winfo_geometry(), "rootxy", root.winfo_rootx(), root.winfo_rooty(),
          "screen", root.winfo_screenwidth(), root.winfo_screenheight(), "viewable", root.winfo_viewable(), flush=True)
    sx, sy = root.winfo_screenwidth(), root.winfo_screenheight()
    wx, wy = 300, 300
    executor = WindowsActionExecutor()
    executor.set_monitor(0, 0, sx, sy)

    def to_norm(x: int, y: int) -> tuple[float, float]:
        return x / sx * 1000, y / sy * 1000

    def worker() -> None:
        try:
            x, y = to_norm(wx + 40 + 270, wy + 70 + 29)
            print("aim entry:", executor.run("mouse_move", {"x": x, "y": y}), flush=True)
            print("click_here entry:", executor.run("click_here", {}), flush=True)
            import pyautogui
            print("pointer after click:", pyautogui.position(), flush=True)
            print("type:", executor.run("type_text", {"text": "你好 World 123"}), flush=True)
            x, y = to_norm(wx + 40 + 140, wy + 170 + 31)
            print("aim button:", executor.run("mouse_move", {"x": x, "y": y}), flush=True)
            print("double click_here:", executor.run("click_here", {"clicks": 2}), flush=True)
            root.after(0, finish)
        except Exception as exc:
            print("worker error", type(exc).__name__, exc, flush=True)
            root.after(0, finish)

    def finish() -> None:
        result["entry"] = box.get()
        result["ok"] = result["entry"] == "你好 World 123" and result["button_clicks"] > 0
        status.config(text=("OK: " if result["ok"] else "FAIL: ") + repr(result))
        print(result, flush=True)
        root.after(500, root.destroy)

    def start() -> None:
        threading.Thread(target=worker, daemon=True).start()

    root.after(700, start)
    root.after(7000, root.destroy)
    root.mainloop()
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

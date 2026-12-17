"""A human-visible Tk target used for real click + Chinese typing tests.

Run this in a separate process, then ask Realtime Deck to type into its
input box and press the green confirm button. Its result is written to
target_state.json in the project directory.
"""

from __future__ import annotations

import json
import tkinter as tk
from pathlib import Path

STATE = Path(__file__).with_name("target_state.json")


def save(state: dict) -> None:
    STATE.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def main() -> int:
    state = {"entry": "", "button_clicks": 0, "clicked_text": ""}
    save(state)
    root = tk.Tk()
    root.title("Freefall 执行测试靶场")
    root.geometry("980x560+50+220")
    root.attributes("-topmost", True)
    root.configure(bg="#0a1a2b")

    tk.Label(root, text="FREEFALL 执行测试靶场", font=("Microsoft YaHei UI", 25, "bold"), bg="#0a1a2b", fg="#76f0df").place(x=42, y=24)
    tk.Label(root, text="请在下方输入框输入：你好世界", font=("Microsoft YaHei UI", 17), bg="#0a1a2b", fg="#c3d8ed").place(x=45, y=90)
    entry = tk.Entry(root, font=("Microsoft YaHei UI", 26), bg="#ffffff", fg="#07121f", insertbackground="#07121f")
    entry.place(x=45, y=150, width=870, height=70)
    entry.focus_force()

    result = tk.Label(root, text="等待确认…", font=("Microsoft YaHei UI", 18), bg="#0a1a2b", fg="#f2c16e")
    result.place(x=45, y=250)

    def on_change(_event=None) -> None:
        state["entry"] = entry.get()
        save(state)

    entry.bind("<KeyRelease>", on_change)
    entry.bind("<FocusOut>", on_change)

    def confirm() -> None:
        state["entry"] = entry.get()
        state["button_clicks"] += 1
        state["clicked_text"] = entry.get()
        save(state)
        result.config(text=("已收到：" if state["button_clicks"] == 1 else f"已点击 {state['button_clicks']} 次：") + (entry.get() or "（空）"))
        root.title("SUCCESS：" + (entry.get() or "空"))

    # A deliberately large, high-contrast target button. Real desktop buttons
    # vary in size; this gives the visual-grounding test a fair click area.
    btn = tk.Button(root, text="确认输入", command=confirm, font=("Microsoft YaHei UI", 23, "bold"), bg="#39c7ae", fg="#041a19", activebackground="#6de9d4", relief="flat", cursor="hand2")
    btn.place(x=45, y=305, width=870, height=112)
    tk.Label(root, text="这是测试窗口，不会保存任何文件", font=("Microsoft YaHei UI", 12), bg="#0a1a2b", fg="#6e8ca8").place(x=45, y=455)

    def poll_state() -> None:
        save({**state, "entry": entry.get()})
        root.after(500, poll_state)

    root.after(500, poll_state)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

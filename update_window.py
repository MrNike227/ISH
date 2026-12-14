# -*- coding: utf-8 -*-
"""Non-modal update progress and actions. Installation stays in update_interface."""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk
from typing import Callable

from ui_dialogs import _place_dialog


class UpdateWindow:
    """One non-modal window controlled exclusively by the Tk event loop."""

    def __init__(self, owner: tk.Tk, on_close: Callable[[], None]) -> None:
        self.window = tk.Toplevel(owner)
        self.window.withdraw()
        self.window.title("Обновление ISH")
        self.window.transient(owner)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _event: self.close())
        self.on_close = on_close
        self.busy = False
        panel = ttk.Frame(self.window, padding=20, style="Panel.TFrame")
        panel.pack(fill="both", expand=True)
        self.heading = ttk.Label(panel, style="Panel.TLabel", font=("Segoe UI", 14, "bold"))
        self.heading.pack(fill="x")
        self.detail = ttk.Label(panel, style="MutedPanel.TLabel", justify="left")
        self.detail.pack(fill="x", pady=(8, 14))
        self.bar = ttk.Progressbar(panel, maximum=100)
        self.actions = ttk.Frame(panel, style="Panel.TFrame")
        self.actions.pack(side="bottom", fill="x", pady=(12, 0))
        self.primary = ttk.Button(self.actions, style="Accent.TButton")
        self.dismiss = ttk.Button(self.actions, command=self.close)
        self.dismiss.pack(side="left")
        self.phase = ""

    def close(self) -> None:
        if self.busy:
            self.window.withdraw()
            return
        self.bar.stop()
        self.window.destroy()
        self.on_close()

    def show(self) -> None:
        self.window.deiconify()
        self.window.lift()

    def display(
        self, heading: str, detail: str, *, busy: bool = False,
        action: str = "", command: Callable[[], None] | None = None,
    ) -> None:
        self.busy = busy
        self.bar.stop()
        self.phase = ""
        self.heading.configure(text=heading)
        self.detail.configure(text=detail)
        self.dismiss.configure(text="Скрыть" if busy else ("Позже" if action else "Закрыть"))
        if action and command:
            self.primary.configure(text=action, command=command)
            self.primary.pack(side="right", padx=(8, 0))
        else:
            self.primary.pack_forget()
        if busy:
            self.bar.pack(fill="x")
            self.bar.configure(mode="indeterminate")
            self.bar.start()
        else:
            self.bar.pack_forget()
        self.window.update_idletasks()
        width = min(
            max(510, self.actions.winfo_reqwidth() + 48, int(380 * self.window.tk.call("tk", "scaling"))),
            self.window.winfo_screenwidth() - 48,
        )
        for label in (self.heading, self.detail):
            label.configure(wraplength=width - 48)
        _place_dialog(self.window, self.window.master, width=width)
        self.show()

    def progress(self, phase: str, done: int, total: int) -> None:
        labels = {
            "checksum": "Получаем контрольную сумму…",
            "download": "Загружаем обновление",
            "verify": "Сверяем контрольную сумму SHA-256…",
            "extract": "Распаковываем обновление",
            "manifest": "Проверяем состав пакета…",
        }
        if phase != self.phase:
            self.phase = phase
            self.bar.stop()
            self.bar.configure(mode="determinate" if total else "indeterminate")
            if not total:
                self.bar.start()
        text = labels[phase]
        if total:
            percent = min(100, 100 * done // total)
            self.bar.configure(value=percent)
            text += f"  ·  {percent}%  ·  {done / 2**20:.1f} из {total / 2**20:.1f} МБ"
        elif phase == "download":
            text += f"  ·  {done / 2**20:.1f} МБ"
        self.detail.configure(text=text)
        if self.detail.winfo_reqheight() > self.detail.winfo_height() and self.window.winfo_ismapped():
            _place_dialog(self.window, self.window.master, width=self.window.winfo_width())

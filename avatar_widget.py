# -*- coding: utf-8 -*-
"""Small draggable, animated ISH desktop companion drawn with Tk Canvas."""
from __future__ import annotations

import tkinter as tk


class AvatarWindow:
    def __init__(
        self,
        root: tk.Tk,
        name: str = "ISH",
        *,
        palette: dict[str, str] | None = None,
    ) -> None:
        self.root = root
        self.name = str(name or "ISH").strip() or "ISH"
        self.colors: dict[str, str] = {}
        self.window = tk.Toplevel(root)
        self.window.title(f"ISH · {self.name}")
        self.window.geometry("220x255+80+90")
        self.window.resizable(False, False)
        self.window.attributes("-topmost", True)
        self.window.protocol("WM_DELETE_WINDOW", self.hide)
        self.canvas = tk.Canvas(
            self.window, width=220, height=255,
            highlightthickness=0, borderwidth=0,
        )
        self.canvas.pack(fill="both", expand=True)
        self.phase = 0
        self.blink = False
        self.talking = False
        self.visible = True
        self._drag_origin: tuple[int, int] | None = None
        self.set_theme(palette or {})
        self.canvas.bind("<ButtonPress-1>", self._drag_start)
        self.canvas.bind("<B1-Motion>", self._drag_move)
        self.canvas.bind("<Double-Button-1>", lambda _e: self.toggle_topmost())
        self._animate()

    def set_theme(self, palette: dict[str, str]) -> None:
        """Apply the active ISH palette to the floating companion."""
        self.colors = {
            "bg": palette.get("bg", "#090E1B"),
            "surface": palette.get("surface", "#111B2E"),
            "panel": palette.get("panel", "#151F34"),
            "accent": palette.get("accent", "#A78BFA"),
            "accent_hover": palette.get("accent_hover", "#8B5CF6"),
            "select": palette.get("select", "#302447"),
            "text": palette.get("text", "#F1F2FF"),
            "muted": palette.get("muted", "#9AA8C2"),
            "border": palette.get("border", "#293650"),
        }
        try:
            self.window.configure(bg=self.colors["bg"])
            self.canvas.configure(bg=self.colors["bg"])
        except tk.TclError:
            return

    def _drag_start(self, event: tk.Event) -> None:
        self._drag_origin = (event.x_root - self.window.winfo_x(), event.y_root - self.window.winfo_y())

    def _drag_move(self, event: tk.Event) -> None:
        if self._drag_origin:
            x = event.x_root - self._drag_origin[0]
            y = event.y_root - self._drag_origin[1]
            self.window.geometry(f"+{x}+{y}")

    def toggle_topmost(self) -> None:
        self.window.attributes("-topmost", not bool(self.window.attributes("-topmost")))

    def set_talking(self, value: bool) -> None:
        self.talking = bool(value)

    def show(self) -> None:
        self.visible = True
        self.window.deiconify()
        self.window.lift()

    def hide(self) -> None:
        self.visible = False
        self.window.withdraw()

    def _animate(self) -> None:
        if not self.window.winfo_exists():
            return
        self.phase += 1
        bob = 3 if (self.phase // 8) % 2 == 0 else -3
        c = self.colors
        self.canvas.delete("all")
        self.canvas.create_text(
            110, 18, text=f"ISH · {self.name}",
            fill=c["muted"], font=("Segoe UI", 9, "bold"),
        )
        # Soft purple halo and a bright face keep the avatar recognizable
        # while matching both the dark and light application themes.
        self.canvas.create_oval(
            43, 36 + bob, 177, 170 + bob,
            fill=c["select"], outline=c["accent"], width=2,
        )
        self.canvas.create_oval(
            54, 47 + bob, 166, 159 + bob,
            fill=c["accent"], outline=c["accent_hover"], width=2,
        )
        self.canvas.create_oval(
            68, 61 + bob, 152, 145 + bob,
            fill=c["surface"], outline=c["border"],
        )
        if self.blink:
            self.canvas.create_line(83, 96 + bob, 97, 96 + bob, fill=c["text"], width=4, capstyle="round")
            self.canvas.create_line(123, 96 + bob, 137, 96 + bob, fill=c["text"], width=4, capstyle="round")
        else:
            self.canvas.create_oval(84, 85 + bob, 96, 103 + bob, fill=c["text"], outline="")
            self.canvas.create_oval(124, 85 + bob, 136, 103 + bob, fill=c["text"], outline="")
            self.canvas.create_oval(87, 87 + bob, 91, 92 + bob, fill=c["surface"], outline="")
            self.canvas.create_oval(127, 87 + bob, 131, 92 + bob, fill=c["surface"], outline="")
        if self.talking and self.phase % 2:
            self.canvas.create_oval(101, 116 + bob, 119, 132 + bob, fill=c["accent_hover"], outline=c["accent_hover"])
        else:
            self.canvas.create_arc(
                96, 111 + bob, 124, 136 + bob, start=205, extent=130,
                style="arc", outline=c["accent_hover"], width=3,
            )
        self.canvas.create_text(
            110, 194, text="Дважды щёлкни: закрепить / открепить",
            fill=c["muted"], font=("Segoe UI", 7),
        )
        self.canvas.create_text(
            110, 218, text="Перетаскивай меня мышью",
            fill=c["muted"], font=("Segoe UI", 8),
        )
        self.blink = self.phase % 21 == 0 or (self.phase % 21 == 1)
        self.window.after(150, self._animate)

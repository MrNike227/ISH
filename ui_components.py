# -*- coding: utf-8 -*-
"""Reusable Tkinter UI components for ISH."""
from __future__ import annotations

import math
import tkinter as tk
from tkinter import ttk


class RoundedCard(tk.Frame):
    """Canvas-backed card with rounded corners and a resizable content frame."""

    def __init__(
        self, master: tk.Misc, *, surface: str, fill: str, border: str,
        radius: int = 12, inset: int = 10, min_height: int = 56,
    ) -> None:
        super().__init__(master, bg=surface, bd=0, highlightthickness=0)
        self._surface = surface
        self._fill = fill
        self._border = border
        self._radius = max(4, int(radius))
        self._inset = max(self._radius, int(inset))
        self._min_height = max(32, int(min_height))
        self._height_sync_pending = False
        self.canvas = tk.Canvas(
            self, bg=surface, bd=0, highlightthickness=0, relief="flat",
        )
        self.canvas.pack(fill="both", expand=True)
        self.content = tk.Frame(
            self.canvas, bg=fill, bd=0, highlightthickness=0,
        )
        self._window = self.canvas.create_window(
            (self._inset, self._inset), window=self.content, anchor="nw",
        )
        self.canvas.bind("<Configure>", self._on_canvas_configure, add="+")
        self.content.bind("<Configure>", self._on_content_configure, add="+")
        self.canvas.configure(height=self._min_height)
        self.after_idle(self._sync_content_height)

    @staticmethod
    def _rounded_points(width: int, height: int, radius: int) -> list[float]:
        """Return a closed polygon approximating a rounded rectangle."""
        width = max(2, int(width))
        height = max(2, int(height))
        radius = max(1, min(int(radius), width // 2, height // 2))
        corners = (
            (width - radius, radius, -90),
            (width - radius, height - radius, 0),
            (radius, height - radius, 90),
            (radius, radius, 180),
        )
        points: list[float] = []
        for center_x, center_y, start_angle in corners:
            for offset in range(0, 91, 15):
                angle = math.radians(start_angle + offset)
                points.extend((
                    center_x + radius * math.cos(angle),
                    center_y + radius * math.sin(angle),
                ))
        return points

    def _draw_card(self) -> None:
        if not self.winfo_exists():
            return
        width = self.canvas.winfo_width()
        height = self.canvas.winfo_height()
        if width < 3 or height < 3:
            return
        self.canvas.delete("rounded-card")
        points = self._rounded_points(
            width - 1, height - 1, min(self._radius, width // 2, height // 2),
        )
        self.canvas.create_polygon(
            *points, fill=self._fill, outline=self._border, width=1,
            tags=("rounded-card",),
        )
        self.canvas.tag_lower("rounded-card")

    def _on_canvas_configure(self, event: tk.Event) -> None:
        width = max(1, int(event.width) - 2 * self._inset)
        height = max(1, int(event.height) - 2 * self._inset)
        self.canvas.coords(self._window, self._inset, self._inset)
        self.canvas.itemconfigure(self._window, width=width, height=height)
        self._draw_card()

    def _on_content_configure(self, _event: tk.Event | None = None) -> None:
        if not self._height_sync_pending and self.winfo_exists():
            self._height_sync_pending = True
            self.after_idle(self._sync_content_height)

    def _sync_content_height(self) -> None:
        self._height_sync_pending = False
        if not self.winfo_exists():
            return
        requested = max(
            self._min_height,
            int(self.content.winfo_reqheight()) + 2 * self._inset,
        )
        if abs(int(self.canvas.cget("height")) - requested) > 2:
            self.canvas.configure(height=requested)

    def set_colors(
        self, *, fill: str | None = None, border: str | None = None,
        surface: str | None = None,
    ) -> None:
        """Update card colors without recreating its child widgets."""
        if fill is not None:
            self._fill = fill
            self.content.configure(bg=fill)
        if border is not None:
            self._border = border
        if surface is not None:
            self._surface = surface
            self.configure(bg=surface)
            self.canvas.configure(bg=surface)
        self._draw_card()



class ModernSection(tk.Frame):
    """Theme-aware card whose decoration never manages application child widgets.

    The heading is painted on a background Canvas (managed with place), rather
    than packed as a child. Callers may therefore use either pack or grid for
    their own controls without mixing geometry managers in this frame.
    """

    def __init__(
        self, master: tk.Misc, *, text: str, padding: int = 12,
        palette: dict[str, str] | None = None,
    ) -> None:
        self._palette = dict(palette or {})
        self._title = str(text or "")
        self._content_padding = max(9, int(padding))
        outer = self._palette.get("bg", "#090E1B")
        # Reserve a title band above the caller-managed controls.
        super().__init__(
            master, bg=outer, bd=0, highlightthickness=0,
            padx=self._content_padding,
            pady=self._content_padding + 20,
        )
        self.canvas = tk.Canvas(
            self, bg=outer, bd=0, highlightthickness=0, relief="flat",
            takefocus=0,
        )
        self.canvas.place(x=0, y=0, relwidth=1, relheight=1)
        try:
            self.tk.call("lower", self.canvas._w)
        except tk.TclError:
            pass
        self.bind("<Configure>", self._draw_surface, add="+")
        self._draw_surface()

    def _draw_surface(self, _event: tk.Event | None = None) -> None:
        if not self.winfo_exists():
            return
        width, height = max(2, self.winfo_width()), max(2, self.winfo_height())
        panel = self._palette.get("panel", "#151F34")
        border = self._palette.get("border", "#293650")
        accent = self._palette.get("accent", "#A78BFA")
        foreground = self._palette.get("text", "#F1F2FF")
        self.canvas.configure(bg=self._palette.get("bg", "#090E1B"))
        self.canvas.delete("all")
        points = RoundedCard._rounded_points(
            width - 1, height - 1, min(13, width // 2, height // 2),
        )
        self.canvas.create_polygon(
            *points, fill=panel, outline=border, width=1,
            tags=("section-surface",),
        )
        title_x = self._content_padding + 12
        self.canvas.create_rectangle(
            self._content_padding, 11,
            self._content_padding + 4, 31,
            fill=accent, outline=accent, tags=("section-heading",),
        )
        self.canvas.create_text(
            title_x, 21, text=self._title, fill=foreground,
            font=("Segoe UI", 10, "bold"), anchor="w",
            width=max(80, width - title_x - self._content_padding),
            tags=("section-heading",),
        )

    def set_palette(self, palette: dict[str, str]) -> None:
        """Refresh card and heading colors without rebuilding child controls."""
        self._palette = dict(palette)
        self.configure(bg=self._palette.get("bg", "#090E1B"))
        self._draw_surface()


class PurpleCheckbox(tk.Frame):
    """Accessible click/keyboard checkbox with a solid purple square when enabled."""

    def __init__(self, master: tk.Misc, text: str, variable: tk.BooleanVar, command=None, *,
                 font=None, wraplength: int = 860, background: str = "#17243A",
                 foreground: str = "#ECF2FC", accent: str = "#4B356F",
                 border: str = "#8B7AA6") -> None:
        super().__init__(master, bg=background, bd=0, highlightthickness=0, takefocus=1)
        self.variable = variable
        self.command = command
        self._background = background
        self._foreground = foreground
        self._accent = accent
        self._border = border
        self.indicator = tk.Canvas(self, width=24, height=24, bg=background, bd=0,
                                   highlightthickness=0, cursor="hand2")
        self.indicator.pack(side="left", padx=(0, 8), pady=2)
        self.caption = tk.Label(self, text=text, bg=background, fg=foreground,
                                font=font, anchor="w", justify="left",
                                wraplength=wraplength, cursor="hand2")
        self.caption.pack(side="left", fill="x", expand=True)
        for widget in (self, self.indicator, self.caption):
            widget.bind("<Button-1>", self._toggle)
            widget.bind("<space>", self._toggle)
            widget.bind("<Return>", self._toggle)
        self.bind("<Enter>", self._hover_on)
        self.bind("<Leave>", self._hover_off)
        self._trace_id = self.variable.trace_add("write", self._draw)
        self._draw()

    def _draw(self, *_args) -> None:
        if not self.winfo_exists():
            return
        self.indicator.delete("all")
        selected = bool(self.variable.get())
        fill = self._accent if selected else self._background
        outline = self._accent if selected else self._border
        # A filled square means YES; an empty outlined square means NO.
        self.indicator.create_rectangle(4, 4, 19, 19, fill=fill, outline=outline, width=1.5)

    def _toggle(self, _event=None):
        self.variable.set(not bool(self.variable.get()))
        self._draw()
        if callable(self.command):
            self.command()
        return "break"

    def _hover_on(self, _event=None) -> None:
        try:
            self.caption.configure(fg=self._accent if not bool(self.variable.get()) else self._foreground)
        except tk.TclError:
            pass

    def _hover_off(self, _event=None) -> None:
        try:
            self.caption.configure(fg=self._foreground)
        except tk.TclError:
            pass

    def set_colors(self, background: str, foreground: str, accent: str, border: str) -> None:
        self._background = background
        self._foreground = foreground
        self._accent = accent
        self._border = border
        self.configure(bg=background)
        self.indicator.configure(bg=background)
        self.caption.configure(bg=background, fg=foreground)
        self._draw()

# -*- coding: utf-8 -*-
"""Reusable Tkinter UI components for ISH."""
from __future__ import annotations

import math
import tkinter as tk
from tkinter import ttk


def bind_clipboard_menu(widget: tk.Widget, menu: tk.Menu) -> None:
    """Open the field's own clipboard menu at the pointer on right-click."""
    def show(event: tk.Event) -> str:
        event.widget.focus_set()
        try:
            menu.tk_popup(event.x_root, event.y_root)
        finally:
            menu.grab_release()
        return "break"

    widget.bind("<Button-3>", show, add="+")
    widget._moya_clipboard_menu = menu


def wheel_delta(event: tk.Event) -> int:
    """Preserve sub-notch Windows touchpad input and X11 button directions."""
    button = getattr(event, "num", None)
    if button in (4, 5):
        return -120 if button == 4 else 120
    return -int(getattr(event, "delta", 0) or 0)


def wheel_steps(event: tk.Event, target: tk.Widget) -> int:
    """Accumulate partial line movements separately for each text or list widget."""
    delta = wheel_delta(event)
    previous = getattr(target, "_wheel_remainder", 0)
    total = delta + (previous if previous * delta > 0 else 0)
    steps = math.trunc(total / 120)
    target._wheel_remainder = total - steps * 120
    return steps


class ScrollCanvas(tk.Canvas):
    """Page viewport with one position update per burst of wheel events."""

    def __init__(self, master, **options):
        super().__init__(master, **options)
        self._region_size = (0, 0)
        self._pixels_per_notch = self.winfo_fpixels("0.5i")
        self._pending_pixels = 0.0
        self._wheel_timer = None
        self.bind("<Unmap>", self._cancel_wheel, add="+")

    def sync_region(self, event):
        # Moving an embedded frame also triggers Configure. Only resize its scroll region
        # when the content dimensions change.
        size = (event.width, event.height)
        if size != self._region_size:
            self._region_size = size
            self.configure(scrollregion=(0, 0, *size))

    def scroll_wheel(self, event):
        self._pending_pixels += wheel_delta(event) * self._pixels_per_notch / 120
        if self._wheel_timer is None and abs(self._pending_pixels) >= 1:
            self._wheel_timer = self.after(12, self._flush_wheel)
        return "break"

    def _flush_wheel(self):
        self._wheel_timer = None
        pixels = math.trunc(self._pending_pixels)
        self._pending_pixels -= pixels
        height = self._region_size[1]
        if pixels and height > self.winfo_height() and self.winfo_viewable():
            self.yview_moveto(self.yview()[0] + pixels / height)

    def _cancel_wheel(self, _event):
        if self._wheel_timer is not None:
            self.after_cancel(self._wheel_timer)
            self._wheel_timer = None
        self._pending_pixels = 0.0

    def protect_controls(self):
        """Scroll over closed selectors without changing the saved option under the pointer."""
        pending = self.winfo_children()
        while pending:
            child = pending.pop()
            if isinstance(child, (ttk.Combobox, ttk.Spinbox, ttk.Scale)):
                for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
                    child.bind(sequence, self.scroll_wheel, add="+")
            else:
                pending.extend(child.winfo_children())


class RoundedCard(tk.Frame):
    """Canvas-backed card with rounded corners and a resizable content frame."""

    def __init__(
        self, master: tk.Misc, *, surface: str, fill: str, border: str,
        radius: int = 12, inset: int = 8, min_height: int = 56,
    ) -> None:
        super().__init__(master, bg=surface, bd=0, highlightthickness=0)
        self._surface = surface
        self._fill = fill
        self._border = border
        self._inset = max(6, int(inset))
        # The content frame is rectangular; keep the rounded corner inside
        # its inset so it cannot paint square corners over the card surface.
        self._radius = max(4, min(int(radius), self._inset))
        self._min_height = max(32, int(min_height))
        self._height_sync_pending = False
        self._shape_item: int | None = None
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
        points = self._rounded_points(
            width - 1, height - 1, min(self._radius, width // 2, height // 2),
        )
        if self._shape_item is None:
            self._shape_item = self.canvas.create_polygon(
                *points, fill=self._fill, outline=self._border, width=1,
                tags=("rounded-card",),
            )
        else:
            # Reuse the existing canvas item; deleting/recreating it on every
            # resize or hover generated avoidable Tcl work across many cards.
            self.canvas.coords(self._shape_item, *points)
            self.canvas.itemconfigure(
                self._shape_item, fill=self._fill, outline=self._border, width=1,
            )
        self.canvas.tag_lower(self._shape_item)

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
    """Theme-aware section built only from standard Tk widgets.

    The decorative heading uses place(), which can coexist with either pack()
    or grid() used by callers for the section's content. No custom Canvas
    drawing or native window-layer manipulation is required.
    """

    def __init__(
        self, master: tk.Misc, *, text: str, padding: int = 8,
        palette: dict[str, str] | None = None,
    ) -> None:
        self._palette = dict(palette or {})
        self._title = str(text or "")
        self._content_padding = max(6, min(10, int(padding)))
        panel = self._palette.get("panel", "#151F34")
        border = self._palette.get("border", "#293650")
        accent = self._palette.get("accent", "#A78BFA")
        super().__init__(
            master, bg=panel, bd=0, relief="flat",
            highlightthickness=1, highlightbackground=border,
            highlightcolor=accent,
            padx=self._content_padding,
            pady=self._content_padding + 20,
        )
        self.accent_mark = tk.Frame(
            self, bg=accent, bd=0, highlightthickness=0,
        )
        self.accent_mark.place(
            bordermode="ignore", x=self._content_padding, y=8, width=3, height=16,
        )
        self.title_label = tk.Label(
            self, text=self._title, bg=panel,
            fg=self._palette.get("text", "#F1F2FF"),
            font=("Segoe UI", 10, "bold"), anchor="w", justify="left",
            bd=0, padx=0, pady=0,
        )
        # The default place origin is *inside* the frame's padx/pady, i.e.
        # exactly where the first packed or gridded control starts.
        self.title_label.place(
            bordermode="ignore", x=self._content_padding + 12, y=7,
            relwidth=1.0, width=-(self._content_padding * 2 + 12),
        )
        self.title_label.bind("<Configure>", self._fit_heading)

    def _fit_heading(self, event: tk.Event) -> None:
        """Reserve the rendered heading height, including wrapped lines at high DPI."""
        if event.width <= 1:
            return
        if self.title_label.winfo_pixels(self.title_label["wraplength"]) != event.width:
            self.title_label.configure(wraplength=event.width)
        padding = self.title_label.winfo_reqheight() + 14
        if self.winfo_pixels(self["pady"]) != padding:
            self.configure(pady=padding)

    def set_palette(self, palette: dict[str, str]) -> None:
        """Refresh section and heading colors without rebuilding child controls."""
        self._palette = dict(palette)
        panel = self._palette.get("panel", "#151F34")
        accent = self._palette.get("accent", "#A78BFA")
        self.configure(
            bg=panel,
            highlightbackground=self._palette.get("border", "#293650"),
            highlightcolor=accent,
        )
        self.accent_mark.configure(bg=accent)
        self.title_label.configure(
            bg=panel, fg=self._palette.get("text", "#F1F2FF"),
        )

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


def fit_page_labels(parent: tk.Widget) -> None:
    """Keep full-row labels within their container, up to their original wrap limit."""
    labels = []
    for child in parent.winfo_children():
        if isinstance(child, ttk.Label):
            label, extra = child, 0
        elif isinstance(child, PurpleCheckbox):
            label, extra = child.caption, child.indicator.winfo_reqwidth() + 8
        else:
            continue
        labels.append((label, label.winfo_pixels(label["wraplength"] or 0), extra))
    if not labels:
        return
    inset = parent.winfo_pixels(parent["padx"]) + 1 if isinstance(parent, ModernSection) else 0
    last_width = 0

    def resize(event: tk.Event) -> None:
        nonlocal last_width
        if event.width == last_width or event.width <= 1:
            return
        last_width = event.width
        available = event.width - 2 * inset - 4
        for label, limit, extra in labels:
            width = max(1, available - extra)
            label.configure(wraplength=min(limit or width, width), justify="left")

    parent.bind("<Configure>", resize, add="+")


class WrappingRow(ttk.Frame):
    """Grid direct children in as many columns as fit at their requested widths."""

    def __init__(
        self, master: tk.Misc, *, style: str = "Panel.TFrame", stretch: bool = False,
    ) -> None:
        super().__init__(master, style=style)
        self._stretch = stretch
        self._columns = 0
        self.bind("<Configure>", self._arrange)

    def field(self, label: str) -> ttk.Frame:
        """Keep the label and its input together when a row wraps."""
        group = ttk.Frame(self, style="Panel.TFrame")
        ttk.Label(group, text=label, style="Panel.TLabel").pack(side="left", padx=(0, 6))
        return group

    def _arrange(self, event: tk.Event) -> None:
        items = self.winfo_children()
        widths = [item.winfo_reqwidth() + 8 for item in items]
        columns = len(items)
        while columns > 1:
            # Each grid column must fit the widest item in that column.
            if sum(max(widths[i::columns]) for i in range(columns)) <= event.width:
                break
            columns -= 1
        if columns == self._columns:
            return
        if self._stretch:
            for index in range(max(columns, self._columns)):
                self.columnconfigure(index, weight=int(index < columns))
        self._columns = columns
        for index, item in enumerate(items):
            row, column = divmod(index, columns)
            item.grid(row=row, column=column, sticky="ew", padx=(0, 8), pady=3)

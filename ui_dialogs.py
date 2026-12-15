# -*- coding: utf-8 -*-
"""Theme-aware modal dialogs used by the ISH desktop interface."""
from __future__ import annotations

import tkinter as tk
from contextlib import suppress
from functools import partial
from tkinter import messagebox as _native_messagebox
from tkinter import simpledialog as _native_simpledialog


_MESSAGE_WIDTH = 520

_FALLBACK_PALETTE = {
    "bg": "#090E1B", "panel": "#151F34", "panel2": "#1C2942",
    "input": "#0C1527", "text": "#F1F2FF", "muted": "#9AA8C2",
    "accent": "#A78BFA", "accent_hover": "#8B5CF6", "select": "#302447",
    "border": "#293650", "danger": "#FF8294", "success": "#65D9B0",
}


def _resolve_parent(parent=None):
    candidate = parent or getattr(tk, "_default_root", None)
    if candidate is None:
        return None, dict(_FALLBACK_PALETTE)
    try:
        owner = candidate.winfo_toplevel()
        if not owner.winfo_exists():
            return None, dict(_FALLBACK_PALETTE)
        palette = getattr(owner, "_ish_palette", None)
        if not isinstance(palette, dict):
            palette = getattr(candidate, "_ish_palette", None)
        return owner, dict(palette or _FALLBACK_PALETTE)
    except (tk.TclError, AttributeError):
        return None, dict(_FALLBACK_PALETTE)


def _place_dialog(dialog: tk.Toplevel, owner, width: int = 480) -> None:
    dialog.update_idletasks()
    screen_width = dialog.winfo_screenwidth()
    screen_height = dialog.winfo_screenheight()
    width = min(max(360, width), max(1, screen_width - 48))
    height = min(max(150, dialog.winfo_reqheight()), max(1, screen_height - 72))
    if owner is not None:
        try:
            owner.update_idletasks()
            x = owner.winfo_rootx() + max(0, (owner.winfo_width() - width) // 2)
            y = owner.winfo_rooty() + max(0, (owner.winfo_height() - height) // 2)
        except tk.TclError:
            x = y = 24
    else:
        x = max(0, (screen_width - width) // 2)
        y = max(0, (screen_height - height) // 2)
    dialog.geometry(f"{width}x{height}+{min(max(0, x), screen_width - width)}+{min(max(0, y), screen_height - height)}")


def _make_window(title: str, parent=None, *, width: int = 480):
    owner, colors = _resolve_parent(parent)
    if owner is None:
        return None, None, colors
    dialog = tk.Toplevel(owner)
    dialog.title(str(title or "ISH"))
    dialog.configure(bg=colors["bg"], bd=0, highlightthickness=0)
    dialog.resizable(False, False)
    dialog.transient(owner)
    dialog._ish_palette = colors
    shell = tk.Frame(
        dialog, bg=colors["panel"], bd=0, highlightthickness=1,
        highlightbackground=colors["border"], highlightcolor=colors["accent"],
    )
    shell.pack(fill="both", expand=True, padx=10, pady=10)
    _place_dialog(dialog, owner, width)
    return dialog, shell, colors


def _close_modal(dialog: tk.Toplevel, result: dict, value) -> None:
    result["value"] = value
    with suppress(tk.TclError):
        dialog.grab_release()
    with suppress(tk.TclError):
        dialog.destroy()


def _finish_modal(dialog: tk.Toplevel, owner, result: dict, cancel):
    try:
        dialog.protocol("WM_DELETE_WINDOW", cancel)
        dialog.bind("<Escape>", lambda _event: (cancel(), "break")[1])
        dialog.grab_set()
        dialog.focus_force()
    except tk.TclError:
        pass
    try:
        (owner or dialog).wait_window(dialog)
    except tk.TclError:
        pass
    return result.get("value")


def _dialog_heading(shell, title, colors, icon_text, icon_color, **icon_style):
    heading = tk.Frame(shell, bg=colors["panel"])
    heading.pack(fill="x", padx=20, pady=(18, 8))
    tk.Label(
        heading, text=icon_text, bg=colors["select"], fg=icon_color, **icon_style,
    ).pack(side="left", padx=(0, 12))
    label = tk.Label(
        heading, text=str(title or "ISH"), bg=colors["panel"], fg=colors["text"],
        font=("Segoe UI", 12, "bold"), anchor="w", justify="left", bd=0, padx=0,
    )
    label.pack(side="left", fill="x", expand=True)
    # Tk has already subtracted the icon, padding and screen margins here.
    label.update_idletasks()
    label.configure(wraplength=max(1, label.winfo_width() - 2))


def _layout_message(dialog, owner, shell, colors, message_text):
    """Measure wrapped display rows, keeping the action row outside the scroll area."""
    frame = tk.Frame(shell, bg=colors["panel"])
    frame.pack(fill="both", expand=True, padx=24, pady=(5, 16))
    max_rows = 12
    body = tk.Text(
        frame, width=1, height=min(max_rows, message_text.count("\n") + 1),
        wrap="word", bg=colors["panel"], fg=colors["text"], font=("Segoe UI", 10),
        selectbackground=colors["select"], selectforeground=colors["text"],
        bd=0, highlightthickness=0, padx=0, pady=0, takefocus=False,
    )
    body.pack(fill="both", expand=True)
    body.insert("1.0", message_text)
    body.configure(state="disabled")
    _place_dialog(dialog, owner, _MESSAGE_WIDTH)
    dialog.update_idletasks()
    # Count up to the visible limit even for very large diagnostic logs.
    end = body.index(f"1.0 + {max_rows} display lines")
    rows = (body.count("1.0", end, "displaylines") or (0,))[0]
    body.configure(height=min(max_rows, max(1, rows)))
    _place_dialog(dialog, owner, _MESSAGE_WIDTH)
    dialog.update_idletasks()
    if body.compare(end, "<", "end") or body.winfo_height() < body.winfo_reqheight():
        # Pack first so the expanding text cannot displace the scrollbar.
        scroll = tk.Scrollbar(frame, orient="vertical", command=body.yview)
        scroll.pack(side="right", fill="y", before=body)
        body.configure(yscrollcommand=scroll.set)


def _run_message_dialog(title, message, kind, choices, parent=None, cancel_value=None, default_index=0):
    owner, _colors = _resolve_parent(parent)
    if owner is None:
        if kind == "question":
            values = [choice[1] for choice in choices]
            if any(value is None for value in values):
                native_name = "askyesnocancel"
            elif all(isinstance(value, bool) for value in values):
                native_name = "askyesno"
            else:
                native_name = "askquestion"
        else:
            native_name = {"info": "showinfo", "warning": "showwarning", "error": "showerror"}.get(kind, "showinfo")
        return getattr(_native_messagebox, native_name)(title, message, parent=parent)

    dialog, shell, colors = _make_window(title, owner, width=_MESSAGE_WIDTH)
    if dialog is None:
        return None
    result = {"value": cancel_value}
    icon_text = {"info": "i", "warning": "!", "error": "!", "question": "?"}.get(kind, "i")
    icon_color = colors["danger"] if kind == "error" else colors["accent"]
    _dialog_heading(shell, title, colors, icon_text, icon_color,
                    width=2, height=1, font=("Segoe UI", 14, "bold"))
    actions = tk.Frame(shell, bg=colors["panel"])
    actions.pack(side="bottom", fill="x", padx=18, pady=(0, 16))

    close = partial(_close_modal, dialog, result)

    default_button = None
    for index, (label, value, role) in enumerate(choices):
        primary = role == "primary"
        button = tk.Button(
            actions, text=label, command=lambda selected=value: close(selected),
            bg=colors["accent"] if primary else colors["panel2"],
            fg="#FFFFFF" if primary else colors["text"],
            activebackground=colors["accent_hover"] if primary else colors["select"],
            activeforeground="#FFFFFF" if primary else colors["text"],
            disabledforeground=colors["muted"], relief="flat", bd=0,
            highlightthickness=1, highlightbackground=colors["border"],
            highlightcolor=colors["accent"], padx=17, pady=8,
            font=("Segoe UI", 9, "bold" if primary else "normal"),
            cursor="hand2", takefocus=True,
        )
        button._ish_keep_colors = True
        button.pack(side="right", padx=(8, 0))
        if index == default_index:
            button.configure(default="active")
            default_button = button
    if default_button is not None:
        dialog.bind("<Return>", lambda _event: (default_button.invoke(), "break")[1])
    _layout_message(dialog, owner, shell, colors, str(message or ""))
    if default_button is not None:
        try:
            default_button.focus_set()
        except tk.TclError:
            pass
    return _finish_modal(dialog, owner, result, lambda: close(cancel_value))


def _run_input_dialog(title, prompt, initialvalue=None, parent=None, show=None):
    owner, _colors = _resolve_parent(parent)
    if owner is None:
        return _native_simpledialog.askstring(
            title, prompt, initialvalue=initialvalue, parent=parent, show=show,
        )
    dialog, shell, colors = _make_window(title, owner, width=500)
    if dialog is None:
        return None
    result = {"value": None}
    _dialog_heading(shell, title, colors, "ISH", colors["accent"],
                    font=("Segoe UI", 9, "bold"), padx=10, pady=6)
    prompt_label = tk.Label(
        shell, text=str(prompt or ""), bg=colors["panel"], fg=colors["muted"],
        font=("Segoe UI", 10), justify="left", anchor="w", bd=0, padx=0,
    )
    prompt_label.pack(fill="x", padx=24, pady=(4, 8))
    prompt_label.update_idletasks()
    prompt_label.configure(wraplength=max(1, prompt_label.winfo_width() - 2))
    entry = tk.Entry(
        shell, bg=colors["input"], fg=colors["text"], insertbackground=colors["text"],
        selectbackground=colors["select"], selectforeground=colors["text"],
        relief="flat", bd=0, highlightthickness=1,
        highlightbackground=colors["border"], highlightcolor=colors["accent"],
        font=("Segoe UI", 10), show=show or "",
    )
    entry.pack(fill="x", padx=24, pady=(0, 16), ipady=8)
    if initialvalue is not None:
        entry.insert(0, str(initialvalue))
        entry.selection_range(0, "end")

    actions = tk.Frame(shell, bg=colors["panel"])
    actions.pack(fill="x", padx=18, pady=(0, 16))

    close = partial(_close_modal, dialog, result)

    cancel = tk.Button(
        actions, text="Отмена", command=lambda: close(None),
        bg=colors["panel2"], fg=colors["text"], activebackground=colors["select"],
        activeforeground=colors["text"], relief="flat", bd=0, padx=17, pady=8,
        font=("Segoe UI", 9), cursor="hand2",
    )
    cancel._ish_keep_colors = True
    cancel.pack(side="right", padx=(8, 0))
    accept = tk.Button(
        actions, text="Сохранить", command=lambda: close(entry.get()),
        bg=colors["accent"], fg="#FFFFFF", activebackground=colors["accent_hover"],
        activeforeground="#FFFFFF", relief="flat", bd=0, padx=17, pady=8,
        font=("Segoe UI", 9, "bold"), cursor="hand2",
    )
    accept._ish_keep_colors = True
    accept.pack(side="right")
    dialog.bind("<Return>", lambda _event: (accept.invoke(), "break")[1])
    dialog.update_idletasks()
    _place_dialog(dialog, owner, 500)
    try:
        entry.focus_set()
    except tk.TclError:
        pass
    return _finish_modal(dialog, owner, result, lambda: close(None))


class ThemedMessageBox:
    """Drop-in subset of tkinter.messagebox backed by ISH-themed windows."""

    @staticmethod
    def showinfo(title, message, **kwargs):
        return _run_message_dialog(title, message, "info", [("Понятно", "ok", "primary")], parent=kwargs.get("parent"), cancel_value="ok")

    @staticmethod
    def showwarning(title, message, **kwargs):
        return _run_message_dialog(title, message, "warning", [("Понятно", "ok", "primary")], parent=kwargs.get("parent"), cancel_value="ok")

    @staticmethod
    def showerror(title, message, **kwargs):
        return _run_message_dialog(title, message, "error", [("Понятно", "ok", "primary")], parent=kwargs.get("parent"), cancel_value="ok")

    @staticmethod
    def askyesno(title, message, **kwargs):
        return bool(_run_message_dialog(title, message, "question", [("Да", True, "primary"), ("Нет", False, "secondary")], parent=kwargs.get("parent"), cancel_value=False, default_index=1))

    @staticmethod
    def askyesnocancel(title, message, **kwargs):
        return _run_message_dialog(title, message, "question", [("Да", True, "primary"), ("Нет", False, "secondary"), ("Отмена", None, "secondary")], parent=kwargs.get("parent"), cancel_value=None, default_index=2)

    @staticmethod
    def askokcancel(title, message, **kwargs):
        return bool(_run_message_dialog(title, message, "question", [("Продолжить", True, "primary"), ("Отмена", False, "secondary")], parent=kwargs.get("parent"), cancel_value=False, default_index=1))

    @staticmethod
    def askretrycancel(title, message, **kwargs):
        return bool(_run_message_dialog(title, message, "question", [("Повторить", True, "primary"), ("Отмена", False, "secondary")], parent=kwargs.get("parent"), cancel_value=False, default_index=1))

    @staticmethod
    def askquestion(title, message, **kwargs):
        answer = _run_message_dialog(title, message, "question", [("Да", "yes", "primary"), ("Нет", "no", "secondary")], parent=kwargs.get("parent"), cancel_value="no", default_index=1)
        return answer if answer in {"yes", "no"} else "no"


class ThemedSimpleDialog:
    """Drop-in subset of tkinter.simpledialog for single-line text prompts."""

    @staticmethod
    def askstring(title, prompt, **kwargs):
        return _run_input_dialog(title, prompt, initialvalue=kwargs.get("initialvalue"), parent=kwargs.get("parent"), show=kwargs.get("show"))


messagebox = ThemedMessageBox()
simpledialog = ThemedSimpleDialog()

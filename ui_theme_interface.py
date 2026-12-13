# -*- coding: utf-8 -*-
"""Theme, palette, widget styling and Windows window integration."""
from __future__ import annotations

import ctypes
import os
import tkinter as tk
from tkinter import ttk

from app_helpers import resource_path
from ui_components import PurpleCheckbox


class UIThemeMixin:
    def _make_checkbox(self, master: tk.Misc, text: str, variable: tk.BooleanVar,
                       command=None, *, background_key: str = "panel", wraplength: int = 860) -> PurpleCheckbox:
        palette = self.colors
        control = PurpleCheckbox(
            master, text, variable, command, font=(self.font_family, 10), wraplength=wraplength,
            background=palette.get(background_key, palette["panel"]), foreground=palette["text"],
            accent=palette["check_accent"], border=palette["check_border"],
        )
        self.purple_checkboxes.append((control, background_key))
        return control

    @staticmethod
    def _palette_for_name(theme_name: str) -> dict[str, str]:
        if theme_name != "Светлая":
            return {
                "bg": "#101114", "sidebar": "#17191E", "surface": "#1B1E24",
                "panel": "#22252C", "panel2": "#2A2E37", "input": "#15171C",
                "text": "#F3F4F6", "muted": "#A8AFBD", "accent": "#8064D8",
                "accent_hover": "#7053C6", "select": "#38304D", "border": "#383D48",
                "user_bubble": "#352C4B", "assistant_bubble": "#242932",
                "success": "#65D9B0", "danger": "#FF8294", "hint": "#8291AD",
                "recent_card": "#1C1F25", "recent_hover": "#292D36",
                "recent_selected": "#302840", "recent_border": "#383D48",
                "recent_selected_border": "#8064D8", "check_accent": "#5B3D91",
                "check_border": "#9885B9",
                "topbar": "#181A20", "topbar_mark": "#32254E",
                "topbar_mark_border": "#8065B5", "topbar_icon": "#E5D7FF",
                "topbar_muted": "#B4A8CC", "topbar_status": "#251D3A",
                "topbar_status_text": "#D7C8F5", "topbar_version": "#34264F",
                "topbar_version_text": "#EADFFF",
            }
        return {
            "bg": "#F5F6F8", "sidebar": "#EBEDF1", "surface": "#FFFFFF",
            "panel": "#FFFFFF", "panel2": "#F7F5FC", "input": "#F8F7FC",
            "text": "#20242C", "muted": "#596474", "accent": "#6944B5",
            "accent_hover": "#5F3F9D", "select": "#E9E1F7", "border": "#DCE1EC",
            "user_bubble": "#EDE7FB", "assistant_bubble": "#F5F7FC",
            "success": "#168568", "danger": "#C24141", "hint": "#75849A",
            "recent_card": "#FFFFFF", "recent_hover": "#F4F0FA",
            "recent_selected": "#EDE7F8", "recent_border": "#DCE1EC",
            "recent_selected_border": "#6944B5", "check_accent": "#5B4388",
            "check_border": "#87779D",
            "topbar": "#25232E", "topbar_mark": "#463266",
            "topbar_mark_border": "#8E75BD", "topbar_icon": "#F1E9FF",
            "topbar_muted": "#CFC3E8", "topbar_status": "#3A2D55",
            "topbar_status_text": "#F1E8FF", "topbar_version": "#483365",
            "topbar_version_text": "#F5EEFF",
        }

    def _palette_for_theme(self) -> dict[str, str]:
        return self._palette_for_name(str(self.config.get("theme", "Тёмная")))

    def _build_styles(self) -> None:
        self.style = ttk.Style(self.root)
        try:
            self.style.theme_use("clam")
        except tk.TclError:
            pass
        self.style.configure("TButton", padding=(10, 7), font=(self.font_family, 10), relief="flat", borderwidth=0)
        self.style.configure("Accent.TButton", padding=(14, 9), font=(self.font_family, 10, "bold"), foreground="#ffffff", background="#8B76C5", borderwidth=0, relief="flat")
        self.style.map("Accent.TButton", background=[("active", "#4C73E8"), ("disabled", "#4B5872")])
        self.style.configure("Ghost.TButton", padding=(10, 7), font=(self.font_family, 9), borderwidth=0, relief="flat")
        self.style.configure("Nav.TButton", padding=(9, 8), anchor="center", font=(self.font_family, 10), borderwidth=0, relief="flat")
        self.style.configure("TNotebook", borderwidth=0)
        self.style.configure("TCombobox", padding=(7, 6), font=(self.font_family, 10))
        self.style.configure("TEntry", padding=(8, 7), font=(self.font_family, 10))
        self.style.configure("TScrollbar", gripcount=0, borderwidth=0, arrowsize=10, width=9)
        self.style.configure("TLabelframe", padding=12, borderwidth=1, relief="solid")
        self.style.configure("TLabelframe.Label", font=(self.font_family, 11, "bold"))
        self.style.configure("TCheckbutton", padding=(2, 5), font=(self.font_family, 10))
        self.style.configure("TRadiobutton", padding=(2, 5), font=(self.font_family, 9))
        self.style.configure("TSeparator", relief="flat")
        self.style.configure("TSpinbox", padding=(7, 6), font=(self.font_family, 10))
        self.style.configure("TProgressbar", thickness=8)
        self.style.configure("Danger.TButton", padding=(12, 8), font=(self.font_family, 10, "bold"), relief="flat", borderwidth=0)
        self.style.configure("Success.TButton", padding=(12, 8), font=(self.font_family, 10, "bold"), relief="flat", borderwidth=0)

    def _schedule_theme_window_scan(self, _event: tk.Event | None = None) -> None:
        """Apply the active palette to newly-created top-level windows."""
        if getattr(self, "_theme_window_scan_pending", False):
            return
        self._theme_window_scan_pending = True
        try:
            self.root.after_idle(self._apply_theme_to_open_windows)
        except tk.TclError:
            self._theme_window_scan_pending = False

    def _apply_classic_widget_theme(
        self, widget: tk.Widget, colors: dict[str, str],
        previous: dict[str, str] | None = None,
    ) -> None:
        """Theme classic Tk controls while preserving their semantic palette roles."""
        def remap(option: str) -> str | None:
            if not previous:
                return None
            try:
                current = str(widget.cget(option)).lower()
            except (tk.TclError, AttributeError):
                return None
            for key, old_value in previous.items():
                if current == str(old_value).lower():
                    return colors.get(key, current)
            return None
        try:
            widget_class = widget.winfo_class()
            if widget_class == "Toplevel":
                new_bg = remap("bg") or colors["bg"]
                widget.configure(bg=new_bg)
                widget._ish_palette = dict(colors)
            elif widget_class == "Frame":
                new_bg = remap("bg")
                if new_bg:
                    widget.configure(bg=new_bg)
            elif widget_class == "Label":
                options = {}
                for option in ("bg", "fg", "activebackground", "activeforeground", "disabledforeground"):
                    new_value = remap(option)
                    if new_value:
                        options[option] = new_value
                if options:
                    widget.configure(**options)
            elif widget_class == "Canvas":
                new_bg = remap("bg")
                if new_bg:
                    widget.configure(bg=new_bg)
            elif widget_class == "Scrollbar":
                options = {}
                for option in ("bg", "troughcolor", "activebackground", "highlightbackground", "highlightcolor"):
                    new_value = remap(option)
                    if new_value:
                        options[option] = new_value
                if options:
                    widget.configure(**options)
            elif widget_class == "Text":
                background = colors["panel2"]
                if widget is getattr(self, "chat_view", None):
                    background = colors["surface"]
                elif widget is getattr(self, "input_box", None):
                    background = colors["input"]
                widget.configure(
                    bg=background, fg=colors["text"], insertbackground=colors["text"],
                    selectbackground=colors["select"], selectforeground=colors["text"],
                    highlightbackground=colors["border"], highlightcolor=colors["accent"],
                )
            elif widget_class == "Entry":
                widget.configure(
                    bg=colors["input"], fg=colors["text"], insertbackground=colors["text"],
                    selectbackground=colors["select"], selectforeground=colors["text"],
                    readonlybackground=colors["panel2"], relief="flat", bd=1,
                    highlightthickness=1, highlightbackground=colors["border"],
                    highlightcolor=colors["accent"],
                )
            elif widget_class == "Listbox":
                widget.configure(
                    bg=colors["panel2"], fg=colors["text"],
                    selectbackground=colors["select"], selectforeground=colors["text"],
                    highlightbackground=colors["border"], highlightcolor=colors["accent"],
                    relief="flat", borderwidth=0, activestyle="none",
                )
            elif widget_class == "Button":
                if getattr(widget, "_ish_keep_colors", False):
                    options = {}
                    for option in ("bg", "fg", "activebackground", "activeforeground", "disabledforeground", "highlightbackground", "highlightcolor"):
                        new_value = remap(option)
                        if new_value:
                            options[option] = new_value
                    if options:
                        widget.configure(**options)
                else:
                    widget.configure(
                        bg=colors["panel2"], fg=colors["text"],
                        activebackground=colors["select"], activeforeground=colors["text"],
                        disabledforeground=colors["muted"], relief="flat", bd=0,
                        highlightthickness=1, highlightbackground=colors["border"],
                        highlightcolor=colors["accent"], cursor="hand2",
                    )
            elif widget_class in {"Checkbutton", "Radiobutton"}:
                widget.configure(
                    bg=colors["panel"], fg=colors["text"],
                    activebackground=colors["panel2"], activeforeground=colors["text"],
                    selectcolor=colors["select"], disabledforeground=colors["muted"],
                    highlightthickness=0,
                )
            elif widget_class in {"Spinbox", "Menubutton"}:
                widget.configure(
                    bg=colors["input"], fg=colors["text"], insertbackground=colors["text"],
                    activebackground=colors["select"], activeforeground=colors["text"],
                    relief="flat", bd=1, highlightthickness=1,
                    highlightbackground=colors["border"], highlightcolor=colors["accent"],
                )
            elif widget_class == "Scale":
                widget.configure(
                    bg=colors["panel"], fg=colors["text"], troughcolor=colors["input"],
                    activebackground=colors["accent"], highlightthickness=0,
                )
            elif widget_class == "Menu":
                widget.configure(
                    bg=colors["panel2"], fg=colors["text"],
                    activebackground=colors["select"], activeforeground=colors["text"],
                    disabledforeground=colors["muted"], relief="flat", bd=0,
                )
        except (tk.TclError, AttributeError):
            pass
        try:
            children = widget.winfo_children()
        except (tk.TclError, AttributeError):
            return
        for child in children:
            self._apply_classic_widget_theme(child, colors, getattr(self, "_last_applied_theme_palette", None))

    def _apply_theme_to_open_windows(self) -> None:
        """Restyle all app-owned windows, including dialogs opened after startup."""
        self._theme_window_scan_pending = False
        colors = self.colors
        try:
            for child in self.root.winfo_children():
                if isinstance(child, tk.Toplevel):
                    try:
                        child.configure(bg=colors["bg"])
                        child._ish_palette = dict(colors)
                        self._apply_classic_widget_theme(child, colors, getattr(self, "_last_applied_theme_palette", None))
                        self.root.after_idle(
                            lambda window=child: self._apply_windows_titlebar_theme(window)
                        )
                    except tk.TclError:
                        continue
        except tk.TclError:
            return

    def _apply_theme(self) -> None:
        previous_palette = getattr(self, "_last_applied_theme_palette", None)
        colors = self._palette_for_theme()
        self.colors = colors
        self.root._ish_palette = dict(colors)
        if not getattr(self, "_theme_window_map_binding", None):
            self._theme_window_map_binding = self.root.bind_all("<Map>", self._schedule_theme_window_scan, add="+")
        for section in getattr(self, "_section_cards", []):
            try:
                section.set_palette(colors)
            except (tk.TclError, AttributeError):
                pass
        self.root.configure(bg=colors["bg"])
        if hasattr(self, "topbar"):
            self.topbar.configure(bg=colors["topbar"])
            self.topbar_logo.configure(bg=colors["topbar"])
            self.topbar_logo.itemconfigure("brand_mark", fill=colors["topbar_mark"], outline=colors["topbar_mark_border"])
            self.topbar_logo.itemconfigure("brand_icon", fill=colors["topbar_icon"])
            self.topbar_name.configure(bg=colors["topbar"], fg="#FFFFFF")
            self.topbar_subtitle.configure(bg=colors["topbar"], fg=colors["topbar_muted"])
            self.topbar_status.configure(text="●  АВТОНОМНО" if self.config.get("offline_mode") else "●  НА СВЯЗИ", bg=colors["topbar_status"], fg=colors["topbar_status_text"])
            self.topbar_version.configure(bg=colors["topbar_version"], fg=colors["topbar_version_text"])
        self.root.after_idle(self._apply_windows_titlebar_theme)
        self.shell.configure(style="Main.TFrame")
        self.sidebar.configure(style="Sidebar.TFrame")
        self.main_area.configure(style="Main.TFrame")
        self.style.configure("TFrame", background=colors["bg"])
        self.style.configure("Main.TFrame", background=colors["bg"])
        self.style.configure("Sidebar.TFrame", background=colors["sidebar"])
        self.style.configure("ChatSurface.TFrame", background=colors["surface"])
        self.style.configure("Panel.TFrame", background=colors["panel"])
        self.style.configure("Composer.TFrame", background=colors["panel"], relief="flat", borderwidth=0)
        self.style.configure("TLabelframe", background=colors["panel"], foreground=colors["text"], bordercolor=colors["border"], lightcolor=colors["border"], darkcolor=colors["border"])
        self.style.configure("TLabelframe.Label", background=colors["panel"], foreground=colors["text"])
        self.style.configure("TLabel", background=colors["bg"], foreground=colors["text"], font=(self.font_family, 11))
        self.style.configure("Muted.TLabel", background=colors["bg"], foreground=colors["muted"], font=(self.font_family, 10))
        self.style.configure("MutedPanel.TLabel", background=colors["panel"], foreground=colors["muted"], font=(self.font_family, 10))
        self.style.configure("Hint.TLabel", background=colors["panel"], foreground=colors["hint"], font=(self.font_family, 9))
        self.style.configure("Panel.TLabel", background=colors["panel"], foreground=colors["text"])
        self.style.configure("Brand.TLabel", background=colors["sidebar"], foreground=colors["text"], font=(self.font_family, 15, "bold"))
        self.style.configure("BrandSub.TLabel", background=colors["sidebar"], foreground=colors["muted"], font=(self.font_family, 8, "bold"))
        self.style.configure("SidebarFooter.TLabel", background=colors["sidebar"], foreground=colors["muted"], font=(self.font_family, 9))
        self.style.configure("PageTitle.TLabel", background=colors["bg"], foreground=colors["text"], font=(self.font_family, 23, "bold"))
        self.style.configure("Section.TLabel", background=colors["sidebar"], foreground=colors["muted"], font=(self.font_family, 9, "bold"))
        self.style.configure("TEntry", fieldbackground=colors["input"], foreground=colors["text"], insertcolor=colors["text"], borderwidth=1, relief="flat", bordercolor=colors["border"], lightcolor=colors["border"], darkcolor=colors["border"], padding=(8, 7))
        self.style.map("TEntry", bordercolor=[("focus", colors["accent"])])
        self.style.configure("TSpinbox", fieldbackground=colors["input"], background=colors["panel"], foreground=colors["text"], arrowcolor=colors["muted"], borderwidth=1, relief="flat", bordercolor=colors["border"], lightcolor=colors["border"], darkcolor=colors["border"], padding=(7, 6))
        self.style.map("TSpinbox", fieldbackground=[("readonly", colors["input"])], foreground=[("disabled", colors["muted"])])
        self.style.configure("TProgressbar", background=colors["accent"], troughcolor=colors["panel2"], bordercolor=colors["border"], lightcolor=colors["accent"], darkcolor=colors["accent"], thickness=8)
        self.style.configure("TNotebook", background=colors["bg"], borderwidth=0, tabmargins=(2, 4, 2, 0))
        self.style.configure("TSeparator", background=colors["border"])
        self.style.configure("Danger.TButton", background=colors["danger"], foreground="#FFFFFF", borderwidth=0, focuscolor=colors["danger"], relief="flat", padding=(12, 8), font=(self.font_family, 10, "bold"))
        self.style.map("Danger.TButton", background=[("active", colors["danger"]), ("disabled", colors["panel2"])], foreground=[("disabled", colors["muted"])])
        self.style.configure("Success.TButton", background=colors["success"], foreground="#FFFFFF", borderwidth=0, focuscolor=colors["success"], relief="flat", padding=(12, 8), font=(self.font_family, 10, "bold"))
        self.style.map("Success.TButton", background=[("active", colors["success"]), ("disabled", colors["panel2"])], foreground=[("disabled", colors["muted"])])
        self.style.configure("TScrollbar", background=colors["panel"], troughcolor=colors["bg"], arrowcolor=colors["muted"], bordercolor=colors["bg"], lightcolor=colors["panel"], darkcolor=colors["panel"])
        self.style.map("TScrollbar", background=[("active", colors["accent"])])
        self.style.configure("TCombobox", fieldbackground=colors["input"], background=colors["panel"], foreground=colors["text"], arrowcolor=colors["muted"], borderwidth=1, relief="flat", lightcolor=colors["border"], darkcolor=colors["border"], bordercolor=colors["border"], padding=(7, 6))
        self.style.map("TCombobox", fieldbackground=[("readonly", colors["input"])], foreground=[("readonly", colors["text"])], selectbackground=[("readonly", colors["input"])], selectforeground=[("readonly", colors["text"])])
        self.style.configure("TButton", background=colors["panel2"], foreground=colors["text"], borderwidth=0, focuscolor=colors["panel2"], relief="flat", padding=(10, 7))
        self.style.map("TButton", background=[("active", colors["select"]), ("disabled", colors["panel2"])], foreground=[("disabled", colors["muted"])])
        self.style.configure("Ghost.TButton", background=colors["panel2"], foreground=colors["text"], borderwidth=0, focuscolor=colors["panel2"], relief="flat", padding=(10, 7))
        self.style.map("Ghost.TButton", background=[("active", colors["select"])])
        self.style.configure("Accent.TButton", background=colors["accent"], foreground="#FFFFFF", borderwidth=0, focuscolor=colors["accent"], relief="flat", padding=(14, 9), font=(self.font_family, 10, "bold"))
        self.style.map("Accent.TButton", background=[("active", colors["accent_hover"]), ("disabled", colors["muted"])], foreground=[("disabled", "#FFFFFF")])
        self.style.configure("Nav.TButton", background=colors["sidebar"], foreground=colors["muted"], borderwidth=0, focuscolor=colors["sidebar"], relief="flat", padding=(11, 8), anchor="w")
        self.style.map("Nav.TButton", background=[("active", colors["panel2"])], foreground=[("active", colors["text"])])
        self.style.configure(
            "SectionNav.TButton", background=colors["panel2"], foreground=colors["muted"],
            borderwidth=0, relief="flat", padding=(10, 8),
            font=(self.font_family, 9, "bold"),
        )
        self.style.map(
            "SectionNav.TButton",
            background=[("active", colors["select"]), ("pressed", colors["select"])],
            foreground=[("active", colors["text"]), ("pressed", colors["text"])],
        )
        self.style.configure(
            "SectionNav.Active.TButton", background=colors["select"],
            foreground=colors["text"], borderwidth=0, relief="flat",
            padding=(10, 8), font=(self.font_family, 9, "bold"),
        )
        self.style.map(
            "SectionNav.Active.TButton",
            background=[("active", colors["select"]), ("pressed", colors["select"])],
            foreground=[("active", colors["text"]), ("pressed", colors["text"])],
        )
        for key in getattr(self, "nav_buttons", {}):
            nav_style = f"Nav.{key}.TButton"
            self.style.configure(
                nav_style, background=colors["sidebar"], foreground=colors["muted"],
                borderwidth=0, focuscolor=colors["sidebar"], relief="flat",
                padding=(9, 8), anchor="center", font=(self.font_family, 10),
            )
            self.style.map(
                nav_style, background=[("pressed", colors["select"]), ("active", colors["panel2"])],
                foreground=[("pressed", colors["text"]), ("active", colors["text"])],
            )
        self.style.configure("TCheckbutton", background=colors["panel"], foreground=colors["text"])
        self.style.configure("TRadiobutton", background=colors["panel"], foreground=colors["text"])
        self.style.map("TCheckbutton", background=[("active", colors["panel2"])], foreground=[("disabled", colors["muted"])])
        self.style.map("TRadiobutton", background=[("active", colors["panel2"])], foreground=[("disabled", colors["muted"])])
        self.style.configure(
            "Treeview", background=colors["panel2"], fieldbackground=colors["panel2"],
            foreground=colors["text"], bordercolor=colors["border"], rowheight=28,
        )
        self.style.map(
            "Treeview",
            background=[("selected", colors["select"])],
            foreground=[("selected", colors["text"])],
        )
        self.style.configure(
            "Treeview.Heading", background=colors["panel"], foreground=colors["text"],
            relief="flat", font=(self.font_family, 9, "bold"),
        )
        self.style.map("Treeview.Heading", background=[("active", colors["select"])])
        self.style.configure("TNotebook.Tab", background=colors["panel2"], foreground=colors["text"], padding=(10, 7))
        self.style.map("TNotebook.Tab", background=[("selected", colors["select"])])
        self.style.configure("TScale", background=colors["panel"], troughcolor=colors["input"], sliderthickness=16)
        self.style.configure("Sidebar.TSeparator", background=colors["border"])
        self.style.configure("Eyebrow.TLabel", background=colors["bg"], foreground=colors["muted"], font=(self.font_family, 8, "bold"))

        for canvas_name in ("settings_page_canvas", "windows_page_canvas", "workshop_page_canvas", "research_page_canvas"):
            page_canvas = getattr(self, canvas_name, None)
            if page_canvas is not None:
                page_canvas.configure(bg=colors["bg"], highlightbackground=colors["bg"])
        self._apply_classic_widget_theme(self.root, colors, previous_palette)
        text_widgets = [getattr(self, "chat_view", None), getattr(self, "input_box", None), getattr(self, "instructions_box", None), getattr(self, "improve_prompt_box", None), getattr(self, "improvement_preview", None), getattr(self, "patch_preview", None), getattr(self, "research_topics_box", None), getattr(self, "research_preview", None)]
        for widget in text_widgets:
            if widget:
                is_chat = widget is getattr(self, "chat_view", None)
                is_composer = widget is getattr(self, "input_box", None)
                bg = colors["surface"] if is_chat else (colors["input"] if is_composer else colors["panel2"])
                widget.configure(bg=bg, fg=colors["text"], insertbackground=colors["text"], selectbackground=colors["select"], selectforeground=colors["text"], highlightbackground=colors["border"], highlightcolor=colors["accent"])
        for name in ("memory_list", "skill_list", "research_list", "improvement_listbox", "cloud_backup_listbox", "supabase_backup_listbox"):
            widget = getattr(self, name, None)
            if widget:
                widget.configure(bg=colors["panel2"], fg=colors["text"], selectbackground=colors["select"], selectforeground=colors["text"], highlightbackground=colors["border"], highlightcolor=colors["accent"], borderwidth=0)
        for card_name, fill_key in (("chat_surface_card", "surface"), ("composer_card", "panel")):
            card = getattr(self, card_name, None)
            if card is not None:
                card.set_colors(
                    fill=colors[fill_key], border=colors["border"],
                    surface=colors["bg"],
                )
        if hasattr(self, "sidebar_brand"):
            self.sidebar_brand.configure(bg=colors["sidebar"])
            self.sidebar_brand_mark.itemconfigure("sidebar_brand_mark", fill=colors["topbar_mark"], outline=colors["topbar_mark_border"])
            self.sidebar_brand_mark.itemconfigure("sidebar_brand_icon", fill=colors["topbar_icon"])
            self.sidebar_brand_mark.configure(bg=colors["sidebar"])
            self.sidebar_brand_text.configure(bg=colors["sidebar"])
            self.sidebar_brand_title.configure(bg=colors["sidebar"], fg=colors["text"])
            self.sidebar_brand_subtitle.configure(bg=colors["sidebar"], fg=colors["muted"])
        if hasattr(self, "chat_list_frame"):
            self.chat_list_frame.configure(bg=colors["sidebar"])
        if hasattr(self, "chat_list_canvas"):
            self.chat_list_canvas.configure(bg=colors["sidebar"], highlightbackground=colors["sidebar"])
            self.chat_list_inner.configure(bg=colors["sidebar"])
            self.recent_count_label.configure(bg=colors["panel2"], fg=colors["muted"])
            self._restyle_chat_cards()
        for checkbox, background_key in getattr(self, "purple_checkboxes", []):
            checkbox.set_colors(colors.get(background_key, colors["panel"]), colors["text"], colors["check_accent"], colors["check_border"])
        self.chat_view.tag_configure("body", foreground=colors["text"], spacing1=3, spacing3=10)
        self.chat_view.tag_configure(
            "user_body", foreground=colors["text"], background=colors["user_bubble"],
            lmargin1=190, lmargin2=100, rmargin=14, justify="left",
            spacing1=7, spacing3=18,
        )
        self.chat_view.tag_configure(
            "assistant_body", foreground=colors["text"], background=colors["assistant_bubble"],
            lmargin1=8, lmargin2=8, rmargin=128, justify="left",
            spacing1=7, spacing3=18,
        )
        self.chat_view.tag_configure("user_name", foreground=colors["accent"], font=(self.font_family, 10, "bold"), lmargin1=150, lmargin2=78, rmargin=12, justify="right", spacing1=10)
        self.chat_view.tag_configure("assistant_name", foreground=colors["success"], font=(self.font_family, 10, "bold"), lmargin1=8, lmargin2=8, rmargin=128, spacing1=10)
        self.chat_view.tag_configure("meta", foreground=colors["muted"], font=(self.font_family, 8, "italic"))
        self.chat_view.tag_configure("error", foreground=colors["danger"])
        avatar = getattr(self, "avatar", None)
        if avatar is not None:
            try:
                avatar.set_theme(colors)
            except (tk.TclError, AttributeError):
                pass
        self.chat_view.tag_configure("welcome_title", foreground=colors["text"], font=(self.font_family, 23, "bold"), spacing1=12, spacing3=10)
        self.chat_view.tag_configure("welcome_subtitle", foreground=colors["muted"], font=(self.font_family, 10), spacing3=14)
        self.chat_view.tag_configure("quick_prompt", foreground=colors["accent"], underline=True, font=(self.font_family, 10, "bold"), spacing1=5, spacing3=6)
        self.chat_view.tag_bind("quick_prompt", "<Enter>", lambda _e: self.chat_view.configure(cursor="hand2"))
        self.chat_view.tag_bind("quick_prompt", "<Leave>", lambda _e: self.chat_view.configure(cursor=""))
        self.chat_view.tag_bind("quick_prompt", "<Button-1>", self._quick_prompt_click)
        if hasattr(self, "chat_context"):
            self.chat_context.configure(
                bg=colors["panel2"], fg=colors["text"],
                activebackground=colors["select"], activeforeground=colors["text"],
                disabledforeground=colors["muted"], relief="flat", bd=0,
            )
        self._apply_theme_to_open_windows()
        self._last_applied_theme_palette = dict(colors)
        self._schedule_responsive_layout()

    def _apply_high_dpi_windows_icon(self) -> None:
        """Set explicit large/small Win32 icons for crisp taskbar and Alt+Tab rendering."""
        if os.name != "nt":
            return
        try:
            icon_path = str(resource_path("app_icon.ico"))
            user32 = ctypes.windll.user32
            user32.GetSystemMetrics.argtypes = [ctypes.c_int]
            user32.GetSystemMetrics.restype = ctypes.c_int
            user32.LoadImageW.restype = ctypes.c_void_p
            user32.LoadImageW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_uint]
            user32.SendMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_void_p]
            user32.SendMessageW.restype = ctypes.c_ssize_t
            load_from_file = 0x0010
            image_icon = 1
            hwnd = ctypes.c_void_p(self.root.winfo_id())
            for metric, icon_type in ((11, 1), (49, 0)):
                size = int(user32.GetSystemMetrics(metric)) or (32 if icon_type else 16)
                handle = user32.LoadImageW(None, icon_path, image_icon, size, size, load_from_file)
                if handle:
                    user32.SendMessageW(hwnd, 0x0080, ctypes.c_void_p(icon_type), ctypes.c_void_p(handle))
                    self._win32_icon_handles = getattr(self, "_win32_icon_handles", []) + [handle]
        except Exception:
            pass

    def _apply_windows_titlebar_theme(self, window: tk.Toplevel | None = None) -> None:
        """Apply the active Windows title-bar palette using pointer-safe Win32 signatures."""
        if os.name != "nt":
            return
        target = window or self.root
        try:
            target.update_idletasks()
            user32 = ctypes.windll.user32
            dwmapi = ctypes.windll.dwmapi

            # HWND is pointer-sized on 64-bit Windows. Without argtypes ctypes
            # converts a Python int to c_int and can truncate the window handle.
            user32.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            user32.GetAncestor.restype = ctypes.c_void_p
            dwmapi.DwmSetWindowAttribute.argtypes = [
                ctypes.c_void_p, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint,
            ]
            dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long

            target_hwnd = ctypes.c_void_p(int(target.winfo_id()))
            hwnd = user32.GetAncestor(target_hwnd, 2) or target_hwnd

            dark = 1 if self.config.get("theme", "Тёмная") != "Светлая" else 0
            value = ctypes.c_int(dark)

            def set_attribute(attribute: int, data) -> int:
                pointer = ctypes.cast(ctypes.byref(data), ctypes.c_void_p)
                return int(dwmapi.DwmSetWindowAttribute(
                    hwnd, attribute, pointer, ctypes.sizeof(data),
                ))

            result = set_attribute(20, value)
            if result != 0:
                set_attribute(19, value)
            if dark:
                caption = ctypes.c_uint(0x0010120B)
                text_color = ctypes.c_uint(0x00ECF2FC)
                border = ctypes.c_uint(0x0026364E)
            else:
                caption = ctypes.c_uint(0xFFFFFFFF)
                text_color = ctypes.c_uint(0xFFFFFFFF)
                border = ctypes.c_uint(0xFFFFFFFF)
            set_attribute(35, caption)
            set_attribute(36, text_color)
            set_attribute(34, border)
        except Exception:
            # Unsupported DWM attributes must never prevent the application from starting.
            return

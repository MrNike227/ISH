# -*- coding: utf-8 -*-
"""Page builders and reusable form helpers for the ISH interface."""
from __future__ import annotations

import sys
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import Any

from ai_router import STRATEGIES
from app_configuration import APP_VERSION
from autonomy_interface import AutonomyController
from development_roles import MODEL_ROLES
from improvement_delivery import default_install_root
from ollama_profile import PROFILE_BUTTON
from ollama_storage import configured_folder
from resource_governor import PROFILES
from secure_storage import unprotect_github_pr_token
from self_improvement import editable_project_files, project_dir
from ui_components import ModernSection, RoundedCard, ScrollCanvas, WrappingRow, bind_clipboard_menu, fit_page_labels, wheel_steps
from workspace_ui import WorkspaceView


class UIPageMixin:
    def _make_section(self, master: tk.Misc, text: str, padding: int = 8) -> ModernSection:
        section = ModernSection(master, text=text, padding=padding, palette=self.colors)
        self._section_cards.append(section)
        return section

    def _jump_settings_to(self, key: str) -> None:
        """Switch panels without rebuilding controls, saving edits or resetting scroll."""
        if key not in self.settings_tabs or key == self.settings_active_tab:
            return
        previous = self.settings_active_tab
        if previous is not None:
            self.settings_tabs[previous].grid_remove()
            self.settings_nav_buttons[previous].configure(style="SectionNav.TButton")
        self.settings_active_tab = key
        self.settings_tabs[key].grid(row=2, column=0, sticky="nsew")
        self.settings_nav_buttons[key].configure(style="SectionNav.Active.TButton")

    def _move_settings_tab(self, key: str, step: int) -> str:
        keys = list(self.settings_tabs)
        target = keys[(keys.index(key) + step) % len(keys)]
        self._jump_settings_to(target)
        self.settings_nav_buttons[target].focus_set()
        return "break"

    def _settings_panel(self, host: ttk.Frame, key: str) -> ttk.Frame:
        canvas = ScrollCanvas(host, highlightthickness=0, borderwidth=0)
        self.settings_canvases[key] = canvas
        scrollbar = ttk.Scrollbar(host, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(fill="both", expand=True)
        content = ttk.Frame(canvas, padding=(2, 2, 6, 8))
        # Hidden tabs have no allocated width yet. Keep wrapped captions from resizing
        # their own container until Tk maps the selected tab.
        window_id = canvas.create_window((0, 0), window=content, anchor="nw", width=canvas.winfo_reqwidth())
        content.bind("<Configure>", canvas.sync_region)
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(window_id, width=e.width))
        return content

    def _build_layout(self) -> None:
        self.shell = ttk.Frame(self.root)
        self.shell.pack(fill="both", expand=True)
        self.shell.columnconfigure(1, weight=1)
        self.shell.rowconfigure(0, weight=0)
        self.shell.rowconfigure(1, weight=1)

        # A distinct product bar separates the app identity from the workspace.
        self.topbar = tk.Frame(
            self.shell, bg=self.colors["topbar"], height=54, bd=0, highlightthickness=0,
        )
        self.topbar.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.topbar.grid_propagate(False)
        self.topbar.columnconfigure(2, weight=1)
        self.topbar_logo = tk.Canvas(
            self.topbar, width=34, height=34, bg=self.colors["topbar"],
            bd=0, highlightthickness=0,
        )
        self.topbar_logo.create_oval(
            2, 2, 32, 32, fill=self.colors["topbar_mark"],
            outline=self.colors["topbar_mark_border"], tags=("brand_mark",),
        )
        self.topbar_logo.create_text(
            17, 16, text="✦", fill=self.colors["topbar_icon"],
            font=("Segoe UI Symbol", 18, "bold"), tags=("brand_icon",),
        )
        self.topbar_logo.grid(row=0, column=0, padx=(14, 8), pady=8)
        self.topbar_name = tk.Label(
            self.topbar, text="ISH", bg=self.colors["topbar"], fg="#FFFFFF",
            font=(self.font_family, 12, "bold"),
        )
        self.topbar_name.grid(row=0, column=1, sticky="w", pady=8)
        self.topbar_subtitle = tk.Label(
            self.topbar, text="ПЕРСОНАЛЬНОЕ РАБОЧЕЕ ПРОСТРАНСТВО",
            bg=self.colors["topbar"], fg=self.colors["topbar_muted"],
            font=(self.font_family, 8, "bold"),
        )
        self.topbar_subtitle.grid(row=0, column=2, sticky="e", padx=12, pady=7)
        self.topbar_status = tk.Label(
            self.topbar, text="●  ISH",
            bg=self.colors["topbar_status"], fg=self.colors["topbar_status_text"],
            padx=11, pady=6, font=(self.font_family, 8, "bold"),
        )
        self.topbar_status.grid(row=0, column=3, padx=(8, 10), pady=9, sticky="e")
        self.topbar_version = tk.Label(
            self.topbar, text=f"v{APP_VERSION}", bg=self.colors["topbar_version"],
            fg=self.colors["topbar_version_text"],
            font=(self.font_family, 8, "bold"), padx=12, pady=6,
        )
        self.topbar_version.grid(row=0, column=4, padx=(0, 12), pady=8, sticky="e")

        self.sidebar = ttk.Frame(
            self.shell, width=236, padding=(10, 9), style="Sidebar.TFrame",
        )
        self.sidebar.grid(row=1, column=0, sticky="nsew")
        self.sidebar.pack_propagate(False)
        self.main_area = ttk.Frame(self.shell, padding=(12, 10), style="Main.TFrame")
        self.main_area.grid(row=1, column=1, sticky="nsew")
        self.main_area.rowconfigure(0, weight=1)
        self.main_area.columnconfigure(0, weight=1)

        self._build_sidebar()
        self.topbar_logo.bind("<Button-1>", self._toggle_sidebar)
        self.topbar_logo.configure(cursor="hand2")
        self.root.bind("<Control-b>", self._toggle_sidebar)
        self.page_host = ttk.Frame(self.main_area, style="Main.TFrame")
        self.page_host.grid(row=0, column=0, sticky="nsew")
        self.page_host.rowconfigure(0, weight=1)
        self.page_host.columnconfigure(0, weight=1)
        self.pages: dict[str, ttk.Frame] = {}
        self._section_cards: list[ModernSection] = []
        for key in ("chat", "settings", "memory", "windows", "workshop", "research", "workspace"):
            page = ttk.Frame(self.page_host, style="Main.TFrame")
            self.pages[key] = page
        self._build_chat_page()
        self._build_settings_page()
        self._build_memory_page()
        self._build_windows_page()
        self._build_workshop_page()
        self._build_research_page()
        for canvas in (*self.settings_canvases.values(), self.memory_page_canvas, self.windows_page_canvas,
                       self.workshop_page_canvas, self.research_page_canvas):
            canvas.protect_controls()
        self.workspace = WorkspaceView(self, self.pages["workspace"])
        for section in self._section_cards:
            fit_page_labels(section)
        for key in ("settings", "windows", "workshop", "research"):
            fit_page_labels(self.pages[key])
        self.status_bar = ttk.Label(self.main_area, width=1, textvariable=self.status_var, style="Muted.TLabel", anchor="w")
        self.status_bar.grid(row=1, column=0, sticky="ew", pady=(6, 0))
        self._responsive_bucket: str | None = None
        self._layout_resize_after_id: str | None = None
        self.shell.bind("<Configure>", self._schedule_responsive_layout, add="+")
        self.root.after_idle(self._apply_responsive_layout)

    def _toggle_sidebar(self, event=None):
        if self.sidebar.winfo_manager():
            self.sidebar.grid_remove()
        else:
            self.sidebar.grid()

    def _schedule_responsive_layout(self, _event: tk.Event | None = None) -> None:
        if self._layout_resize_after_id is None:
            self._layout_resize_after_id = self.root.after_idle(self._apply_responsive_layout)

    def _apply_responsive_layout(self) -> None:
        """Adapt the workspace to smaller Windows windows without hiding features."""
        self._layout_resize_after_id = None
        # Breakpoints describe a 96 DPI desktop. Use the same logical width
        # when Windows scales the navigation labels up.
        scale = max(1.0, self.shell.winfo_fpixels("1i") / 96)
        width = self.shell.winfo_width() / scale
        bucket = "compact" if width < 1000 else ("balanced" if width < 1240 else "wide")
        if bucket == self._responsive_bucket:
            return
        self._responsive_bucket = bucket
        if bucket == "compact":
            sidebar_width, side_padding, main_padding = 196, (8, 7), (8, 7)
        elif bucket == "balanced":
            sidebar_width, side_padding, main_padding = 216, (9, 8), (10, 8)
        else:
            sidebar_width, side_padding, main_padding = 262, (10, 9), (12, 10)
        compact = bucket == "compact"
        self.new_chat_button.configure(text="＋ Новый чат" if compact else "＋   Новый диалог")
        self.sidebar_brand_subtitle.configure(text="Ctrl+B" if compact else "ИСТОРИЯ · Ctrl+B")
        self.history_heading.configure(text="ПОИСК" if compact else "ПОИСК ПО ИСТОРИИ")
        self.recent_heading.configure(text="НЕДАВНИЕ" if compact else "НЕДАВНИЕ ДИАЛОГИ")
        self.sidebar.configure(width=sidebar_width, padding=side_padding)
        self.sidebar_footer.configure(wraplength=sidebar_width - 2 * side_padding[0] - 4)
        self.main_area.configure(padding=main_padding)
        for key, button in self.nav_buttons.items():
            label, short = self.nav_labels[key]
            button.configure(text=short if bucket == "compact" else label)
        if bucket == "wide" and width > 1440:
            self.topbar_subtitle.grid()
        else:
            self.topbar_subtitle.grid_remove()
        if bucket == "compact":
            self.topbar_status.grid_remove()
        else:
            self.topbar_status.grid()
        self.topbar_version.configure(padx=8 if bucket == "compact" else 12, pady=5)
        if hasattr(self, "chat_mode_combo"):
            self.chat_mode_combo.configure(width=14 if bucket == "compact" else 17)
        wrap = self._chat_card_wrap = max(112, sidebar_width - 96)
        for parts in getattr(self, "chat_cards", {}).values():
            parts["title"].configure(wraplength=wrap)
            parts["preview"].configure(wraplength=wrap)
            parts["time"].configure(wraplength=wrap)
        if hasattr(self, "chat_view"):
            self.chat_view.tag_configure(
                "user_body", lmargin1=96 if compact else 150,
                lmargin2=44 if compact else 78, rmargin=12,
            )
            self.chat_view.tag_configure(
                "assistant_body", lmargin1=8, lmargin2=8,
                rmargin=76 if compact else 128,
            )
            self.chat_view.tag_configure(
                "user_name", lmargin1=96 if compact else 150,
                lmargin2=44 if compact else 78, rmargin=12,
            )
            self.chat_view.tag_configure(
                "assistant_name", lmargin1=8, lmargin2=8,
                rmargin=76 if compact else 128,
            )

    @staticmethod
    def _scroll_embedded_widget(event: tk.Event, target: tk.Widget) -> str:
        """Scroll an embedded text/list widget when the pointer is over it."""
        steps = wheel_steps(event, target)
        if not steps:
            return "break"
        try:
            target.yview_scroll(steps, "units")
        except (tk.TclError, AttributeError):
            pass
        return "break"

    def _bind_embedded_scroll(self, widget: tk.Widget, target: tk.Widget | None = None) -> None:
        scroll_target = target or widget
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            widget.bind(
                sequence,
                lambda event, current=scroll_target: self._scroll_embedded_widget(event, current),
                add="+",
            )

    def _build_sidebar(self) -> None:
        brand = tk.Frame(self.sidebar, bg=self.colors["sidebar"], bd=0, highlightthickness=0)
        self.sidebar_brand = brand
        brand.pack(fill="x", pady=(0, 12))
        mark = tk.Canvas(
            brand, width=42, height=42, bg=self.colors["sidebar"],
            bd=0, highlightthickness=0,
        )
        mark.create_oval(2, 2, 40, 40, fill=self.colors["topbar_mark"], outline=self.colors["topbar_mark_border"], width=1, tags=("sidebar_brand_mark",))
        mark.create_text(
            21, 20, text="✦", fill=self.colors["topbar_icon"], tags=("sidebar_brand_icon",),
            font=("Segoe UI Symbol", 22, "bold"),
        )
        self.sidebar_brand_mark = mark
        mark.pack(side="left", padx=(0, 8))
        brand_text = tk.Frame(brand, bg=self.colors["sidebar"], bd=0)
        self.sidebar_brand_text = brand_text
        brand_text.pack(side="left", fill="y", pady=(3, 0))
        self.sidebar_brand_title = tk.Label(
            brand_text, text="ISH", bg=self.colors["sidebar"],
            fg=self.colors["text"], font=(self.font_family, 14, "bold"),
        )
        self.sidebar_brand_title.pack(anchor="w")
        self.sidebar_brand_subtitle = tk.Label(
            brand_text, text="ИСТОРИЯ · Ctrl+B", bg=self.colors["sidebar"],
            fg=self.colors["muted"], font=(self.font_family, 8, "bold"),
        )
        self.sidebar_brand_subtitle.pack(anchor="w", pady=(3, 0))

        self.nav_buttons = {}
        self.nav_labels = {
            "chat": ("Диалоги", "Чаты"), "workspace": ("Проекты", "Проекты"),
            "research": ("Поиск", "Поиск"), "memory": ("Память", "Память"),
            "windows": ("Windows и голос", "Голос"), "workshop": ("Навыки", "Навыки"),
            "settings": ("Настройки", "⚙"),
        }
        navigation = ttk.Frame(self.topbar, style="Sidebar.TFrame")
        navigation.grid(row=0, column=2, sticky="w", padx=6)
        for key, (title, _short) in self.nav_labels.items():
            button = ttk.Button(navigation, text=title, style="Nav.TButton",
                                command=lambda page=key: self.show_page(page), width=0)
            button.pack(side="left")
            self.nav_buttons[key] = button
        self.new_chat_button = ttk.Button(
            self.sidebar, text="＋   Новый диалог",
            style="Accent.TButton", command=self.new_chat,
        )
        self.new_chat_button.pack(fill="x", pady=(0, 5), ipady=2)
        ttk.Button(self.sidebar, text="Временный чат", command=self.temporary_chat,
                   style="Ghost.TButton").pack(fill="x", pady=(0, 14))
        self.history_heading = ttk.Label(self.sidebar, text="ПОИСК ПО ИСТОРИИ", style="Section.TLabel")
        self.history_heading.pack(anchor="w", pady=(0, 6))
        self.search_entry = ttk.Entry(self.sidebar, textvariable=self.search_var)
        self.search_entry.pack(fill="x", pady=(0, 8))
        self.search_entry.insert(0, "")
        self.search_entry.configure(takefocus=True)
        self._filter_delay = None
        def delayed_filter(*_):
            if self._filter_delay:
                self.root.after_cancel(self._filter_delay)
            self._filter_delay = self.root.after(220, self._refresh_chat_list)
        self.search_var.trace_add("write", delayed_filter)
        self.folder_var = tk.StringVar(value="Все папки")
        self.folder_combo = ttk.Combobox(self.sidebar, textvariable=self.folder_var,
                                         state="readonly", values=["Все папки"])
        self.folder_combo.pack(fill="x")
        self.folder_combo.bind("<<ComboboxSelected>>", lambda e: self._refresh_chat_list())

        recent_heading = ttk.Frame(self.sidebar, style="Sidebar.TFrame")
        recent_heading.pack(fill="x", pady=(7, 5))
        self.recent_heading = ttk.Label(recent_heading, text="НЕДАВНИЕ ДИАЛОГИ", style="Section.TLabel")
        self.recent_heading.pack(side="left", anchor="w")
        self.recent_count_var = tk.StringVar(value="0")
        self.recent_count_label = tk.Label(
            recent_heading, textvariable=self.recent_count_var,
            font=(self.font_family, 9, "bold"), padx=10, pady=4,
            bg=self.colors["select"], fg=self.colors["text"], bd=0,
        )
        self.recent_count_label.pack(side="right")

        list_frame = tk.Frame(self.sidebar, bg=self.colors["sidebar"], bd=0, highlightthickness=0)
        self.chat_list_frame = list_frame
        list_frame.pack(fill="both", expand=True)
        self.chat_list_canvas = ScrollCanvas(
            list_frame, bg=self.colors["sidebar"], bd=0, highlightthickness=0,
            relief="flat",
        )
        self.chat_list = self.chat_list_canvas  # Kept as a compatibility alias for wheel scrolling.
        chat_scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.chat_list_canvas.yview)
        self.chat_list_canvas.configure(yscrollcommand=chat_scroll.set)
        self.chat_list_canvas.pack(side="left", fill="both", expand=True)
        chat_scroll.pack(side="right", fill="y")
        self.chat_list_inner = tk.Frame(self.chat_list_canvas, bg=self.colors["sidebar"], bd=0, highlightthickness=0)
        self.chat_list_window = self.chat_list_canvas.create_window((0, 0), window=self.chat_list_inner, anchor="nw")
        self.chat_list_inner.bind(
            "<Configure>",
            self.chat_list_canvas.sync_region,
        )
        self.chat_list_canvas.bind(
            "<Configure>",
            lambda event: self.chat_list_canvas.itemconfigure(self.chat_list_window, width=event.width),
        )
        self.chat_cards: dict[str, dict[str, Any]] = {}

        ttk.Separator(self.sidebar, style="Sidebar.TSeparator").pack(fill="x", pady=9)
        self.sidebar_footer = ttk.Label(self.sidebar, text=f"●  Готова к работе\nВерсия {APP_VERSION}  ·  Локально + облако", style="SidebarFooter.TLabel", justify="left")
        self.sidebar_footer.pack(anchor="w")

    def _build_chat_page(self) -> None:
        page = self.pages["chat"]
        page.rowconfigure(0, weight=0)
        page.rowconfigure(1, weight=1)
        page.rowconfigure(2, weight=0)
        page.columnconfigure(0, weight=1)

        header = ttk.Frame(page, style="Main.TFrame")
        header.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        header.columnconfigure(0, weight=1)

        title_box = ttk.Frame(header, style="Main.TFrame")
        title_box.grid(row=0, column=0, sticky="ew")
        ttk.Label(
            title_box, text="ISH / ДИАЛОГИ",
            style="Eyebrow.TLabel",
        ).pack(anchor="w", pady=(0, 3))
        self.chat_name_label = ttk.Label(
            title_box, textvariable=self.chat_title_var,
            style="PageTitle.TLabel",
        )
        self.chat_name_label.pack(anchor="w")
        self.chat_subtitle_label = ttk.Label(
            title_box,
            text="Ваш личный ИИ · локально или онлайн",
            style="Muted.TLabel",
        )
        self.chat_subtitle_label.pack(anchor="w", pady=(4, 0))
        fit_page_labels(title_box)

        actions = WrappingRow(header, style="Main.TFrame")
        actions.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(7, 0))
        self.chat_mode_combo = ttk.Combobox(
            actions, textvariable=self.chat_mode_var, state="readonly",
            width=17, values=["Авто", "Только онлайн", "Только локально"],
        )
        self.chat_mode_combo.bind("<<ComboboxSelected>>", self._set_chat_mode)
        ttk.Button(
            actions, text="Копировать", style="Ghost.TButton", width=0,
            command=self.copy_last_answer,
        )
        ttk.Button(
            actions, text="Экспорт", style="Ghost.TButton", width=0,
            command=self.export_chat,
        )
        ttk.Button(
            actions, text="⋯", style="Ghost.TButton", width=3,
            command=self.chat_more_menu,
        )

        self.older_button = ttk.Button(actions, text="↑ 50", width=0, style="Ghost.TButton",
            command=lambda: self._render_current_chat(before=self.page_first))
        self.newer_button = ttk.Button(actions, text="↓ 50", width=0, style="Ghost.TButton",
            command=lambda: self._render_current_chat(before=self.page_stack.pop(), back=True))
        self.chat_surface_card = RoundedCard(
            page, surface=self.colors["bg"], fill=self.colors["surface"],
            border=self.colors["border"], radius=14, inset=9,
            min_height=260,
        )
        self.chat_surface_card.grid(row=1, column=0, sticky="nsew")
        body = ttk.Frame(
            self.chat_surface_card.content, style="ChatSurface.TFrame",
            padding=(4, 4),
        )
        body.pack(fill="both", expand=True)
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)
        self.chat_view = tk.Text(
            body, wrap="word", state="disabled", relief="flat",
            borderwidth=0, highlightthickness=0, padx=14, pady=12,
            font=(self.font_family, int(self.config.get("font_size", 12))),
            spacing1=5, spacing3=14, undo=False, selectborderwidth=0,
        )
        chat_scroll = ttk.Scrollbar(body, orient="vertical", command=self.chat_view.yview)
        self.chat_view.configure(yscrollcommand=chat_scroll.set)
        self.chat_view.grid(row=0, column=0, sticky="nsew")
        chat_scroll.grid(row=0, column=1, sticky="ns")
        self.chat_scrollbar = chat_scroll
        self._bind_embedded_scroll(self.chat_view)
        self._bind_embedded_scroll(chat_scroll, self.chat_view)
        body.columnconfigure(0, weight=1)
        self.chat_view.tag_configure(
            "user_name", foreground="#B9A5FF",
            font=(self.font_family, 10, "bold"),
        )
        self.chat_view.tag_configure(
            "assistant_name", foreground="#65D9B0",
            font=(self.font_family, 10, "bold"),
        )
        self.chat_view.tag_configure(
            "meta", foreground="#899BB4",
            font=(self.font_family, 8, "italic"),
        )
        self.chat_view.tag_configure("body", spacing1=3, spacing3=10)
        self.chat_view.tag_configure("error", foreground="#FF8585")

        self.composer_card = RoundedCard(
            page, surface=self.colors["bg"], fill=self.colors["panel"],
            border=self.colors["border"], radius=14, inset=8,
            min_height=124,
        )
        self.composer_card.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        composer = ttk.Frame(
            self.composer_card.content, padding=(8, 7, 8, 7),
            style="Composer.TFrame",
        )
        composer.pack(fill="both", expand=True)
        composer.columnconfigure(0, weight=1)

        self.attachment_label_var = tk.StringVar(value="")
        attachment_row = ttk.Frame(composer, style="Composer.TFrame")
        attachment_row.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 7))
        ttk.Label(
            attachment_row, text="НОВЫЙ ЗАПРОС",
            style="Eyebrow.TLabel",
        ).pack(side="left")
        self.remove_file_button = ttk.Button(attachment_row, text="×", width=3, command=self.remove_files)
        self.review_file_button = ttk.Button(attachment_row, textvariable=self.attachment_label_var,
                                             command=self.review_files)

        input_frame = ttk.Frame(composer, style="Composer.TFrame")
        input_frame.grid(row=1, column=0, sticky="nsew", padx=(0, 12), pady=(0, 2))
        input_frame.rowconfigure(0, weight=1)
        input_frame.columnconfigure(0, weight=1)
        self.input_box = tk.Text(
            input_frame, height=3, wrap="word", relief="flat",
            borderwidth=0, highlightthickness=1, padx=14, pady=11,
            font=(self.font_family, int(self.config.get("font_size", 12))),
            undo=True,
        )
        input_scroll = ttk.Scrollbar(input_frame, orient="vertical", command=self.input_box.yview)
        self.input_box.configure(yscrollcommand=input_scroll.set)
        self.input_box.grid(row=0, column=0, sticky="nsew")
        input_scroll.grid(row=0, column=1, sticky="ns")
        self.input_scrollbar = input_scroll
        self._bind_embedded_scroll(self.input_box)
        self._bind_embedded_scroll(input_scroll, self.input_box)
        self._bind_files()
        self.input_box.bind("<KeyRelease>", self._update_route_hint)
        self.input_box.bind("<Return>", self._input_return)
        self.input_box.bind("<Control-Return>", self._send_shortcut)

        button_col = ttk.Frame(composer, style="Composer.TFrame")
        button_col.grid(row=1, column=1, sticky="ns")
        ttk.Button(
            button_col, text="＋  Прикрепить", style="Ghost.TButton",
            command=self.attach_file,
        ).pack(fill="x", pady=(0, 7), ipady=2)
        self.send_button = ttk.Button(
            button_col, text="Отправить  ↗", style="Accent.TButton",
            command=self.send_message,
        )
        self.send_button.pack(fill="both", expand=True, ipady=5)

        ttk.Label(
            composer,
            text="Enter · отправить   Shift+Enter · ↵   Ctrl+V · снимок",
            style="Hint.TLabel",
        ).grid(row=2, column=0, sticky="w", pady=(7, 0))
        ttk.Button(composer, text="Vision", command=lambda: self.attach_file(True),
                   style="Ghost.TButton").grid(row=2, column=1, sticky="ew", pady=(4, 0))
        self.chat_context = tk.Menu(self.root, tearoff=False)
        self.chat_context.add_command(label="Копировать", command=self.copy_selection)
        self.chat_context.add_command(
            label="Выделить всё",
            command=lambda: self.chat_view.tag_add("sel", "1.0", "end"),
        )
        self.chat_context.add_command(label="Изменить вопрос в новой ветке",
            command=lambda: self._revise(message_id=self._selected_question))
        self.chat_context.add_command(label="Повторить ответ", command=lambda: self._revise(False))
        self.chat_view.bind("<Button-3>", self._show_text_context_menu)

    def _build_settings_page(self) -> None:
        page = self.pages["settings"]
        page.rowconfigure(2, weight=1)
        page.columnconfigure(0, weight=1)
        ttk.Label(page, text="Настройки ISH", style="PageTitle.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 6))
        settings_nav = WrappingRow(page, style="Main.TFrame", stretch=True)
        settings_nav.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        self.settings_nav_buttons: dict[str, ttk.Button] = {}
        self.settings_tabs: dict[str, ttk.Frame] = {}
        self.settings_canvases: dict[str, ScrollCanvas] = {}
        self.settings_active_tab = None
        panels = {}
        for key, label in (
            ("profile", "Профиль"), ("models", "Модели и API"), ("ollama", "Ollama"),
            ("cloud", "Облако и бэкап"), ("resources", "Ресурсы"), ("appearance", "Внешний вид"),
        ):
            button = ttk.Button(settings_nav, text=label, style="SectionNav.TButton", width=0,
                                command=lambda target=key: self._jump_settings_to(target))
            button.bind("<Left>", lambda _e, target=key: self._move_settings_tab(target, -1))
            button.bind("<Right>", lambda _e, target=key: self._move_settings_tab(target, 1))
            self.settings_nav_buttons[key] = button
            host = self.settings_tabs[key] = ttk.Frame(page, style="Main.TFrame")
            if key != "cloud":
                panels[key] = self._settings_panel(host, key)

        self.cloud_tabs = ttk.Notebook(self.settings_tabs["cloud"])
        self.cloud_tabs.pack(fill="both", expand=True)
        for key, label in (("drive", "Google Drive"), ("supabase", "Supabase"), ("backups", "Резервные копии")):
            host = ttk.Frame(self.cloud_tabs, style="Main.TFrame")
            self.cloud_tabs.add(host, text=label)
            panels[key] = self._settings_panel(host, key)
        self.cloud_tabs.enable_traversal()
        canvas = self.settings_canvases["profile"]

        self.name_var = tk.StringVar(value=self.config.get("assistant_name", "ISH"))
        self.role_var = tk.StringVar(value=self.config.get("role", ""))
        self.personality_var = tk.StringVar(value=self.config.get("personality", ""))
        self.style_var = tk.StringVar(value=self.config.get("style", ""))
        self.mode_var = tk.StringVar(value=self.config.get("mode", "Авто"))
        self.online_url_var = tk.StringVar(value=self.config.get("online_url", ""))
        self.online_model_var = tk.StringVar(value=self.config.get("online_model", ""))
        self.api_key_var = tk.StringVar(value=self.api_key)
        self.ollama_url_var = tk.StringVar(value=self.config.get("ollama_url", ""))
        self.ollama_model_var = tk.StringVar(value=self.config.get("ollama_model", ""))
        self.temperature_var = tk.DoubleVar(value=float(self.config.get("temperature", 0.7)))
        self.theme_var = tk.StringVar(value=self.config.get("theme", "Тёмная"))
        self.font_size_var = tk.StringVar(value=str(self.config.get("font_size", 11)))
        self.font_family_var = tk.StringVar(value=str(self.config.get("font_family", "Segoe UI")))

        identity = self._make_section(panels["profile"], text="Личность и поведение", padding=12)
        identity.pack(fill="x", pady=(0, 10))
        self._form_entry(identity, "Имя помощника", self.name_var)
        self._form_entry(identity, "Роль / специализация", self.role_var)
        self._form_entry(identity, "Характер", self.personality_var)
        self._form_entry(identity, "Стиль ответов", self.style_var)
        ttk.Label(identity, text="Мои дополнительные правила", style="Panel.TLabel").pack(anchor="w", pady=(9, 4))
        instructions_frame = ttk.Frame(identity, style="Panel.TFrame")
        instructions_frame.pack(fill="x")
        instructions_frame.columnconfigure(0, weight=1)
        self.instructions_box = tk.Text(
            instructions_frame, height=5, wrap="word", relief="flat",
            borderwidth=0, highlightthickness=0, padx=9, pady=8,
            font=(self.font_family, 10),
        )
        instructions_scroll = ttk.Scrollbar(
            instructions_frame, orient="vertical", command=self.instructions_box.yview,
        )
        self.instructions_box.configure(yscrollcommand=instructions_scroll.set)
        self.instructions_box.grid(row=0, column=0, sticky="nsew")
        instructions_scroll.grid(row=0, column=1, sticky="ns")
        self.instructions_scrollbar = instructions_scroll
        self._bind_nested_text_scrolling(self.instructions_box, canvas)
        self._bind_nested_text_scrolling(instructions_scroll, canvas, text_widget=self.instructions_box)
        self.instructions_box.insert("1.0", self.config.get("instructions", ""))
        ttk.Label(identity, text="Температура ответов: ниже — строже и предсказуемее, выше — разнообразнее", style="MutedPanel.TLabel").pack(anchor="w", pady=(10, 4))
        temp_row = ttk.Frame(identity, style="Panel.TFrame")
        temp_row.pack(fill="x")
        ttk.Scale(temp_row, from_=0.0, to=1.5, variable=self.temperature_var, orient="horizontal").pack(side="left", fill="x", expand=True, padx=(0, 10))
        self.temperature_value = ttk.Label(temp_row, text=f"{self.temperature_var.get():.1f}", style="Panel.TLabel", width=4)
        self.temperature_value.pack(side="right")
        self.temperature_var.trace_add("write", lambda *_: self.temperature_value.configure(text=f"{self.temperature_var.get():.1f}"))

        connection = self._make_section(panels["models"], text="Подключение и режим работы", padding=12)
        connection.pack(fill="x", pady=(0, 10))
        ttk.Label(connection, text="Стратегия управляет выбором модели в режиме «Авто». Конфиденциальная стратегия и автономный режим всегда используют локальную Ollama.", style="Panel.TLabel", wraplength=900, justify="left").pack(anchor="w", pady=(0, 8))
        row = ttk.Frame(connection, style="Panel.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="Режим", style="Panel.TLabel").pack(side="left", padx=(0, 12))
        ttk.Combobox(row, textvariable=self.mode_var, state="readonly", values=["Авто", "Только онлайн", "Только локально"], width=22).pack(side="left")

        self.strategy_var = tk.StringVar()
        self.confirm_online_var = tk.BooleanVar()
        self.offline_var = tk.BooleanVar()
        self.stream_var = tk.BooleanVar()
        self.sensitive_fallback_var = tk.BooleanVar()
        self.vision_model_var = tk.StringVar()
        self._refresh_route_controls()
        ttk.Combobox(row, textvariable=self.strategy_var, state="readonly",
                     values=list(STRATEGIES), width=25).pack(side="left", padx=8)
        for label, variable in (
            ("Показывать данные перед отправкой в облачную модель или поисковик", self.confirm_online_var),
            ("Показывать ответ по мере генерации", self.stream_var),
            ("Разрешать облачный резерв для чувствительных сообщений в «Авто»", self.sensitive_fallback_var),
            ("Автономно · только этот ПК, без внешних запросов ISH", self.offline_var),
        ):
            self._make_checkbox(connection, label, variable).pack(anchor="w", pady=4)

        online = self._make_section(panels["models"], text="Онлайн-модель · совместимый Chat Completions API", padding=12)
        online.pack(fill="x", pady=(0, 10))
        self._form_entry(online, "Адрес API", self.online_url_var)
        self._form_entry(online, "Название модели у провайдера", self.online_model_var)
        ttk.Label(online, text="API-ключ", style="Panel.TLabel").pack(anchor="w", pady=(8, 4))
        key_row = ttk.Frame(online, style="Panel.TFrame")
        key_row.pack(fill="x")
        self.api_key_entry = ttk.Entry(key_row, textvariable=self.api_key_var, show="●")
        self.api_key_entry.pack(side="left", fill="x", expand=True)
        self.show_key_var = tk.BooleanVar(value=False)
        self._make_checkbox(key_row, "Показать", self.show_key_var, self._toggle_key, background_key="panel", wraplength=120).pack(side="left", padx=(8, 0))
        key_actions = ttk.Frame(online, style="Panel.TFrame")
        key_actions.pack(fill="x", pady=(8, 0))
        ttk.Button(key_actions, text="Проверить онлайн-подключение", command=self.test_online).pack(side="left")
        ttk.Label(online, text="API-ключ нужен только для генерации ответов облачной моделью. Для интернет-поиска и чтения общедоступных страниц ключ не требуется. Ключ хранится в Windows DPAPI; подписка ChatGPT не включает API-запросы автоматически, их стоимость определяет провайдер.", style="MutedPanel.TLabel", wraplength=900).pack(anchor="w", pady=(8, 0))

        local = self._make_section(panels["ollama"], text="Локальная модель · Ollama", padding=12)
        local.pack(fill="x", pady=(0, 10))
        self._form_entry(local, "Адрес Ollama", self.ollama_url_var)
        self._form_entry(local, "Имя установленной модели", self.ollama_model_var)
        controls = WrappingRow(local)
        controls.pack(fill="x", pady=(8, 0))
        ttk.Button(controls, text="Проверить Ollama", width=0, command=self.test_ollama)
        if sys.platform == "win32":
            self.storage_choose = ttk.Button(controls, text="Папка моделей Ollama", width=0,
                                             style="Accent.TButton", command=lambda: self.storage_action(False))
        ttk.Button(controls, text="Скопировать команду загрузки модели", width=0, command=self.copy_ollama_command)
        if sys.platform == "win32":
            ttk.Separator(local).pack(fill="x", pady=(12, 8))
            ttk.Label(local, text="Для новой загрузки выбери папку на нужном диске. Если модели уже скачаны, "
                      "нажми «Скопировать и переключить…». Оригиналы останутся на старом диске.",
                      style="MutedPanel.TLabel", wraplength=880).pack(anchor="w", pady=4)
            self.storage_status_var = tk.StringVar()
            try:
                self.storage_status_var.set(f"Выбрано · {configured_folder()}")
            except OSError:
                self.storage_status_var.set("Не удалось прочитать настройки Windows.")
            storage_actions = WrappingRow(local)
            storage_actions.pack(fill="x", pady=(4, 4))
            self.storage_copy = ttk.Button(storage_actions, text="Скопировать и переключить…", width=0,
                                           command=lambda: self.storage_action(True))
            self.storage_check = ttk.Button(storage_actions, text="Проверить папку", width=0,
                                            command=self.storage_action)
            ttk.Label(local, textvariable=self.storage_status_var, style="MutedPanel.TLabel",
                      wraplength=880).pack(anchor="w", pady=(0, 4))
        ttk.Separator(local).pack(fill="x", pady=(12, 8))
        ttk.Label(local, text="Автоподбор для этого ПК", style="Panel.TLabel").pack(anchor="w")
        ttk.Label(local, text="ИШ подберёт модели для чата и разработки, затем загрузит недостающие через Ollama. "
                  "Для пары 8B и 7B нужно около 10 ГБ на диске. После ответа ИШ просит Ollama выгрузить модель. "
                  "Указанные вручную модели ролей имеют приоритет.",
                  style="MutedPanel.TLabel", wraplength=880).pack(anchor="w", pady=4)
        self.profile_large_var = tk.BooleanVar(value=False)
        self.profile_large = self._make_checkbox(
            local, "Qwen3 14B для сложных вопросов · ещё около 9,3 ГБ на диске, возможны задержки",
            self.profile_large_var, background_key="panel")
        self.profile_large.pack(anchor="w")
        profile_actions = WrappingRow(local)
        profile_actions.pack(fill="x", pady=(6, 4))
        self.profile_setup = ttk.Button(profile_actions, text=PROFILE_BUTTON, width=0,
                                        style="Accent.TButton", command=self.setup_profile)
        self.profile_restore = ttk.Button(profile_actions, text="Вернуть прежнюю модель", width=0, command=self.restore_profile)
        self.profile_status_var = tk.StringVar()
        self.profile_usage_var = tk.StringVar()
        for var in (self.profile_status_var, self.profile_usage_var):
            ttk.Label(local, textvariable=var, style="MutedPanel.TLabel", wraplength=880).pack(anchor="w", pady=2)
        self._refresh_profile()
        self._form_entry(local, "Модель Ollama для Vision · например, gemma3:4b", self.vision_model_var)

        drive = self._make_section(panels["drive"], text="Основное облако · Google Drive · сквозное шифрование", padding=12)
        drive.pack(fill="x", pady=(0, 10))
        ttk.Label(
            drive,
            text="Google Drive — основное хранилище ISH. Данные шифруются на компьютере до отправки и сохраняются в отдельной видимой папке «ISH Cloud». Приложение запрашивает только доступ drive.file к собственным файлам, а не ко всему диску. Укажи OAuth Desktop Client ID/Secret из Google Cloud Console и отдельную парольную фразу E2E.",
            style="MutedPanel.TLabel", wraplength=900, justify="left",
        ).pack(anchor="w", pady=(0, 6))
        self.google_drive_client_id_var = tk.StringVar(value=str(self.config.get("google_drive_client_id", "")))
        self.google_drive_client_secret_var = tk.StringVar()
        self.google_drive_e2e_password_var = tk.StringVar()
        self.google_drive_limit_var = tk.StringVar(value=str(self.config.get("google_drive_storage_limit_gb", 10)))
        self._form_entry(drive, "Google OAuth Client ID (тип Desktop app)", self.google_drive_client_id_var)
        ttk.Label(drive, text="Google OAuth Client Secret", style="Panel.TLabel").pack(anchor="w", pady=(8, 4))
        ttk.Entry(drive, textvariable=self.google_drive_client_secret_var, show="●").pack(fill="x")
        ttk.Label(drive, text="Пароль сквозного шифрования (не менее 10 символов; одинаковый на всех устройствах)", style="Panel.TLabel").pack(anchor="w", pady=(8, 4))
        ttk.Entry(drive, textvariable=self.google_drive_e2e_password_var, show="●").pack(fill="x")
        drive_options = ttk.Frame(drive, style="Panel.TFrame")
        drive_options.pack(fill="x", pady=(8, 2))
        ttk.Label(drive_options, text="Мягкий лимит каталога ISH, ГБ", style="Panel.TLabel").pack(side="left")
        ttk.Combobox(drive_options, textvariable=self.google_drive_limit_var, state="readonly", width=8, values=["5", "8", "10"]).pack(side="left", padx=8)
        ttk.Label(drive, text="Это лимит приложения, не квота всего Google-аккаунта.", style="MutedPanel.TLabel").pack(anchor="w")
        drive_actions = WrappingRow(drive)
        drive_actions.pack(fill="x", pady=(7, 2))
        ttk.Button(drive_actions, text="Подключить Google Drive", style="Accent.TButton", command=self.google_drive_connect)
        ttk.Button(drive_actions, text="Отключить Google Drive", command=self.google_drive_disconnect)
        self.google_drive_status_var = tk.StringVar(value=("Google Drive подключён — основное облако." if self.google_drive_session_ready else "Google Drive не подключён. Сначала создай OAuth Desktop Client в Google Cloud Console."))
        ttk.Label(drive, textvariable=self.google_drive_status_var, style="MutedPanel.TLabel", wraplength=900).pack(anchor="w", pady=(7, 0))

        cloud = self._make_section(panels["supabase"], text="Резервное облако · Supabase · сквозное шифрование", padding=12)
        cloud.pack(fill="x", pady=(0, 10))
        ttk.Label(
            cloud,
            text="Supabase остаётся дополнительным хранилищем зашифрованного состояния приложения (диалоги, настройки и знания). ZIP-архивы резервных копий отправляются в Google Drive; если он недоступен, локальный архив сохраняется в очереди до восстановления связи. Supabase не заменяет очередь ZIP-копий. Настройка необязательна. Для Free учитывай 500 МБ размера базы данных (не 2 ГБ диска PostgreSQL).",
            style="MutedPanel.TLabel", wraplength=900, justify="left",
        ).pack(anchor="w", pady=(0, 6))
        self.cloud_url_var = tk.StringVar(value=str(self.config.get("cloud_url", "")))
        self.cloud_publishable_key_var = tk.StringVar(value=str(self.config.get("cloud_publishable_key", "")))
        self.cloud_email_var = tk.StringVar(value=str(self.config.get("cloud_email", "")))
        self.cloud_account_password_var = tk.StringVar()
        self.cloud_e2e_password_var = tk.StringVar()
        self.cloud_auto_sync_var = tk.BooleanVar(value=bool(self.config.get("cloud_auto_sync", True)))
        self._form_entry(cloud, "URL проекта Supabase", self.cloud_url_var)
        self._form_entry(cloud, "Публичный ключ Supabase (publishable key или legacy anon key)", self.cloud_publishable_key_var)
        self._form_entry(cloud, "Электронная почта аккаунта", self.cloud_email_var)
        ttk.Label(cloud, text="Пароль аккаунта Supabase", style="Panel.TLabel").pack(anchor="w", pady=(8, 4))
        ttk.Entry(cloud, textvariable=self.cloud_account_password_var, show="●").pack(fill="x")
        ttk.Label(cloud, text="Пароль E2E для резервной копии (может совпадать с Google Drive)", style="Panel.TLabel").pack(anchor="w", pady=(8, 4))
        ttk.Entry(cloud, textvariable=self.cloud_e2e_password_var, show="●").pack(fill="x")
        self._make_checkbox(cloud, "Автоматически синхронизировать данные с облаком", self.cloud_auto_sync_var, background_key="panel").pack(anchor="w", pady=(8, 4))
        cloud_actions = WrappingRow(cloud)
        cloud_actions.pack(fill="x", pady=(4, 2))
        ttk.Button(cloud_actions, text="Создать резервный аккаунт", command=self.cloud_sign_up)
        ttk.Button(cloud_actions, text="Подключить резерв Supabase", style="Accent.TButton", command=self.cloud_sign_in)
        ttk.Button(cloud_actions, text="Синхронизировать сейчас", command=self.cloud_sync_now)
        ttk.Button(cloud_actions, text="Сохранить параметры", command=self.save_cloud_preferences)
        ttk.Button(cloud_actions, text="Отключить Supabase", command=self.cloud_sign_out)
        self.cloud_status_var = tk.StringVar(value=("Supabase подключён как резервное облако." if self.cloud_session_ready else "Резервный Supabase не подключён."))
        ttk.Label(cloud, textvariable=self.cloud_status_var, style="MutedPanel.TLabel", wraplength=900).pack(anchor="w", pady=(7, 0))

        resources = self._make_section(panels["resources"], text="Управление нагрузкой компьютера", padding=12)
        resources.pack(fill="x", pady=(0, 10))
        self.monitor_var = tk.StringVar()
        ttk.Label(resources, textvariable=self.monitor_var, style="Panel.TLabel",
                  wraplength=630).pack(anchor="w", pady=6)
        self.root.after(400, self._monitor_resources)
        self.resource_profile_var = tk.StringVar(value=next(
            (k for k, v in PROFILES.items() if v == self.config.get("resource_profile")), "Пользовательский"))
        profile = ttk.Combobox(resources, values=list(PROFILES), state="readonly",
                               textvariable=self.resource_profile_var, width=28)
        profile.pack(anchor="w", pady=6)
        profile.bind("<<ComboboxSelected>>", self._preview_resources)
        fields = ttk.Frame(resources, style="Panel.TFrame")
        fields.pack(fill="x")
        self.background_ram_var = tk.StringVar(value=str(self.config.get("background_ram_limit_mb", 5120)))
        self.reserve_var = tk.StringVar(value=str(self.config.get("background_min_available_ram_mb", 8192)))
        self.background_cpu_var = tk.StringVar(value=str(self.config.get("background_cpu_limit_percent", 85)))
        self.idle_var = tk.StringVar(value=str(self.config.get("model_idle_minutes", 2)))
        for i, (label, var) in enumerate((
            ("Бюджет, МБ", self.background_ram_var), ("Резерв, МБ", self.reserve_var),
            ("CPU, %", self.background_cpu_var), ("Выгрузка, мин", self.idle_var),
        )):
            ttk.Label(fields, text=label, style="Panel.TLabel").grid(row=0, column=i, padx=4)
            field = ttk.Entry(fields, textvariable=var, width=11)
            field.grid(row=1, column=i, padx=4, pady=4)
            if i < 3:
                field.bind("<KeyRelease>", lambda e: self.resource_profile_var.set("Пользовательский"))
        self.game_var = tk.BooleanVar(value=self.config.get("auto_game_mode", False))
        self._make_checkbox(resources, "Приостанавливать фон при полноэкранной игре Direct3D",
                            self.game_var).pack(anchor="w", pady=6)
        ttk.Label(resources, text="Бюджет мягкий, от 1 до 128 ГБ. Ноль минут выгружает модель Ollama сразу после ответа.",
                  style="MutedPanel.TLabel", wraplength=560).pack(anchor="w")
        ttk.Button(resources, text="Применить профиль", command=self.save_resource_settings).pack(anchor="w", pady=6)
        self.resource_status_var = tk.StringVar()
        ttk.Label(resources, textvariable=self.resource_status_var, style="MutedPanel.TLabel",
                  wraplength=550).pack(anchor="w")

        appearance = self._make_section(panels["appearance"], text="Внешний вид", padding=12)
        appearance.pack(fill="x", pady=(0, 10))
        appearance_row = WrappingRow(appearance)
        appearance_row.pack(fill="x")
        field = appearance_row.field("Тема")
        ttk.Combobox(field, textvariable=self.theme_var, state="readonly", values=["Тёмная", "Светлая"], width=14).pack(side="left")
        field = appearance_row.field("Шрифт")
        ttk.Combobox(field, textvariable=self.font_family_var, state="readonly", values=["Segoe UI", "Arial", "Verdana"], width=14).pack(side="left")
        field = appearance_row.field("Размер")
        ttk.Combobox(field, textvariable=self.font_size_var, state="readonly", values=["10", "11", "12", "13", "14", "15", "16"], width=5).pack(side="left")

        backups = self._make_section(panels["backups"], text="Резервные копии памяти и данных", padding=12)
        backups.pack(fill="x", pady=(0, 10))
        ttk.Label(
            backups,
            text="Ежедневные копии содержат историю, память, настройки, базу знаний, навыки и плагины. Google Drive хранит отдельный AES-256-GCM зашифрованный архив; без E2E-пароля его нельзя прочитать. Локальная копия остаётся запасной, а при отсутствии интернета отправка в облако ставится в очередь. Папка расположена рядом с папкой установки, а не внутри неё — автообновление её не удалит.",
            style="MutedPanel.TLabel", wraplength=900, justify="left",
        ).pack(anchor="w", pady=(0, 8))
        self.backup_dir_var = tk.StringVar(value=str(self._backup_directory()))
        backup_location = ttk.Frame(backups, style="Panel.TFrame")
        backup_location.pack(fill="x", pady=(0, 7))
        backup_location.columnconfigure(1, weight=1)
        ttk.Label(backup_location, text="Папка на диске:", style="Panel.TLabel").grid(row=0, column=0, padx=4)
        ttk.Entry(backup_location, textvariable=self.backup_dir_var, state="readonly").grid(row=0, column=1, sticky="ew", padx=4)
        ttk.Button(backup_location, text="Выбрать…", command=self.choose_backup_directory).grid(row=0, column=2, padx=4)

        self.auto_backup_var = tk.BooleanVar(value=bool(self.config.get("auto_backup_enabled", True)))
        self._make_checkbox(
            backups, "Создавать резервную копию автоматически каждый день",
            self.auto_backup_var, background_key="panel",
        ).pack(anchor="w", pady=(4, 0))
        backup_options = ttk.Frame(backups, style="Panel.TFrame")
        backup_options.pack(fill="x", pady=(0, 6))
        ttk.Label(backup_options, text="Локально:", style="Panel.TLabel").pack(side="left", padx=(0, 5))
        self.backup_retention_var = tk.StringVar(value=str(self.config.get("backup_retention_count", 7)))
        ttk.Combobox(
            backup_options, textvariable=self.backup_retention_var, state="readonly",
            width=5, values=["3", "7", "14", "30"],
        ).pack(side="left")
        ttk.Label(backup_options, text="копий", style="MutedPanel.TLabel").pack(side="left", padx=(4, 0))

        self.backup_cloud_enabled_var = tk.BooleanVar(value=bool(self.config.get("backup_cloud_enabled", True)))
        self._make_checkbox(
            backups, "Шифровать и отправлять копии в Google Drive",
            self.backup_cloud_enabled_var, background_key="panel",
        ).pack(anchor="w", pady=(4, 0))
        cloud_backup_options = ttk.Frame(backups, style="Panel.TFrame")
        cloud_backup_options.pack(fill="x", pady=(2, 6))
        ttk.Label(cloud_backup_options, text="В облаке хранить:", style="Panel.TLabel").pack(side="left", padx=(0, 5))
        self.backup_cloud_retention_var = tk.StringVar(value=str(self.config.get("backup_cloud_retention_count", 7)))
        ttk.Combobox(
            cloud_backup_options, textvariable=self.backup_cloud_retention_var, state="readonly",
            width=5, values=["3", "7", "14", "30"],
        ).pack(side="left")
        ttk.Label(cloud_backup_options, text="копий", style="MutedPanel.TLabel").pack(side="left", padx=(4, 0))

        self.backup_supabase_enabled_var = tk.BooleanVar(value=bool(self.config.get("backup_supabase_enabled", False)))
        self._make_checkbox(
            backups,
            "Дополнительно дублировать зашифрованные ZIP-архивы в Supabase Storage",
            self.backup_supabase_enabled_var, background_key="panel",
        ).pack(anchor="w", pady=(4, 0))
        supabase_backup_options = ttk.Frame(backups, style="Panel.TFrame")
        supabase_backup_options.pack(fill="x", pady=(2, 6))
        ttk.Label(supabase_backup_options, text="В Supabase хранить:", style="Panel.TLabel").pack(side="left", padx=(0, 5))
        self.backup_supabase_retention_var = tk.StringVar(value=str(self.config.get("backup_supabase_retention_count", 7)))
        ttk.Combobox(
            supabase_backup_options, textvariable=self.backup_supabase_retention_var, state="readonly",
            width=5, values=["3", "7", "14", "30"],
        ).pack(side="left")
        ttk.Label(supabase_backup_options, text="копий", style="MutedPanel.TLabel").pack(side="left", padx=(4, 0))

        backup_actions = WrappingRow(backups)
        backup_actions.pack(fill="x", pady=(4, 4))
        ttk.Button(backup_actions, text="Создать копию сейчас", style="Accent.TButton", command=self.create_local_backup)
        ttk.Button(backup_actions, text="Восстановить с диска…", command=self.restore_local_backup)
        ttk.Button(backup_actions, text="Восстановить из Google Drive…", command=self.restore_cloud_backup)
        ttk.Button(backup_actions, text="Отправить ожидающие копии", command=self.upload_pending_backups_now)
        backup_actions2 = WrappingRow(backups)
        backup_actions2.pack(fill="x", pady=(2, 0))
        ttk.Button(backup_actions2, text="Открыть папку копий", command=self.open_backup_folder)
        ttk.Button(backup_actions2, text="Восстановить из Supabase…", command=self.restore_supabase_backup)
        ttk.Button(backup_actions2, text="Сохранить настройки копирования", command=self.save_backup_settings)
        self.backup_status_var = tk.StringVar(value="Папка резервных копий: " + str(self._backup_directory()))
        ttk.Label(backups, textvariable=self.backup_status_var, style="MutedPanel.TLabel", wraplength=900).pack(anchor="w", pady=(6, 0))

        # Keep the common actions within reach even at the bottom of a long form.
        bottom = WrappingRow(page, style="Main.TFrame")
        bottom.grid(row=3, column=0, sticky="ew", pady=(6, 0))
        ttk.Button(bottom, text="Сохранить настройки", width=0, style="Accent.TButton", command=self.save_settings)
        ttk.Button(bottom, text="Открыть папку данных", width=0, command=self.open_data_folder)
        ttk.Button(bottom, text="Сбросить настройки", width=0, command=self.reset_settings)
        self._jump_settings_to("profile")

    def _form_entry(self, parent: ttk.Frame, label: str, variable: tk.StringVar) -> None:
        ttk.Label(parent, text=label, style="Panel.TLabel").pack(anchor="w", pady=(7, 4))
        entry = ttk.Entry(parent, textvariable=variable)
        entry.pack(fill="x")
        # Make clipboard paste reliable in packaged Windows builds as well as
        # through a right-click menu; keep the normal Entry copy/cut behavior.
        entry.bind("<Control-v>", self._paste_entry_shortcut, add="+")
        entry.bind("<Control-V>", self._paste_entry_shortcut, add="+")
        entry.bind("<Shift-Insert>", self._paste_entry_shortcut, add="+")
        menu = tk.Menu(entry, tearoff=0)
        menu.add_command(label="Вырезать", command=lambda field=entry: field.event_generate("<<Cut>>"))
        menu.add_command(label="Копировать", command=lambda field=entry: field.event_generate("<<Copy>>"))
        menu.add_command(label="Вставить", command=lambda field=entry: self._paste_entry_clipboard(field))
        menu.add_separator()
        menu.add_command(label="Выделить всё", command=lambda field=entry: field.selection_range(0, tk.END))
        bind_clipboard_menu(entry, menu)

    @staticmethod
    def _paste_entry_clipboard(entry: ttk.Entry) -> None:
        try:
            clipboard_text = entry.clipboard_get()
        except tk.TclError:
            return
        try:
            if entry.selection_present():
                start, end = entry.index("sel.first"), entry.index("sel.last")
            else:
                start = end = entry.index("insert")
            entry.delete(start, end)
            entry.insert(start, clipboard_text)
            entry.icursor(start + len(clipboard_text))
        except tk.TclError:
            return

    def _paste_entry_shortcut(self, event: tk.Event) -> str:
        self._paste_entry_clipboard(event.widget)
        return "break"

    def _build_memory_page(self) -> None:
        # On short screens the options must scroll instead of squeezing the
        # list to zero height. On tall screens the list uses the spare space.
        host = self.pages["memory"]
        canvas = self.memory_page_canvas = ScrollCanvas(host, highlightthickness=0, bd=0)
        scroll = ttk.Scrollbar(host, orient="vertical", command=canvas.yview)
        scroll.pack(side="right", fill="y")
        canvas.pack(fill="both", expand=True)
        canvas.configure(yscrollcommand=scroll.set)
        content = ttk.Frame(canvas)
        window_id = canvas.create_window((0, 0), window=content, anchor="nw")
        content.columnconfigure(0, weight=1)
        content.bind("<Configure>", canvas.sync_region)

        def resize(event: tk.Event) -> None:
            canvas.itemconfigure(window_id, width=event.width)
            content.rowconfigure(0, minsize=event.height)

        canvas.bind("<Configure>", resize)
        page = ttk.Frame(content)
        page.grid(row=0, column=0, sticky="nsew")
        page.rowconfigure(2, weight=1)
        page.columnconfigure(0, weight=1)
        ttk.Label(page, text="Память ISH", style="PageTitle.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(page, text="Память хранится локально и попадает в зашифрованную облачную копию при включённой синхронизации.", style="Muted.TLabel", wraplength=900).grid(row=1, column=0, sticky="w", pady=(6, 12))
        body = ttk.Frame(page)
        body.grid(row=2, column=0, sticky="nsew")
        body.rowconfigure(0, weight=1)
        body.columnconfigure(0, weight=1)
        self.memory_list = tk.Listbox(body, height=5, relief="flat", borderwidth=0, highlightthickness=0, selectbackground="#66508F", font=(self.font_family, 11), activestyle="none")
        self.memory_list.grid(row=0, column=0, sticky="nsew")
        memory_scroll = ttk.Scrollbar(body, orient="vertical", command=self.memory_list.yview)
        memory_scroll.grid(row=0, column=1, sticky="ns")
        self.memory_list.configure(yscrollcommand=memory_scroll.set)
        self._bind_nested_text_scrolling(self.memory_list, canvas)
        self._bind_nested_text_scrolling(memory_scroll, canvas, text_widget=self.memory_list)
        bottom = ttk.Frame(page, padding=(0, 12, 0, 0))
        bottom.grid(row=3, column=0, sticky="ew")
        bottom.columnconfigure(0, weight=1)
        self.memory_entry_var = tk.StringVar()
        entry = ttk.Entry(bottom, textvariable=self.memory_entry_var)
        entry.grid(row=0, column=0, sticky="ew")
        entry.bind("<Return>", lambda _e: self.add_memory())
        actions = WrappingRow(bottom, style="Main.TFrame")
        actions.grid(row=1, column=0, sticky="ew", pady=(4, 0))
        ttk.Button(actions, text="Добавить", style="Accent.TButton", command=self.add_memory)
        ttk.Button(actions, text="Изменить", command=self.edit_memory)
        ttk.Button(actions, text="Удалить", command=self.remove_memory)
        ttk.Button(actions, text="Очистить всё", command=self.clear_memory)
        self.memory_count_var = tk.StringVar(value="0 записей")
        ttk.Label(page, textvariable=self.memory_count_var, style="Muted.TLabel").grid(row=4, column=0, sticky="w", pady=(8, 0))
        self.auto_memory_var = tk.BooleanVar(value=bool(self.config.get("auto_memory", True)))
        self._make_checkbox(page, "Автоматически запоминать явные факты и предпочтения из моих сообщений", self.auto_memory_var, self._toggle_auto_memory, background_key="bg", wraplength=820).grid(row=5, column=0, sticky="w", pady=(12, 0))
        ttk.Label(page, text="Запоминаются явные факты. Пароли, ключи, контакты и чувствительные сведения отфильтровываются.", style="Muted.TLabel", wraplength=900).grid(row=6, column=0, sticky="w", pady=(5, 0))
        self.memory_semantic_var = tk.BooleanVar(value=bool(self.config.get("memory_semantic_enabled", True)))
        self._make_checkbox(page, "Искать воспоминания по смыслу через локальную Ollama", self.memory_semantic_var, self._toggle_memory_semantic, background_key="bg", wraplength=820).grid(row=7, column=0, sticky="w", pady=(10, 0))
        embedding_row = ttk.Frame(page)
        embedding_row.grid(row=8, column=0, sticky="ew", pady=(6, 0))
        embedding_row.columnconfigure(1, weight=1)
        ttk.Label(embedding_row, text="Модель смыслового поиска:").grid(row=0, column=0)
        self.memory_embedding_model_var = tk.StringVar(value=str(self.config.get("memory_embedding_model", "nomic-embed-text")))
        ttk.Entry(embedding_row, textvariable=self.memory_embedding_model_var, width=28).grid(row=0, column=1, sticky="ew", padx=(8, 6))
        ttk.Button(embedding_row, text="Сохранить", command=self.save_memory_semantic_settings).grid(row=0, column=2)
        ttk.Label(page, text="Для векторного поиска установи модель в Ollama: ollama pull nomic-embed-text. Если модель или Ollama недоступна, ИИ автоматически использует локальный поиск по словам и похожим понятиям. Векторный кеш остаётся на компьютере.", style="Muted.TLabel", wraplength=900).grid(row=9, column=0, sticky="w", pady=(5, 0))
        fit_page_labels(page)
        self._refresh_memory_list()

    def _build_windows_page(self) -> None:
        page = self.pages["windows"]
        page.columnconfigure(0, weight=1)
        page.rowconfigure(2, weight=1)
        ttk.Label(page, text="Управление Windows и голос", style="PageTitle.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 6))
        ttk.Label(page, text="ISH может открыть выбранные приложения и стандартные папки. Произвольные команды PowerShell/CMD не выполняются.", style="Muted.TLabel", wraplength=900).grid(row=1, column=0, columnspan=2, sticky="w", pady=(0, 12))

        # This page contains more controls than fit in a typical laptop window.
        # Put the whole Windows/voice content in a Canvas so the global wheel
        # handler can find the nearest Canvas ancestor for every child widget.
        scroll_canvas = ScrollCanvas(page, highlightthickness=0, borderwidth=0, takefocus=0)
        scrollbar = ttk.Scrollbar(page, orient="vertical", command=scroll_canvas.yview)
        scroll_canvas.configure(yscrollcommand=scrollbar.set)
        scroll_canvas.grid(row=2, column=0, sticky="nsew")
        scrollbar.grid(row=2, column=1, sticky="ns")
        body = ttk.Frame(scroll_canvas)
        body_window = scroll_canvas.create_window((0, 0), window=body, anchor="nw")
        body.bind(
            "<Configure>",
            scroll_canvas.sync_region,
        )
        scroll_canvas.bind(
            "<Configure>",
            lambda event: scroll_canvas.itemconfigure(body_window, width=event.width),
        )
        self.windows_page_canvas = scroll_canvas
        body.columnconfigure(0, weight=1)
        shortcuts = WrappingRow(body, style="Main.TFrame", stretch=True)
        shortcuts.grid(row=0, column=0, sticky="ew", pady=(0, 7))
        apps = self._make_section(shortcuts, text="Запуск приложений", padding=12)
        app_items = [("Блокнот", "блокнот"), ("Калькулятор", "калькулятор"), ("Проводник", "проводник"), ("Paint", "paint"), ("Диспетчер задач", "диспетчер задач"), ("Панель управления", "панель управления"), ("Параметры Windows", "настройки")]
        for index, (label, key) in enumerate(app_items):
            ttk.Button(apps, text=label, command=lambda item=key: self._run_windows_app(item)).grid(row=index // 2, column=index % 2, sticky="ew", padx=4, pady=4)
        apps.columnconfigure(0, weight=1)
        apps.columnconfigure(1, weight=1)

        folders = self._make_section(shortcuts, text="Открыть стандартную папку", padding=12)
        folder_items = [("Рабочий стол", "рабочий стол"), ("Загрузки", "загрузки"), ("Документы", "документы"), ("Изображения", "изображения"), ("Музыка", "музыка"), ("Видео", "видео"), ("Домашняя папка", "домой")]
        for index, (label, key) in enumerate(folder_items):
            ttk.Button(folders, text=label, command=lambda item=key: self._run_windows_folder(item)).grid(row=index // 2, column=index % 2, sticky="ew", padx=4, pady=4)
        folders.columnconfigure(0, weight=1)
        folders.columnconfigure(1, weight=1)

        voice = self._make_section(body, text="Голосовой помощник", padding=12)
        voice.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        voice.columnconfigure(0, weight=1)
        self.voice_status_var = tk.StringVar(value="Микрофон отключён. Разреши доступ в этом окне, когда захочешь говорить с ИИ.")
        ttk.Label(voice, text="Голосовой ввод и озвучивание управляются прямо здесь. Приложение не слушает постоянно: запись начинается только после нажатия кнопки.", style="Panel.TLabel", wraplength=740).grid(row=0, column=0, sticky="w")
        self.microphone_enabled_var = tk.BooleanVar(value=bool(self.config.get("microphone_enabled", False)))
        self._make_checkbox(voice, "Разрешить приложению использовать микрофон", self.microphone_enabled_var, self._toggle_microphone_access, background_key="panel").grid(row=1, column=0, sticky="w", pady=(8, 4))
        actions = ttk.Frame(voice, style="Panel.TFrame")
        actions.grid(row=2, column=0, sticky="ew", pady=(4, 4))
        main_actions = WrappingRow(actions)
        main_actions.pack(fill="x", pady=(0, 6))
        self.voice_start_button = ttk.Button(main_actions, text="🎙 Начать говорить", style="Accent.TButton", command=self.start_voice_input, state="normal" if self.microphone_enabled_var.get() else "disabled")
        self.voice_stop_button = ttk.Button(main_actions, text="■ Остановить микрофон", command=self.stop_voice_input, state="disabled")
        ttk.Button(main_actions, text="🔊 Озвучить ответ", command=self.speak_last_answer)
        ttk.Button(main_actions, text="Персонаж", command=self.toggle_avatar)
        secondary_actions = WrappingRow(actions)
        secondary_actions.pack(fill="x")
        self.voice_tts_var = tk.BooleanVar(value=bool(self.config.get("voice_tts", False)))
        self._make_checkbox(secondary_actions, "Автоматически озвучивать ответы", self.voice_tts_var, self._toggle_voice_tts, background_key="panel", wraplength=280)
        ttk.Button(secondary_actions, text="Настройки микрофона Windows", command=self.open_windows_microphone_privacy)

        voice_library = self._make_section(voice, text="Голоса озвучивания ответов", padding=10)
        voice_library.grid(row=3, column=0, sticky="ew", pady=(10, 4))
        voice_library.columnconfigure(0, weight=1)
        ttk.Label(voice_library, text="Выбери русский голос Piper. После загрузки он озвучивает текст на этом компьютере без интернета.", style="MutedPanel.TLabel", wraplength=720).grid(row=0, column=0, sticky="w", pady=(0, 8))
        self.tts_voice_var = tk.StringVar(value="")
        self.tts_voice_combo = ttk.Combobox(voice_library, textvariable=self.tts_voice_var, state="readonly", width=42)
        self.tts_voice_combo.grid(row=1, column=0, sticky="ew")
        self.tts_voice_combo.bind("<<ComboboxSelected>>", self._on_tts_voice_selected)
        voice_actions = WrappingRow(voice_library)
        voice_actions.grid(row=2, column=0, sticky="ew", pady=(8, 0))
        ttk.Button(voice_actions, text="Загрузить голос", style="Accent.TButton", command=self.download_selected_tts_voice)
        ttk.Button(voice_actions, text="Удалить голос", command=self.delete_selected_tts_voice)
        ttk.Button(voice_actions, text="Использовать системный голос Windows", command=self.use_system_tts_voice)
        ttk.Button(voice_actions, text="Прослушать пример", command=self.preview_selected_tts_voice)
        self.tts_voice_progress = ttk.Progressbar(voice_library, orient="horizontal", mode="determinate", maximum=100)
        self.tts_voice_progress.grid(row=3, column=0, sticky="ew", pady=(10, 4))
        self.tts_voice_status_var = tk.StringVar(value="Системный голос Windows. Можно скачать локальный русский голос Piper (около 60 МБ).")
        ttk.Label(voice_library, textvariable=self.tts_voice_status_var, style="MutedPanel.TLabel", wraplength=740).grid(row=4, column=0, sticky="w")
        self._refresh_tts_voice_controls()

        ttk.Label(voice, textvariable=self.voice_status_var, style="MutedPanel.TLabel", wraplength=740).grid(row=4, column=0, sticky="w", pady=(7, 0))
        ttk.Label(page, text="Распознавание речи отправляет аудиофрагмент в сервис Google Speech Recognition через интернет. Голоса Piper скачиваются один раз и озвучивают ответы локально. Системный голос Windows не требует загрузки. Микрофон остаётся выключенным, пока ты явно не разрешишь доступ.", style="Muted.TLabel", wraplength=740).grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 0))

    def open_workshop_skills(self) -> None:
        self.show_page("workshop")
        self._show_workshop_tab("skills")

    def _show_workshop_tab(self, key: str) -> None:
        for name, host in self.workshop_tabs.items():
            if name == key:
                host.pack(fill="x")
            else:
                host.pack_forget()
            style = "SectionNav.Active.TButton" if name == key else "SectionNav.TButton"
            self.workshop_buttons[name].configure(style=style)
        self.workshop_page_canvas.yview_moveto(0)

    def _build_workshop_page(self) -> None:
        page = self.pages["workshop"]
        page.columnconfigure(0, weight=1)
        page.rowconfigure(2, weight=1)
        ttk.Label(page, text="Навыки, плагины и развитие", style="PageTitle.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        navigation = WrappingRow(page, style="Main.TFrame", stretch=True)
        navigation.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        canvas = ScrollCanvas(page, highlightthickness=0, borderwidth=0)
        scroll = ttk.Scrollbar(page, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        canvas.grid(row=2, column=0, sticky="nsew")
        scroll.grid(row=2, column=1, sticky="ns")
        self.workshop_page_canvas = canvas
        content = ttk.Frame(canvas, padding=(2, 2, 12, 18))
        window_id = canvas.create_window((0, 0), window=content, anchor="nw")
        content.bind("<Configure>", canvas.sync_region)
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(window_id, width=e.width))

        self.workshop_tabs = {}
        self.workshop_buttons = {}
        for key, label in (
            ("task", "Задание"), ("analysis", "Анализ"), ("changes", "Изменения"),
            ("roles", "Роли"), ("github", "GitHub"), ("skills", "Навыки и плагины"),
            ("autonomy", "Автономия"), ("updates", "Обновления"),
        ):
            self.workshop_tabs[key] = ttk.Frame(content, style="Main.TFrame")
            self.workshop_buttons[key] = ttk.Button(
                navigation, text=label, width=0, command=lambda target=key: self._show_workshop_tab(target),
            )
        self.improve_status_var = tk.StringVar()
        ttk.Label(page, textvariable=self.improve_status_var, style="Muted.TLabel", wraplength=860).grid(
            row=3, column=0, columnspan=2, sticky="ew", pady=(4, 0),
        )
        self._build_task_panel(self.workshop_tabs["task"], canvas)
        self._build_analysis_panel(self.workshop_tabs["analysis"], canvas)
        self._build_changes_panel(self.workshop_tabs["changes"], canvas)
        self._build_development_settings()
        self._build_skills_panel(self.workshop_tabs["skills"], canvas)
        autonomous = self._make_section(self.workshop_tabs["autonomy"], text="Автономное развитие", padding=12)
        autonomous.pack(fill="x")
        self.autonomy = AutonomyController(self, autonomous, canvas)
        self._build_updates_panel(self.workshop_tabs["updates"])
        self._show_workshop_tab("task")
        self._refresh_skill_list()

    def _build_task_panel(self, host, canvas) -> None:
        self_dev = self._make_section(host, text="Что нужно изменить?", padding=14)
        self_dev.pack(fill="x")
        ttk.Label(
            self_dev, text="Опиши задачу своими словами. Можно указать имя функции или текст кнопки. "
            "ИШ подберёт файл и подготовит изменения с тестами. Применение требует подтверждения.",
            style="MutedPanel.TLabel", wraplength=860,
        ).pack(anchor="w", pady=(0, 8))
        prompt_frame = ttk.Frame(self_dev, style="Panel.TFrame")
        prompt_frame.pack(fill="x", pady=(4, 2))
        self.improve_prompt_box = tk.Text(prompt_frame, height=4, wrap="word", relief="flat", borderwidth=0, highlightthickness=0, padx=9, pady=8, font=(self.font_family, 9))
        prompt_scroll = ttk.Scrollbar(prompt_frame, orient="vertical", command=self.improve_prompt_box.yview)
        self.improve_prompt_box.configure(yscrollcommand=prompt_scroll.set)
        self.improve_prompt_box.pack(side="left", fill="both", expand=True)
        prompt_scroll.pack(side="right", fill="y")
        self._install_text_clipboard_menu(self.improve_prompt_box)
        self._bind_nested_text_scrolling(self.improve_prompt_box, canvas)
        self._bind_nested_text_scrolling(prompt_scroll, canvas, text_widget=self.improve_prompt_box)
        prompt_actions = WrappingRow(self_dev)
        prompt_actions.pack(fill="x", pady=(0, 8))
        ttk.Button(prompt_actions, text="Подготовить изменения", style="Accent.TButton",
                   command=self.generate_improvement_patch)
        ttk.Button(prompt_actions, text="Копировать задание", command=self.copy_improvement_task)
        ttk.Button(prompt_actions, text="Вставить из буфера", command=self.paste_improvement_task)

        self.improve_target_var = tk.StringVar()
        self.improve_file_mode = tk.StringVar(value="Авто")
        self.improve_target_hint = tk.StringVar(value="ИШ найдёт файл по описанию задачи.")
        self._build_target_selector(self_dev)
        self.improve_prompt_box.edit_modified(False)
        self.improve_prompt_box.bind("<<Modified>>", self._task_edited, add="+")

    def _build_target_selector(self, host) -> None:
        row = WrappingRow(host)
        row.pack(fill="x", pady=(4, 2))
        group = row.field("Файл проекта")
        selector = ttk.Combobox(group, textvariable=self.improve_file_mode, state="readonly",
                                values=["Авто", *editable_project_files()], width=30)
        selector.pack(side="left")
        selector.bind("<<ComboboxSelected>>", self._file_mode_changed)
        ttk.Label(host, textvariable=self.improve_target_hint, style="MutedPanel.TLabel",
                  wraplength=860).pack(anchor="w", pady=(2, 8))

    def _build_analysis_panel(self, host, canvas) -> None:
        self_dev = self._make_section(host, text="Анализ проекта", padding=12)
        self_dev.pack(fill="x")
        self._build_target_selector(self_dev)
        review_actions = WrappingRow(self_dev)
        review_actions.pack(fill="x", pady=(2, 4))
        for label, section in (("Обзор проекта", "Связи модулей"), ("Поиск дубликатов", "Дубликаты"),
                               ("Зависимости", "Зависимости"), ("Архитектура", "Архитектура"),
                               ("Регрессионные тесты", "Регрессионные тесты"), ("История и откат", "История")):
            ttk.Button(review_actions, text=label, command=lambda key=section: self.open_project_review(key))
        self.improve_dependency_var = tk.StringVar(value="Связи модулей: будут проверены перед анализом.")
        self.improve_auto_var = tk.BooleanVar(value=bool(self.config.get("self_improve_auto_enabled", False)))
        self._make_checkbox(self_dev, "Автоанализ выбранного файла раз в сутки (без автоматического изменения кода)", self.improve_auto_var, self._toggle_auto_improvement, background_key="panel").pack(anchor="w", pady=(0, 6))
        analysis_actions = WrappingRow(self_dev)
        analysis_actions.pack(fill="x", pady=(0, 6))
        ttk.Button(analysis_actions, text="Проверить файл", command=self.analyze_improvements)
        ttk.Button(analysis_actions, text="Копировать текст улучшения", command=self.copy_selected_improvement)
        ttk.Button(analysis_actions, text="Подготовить по предложению", style="Accent.TButton", command=self.prepare_selected_improvement)
        self.background_developer_button = ttk.Button(analysis_actions, text="Фоновый разработчик: создать и проверить", command=self.run_background_developer)
        improvement_panel = ttk.Frame(self_dev, style="Panel.TFrame")
        improvement_panel.pack(fill="both", expand=True, pady=(0, 6))
        improvement_panel.columnconfigure(0, weight=1, uniform="improvements")
        improvement_panel.columnconfigure(1, weight=2, uniform="improvements")
        improvement_panel.rowconfigure(1, weight=1)
        ttk.Label(improvement_panel, text="Предложения", style="Panel.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 8))
        ttk.Label(improvement_panel, text="Как сейчас → как будет", style="Panel.TLabel").grid(row=0, column=1, sticky="w")
        improvement_list_frame = ttk.Frame(improvement_panel, style="Panel.TFrame")
        improvement_list_frame.grid(row=1, column=0, sticky="nsew", padx=(0, 8))
        improvement_list_frame.rowconfigure(0, weight=1)
        improvement_list_frame.columnconfigure(0, weight=1)
        self.improvement_listbox = tk.Listbox(
            improvement_list_frame, height=4, exportselection=False, activestyle="dotbox",
            bg=self.colors["input"], fg=self.colors["text"],
            selectbackground=self.colors["select"], selectforeground=self.colors["text"],
            relief="flat", highlightthickness=0, font=(self.font_family, 9),
        )
        improvement_list_scroll = ttk.Scrollbar(
            improvement_list_frame, orient="vertical", command=self.improvement_listbox.yview,
        )
        self.improvement_listbox.configure(yscrollcommand=improvement_list_scroll.set)
        self.improvement_listbox.grid(row=0, column=0, sticky="nsew")
        improvement_list_scroll.grid(row=0, column=1, sticky="ns")
        self.improvement_listbox.bind("<<ListboxSelect>>", self._show_selected_improvement)
        self._bind_nested_text_scrolling(self.improvement_listbox, canvas)
        self._bind_nested_text_scrolling(improvement_list_scroll, canvas, text_widget=self.improvement_listbox)
        preview_frame = ttk.Frame(improvement_panel, style="Panel.TFrame")
        preview_frame.grid(row=1, column=1, sticky="nsew")
        preview_frame.rowconfigure(0, weight=1)
        preview_frame.columnconfigure(0, weight=1)
        self.improvement_preview = tk.Text(preview_frame, height=7, wrap="word", relief="flat", borderwidth=0, highlightthickness=0, padx=9, pady=8, font=(self.font_family, 9), bg=self.colors["input"], fg=self.colors["text"])
        preview_scroll = ttk.Scrollbar(preview_frame, orient="vertical", command=self.improvement_preview.yview)
        self.improvement_preview.configure(yscrollcommand=preview_scroll.set)
        self.improvement_preview.grid(row=0, column=0, sticky="nsew")
        preview_scroll.grid(row=0, column=1, sticky="ns")
        self.improvement_preview.insert("1.0", "Включи автоанализ или запусти его вручную.")
        self.improvement_preview.configure(state="disabled")
        self._install_text_clipboard_menu(self.improvement_preview, readonly=True)
        self._bind_nested_text_scrolling(self.improvement_preview, canvas)
        self._bind_nested_text_scrolling(preview_scroll, canvas, text_widget=self.improvement_preview)
        ttk.Label(self_dev, textvariable=self.improve_dependency_var, style="MutedPanel.TLabel",
                  wraplength=860).pack(anchor="w", pady=(8, 0))

    def _build_changes_panel(self, host, canvas) -> None:
        self_dev = self._make_section(host, text="Предпросмотр изменений", padding=12)
        self_dev.pack(fill="x")
        self.patch_note = tk.StringVar(value="Здесь появится diff после подготовки изменений на вкладке «Задание».")
        ttk.Label(self_dev, textvariable=self.patch_note, style="MutedPanel.TLabel",
                  wraplength=860).pack(anchor="w")
        patch_frame = ttk.Frame(self_dev, style="Panel.TFrame")
        patch_frame.rowconfigure(0, weight=1)
        patch_frame.columnconfigure(0, weight=1)
        self.patch_preview = tk.Text(patch_frame, height=12, wrap="none", relief="flat", borderwidth=0, highlightthickness=0, padx=9, pady=8, font=("Consolas", 9))
        patch_y = ttk.Scrollbar(patch_frame, orient="vertical", command=self.patch_preview.yview)
        patch_x = ttk.Scrollbar(patch_frame, orient="horizontal", command=self.patch_preview.xview)
        self.patch_preview.configure(yscrollcommand=patch_y.set, xscrollcommand=patch_x.set)
        self.patch_preview.grid(row=0, column=0, sticky="nsew")
        patch_y.grid(row=0, column=1, sticky="ns")
        patch_x.grid(row=1, column=0, sticky="ew")
        self._bind_nested_text_scrolling(self.patch_preview, canvas)
        self._bind_nested_text_scrolling(patch_y, canvas, text_widget=self.patch_preview)
        self.patch_preview.configure(state="disabled")
        self.patch_edit = tk.BooleanVar(value=False)
        self.patch_edit_button = self._make_checkbox(
            self_dev, "Редактировать diff вручную", self.patch_edit, self._toggle_patch_editor,
        )
        self.patch_edit_button.pack(anchor="w", pady=6)
        patch_actions = WrappingRow(self_dev)
        patch_actions.pack(fill="x")
        ttk.Button(patch_actions, text="Сохранить diff", command=self.save_patch_file)
        ttk.Button(patch_actions, text="Применить проверенный diff", style="Accent.TButton", command=self.apply_improvement)
        ttk.Button(patch_actions, text="Открыть папку исходников", command=lambda: self._open_local_folder(project_dir()))

        sandbox_frame = self._make_section(self_dev, text="Защищённое тестирование — Windows Sandbox", padding=10)
        sandbox_frame.pack(fill="x", pady=(8, 6))
        ttk.Label(
            sandbox_frame,
            text="Перед запуском кода, созданного ИИ, ISH проверяет Windows Sandbox. При необходимости приложение установит системный компонент через запрос администратора Windows. Может потребоваться перезагрузка; сама программа компьютер не перезагружает. Без готовой песочницы тестовый код не запускается.",
            style="MutedPanel.TLabel", wraplength=880, justify="left",
        ).pack(anchor="w", pady=(0, 6))
        self.windows_sandbox_status_var = tk.StringVar(value="Состояние Windows Sandbox ещё не проверено.")
        ttk.Label(sandbox_frame, textvariable=self.windows_sandbox_status_var, style="MutedPanel.TLabel", wraplength=880).pack(anchor="w", pady=(0, 8))
        self.compare_performance_var = tk.BooleanVar(value=True)
        self._make_checkbox(
            sandbox_frame, "Сравнить время одинаковых тестов до и после изменений (два запуска Sandbox)",
            self.compare_performance_var, background_key="panel",
        ).pack(anchor="w", pady=4)
        sandbox_actions = WrappingRow(sandbox_frame)
        sandbox_actions.pack(fill="x")
        self.sandbox_install_button = ttk.Button(sandbox_actions, text="Установить Windows Sandbox", command=self.install_windows_sandbox)
        ttk.Button(sandbox_actions, text="Проверить состояние", command=self.refresh_windows_sandbox_status)

        delivery_actions = WrappingRow(self_dev)
        delivery_actions.pack(fill="x", pady=(6, 2))
        ttk.Button(delivery_actions, text="Сохранить изменённые файлы в Updates", command=self.save_improvement_bundle)
        ttk.Button(delivery_actions, text="Тестировать последнее предложение", command=self.test_latest_improvement_bundle)
        ttk.Button(delivery_actions, text="Создать Draft PR на GitHub", style="Accent.TButton", command=self.create_improvement_pr)
        ttk.Button(delivery_actions, text="Открыть Updates", command=self.open_updates_folder)

    def _build_development_settings(self) -> None:
        developer_models = self._make_section(self.workshop_tabs["roles"], text="Роли саморазвития", padding=8)
        developer_models.pack(fill="x", pady=(0, 8))
        ttk.Label(developer_models, text="Координатор ведёт задачу от анализа до проверки. Разработчик пишет код, "
                  "тестировщик отдельно готовит тесты. Критик проверяет оба изменения, оценщик сравнивает результаты.",
                  style="MutedPanel.TLabel", wraplength=860).pack(anchor="w")
        ttk.Label(developer_models, text="Пустое поле использует модель из автоподбора или основную, если автоподбор выключен. "
                  "Автономное развитие использует только локальные модели Ollama.",
                  style="MutedPanel.TLabel", wraplength=860).pack(anchor="w", pady=(3, 0))
        self.developer_model_vars = {}
        role_row = WrappingRow(developer_models)
        role_row.pack(fill="x", pady=(6, 0))
        for role_key, role_label in MODEL_ROLES.items():
            role_field = role_row.field(role_label)
            variable = tk.StringVar(value=str(self.config.get(f"developer_{role_key}_model", "")))
            self.developer_model_vars[role_key] = variable
            ttk.Entry(role_field, textvariable=variable, width=17).pack(side="left", expand=True, fill="x")
        ttk.Button(role_row, text="Сохранить модели", command=self.save_developer_models)

        github_frame = self._make_section(self.workshop_tabs["github"], text="GitHub Draft PR — настройки", padding=8)
        github_frame.pack(fill="x", pady=(6, 6))
        github_row = ttk.Frame(github_frame, style="Panel.TFrame")
        github_row.pack(fill="x", pady=2)
        github_row.columnconfigure(1, weight=1)
        github_row.columnconfigure(3, weight=1)
        ttk.Label(github_row, text="Репозиторий", style="Panel.TLabel").grid(row=0, column=0, padx=4)
        self.github_pr_repo_var = tk.StringVar(value=str(self.config.get("github_pr_repo", "MrNike227/ISH")))
        ttk.Entry(github_row, textvariable=self.github_pr_repo_var, width=30).grid(row=0, column=1, sticky="ew", padx=4)
        ttk.Label(github_row, text="Базовая ветка", style="Panel.TLabel").grid(row=0, column=2, padx=4)
        self.github_pr_base_var = tk.StringVar(value=str(self.config.get("github_pr_base", "main")))
        ttk.Entry(github_row, textvariable=self.github_pr_base_var, width=14).grid(row=0, column=3, sticky="ew", padx=4)
        token_row = ttk.Frame(github_frame, style="Panel.TFrame")
        token_row.pack(fill="x", pady=2)
        token_row.columnconfigure(1, weight=1)
        ttk.Label(token_row, text="GitHub token", style="Panel.TLabel").grid(row=0, column=0, padx=4)
        self.github_pr_token_var = tk.StringVar(value=unprotect_github_pr_token(self.config))
        ttk.Entry(token_row, textvariable=self.github_pr_token_var, show="*", width=52).grid(row=0, column=1, sticky="ew", padx=4)
        ttk.Button(token_row, text="Сохранить настройки GitHub", command=self.save_github_pr_settings).grid(row=0, column=2, padx=4)
        ttk.Label(
            github_frame,
            text="Нужен Fine-grained Personal Access Token: Contents — Read and write, Pull requests — Read and write, Metadata — Read-only. Токен защищается DPAPI. Создаётся отдельная ветка и Draft PR; main не изменяется, релиз не создаётся.",
            style="MutedPanel.TLabel", wraplength=860,
        ).pack(anchor="w", pady=(4, 0))

    def _build_skills_panel(self, content, canvas) -> None:
        skills = self._make_section(content, text="Мои навыки", padding=12)
        skills.pack(fill="x", pady=(0, 10))
        ttk.Label(skills, text="Навык — это сохранённая инструкция, которую ИИ будет учитывать в будущих ответах.", style="MutedPanel.TLabel", wraplength=880).pack(anchor="w")
        skill_list_frame = ttk.Frame(skills, style="Panel.TFrame")
        skill_list_frame.pack(fill="x", pady=(8, 8))
        skill_list_frame.columnconfigure(0, weight=1)
        self.skill_list = tk.Listbox(
            skill_list_frame, height=6, relief="flat", borderwidth=0,
            highlightthickness=0, activestyle="none", font=(self.font_family, 10),
        )
        skill_scroll = ttk.Scrollbar(skill_list_frame, orient="vertical", command=self.skill_list.yview)
        self.skill_list.configure(yscrollcommand=skill_scroll.set)
        self.skill_list.grid(row=0, column=0, sticky="nsew")
        skill_scroll.grid(row=0, column=1, sticky="ns")
        self._bind_nested_text_scrolling(self.skill_list, canvas)
        self._bind_nested_text_scrolling(skill_scroll, canvas, text_widget=self.skill_list)
        skill_actions = WrappingRow(skills)
        skill_actions.pack(fill="x")
        ttk.Button(skill_actions, text="＋ Создать навык", style="Accent.TButton", command=self.create_skill)
        ttk.Button(skill_actions, text="Включить / выключить", command=self.toggle_selected_skill)
        ttk.Button(skill_actions, text="Удалить", command=self.delete_selected_skill)
        ttk.Button(skill_actions, text="Открыть папку навыков", command=lambda: self._open_local_folder(self.plugin_manager.skills_dir))

        plugins = self._make_section(content, text="Python-плагины", padding=12)
        plugins.pack(fill="x", pady=(0, 10))
        ttk.Label(plugins, text="Плагины могут добавлять новые команды. Включай только код, который сам написал или внимательно проверил: Python-плагин не изолирован и получает права твоей учётной записи Windows.", style="MutedPanel.TLabel", wraplength=880).pack(anchor="w")
        self.python_plugins_var = tk.BooleanVar(value=bool(self.config.get("plugins_enabled", False)))
        self._make_checkbox(plugins, "Разрешить выполнение моих Python-плагинов", self.python_plugins_var, self._toggle_python_plugins, background_key="panel").pack(anchor="w", pady=(8, 4))
        plugin_actions = WrappingRow(plugins)
        plugin_actions.pack(fill="x")
        ttk.Button(plugin_actions, text="Создать шаблон плагина", command=self.create_python_plugin)
        ttk.Button(plugin_actions, text="Открыть папку плагинов", command=lambda: self._open_local_folder(self.plugin_manager.plugins_dir))
        self.plugin_list_var = tk.StringVar(value="")
        ttk.Label(plugins, textvariable=self.plugin_list_var, style="MutedPanel.TLabel", wraplength=880).pack(anchor="w", pady=(8, 0))

    def _build_updates_panel(self, content) -> None:
        updates = self._make_section(content, text="Автоматические обновления", padding=12)
        updates.pack(fill="x", pady=(0, 10))
        ttk.Label(updates, text="Выбери корневую папку контейнера. Внутри будут две независимые папки: App — установленная программа, Updates — предложения самоанализа и подготовленные изменения. Обновлятор заменяет только App и не затрагивает Updates.", style="MutedPanel.TLabel", wraplength=880).pack(anchor="w")
        self.update_repo_var = tk.StringVar(value=str(self.config.get("update_repo", "")))
        repo_row = ttk.Frame(updates, style="Panel.TFrame")
        repo_row.pack(fill="x", pady=(8, 4))
        ttk.Label(repo_row, text="GitHub-репозиторий", style="Panel.TLabel").pack(side="left", padx=(0, 8))
        ttk.Entry(repo_row, textvariable=self.update_repo_var, width=38).pack(side="left")
        ttk.Label(updates, text="Корневая папка контейнера", style="Panel.TLabel").pack(anchor="w", pady=(8, 0))
        install_row = ttk.Frame(updates, style="Panel.TFrame")
        install_row.pack(fill="x", pady=(8, 2))
        install_row.columnconfigure(0, weight=1)
        initial_install_dir = str(self.config.get("install_root_dir", "")).strip()
        if not initial_install_dir:
            initial_install_dir = str(default_install_root(legacy_install_dir=self.config.get("install_dir"), running_exe=Path(sys.executable) if getattr(sys, "frozen", False) else None))
        self.update_install_dir_var = tk.StringVar(value=initial_install_dir)
        ttk.Entry(install_row, textvariable=self.update_install_dir_var).grid(row=0, column=0, sticky="ew", padx=4)
        ttk.Button(install_row, text="Выбрать папку…", command=self.browse_install_dir).grid(row=0, column=1, padx=4)
        ttk.Button(install_row, text="Открыть App", command=self.open_install_folder).grid(row=0, column=2, padx=4)
        current_run_path = Path(sys.executable).resolve() if getattr(sys, "frozen", False) else Path(__file__).resolve()
        current_run_label = str(current_run_path if getattr(sys, "frozen", False) else current_run_path.parent)
        target_exe_label = str(Path(initial_install_dir).expanduser().resolve() / "App" / "ISH.exe")
        updates_path_label = str(Path(initial_install_dir).expanduser().resolve() / "Updates")
        temp_path_label = str(Path(initial_install_dir).expanduser().resolve() / "Temp")
        self.actual_run_path_var = tk.StringVar(
            value=f"Фактически запущена: {current_run_label}\nНовая папка App: {target_exe_label}\nПредложения: {updates_path_label}\nВременные файлы: {temp_path_label}"
        )
        ttk.Label(updates, textvariable=self.actual_run_path_var, style="MutedPanel.TLabel", wraplength=880).pack(anchor="w", pady=(4, 2))
        self.auto_update_var = tk.BooleanVar(value=bool(self.config.get("auto_update_check", True)))
        self._make_checkbox(updates, "Проверять наличие обновлений при запуске", self.auto_update_var, background_key="panel").pack(anchor="w", pady=4)
        self.auto_cleanup_old_versions_var = tk.BooleanVar(
            value=bool(self.config.get("auto_cleanup_old_versions", True))
        )
        self._make_checkbox(
            updates,
            "После успешного обновления автоматически искать и удалять старые копии ISH и архивные папки предыдущих установок",
            self.auto_cleanup_old_versions_var,
            background_key="panel",
        ).pack(anchor="w", pady=4)
        update_buttons = WrappingRow(updates)
        update_buttons.pack(fill="x")
        ttk.Button(update_buttons, text="Проверить обновления", command=self.check_for_updates)
        ttk.Button(update_buttons, text="Сохранить настройки обновлений", command=self.save_update_settings)
        ttk.Button(update_buttons, text="Перенести программу в App", command=self.install_current_build_to_selected_folder)
        ttk.Button(update_buttons, text="Открыть Updates", command=self.open_updates_folder)
        ttk.Button(update_buttons, text="Поиск устаревших версий", command=self.search_old_versions)
        ttk.Button(update_buttons, text="Открыть журнал обновлений", command=self.open_update_log)
        self.update_status_var = tk.StringVar(value=(
            f"Установлена версия {APP_VERSION}." if self.update_repo_var.get().strip()
            else "Укажи GitHub-репозиторий и сохрани настройки."
        ))
        ttk.Label(updates, textvariable=self.update_status_var, style="MutedPanel.TLabel", wraplength=880).pack(anchor="w", pady=(8, 0))

    def _build_research_page(self) -> None:
        page = self.pages["research"]
        page.columnconfigure(0, weight=1)
        page.rowconfigure(1, weight=1)
        ttk.Label(page, text="Интернет, исследования и база знаний", style="PageTitle.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 8))
        canvas = ScrollCanvas(page, highlightthickness=0, borderwidth=0)
        self.research_page_canvas = canvas
        scroll = ttk.Scrollbar(page, orient="vertical", command=canvas.yview)
        canvas.configure(yscrollcommand=scroll.set)
        canvas.grid(row=1, column=0, sticky="nsew")
        scroll.grid(row=1, column=1, sticky="ns")
        content = ttk.Frame(canvas, padding=(2, 2, 12, 18))
        window_id = canvas.create_window((0, 0), window=content, anchor="nw")
        content.bind("<Configure>", canvas.sync_region)
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(window_id, width=e.width))

        intro = self._make_section(content, text="Доступ в интернет", padding=12)
        intro.pack(fill="x", pady=(0, 10))
        ttk.Label(
            intro,
            text="Интернет-поиск не требует API-ключа: ISH ищет общедоступные страницы, читает ограниченное число источников и сохраняет результаты в библиотеку знаний. При подключённом облаке с включённой синхронизацией зашифрованная копия автоматически отправляется в Supabase. Фоновое исследование приостанавливается, если компьютер занят, загрузка CPU высока или свободной ОЗУ осталось менее 8 ГБ.",
            style="Panel.TLabel", wraplength=900, justify="left"
        ).pack(anchor="w")
        self.web_enabled_var = tk.BooleanVar(value=bool(self.config.get("web_search_enabled", True)))
        self._make_checkbox(intro, "Разрешить поиск и чтение публичных страниц", self.web_enabled_var, background_key="panel").pack(anchor="w", pady=(8, 2))
        self.auto_search_current_var = tk.BooleanVar(value=bool(self.config.get("auto_search_current", False)))
        self._make_checkbox(intro, "Автоматически искать свежие данные, когда вопрос явно зависит от текущей информации", self.auto_search_current_var, background_key="panel").pack(anchor="w", pady=2)
        self.use_research_library_var = tk.BooleanVar(value=bool(self.config.get("use_research_library", True)))
        self._make_checkbox(intro, "Использовать сохранённые источники в ответах ИИ", self.use_research_library_var, background_key="panel").pack(anchor="w", pady=2)

        search = self._make_section(content, text="Поиск по запросу", padding=12)
        search.pack(fill="x", pady=(0, 10))
        ttk.Label(search, text="Напиши тему или вопрос. В чате также можно начать сообщение с «поищи в интернете …».", style="MutedPanel.TLabel", wraplength=900).pack(anchor="w")
        self.research_query_var = tk.StringVar()
        ttk.Entry(search, textvariable=self.research_query_var).pack(fill="x", pady=(7, 8))
        options = WrappingRow(search)
        options.pack(fill="x")
        field = options.field("Результатов")
        self.research_results_var = tk.StringVar(value=str(self.config.get("research_results_limit", 10)))
        ttk.Combobox(field, textvariable=self.research_results_var, state="readonly", width=5, values=["3", "5", "8", "10"]).pack(side="left")
        field = options.field("Читать страниц")
        self.research_fetch_var = tk.StringVar(value=str(self.config.get("research_fetch_pages", 5)))
        ttk.Combobox(field, textvariable=self.research_fetch_var, state="readonly", width=5, values=["0", "1", "2", "3", "5"]).pack(side="left")
        ttk.Button(options, text="Искать и сохранить", style="Accent.TButton", command=self.start_manual_research)
        self.research_status_var = tk.StringVar(value="Поиск готов. Фоновое исследование выполняется по расписанию, пока компьютер не занят.")
        ttk.Label(search, textvariable=self.research_status_var, style="MutedPanel.TLabel", wraplength=900).pack(anchor="w", pady=(8, 0))

        auto = self._make_section(content, text="Самостоятельное исследование по темам", padding=12)
        auto.pack(fill="x", pady=(0, 10))
        ttk.Label(auto, text="ISH периодически ищет обновления по выбранным темам, сохраняет конспекты и источники в базу знаний, а при подключённом облаке шифрует и синхронизирует их с Supabase. Это пополнение внешней базы знаний, а не переобучение весов нейросети.", style="MutedPanel.TLabel", wraplength=900).pack(anchor="w")
        self.research_auto_var = tk.BooleanVar(value=bool(self.config.get("research_auto_enabled", True)))
        self._make_checkbox(auto, "Включить фоновое исследование по расписанию (рекомендуется)", self.research_auto_var, background_key="panel").pack(anchor="w", pady=(8, 4))
        research_topics_frame = ttk.Frame(auto, style="Panel.TFrame")
        research_topics_frame.pack(fill="x", pady=(2, 8))
        research_topics_frame.columnconfigure(0, weight=1)
        self.research_topics_box = tk.Text(
            research_topics_frame, height=4, wrap="word", relief="flat",
            borderwidth=0, highlightthickness=0, padx=9, pady=8,
            font=(self.font_family, 9),
        )
        research_topics_scroll = ttk.Scrollbar(
            research_topics_frame, orient="vertical", command=self.research_topics_box.yview,
        )
        self.research_topics_box.configure(yscrollcommand=research_topics_scroll.set)
        self.research_topics_box.grid(row=0, column=0, sticky="nsew")
        research_topics_scroll.grid(row=0, column=1, sticky="ns")
        self._bind_nested_text_scrolling(self.research_topics_box, canvas)
        self._bind_nested_text_scrolling(research_topics_scroll, canvas, text_widget=self.research_topics_box)
        self.research_topics_box.insert("1.0", str(self.config.get("research_topics", "")))
        auto_row = WrappingRow(auto)
        auto_row.pack(fill="x")
        field = auto_row.field("Интервал")
        self.research_interval_var = tk.StringVar(value=str(self.config.get("research_interval_hours", 3)))
        ttk.Combobox(field, textvariable=self.research_interval_var, state="readonly", width=7, values=["1", "3", "6", "12", "24", "48"]).pack(side="left")
        ttk.Button(auto_row, text="Сохранить настройки исследования", command=self.save_research_settings)

        library = self._make_section(content, text="База знаний · локальный кеш и облачная копия", padding=12)
        library.pack(fill="both", expand=True, pady=(0, 10))
        ttk.Label(library, text="Основная зашифрованная копия может храниться в Supabase; небольшой локальный кеш нужен для быстрых ответов и работы без сети. Источники могут устаревать — смотри дату получения и открывай исходную страницу.", style="MutedPanel.TLabel", wraplength=900).pack(anchor="w")
        list_frame = ttk.Frame(library, style="Panel.TFrame")
        list_frame.pack(fill="both", expand=True, pady=(8, 8))
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)
        self.research_list = tk.Listbox(list_frame, height=7, relief="flat", borderwidth=0, highlightthickness=0, activestyle="none", font=(self.font_family, 9))
        research_scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.research_list.yview)
        self.research_list.configure(yscrollcommand=research_scroll.set)
        self.research_list.grid(row=0, column=0, sticky="nsew")
        research_scroll.grid(row=0, column=1, sticky="ns")
        self.research_list.bind("<<ListboxSelect>>", self._show_selected_research)
        self._bind_nested_text_scrolling(self.research_list, canvas)
        self._bind_nested_text_scrolling(research_scroll, canvas, text_widget=self.research_list)
        research_preview_frame = ttk.Frame(library, style="Panel.TFrame")
        research_preview_frame.pack(fill="both", expand=True, pady=(0, 8))
        research_preview_frame.rowconfigure(0, weight=1)
        research_preview_frame.columnconfigure(0, weight=1)
        self.research_preview = tk.Text(
            research_preview_frame, height=7, wrap="word", relief="flat",
            borderwidth=0, highlightthickness=0, padx=9, pady=8,
            font=(self.font_family, 9), state="disabled",
        )
        research_preview_scroll = ttk.Scrollbar(
            research_preview_frame, orient="vertical", command=self.research_preview.yview,
        )
        self.research_preview.configure(yscrollcommand=research_preview_scroll.set)
        self.research_preview.grid(row=0, column=0, sticky="nsew")
        research_preview_scroll.grid(row=0, column=1, sticky="ns")
        self._bind_nested_text_scrolling(self.research_preview, canvas)
        self._bind_nested_text_scrolling(research_preview_scroll, canvas, text_widget=self.research_preview)
        library_actions = WrappingRow(library)
        library_actions.pack(fill="x")
        ttk.Button(library_actions, text="Открыть источник в браузере", command=self.open_selected_research_source)
        ttk.Button(library_actions, text="Удалить выбранный", command=self.delete_selected_research)
        ttk.Button(library_actions, text="Очистить базу знаний", command=self.clear_research_library)
        ttk.Button(library_actions, text="Открыть папку данных", command=self.open_data_folder)
        self._refresh_research_list()

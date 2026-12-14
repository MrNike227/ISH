# -*- coding: utf-8 -*-
"""Feature-specific ISHApp behavior extracted from main.py."""
from __future__ import annotations

import tkinter as tk
from pathlib import Path
from tkinter import filedialog

import offline
from ai_router import STRATEGIES
from app_configuration import CONFIG_PATH, DATA_DIR, DEFAULT_CONFIG
from app_helpers import atomic_json_save
from chat_tools import export_pdf
from conversation_store import now_iso
from ollama_profile import active_profile
from resource_governor import PROFILES, ResourceGovernor
from secure_storage import protect_api_key
from ui_dialogs import messagebox


class SettingsInterfaceMixin:
    def _refresh_route_controls(self):
        key = self.config.get("smart_routing_preference") if self.config.get("smart_routing_enabled", True) else "legacy"
        self.strategy_var.set(next((name for name, value in STRATEGIES.items() if value == key), "По задаче"))
        self.confirm_online_var.set(self.config.get("confirm_online", True))
        self.offline_var.set(self.config.get("offline_mode", False))
        self.sensitive_fallback_var.set(self.config.get("allow_sensitive_cloud_fallback", False))
        self.stream_var.set(self.config.get("stream_replies", True))
        self.vision_model_var.set(self.config.get("vision_model", ""))

    def _set_status(self, text: str) -> None:
        self.status_var.set(text)

    # ---------- clipboard and export ----------
    def _show_text_context_menu(self, event: tk.Event) -> None:
        try:
            tags = self.chat_view.tag_names(f"@{event.x},{event.y}")
            self._selected_question = next((int(tag[9:]) for tag in tags if tag.startswith("question_")), None)
            self.chat_context.tk_popup(event.x_root, event.y_root)
        finally:
            self.chat_context.grab_release()

    def copy_selection(self) -> None:
        try:
            selected = self.chat_view.get("sel.first", "sel.last")
        except tk.TclError:
            selected = ""
        if selected:
            self.root.clipboard_clear()
            self.root.clipboard_append(selected)
            self._set_status("Выделенный текст скопирован")

    def copy_last_answer(self) -> None:
        answer = self.store.last_answer(self.current_chat_id)
        if not answer:
            self._set_status("В этом диалоге пока нет ответа ИИ")
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(answer)
        self._set_status("Последний ответ скопирован")

    def export_chat(self) -> None:
        row = self.store.get_conversation(self.current_chat_id)
        title = (row["title"] if row else "Диалог").replace("/", "-").replace("\\", "-")
        path = filedialog.asksaveasfilename(title="Экспортировать диалог", defaultextension=".md", initialfile=title, filetypes=[("Markdown", "*.md"), ("PDF", "*.pdf"), ("Текст", "*.txt")])
        if not path:
            return
        try:
            content = self.store.export_markdown(self.current_chat_id)
            if path.lower().endswith(".pdf"):
                export_pdf(path, content)
            else:
                Path(path).write_text(content, encoding="utf-8")
            self._set_status(f"Диалог экспортирован: {Path(path).name}")
            messagebox.showinfo("Экспорт готов", f"Файл сохранён:\n{path}")
        except Exception as exc:
            messagebox.showerror("Ошибка экспорта", str(exc))

    # ---------- settings ----------
    def _set_chat_mode(self, _event: tk.Event | None = None) -> None:
        self.config["mode"] = self.chat_mode_var.get()
        self.mode_var.set(self.chat_mode_var.get())
        self._persist_config(show_message=False)
        self._set_status(f"Режим: {self.chat_mode_var.get()}")

    def _toggle_key(self) -> None:
        self.api_key_entry.configure(show="" if self.show_key_var.get() else "●")

    def _persist_config(self, show_message: bool = True) -> bool:
        try:
            protected, plain = protect_api_key(self.api_key_var.get().strip() if hasattr(self, "api_key_var") else self.api_key)
        except Exception as exc:
            messagebox.showerror("Защита API-ключа", f"Не удалось защитить API-ключ средствами Windows. Ключ не сохранён.\n\n{exc}")
            return False
        self.api_key = self.api_key_var.get().strip() if hasattr(self, "api_key_var") else self.api_key
        self.config.update({
            "smart_routing_enabled": STRATEGIES[self.strategy_var.get()] != "legacy",
            "smart_routing_preference": STRATEGIES[self.strategy_var.get()],
            "confirm_online": self.confirm_online_var.get(),
            "offline_mode": self.offline_var.get(),
            "allow_sensitive_cloud_fallback": self.sensitive_fallback_var.get(),
            "vision_model": self.vision_model_var.get().strip(),
            "stream_replies": self.stream_var.get(),
            "assistant_name": self.name_var.get().strip() or "ISH",
            "role": self.role_var.get().strip(),
            "personality": self.personality_var.get().strip(),
            "style": self.style_var.get().strip(),
            "instructions": self.instructions_box.get("1.0", "end").strip(),
            "mode": self.mode_var.get(),
            "online_url": self.online_url_var.get().strip(),
            "online_model": self.online_model_var.get().strip(),
            "online_api_key_protected": protected,
            "online_api_key_plain": plain,
            "ollama_url": self.ollama_url_var.get().strip(),
            "ollama_model": self.ollama_model_var.get().strip(),
            "temperature": round(float(self.temperature_var.get()), 2),
            "theme": self.theme_var.get(),
            "font_size": int(self.font_size_var.get()),
            "font_family": self.font_family_var.get().strip() or "Segoe UI",
            "auto_memory": bool(self.auto_memory_var.get()) if hasattr(self, "auto_memory_var") else bool(self.config.get("auto_memory", True)),
            "memory_semantic_enabled": bool(self.memory_semantic_var.get()) if hasattr(self, "memory_semantic_var") else bool(self.config.get("memory_semantic_enabled", True)),
            "memory_embedding_model": self.memory_embedding_model_var.get().strip()[:120] if hasattr(self, "memory_embedding_model_var") else str(self.config.get("memory_embedding_model", "nomic-embed-text")),
            "auto_backup_enabled": bool(self.auto_backup_var.get()) if hasattr(self, "auto_backup_var") else bool(self.config.get("auto_backup_enabled", True)),
            "backup_retention_count": max(3, min(30, int(self.backup_retention_var.get()))) if hasattr(self, "backup_retention_var") else int(self.config.get("backup_retention_count", 7)),
            "backup_dir": self.backup_dir_var.get().strip() if hasattr(self, "backup_dir_var") else str(self.config.get("backup_dir", "")),
            "backup_cloud_enabled": bool(self.backup_cloud_enabled_var.get()) if hasattr(self, "backup_cloud_enabled_var") else bool(self.config.get("backup_cloud_enabled", True)),
            "backup_cloud_retention_count": max(3, min(30, int(self.backup_cloud_retention_var.get()))) if hasattr(self, "backup_cloud_retention_var") else int(self.config.get("backup_cloud_retention_count", 7)),
            "backup_supabase_enabled": bool(self.backup_supabase_enabled_var.get()) if hasattr(self, "backup_supabase_enabled_var") else bool(self.config.get("backup_supabase_enabled", False)),
            "backup_supabase_retention_count": max(3, min(30, int(self.backup_supabase_retention_var.get()))) if hasattr(self, "backup_supabase_retention_var") else int(self.config.get("backup_supabase_retention_count", 7)),
            "voice_tts": bool(self.voice_tts_var.get()) if hasattr(self, "voice_tts_var") else bool(self.config.get("voice_tts", False)),
            "voice_engine": str(self.config.get("voice_engine", "system")),
            "tts_voice_id": str(self.config.get("tts_voice_id", "")),
            "plugins_enabled": bool(self.python_plugins_var.get()) if hasattr(self, "python_plugins_var") else bool(self.config.get("plugins_enabled", False)),
            "update_repo": self.update_repo_var.get().strip() if hasattr(self, "update_repo_var") else str(self.config.get("update_repo", "")),
            "auto_update_check": bool(self.auto_update_var.get()) if hasattr(self, "auto_update_var") else bool(self.config.get("auto_update_check", True)),
            "auto_cleanup_old_versions": bool(self.auto_cleanup_old_versions_var.get()) if hasattr(self, "auto_cleanup_old_versions_var") else bool(self.config.get("auto_cleanup_old_versions", True)),
            "install_dir": self.update_install_dir_var.get().strip() if hasattr(self, "update_install_dir_var") else str(self.config.get("install_dir", "")),
            "cloud_url": self.cloud_url_var.get().strip() if hasattr(self, "cloud_url_var") else str(self.config.get("cloud_url", "")),
            "cloud_publishable_key": self.cloud_publishable_key_var.get().strip() if hasattr(self, "cloud_publishable_key_var") else str(self.config.get("cloud_publishable_key", "")),
            "cloud_email": self.cloud_email_var.get().strip() if hasattr(self, "cloud_email_var") else str(self.config.get("cloud_email", "")),
            "cloud_auto_sync": bool(self.cloud_auto_sync_var.get()) if hasattr(self, "cloud_auto_sync_var") else bool(self.config.get("cloud_auto_sync", False)),
        })
        if self.config.get("ollama_profile") and not active_profile(self.config):
            self.config["ollama_profile"] = None
            self._refresh_profile()
        if self.config.get("offline_mode") and getattr(self, "generation", None):
            self.stop_reply()
        offline.configure(self.config.get("offline_mode", False))
        self.font_family = str(self.config.get("font_family", "Segoe UI"))
        self.plugin_manager.enabled_python = bool(self.config.get("plugins_enabled", False))
        self.config["cloud_modified_at"] = now_iso()
        atomic_json_save(CONFIG_PATH, self.config)
        self.chat_mode_var.set(self.config["mode"])
        self.chat_title_var.set(self.store.get_conversation(self.current_chat_id)["title"])
        self.chat_name_label.configure(text=self.chat_title_var.get())
        self._apply_theme()
        self._render_current_chat()
        self.chat_view.configure(font=(self.font_family, int(self.config["font_size"])))
        self.input_box.configure(font=(self.font_family, int(self.config["font_size"])))
        self.instructions_box.configure(font=(self.font_family, 11))
        if show_message:
            messagebox.showinfo("Настройки сохранены", f"Изменения применены.\n\nПапка данных:\n{DATA_DIR}")
        self._set_status("Настройки сохранены")
        self._schedule_cloud_sync()
        return True

    def save_settings(self) -> None:
        self._persist_config(show_message=True)

    def reset_settings(self) -> None:
        if not messagebox.askyesno("Сбросить настройки", "Вернуть имя, характер и параметры подключения к значениям по умолчанию? История чатов и память не удалятся."):
            return
        for key, value in DEFAULT_CONFIG.items():
            if key in {"memory", "memory_metadata"}:
                continue
            self.config[key] = value
        self.api_key = ""
        self._reload_settings_controls()
        self._persist_config(show_message=False)
        self._set_status("Настройки сброшены")
        messagebox.showinfo("Готово", "Настройки сброшены. История и память сохранены.")

    def _reload_settings_controls(self) -> None:
        offline.configure(bool(self.config.get("offline_mode")))
        self._refresh_route_controls()
        self.chat_mode_var.set(self.config["mode"])
        governor = self.resource_governor
        governor.configure(self.config["background_ram_limit_mb"],
                           self.config["background_min_available_ram_mb"],
                           self.config["background_cpu_limit_percent"])
        governor.auto_game_mode = bool(self.config.get("auto_game_mode"))
        self.game_var.set(governor.auto_game_mode)
        self.background_ram_var.set(str(governor.max_ram_mb))
        self.background_cpu_var.set(str(governor.cpu_pause_percent))
        self.reserve_var.set(str(governor.min_available_ram_mb))
        self.idle_var.set(str(self.config["model_idle_minutes"]))
        self.resource_profile_var.set(next(
            (k for k, v in PROFILES.items() if v == self.config.get("resource_profile")), "Пользовательский"))
        self.resource_status_var.set("")
        self.name_var.set(self.config["assistant_name"])
        self.role_var.set(self.config["role"])
        self.personality_var.set(self.config["personality"])
        self.style_var.set(self.config["style"])
        self.mode_var.set(self.config["mode"])
        self.online_url_var.set(self.config["online_url"])
        self.online_model_var.set(self.config["online_model"])
        self.api_key_var.set(self.api_key)
        self.ollama_url_var.set(self.config["ollama_url"])
        self.ollama_model_var.set(self.config["ollama_model"])
        if hasattr(self, "profile_status_var"):
            self._refresh_profile()
        self.temperature_var.set(self.config["temperature"])
        self.theme_var.set(self.config["theme"])
        self.font_size_var.set(str(self.config["font_size"]))
        self.font_family_var.set(str(self.config.get("font_family", "Segoe UI")))
        self.instructions_box.delete("1.0", "end")
        self.instructions_box.insert("1.0", self.config["instructions"])
        if hasattr(self, "auto_memory_var"):
            self.auto_memory_var.set(bool(self.config.get("auto_memory", True)))
        if hasattr(self, "memory_semantic_var"):
            self.memory_semantic_var.set(bool(self.config.get("memory_semantic_enabled", True)))
        if hasattr(self, "memory_embedding_model_var"):
            self.memory_embedding_model_var.set(str(self.config.get("memory_embedding_model", "nomic-embed-text")))
        if hasattr(self, "auto_backup_var"):
            self.auto_backup_var.set(bool(self.config.get("auto_backup_enabled", True)))
            self.backup_retention_var.set(str(self.config.get("backup_retention_count", 7)))
            if hasattr(self, "backup_dir_var"):
                self.backup_dir_var.set(str(self._backup_directory()))
            if hasattr(self, "backup_cloud_enabled_var"):
                self.backup_cloud_enabled_var.set(bool(self.config.get("backup_cloud_enabled", True)))
                self.backup_cloud_retention_var.set(str(self.config.get("backup_cloud_retention_count", 7)))
                if hasattr(self, "backup_supabase_enabled_var"):
                    self.backup_supabase_enabled_var.set(bool(self.config.get("backup_supabase_enabled", False)))
                    self.backup_supabase_retention_var.set(str(self.config.get("backup_supabase_retention_count", 7)))
        if hasattr(self, "voice_tts_var"):
            self.voice_tts_var.set(bool(self.config.get("voice_tts", False)))
        if hasattr(self, "tts_voice_combo"):
            self._refresh_tts_voice_controls()
        if hasattr(self, "python_plugins_var"):
            self.python_plugins_var.set(bool(self.config.get("plugins_enabled", False)))
            enabled = self.python_plugins_var.get()
            if self.plugin_manager.enabled_python != enabled:
                self.plugin_manager.enabled_python = enabled
                self.workspace.refresh_plugins()
        if hasattr(self, "update_repo_var"):
            self.update_repo_var.set(str(self.config.get("update_repo", "")))
        if hasattr(self, "auto_update_var"):
            self.auto_update_var.set(bool(self.config.get("auto_update_check", True)))
        if hasattr(self, "auto_cleanup_old_versions_var"):
            self.auto_cleanup_old_versions_var.set(bool(self.config.get("auto_cleanup_old_versions", True)))
        if hasattr(self, "web_enabled_var"):
            self.web_enabled_var.set(bool(self.config.get("web_search_enabled", True)))
            self.auto_search_current_var.set(bool(self.config.get("auto_search_current", False)))
            self.use_research_library_var.set(bool(self.config.get("use_research_library", True)))
            self.research_auto_var.set(bool(self.config.get("research_auto_enabled", False)))
            self.research_topics_box.delete("1.0", "end")
            self.research_topics_box.insert("1.0", str(self.config.get("research_topics", "")))
            self.research_interval_var.set(str(self.config.get("research_interval_hours", 12)))
            self.research_results_var.set(str(self.config.get("research_results_limit", 5)))
            self.research_fetch_var.set(str(self.config.get("research_fetch_pages", 3)))

    def _preview_resources(self, event=None):
        profile = PROFILES[self.resource_profile_var.get()]
        if profile != "custom":
            preview = ResourceGovernor()
            preview.apply_profile(profile)
            self.background_ram_var.set(str(preview.max_ram_mb))
            self.background_cpu_var.set(str(preview.cpu_pause_percent))
            self.reserve_var.set(str(preview.min_available_ram_mb))

    def _monitor_resources(self):
        governor = self.resource_governor
        snap = governor.last_snapshot
        free = f"{snap.available_ram_mb / 1024:.1f} ГБ свободно" if snap.available_ram_mb is not None else "ОЗУ —"
        cpu = f"CPU {snap.cpu_percent:.0f}%" if snap.cpu_percent is not None else "CPU —"
        detail = snap.reason or "Фоновые задачи разрешены"
        self.monitor_var.set(f"{governor.hardware}\n{cpu} · {free} · {governor.gpu}\n{detail}")
        self.root.after(2000, self._monitor_resources)

    def save_resource_settings(self) -> None:
        try:
            ram = ResourceGovernor._normalize_ram_budget(int(self.background_ram_var.get()))
            cpu = max(60, min(int(self.background_cpu_var.get()), 98))
            reserve = ResourceGovernor._normalize_ram_budget(int(self.reserve_var.get()))
            idle = max(0, min(int(self.idle_var.get()), 120))
        except (ValueError, AttributeError):
            messagebox.showerror("Ресурсы", "Введи целые числа для памяти, CPU и времени выгрузки.")
            return
        profile = PROFILES[self.resource_profile_var.get()]
        self.config.update(background_ram_limit_mb=ram, background_min_available_ram_mb=reserve,
            background_cpu_limit_percent=cpu, resource_profile=profile, model_idle_minutes=idle,
            auto_game_mode=self.game_var.get())
        self.resource_governor.configure(ram, reserve, cpu)
        self.resource_governor.auto_game_mode = self.game_var.get()
        for var, value in ((self.background_ram_var, ram), (self.reserve_var, reserve),
                           (self.background_cpu_var, cpu), (self.idle_var, idle)):
            var.set(str(value))
        atomic_json_save(CONFIG_PATH, self.config)
        self.resource_status_var.set(
            f"Бюджет {ram} МБ · резерв {reserve} МБ · порог CPU {cpu}% · выгрузка через {idle} мин."
        )
        self._schedule_cloud_sync()

# -*- coding: utf-8 -*-
"""Online and local model connection checks and controls."""
from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path
from tkinter import filedialog

from app_configuration import APP_VERSION, CONFIG_PATH
from app_helpers import atomic_json_save, normalize_url
from offline import local_url
from ollama_profile import LARGE, PROFILE_BUTTON, active_profile, prepare
from ollama_storage import RESTART, inspect_folder, source_folder, switch_folder
from ui_dialogs import messagebox


class ModelSettingsMixin:
    def storage_action(self, copy=None):
        """Inspect, switch, or copy and switch. Only Tk asks for user consent."""
        if getattr(self, "_storage_cancel", None):
            self._storage_cancel.set()
            self.storage_check.configure(state="disabled")
            self.storage_status_var.set("Отменяю копирование…")
            return
        if getattr(self, "_profile_cancel", None):
            self.storage_status_var.set("Сначала заверши или отмени загрузку моделей.")
            return
        base = normalize_url(self.ollama_url_var.get())
        if not local_url(base):
            self.storage_status_var.set("Смена папки доступна только для локальной Ollama.")
            return
        if copy is not None:
            try:
                source = source_folder(base)
            except OSError as exc:
                self.storage_status_var.set(f"Не удалось прочитать настройки Windows. {exc}")
                return
            chosen = filedialog.askdirectory(title="Выбери папку для моделей Ollama", parent=self.root)
            if not chosen:
                return
            target = Path(chosen)
            details = ("ИШ скопирует готовые модели в пустую папку. Сначала заверши загрузки в Ollama."
                       if copy else "Прежние модели останутся в исходной папке и не появятся в новой автоматически.")
            if not messagebox.askokcancel(
                "Изменить папку Ollama",
                f"Текущая папка\n{source}\n\nНовая папка\n{target}\n\n{details}\n\n"
                "ИШ изменит OLLAMA_MODELS для всех программ текущего пользователя Windows. "
                "Потребуется перезапустить Ollama. Исходные файлы сохранятся.", parent=self.root
            ):
                return

        self._storage_cancel = stop = threading.Event()
        self.storage_status_var.set("Проверяю папку и свободное место…")
        self.storage_check.configure(text="Отменить копирование" if copy else "Проверяю…",
                                     state="normal" if copy else "disabled")
        for button in (self.storage_choose, self.storage_copy, self.profile_setup):
            button.configure(state="disabled")

        def worker():
            try:
                if copy is None:
                    message = inspect_folder(base)
                else:
                    switch_folder(source, target, copy, stop,
                                  lambda text: self.events.put(("ollama_storage_progress", text)), base=base)
                    message = f"Выбрано · {target}\n" + RESTART
                    if copy:
                        message += f"\nКопия готова. Оригиналы остались в {source}."
            except InterruptedError:
                message = "Копирование отменено. Прежняя папка сохранена."
            except Exception as exc:
                message = f"Не удалось настроить папку моделей. {str(exc)[:400]}"
            self.events.put(("ollama_storage_done", message))

        # Allow cancellation to finish cleaning the temporary copy on normal app exit.
        threading.Thread(target=worker, daemon=False, name="ISH-Ollama-Storage").start()

    def _finish_storage(self, message):
        self._storage_cancel = None
        self.storage_status_var.set(message)
        self.storage_check.configure(text="Проверить папку", state="normal")
        for button in (self.storage_choose, self.storage_copy, self.profile_setup):
            button.configure(state="normal")

    def _refresh_profile(self):
        profile = active_profile(self.config)
        self.profile_restore.configure(state="normal" if profile else "disabled")
        if not profile:
            self.profile_large_var.set(False)
            self.profile_status_var.set("Профиль выключен. Используется выбранная вручную модель.")
            self.profile_usage_var.set("")
            return
        self.profile_large_var.set(profile["deep"] == LARGE)
        self.profile_status_var.set(
            f"{profile.get('hardware', '')}\nЧат · {profile['chat']}    Сложные вопросы · {profile['deep']}    "
            f"Код и тесты · {profile['code']}"
        )

    def setup_profile(self):
        """One explicit action. Do not change settings until all downloads are verified."""
        if getattr(self, "_storage_cancel", None):
            return
        if getattr(self, "_profile_cancel", None):
            self._profile_cancel.set()
            self.profile_setup.configure(state="disabled")
            self.profile_status_var.set("Останавливаю настройку…")
            return
        base = normalize_url(self.ollama_url_var.get())
        offline_mode = bool(self.config.get("offline_mode") or self.offline_var.get())
        large = self.profile_large_var.get()
        self._profile_cancel = stop = threading.Event()
        self._profile_inputs = (base, self.ollama_model_var.get().strip(), large)
        self.profile_status_var.set("Проверяю оборудование и модели Ollama…")
        self.profile_setup.configure(text="Отменить настройку")
        self.profile_restore.configure(state="disabled")

        def worker():
            try:
                profile = prepare(base, large, offline_mode, stop.is_set,
                                  lambda text: self.events.put(("ollama_profile_status", text)))
                result = profile, ""
            except OSError:
                result = None, "Проверь, что Ollama запущена на этом ПК и доступна по указанному адресу."
            except Exception as exc:
                result = None, str(exc)[:300] or "Проверь, что Ollama запущена на этом ПК."
            self.events.put(("ollama_profile_done", result))

        threading.Thread(target=worker, daemon=True, name="ISH-Ollama-Setup").start()

    def _finish_profile_setup(self, profile, error):
        cancelled = self._profile_cancel.is_set()
        self._profile_cancel = None
        self.profile_setup.configure(state="normal", text=PROFILE_BUTTON)
        current = active_profile(self.config)
        self.profile_restore.configure(state="normal" if current else "disabled")
        if cancelled:
            self.profile_status_var.set("Настройка отменена. Сохранённые параметры не изменены.")
            return
        if error:
            self.profile_status_var.set("Не удалось настроить модели. " + error)
            return
        if self._profile_inputs != (normalize_url(self.ollama_url_var.get()), self.ollama_model_var.get().strip(),
                                    self.profile_large_var.get()):
            self.profile_status_var.set("Настройки изменились во время загрузки. Запусти подбор ещё раз.")
            return
        previous = current.get("previous") if current else None
        profile["previous"] = previous or {key: self.config[key] for key in ("ollama_url", "ollama_model")}
        self._apply_profile(profile, profile["url"], profile["chat"])

    def restore_profile(self):
        profile = active_profile(self.config)
        if profile and not getattr(self, "_profile_cancel", None):
            previous = profile.get("previous")
            if isinstance(previous, dict) and all(isinstance(previous.get(k), str) for k in ("ollama_url", "ollama_model")):
                self._apply_profile(None, previous["ollama_url"], previous["ollama_model"])
            else:
                self._apply_profile(None, profile["url"], profile["chat"])

    def _apply_profile(self, profile, base, name):
        revised = dict(self.config, ollama_url=base, ollama_model=name, ollama_profile=profile)
        try:
            atomic_json_save(CONFIG_PATH, revised)
        except OSError:
            self.profile_status_var.set("Не удалось сохранить профиль. Действуют прежние настройки.")
            return
        self.config.update(revised)
        self.ollama_url_var.set(base)
        self.ollama_model_var.set(name)
        self.profile_usage_var.set("")
        self._refresh_profile()

    def test_online(self) -> None:
        if not self.api_key_var.get().strip():
            messagebox.showwarning("Нет API-ключа", "Сначала укажите API-ключ в настройках.")
            return
        settings = {"online_url": self.online_url_var.get().strip(), "online_model": self.online_model_var.get().strip(), "api_key": self.api_key_var.get().strip(), "temperature": 0.2}
        self._set_status("Проверяю онлайн API…")
        def worker() -> None:
            try:
                answer = self._call_online(settings, [{"role": "user", "content": "Ответь одним словом: подключение работает."}])
                self.events.put(("test_result", ("Онлайн-подключение", True, "API ответил успешно.\n\n" + answer[:300])))
            except Exception as exc:
                self.events.put(("test_result", ("Онлайн-подключение", False, str(exc))))
        threading.Thread(target=worker, daemon=True).start()

    def test_ollama(self) -> None:
        base = normalize_url(self.ollama_url_var.get())
        wanted = self.ollama_model_var.get().strip()
        self._set_status("Проверяю Ollama…")
        def worker() -> None:
            try:
                request = urllib.request.Request(base + "/api/tags", headers={"User-Agent": f"ISH/{APP_VERSION}"})
                with urllib.request.urlopen(request, timeout=8) as response:
                    data = json.loads(response.read().decode("utf-8", errors="replace"))
                models = [str(model.get("name", "")) for model in data.get("models", []) if isinstance(model, dict)]
                found = any(name == wanted or name.startswith(wanted + ":") or wanted.startswith(name + ":") for name in models)
                if found:
                    result = ("Ollama", True, f"Ollama работает. Модель «{wanted}» найдена.")
                else:
                    text = "Ollama запущена, но указанная модель не найдена.\n\nУстановленные модели:\n" + ("\n".join(models) if models else "Пока нет моделей.") + f"\n\nЗагрузить: ollama pull {wanted}"
                    result = ("Ollama", False, text)
            except Exception as exc:
                result = ("Ollama", False, f"Не удалось подключиться к Ollama: {exc}\n\nУстановите и запустите Ollama.")
            self.events.put(("test_result", result))
        threading.Thread(target=worker, daemon=True).start()

    def copy_ollama_command(self) -> None:
        model = self.ollama_model_var.get().strip()
        if not model:
            return
        command = f"ollama pull {model}"
        self.root.clipboard_clear()
        self.root.clipboard_append(command)
        self._set_status("Команда загрузки модели скопирована")

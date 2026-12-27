"""Sectioned Qt settings. Only changes made in this page are persisted."""
from __future__ import annotations

import re
from pathlib import Path
from threading import Event
from urllib.parse import urlsplit

from PySide6.QtCore import QSignalBlocker, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QGuiApplication
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox, QFileDialog, QFormLayout, QFrame, QHBoxLayout,
    QLabel, QLineEdit, QMessageBox, QPlainTextEdit, QPushButton, QScrollArea, QSpinBox,
    QTabWidget, QVBoxLayout, QWidget,
)

import offline
import ollama_profile
import ollama_storage
from ai_router import STRATEGIES
from app_configuration import DEFAULT_CONFIG, default_backup_directory
from app_helpers import normalize_url, post_json
from qt_backup import CLOUD_PREFERENCES, PROVIDERS
from qt_updates import container_layout, install_root
from resource_governor import PROFILES, ResourceGovernor
from secure_storage import protect_api_key, unprotect_api_key


def _note(text=""):
    label = QLabel(text)
    label.setProperty("role", "muted")
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return label


def _button(text, callback):
    button = QPushButton(text)
    button.clicked.connect(lambda: callback())
    return button


def _row(*buttons):
    row = QHBoxLayout()
    row.setSpacing(8)
    for button in buttons:
        row.addWidget(button)
    row.addStretch()
    return row


class SettingsPage(QWidget):
    progress = Signal(str)

    def __init__(self, window):
        super().__init__(window)
        self.app = window
        self.fields = {}
        self.readers = {}
        self.pages = {}
        self.stop = None
        layout = QVBoxLayout(self)
        top = QHBoxLayout()
        heading = QLabel("Настройки")
        heading.setProperty("role", "title")
        top.addWidget(heading)
        top.addStretch()
        save = _button("Сохранить настройки", self.save)
        save.setProperty("role", "primary")
        top.addWidget(save)
        layout.addLayout(top)
        self.tabs = QTabWidget()
        self.tabs.setUsesScrollButtons(True)
        layout.addWidget(self.tabs)
        self._general()
        self._ollama()
        self._online()
        self._resources()
        self._cloud()
        self._updates()
        self.original = self._values()

    def open_tab(self, key="general"):
        self.tabs.setCurrentWidget(self.pages.get(key, self.pages["general"]))

    def _tab(self, key, title):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        content = QWidget()
        scroll.setWidget(content)
        self.pages[key] = scroll
        self.tabs.addTab(scroll, title)
        self.stack = QVBoxLayout(content)
        self.stack.setAlignment(Qt.AlignTop)

    def _group(self, title):
        frame = QFrame()
        frame.setProperty("role", "panel")
        self.stack.addWidget(frame)
        self.form = QFormLayout(frame)
        self.form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        self.form.setContentsMargins(15, 14, 15, 14)
        self.form.setHorizontalSpacing(14)
        self.form.setVerticalSpacing(10)
        label = QLabel(title)
        font = label.font()
        font.setBold(True)
        label.setFont(font)
        self.form.addRow(label)

    def _field(self, key, label, *, choices=None, limits=None, multiline=False, editable=False):
        value = self.app.config.get(key, DEFAULT_CONFIG[key])
        if choices is not None:
            field = QComboBox()
            field.setEditable(editable)
            for name, code in choices.items():
                field.addItem(name, code)
            if editable:
                field.setCurrentText(str(value))
                read = lambda: field.currentText().strip()
            else:
                field.setCurrentIndex(max(0, field.findData(value)))
                read = field.currentData
        elif isinstance(value, bool):
            field = QCheckBox(label)
            field.setChecked(value)
            read = field.isChecked
        elif limits:
            field = QDoubleSpinBox() if isinstance(DEFAULT_CONFIG[key], float) else QSpinBox()
            if isinstance(field, QDoubleSpinBox):
                field.setSingleStep(.1)
            field.setRange(*limits)
            field.setValue(value)
            read = field.value
        elif multiline:
            field = QPlainTextEdit(str(value))
            field.setFixedHeight(90)
            read = lambda: field.toPlainText().strip()
        else:
            field = QLineEdit(str(value))
            read = lambda: field.text().strip()
        field.setObjectName(key)
        self.fields[key] = field
        self.readers[key] = read
        if isinstance(field, QCheckBox):
            self.form.addRow(field)
        else:
            self.form.addRow(label, field)
        return field

    def _values(self):
        return {key: read() for key, read in self.readers.items()}

    def refresh(self):
        # Never replace the user's pending changes when another screen saves a setting.
        for key in (*CLOUD_PREFERENCES, "mode"):
            if key not in self.fields or self.original[key] != self.readers[key]():
                continue
            field = self.fields[key]
            value = self.app.config[key]
            if value == self.original[key]:
                continue
            with QSignalBlocker(field):
                if isinstance(field, QComboBox):
                    field.setCurrentIndex(max(0, field.findData(value)))
                elif isinstance(field, QPlainTextEdit):
                    field.setPlainText(value)
                elif isinstance(field, QLineEdit):
                    field.setText(value)
                else:
                    field.setValue(value)
            self.original[key] = self.readers[key]()

    def _general(self):
        self._tab("general", "Общие")
        self._group("Интерфейс")
        self._field("theme", "Тема", choices={t: t for t in ("Тёмная", "Светлая")})
        self._field("font_family", "Шрифт")
        self._field("font_size", "Размер шрифта", limits=(10, 16))
        self._group("Помощник")
        self._field("assistant_name", "Имя")
        self._field("role", "Роль")
        self._field("personality", "Характер", multiline=True)
        self._field("style", "Стиль", multiline=True)
        self._field("instructions", "Инструкции", multiline=True)
        self._field("temperature", "Температура", limits=(0., 2.))

    def _online(self):
        self._tab("online", "ИИ и приватность")
        self._group("Выбор модели")
        self._field("mode", "Режим", choices={m: m for m in ("Авто", "Только локально", "Только онлайн")})
        strategy = self._field("smart_routing_preference", "Стратегия", choices=STRATEGIES)
        if not self.app.config.get("smart_routing_enabled", True):
            strategy.setCurrentIndex(strategy.findData("legacy"))
        self._field("stream_replies", "Показывать ответ по мере генерации")
        self._field("offline_mode", "Автономный режим · запретить внешние подключения")
        self._field("confirm_online", "Спрашивать перед отправкой запроса в облако")
        self._field("allow_sensitive_cloud_fallback", "Разрешить облако для чувствительных запросов")
        self._group("Облачная модель")
        self._field("online_url", "Адрес API")
        self._field("online_model", "Модель")
        self.secret = QLineEdit()
        self.secret.setEchoMode(QLineEdit.Password)
        self.form.addRow("Новый ключ API", self.secret)
        self.remove_key = QCheckBox("Удалить сохранённый ключ при сохранении")
        self.remove_key.toggled.connect(self.secret.setDisabled)
        self.form.addRow(self.remove_key)
        self._key_hint()
        self.form.addRow(_button("Проверить подключение", self._test_online))
        self.api_status = _note()
        self.form.addRow(self.api_status)

    def _key_hint(self):
        self.has_key = bool(self.app.config.get("online_api_key_protected") or self.app.config.get("online_api_key_plain"))
        self.secret.setPlaceholderText("Оставь пустым, чтобы сохранить текущий ключ" if self.has_key else "Ключ не задан")
        self.remove_key.setVisible(self.has_key)

    def _resources(self):
        self._tab("resources", "Ресурсы")
        self._group("Фоновые задачи")
        profile = self._field("resource_profile", "Профиль", choices=PROFILES)
        self._field("background_ram_limit_mb", "Бюджет ОЗУ, МБ", limits=(1024, 131072))
        self._field("background_min_available_ram_mb", "Резерв ОЗУ, МБ", limits=(1024, 131072))
        self._field("background_cpu_limit_percent", "Порог ЦП, %", limits=(60, 98))
        self._field("model_idle_minutes", "Выгрузка модели, мин", limits=(0, 120))
        limit = self._field("development_context_limit", "Контекст саморазвития",
                            choices={f"До {n} токенов": n for n in (4096, 8192, 12288, 16384)})
        limit.setToolTip("Общий предел для задания и ответа Ollama. Большие запросы требуют больше памяти. "
                         "При нехватке ОЗУ ИШ сократит справочные данные.")
        self._field("auto_game_mode", "Снижать фоновую нагрузку во время игры")
        profile.currentIndexChanged.connect(self._preview)
        for key in ("background_ram_limit_mb", "background_min_available_ram_mb", "background_cpu_limit_percent"):
            self.fields[key].valueChanged.connect(lambda: profile.setCurrentIndex(profile.findData("custom")))
        self.form.addRow(_button("Диагностика производительности", lambda: self.app.show_page("diagnostics")))

    def _preview(self):
        profile = self.readers["resource_profile"]()
        if profile != "custom":
            preview = ResourceGovernor()
            preview.apply_profile(profile)
            for key, value in (("background_ram_limit_mb", preview.max_ram_mb),
                               ("background_min_available_ram_mb", preview.min_available_ram_mb),
                               ("background_cpu_limit_percent", preview.cpu_pause_percent)):
                with QSignalBlocker(self.fields[key]):
                    self.fields[key].setValue(value)

    def _cloud(self):
        self._tab("cloud", "Облако и бэкап")
        self._group("Резервные копии")
        self._field("auto_backup_enabled", "Создавать локальную копию раз в сутки")
        folder = self._field("backup_dir", "Папка архивов")
        folder.setPlaceholderText(str(default_backup_directory()))
        self.form.addRow(_row(_button("Выбрать папку", lambda: self._choose("backup_dir")),
                               _button("Открыть папку", self._open_backups)))
        self._field("backup_retention_count", "Хранить копий", limits=(3, 30))
        self._field("backup_cloud_enabled", "Отправлять зашифрованные копии в Google Drive")
        self._field("backup_cloud_retention_count", "Копий в Google Drive", limits=(3, 30))
        self._field("backup_supabase_enabled", "Отправлять зашифрованные копии в Supabase")
        self._field("backup_supabase_retention_count", "Копий в Supabase", limits=(3, 30))
        self.form.addRow(_row(_button("Создать копию", lambda: self.save() and self.app.backups.create()),
                               _button("Отправить очередь", lambda: self.save() and self.app.backups.retry())))
        self.backup_status = _note()
        self.app.backups.status.connect(self.backup_status.setText)
        self.form.addRow(self.backup_status)
        self._group("Восстановление")
        self.form.addRow(_note("ISH проверит архив и сохранит страховочную копию перед заменой данных."))
        self.form.addRow(_row(
            _button("Из файла", lambda: self.save() and self.app.backups.restore()),
            *(_button(f"Из {p}", lambda name=p: self.save() and self.app.backups.restore(name)) for p in PROVIDERS),
        ))
        self._group("Синхронизация")
        self.form.addRow(_note(
            "Диалоги, память, база знаний и общие настройки шифруются до отправки. "
            "Google Drive используется как основное облако, Supabase может хранить вторую копию."
        ))
        self._field("cloud_auto_sync", "Синхронизировать автоматически")
        self._field("cloud_sync_interval_minutes", "Интервал, мин", limits=(1, 1440))
        self.form.addRow(_button("Синхронизировать сейчас", lambda: self.save() and self.app.backups.sync()))
        self.account_status = _note()
        self.form.addRow(self.account_status)
        self.app.backups.status.connect(self.account_status.setText)
        self.app.backups.merged.connect(self.refresh)
        self._group("Google Drive")
        self._field("google_drive_client_id", "OAuth Client ID")
        self._field("google_drive_storage_limit_gb", "Лимит папки ISH, ГБ", limits=(1, 10))
        self._account("Google Drive")
        self._group("Supabase")
        self._field("cloud_url", "Адрес проекта")
        self._field("cloud_publishable_key", "Публичный ключ")
        self._field("cloud_email", "Электронная почта")
        self._account("Supabase")

    def _account(self, provider):
        state = _note()
        self.form.addRow(state)

        def refresh():
            saved = PROVIDERS[provider].is_file()
            state.setText("Сессия сохранена на этом компьютере." if saved else "Нет сохранённой сессии.")

        self.app.backups.status.connect(refresh)
        refresh()
        buttons = [_button("Подключить", lambda: self._connect(provider))]
        if provider == "Supabase":
            buttons.append(_button("Регистрация", lambda: self._connect(provider, signup=True)))
        buttons.append(_button("Отключить", lambda: self._disconnect(provider)))
        self.form.addRow(_row(*buttons))

    def _disconnect(self, provider):
        if QMessageBox.question(
            self, provider, "Удалить сессию на этом компьютере? Файлы в облаке сохранятся.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) == QMessageBox.Yes:
            self.app.backups.disconnect(provider)

    def _connect(self, provider, signup=False):
        if not self.save():
            return
        if self.app.config.get("offline_mode"):
            self.app.notify("Облако недоступно в автономном режиме.")
            return
        google = provider == "Google Drive"
        values = self._values()
        data = ({"client_id": values["google_drive_client_id"]} if google else
                {"project_url": values["cloud_url"], "publishable_key": values["cloud_publishable_key"],
                 "email": values["cloud_email"]})
        if not all(data.values()):
            self.app.notify(f"Заполни все поля {provider} перед подключением.")
            return

        dialog = QDialog(self)
        dialog.setWindowTitle(provider)
        dialog.setMinimumWidth(420)
        form = QFormLayout(dialog)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        form.addRow(_note("Для входа откроется браузер Google." if google else
                          f"Почта · {data['email']}\nСервер · {data['project_url']}"))
        secret = QLineEdit(echoMode=QLineEdit.Password)
        phrase = QLineEdit(echoMode=QLineEdit.Password)
        form.addRow("OAuth Client Secret" if google else "Пароль аккаунта", secret)
        form.addRow("Пароль шифрования", phrase)
        form.addRow(_note(
            "Для шифрования используй отдельный пароль от 10 символов. Сохрани его в надёжном месте. "
            "Без него открыть облачные данные будет невозможно."
        ))
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Ok).setText("Регистрация" if signup else "Подключить")
        buttons.button(QDialogButtonBox.Cancel).setText("Отмена")
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        form.addRow(buttons)
        if dialog.exec() == QDialog.Accepted:
            if not secret.text() or len(phrase.text()) < 10:
                self.app.notify("Нужны оба значения и пароль шифрования от 10 символов.")
            else:
                data["e2e_passphrase"] = phrase.text()
                if google:
                    data["client_secret"] = secret.text().strip()
                else:
                    data.update(signup=signup, account_password=secret.text())
                self.app.backups.authorize(provider, data)
        secret.clear()
        phrase.clear()
        dialog.deleteLater()

    def _choose(self, key):
        selected = QFileDialog.getExistingDirectory(self, "Выбери папку", self.readers[key]())
        if selected:
            self.fields[key].setText(selected)

    def _open_backups(self):
        folder = Path(self.readers["backup_dir"]() or default_backup_directory()).expanduser()
        try:
            folder.mkdir(parents=True, exist_ok=True)
            if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder.resolve()))):
                self.app.notify("Не удалось открыть папку архивов.")
        except OSError as error:
            self.app.notify(str(error))

    def _updates(self):
        self._tab("updates", "Обновления")
        self._group("GitHub Releases")
        self._field("update_repo", "Репозиторий")
        self._field("auto_update_check", "Проверять обновления при запуске")
        self._field("auto_cleanup_old_versions", "Удалять предыдущие установки после успешного обновления")
        self._field("install_root_dir", "Папка установки").setPlaceholderText(str(install_root(self.app.config)))
        self.form.addRow(_button("Выбрать папку", lambda: self._choose("install_root_dir")))
        self.form.addRow(_note("Программа будет установлена в App. Предложения хранятся рядом, в Updates."))
        self.update_status = _note(self.app.updates.message)
        self.app.updates.status.connect(self.update_status.setText)
        self.form.addRow(self.update_status)
        self.form.addRow(_row(
            _button("Проверить обновления", lambda: self.save() and self.app.updates.check()),
            _button("Журнал обновлений", lambda: self.app.updates.open_path(log=True)),
        ))
        self._group("Установка")
        self.form.addRow(_row(
            _button("Перенести программу в App", lambda: self.save() and self.app.updates.move()),
            _button("Открыть Updates", lambda: self.save() and self.app.updates.open_path()),
        ))
        self.form.addRow(_button("Поиск предыдущих установок", self.app.updates.search_old))

    def _ollama(self):
        self._tab("ollama", "Ollama")
        self._group("Локальная модель")
        self._field("ollama_url", "Адрес Ollama")
        self.models = self._field("ollama_model", "Модель", choices={}, editable=True)
        self._field("vision_model", "Модель для изображений")
        self.form.addRow(_row(_button("Проверить Ollama", self._test_ollama),
                               _button("Копировать команду загрузки", self._copy_command)))
        self.model_status = _note("Проверь Ollama, чтобы выбрать модель из списка установленных.")
        self.form.addRow(self.model_status)
        self._group("Хранилище моделей")
        self.form.addRow(_row(_button("Папка моделей Ollama", lambda: self._storage(False)),
                               _button("Перенести модели", lambda: self._storage(True)),
                               _button("Проверить папку", self._storage)))
        self.job_status = _note()
        self.form.addRow(self.job_status)
        self.progress.connect(self.job_status.setText)
        self.cancel_button = _button("Отменить операцию", self.cancel_pending)
        self.cancel_button.hide()
        self.form.addRow(self.cancel_button)
        self._group("Автоподбор для этого компьютера")
        self.large = QCheckBox("Использовать Qwen3 14B для сложных запросов")
        self.form.addRow(self.large)
        self.profile_status = _note()
        self.form.addRow(self.profile_status)
        self.form.addRow(_button(ollama_profile.PROFILE_BUTTON, self._prepare))
        self.restore = _button("Вернуть прежнюю модель", self._restore)
        self.form.addRow(self.restore)
        self._show_profile()

    def _test_ollama(self):
        import json
        from urllib.request import urlopen

        base = normalize_url(self.readers["ollama_url"]())
        if self.readers["offline_mode"]() and not offline.local_url(base):
            self.model_status.setText("В автономном режиме доступна только локальная Ollama.")
            return

        def load():
            if urlsplit(base).scheme not in {"http", "https"}:
                raise ValueError("Укажи адрес Ollama с http или https.")
            with urlopen(base + "/api/tags", timeout=8) as response:
                data = json.loads(response.read(4 << 20))
            return sorted(item["name"] for item in data["models"] if item.get("name"))

        def complete(names):
            if normalize_url(self.readers["ollama_url"]()) != base:
                return
            wanted = self.models.currentText().strip()
            self.models.clear()
            self.models.addItems(names)
            self.models.setCurrentText(wanted)
            found = wanted in names or f"{wanted}:latest" in names
            state = "Выбранная модель найдена." if found else "Выбери модель в списке или загрузи её."
            self.model_status.setText(f"Ollama работает. Установлено моделей · {len(names)}. {state}")

        self.model_status.setText("Проверяю Ollama…")
        self.app.tasks.submit("Проверка Ollama", load, complete, lambda e: self.model_status.setText(str(e)))

    def _copy_command(self):
        model = self.models.currentText().strip()
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,199}", model):
            self.model_status.setText("Проверь название модели.")
            return
        QGuiApplication.clipboard().setText("ollama pull " + model)
        self.model_status.setText("Команда загрузки скопирована.")

    def cancel_pending(self):
        if self.stop is not None:
            self.stop.set()
            self.job_status.setText("Отменяю операцию…")

    def _job(self, name, work, success):
        if self.stop is not None:
            self.app.notify("Дождись завершения текущей операции Ollama.")
            return
        self.stop = stop = Event()
        self.job_status.setText(name + "…")
        self.cancel_button.show()

        def complete(result, error=None):
            self.stop = None
            self.cancel_button.hide()
            if isinstance(error, InterruptedError) or (not error and stop.is_set() and not isinstance(result, str)):
                self.job_status.setText("Операция отменена.")
            elif error:
                self.job_status.setText(str(error)[:400])
            else:
                success(result)

        self.app.tasks.submit(name, lambda: work(stop), complete, lambda e: complete(None, e))

    def _storage(self, copy=None):
        base = normalize_url(self.readers["ollama_url"]())
        if not offline.local_url(base):
            self.job_status.setText("Хранилище доступно только для локальной Ollama.")
            return
        if copy is None:
            self._job("Проверяю папку", lambda stop: ollama_storage.inspect_folder(base), self.job_status.setText)
            return

        def choose(source):
            self.job_status.clear()
            chosen = QFileDialog.getExistingDirectory(self, "Выбери папку моделей Ollama")
            if not chosen:
                return
            target = Path(chosen)
            details = ("Заверши загрузки. ISH скопирует модели в пустую папку и проверит копии."
                       if copy else "ISH переключит папку без копирования моделей.")
            if QMessageBox.question(
                self, "Папка моделей Ollama",
                f"Текущая папка\n{source}\n\nНовая папка\n{target}\n\n{details} Исходные файлы сохранятся. "
                "Изменить OLLAMA_MODELS для всех программ текущего пользователя Windows и затем перезапустить Ollama вручную?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) != QMessageBox.Yes:
                return

            def switch(stop):
                ollama_storage.switch_folder(source, target, copy, stop, self.progress.emit, base=base)
                return f"Выбрано · {target}\n" + ollama_storage.RESTART

            self._job("Настраиваю хранилище", switch, self.job_status.setText)

        self._job("Проверяю хранилище", lambda stop: ollama_storage.source_folder(base), choose)

    def _show_profile(self):
        profile = ollama_profile.active_profile(self.app.config)
        self.restore.setEnabled(bool(profile))
        self.large.setChecked(bool(profile and profile["deep"] == ollama_profile.LARGE))
        self.profile_status.setText(
            f"Чат · {profile['chat']}    Код · {profile['code']}    Сложные задачи · {profile['deep']}"
            if profile else "ISH подберёт модели под процессор, ОЗУ и видеокарту. Недостающие модели будут загружены."
        )

    def _profile_input(self):
        return (normalize_url(self.readers["ollama_url"]()), self.models.currentText().strip(),
                self.large.isChecked(), self.readers["offline_mode"]())

    def _prepare(self):
        inputs = self._profile_input()
        base, _, large, isolated = inputs
        if not offline.local_url(base):
            self.job_status.setText("Автоподбор доступен для локальной Ollama.")
            return

        def prepared(profile):
            if inputs != self._profile_input():
                self.job_status.setText("Настройки изменились. Запусти подбор ещё раз.")
                return
            current = ollama_profile.active_profile(self.app.config) or {}
            profile["previous"] = current.get("previous") or {
                key: self.app.config[key] for key in ("ollama_url", "ollama_model")
            }
            self._apply_profile(profile, profile["url"], profile["chat"])

        self._job("Подбираю модели", lambda stop: ollama_profile.prepare(
            base, large, isolated, stop.is_set, self.progress.emit,
        ), prepared)

    def _restore(self):
        profile = ollama_profile.active_profile(self.app.config)
        if profile and self.stop is None:
            previous = profile.get("previous") or {}
            self._apply_profile(None, previous.get("ollama_url", profile["url"]),
                                previous.get("ollama_model", profile["chat"]))

    def _apply_profile(self, profile, url, model):
        try:
            self.app.save_config({"ollama_profile": profile, "ollama_url": url, "ollama_model": model})
        except OSError as error:
            self.job_status.setText(f"Не удалось сохранить профиль. {error}")
            return
        self.fields["ollama_url"].setText(url)
        self.models.setCurrentText(model)
        self.original.update(ollama_url=url, ollama_model=model)
        self._show_profile()
        self.job_status.setText("Профиль обновлён.")

    def _test_online(self):
        if self.app.config.get("offline_mode") or self.readers["offline_mode"]():
            self.api_status.setText("Облако недоступно в автономном режиме.")
            return
        url = normalize_url(self.readers["online_url"]())
        model = self.readers["online_model"]()
        key = self.secret.text().strip()
        if not key and url == normalize_url(self.app.config.get("online_url", "")):
            key = unprotect_api_key(self.app.config)
        if self.remove_key.isChecked() or not key or not model or not self._valid_api(url):
            self.api_status.setText("Укажи HTTPS-адрес, модель и ключ для этого сервера.")
            return
        if QMessageBox.question(
            self, "Проверка облака", f"Отправить тестовый запрос с ключом API на {url}?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return

        def request():
            payload = {"model": model, "messages": [{"role": "user", "content": "Ответь OK"}]}
            result = post_json(url, payload, headers={"Authorization": f"Bearer {key}"}, timeout=30)
            if not result.get("choices"):
                raise ValueError("Некорректный ответ API.")

        self.api_status.setText("Проверяю API…")
        self.app.tasks.submit("Проверка облака", request, lambda _: self.api_status.setText("API работает."),
                              lambda _: self.api_status.setText("Проверь адрес, модель, ключ и подключение к сети."))

    @staticmethod
    def _valid_api(url):
        try:
            parts = urlsplit(url)
            return bool(parts.hostname and not parts.username and not parts.password and (
                parts.scheme == "https" or offline.local_url(url)
            ))
        except ValueError:
            return False

    def save(self):
        values = self._values()
        changes = {key: value for key, value in values.items() if self.original[key] != value}
        key = self.secret.text().strip()
        remove = self.remove_key.isChecked()
        if "online_url" in changes and self.has_key and not (key or remove):
            self.app.notify("Для нового адреса API введи ключ заново или отметь удаление прежнего.")
            return False
        if key and not remove and not self._valid_api(values["online_url"]):
            self.app.notify("Для ключа API нужен адрес HTTPS или локальный сервер.")
            return False
        if key or remove:
            try:
                protected, plain = protect_api_key("" if remove else key)
            except Exception:
                self.app.notify("Windows не удалось защитить ключ. Настройки не изменены.")
                return False
            if plain:
                self.app.notify("Защита ключа Windows недоступна. Настройки не изменены.")
                return False
            changes.update(online_api_key_protected=protected, online_api_key_plain="")
        if "cloud_auto_sync" in changes:
            changes["cloud_auto_sync_user_configured"] = True
        if "smart_routing_preference" in changes:
            changes["smart_routing_enabled"] = values["smart_routing_preference"] != "legacy"
        if "ollama_model" in changes or "ollama_url" in changes:
            changes["ollama_profile"] = None
        if "update_repo" in changes and not re.fullmatch(r"[\w.-]+/[\w.-]+", changes["update_repo"], re.ASCII):
            self.app.notify("Укажи репозиторий в формате владелец/название.")
            return False
        try:
            if "install_root_dir" in changes:
                layout = container_layout(changes["install_root_dir"] or install_root({}))
                changes.update(install_root_dir=str(layout["root"]), install_dir_user_selected=True,
                               updates_dir=str(layout["updates"]))
            if changes:
                self.app.save_config(changes)
        except (OSError, ValueError) as error:
            self.app.notify(f"Не удалось сохранить настройки. {error}")
            return False
        if key or remove:
            self.app.api_key = "" if remove else key
            self.remove_key.setChecked(False)
            self.secret.clear()
            self._key_hint()
        if "offline_mode" in changes:
            offline.configure(changes["offline_mode"])
        if changes.keys() & {"offline_mode", "cloud_auto_sync", "cloud_sync_interval_minutes"}:
            self.app.backups.mark_dirty()
        if any(name.startswith("background_") or name == "auto_game_mode" for name in changes):
            governor = self.app.resource_governor
            governor.configure(values["background_ram_limit_mb"], values["background_min_available_ram_mb"],
                               values["background_cpu_limit_percent"])
            governor.auto_game_mode = values["auto_game_mode"]
        if "ollama_profile" in changes:
            self._show_profile()
        self.original = values
        self.app.notify("Настройки сохранены.")
        return True

"""Qt controls for the allow-listed Windows shortcuts, speech and local voices."""
from __future__ import annotations

import os
from threading import Event

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QDialog, QFormLayout, QGridLayout, QHBoxLayout, QLabel,
    QMessageBox, QProgressBar, QPushButton, QSpinBox, QTabWidget, QVBoxLayout, QWidget,
)

from app_configuration import DATA_DIR
from voice_assistant import listen_once, speak_text, unload_piper_voice
from voice_manager import (
    VOICE_CATALOG, delete_voice, download_voice, installed_voice_ids, is_voice_installed,
    voice_label, voice_paths,
)
from windows_control import launch_app, open_known_folder


class Companion(QDialog):
    """Floating face. The animation timer only runs while the window is visible."""
    def __init__(self, parent):
        super().__init__(parent, Qt.Tool | Qt.WindowStaysOnTopHint)
        self.setFixedSize(190, 185)
        self.phase = 0
        self.talking = False
        self.timer = QTimer(self, interval=130)
        self.timer.timeout.connect(self.update)

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def mouseDoubleClickEvent(self, event):
        self.setWindowFlag(Qt.WindowStaysOnTopHint, not bool(self.windowFlags() & Qt.WindowStaysOnTopHint))
        self.show()

    def paintEvent(self, event):
        super().paintEvent(event)
        self.phase += 1
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        painter.translate(0, 2 if self.phase % 16 < 8 else -2)
        painter.setPen(QPen(QColor("#ad94ff"), 3))
        painter.setBrush(QColor("#302447"))
        painter.drawEllipse(22, 18, 146, 146)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor("#f4f1ff"))
        painter.drawRoundedRect(35, 44, 120, 94, 40, 40)
        painter.setBrush(QColor("#433163"))
        for x in (61, 110):
            painter.drawRoundedRect(x, 74, 16, 3 if self.phase % 32 == 1 else 21, 7, 7)
        if self.talking and self.phase % 3:
            painter.drawEllipse(85, 105, 20, 13)
        else:
            painter.setPen(QPen(QColor("#7659cf"), 3))
            painter.drawArc(80, 95, 30, 20, 205 * 16, 130 * 16)
        painter.end()


class WindowsPage(QWidget):
    progress = Signal(int)

    def __init__(self, window):
        super().__init__()
        self.host = window
        self._stop = None
        self._speaking = False
        self.avatar = Companion(self)
        self.installed = set()
        self._checking = False
        layout = QVBoxLayout(self)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.status.setProperty("role", "muted")
        layout.addWidget(self.status)
        shortcuts, microphone, voices = QWidget(), QWidget(), QWidget()
        self.tabs.addTab(shortcuts, "Windows")
        self.tabs.addTab(microphone, "Голосовой ввод")
        self.tabs.addTab(voices, "Озвучивание")
        left = QVBoxLayout(shortcuts)
        self._shortcuts(left, "Приложения", launch_app, (
            ("Блокнот", "блокнот"), ("Калькулятор", "калькулятор"), ("Проводник", "проводник"),
            ("Paint", "paint"), ("Диспетчер задач", "диспетчер задач"),
            ("Панель управления", "панель управления"), ("Параметры Windows", "настройки"),
        ))
        self._shortcuts(left, "Папки", open_known_folder, (
            ("Рабочий стол", "рабочий стол"), ("Загрузки", "загрузки"), ("Документы", "документы"),
            ("Изображения", "изображения"), ("Музыка", "музыка"), ("Видео", "видео"),
            ("Домашняя папка", "домой"),
        ))
        disk = QPushButton("Анализ и очистка системного диска")
        disk.clicked.connect(lambda: self.host.show_page("disk"))
        left.addWidget(disk)
        left.addStretch()
        mic = QVBoxLayout(microphone)
        help_text = QLabel("Микрофон включается по кнопке. Для распознавания запись отправляется "
                           "в Google. ИШ добавит текст в черновик чата. Проверьте его перед отправкой.")
        help_text.setWordWrap(True)
        mic.addWidget(help_text)
        self.microphone = QCheckBox("Разрешить микрофон и распознавание через Google")
        self.microphone.clicked.connect(self._permission)
        mic.addWidget(self.microphone)
        record = QHBoxLayout()
        self.start = QPushButton("Начать говорить")
        self.start.setProperty("role", "primary")
        self.start.clicked.connect(self.start_voice_input)
        self.stop = QPushButton("Остановить и отключить")
        self.stop.clicked.connect(self.stop_voice_input)
        record.addWidget(self.start)
        record.addWidget(self.stop)
        record.addStretch()
        mic.addLayout(record)
        privacy = QPushButton("Параметры микрофона Windows")
        privacy.clicked.connect(self._privacy)
        mic.addWidget(privacy, alignment=Qt.AlignLeft)
        mic.addStretch()

        form = QFormLayout(voices)
        form.setRowWrapPolicy(QFormLayout.WrapLongRows)
        self.auto = QCheckBox("Озвучивать новые ответы ИШ")
        self.auto.clicked.connect(lambda value: self._save(voice_tts=value))
        form.addRow(self.auto)
        self.active = QLabel()
        form.addRow("Текущий голос", self.active)
        self.voices = QComboBox()
        self.voices.addItem("Системный голос Windows", "")
        for key in VOICE_CATALOG:
            self.voices.addItem(voice_label(key), key)
        form.addRow("Выбрать голос", self.voices)
        self.rate = QSpinBox(minimum=120, maximum=230)
        self.rate.editingFinished.connect(lambda: self._save(tts_rate=self.rate.value()))
        form.addRow("Скорость голоса Windows", self.rate)
        controls = QHBoxLayout()
        self.apply = QPushButton("Использовать")
        self.preview = QPushButton("Послушать")
        self.download = QPushButton("Загрузить")
        self.delete = QPushButton("Удалить")
        for button, callback in ((self.apply, self._apply), (self.preview, self._example),
                                 (self.download, self._download), (self.delete, self._delete)):
            button.clicked.connect(callback)
            controls.addWidget(button)
        form.addRow(controls)
        self.bar = QProgressBar()
        self.bar.hide()
        self.progress.connect(self.bar.setValue)
        form.addRow(self.bar)
        self.read_last = QPushButton("Озвучить последний ответ")
        self.read_last.clicked.connect(self._last_answer)
        form.addRow(self.read_last)
        avatar = QPushButton("Показать или скрыть аватар")
        avatar.clicked.connect(lambda: self.avatar.setVisible(not self.avatar.isVisible()))
        form.addRow(avatar)
        self.voices.setCurrentIndex(max(0, self.voices.findData(self._active_id())))
        self.voices.currentIndexChanged.connect(self._buttons)
        self.tabs.currentChanged.connect(self.refresh)
        self.refresh()

    def _shortcuts(self, layout, title, action, items):
        layout.addWidget(QLabel(title))
        grid = QGridLayout()
        layout.addLayout(grid)
        for index, (caption, name) in enumerate(items):
            button = QPushButton(caption)
            button.clicked.connect(lambda checked=False, key=name: self.host.tasks.submit(
                "Запуск Windows", lambda: action(key), lambda result: self._report(result.message)))
            grid.addWidget(button, index // 3, index % 3)

    def _privacy(self):
        if os.name == "nt":
            self.host.tasks.submit("Параметры микрофона", lambda: os.startfile("ms-settings:privacy-microphone"))
        else:
            self._report("Параметры микрофона доступны в Windows.")

    def _report(self, message):
        self.status.setText(str(message)[:250])
        self.host.notify(str(message))

    def _save(self, **changes):
        try:
            if self.host.save_config(changes) is False:
                self.refresh()
                return False
        except OSError as error:
            self._report(f"Не удалось сохранить настройки. {error}")
            self.refresh()
            return False
        self._buttons()
        return True

    def _active_id(self):
        c = self.host.config
        return c.get("tts_voice_id", "") if c.get("voice_engine") == "piper" else ""

    def refresh(self):
        c = self.host.config
        self.microphone.setChecked(c.get("microphone_enabled", False))
        self.auto.setChecked(c.get("voice_tts", False))
        self.rate.setValue(c.get("tts_rate", 175))
        self.avatar.setWindowTitle("ISH · " + str(c.get("assistant_name") or "ИШ"))
        if self._stop and not self._can_record():
            self._stop.set()
        self._buttons()
        if self.tabs.currentIndex() == 2 and not self._checking and not self.host.voice_download_busy:
            self._checking = True
            self.host.tasks.submit("Проверка голосов", lambda: installed_voice_ids(DATA_DIR),
                                   self._installed, self._voice_error)

    def _installed(self, keys):
        self._checking = False
        self.installed = set(keys)
        self._buttons()

    def _buttons(self):
        self.start.setEnabled(self._can_record() and not self.host.voice_busy)
        self.stop.setEnabled(self.microphone.isChecked() or self.host.voice_busy)
        key = self.voices.currentData()
        available = not key or key in self.installed
        free = not self.host.voice_download_busy and not self._speaking and not self._checking
        self.download.setEnabled(bool(key and free and not available))
        self.delete.setEnabled(bool(key and free and available))
        self.apply.setEnabled(free and available)
        self.preview.setEnabled(free and available)
        self.read_last.setEnabled(free)
        self.active.setText(VOICE_CATALOG.get(self._active_id(), {}).get("name", "Системный голос Windows"))

    def _permission(self, allowed):
        if not allowed and self._stop:
            self._stop.set()
        if self._save(microphone_enabled=allowed):
            self._report("Микрофон доступен по кнопке." if allowed else "Микрофон отключён.")

    def _can_record(self):
        config = self.host.config
        return bool(config.get("microphone_enabled") and not config.get("offline_mode")
                    and config.get("smart_routing_preference") != "privacy")

    def start_voice_input(self):
        host = self.host
        if host.voice_busy:
            self.cancel_recording()
            return
        if not self._can_record() or host.smoke:
            if not host.smoke:
                host.show_page("windows")
                self.tabs.setCurrentIndex(1)
            self._report("Проверьте доступ к микрофону, автономный и приватный режимы.")
            return
        chat = host.chat
        cid = chat.current_id
        if host.store.is_temporary(cid) or host.store.options(cid)["excluded"]:
            self._report("Для приватного диалога интернет-распознавание отключено.")
            return
        stop = self._stop = Event()
        host.voice_busy = True
        host.resource_governor.set_foreground_busy(True)
        self._buttons()
        self._report("Слушаю. В конце фразы сделайте паузу. Для отмены нажмите «Голос» ещё раз.")

        def done(text="", error=None):
            self._stop = None
            host.voice_busy = False
            host.resource_governor.set_foreground_busy(host.busy)
            self._buttons()
            if stop.is_set() or not self._can_record():
                self._report("Запись остановлена")
            elif error:
                self._report(error)
            elif cid != chat.current_id or host.store.is_temporary(cid) or host.store.options(cid)["excluded"]:
                self._report("Диалог изменился. Распознанный текст не вставлен.")
            elif text:
                previous = chat.input.toPlainText()
                host.show_page("chat")
                chat.set_prompt((previous + " " if previous else "") + text)
                self._report("Текст добавлен в черновик")

        def record():
            if not stop.is_set():
                return listen_once(language="ru-RU", stop_event=stop)

        host.tasks.submit("Распознавание голоса", record, done, lambda error: done(error=error))

    def cancel_recording(self):
        """Cancel only this capture when the user changes chats or privacy mode."""
        if self._stop and not self._stop.is_set():
            self._stop.set()
            self._report("Останавливаю запись…")

    def stop_voice_input(self):
        self.microphone.setChecked(False)
        self._permission(False)

    def _voice_error(self, error):
        self._checking = False
        self.host.voice_download_busy = False
        self.bar.hide()
        self._buttons()
        self._report(error)

    def _download(self):
        key = self.voices.currentData()
        if not key or self.host.voice_download_busy:
            return
        if self.host.config.get("offline_mode"):
            self._report("Для загрузки голоса нужен доступ в интернет.")
            return
        if QMessageBox.question(
            self, "Голос Piper", f"Скачать голос «{VOICE_CATALOG[key]['name']}» с Hugging Face? "
            "Потребуется около 60 МБ. После загрузки голос работает локально.",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) != QMessageBox.Yes:
            return
        self.host.voice_download_busy = True
        self._buttons()
        self.bar.setValue(0)
        self.bar.show()
        self._report("Загрузка и проверка голоса…")

        def progress(size, total):
            self.progress.emit(min(100, size * 100 // max(total, 1)))

        def ready(_):
            self.installed.add(key)
            self.host.voice_download_busy = False
            self.bar.hide()
            self._buttons()
            self._report("Голос загружен. Нажмите «Использовать» для выбора.")

        self.host.tasks.submit("Загрузка Piper", lambda: download_voice(DATA_DIR, key, progress),
                               ready, self._voice_error)

    def _apply(self):
        key = self.voices.currentData()
        if key and key not in self.installed:
            self._report("Сначала загрузите голос.")
            return
        if self._save(voice_engine="piper" if key else "system", tts_voice_id=key):
            self._report("Голос выбран")

    def _delete(self):
        key = self.voices.currentData()
        if key not in self.installed or self.host.voice_download_busy:
            return
        if QMessageBox.question(
            self, "Голос Piper", f"Удалить голос «{VOICE_CATALOG[key]['name']}» с диска?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) != QMessageBox.Yes:
            return
        if key == self._active_id() and not self._save(voice_engine="system", tts_voice_id=""):
            return
        self.host.voice_download_busy = True
        self._buttons()

        def delete():
            unload_piper_voice(voice_paths(DATA_DIR, key)[0])
            delete_voice(DATA_DIR, key)

        def deleted(_):
            self.installed.discard(key)
            self.host.voice_download_busy = False
            self._buttons()
            self._report("Голос удалён")

        self.host.tasks.submit("Удаление Piper", delete, deleted, self._voice_error)

    def _last_answer(self):
        text = self.host.store.last_answer(self.host.chat.current_id)
        if text:
            self.speak(text)
        else:
            self._report("В этом диалоге пока нет ответа ИШ.")

    def _example(self):
        self.speak("Привет! Это пример моего голоса.", voice_id=self.voices.currentData())

    def speak(self, text, *, voice_id=None):
        if self._speaking or not str(text or "").strip() or self.host.smoke:
            return
        key = self._active_id() if voice_id is None else voice_id
        rate = self.host.config.get("tts_rate", 175)
        self.avatar.talking = self._speaking = True
        self._buttons()
        self._report("Озвучиваю…")

        def work():
            if key and not is_voice_installed(DATA_DIR, key):
                raise RuntimeError("Выбранный голос Piper отсутствует. Загрузите его или выберите системный.")
            speak_text(text, rate=rate, engine="piper" if key else "system",
                       model_path=voice_paths(DATA_DIR, key)[0] if key else None)

        def finish(error):
            self.avatar.talking = self._speaking = False
            self._buttons()
            self._report(error or "Озвучивание завершено")

        self.host.tasks.submit("Озвучивание", work, finish, finish)

    def shutdown(self):
        if self._stop:
            self._stop.set()
        self.avatar.close()

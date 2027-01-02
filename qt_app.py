"""ISH desktop entry point. Qt owns one main loop and all visible widgets."""
from __future__ import annotations

from startup_probe import StartupTimer

_startup = StartupTimer()

import ctypes
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

from PySide6.QtCore import QLibraryInfo, QLocale, QSize, Qt, QTimer, QTranslator, Signal, Slot
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QMainWindow, QMenu, QMessageBox,
    QPlainTextEdit, QPushButton, QScrollArea, QSizePolicy, QStackedWidget, QToolButton,
    QVBoxLayout, QWidget,
)

import offline
from app_configuration import (
    APP_VERSION, CONFIG_PATH, DATA_DIR, DB_PATH, DEFAULT_CONFIG, LEGACY_DATA_DIR, normalize_config,
)
from app_helpers import atomic_json_save, resource_path
from app_startup import _handle_update_confirmation_args, _write_startup_checkpoint
from conversation_store import Store, now_iso
from disk_inventory import system_drive
from plugin_manager import PluginManager
from qt_backup import BackupController, CLOUD_PREFERENCES, finish_restore
from qt_chat import ChatPage, preview
from qt_diagnostics import DiagnosticsPage, resource_text
from qt_disk import DiskPage
from qt_drafts import DraftStore
from qt_evaluation import EvaluationPage
from qt_health import ProblemLog, StartupGuard, Watchdog
from qt_memory import MemoryPage
from qt_research import ResearchPage
from qt_runtime import ModelService, configure_limits, load_config
from qt_session import LayoutState, recovery_dialog
from qt_settings import SettingsPage
from qt_style import apply_style
from qt_tasks import TaskService, worker_identity
from qt_updates import UpdateController
from qt_windows import WindowsPage
from qt_workshop import WorkshopPage
from qt_workspace import WorkspacePage
from resource_governor import ResourceGovernor
from secure_storage import unprotect_api_key
from web_research import ResearchLibrary


class Dialogs:
    @staticmethod
    def showinfo(title, text, parent=None):
        dialog = QDialog(parent)
        dialog.setWindowTitle(title)
        layout = QVBoxLayout(dialog)
        body = QPlainTextEdit()
        body.setPlainText(str(text))
        body.setReadOnly(True)
        layout.addWidget(body)
        close = QPushButton("Понятно")
        close.setProperty("role", "primary")
        close.clicked.connect(dialog.accept)
        layout.addWidget(close, alignment=Qt.AlignRight)
        dialog.resize(560, 300)
        dialog.exec()

    showerror = showwarning = showinfo


PAGES = {
    "chat": ("Диалоги", ChatPage),
    "workspace": ("Проекты", WorkspacePage),
    "research": ("Поиск", ResearchPage),
    "memory": ("Память", MemoryPage),
    "windows": ("Windows и голос", WindowsPage),
    "workshop": ("Саморазвитие", WorkshopPage),
    "settings": ("Настройки", SettingsPage),
    "diagnostics": ("Диагностика", DiagnosticsPage),
    "evaluation": ("Оценка ИШ", EvaluationPage),
    "disk": (f"Диск {system_drive()}", DiskPage),
}


class MainWindow(QMainWindow):
    request_approval = Signal(object, object, object, object)

    def __init__(self, config, *, smoke=False, problems=None, reset_layout=False):
        super().__init__()
        self.config, self.smoke = config, smoke
        self.closing = threading.Event()
        self.force_close = self._database_restore_in_progress = False
        self.busy = self.research_busy = self.background_development_busy = False
        self.voice_busy = self.voice_download_busy = False
        self.restore_job = self.legacy = None
        self.problems = problems if problems is not None else ProblemLog()
        self.watchdog = Watchdog(self.problems)
        self.draft_store = None if smoke else DraftStore(DATA_DIR)
        self.layout_state = LayoutState(None if smoke else DATA_DIR / "window_layout.json")
        if reset_layout:
            self.layout_state.state.clear()
        self.tasks = TaskService(self)
        self.tasks.problem.connect(self.record_error)
        self.tasks.heartbeat.connect(self.watchdog.beat)
        self.tasks.error.connect(self.notify)
        self.request_approval.connect(self._show_approval, Qt.QueuedConnection)
        self.dialogs = set()
        self.models = ModelService(self._approve)
        self.latencies = self.models.latencies
        self.api_key = unprotect_api_key(self.config)
        self.resource_governor = ResourceGovernor()
        configure_limits(self.resource_governor, config)
        self.store = Store(DB_PATH)
        if not smoke:
            self.store.import_legacy_history(LEGACY_DATA_DIR / "history.json")
        self.research_library = ResearchLibrary(DATA_DIR / "research_library.json", max_items=1000)
        self.plugin_manager = PluginManager(DATA_DIR, enabled_python=bool(config.get("plugins_enabled")))
        self.updates = UpdateController(self)
        self.backups = BackupController(self)
        self.pages = {}
        self.setWindowTitle("ISH · Персональный помощник")
        self.setMinimumSize(780, 530)
        screen = self.screen().availableGeometry()
        self.resize(min(1400, screen.width() - 48), min(920, screen.height() - 64))
        self._shell()
        self.layout_state.restore_window(self)
        # Create pages that own timers and chat actions. Other pages load on first use.
        for key in ("workspace", "research", "windows", "workshop", "chat"):
            self._create_page(key)
        self.show_page(self.layout_state.first_page(PAGES))
        self.monitor = QTimer(self, interval=1500)
        self.monitor.timeout.connect(self._status)
        self._status()
        if not smoke:
            self.watchdog.beat()
            self.watchdog.thread.start()
            self.resource_governor.start_monitor(interval_seconds=1.5)
            self.monitor.start()
            self.backups.start()
            QTimer.singleShot(8000, self._check_update)

    @property
    def backup_working(self):
        return self.backups.busy

    @property
    def cloud_sync_busy(self):
        return self.backups.busy

    def _check_update(self):
        if not self.closing.is_set():
            self.updates.check(silent=True)

    def _shell(self):
        host = QWidget()
        self.setCentralWidget(host)
        column = QVBoxLayout(host)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        header = QFrame(objectName="header")
        row = QHBoxLayout(header)
        row.setContentsMargins(16, 10, 14, 10)
        row.setSpacing(4)
        logo = QLabel()
        logo.setPixmap(self.windowIcon().pixmap(QSize(32, 32)))
        row.addWidget(logo)
        row.addWidget(QLabel("ISH", objectName="brand"))
        row.addSpacing(12)
        self.nav = {}
        for key, (title, _) in PAGES.items():
            if key in ("diagnostics", "evaluation", "disk"):
                continue
            button = QPushButton(title)
            button.setCheckable(True)
            button.setProperty("role", "nav")
            button.clicked.connect(lambda checked=False, name=key: self.show_page(name))
            self.nav[key] = button
            row.addWidget(button)
        row.addStretch()
        self.version = QLabel(f"v{APP_VERSION}", objectName="version")
        row.addWidget(self.version)
        row.addSpacing(6)
        more = QToolButton()
        more.setText("•••")
        more.setAccessibleName("Ещё")
        more.setPopupMode(QToolButton.InstantPopup)
        menu = QMenu(more)
        for key, title in (("diagnostics", "Производительность"), ("evaluation", "Оценка ИШ"),
                           ("disk", f"Очистка диска {system_drive()}"),
                           ("plugins", "Центр плагинов"),
                           ("discord", "Discord-бот")):
            menu.addAction(title, lambda checked=False, name=key: self.show_page(name))
        menu.addAction("Журнал ошибок", lambda: self.show_page("diagnostics").open_errors())
        menu.addSeparator()
        menu.addAction("Классический интерфейс", lambda: self.open_legacy(self.current))
        more.setMenu(menu)
        row.addWidget(more)
        column.addWidget(header)
        self.stack = QStackedWidget()
        column.addWidget(self.stack, 1)
        bottom = QFrame(objectName="status")
        strip = QHBoxLayout(bottom)
        strip.setContentsMargins(14, 4, 12, 4)
        self.message = QLabel()
        self.message.setProperty("role", "muted")
        self.message.setTextFormat(Qt.PlainText)
        self.message.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.message.setTextInteractionFlags(Qt.TextSelectableByMouse)
        strip.addWidget(self.message, 1)
        self.performance = QPushButton(objectName="performance")
        self.performance.clicked.connect(lambda: self.show_page("diagnostics"))
        self.performance.setToolTip("Открыть диагностику производительности")
        strip.addWidget(self.performance)
        column.addWidget(bottom)
        self.notify("Готово к работе")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "version"):
            compact = event.size().width() < 1000
            self.version.setVisible(not compact)
            self.nav["windows"].setText("Голос" if compact else "Windows и голос")
            self.nav["workshop"].setText("Развитие" if compact else "Саморазвитие")
            self._fit_message()

    def _status(self):
        text = resource_text(self.resource_governor.last_snapshot)
        self.performance.setText(f"{text}   ›")

    @Slot(str, object)
    def record_error(self, name, error):
        self.problems.record(name, error)

    @Slot(str)
    def notify(self, text):
        self.message.setToolTip(str(text))
        self._fit_message()

    def _fit_message(self):
        text = " ".join(self.message.toolTip().splitlines())
        self.message.setText(self.message.fontMetrics().elidedText(text, Qt.ElideRight, self.message.width()))

    def _create_page(self, key):
        page = PAGES[key][1](self)
        setattr(self, key, page)
        # Oversized forms remain reachable at high DPI and with enlarged system fonts.
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(page)
        self.pages[key] = scroll
        self.stack.addWidget(scroll)
        self.layout_state.restore_page(key, page)

    def show_page(self, key):
        section = key if key in ("plugins", "discord") else None
        if section:
            key = "workspace"
        if key not in self.pages:
            self._create_page(key)
        self.current = key
        self.stack.setCurrentWidget(self.pages[key])
        for page, button in self.nav.items():
            button.setChecked(page == key)
        widget = getattr(self, key)
        if section:
            widget.open_tab(section)
        elif key in ("windows", "memory", "research", "settings"):
            widget.refresh()
        return widget

    def save_config(self, changes, *, remote=False):
        config = {**self.config, **changes}
        normalize_config(config)
        dirty = not remote and bool(changes.keys() & {*CLOUD_PREFERENCES, "memory", "memory_metadata"})
        if dirty:
            config["cloud_modified_at"] = now_iso()
        atomic_json_save(CONFIG_PATH, config)
        self.config.update(config)
        if "offline_mode" in changes:
            offline.configure(bool(config["offline_mode"]))
        if changes.keys() & {"smart_routing_preference", "offline_mode"}:
            self.windows.refresh()
            self.research.refresh()
        if changes.keys() & {"theme", "font_family", "font_size"}:
            apply_style(QApplication.instance(), config)
        if any(key.startswith(("background_", "resource_", "auto_game_mode")) for key in changes):
            configure_limits(self.resource_governor, config)
        if changes.keys() & {"theme", "font_family", "font_size", "assistant_name", "smart_routing_preference", "offline_mode"}:
            self.chat.refresh()
        elif changes.keys() & {"mode", "ollama_model", "online_model"}:
            self.chat.mode.setCurrentText(config["mode"])
            self.chat._heading()
        if dirty and not self.smoke and not self.closing.is_set():
            self.backups.mark_dirty()
        return True

    def ask(self, messages, **options):
        return self.models.ask(self.config.copy(), self.api_key,
                               self.resource_governor.last_snapshot.system_pressure, messages, **options)

    def _approve(self, url, messages, cancel_event=None):
        if self.smoke or self.closing.is_set() or (cancel_event and cancel_event.is_set()):
            return False
        result = queue.SimpleQueue()
        self.request_approval.emit(url, messages, result, cancel_event)
        while not self.closing.is_set() and not (cancel_event and cancel_event.is_set()):
            try:
                return result.get(timeout=.2)
            except queue.Empty:
                pass
        return False

    @Slot(object, object, object, object)
    def _show_approval(self, url, messages, result, cancel_event):
        if self.closing.is_set() or (cancel_event and cancel_event.is_set()):
            return
        text = "\n\n".join(f"{m['role']}\n{m['content']}" for m in messages)
        dialog = preview(self, "Передача данных", f"Отправить данные в {url}?", text, "Отправить", result.put)
        if cancel_event is not None:
            poll = QTimer(dialog, interval=100)
            poll.timeout.connect(lambda: dialog.reject() if cancel_event.is_set() else None)
            dialog.finished.connect(poll.stop)
            poll.start()
        self.dialogs.add(dialog)
        dialog.finished.connect(lambda: self.dialogs.discard(dialog))

    def open_legacy(self, page="chat", tab=""):
        if QMessageBox.question(self, "Классический интерфейс",
                                "Перезапустить ИШ в классическом режиме?") != QMessageBox.Yes:
            return
        if self.can_close():
            self.legacy = ["--legacy-tk", page, tab]
            self.force_close = True
            self.close()

    def can_close(self):
        if "disk" in self.pages and self.disk.writing:
            self.disk.request_stop()
            self.notify("Останавливаю операции с файлами. Дождитесь окончания и закройте ИШ ещё раз.")
            return False
        if "settings" in self.pages and self.settings.stop is not None:
            self.settings.cancel_pending()
            self.notify("Завершается операция с моделями. Дождись её окончания.")
            return False
        if self.voice_download_busy or self.research.writing:
            self.notify("Дождись завершения записи файлов.")
            return False
        if self.backups.busy or self._database_restore_in_progress:
            self.notify("Дождитесь завершения операции с резервной копией.")
            return False
        if (self.busy or self.background_development_busy or self.workshop.running
                or ("evaluation" in self.pages and self.evaluation.running)):
            if QMessageBox.question(self, "Завершить работу", "Прервать текущую задачу и закрыть ИШ?",
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return False
        return self.workspace.can_close()

    def closeEvent(self, event):
        if not (self.force_close or self.smoke or self.can_close()):
            event.ignore()
            return
        self.shutdown()
        event.accept()

    def shutdown(self):
        if self.closing.is_set():
            return
        self.closing.set()
        self.monitor.stop()
        self.watchdog.close()
        for dialog in tuple(self.dialogs):
            dialog.reject()
        try:
            self.layout_state.save(self)
        except OSError as error:
            self.record_error("Окно", error)
        if "settings" in self.pages:
            self.settings.cancel_pending()
        if "memory" in self.pages:
            self.memory.shutdown()
        if "evaluation" in self.pages:
            self.evaluation.shutdown()
        if "disk" in self.pages:
            self.disk.shutdown()
        self.backups.shutdown()
        for page in (self.chat, self.workshop, self.workspace, self.windows, self.research):
            page.shutdown()
        self.tasks.shutdown()
        self.resource_governor.stop()
        self.store.close()


def _smoke(app, window):
    failures = []
    window.tasks.error.connect(failures.append)
    for name in (*PAGES, "plugins", "discord", "chat"):
        page = window.show_page(name)
        if name == "settings":
            page.open_tab("ollama")
        app.processEvents()
        if not page.isVisible():
            raise RuntimeError(f"Страница {name} не открылась")
        if name == "settings" and not any(
            button.text() == "Папка моделей Ollama" and button.isVisible() and button.isEnabled()
            for button in page.findChildren(QPushButton)
        ):
            raise RuntimeError("В настройках Qt недоступна папка моделей Ollama.")
        if name == "disk" and (page.running or page.scan.isEnabled() or page.inventory is not None):
            raise RuntimeError("В автономной проверке должны быть отключены операции с диском.")
        if name == "diagnostics":
            page.tabs.setCurrentWidget(page.inference)
            app.processEvents()
            if not page.inference.isVisible() or page.inference.poll.isActive():
                raise RuntimeError("Не удалось открыть диагностику Ollama в автономной проверке.")
            page.open_errors()
            app.processEvents()
            if not page.problems.isVisible() or page.problems.log.path is not None:
                raise RuntimeError("Не удалось открыть изолированный журнал ошибок.")
        if name == "discord" and not page.discord.isVisible():
            raise RuntimeError("В Qt не открылась вкладка Discord.")
    results = []

    def done(value):
        results.append(value)
        window.close()

    window.tasks.cpu("Проверка процесса", worker_identity, on_success=done, on_error=done)
    timer = QTimer(window, singleShot=True, interval=15000)
    timer.timeout.connect(window.close)
    timer.start()
    app.exec()
    if failures:
        raise RuntimeError("Ошибка фоновой задачи при запуске Qt. " + failures[0])
    if not results or not isinstance(results[0], int) or results[0] == os.getpid():
        raise RuntimeError(f"Ошибка запуска рабочего процесса: {results}")


def _restart(options):
    args = [sys.executable]
    if not getattr(sys, "frozen", False):
        args.append(str(Path(__file__).with_name("main.py")))
    subprocess.Popen(args + options, env={**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"})


def run_qt(*, smoke=False):
    diagnostics = DATA_DIR / "Diagnostics"
    guard = StartupGuard(diagnostics)
    problems = ProblemLog(None if smoke else diagnostics)
    # An updater receipt is time-sensitive. Never pause it for a modal recovery prompt.
    updating = "--confirm-update" in sys.argv or bool(os.environ.get("MOYA_UPDATE_RECEIPT"))
    automatic = not smoke and not updating and guard.begin()
    if guard.failures:
        problems.startup()
    clean = False
    old_hook, old_thread_hook = sys.excepthook, threading.excepthook

    def gui_error(cls, exc, tb):
        problems.record("Интерфейс", exc)
        old_hook(cls, exc, tb)

    def thread_error(args):
        problems.record("Фоновая задача", args.exc_value)
        old_thread_hook(args)

    try:
        if not smoke:
            sys.excepthook, threading.excepthook = gui_error, thread_error
        options = _desktop(smoke, problems, automatic, updating)
        clean = options is not None
    except Exception as error:
        problems.record("Запуск", error)
        raise
    finally:
        sys.excepthook, threading.excepthook = old_hook, old_thread_hook
        guard.finish(clean=clean)
    if options:
        _restart(options[1:])


def _desktop(smoke, problems, automatic, updating):
    _startup.mark("imports")
    if os.name == "nt":
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("MrNike227.ISH.Desktop")
    app = QApplication([sys.argv[0]])
    app.setStyle("Fusion")
    app.setApplicationName("ISH")
    app.setWindowIcon(QIcon(str(resource_path("app_icon_128.png"))))
    translator = QTranslator(app)
    if translator.load(QLocale("ru_RU"), "qtbase", "_", QLibraryInfo.path(QLibraryInfo.TranslationsPath)):
        app.installTranslator(translator)
    reset_layout = False
    if not smoke and not updating and (automatic or "--safe-mode" in sys.argv):
        apply_style(app, DEFAULT_CONFIG)
        action = recovery_dialog(problems, automatic=automatic)
        if not action:
            return None if automatic else []
        if action == 3:
            return ["restart", "--legacy-tk"]
        reset_layout = action == 2

    _write_startup_checkpoint("preparing Qt desktop")
    try:
        _startup.mark("qt")
        config = load_config(smoke=smoke)
    except Exception as error:
        if not smoke:
            Dialogs.showerror("Не удалось подготовить ИШ", error)
        raise
    apply_style(app, config)
    _startup.mark("config")
    window = MainWindow(config, smoke=smoke, problems=problems, reset_layout=reset_layout)
    _startup.mark("window")
    window.show()
    _startup.mark("show")
    if not smoke and not automatic and "--safe-mode" not in sys.argv and not updating:
        _startup.save(DATA_DIR)
    app.aboutToQuit.connect(window.shutdown)
    _write_startup_checkpoint("Qt desktop ready")
    if smoke:
        _smoke(app, window)
        return []
    _handle_update_confirmation_args(window, dialogs=Dialogs, schedule=QTimer.singleShot)
    app.exec()
    if window.restore_job:
        finish_restore(window.restore_job)
    if window.restore_job or window.legacy:
        return ["restart", *(window.legacy or [])]
    return []

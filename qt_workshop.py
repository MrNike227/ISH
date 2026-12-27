"""Native Qt self-development workspace. Only GUI callbacks touch the widgets."""
from __future__ import annotations

import queue
import re
import threading
import time
from pathlib import Path

from PySide6.QtCore import QStringListModel, QTimer, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QFontDatabase
from PySide6.QtWidgets import (
    QCheckBox, QComboBox, QFileDialog, QFormLayout, QFrame, QLabel, QLineEdit, QListView,
    QPlainTextEdit, QScrollArea, QSizePolicy, QSplitter, QTabWidget, QVBoxLayout, QWidget,
)

import agent_workflow
import workshop_service as service
from app_configuration import APP_VERSION
from background_developer import run_background_development
from change_history import rollback_change
from development_roles import MODEL_ROLES
from github_pr import create_draft_pull_request_from_bundle
from improvement_target import find_improvement_target
from improvement_testing import test_change_bundle
from qt_agent import AgentPage, CompactTabs
from qt_autonomy import AutonomyPage, busy, button, confirm, note, row
from qt_comparison import open_comparison
from qt_drafts import bind_workshop
from qt_progress import ProgressPage
from secure_storage import protect_api_key, unprotect_github_pr_token
from self_improvement import editable_project_files, project_dir
from windows_sandbox import get_windows_sandbox_status


def _report_text(report):
    performance = report.get("performance", {})
    summary = performance.get("summary", "") if isinstance(performance, dict) else performance
    lines = [report.get("measured_benefit"), report.get("message"), "Проверка пройдена" if report.get("passed") else "Проверка не пройдена",
             f"Тестов {report.get('tests_run', 0)} · сбоев {report.get('failures', 0)} · ошибок {report.get('errors', 0)}",
             report.get("skip_summary"), report.get("review_summary"), report.get("evaluation"), report.get("error"), summary]
    if isinstance(performance, dict):
        lines += [f"{test['name']} · {test['before_ms']:.2f} → {test['after_ms']:.2f} мс"
                  for test in performance.get("tests", [])[:40]]
    lines.extend([report.get("stdout"), report.get("stderr"), report.get("report_path")])
    return "\n".join(str(line) for line in lines if line)


class _TaskInput(QPlainTextEdit):
    def sizeHint(self):
        return self.minimumSizeHint().expandedTo(self.minimumSize())


class WorkshopPage(QWidget):
    def __init__(self, window):
        super().__init__()
        self.app = window
        self.closed = self.running = False
        self.stop = threading.Event()
        self.pending_target = None
        self.verified = None
        self.resolved = ""
        self.entries = []
        self.analysis_rows = []
        self.patch_text = ""
        self.find_delay = QTimer(self, singleShot=True, interval=450)
        self.find_delay.timeout.connect(self._find_target)
        self.daily = QTimer(self, singleShot=True)
        self.daily.timeout.connect(self._daily_analysis)
        self.watch = QTimer(self, interval=150)
        self.watch.timeout.connect(self._watch)
        self.pages = {}
        layout = QVBoxLayout(self)
        heading = QLabel("Саморазвитие")
        heading.setProperty("role", "title")
        row(layout, heading, None, button("Плагины", lambda: window.show_page("plugins")),
            button("Обновления", lambda: window.show_page("settings").open_tab("updates")))
        self.tabs = QTabWidget()
        self.tabs.setUsesScrollButtons(True)
        layout.addWidget(self.tabs)
        self._task(self._tab("task", "Задание"))
        self._review(self._tab("review", "Обзор"))
        self._changes(self._tab("changes", "Изменения"))
        self._roles(self._tab("roles", "Роли"))
        self.autonomy = AutonomyPage(window)
        self._tab("autonomy", "Автономия", self.autonomy)
        self._github(self._tab("github", "GitHub"))
        self.agent = AgentPage(lambda: self.open_tab("task"), self._execute_agent)
        self._tab("agent", "Агент ИШ", self.agent)
        self.timeline = ProgressPage()
        self._tab("progress", "Ход работы", self.timeline)
        self.tabs.setTabVisible(self.tabs.indexOf(self.pages["progress"]), False)
        self.tracking = False
        self.status = note("Готово к работе")
        self.status.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.status.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.cancel = button("Отменить", self._cancel)
        self.cancel.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        self.cancel.hide()
        row(layout, self.status, self.cancel)
        self.error = QPlainTextEdit()
        self.error.setReadOnly(True)
        self.error.setMaximumHeight(110)
        self.error.hide()
        layout.addWidget(self.error)
        self.prompt_draft = bind_workshop(self.app, self.prompt)
        window.tasks.submit("Модули проекта", editable_project_files, self._files, self._error)
        if self.auto.isChecked() and not window.smoke:
            self.daily.start(30_000)

    def _tab(self, key, title, page=None):
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        content = page if page is not None else QWidget()
        scroll.setWidget(content)
        self.pages[key] = scroll
        self.tabs.addTab(scroll, title)
        if page is None:
            layout = QVBoxLayout(content)
            layout.setSpacing(10)
            return layout

    def open_tab(self, key):
        self.tabs.setCurrentWidget(self.pages.get(key, self.pages["task"]))

    def observe(self, text):
        self.autonomy.observe(text)

    def command(self, text):
        self.app.show_page("workshop")
        self.open_tab("autonomy")
        self.autonomy.command(text)
        self.pages["autonomy"].ensureWidgetVisible(self.autonomy.output)

    def shutdown(self):
        self.closed = True
        self.stop.set()
        for timer in (self.watch, self.daily, self.find_delay):
            timer.stop()
        if self.pending_target is not None:
            self.pending_target.cancel()
        self.prompt_draft.flush()
        self.autonomy.shutdown()

    def _task(self, layout):
        layout.setSpacing(6)
        self.target = QComboBox()
        self.target.setMinimumContentsLength(25)
        self.target.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.target.addItem("Авто", "")
        self.target.currentIndexChanged.connect(self._changed)
        row(layout, QLabel("Файл проекта"), self.target, None,
            button("Исходники", lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(project_dir())))))
        self.hint = note("Укажи цель, имя файла или функции. ISH найдёт подходящий модуль.")
        layout.addWidget(self.hint)
        self.prompt = _TaskInput()
        self.prompt.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.prompt.setMinimumHeight(85)
        self.prompt.setPlaceholderText("Что изменить и как проверить результат?")
        self.prompt.textChanged.connect(self._changed)
        layout.addWidget(self.prompt, 1)
        row(layout, button("Подготовить изменения", lambda: self.develop("patch"), primary=True),
            button("Анализ", lambda: self.develop("analysis")),
            button("Фоновая разработка", lambda: self.develop("background")), None)
        self.plan_button = button("План агента", self.start_agent)
        self.plan_button.setSizePolicy(QSizePolicy.Fixed, QSizePolicy.Fixed)
        row(layout, self.plan_button, note("До трёх связанных модулей и проверка в Sandbox."))
        self.auto = QCheckBox("Ежедневно анализировать модуль в локальной Ollama")
        self.auto.setChecked(bool(self.app.config.get("self_improve_auto_enabled")))
        self.auto.toggled.connect(self._toggle_daily)
        layout.addWidget(self.auto)

    def _review(self, layout):
        self.section = QComboBox()
        self.section.addItems(["Архитектура", "Связи модулей", "Дубликаты", "Зависимости",
                               "Регрессионные тесты", "Ограничения анализа", "Предложения", "История", "Опыт разработки", "Анализ ИИ"])
        self.section.currentTextChanged.connect(
            lambda key: self._rows(self.analysis_rows if key == "Анализ ИИ" else []))
        row(layout, self.section, button("Обновить", self.inspect), None)
        split = QSplitter(Qt.Vertical)
        self.listing = QListView()
        self.listing.setUniformItemSizes(True)
        self.listing.setEditTriggers(QListView.NoEditTriggers)
        self.model = QStringListModel(self.listing)
        self.listing.setModel(self.model)
        self.listing.selectionModel().currentChanged.connect(self._selected)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        split.addWidget(self.listing)
        split.addWidget(self.detail)
        layout.addWidget(split)
        self.action = button("В задание", self._use_entry, primary=True)
        row(layout, self.action, None)
        self._rows([])

    def _changes(self, layout):
        self.patch = QPlainTextEdit()
        self.patch.setReadOnly(True)
        self.patch.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.patch.setFont(QFontDatabase.systemFont(QFontDatabase.FixedFont))
        self.patch.setPlaceholderText("Подготовь изменения или открой сохранённый diff.")
        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        self.preview = CompactTabs()
        self.preview.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.preview.setMinimumHeight(136)
        self.preview.addTab(self.patch, "Diff")
        self.preview.addTab(self.report, "Отчёт")
        self.before_after = button("До / После", self._compare)
        self.before_after.setEnabled(False)
        self.preview.setCornerWidget(self.before_after)
        layout.addWidget(self.preview, 1)
        row(layout, button("Открыть diff", self._open_patch), button("Сохранить diff", self._export),
            button("Сохранить пакет", self._save_bundle), button("Применить", self._apply), None)
        self.compare = QCheckBox("Сравнить время тестов до и после (два запуска Sandbox)")
        self.compare.setChecked(True)
        layout.addWidget(self.compare)
        row(layout, button("Тестировать в Sandbox", self._test, primary=True),
            button("Состояние", self._sandbox), button("Включить Sandbox", lambda: self._sandbox(True)), None)
        layout.addWidget(note("Пакет применяется целиком с резервной копией. "
                              "Повторный тест не заменяет одобрение критика."))

    def _roles(self, layout):
        layout.addWidget(note("Координатор ведёт задачу от анализа до проверки. Тестировщик получает исходный код "
                              "и условия задачи. Критик проверяет оба изменения, оценщик сравнивает результаты."))
        self.roles = {}
        form = QFormLayout()
        for key, label in MODEL_ROLES.items():
            field = self.roles[key] = QLineEdit(self.app.config.get(f"developer_{key}_model", ""))
            field.setMaxLength(120)
            field.setPlaceholderText("Автоподбор или основная модель")
            form.addRow(label, field)
        layout.addLayout(form)
        row(layout, button("Сохранить модели", self._save_roles, primary=True),
            button("Настроить Ollama", lambda: self.app.show_page("settings").open_tab("ollama")), None)
        layout.addWidget(note("Для автономного развития доступны только локальные модели Ollama."))
        layout.addStretch()

    def _github(self, layout):
        layout.addWidget(note("Черновик PR создаётся в отдельной ветке после успешной проверки текущего diff "
                              "в Windows Sandbox. Основная ветка и релизы сохраняются без изменений."))
        form = QFormLayout()
        self.repo = QLineEdit(self.app.config.get("github_pr_repo", "MrNike227/ISH"))
        self.base = QLineEdit(self.app.config.get("github_pr_base", "main"))
        self.token = QLineEdit()
        self.token.setEchoMode(QLineEdit.Password)
        self.token.setPlaceholderText("Пустое поле сохраняет прежний токен")
        form.addRow("Репозиторий", self.repo)
        form.addRow("Базовая ветка", self.base)
        form.addRow("GitHub token", self.token)
        layout.addLayout(form)
        row(layout, button("Сохранить", self._save_github),
            button("Создать Draft PR", self._publish, primary=True), None)
        layout.addWidget(note("Для Fine-grained Personal Access Token нужны права Contents и Pull requests "
                              "с доступом на чтение и запись."))
        layout.addStretch()

    def _status(self, message):
        self.error.hide()
        self.status.setText(str(message)[:240])
        self.status.setToolTip(str(message))

    def _error(self, exc):
        if not self.closed:
            if hasattr(self.app, "record_error"):
                self.app.record_error("Саморазвитие", exc)
            self._status("Не удалось завершить операцию")
            self.error.setPlainText(str(exc) or "Операция прервана.")
            self.error.show()

    def _save(self, changes):
        try:
            if self.app.save_config(changes) is False:
                return False
            self._status("Настройки сохранены.")
            return True
        except (OSError, ValueError) as exc:
            self._error(exc)
            return False

    def _save_roles(self):
        self._save({f"developer_{key}_model": field.text().strip() for key, field in self.roles.items()})

    def _save_github(self):
        repo, base = self.repo.text().strip(), self.base.text().strip() or "main"
        if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}", repo):
            return self._error("Укажи репозиторий в формате owner/repository.")
        if not re.fullmatch(r"[A-Za-z0-9._/-]{1,120}", base) or ".." in base.split("/") or base.startswith("/"):
            return self._error("Проверь имя базовой ветки.")
        changes = dict(github_pr_repo=repo, github_pr_base=base)
        token = self.token.text().strip()
        if token:
            try:
                protected, plain = protect_api_key(token)
            except OSError:
                return self._error("Windows не удалось защитить токен GitHub.")
            if plain or not protected:
                return self._error("Для сохранения токена GitHub нужна защита Windows DPAPI.")
            changes.update(github_pr_token_protected=protected, github_pr_token_plain="")
        if self._save(changes):
            self.token.clear()
            return True

    def _files(self, files):
        if self.closed:
            return
        for path in files:
            self.target.addItem(path, path)
        previous = self.app.config.get("self_improve_auto_target", "")
        if self.auto.isChecked() and previous in files and not self.resolved and not self.prompt.toPlainText():
            self.target.setCurrentIndex(self.target.findData(previous))

    def _changed(self):
        if self.agent.goal:
            self.agent.reset()
        self.find_delay.stop()
        self.verified = None
        if self.pending_target is not None:
            self.pending_target.cancel()
            self.pending_target = None
        self.resolved = self.target.currentData() or ""
        if self.resolved:
            self.hint.setText("Выбран вручную · " + self.resolved)
        elif self.prompt.toPlainText().strip():
            self.hint.setText("Ищу модуль по описанию…")
            self.find_delay.start()
        else:
            self.hint.setText("Укажи цель, имя файла или функции. ISH найдёт подходящий модуль.")

    def _find_target(self, then=None):
        self.find_delay.stop()
        if self.pending_target is not None:
            self.pending_target.cancel()
        task = self.prompt.toPlainText().strip()

        def selected(choice):
            self.pending_target = None
            self.resolved = choice.path
            label = choice.path or ", ".join(choice.alternatives)
            self.hint.setText(" · ".join(filter(None, (label, choice.reason))))
            if choice.path and then:
                then()

        self.pending_target = self.app.tasks.cpu("Выбор модуля", find_improvement_target, task,
                                                 on_success=selected, on_error=self._error)

    def _toggle_daily(self, enabled):
        if self._save(dict(self_improve_auto_enabled=enabled, self_improve_auto_target=self.resolved)):
            self.daily.stop()
            if enabled and not self.app.smoke:
                self.daily.start(3000)
        else:
            self.auto.blockSignals(True)
            self.auto.setChecked(not enabled)
            self.auto.blockSignals(False)

    def _daily_analysis(self):
        if self.closed or not self.auto.isChecked() or self.app.smoke:
            return
        governor = self.app.resource_governor
        if busy(self.app) or governor.gaming or governor.last_snapshot.throttled or not self.resolved:
            self.daily.start(600_000)
            return
        self.daily.start(86_400_000)
        self.develop("analysis", scheduled=True)

    def _cancel(self):
        self.stop.set()
        self.cancel.setEnabled(False)
        self._status("Завершаю текущую операцию…")

    def _watch(self):
        if self.app._database_restore_in_progress:
            self._cancel()
        while not self.progress.empty():
            timestamp, event = self.progress.get_nowait()
            message = self.timeline.consume(event, timestamp) if self.tracking else event
            if not self.stop.is_set():
                self._status(message)
        if self.tracking:
            self.timeline.tick()

    def _run(self, name, worker, done, *, cpu_args=None, cancellable=False,
             track=None, scheduled=False, cancel_event=None):
        if self.closed or self.running or busy(self.app):
            self._status("Дождись завершения текущей задачи.")
            return
        self.running = self.app.background_development_busy = True
        self._status(name + "…")
        self.stop = cancel_event or threading.Event()
        self.progress = queue.SimpleQueue()
        self.tracking = track is not None
        if self.tracking:
            self.tabs.setTabVisible(self.tabs.indexOf(self.pages["progress"]), True)
            self.timeline.start(track, name)
            if not scheduled:
                self.open_tab("progress")
        self.watch.start()
        self.cancel.setEnabled(True)
        self.cancel.setVisible(cancellable)

        def finish(value, failed=False):
            self.watch.stop()
            self.running = self.app.background_development_busy = False
            if self.closed:
                return
            self._watch()  # A fast response may arrive before the first timer tick.
            if self.tracking:
                self.timeline.finish(cancelled=self.stop.is_set(), error=failed, result=value)
                self.tracking = False
            self.cancel.hide()
            if self.stop.is_set():
                self._status("Операция отменена.")
            elif failed:
                self._error(value)
            else:
                self._status("Готово")
                done(value)

        def failure(exc):
            finish(exc, True)

        if cpu_args is not None:
            self.app.tasks.cpu(name, worker, *cpu_args, on_success=finish, on_error=failure)
        else:
            stop, put = self.stop.is_set, self.progress.put

            def emit(event):
                if not stop():
                    put((time.monotonic(), event))

            def work():
                if stop():
                    raise InterruptedError()
                return worker(stop, emit)

            self.app.tasks.submit(name, work, finish, failure)

    def start_agent(self, task=None):
        """A chat command must not overwrite a separate unsent workshop draft."""
        if self.closed or self.running or busy(self.app):
            self._status("Дождись завершения текущей задачи.")
            return False
        goal = (self.prompt.toPlainText() if task is None else task).strip()
        if not goal:
            self._status("Опиши, что изменить.")
            self.open_tab("task")
            self.prompt.setFocus()
            return False
        if task is None and self.target.currentData():
            goal = f"{self.target.currentData()} · {goal}"
        if len(goal) > agent_workflow.MAX_GOAL:
            self._status(f"Сократи цель до {agent_workflow.MAX_GOAL} символов, включая имя файла.")
            return False
        if task is not None and not self.prompt.toPlainText().strip():
            self.target.setCurrentIndex(0)
            self.prompt.setPlainText(goal)
        self.agent.reset(goal)
        self.open_tab("agent")

        def ready(plan):
            # Editing the task while the map was built invalidates that plan.
            if self.agent.goal != goal:
                self._status("Задание изменилось. Составь новый план.")
                return
            self.agent.display(plan)
            self._status("План готов. Проверь файлы и карту связей перед запуском.")

        self._run("План агента", lambda stop, emit: agent_workflow.plan(goal, cancelled=stop, progress=emit),
                  ready, cancellable=True)
        return True

    def _execute_agent(self):
        plan = self.agent.plan
        if not plan or self.closed or self.running or busy(self.app):
            return self._status("Проверь план и дождись завершения текущей задачи.")
        files = "\n".join((*plan.modules, *plan.tests))
        if not confirm(self, "Запуск агента",
                       "Передать задачу и фрагменты кода локальной Ollama и сравнить обе версии в Windows Sandbox? "
                       "При сбое тестов возможна одна повторная проверка. "
                       f"Изменения не применяются автоматически.\n\n{files}"):
            return
        if self.agent.plan is not plan:
            return self._status("Составь новый план для изменившегося задания.")
        updates = service.updates_directory(self.app.config)
        request = self.app.ask
        cancel_event = threading.Event()

        def run(stop, emit):
            def ask(messages, attempt):
                if stop():
                    raise InterruptedError()
                return request(messages, development=True, local_only=True, attempt=attempt,
                               cancel_event=cancel_event, progress=emit)

            return agent_workflow.run(plan, updates, ask, emit, cancelled=stop)

        def finish(result):
            if result.get("patch"):
                self._show_patch(result["patch"])
                self._report(result)
            else:
                self._status(result.get("message") or "Нет подтверждённых изменений.")

        self._run("Агент ИШ · " + ", ".join(plan.modules), run, finish, track="background",
                  cancellable=True, cancel_event=cancel_event)

    def develop(self, kind, scheduled=False):
        task = self.prompt.toPlainText().strip()
        if kind == "patch" and not task:
            self._status("Опиши, что изменить.")
            return
        relative = self.resolved
        if not relative:
            if task:
                self._find_target(lambda: self.develop(kind, scheduled=scheduled))
            else:
                self._status("Выбери модуль или опиши задание.")
            return
        if kind == "background" and not confirm(
                self, "Фоновая разработка", f"Подготовить изменения для {relative} и запустить тесты в Windows Sandbox?"):
            return
        updates = service.updates_directory(self.app.config)
        request, verified = self.app.ask, self.verified
        compare = self.compare.isChecked()
        cancel_event = threading.Event()

        def work(stop, emit):
            def ask(messages, attempt):
                if stop():
                    raise InterruptedError()
                result = request(messages, development=True, attempt=attempt, local_only=scheduled,
                                 cancel_event=cancel_event, progress=emit)
                if stop():
                    raise InterruptedError()
                return result

            if kind == "analysis":
                return service.analyze(relative, "" if scheduled else task, updates, ask, emit)
            if kind == "background":
                try:
                    result = run_background_development(
                        project_dir(), relative, updates, ask, version=APP_VERSION, development_goal=task,
                        compare_performance=compare, cancelled=stop, progress=emit)
                except Exception as exc:
                    if not stop():
                        service.record_failure(updates, relative, exc)
                    raise
                if result.get("bundle_path") and not stop():
                    result["patch"] = service.read_patch(Path(result["bundle_path"]) / "changes.patch")
                    result["measured_benefit"] = service.record_outcome(updates, result["patch"], result)
                return result
            return service.generate_patch(relative, task, updates, ask, emit, verified)

        def done(result):
            if kind == "analysis":
                self._analysis(relative, result, scheduled)
            elif kind == "background":
                if result.get("patch"):
                    self._show_patch(result["patch"])
                    self._report(result)
                else:
                    self._status(result.get("message") or "Нет подтверждённых предложений.")
            else:
                self._show_patch(result)

        operation = {"analysis": "Анализ", "patch": "Подготовка изменений", "background": "Фоновая разработка"}
        self._run(f"{operation[kind]} · {relative}", work, done, cancellable=True,
                  track=kind, scheduled=scheduled, cancel_event=cancel_event)

    def _analysis(self, relative, findings, scheduled):
        rows = []
        for item in findings:
            location = f"{relative} · строки {item['verified_line_start']}–{item['verified_line_end']}"
            detail = (f"{location}\n{item['problem']}\n{item['failure_scenario']}\n\n"
                      f"Сейчас\n{item['current']}\n\nПредложено\n{item['proposed']}\n\n"
                      f"{item['benefit']}\nПроверка\n{item['test_strategy']}")
            rows.append(service.Entry(item["title"], detail, relative, detail, verified=item))
        self.analysis_rows = rows
        if not scheduled:
            self.open_tab("review")
            self.section.setCurrentText("Анализ ИИ")
        if self.section.currentText() == "Анализ ИИ":
            self._rows(rows)
        self._status(f"{relative} · подтверждено предложений {len(rows)}" if rows else
                     f"{relative} · подтверждённых проблем не найдено.")

    def inspect(self):
        section = self.section.currentText()
        if section == "Анализ ИИ":
            self.develop("analysis")
            return
        updates = service.updates_directory(self.app.config)
        relative = self.resolved

        def done(rows):
            if self.section.currentText() == section:
                self._rows(rows)
                self._status(f"{section} · записей {len(rows)}")

        self._run("Обзор проекта · " + section, service.inspect_project, done, cpu_args=(section, updates, relative))

    def _rows(self, entries):
        self.entries = entries
        self.model.setStringList([entry.title for entry in entries])
        self.listing.setCurrentIndex(self.model.index(0))
        self._selected()

    def _entry(self):
        idx = self.listing.currentIndex()
        if idx.isValid() and 0 <= idx.row() < len(self.entries):
            return self.entries[idx.row()]

    def _selected(self):
        entry = self._entry()
        self.detail.setPlainText(entry.detail if entry else "Нет записей. Нажми «Обновить», чтобы выполнить проверку.")
        self.action.setVisible(bool(entry and (entry.module or entry.undo or entry.patch)))
        if entry:
            self.action.setText("Откатить" if entry.undo else "Открыть diff" if entry.patch else "В задание")

    def _use_entry(self):
        entry = self._entry()
        if not entry:
            return
        if entry.patch:
            self._load_patch(entry.patch)
        elif entry.undo:
            if confirm(self, "Откат", f"Восстановить все файлы этой записи и убрать добавленные ею файлы?\n{entry.title}"):
                self._run("Откат", lambda *_: rollback_change(project_dir(), entry.undo), self._changed_files)
        elif entry.module:
            index = self.target.findData(entry.module)
            if index < 0:
                return self._status("Модуль недоступен. Проверь список файлов проекта.")
            self.target.setCurrentIndex(index)
            if entry.task:
                self.prompt.setPlainText(entry.task)
            self.verified = entry.verified
            self.open_tab("task")
            self.prompt.setFocus()

    def _changed_files(self, backup):
        self.agent.reset()
        self.verified = None
        self._show_patch("")
        self.analysis_rows.clear()
        self._rows([])
        self._status(f"Исходники обновлены. Резервная копия · {backup}")

    def _open_patch(self):
        updates = service.updates_directory(self.app.config)
        path, _ = QFileDialog.getOpenFileName(self, "Открыть diff", str(updates), "Изменения (*.patch *.diff)")
        if path:
            self._load_patch(Path(path))

    def _load_patch(self, path):
        self._run("Проверка diff", lambda *_: service.read_patch(path), self._show_patch)

    def _show_patch(self, patch):
        # QPlainTextEdit converts paragraph separators and nonbreaking spaces in toPlainText().
        # Keep the original validated patch, including whitespace, through save, test and delivery.
        self.patch_text = patch
        self.patch.setPlainText(patch)
        self.before_after.setEnabled(bool(patch))
        self.report.setPlainText(service.assess_patch(patch) if patch else "")
        self.preview.setCurrentWidget(self.patch)
        self.open_tab("changes")
        if patch:
            self._status("Изменения готовы для просмотра и проверки.")

    def _report(self, result):
        self.report.setPlainText(_report_text(result))
        self.open_tab("changes")
        self.preview.setCurrentWidget(self.report)
        self._status("Проверка пройдена." if result.get("passed") else "Проверка не пройдена. Подробности в отчёте.")

    def _current_patch(self):
        if self.running:
            self._status("Дождись завершения текущей задачи.")
            return ""
        if not self.patch_text:
            self._status("Подготовь или открой diff на вкладке «Изменения».")
        return self.patch_text

    def _compare(self):
        patch = self._current_patch()
        if patch:
            open_comparison(self, self.app.tasks, patch)

    def _export(self):
        patch = self._current_patch()
        if patch:
            updates = service.updates_directory(self.app.config)
            self._run("Сохранение diff", lambda *_: service.export_patch(updates, patch),
                      lambda path: self._status(f"Diff сохранён · {path}"))

    def _save_bundle(self):
        patch = self._current_patch()
        if patch:
            updates = service.updates_directory(self.app.config)
            title = self._title(patch)
            self._run("Сохранение пакета", lambda *_: service.save_bundle(updates, patch, title),
                      lambda path: self._status(f"Пакет сохранён · {path}"))

    @staticmethod
    def _title(patch):
        return "Изменения ISH · " + ", ".join(service.split_multi_file_unified_diff(patch))[:150]

    def _test(self):
        patch = self._current_patch()
        if not patch:
            return
        updates = service.updates_directory(self.app.config)
        compare = self.compare.isChecked()
        title = self._title(patch)
        if not confirm(self, "Windows Sandbox", f"Сохранить текущий пакет и проверить его в песочнице?\n{title}"):
            return

        def run(stop, emit):
            if stop():
                raise InterruptedError()
            bundle = service.save_bundle(updates, patch, title)
            if stop():
                raise InterruptedError()
            emit("Запускаю тесты в Windows Sandbox…")
            result = test_change_bundle(bundle, project_dir(), compare_performance=compare, cancelled=stop)
            if not stop():
                emit("Оценщик · сверяю результаты проверки")
                result["measured_benefit"] = service.record_outcome(updates, patch, result)
            return result

        self._run("Тестирование пакета", run, self._report, cancellable=True, track="test")

    def _sandbox(self, install=False):
        if install and not confirm(self, "Включение Windows Sandbox",
                                   "Потребуется подтверждение администратора Windows. После установки "
                                   "может понадобиться перезагрузка компьютера. Продолжить?"):
            return
        operation = service.install_sandbox if install else get_windows_sandbox_status

        def show(result):
            message = result.get("reason") or "Нет сведений о состоянии Windows Sandbox."
            self._status(message)
            self.report.setPlainText(message)
            self.preview.setCurrentWidget(self.report)

        self._run("Windows Sandbox", lambda *_: operation(), show)

    def _apply(self):
        patch = self._current_patch()
        if not patch:
            return
        paths = "\n".join(service.split_multi_file_unified_diff(patch))
        updates = service.updates_directory(self.app.config)
        if confirm(self, "Применить изменения",
                   f"Применить проверенный пакет к исходникам в {project_dir()}?\n\n{paths}\n\n"
                   "Будет сохранена общая резервная копия. При сбое записи или проверки "
                   "ИШ откатит пакет, сохранив сторонние изменения."):
            self._run("Применение diff", lambda *_: service.apply_verified(updates, patch), self._changed_files)

    def _publish(self):
        patch = self._current_patch()
        if not patch or not self._save_github():
            return
        config = self.app.config
        if config.get("offline_mode"):
            return self._status("Отправка на GitHub отключена в автономном режиме.")
        token = unprotect_github_pr_token(config)
        if not token:
            return self._status("Сначала укажи токен GitHub.")
        repo, base = config["github_pr_repo"], config["github_pr_base"]
        updates, title = service.updates_directory(config), self._title(patch)
        paths = "\n".join(service.split_multi_file_unified_diff(patch))
        if not confirm(self, "Создать Draft PR",
                       f"Отправить файлы после сверки отчёта Sandbox в {repo}?\n"
                       f"Будет создана новая ветка с черновиком PR в {base}.\n\n{paths}"):
            return

        def publish(stop, emit):
            bundle = service.tested_bundle(updates, patch)
            if stop():
                raise InterruptedError()
            return create_draft_pull_request_from_bundle(repo, token, base, bundle["root"], title=title)

        self._run("Отправка на GitHub", publish, lambda result: self._status("Создан Draft PR · " + result["url"]))

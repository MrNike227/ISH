"""Read-only plan and local import map for the self-development agent."""
from __future__ import annotations

from PySide6.QtWidgets import (
    QHeaderView, QPlainTextEdit, QSizePolicy, QTabWidget, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget,
)

from qt_autonomy import button, note, row


class CompactTabs(QTabWidget):
    """Let the outer scroll area account for a short but usable preview."""

    def sizeHint(self):
        hint = super().sizeHint()
        hint.setHeight(self.minimumHeight())
        return hint


class AgentPage(QWidget):
    """Show the exact scope confirmed by the user, without another task editor."""

    def __init__(self, back, execute):
        super().__init__()
        self.plan = None
        layout = QVBoxLayout(self)
        self.tabs = CompactTabs()
        self.tabs.setMinimumHeight(155)
        self.tabs.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.summary = QPlainTextEdit()
        self.summary.setReadOnly(True)
        self.summary.setPlaceholderText(
            "Опиши цель на вкладке «Задание» и нажми «План агента». "
            "Можно указать до трёх связанных модулей или имена функций.\n\n"
            "Например, «Исправь медленную загрузку программы»."
        )
        self.tree = QTreeWidget()
        self.tree.setUniformRowHeights(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setHeaderLabels(["Модули и тесты", "Назначение"])
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(0, QHeaderView.Stretch)
        self.tree.header().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.tree.setAccessibleName("Карта прямых импортов")
        self.tabs.addTab(self.summary, "План")
        self.tabs.addTab(self.tree, "Карта связей")
        layout.addWidget(self.tabs, 1)
        self.info = note("Локальная Ollama и тесты запускаются после подтверждения.")
        layout.addWidget(self.info)
        self.run = button("Запустить в Sandbox", execute, primary=True)
        row(layout, button("К заданию", back), None, self.run)
        self.reset()

    def reset(self, goal=""):
        self.goal = goal
        self.plan = None
        self.summary.setPlainText(goal)
        self.tree.clear()
        self.tabs.setTabText(1, "Карта связей")
        self.tabs.setTabEnabled(1, False)
        self.tabs.setCurrentIndex(0)
        self.run.setEnabled(False)

    def display(self, plan):
        self.reset(plan.goal)
        self.plan = plan
        self.summary.setPlainText(f"{plan.goal}\n\n{plan.summary}")
        edges = [link.partition(" → ") for link in plan.links]
        for module, test in zip(plan.modules, plan.tests):
            root = QTreeWidgetItem(self.tree, [module, "Изменение"])
            root.setToolTip(0, module)
            check = QTreeWidgetItem(root, [test, "Проверка"])
            check.setToolTip(0, test)
            for label, files in (
                ("Импортирует", [b for a, _, b in edges if a == module]),
                ("Используется в", [a for a, _, b in edges if b == module]),
            ):
                if not files:
                    continue
                group = QTreeWidgetItem(root, [f"{label} · {len(files)}", ""])
                for path in files:
                    kind = "Изменение" if path in plan.modules else "Для справки"
                    leaf = QTreeWidgetItem(group, [path, kind])
                    leaf.setToolTip(0, path)
                group.setExpanded(len(files) <= 5)
            root.setExpanded(True)
        self.tabs.setTabText(1, f"Карта связей · {len(plan.links)}")
        self.tabs.setTabEnabled(1, True)
        self.run.setEnabled(True)

"""One palette for native controls, popups, editors and model/view delegates."""
from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt, QTimer
from PySide6.QtWidgets import QComboBox, QWidget
from PySide6.QtGui import QColor, QFont, QFontDatabase, QPalette


class ComboPopups(QObject):
    """Fit the transient list to the owner, even in a small, unmaximized window."""

    def eventFilter(self, obj, event):
        if (event.type() == QEvent.Show and isinstance(obj, QWidget)
                and obj.windowType() == Qt.Popup and isinstance(obj.parentWidget(), QComboBox)):
            combo = obj.parentWidget()
            self.fit(combo, obj)
            # Some platforms finalize native popup placement during show().
            QTimer.singleShot(0, obj, lambda: self.fit(combo, obj) if obj.isVisible() else None)
        return False

    @staticmethod
    def fit(combo, popup):
        owner = combo.window()
        bounds = QRect(owner.mapToGlobal(QPoint()), owner.size())
        screen = combo.screen()
        if screen is not None:
            bounds = bounds.intersected(screen.availableGeometry())
        bounds.adjust(4, 4, -4, -4)
        if bounds.isEmpty():
            return
        view = combo.view()
        anchor = QRect(combo.mapToGlobal(QPoint()), combo.size())
        row = max(1, view.sizeHintForRow(max(0, combo.currentIndex())))
        frame = max(2, popup.height() - view.viewport().height())
        desired = min(popup.height(), row * min(9, combo.maxVisibleItems()) + frame)
        above = anchor.top() - bounds.top()
        below = bounds.bottom() - anchor.bottom()
        down = below >= desired or below >= above
        height = min(desired, below if down else above, bounds.height())
        if height > frame + row:
            height -= (height - frame) % row
        width = min(max(combo.width(), popup.width()), bounds.width())
        x = max(bounds.left(), min(anchor.x(), bounds.right() + 1 - width))
        y = anchor.bottom() + 1 if down else anchor.top() - height
        y = max(bounds.top(), min(y, bounds.bottom() + 1 - height))
        popup.setGeometry(x, y, width, max(1, height))
        if view.currentIndex().isValid():
            view.scrollTo(view.currentIndex())


def apply_style(app, config):
    if not hasattr(app, "_ish_combo_popups"):
        app._ish_combo_popups = ComboPopups(app)
        app.installEventFilter(app._ish_combo_popups)
    dark = config.get("theme") != "Светлая"
    bg, panel, field, edge, fg, quiet, hover, selected, accent = (
        ("#101319", "#191e29", "#111620", "#303849", "#edf1fa", "#a4b0c6", "#2a3346", "#342c50", "#c5afff")
        if dark else
        ("#f5f6fb", "#ffffff", "#ffffff", "#d4d9e6", "#1a2032", "#525f78", "#eceffa", "#eae3ff", "#5937ba")
    )
    palette = QPalette()
    for role, value in {
        "Window": bg, "WindowText": fg, "ButtonText": fg, "Button": panel,
        "Base": field, "AlternateBase": panel, "Text": fg, "Highlight": "#6851bb",
        "HighlightedText": "#ffffff", "PlaceholderText": quiet, "ToolTipBase": panel,
        "ToolTipText": fg, "Link": accent, "LinkVisited": accent, "Mid": edge,
    }.items():
        palette.setColor(getattr(QPalette.ColorRole, role), QColor(value))
    for role in (QPalette.ButtonText, QPalette.Text, QPalette.WindowText):
        palette.setColor(QPalette.Disabled, role, QColor("#737d92" if dark else "#8490a7"))
    app.setPalette(palette)
    family = config.get("font_family") or "Segoe UI"
    if family not in QFontDatabase.families():
        family = QFontDatabase.systemFont(QFontDatabase.GeneralFont).family()
    size = int(config.get("font_size", 12))
    app.setFont(QFont(family, size))
    app.setStyleSheet(f"""
        QToolTip, QMenu {{ background: {panel}; color: {fg}; border: 1px solid {edge}; padding: 5px; }}
        QMenu::item {{ padding: 6px 16px; border-radius: 4px; }}
        QMenu::item:selected {{ background: {selected}; color: {accent}; }}
        QFrame[role=panel] {{ background: {panel}; border-radius: 9px; border: 1px solid {edge}; }}
        QFrame#header, QFrame#status {{ background: {panel}; }}
        QFrame#header {{ border-bottom: 1px solid {edge}; }}
        QFrame#status {{ border-top: 1px solid {edge}; }}
        QLabel[role=title] {{ font-size: {size+5}pt; font-weight: 650; }}
        QLabel[role=muted] {{ color: {quiet}; }}
        QLabel[role=value] {{ font-size: {size+4}pt; font-weight: 600; color: {accent}; }}
        QLabel#brand {{ font-weight: 800; font-size: 15pt; }}
        QLabel#version {{ font-size: 10pt; color: {quiet}; }}
        QPushButton, QToolButton {{
            background: {panel}; border: 1px solid {edge}; border-radius: 6px; padding: 6px 10px;
        }}
        QPushButton:hover, QToolButton:hover {{ background: {hover}; }}
        QPushButton:pressed, QToolButton:pressed {{ background: {selected}; }}
        QPushButton[role=primary] {{ background: #7051c7; color: white; border-color: #8667d9; font-weight: 600; }}
        QPushButton[role=primary]:hover {{ background: #805fd7; }}
        QPushButton:disabled {{ background: {bg}; color: {quiet}; border-color: {edge}; }}
        QPushButton[role=nav] {{ border: 1px solid transparent; padding: 7px 10px; font-size: 11pt; }}
        QPushButton[role=nav]:checked {{ background: {selected}; color: {accent}; font-weight: 600; }}
        QPushButton#performance {{ padding: 2px 6px; font-size: 10pt; border: 0; color: {accent}; }}
        QToolButton::menu-indicator {{ image: none; }}
        QCheckBox::indicator:unchecked {{ border: 1px solid {quiet}; border-radius: 3px; background: {field}; }}
        QCheckBox::indicator:unchecked:hover {{ border-color: {accent}; }}
        QCheckBox::indicator {{ width: 15px; height: 15px; }}
        QTableView#diskFiles::indicator:unchecked {{ border: 1px solid {quiet}; border-radius: 3px; background: {field}; }}
        QTabBar#diskTabs QToolButton {{ padding: 0px; }}
        QComboBox {{ combobox-popup: 0; }}
        QLineEdit, QComboBox, QSpinBox, QDoubleSpinBox, QDateTimeEdit, QTextEdit, QPlainTextEdit,
        QAbstractItemView {{ background: {field}; border: 1px solid {edge}; border-radius: 6px; padding: 5px; }}
        QLineEdit:focus, QComboBox:focus, QTextEdit:focus, QPlainTextEdit:focus,
        QPushButton:focus, QToolButton:focus {{ border-color: #9673ea; }}
        QAbstractItemView {{ outline: 0; gridline-color: {edge}; selection-background-color: {selected};
                            selection-color: {fg}; }}
        QAbstractItemView::item:hover {{ background: {hover}; }}
        QHeaderView::section {{ background: {panel}; color: {quiet}; padding: 6px; border: 0; }}
        QTabWidget::pane {{ border: 1px solid {edge}; border-radius: 6px; }}
        QTabBar::tab {{ padding: 8px 12px; color: {quiet}; border-bottom: 2px solid transparent; }}
        QTabBar::tab:selected {{ border-color: #926bed; color: {accent}; }}
        QTabBar::tab:hover {{ background: {hover}; }}
        QGroupBox {{ border: 1px solid {edge}; margin-top: 12px; padding-top: 10px; border-radius: 8px; }}
        QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 4px; color: {accent}; }}
        QScrollArea {{ border: 0; }}
        QScrollBar {{ background: transparent; border: 0; }}
        QScrollBar:vertical {{ width: 11px; }}
        QScrollBar:horizontal {{ height: 11px; }}
        QScrollBar::handle {{ background: {edge}; border-radius: 4px; min-height: 28px; min-width: 28px; }}
        QScrollBar::handle:hover {{ background: {quiet}; }}
        QScrollBar::add-line, QScrollBar::sub-line {{ width: 0; height: 0; }}
        QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}
        QSplitter::handle {{ background: {edge}; width: 1px; height: 1px; }}
    """)

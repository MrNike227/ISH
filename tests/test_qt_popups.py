"""Regression for a module selector taller than the main window on Qt Fusion."""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QWidget

from qt_style import apply_style


class ComboPopupTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["ish-popups"])

    def setUp(self):
        self.original = self.app.styleSheet(), self.app.palette(), self.app.font()
        self.owner = QWidget()
        self.owner.setGeometry(80, 120, 600, 465)
        self.owner.show()

    def tearDown(self):
        self.owner.close()
        stylesheet, palette, font = self.original
        self.app.setStyleSheet(stylesheet)
        self.app.setPalette(palette)
        self.app.setFont(font)
        self.app.processEvents()

    def test_scrolling_and_keyboard_with_large_list_at_both_edges(self):
        combo = QComboBox(self.owner)
        combo.addItems([f"module_{n}.py" for n in range(150)])
        combo.show()
        for theme, size in (("Тёмная", 12), ("Светлая", 16)):
            apply_style(self.app, dict(theme=theme, font_size=size))
            for y in (16, 215, 403):
                with self.subTest(theme=theme, y=y):
                    combo.setGeometry(308, y, 286, 42)
                    combo.setCurrentIndex(110)
                    self.app.processEvents()
                    combo.showPopup()
                    self.app.processEvents()
                    view = combo.view()
                    container = view.window()
                    bounds = QRect(self.owner.mapToGlobal(QPoint()), self.owner.size())
                    self.assertTrue(container.isVisible())
                    self.assertTrue(bounds.contains(container.geometry()), (bounds, container.geometry()))
                    self.assertGreater(view.verticalScrollBar().maximum(), 0)
                    self.assertTrue(view.viewport().rect().intersects(view.visualRect(view.currentIndex())))
                    QTest.keyClick(view, Qt.Key_End)
                    QTest.keyClick(view, Qt.Key_Return)
                    self.app.processEvents()
                    self.assertEqual(combo.currentIndex(), 149)
                    self.assertFalse(container.isVisible())

    def test_small_dialog_and_short_list(self):
        apply_style(self.app, {})
        dialog = QDialog(self.owner)
        dialog.setGeometry(125, 160, 340, 210)
        combo = QComboBox(dialog)
        combo.setGeometry(35, 155, 250, 36)
        combo.addItems(["Один", "Два"])
        dialog.show()
        self.app.processEvents()
        combo.showPopup()
        self.app.processEvents()
        rect = combo.view().window().geometry()
        self.assertTrue(QRect(dialog.mapToGlobal(QPoint()), dialog.size()).contains(rect))
        self.assertLess(rect.bottom(), combo.mapToGlobal(QPoint()).y())
        self.assertEqual(combo.view().verticalScrollBar().maximum(), 0)
        combo.hidePopup()
        dialog.close()

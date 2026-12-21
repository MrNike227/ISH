"""Read-only, aligned previews of real validated changes, including new test files."""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QAbstractItemView

from code_edits import make_unified_diff
from qt_comparison import ComparisonDialog, changed_spans, compare_patch, open_comparison


class ComparisonTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve()
        (self.root / "tests").mkdir()
        self.module = "ui_pages_interface.py"
        self.path = self.root / self.module
        self.test = "tests/test_ui_pages_interface.py"
        env = patch.dict(os.environ, APPDATA=str(self.root), MOYA_PROJECT_DIR=str(self.root))
        env.start()
        self.addCleanup(env.stop)

    def sample(self):
        lines = [f"value_{i} = {i}\n" for i in range(120)]
        original = "".join(lines)
        changed = "".join(lines[:4] + ["first = 'один'\n", "second = 'два'\n"] + lines[5:90] + lines[92:])
        self.path.write_bytes(original.replace("\n", "\r\n").encode())
        return make_unified_diff({self.module: original, self.test: None},
                                 {self.module: changed, self.test: "assert True\n"})

    def test_multiple_hunks_new_test_and_windows_line_endings(self):
        diff = self.sample()
        before = self.path.read_bytes()
        files = compare_patch(diff)
        model = files[self.module]
        self.assertEqual((model.removed, model.added), (3, 2))
        self.assertEqual(model.starts, [4, 91])
        self.assertEqual(model.locate(5), (None, 5, True))
        self.assertEqual(model.locate(91), (90, None, True))
        pairs = [model.locate(row) for row in range(model.rows)]
        for side in (0, 1):
            self.assertEqual([pair[side] for pair in pairs if pair[side] is not None],
                             list(range(len(model.lines[side]))))
        for left, right, changed in pairs:
            if not changed:
                self.assertEqual(model.lines[0][left], model.lines[1][right])
        self.assertTrue(files[self.test].created)
        self.assertEqual(files[self.test].locate(0), (None, 0, True))
        self.assertEqual(before, self.path.read_bytes())
        self.assertFalse((self.root / self.test).exists())

    def test_exact_relocation_missing_newline_and_pure_insertion(self):
        self.path.write_bytes(b"# moved\nold = 1")
        diff = make_unified_diff({self.module: "old = 1"}, {self.module: "old = 2\n"})
        model = compare_patch(diff)[self.module]
        self.assertEqual(model.starts, [1])
        self.assertEqual(model.lines[0][1], "old = 1")
        self.assertEqual(model.lines[1][1], "old = 2\n")
        diff = f"--- a/{self.module}\n+++ b/{self.module}\n@@ -1,0 +2 @@\n+added = True\n"
        model = compare_patch(diff)[self.module]
        self.assertEqual(model.locate(1), (None, 1, True))
        self.assertEqual(model.locate(2), (1, 2, False))

    def test_no_preview_for_stale_untrusted_or_oversized_input(self):
        diff = self.sample()
        self.path.write_bytes(b"other = 1\n")
        for invalid in (diff, diff.replace(self.module, "../outside.py"), "x" * (2**21 + 1)):
            with self.assertRaises(ValueError):
                compare_patch(invalid)
        self.assertEqual(self.path.read_bytes(), b"other = 1\n")

    def test_inline_highlights_keep_shared_prefix_and_suffix(self):
        self.assertEqual(changed_spans("x = 12", "x = 134", 0), [(5, 6)])
        self.assertEqual(changed_spans("x = 12", "x = 134", 1), [(5, 7)])
        self.assertEqual(changed_spans("a" * 800 + "bcd", "a" * 800 + "xcd", 1), [(800, 801)])

    def test_dialog_syncs_rows_scroll_and_navigation_in_both_directions(self):
        dialog = ComparisonDialog(None)
        self.addCleanup(dialog.close)
        dialog.resize(780, 480)
        dialog.show()
        dialog.loaded(compare_patch(self.sample()))
        self.app.processEvents()
        left, right = dialog.views
        self.assertEqual(left.editTriggers(), QAbstractItemView.NoEditTriggers)
        self.assertEqual(left.model().headerData(4, Qt.Vertical, Qt.DisplayRole), "−5")
        self.assertEqual(right.model().headerData(5, Qt.Vertical, Qt.DisplayRole), "+6")
        self.assertIsNone(left.model().index(5, 0).data())
        dialog.next.click()
        self.assertEqual(left.currentIndex().row(), 91)
        self.assertEqual(left.verticalScrollBar().value(), right.verticalScrollBar().value())
        right.verticalScrollBar().setValue(12)
        self.assertEqual(left.verticalScrollBar().value(), 12)
        dialog.previous.click()
        self.assertEqual(right.currentIndex().row(), 4)
        dialog.paths.setCurrentText(self.test)
        self.assertFalse(dialog.next.isEnabled())
        self.assertIn("Новый файл", dialog.labels[0].text())
        self.assertEqual(right.model().index(0, 0).data(), "assert True")

    def test_close_cancels_pending_delivery(self):
        tasks = Mock()
        dialog = open_comparison(None, tasks, self.sample())
        self.assertFalse(dialog.files)
        dialog.reject()
        tasks.submit.return_value.cancel.assert_called_once_with()

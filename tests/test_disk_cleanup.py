"""Disk scan and selection contracts. Only synthetic Ollama blobs touch the filesystem."""
import tempfile
import threading
import unittest
from dataclasses import replace
from pathlib import Path, PureWindowsPath
from unittest.mock import Mock, call, patch

import disk_cleanup as cleanup
from disk_inventory import Candidate, Inventory, Scan


def item(name, size=1, kind="temp"):
    return Candidate(kind, name, Path(name), size, "", stamp=object())


class ScanTests(unittest.TestCase):
    def test_section_budgets_reset_but_duplicates_and_counts_span_sections(self):
        progress = Mock()
        scan = Scan("C:", limit=2, max_items=1, progress=progress)
        scan.begin("Первая")
        a, b = item("a"), item("b")
        self.assertTrue(scan.visit(a.path))
        self.assertTrue(scan.add(a))
        self.assertTrue(scan.visit(b.path))
        self.assertFalse(scan.add(b))
        self.assertFalse(scan.visit(b.path))
        self.assertFalse(scan.visit(b.path))
        self.assertEqual(len(scan.notes), 2)
        scan.begin("Вторая")
        progress.assert_called_with("Вторая", 2, 1)
        self.assertTrue(scan.visit(b.path))
        self.assertTrue(scan.add(replace(a, kind="file")))
        self.assertTrue(scan.add(b))
        self.assertEqual(scan.items, [a, b])
        scan.stop.set()
        self.assertFalse(scan.visit(b.path))
        self.assertFalse(scan.add(item("c")))
        self.assertEqual(scan.visited, 3)

    def test_models_count_only_checked_blobs_on_target_drive(self):
        with tempfile.TemporaryDirectory() as root:
            folder = Path(root).absolute()
            blobs = folder / "blobs"
            blobs.mkdir()
            (blobs / "sha256-a").write_bytes(b"abc")
            (blobs / "sha256-b").write_bytes(b"defg")
            (blobs / "sha256-denied").write_bytes(b"excluded")
            (blobs / "other").write_bytes(b"excluded")

            def check(path, *, directory=True):
                self.assertEqual(path == blobs, directory)
                if path.name == "sha256-denied":
                    raise PermissionError()
                return path.stat()

            with patch.object(cleanup.ollama_storage, "source_folder", return_value=folder), \
                    patch.object(cleanup.disk_temporary, "check_path", side_effect=check) as check_path:
                scan = Scan("Z:" if folder.drive.upper() != "Z:" else "Y:")
                cleanup._models(scan, {})
                check_path.assert_not_called()
                scan.drive = folder.drive.upper()
                cleanup._models(scan, {})
                model, = scan.items
                self.assertEqual((model.kind, model.action, model.size), ("program", "ollama", 7))
                self.assertEqual((scan.visited, scan.skipped), (4, 1))
                limited = Scan("C:", limit=1)
                limited.drive = scan.drive
                cleanup._models(limited, {})
                self.assertFalse(limited.items)
                self.assertTrue(limited.notes)


class CleanupTests(unittest.TestCase):
    def setUp(self):
        self.stop, self.progress = threading.Event(), Mock()
        self.config = {"test": 123}
        self.start(patch.object(cleanup, "WINDOWS", True))
        self.start(patch("disk_inventory.system_drive", return_value="C:"))
        self.start(patch.object(cleanup, "system_drive", return_value="C:"))
        self.start(patch.object(cleanup, "_space", return_value=(1000, 400)))
        self.temp = self.start(patch.object(cleanup.disk_temporary, "scan"))
        self.models = self.start(patch.object(cleanup, "_models"))
        self.programs = self.start(patch.object(cleanup.disk_programs, "scan"))
        self.personal = self.start(patch.object(cleanup.disk_personal, "scan"))
        self.remove = self.start(patch.object(cleanup.disk_temporary, "remove"))
        self.move = self.start(patch.object(cleanup.disk_personal, "move"))

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def test_inspection_groups_and_sorts_even_when_one_source_is_unavailable(self):
        a, b, c = item("z", 10), item("a", 10), item("b", 20)
        document = item("note", 9, "file")
        program = item("app", None, "program")

        def collect(scan, config):
            self.assertIs(config, self.config)
            for candidate in (a, b, c):
                scan.visit(candidate.path)
                scan.add(candidate)
            scan.skip(2)

        self.temp.side_effect = collect
        self.models.side_effect = OSError("private path")
        self.programs.side_effect = lambda scan, config: scan.add(program)
        self.personal.side_effect = lambda scan, config: scan.add(document)
        result = cleanup.inspect_disk(self.config, self.stop, self.progress)
        self.assertEqual(result.items, (document, program, c, b, a))
        self.assertEqual((result.drive, result.total, result.free), ("C:", 1000, 400))
        self.assertEqual((result.visited, result.skipped), (3, 2))
        note, = result.notes
        self.assertIn("Ollama", note)
        self.assertNotIn("private path", note)

    def test_cancelled_inspection_never_returns_a_partial_preview(self):
        self.temp.side_effect = lambda scan, config: scan.stop.set()
        with self.assertRaises(InterruptedError):
            cleanup.inspect_disk({}, self.stop)
        self.models.assert_not_called()
        self.stop.clear()
        self.temp.side_effect = None
        self.personal.side_effect = InterruptedError()
        with self.assertRaises(InterruptedError):
            cleanup.inspect_disk({}, self.stop)

    def test_selection_rejected_before_first_action(self):
        a, doc, app = item("a"), item("doc", 10, "file"), item("app", 50, "program")
        preview = Inventory("C:", (a, doc, app), 1000, 300, 3, 0, ())
        for selected, folder in (
            ([], None), ([a, a], None), ([a, item("foreign")], None), ([replace(a)], None),
            ([doc], None), ([app], None), ([a], PureWindowsPath(r"D:\synthetic")), ([doc], Path("relative")),
        ):
            with self.subTest(selected=selected, folder=folder), self.assertRaises(ValueError):
                cleanup.apply_selection(preview, selected, {}, self.stop, self.progress, folder=folder)
        for malformed in (replace(a, stamp=None), replace(a, path=None), replace(a, size=-1),
                          replace(a, size=None), replace(a, size=True)):
            with self.assertRaises(ValueError):
                cleanup.apply_selection(replace(preview, items=(malformed,)), [malformed], {}, self.stop, self.progress)
        with self.assertRaises(ValueError):
            cleanup.apply_selection(replace(preview, drive="D:"), [a], {}, self.stop, self.progress)
        with patch.object(cleanup, "WINDOWS", False):
            with self.assertRaises(ValueError):
                cleanup.apply_selection(preview, [a], {}, self.stop, self.progress)
            with self.assertRaises(OSError):
                cleanup.inspect_disk({}, self.stop)
        self.remove.assert_not_called()
        self.move.assert_not_called()

    def test_cleanup_keeps_failed_and_unselected_rows_and_refreshes_space(self):
        a, b, c, d = (item(str(i), i) for i in range(1, 5))
        preview = Inventory("C:", (a, b, c, d), 1000, 300, 4, 0, ())
        self.remove.side_effect = [None, PermissionError("locked"), None]
        result = cleanup.apply_selection(preview, [a, b, c], self.config, self.stop, self.progress)
        self.assertEqual(self.remove.call_args_list, [call(row, self.config) for row in (a, b, c)])
        self.assertEqual((result.completed, result.size, result.skipped, result.cancelled), (2, 4, 1, False))
        self.assertEqual(result.inventory, replace(preview, items=(b, d), free=400))
        self.assertIn("locked", result.details)
        self.move.assert_not_called()

    def test_interrupted_move_retains_unfinished_rows_without_counting_them_as_failures(self):
        a, b, c = (item(str(i), i, "file") for i in range(1, 4))
        preview = Inventory("C:", (a, b, c), 1000, 300, 3, 0, ())
        folder = PureWindowsPath(r"D:\synthetic")
        self.move.side_effect = [folder / a.name, InterruptedError()]
        result = cleanup.apply_selection(preview, preview.items, self.config, self.stop, self.progress, folder=folder)
        self.assertEqual(self.move.call_args_list, [call(row, folder, self.config, self.stop.is_set) for row in (a, b)])
        self.assertTrue(self.stop.is_set())
        self.assertEqual((result.completed, result.size, result.skipped, result.cancelled), (1, 1, 0, True))
        self.assertEqual(result.inventory.items, (b, c))
        self.remove.assert_not_called()

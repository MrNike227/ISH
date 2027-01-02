"""Cleanup and handle tests use private, disposable directories only."""
import ctypes
import os
import stat
import tempfile
import time
import unittest
from dataclasses import replace
from pathlib import Path, PureWindowsPath
from unittest.mock import Mock, patch

import disk_temporary as temp
from disk_inventory import Scan


class TemporaryRootsTests(unittest.TestCase):
    def roots(self, container, *, profile=r"C:\Users\User", local=None, actual=None):
        profile = PureWindowsPath(profile)
        local = PureWindowsPath(local) if local else profile / "AppData" / "Local"
        known = {0x28: profile, 0x1C: local, 0x24: PureWindowsPath("C:/Windows"),
                 0x26: PureWindowsPath("C:/Program Files"), 0x23: PureWindowsPath("C:/ProgramData")}
        actual = actual or container
        env = {"MOYA_CONTAINER_ROOT": actual, "MOYA_TEMP_ROOT": str(PureWindowsPath(actual) / "Temp"),
               "TEMP": "C:/Windows/Temp", "TMP": "C:/Users/Other/Downloads"}
        with (patch.object(temp, "Path", PureWindowsPath), patch.object(temp, "WINDOWS", True),
              patch.object(temp, "_known_folder", side_effect=known.__getitem__),
              patch.object(temp, "system_drive", return_value="C:"), patch.dict(os.environ, env)):
            return set(temp._roots({"install_root_dir": container}))

    def test_only_local_profile_and_runtime_container_on_system_drive(self):
        local = PureWindowsPath("C:/Users/User/AppData/Local/Temp")
        self.assertEqual(self.roots("C:/ISH"), {local, PureWindowsPath("C:/ISH/Temp")})
        self.assertEqual(self.roots("C:/ISH", actual="C:/Other"), {local})
        self.assertEqual(self.roots("D:/ISH", profile="D:/Users/User"), set())
        self.assertEqual(self.roots("D:/ISH", local="C:/Redirected"), set())
        for unsafe in ("C:/", "C:/Windows", "C:/ProgramData/App", "C:/Program Files/ISH",
                       "C:/Users/Other/ISH", "C:/Users/User", "C:/ISH/../Windows", "D:/ISH"):
            with self.subTest(container=unsafe):
                self.assertEqual(self.roots(unsafe), {local})

    def test_junction_rejected_before_visiting_child(self):
        class Folder(PureWindowsPath):
            def lstat(self):
                return Mock(st_mode=stat.S_IFDIR, st_file_attributes=0)

        link = Folder("C:/Users/User/AppData/Local")
        with (patch.object(temp, "Path", Folder), patch.object(temp, "WINDOWS", True),
              patch.object(temp, "_attributes", create=True) as attributes):
            attributes.side_effect = lambda path: stat.FILE_ATTRIBUTE_REPARSE_POINT if path == str(link) else 0
            with self.assertRaises(ValueError):
                temp.check_path(link / "Temp")
            self.assertEqual(attributes.call_args.args, (str(link),))

    def test_wrong_owner_rejected_and_security_descriptor_released(self):
        def security_info(handle, kind, requested, owner, group, dacl, sacl, descriptor):
            ctypes.cast(owner, ctypes.POINTER(ctypes.c_void_p))[0] = 123
            return 0

        with (patch.object(temp, "_owner", create=True, side_effect=security_info),
              patch.object(temp, "_token", create=True, return_value=True),
              patch.object(temp, "_equal", create=True, return_value=False),
              patch.object(temp, "_free", create=True) as release):
            with self.assertRaises(ValueError):
                temp._owned(456)
            release.assert_called_once()


class TemporaryFilesTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        roots = patch.object(temp, "_roots", return_value={self.root: "Проверка"})
        self.roots = roots.start()
        self.addCleanup(roots.stop)
        self.future = time.time_ns() + 2 * temp.MIN_AGE_NS

    def write(self, name="scratch.tmp"):
        path = self.root / name
        path.write_bytes(b"test")
        return path

    def preview(self, **options):
        scan = Scan(**options)
        with patch.object(temp.time, "time_ns", return_value=self.future):
            temp.scan(scan, {})
        return scan

    def test_preview_only_flat_old_temp_files(self):
        keep = ("setup123.tmp", "install.tmp", "update.tmp", "foo.msi.temp", "lib.dll.tmp",
                ".hidden.tmp", "~partial.tmp", "cache.tmp", "backup.tmp", "test.tmp.txt", "a.txt")
        for path in keep:
            self.write(path)
        (self.root / "work.tmp").mkdir()
        self.write("work.tmp/nested.tmp")
        before = {self.write("one.tmp"), self.write("two.TEMP")}
        scan = self.preview()
        self.assertEqual({item.path for item in scan.items}, before)
        for item in scan.items:
            self.assertEqual((item.kind, item.size), ("temp", 4))
            self.assertIn("без корзины", item.detail)
            self.assertEqual(item.path.read_bytes(), b"test")
        self.assertEqual(len(list(self.root.iterdir())), len(keep) + 3)

    def test_recent_creation_change_and_modification_stay_protected(self):
        path = self.write()
        os.utime(path, (time.time() - 10 * 86400,) * 2)
        scan = Scan()
        temp.scan(scan, {})
        self.assertFalse(scan.items)  # freshly created copy with an old last-write time
        old = temp.FileStamp(4, 1, 1, 1, 1, 1)
        self.assertTrue(temp._old(old, 1 + temp.MIN_AGE_NS))
        for field in ("ctime_ns", "mtime_ns", "changed_ns"):
            self.assertFalse(temp._old(replace(old, **{field: 2}), 1 + temp.MIN_AGE_NS))

    def test_skip_installer_packages_with_random_temporary_names(self):
        source = Mock()
        for header in (b"MZ", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", b"MSCF", b"PK\x03\x04"):
            source.stamp.size = len(header)
            source.read.return_value = header
            with self.assertRaises(ValueError):
                temp._check_scratch_header(source)

    def test_skip_busy_and_untrusted_files_and_respect_budget(self):
        self.write()
        self.write("other.tmp")
        with patch.object(temp, "snapshot", side_effect=PermissionError):
            scan = self.preview()
            self.assertEqual((scan.items, scan.skipped), ([], 2))
        scan = self.preview(limit=1)
        self.assertEqual((len(scan.items), scan.visited), (1, 1))
        self.assertTrue(scan.notes)
        scan = Scan()
        scan.stop.set()
        temp.scan(scan, {})
        self.assertEqual(scan.visited, 0)

    def test_hardlink_and_path_traversal_refused(self):
        original = self.write()
        os.link(original, self.root / "alias.temp")
        self.assertFalse(self.preview().items)
        with self.assertRaises(ValueError):
            temp.check_path(self.root / ".." / self.root.name)

    def test_symlinks_refused_even_inside_root(self):
        original = self.write("unrelated.txt")
        try:
            (self.root / "alias.tmp").symlink_to(original)
            folder = self.root / "subfolder"
            folder.mkdir()
            (self.root / "alias").symlink_to(folder, target_is_directory=True)
        except OSError:
            self.skipTest("Creating symlinks requires a Windows privilege")
        self.write("subfolder/nested.tmp")
        self.assertFalse(self.preview().items)
        for path in (self.root / "alias.tmp", self.root / "alias/nested.tmp"):
            with self.assertRaises(ValueError):
                temp.snapshot(path)

    def test_revalidate_selection_and_roots_before_open(self):
        self.write()
        item, = self.preview().items
        invalid = [None, replace(item, kind="file"), replace(item, name="different.tmp"),
                   replace(item, size=1), replace(item, stamp=None),
                   replace(item, path=self.root / "other" / item.name),
                   replace(item, name="setup.tmp", path=self.root / "setup.tmp")]
        with patch.object(temp, "exclusive_file") as open_file:
            for forged in invalid:
                with self.assertRaises(ValueError):
                    temp.remove(forged, {})
            self.roots.return_value = {}
            with self.assertRaises(ValueError):
                temp.remove(item, {})
            open_file.assert_not_called()

    def test_selected_identity_checked_again_while_exclusively_open(self):
        self.write()
        item, = self.preview().items
        with (patch.object(temp, "WINDOWS", True), patch.object(temp, "check_path"),
              patch.object(temp, "_open", create=True, return_value=123) as opened,
              patch.object(temp, "_close", create=True) as close,
              patch.object(temp._ExclusiveFile, "read", return_value=b"test"),
              patch.object(temp, "_set_info", create=True, return_value=True) as delete,
              patch.object(temp, "check_handle", return_value=item.stamp) as check):
            with self.assertRaises(ValueError):  # age no longer valid
                temp.remove(item, {})
            with patch.object(temp.time, "time_ns", return_value=self.future):
                for field in ("size", "mtime_ns", "ctime_ns", "changed_ns", "dev", "ino"):
                    changed = replace(item.stamp, **{field: getattr(item.stamp, field) + 1})
                    for responses in ([changed], [item.stamp, changed]):
                        check.side_effect = responses
                        with self.assertRaises(ValueError):
                            temp.remove(item, {})
                delete.assert_not_called()
                check.side_effect = None
                temp.remove(item, {})
            self.assertEqual(opened.call_count, close.call_count)
            self.assertEqual(opened.call_args.args[2], 0)  # no sharing
            delete.assert_called_once()
            self.assertEqual(delete.call_args.args[:2], (123, 4))
        self.assertTrue(item.path.exists())

    @unittest.skipIf(os.name == "nt", "Non-Windows guard")
    def test_no_mutating_fallback_outside_windows(self):
        path = self.write()
        item, = self.preview().items
        with self.assertRaises(OSError):
            temp.remove(item, {})
        self.assertTrue(path.exists())

    @unittest.skipUnless(os.name == "nt", "Native handles require Windows")
    def test_windows_lock_ads_replacement_and_selected_deletion(self):
        path = self.write()
        item, = self.preview().items
        with path.open("rb"):
            self.assertFalse(self.preview().items)
        path.write_bytes(b"updated")
        with patch.object(temp.time, "time_ns", return_value=self.future):
            with self.assertRaises(ValueError):
                temp.remove(item, {})
        other = self.write("other.tmp")
        Path(str(other) + ":extra").write_bytes(b"alternate data")
        self.write("random.tmp").write_bytes(b"MZinstaller")
        selected, = self.preview().items
        self.assertEqual(selected.path, path)
        with temp.exclusive_file(path, selected.stamp) as source:
            self.assertEqual(source.read(100), b"updated")
        with patch.object(temp.time, "time_ns", return_value=self.future):
            temp.remove(selected, {})
        self.assertFalse(path.exists())
        self.assertEqual(other.read_bytes(), b"test")


if __name__ == "__main__":
    unittest.main()

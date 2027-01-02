"""Use only our private fixture tree. No system profiles or other drives are scanned."""
import os
import stat
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import patch

import disk_personal as personal
from disk_inventory import Scan


def running():
    return False


class WindowsRoots(unittest.TestCase):
    def test_only_local_standard_folders_on_the_requested_drive(self):
        self.assertEqual(personal.MIN_BYTES, 100 * 1024**2)
        profile = PureWindowsPath("C:/Users/Test")
        known = {guid: profile / folder for folder, (_, guid) in personal._FOLDERS.items()}
        known[personal._PROFILE] = profile
        known[personal._FOLDERS["Pictures"][1]] = profile / "OneDrive" / "Pictures"
        known[personal._FOLDERS["Desktop"][1]] = PureWindowsPath("D:/Desktop")
        with patch.object(personal, "WINDOWS", True), patch.object(personal, "_fixed", return_value=True), \
                patch.object(personal, "_known", side_effect=known.__getitem__):
            self.assertEqual(set(personal._roots("C:")), {profile / name for name in
                             ("Downloads", "Documents", "Music", "Videos")})
            self.assertFalse(personal._roots("D:"))


class Fixture(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root, self.target = self.base / "Videos", self.base / "Archive"
        self.root.mkdir()
        self.target.mkdir()
        # A temporary fixture may itself be below AppData/Temp. Check everything within it.
        real_check = personal._check_node
        self.override("_check_node", lambda part: real_check(part) if self.base in part.parents else None)
        self.override("_protected_paths", lambda config: ())
        self.override("_roots", lambda drive: {self.root: "Видео"})
        self.override("_fixed", lambda path: True)
        self.override("system_drive", lambda: "Y:" if self.target.drive == "Z:" else "Z:")
        self.override("WINDOWS", True)
        self.override("MIN_BYTES", 8)

    def override(self, name, value):
        patcher = patch.object(personal, name, value)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name="movie.MP4", data=b"12345678"):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def scan(self, **kwargs):
        state = Scan(drive="C:", **kwargs)
        personal.scan(state, {})
        return state


class PersonalFiles(Fixture):
    def test_only_standalone_large_media_and_archives(self):
        movie, audio, archive = self.write(), self.write("Music/track.flac"), self.write("project.zip")
        self.write("small.mkv", b"1234567")
        for name in ("app.exe", "data.db", "disk.vhdx", "image.iso", "script.py", "passwords.txt",
                     "run.exe.zip", "series.part01.rar", "library.001.7z", ".private.jpg",
                     "split.zip", "split.z01", "game.rar", "game.r00",
                     "SteamApps/test.mp4", "OneDrive - Home/test.mp4", "Windows/backup.zip",
                     "AppData/data.mp3", "Project/src/file.zip", "Project/.git/info",
                     "Portable/app.exe", "Portable/video.avi", "Ollama/archive.zip"):
            self.write(name)
        self.override("_protected_paths", lambda config: (self.root / "Ollama",))
        items = self.scan().items
        self.assertEqual({i.path for i in items}, {movie, audio, archive})
        for item in items:
            self.assertEqual((item.kind, item.size), ("file", 8))
            self.assertEqual(item.stamp, personal.snapshot(item.path))
            self.assertIn("Видео", item.detail)

    def test_filename_tricks_and_unusual_attributes(self):
        for name in ("NUL.mp4", "clock.zip.", "x\u202eexe.zip", "movie:stream.mp4", "file\x00.zip"):
            self.assertFalse(personal._plain_name(name))
        for flag in (stat.FILE_ATTRIBUTE_REPARSE_POINT, stat.FILE_ATTRIBUTE_OFFLINE,
                     stat.FILE_ATTRIBUTE_HIDDEN, stat.FILE_ATTRIBUTE_ENCRYPTED, stat.FILE_ATTRIBUTE_SYSTEM,
                     stat.FILE_ATTRIBUTE_SPARSE_FILE, stat.FILE_ATTRIBUTE_READONLY):
            info = SimpleNamespace(st_mode=stat.S_IFREG, st_nlink=1, st_file_attributes=flag)
            self.assertFalse(personal._ordinary(info, directory=False))

    def test_hard_links_and_unreadable_files_are_not_offered(self):
        path = self.write()
        os.link(path, self.target / path.name)
        self.write("busy.mkv")
        with patch.object(personal, "snapshot", side_effect=PermissionError) as snapshot:
            self.assertFalse(self.scan().items)
            snapshot.assert_called_once_with(self.root / "busy.mkv")

    @unittest.skipIf(os.name == "nt", "Creating symlinks on Windows requires special privileges")
    def test_links_in_source_and_destination(self):
        (self.target / "file.mp4").write_bytes(b"0123456789")
        (self.root / "alias").symlink_to(self.target, target_is_directory=True)
        (self.root / "movie.mp4").symlink_to(self.target / "file.mp4")
        self.assertFalse(self.scan().items)
        self.write("other.mp4")
        item, = self.scan().items
        with self.assertRaises(ValueError):
            personal.move(item, self.root / "alias", {}, running)

    def test_limits_and_cancellation(self):
        self.write()
        self.write("b.mkv")
        state = self.scan(limit=1)
        self.assertEqual(state.visited, 1)
        self.assertTrue(state.notes)
        self.assertEqual(len(self.scan(max_items=1).items), 1)
        state.stop.set()
        self.assertEqual(self.scan(stop=state.stop).visited, 0)
        with self.assertRaises(InterruptedError):
            personal.move(None, self.target, {}, state.cancelled)

    def test_rejects_stale_items_moved_roots_and_application_folders(self):
        path = self.write("album/clip.mp4")
        item, = self.scan().items
        for wrong in (replace(item, name="elsewhere.mp4"), replace(item, kind="temp"),
                      replace(item, size=1), replace(item, stamp=None)):
            with self.assertRaises(ValueError):
                personal.move(wrong, self.target, {}, running)
        with patch.object(personal, "_roots", return_value={}):
            with self.assertRaises(ValueError):
                personal.move(item, self.target, {}, running)
        for folder in (path.parent, self.target):
            (folder / "app.exe").touch()
            with self.assertRaisesRegex(ValueError, "программой"):
                personal.move(item, self.target, {}, running)
            (folder / "app.exe").unlink()
        path.write_bytes(b"changed content")
        with self.assertRaisesRegex(ValueError, "изменился"):
            personal.move(item, self.target, {}, running)
        self.assertEqual(path.read_bytes(), b"changed content")

    def test_destination_checks_do_not_touch_existing_files(self):
        self.write()
        item, = self.scan().items
        for name, value in (("WINDOWS", False), ("_fixed", lambda _: False),
                            ("system_drive", lambda: self.target.drive)):
            with patch.object(personal, name, value), self.assertRaises((ValueError, OSError)):
                personal.move(item, self.target, {}, running)
        with patch.object(personal.shutil, "disk_usage", return_value=SimpleNamespace(free=7)):
            with self.assertRaisesRegex(OSError, "места"):
                personal.move(item, self.target, {}, running)
        destination = self.target / item.name
        destination.write_bytes(b"already here")
        with self.assertRaises(FileExistsError):
            personal.move(item, self.target, {}, running)
        self.assertEqual(destination.read_bytes(), b"already here")
        self.assertTrue(item.path.exists())


class Relocation(Fixture):
    """Simulate separate volumes and locking while performing real fixture I/O."""
    def setUp(self):
        super().setUp()
        self.path = self.write()
        self.item, = self.scan().items
        self.destination = self.target / self.item.name
        self.volume = self.item.stamp.dev + 1
        self.override("exclusive_file", self.source)
        self.override("_destination", self.stage)
        self.override("_BLOCK", 3)
        self.delete_error = False
        self.late_collision = False

    @contextmanager
    def source(self, path, stamp):
        self.assertEqual(path, self.path)
        self.assertEqual(stamp, self.item.stamp)
        with path.open("rb") as reader:
            def remove():
                self.assertEqual(self.destination.read_bytes(), path.read_bytes())
                if self.delete_error:
                    raise PermissionError()
                reader.close()
                path.unlink()
            yield SimpleNamespace(read=reader.read, remove_verified=remove)

    @contextmanager
    def stage(self, path):
        with tempfile.TemporaryFile(dir=self.target) as writer:
            def publish(stamp):
                self.assertEqual(stamp, self.item.stamp)
                if self.late_collision:
                    path.write_bytes(b"another file")
                writer.seek(0)
                with path.open("xb") as target:
                    target.write(writer.read())
            yield writer, self.volume, publish

    def move(self, cancelled=running):
        return personal.move(self.item, self.target, {}, cancelled)

    def test_success_only_after_verification(self):
        self.assertEqual(self.move(), self.destination)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.destination.read_bytes(), b"12345678")

    def test_same_volume_and_collision(self):
        self.volume = self.item.stamp.dev
        with self.assertRaisesRegex(ValueError, "томе"):
            self.move()
        self.volume += 1
        self.late_collision = True
        with self.assertRaises(FileExistsError):
            self.move()
        self.assertEqual(self.destination.read_bytes(), b"another file")
        self.assertTrue(self.path.exists())

    def test_corruption_and_io_errors(self):
        def corrupt(fd):
            os.lseek(fd, 0, os.SEEK_SET)
            os.write(fd, b"000")
        with patch.object(personal.os, "fsync", side_effect=corrupt):
            with self.assertRaisesRegex(OSError, "Контрольная сумма"):
                self.move()
        with patch.object(personal.os, "fsync", side_effect=OSError):
            with self.assertRaises(OSError):
                self.move()
        self.assertTrue(self.path.exists())
        self.assertFalse(self.destination.exists())

    def test_disguised_program_stays_in_place(self):
        self.path.write_bytes(b"MZ123456")
        self.item, = self.scan().items
        with self.assertRaisesRegex(ValueError, "программу"):
            self.move()
        self.assertTrue(self.path.exists())
        self.assertFalse(self.destination.exists())

    def test_cancellation_during_copy_and_before_delete(self):
        polls = iter([False, False, True])
        with self.assertRaises(InterruptedError):
            self.move(lambda: next(polls))
        self.assertFalse(self.destination.exists())
        with self.assertRaises(InterruptedError):
            self.move(self.destination.exists)
        self.assertEqual(self.path.read_bytes(), self.destination.read_bytes())

    def test_retain_both_files_if_delete_refused(self):
        self.delete_error = True
        with self.assertRaises(PermissionError):
            self.move()
        self.assertEqual(self.path.read_bytes(), self.destination.read_bytes())


@unittest.skipUnless(os.name == "nt", "Native Windows locking and rename")
class WindowsDestination(unittest.TestCase):
    def test_locked_stage_cleanup_and_publish(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp).resolve()
            original, destination = folder / "test.mp4", folder / "copy.mp4"
            original.write_bytes(b"sample")
            stamp = personal.snapshot(original)
            with personal._destination(destination):
                pass
            self.assertEqual(list(folder.iterdir()), [original])
            with personal.exclusive_file(original, stamp) as source:
                with personal._destination(destination) as (writer, volume, publish):
                    self.assertEqual(volume, stamp.dev)
                    personal._copy_and_check(source, writer, stamp.size, running)
                    publish(stamp)
                    with self.assertRaises(PermissionError):
                        destination.read_bytes()
            self.assertEqual(destination.read_bytes(), original.read_bytes())
            with personal._destination(destination) as (_, _, publish):
                with self.assertRaises(OSError):
                    publish(stamp)
            self.assertEqual(destination.read_bytes(), original.read_bytes())
            self.assertEqual(set(folder.iterdir()), {original, destination})

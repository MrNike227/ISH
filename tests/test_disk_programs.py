"""Registry-only Windows inventory with synthetic keys. Never open the host registry."""
import sys
import unittest
from contextlib import nullcontext
from unittest.mock import patch

import disk_programs as programs
from disk_inventory import Scan


class FakeRegistry:
    HKEY_CURRENT_USER, HKEY_LOCAL_MACHINE = "user", "machine"
    KEY_READ, KEY_WOW64_32KEY, KEY_WOW64_64KEY = 1, 2, 4
    REG_DWORD, REG_SZ, REG_EXPAND_SZ = 10, 11, 12

    def __init__(self):
        self.views = {}
        self.reads = []

    def OpenKey(self, root, name, reserved, access):
        if reserved or access not in (3, 5):
            raise AssertionError("Only read-only handles are allowed")
        self.reads.append(name)
        if isinstance(root, dict):
            value = root[name]
        else:
            value = self.views.get((root, name, access - self.KEY_READ))
        if value is None:
            raise FileNotFoundError()
        if value is False:
            raise PermissionError()
        return nullcontext(value)

    @staticmethod
    def QueryInfoKey(key):
        return len(key), 0, 0

    @staticmethod
    def EnumKey(key, index):
        return list(key)[index]

    def QueryValueEx(self, key, name):
        self.reads.append(name)
        if name not in key:
            raise FileNotFoundError()
        value = key[name]
        return value, self.REG_DWORD if type(value) is int else self.REG_SZ


def entry(name, location, **metadata):
    return dict(DisplayName=name, InstallLocation=location, **metadata)


class ProgramTests(unittest.TestCase):
    def setUp(self):
        self.reg = FakeRegistry()
        self.user, self.system, self.packages = {}, {}, {}
        self.reg.views["user", programs._UNINSTALL, 4] = self.user
        self.reg.views["machine", programs._UNINSTALL, 2] = self.system
        self.reg.views["user", programs._PACKAGES, 4] = self.packages

    def collect(self, drive="C:", **params):
        state = Scan(drive=drive, **params)
        with patch.object(programs, "_WINDOWS", True), patch.dict(sys.modules, winreg=self.reg):
            programs.scan(state, {})
        return state

    def test_inventory_uses_only_read_access_and_never_uses_commands_for_locations(self):
        self.user["A"] = entry("Редактор", r"C:\Program Files\Editor", EstimatedSize=2048,
                               DisplayIcon=r"C:\Icons\app.ico", UninstallString="remove")
        self.system["copy"] = entry("РЕДАКТОР", r"c:\program files\Editor\\")
        self.system["B"] = entry("Студия", r"C:\Tools\Studio", EstimatedSize="120")
        self.user["icon"] = dict(DisplayName="Wrong", DisplayIcon=r"C:\Other\app.exe")
        self.system["other"] = entry("Другая", r"D:\Programs\Other")
        items = self.collect().items
        self.assertEqual(["Редактор", "Студия"], [i.name for i in items])
        self.assertTrue(all(i.kind == "program" and i.action == "apps" for i in items))
        self.assertEqual(items[0].size, 2 * 1024**2)
        self.assertIn("оценён", items[0].detail)
        self.assertIn("издателя", items[0].detail)
        self.assertIsNone(items[1].size)
        self.assertNotIn("DisplayIcon", self.reg.reads)
        self.assertNotIn("UninstallString", self.reg.reads)
        self.assertEqual([x.name for x in self.collect("D:").items], ["Другая"])

    def test_program_files_must_have_unambiguous_local_paths(self):
        for i, path in enumerate(("", r"C:\Windows\System32", r"C:\..\x", r"\\host\share",
                                  r"\\?\C:\Tools", "C:", "C:/", r"C:relative", r"C:\x\file:ads",
                                  r"C:\%USER%\tool", r"C:\Windows.\x", r"C:\Apps\app.exe -mode:foo")):
            self.system[str(i)] = entry("Example", path)
        self.user["invalid"] = entry("<img src='http://example.invalid'>", r"C:\Apps")
        self.user["hidden"] = entry("Hidden", r"C:\Hidden", SystemComponent=1)
        self.user["child"] = entry("Plugin", r"C:\Plugin", ParentKeyName="Parent")
        self.user["patch"] = entry("Hotfix", r"C:\Tools", ReleaseType="Security Update")
        self.user["runtime"] = entry("Microsoft Visual C++ Redistributable", r"C:\Support")
        self.assertFalse(self.collect().items)

    def test_store_package_requires_actual_location_and_move_is_conditional(self):
        identifier = "Example.Photo_1.2.3.4_x64__abcdefghijklm"
        self.packages[identifier] = dict(PackageRootFolder="C:\\Program Files\\WindowsApps\\" + identifier,
                                         DisplayName="@{ms-resource:photo}")
        for name, metadata in (
            ("Other", dict()), ("Framework", dict(IsFramework=1)), ("System", dict(NonRemovable=1)),
            ("Microsoft.VCLibs.14", dict()),
        ):
            token = identifier.replace("Example.Photo", name)
            self.packages[token] = dict(PackageRootFolder=("D:" if name == "Other" else "C:") +
                                         "\\Program Files\\WindowsApps\\" + token, **metadata)
        self.packages["Unknown.Photo_1.2.3.4_x64__abcdefghijklm"] = {}
        package, = self.collect().items
        self.assertEqual(package.name, "Example.Photo")
        self.assertIsNone(package.size)
        self.assertEqual(package.action, "apps")
        self.assertIn("MSIX", package.detail)
        self.assertIn("если кнопка доступна", package.detail)

    def test_steam_games_need_both_app_id_and_steam_library_path(self):
        self.system["Steam App 17"] = entry("Game A", r"C:\Games\SteamApps\Common\A", EstimatedSize=0xFFFFFFFF)
        self.system["Steam App 18"] = entry("Game B", r"D:\SteamApps\Common\B")
        self.system["Steam App 19"] = entry("Game C", r"C:\Downloads\C")
        self.system["Steam"] = entry("Steam", r"C:\Program Files (x86)\Steam")
        game, client = self.collect().items
        self.assertEqual(game.action, "steam")
        self.assertIsNone(game.size)
        self.assertIn("Хранилище", game.detail)
        self.assertEqual(client.action, "apps")

    def test_limits_access_failures_and_cancellation(self):
        self.user["unavailable"] = False
        for i in range(3):
            self.system[str(i)] = entry(str(i), f"C:/Apps/{i}")
        self.reg.views["machine", programs._UNINSTALL, 4] = False
        state = self.collect(limit=1)
        self.assertEqual(len(state.items), 1)
        self.assertEqual(state.skipped, 1)
        self.assertTrue(any("недоступна" in item for item in state.notes))
        with patch.object(programs, "_LIMIT", 2):
            self.assertEqual(len(self.collect().items), 2)
        self.reg.reads.clear()
        state.stop.set()
        self.assertFalse(self.collect(stop=state.stop).items)
        self.assertFalse(self.reg.reads)

    def test_non_windows_has_no_registry_access(self):
        state = Scan(drive="C:")
        with patch.object(programs, "_WINDOWS", False), patch.dict(sys.modules, winreg=None):
            programs.scan(state, {})
        self.assertFalse(state.items)

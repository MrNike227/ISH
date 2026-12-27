"""Time only the Qt startup path. The probe never imports a proposed project on the host."""
from __future__ import annotations

import json
import math
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path


STAGES = {
    "imports": "импорт модулей Qt",
    "qt": "инициализация Qt",
    "config": "настройки и оформление",
    "window": "создание окна и страниц",
    "show": "показ окна",
}
GUEST_MODE = "ISH_GUEST_QT_PROBE"


def _sample(value):
    """Treat both guest and profile measurements as untrusted."""
    if not isinstance(value, dict) or set(value) != STAGES.keys():
        return {}
    if not all(type(ms) in (float, int) and 0 <= ms <= 600_000 and math.isfinite(ms)
               for ms in value.values()):
        return {}
    if not 0 < sum(value.values()) <= 600_000:
        return {}
    return {name: float(value[name]) for name in STAGES}


def _read(path):
    try:
        if path.is_file() and not path.is_symlink() and path.stat().st_size <= 4096:
            with path.open(encoding="utf-8") as file:
                return _sample(json.loads(file.read(4097)))
    except (OSError, ValueError, RecursionError):
        pass
    return {}


class StartupTimer:
    """One timer per desktop process. No additional event loop or widget data."""

    def __init__(self):
        self.stages = {}
        self.last = time.perf_counter_ns()

    def mark(self, name):
        now = time.perf_counter_ns()
        self.stages[name] = round((now - self.last) / 1e6, 3)
        self.last = now

    def save(self, data_dir):
        from improvement_delivery import _write_text_atomic

        sample = _sample(self.stages)
        if sample:
            try:
                _write_text_atomic(Path(data_dir) / "Diagnostics" / "qt_startup.json", json.dumps(sample))
            except OSError:
                pass  # Diagnostics must not prevent startup on a read-only profile.


def startup_hint(data_dir=None):
    if data_dir is None:
        from app_configuration import DATA_DIR
        data_dir = DATA_DIR
    sample = _read(Path(data_dir) / "Diagnostics" / "qt_startup.json")
    if not sample:
        return ""
    slow = max(sample, key=sample.get)
    details = " · ".join(f"{STAGES[k]} {ms:.0f} мс" for k, ms in sample.items() if k != slow)
    return (f"Последний запуск Qt до показа окна {sum(sample.values()):.0f} мс. "
            f"Дольше всего занял этап «{STAGES[slow]}» ({sample[slow]:.0f} мс). {details}.")


def compare_startups(before, after):
    """Compare like-for-like guest runs only. Never mix desktop and Sandbox timings."""
    first = _sample(before.get("startup"))
    second = _sample(after.get("startup"))
    if not (first and second):
        return {"available": False, "summary": "Нет двух корректных замеров запуска Qt в Windows Sandbox."}
    a, b = sum(first.values()), sum(second.values())
    change = (b / a - 1) * 100
    stages = {name: {"before_ms": first[name], "after_ms": second[name]} for name in STAGES}
    slow = max(second, key=second.get)
    return {
        "available": True, "before_ms": a, "after_ms": b, "percent": change, "stages": stages,
        "summary": (f"Запуск Qt в Sandbox до показа окна {a:.1f} → {b:.1f} мс ({change:+.1f}%). "
                    f"Самый долгий этап после правки — {STAGES[slow]} "
                    f"({first[slow]:.1f} → {second[slow]:.1f} мс). По одному запуску на версию."),
    }


def launch_guest_probe(root):
    """Called only after guest SID verification, before loading proposed source modules."""
    from improvement_testing import _is_windows_sandbox_guest
    if not _is_windows_sandbox_guest() or not getattr(sys, "frozen", False):
        return {}
    try:
        # Keep the second runner's writable state entirely on the disposable guest disk.
        with tempfile.TemporaryDirectory(prefix="ish_qt_probe_") as folder:
            base = Path(folder)
            out = base / "probe.json"
            profile = base / "AppData" / "ISH"
            profile.mkdir(parents=True)
            config = dict(install_root_dir=str(base / "Container"), install_dir=str(base / "Container" / "App"),
                          offline_mode=True, auto_backup_enabled=False, auto_update_check=False,
                          cloud_auto_sync=False, plugins_enabled=False, self_improve_auto_enabled=False,
                          research_auto_enabled=False)
            (profile / "config.json").write_text(json.dumps(config), encoding="utf-8")
            env = dict(os.environ, APPDATA=str(profile.parent), LOCALAPPDATA=str(base),
                       PYINSTALLER_RESET_ENVIRONMENT="1", QT_QPA_PLATFORM="offscreen",
                       **{GUEST_MODE: "child"})
            result = subprocess.run(
                [sys.executable, "--run-proposal-tests", str(root), str(out)],
                cwd=root, env=env, timeout=60, check=False,
            )
            return _read(out) if result.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError):
        return {}

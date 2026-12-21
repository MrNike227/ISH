"""Rebuild a cumulative source distribution for the next Windows Sandbox run only."""
from __future__ import annotations

import hashlib
import http.client
import json
import re
import shutil
import sys
import tempfile
import zipfile
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from app_configuration import APP_VERSION
from app_helpers import resource_path
from background_developer import run_background_development
from chat_stream import Stopped, cancellable_connection
from code_edits import request_completion
from development_roles import quality_gate
from improvement_testing import _ignore_sandbox_copy
from offline import loopback
from ollama_profile import cloud_model, inference, retry_model, role_local_name
from self_improvement import related_test_path
from windows_sandbox import get_windows_sandbox_status

# The live interpreter, persistence, network, OS, permissions and recovery code
# are never build targets. Candidate sources are never added to the host sys.path.
TARGETS = ("context_engine.py", "chat_tools.py", "ui_components.py", "workspace_ui.py")
EDITABLE = frozenset(TARGETS) | {related_test_path(name) for name in TARGETS}


class BuildRejected(ValueError):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def local_model(settings: dict, messages: list, attempt: int = 0, *, structured=False) -> str:
    """Direct loopback connection without system proxies, redirects or cloud fallback."""
    url = urlsplit(settings["ollama_url"])
    name = role_local_name(settings, messages)
    if (url.scheme not in ("http", "https") or not loopback(url.hostname or "")
            or url.username is not None or url.password is not None or url.path.strip("/") or url.query or url.fragment
            or not name or cloud_model(name)):
        raise ValueError("Нужна локальная модель Ollama на этом компьютере.")
    cancel = settings.get("cancel_event")
    if cancel is not None and cancel.is_set():
        raise Stopped()
    name = retry_model(settings, name, attempt, cancel=cancel)
    connection = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    host = "127.0.0.1" if url.hostname == "localhost" else url.hostname

    def send(body):
        conn = connection(host, url.port or 11434, timeout=600 if settings.get("ollama_profile") else 180)
        try:
            with cancellable_connection(conn, cancel):
                conn.request("POST", "/api/chat", json.dumps(body).encode(), {"Content-Type": "application/json"})
                with closing(conn.getresponse()) as response:
                    if response.status != 200:
                        raise RuntimeError(f"Ollama вернула HTTP {response.status}.")
                    return json.loads(response.read(256 * 1024))
        finally:
            conn.close()

    payload = dict(model=name, messages=messages, stream=False, keep_alive="1m",
                   options=dict(temperature=0.1, num_ctx=8192, num_predict=2048, num_thread=3))
    if structured:
        payload["format"] = "json"
    with inference(dict(settings, task_profile="self_improvement"), payload) as collect:
        data = request_completion(messages, payload, send)
        if collect:
            collect(data)
    return data["message"]["content"]


def archive_path(folder: Path, digest: str) -> Path:
    if not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("Неверный номер сборки.")
    return folder / (digest + ".zip")


def restore_overlay(project: Path, folder: Path, digest: str) -> None:
    if not digest:
        return
    archive = archive_path(folder, digest)
    if archive.stat().st_size > 64 << 20 or hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        raise ValueError("Не совпадает SHA-256 экспериментальной сборки.")
    with zipfile.ZipFile(archive) as source:
        for name in EDITABLE:
            if name in source.namelist():
                if source.getinfo(name).file_size > 2 << 20:
                    raise ValueError("Превышен размер модуля.")
                (project / name).write_bytes(source.read(name))


def rebuild(project: Path, folder: Path, target: str, changes: dict) -> str:
    if target not in TARGETS or set(changes) != {target, related_test_path(target)}:
        raise ValueError("Выбран защищённый файл.")
    for name, source in changes.items():
        if len(source.encode()) > 2 << 20:
            raise ValueError("Слишком большой модуль.")
        (project / name).write_bytes(source.encode())
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        output = Path(temp) / "sources.zip"
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
            for path in sorted(project.rglob("*")):
                if path.is_file() and not path.is_symlink() and "__pycache__" not in path.parts:
                    archive.write(path, path.relative_to(project).as_posix())
        with zipfile.ZipFile(output) as archive:
            if archive.testzip() or "main.py" not in archive.namelist() or output.stat().st_size > 64 << 20:
                raise ValueError("Ошибка проверки архива сборки.")
        digest = hashlib.sha256(output.read_bytes()).hexdigest()
        output.replace(archive_path(folder, digest))
    return digest


def develop(folder: Path, previous: str, updates: Path, target: str, goal: str, settings: dict,
            cancelled, *, progress=None) -> tuple[str, str]:
    if target not in TARGETS:
        raise ValueError("Цель не входит в список изменяемых модулей.")
    if not getattr(sys, "frozen", False) or not get_windows_sandbox_status().get("ready"):
        raise BuildRejected("sandbox")
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        project = Path(temp) / "Project"
        # Always restore the protected files from the shipped distribution.
        shutil.copytree(resource_path("source_project"), project, ignore=_ignore_sandbox_copy)
        restore_overlay(project, folder, previous)
        candidate = {}

        def receive(changes, report):
            if quality_gate(report):
                candidate.update(changes)

        def ask(messages, attempt):
            if cancelled():
                raise InterruptedError()
            return local_model(settings, messages, attempt)

        result = run_background_development(
            project, target, updates, ask, version=APP_VERSION, development_goal=goal,
            candidate_sink=receive, cancelled=cancelled, progress=progress,
        )
        if cancelled():
            raise InterruptedError()
        if result["status"] == "no_suggestions":
            return "", result["message"]
        if result.get("tests_passed") is False:
            raise BuildRejected("tests")
        if not result.get("review_approved"):
            raise BuildRejected("review")
        if not result.get("passed") or not candidate:
            raise BuildRejected("quality")
        digest = rebuild(project, folder, target, candidate)
        return digest, f"Сборка {digest[:10]} для Sandbox. Тестов {result['tests_run']}. {result['performance']}"

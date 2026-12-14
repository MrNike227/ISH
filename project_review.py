"""Offline, project-wide structural review. No modules from the project are loaded."""
from __future__ import annotations

import ast
import hashlib
import json
import platform
import re
import sys
from collections import defaultdict, deque
from importlib import metadata
from itertools import islice
from pathlib import Path
from typing import Any

try:
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.specifiers import InvalidSpecifier, SpecifierSet
    from packaging.utils import canonicalize_name
    from packaging.version import InvalidVersion
except ImportError:
    Requirement = None  # The minimal START.bat installation can still review Python code.

from module_dependency_analyzer import ImportGraph, _is_link, build_import_graph


def _cycles(graph: ImportGraph) -> list[list[str]]:
    """Strongly connected components, iteratively so long chains fit the project limit."""
    seen, order = set(), []
    for path in sorted(graph.edges):
        stack = [(path, False)]
        while stack:
            name, finished = stack.pop()
            if finished:
                order.append(name)
            elif name not in seen:
                seen.add(name)
                stack.append((name, True))
                stack.extend((other, False) for other in sorted(graph.edges.get(name, ())))
    components = []
    for name in reversed(order):
        if name not in seen:
            continue
        members = []
        pending = [name]
        while pending:
            node = pending.pop()
            if node in seen:
                seen.remove(node)
                members.append(node)
                pending.extend(graph.reverse.get(node, ()))
        if len(members) > 1:
            components.append(sorted(members))
    return sorted(components)


def _body_key(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bytes | None:
    body = node.body[1:] if ast.get_docstring(node) is not None else node.body
    if not body or body[-1].end_lineno - body[0].lineno < 2:
        return None
    tree = ast.Module(body=body, type_ignores=[])
    if next(islice(ast.walk(tree), 21, None), None) is None:
        return None
    # Compare complete bodies, retaining literal values, names and control flow.
    return hashlib.sha256(ast.dump(tree, include_attributes=False).encode()).digest()


def _requirements(root: Path, warnings: list[str]) -> list[tuple[str, str]]:
    result = []
    for path in sorted(root.glob("requirements*.txt")):
        if _is_link(path) or not path.is_file() or path.stat().st_size > 512_000:
            warnings.append(f"{path.name} пропущен. Проверь тип и размер файла.")
            continue
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError) as exc:
            warnings.append(f"{path.name} не удалось прочитать ({type(exc).__name__}).")
            continue
        for line_no, line in enumerate(lines, 1):
            value = re.split(r"\s+#", line, 1)[0].strip()
            if value and not value.startswith("#"):
                result.append((f"{path.name}:{line_no}", value))
    if not result:
        warnings.append("В корне проекта не найдено требований к пакетам.")
    return result


def build_inventory() -> dict[str, dict]:
    """Capture installed versions and constraints, without loading third-party code."""
    inventory = {}
    for dist in metadata.distributions():
        name = dist.metadata.get("Name")
        if name and dist.version:
            inventory.setdefault(canonicalize_name(name), {
                "version": dist.version,
                "python": dist.metadata.get("Requires-Python", ""),
                "requires": dist.requires or [],
            })
    return inventory


def write_build_inventory(path: str) -> None:
    # Only public distribution names/versions and version constraints belong in the EXE.
    inventory = build_inventory()
    active = {canonicalize_name(row["package"]) for row in
              check_dependencies(Path(__file__).parent, [], inventory)}
    snapshot = {}
    for key in sorted(active.intersection(inventory)):
        item = inventory[key]
        snapshot[key] = {**item, "requires": [s for s in item["requires"] if "@" not in s]}
    Path(path).write_text(json.dumps(snapshot, ensure_ascii=False), encoding="utf-8")


def check_dependencies(root: Path, warnings: list[str], inventory: dict | None = None) -> list[dict]:
    """Evaluate root constraints and active transitive edges using PEP 440/508 rules."""
    if Requirement is None:
        warnings.append("Для проверки зависимостей требуется пакет packaging из requirements.txt.")
        return []
    if inventory is None:
        if getattr(sys, "frozen", False):
            path = Path(sys._MEIPASS) / "build_dependencies.json"
            if not path.is_file():
                warnings.append("В сборке отсутствуют сведения о версиях зависимостей.")
                return []
            inventory = json.loads(path.read_text(encoding="utf-8"))
        else:
            inventory = build_inventory()
    rows = []
    pending = deque((origin, value, "") for origin, value in _requirements(root, warnings))
    expanded, recorded = set(), set()
    while pending:
        origin, value, extra = pending.popleft()
        try:
            req = Requirement(value)
            if req.marker and not req.marker.evaluate({"extra": extra}):
                continue
        except (InvalidRequirement, ValueError, KeyError):
            warnings.append(f"{origin} — не удалось разобрать требование.")
            continue
        key = canonicalize_name(req.name)
        identity = (origin, key, str(req.specifier), bool(req.url))
        version = inventory.get(key, {}).get("version")
        if identity not in recorded:
            recorded.add(identity)
            status = "совместимо"
            if req.url:
                status = "источник не проверен"
            elif not version:
                status = "не установлен"
            else:
                try:
                    if not req.specifier.contains(version):
                        status = "конфликт версии"
                except InvalidVersion:
                    status = "неизвестная версия"
            rows.append(dict(package=req.name, required=str(req.specifier) or "любая",
                             version=version or "—", origin=origin, status=status))
        if not version:
            continue
        for feature in ["", *sorted(req.extras)]:
            if (key, feature) in expanded:
                continue
            expanded.add((key, feature))
            item = inventory[key]
            if not feature and item.get("python"):
                try:
                    if not SpecifierSet(item["python"]).contains(platform.python_version()):
                        rows.append(dict(package="Python", required=item["python"],
                                         version=platform.python_version(), origin=key, status="конфликт версии"))
                except (InvalidSpecifier, InvalidVersion):
                    warnings.append(f"{key} — не удалось проверить версию Python.")
            pending.extend((key, dep, feature) for dep in item.get("requires", []))
    return sorted(rows, key=lambda row: (row["status"] == "совместимо", row["package"].lower(), row["origin"]))


def review_project(project: Path, *, inventory: dict | None = None) -> dict[str, Any]:
    groups = defaultdict(list)
    sizes = {}
    focus = {}

    def inspect_module(path: str, tree: ast.Module) -> None:
        if path.startswith("tests/") or Path(path).name.startswith("test_"):
            return
        sizes[path] = max((node.end_lineno for node in tree.body), default=0)
        # A workshop diff may change one existing module and its paired test.
        # Start with a concrete function containing several separable steps.
        functions = []
        for parent in tree.body:
            members = parent.body if isinstance(parent, ast.ClassDef) else [parent]
            for member in members:
                if isinstance(member, (ast.FunctionDef, ast.AsyncFunctionDef)) and len(member.body) >= 3:
                    owner = parent.name + "." if isinstance(parent, ast.ClassDef) else ""
                    functions.append((len(member.body), owner + member.name))
        if functions:
            focus[path] = max(functions)[1]
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                key = _body_key(node)
                if key:
                    groups[key].append(dict(path=path, name=node.name, line=node.lineno, end=node.end_lineno))

    graph = build_import_graph(project, visit=inspect_module)
    cycles = _cycles(graph)
    duplicates = sorted((group for group in groups.values() if len(group) > 1),
                        key=lambda group: (-len(group), group[0]["path"], group[0]["line"]))
    suggestions = []

    def suggest(path: str, title: str, task: str) -> None:
        suggestions.append(dict(path=path, title=title, task=task))

    for cycle in cycles:
        suggest(cycle[0], "Циклические импорты",
                f"Разорви цикл в группе {', '.join(cycle)}. Вынеси общий контракт в независимый модуль. "
                "Проверь импорт каждого участника в отдельном процессе.")
    for group in duplicates:
        sites = ", ".join(f"{r['path']}:{r['line']} ({r['name']})" for r in group[:6])
        suggest(group[0]["path"], "Повторяющаяся реализация",
                f"Сравни контекст функций {sites}. Если контракты совпадают, вынеси общее тело в одну "
                "функцию и проверь прежние точки вызова регрессионными тестами.")
    for path in sorted(sizes, key=lambda p: (-sizes[p], p)):
        dependencies = graph.edges[path]
        consumers = graph.reverse.get(path, set())
        if (len(dependencies) >= 12 or sizes[path] >= 800) and path in focus:
            suggest(path, "Разделение обязанностей",
                    f"В {path} около {sizes[path]} строк и {len(dependencies)} локальных импортов. "
                    f"Начни с {focus[path]}. Выдели одну группу связанных операций "
                    "во вспомогательную функцию или метод в этом же файле. Сохрани внешний интерфейс. "
                    f"Проверь совместимость для прямых потребителей ({len(consumers)}).")
        if len(consumers) >= 4 and not any(p.startswith("tests/") for p in consumers):
            suggest(path, "Защита общего API",
                    f"У {path} есть {len(consumers)} прямых потребителей, но не видно прямых импортов из tests/. "
                    "Проверь косвенное покрытие и добавь тесты публичного контракта перед рефакторингом.")
    dependencies = check_dependencies(project, graph.warnings, inventory)
    return {
        "modules": {p: {"imports": sorted(edges), "consumers": sorted(graph.reverse.get(p, set()))}
                    for p, edges in sorted(graph.edges.items())},
        "cycles": cycles, "duplicates": duplicates, "suggestions": suggestions,
        "dependencies": dependencies, "warnings": sorted(set(graph.warnings)),
        "environment": "Версии при сборке EXE" if getattr(sys, "frozen", False) else "Текущее окружение Python",
    }

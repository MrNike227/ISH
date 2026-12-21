"""Small reviewable development steps and bounded, local evidence from Sandbox."""
from __future__ import annotations

import ast
import hashlib
import json
import math
import os
import re
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from self_improvement import _contains_reparse_component

LIMIT = 160
MAX_STEPS = 6
GOAL_LIMIT = 1600
_LOCK = threading.Lock()


@dataclass(frozen=True)
class Step:
    goal: str
    symbol: str = ""
    start: int = 0
    end: int = 0


def _objectives(task):
    """Split at instruction boundaries. Never discard an over-budget tail."""
    task = task.strip()
    if not task:
        raise ValueError("Опиши, что изменить.")
    if len(task) > MAX_STEPS * GOAL_LIMIT:
        raise ValueError(f"За один запуск можно обработать до {MAX_STEPS} задач по {GOAL_LIMIT} символов.")
    if len(task) <= GOAL_LIMIT:
        return [task]
    parts = re.split(r"(?m)(?=^[ \t]*(?:\d+[.)]|[-*•])[ \t]+)", task)
    # Numbered steps can share a short introductory instruction.
    heading = parts.pop(0).strip() if len(parts) > 2 and len(parts[0]) <= 300 else ""
    prefix = heading + "\n" if heading else ""
    budget = GOAL_LIMIT - len(prefix)
    goals = []
    for part in parts:
        current = ""
        for clause in re.split(r"(?<=[.!?;])(?=\s)|(?=\n)", part):
            if len((current + clause).strip()) > budget:
                if current.strip():
                    goals.append(prefix + current.strip())
                current = ""
            current += clause
            if len(current.strip()) > budget:
                raise ValueError("Один пункт задания слишком длинный. Раздели его на предложения или строки.")
        if current.strip():
            goals.append(prefix + current.strip())
    return goals


def _definitions(source):
    definitions = {}
    for parent in ast.parse(source).body:
        owner = parent.name + "." if isinstance(parent, ast.ClassDef) else ""
        for node in parent.body if owner else [parent]:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                start = min([node.lineno] + [item.lineno for item in node.decorator_list])
                name = owner + node.name
                definitions[name] = (start, node.end_lineno) if name not in definitions else None
    return definitions


def _named_step(definitions, goal, name):
    lines = definitions.get(name)
    if not lines:
        raise ValueError(f"Функция {name} не найдена или определена несколько раз. Уточни задание.")
    return Step(goal, name, *lines)


def relocate_step(source, step):
    return _named_step(_definitions(source), step.goal, step.symbol)


def plan_steps(source, task, budget):
    """Use named definitions as edit boundaries in large files."""
    goals = _objectives(task)
    if len(goals) == 1 and len(source) <= budget:
        return [Step(goals[0])]
    definitions = _definitions(source)
    result = []
    for goal in goals:
        words = set(re.findall(r"\b\w+(?:\.\w+)*\b", goal))
        named = [name for name in definitions if name in words or name.split(".")[-1] in words
                 or any(key.endswith("." + name) for key in words)]
        # A class-qualified name disambiguates methods with the same spelling.
        if len(set(name.split(".")[-1] for name in named)) < len(named):
            duplicates = [name for name in named if "." in name and name.split(".")[-1] in words]
            if duplicates:
                raise ValueError("Уточни имя класса для одноимённых методов. Например, " + duplicates[0])
        if named:
            result.extend(_named_step(definitions, goal, name) for name in named)
        else:
            result.append(Step(goal))
    if not 1 <= len(result) <= MAX_STEPS:
        raise ValueError(f"Получилось шагов {len(result)}. Выбери не более {MAX_STEPS} целей за один запуск.")
    return result


def focused_source(source, step, limit):
    """Keep whole statements around an anchor, descending into an oversized conditional as needed."""
    lines = source.splitlines(keepends=True)
    if step.symbol:
        fragment = "".join(lines[step.start - 1:step.end])
        if len(fragment) <= limit:
            return fragment
    terms = set(re.findall(r"\w{3,}", step.goal.casefold())) - {"исправь", "добавь", "функция"}
    matches = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.stmt):
            continue
        if step.symbol and not (step.start <= node.lineno <= node.end_lineno <= step.end):
            continue
        if node.end_lineno - node.lineno > limit:
            continue
        text = "".join(lines[node.lineno-1:node.end_lineno])
        if len(text) > limit:
            continue
        score = sum(term in text.casefold() for term in terms)
        if score:
            matches.append((score, len(text), -node.lineno, node.end_lineno))
    if not matches:
        raise ValueError("Недостаточно места для целой операции. Уточни функцию и имя изменяемой переменной.")
    _, _, negative_start, end = max(matches)
    return "".join(lines[-negative_start - 1:end])


def test_definitions(source):
    """Detect later steps silently replacing a previously generated check."""
    result = {}
    classes = set()
    for parent in ast.parse(source or "").body:
        owner = parent.name + "." if isinstance(parent, ast.ClassDef) else ""
        if owner:
            if owner in classes:
                raise ValueError("Повтор имени класса в файле тестов. Изменения не объединены.")
            classes.add(owner)
        for node in parent.body if owner else [parent]:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test"):
                name = owner + node.name
                if name in result:
                    raise ValueError("Повтор имени теста в одном классе или файле. Изменения не объединены.")
                result[name] = ast.dump(node)
    return result


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _statistics(patch):
    adds = removes = tests = 0
    kind = "logic"
    in_tests = False
    in_hunk = False
    for line in patch.splitlines():
        if line.startswith("--- a/") or line == "--- /dev/null":
            in_hunk = False
        elif not in_hunk and line.startswith("+++ b/"):
            in_tests = line.startswith("+++ b/tests/")
        elif line.startswith("@@ "):
            in_hunk = True
        elif in_hunk and line.startswith(("+", "-")):
            if in_tests:
                tests += 1
            elif line.startswith("+"):
                adds += 1
                code = line[1:].lstrip()
                if code.startswith(("except ", "except:", "try:")):
                    kind = "exception"
                elif kind != "exception" and code.startswith(("if ", "raise ")):
                    kind = "guard"
                elif kind == "logic" and code.startswith(("def ", "async def ")):
                    kind = "interface"
            else:
                removes += 1
    return adds, removes, tests, kind


def assess_patch(patch):
    added, removed, tests, _ = _statistics(patch)
    return (f"Код +{added} / −{removed} · изменено строк тестов {tests}. "
            "Польза ещё не подтверждена. Проверь поведение в Windows Sandbox.")


_REASONS = {
    "draft": "Подготовлен diff. Польза ещё не подтверждена.",
    "format": "Некорректный JSON. Сократи объём замены и проверь формат edits.",
    "context": "Превышен контекст. Сузь задачу до одной функции.",
    "overlap": "Неоднозначные или пересекающиеся замены. Используй уникальный фрагмент.",
    "validation": "Проверка кода не пройдена. Повтори анализ текущего исходника.",
    "connection": "Ошибка подключения или доступа к файлу. Проверь доступность локальной модели и файлов.",
    "error": "Генерация остановлена. Повтори задачу после устранения ошибки.",
    "sandbox": "Нет подтверждённого запуска тестов в Sandbox. Польза не проверена.",
    "tests": "Проверки не пройдены. Изучи ошибки тестов и проверь граничные случаи.",
    "review": "Независимая проверка отклонила изменение.",
    "fewer": "Число тестов уменьшилось. Проверь сохранность прежних проверок.",
    "baseline": "Исходный прогон неуспешен. Для вывода об эффекте проверь исходные ошибки.",
    "slower": "В этом замере сопоставимые тесты стали медленнее. Повтори сравнение.",
    "faster": "Измерено сокращение времени сопоставимых тестов. Подтверди эффект повторным прогоном.",
    "more": "Проверки пройдены, число тестов выросло. Проверь, что новые тесты проверяют требуемое поведение.",
    "passed": "Проверки пройдены. Для подтверждения пользы проверь исходный сценарий вручную.",
}
_SUCCESS = {"passed", "more", "faster"}
_KINDS = {
    "guard": "Проверки входных данных",
    "exception": "Обработка исключений",
    "interface": "Изменение функции или метода",
    "logic": "Изменение логики",
}


def _event(relative, status, patch="", steps=1):
    added, removed, tests, kind = _statistics(patch)
    return dict(time=int(time.time()), target=_digest(relative), status=status, steps=steps,
                digest=_digest(patch) if patch else "", kind=kind, added=added, removed=removed,
                tests=tests, before=0, after=0, common=0, percent=0)


_FIELDS = frozenset(_event("", "error"))


def _valid(event):
    return (isinstance(event, dict) and event.keys() == _FIELDS
            and isinstance(event["status"], str) and event["status"] in _REASONS
            and isinstance(event["kind"], str) and event["kind"] in _KINDS
            and all(type(event[k]) is int and 0 <= event[k] <= 2**31 - 1
                    for k in ("time", "before", "after", "common", "steps", "added", "removed", "tests"))
            and type(event["percent"]) in (float, int) and -100 <= event["percent"] <= 1e12
            and isinstance(event["digest"], str)
            and (event["status"] not in _SUCCESS or (event["digest"] and event["after"]))
            and all(isinstance(event[k], str) and re.fullmatch(r"[a-f0-9]{64}", event[k])
                    for k in ("target", "digest") if k == "target" or event[k]))


def _history_path(updates):
    root = Path(updates).absolute()
    path = root / "Analysis" / "development_evidence.json"
    if _contains_reparse_component(path, root):
        raise OSError("Недопустимая ссылка в каталоге истории.")
    return path


def events(updates):
    try:
        path = _history_path(updates)
        if not path.is_file() or path.stat().st_size > 256_000:
            return []
        rows = json.loads(path.read_text(encoding="utf-8"))
        return [row for row in rows[:LIMIT] if _valid(row)] if isinstance(rows, list) else []
    except (OSError, ValueError, RuntimeError):
        return []


def _store(updates, event):
    """Never include user goals, source, paths, prompts, exceptions or model text."""
    if not _valid(event):
        return False
    try:
        with _LOCK:
            path = _history_path(updates)
            path.parent.mkdir(parents=True, exist_ok=True)
            rows = events(updates)
            temp = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as out:
                    temp = Path(out.name)
                    json.dump([event, *rows[:LIMIT-1]], out)
                os.replace(temp, path)
            finally:
                if temp is not None:
                    temp.unlink(missing_ok=True)
        return True
    except (OSError, ValueError, RuntimeError):
        return False


def record_failure(updates, relative, exc):
    if isinstance(exc, InterruptedError) or type(exc).__name__ == "Stopped":
        return
    message = str(exc).casefold()
    if "контекст" in message or "слишком" in message:
        status = "context"
    elif "json" in message or "edits" in message:
        status = "format"
    elif any(term in message for term in ("неоднознач", "пересека", "old не найден")):
        status = "overlap"
    elif isinstance(exc, OSError):
        status = "connection"
    elif isinstance(exc, ValueError):
        status = "validation"
    else:
        status = "error"
    _store(updates, _event(relative, status))


def record_draft(updates, relative, patch, steps):
    return _store(updates, _event(relative, "draft", patch, steps))


def _count(value):
    return value if type(value) is int and 0 <= value <= 2**31 - 1 else 0


def record_outcome(updates, patch, report):
    relative = next((line[6:] for line in patch.splitlines()
                     if line.startswith("+++ b/") and not line.startswith("+++ b/tests/")), "")
    event = _event(relative, "sandbox", patch)
    event["steps"] = next((e["steps"] for e in events(updates)
                           if e["status"] == "draft" and e["digest"] == event["digest"]), 1)
    before = report.get("baseline")
    if not isinstance(before, dict):
        before = {}
    perf = report.get("timing") or report.get("performance") or {}
    event["before"] = _count(before.get("tests_run"))
    event["after"] = _count(report.get("tests_run"))
    if report.get("sandboxed") is True and event["after"]:
        if (report.get("tests_passed", report.get("passed")) is not True
                or any(type(report.get(key)) is not int or report[key] != 0
                       for key in ("tests_exit_code", "failures", "errors"))):
            reason = "tests"
        elif event["after"] < event["before"]:
            reason = "fewer"
        elif report.get("review_approved", True) is not True or report.get("passed") is not True:
            reason = "review"
        elif before and before.get("passed") is not True:
            reason = "baseline"
        else:
            reason = "more" if 0 < event["before"] < event["after"] else "passed"
            percent = perf.get("percent") if isinstance(perf, dict) else None
            if (isinstance(perf, dict) and 0 < _count(perf.get("count")) <= event["before"]
                    and type(percent) in (float, int) and -100 <= percent <= 1e12 and math.isfinite(percent)):
                event.update(common=perf["count"], percent=round(percent, 1))
                if percent > 20:
                    reason = "slower"
                elif percent < -5:
                    reason = "faster"
        event["status"] = reason
    saved = _store(updates, event)
    return describe(event) + ("" if saved else "\nНе удалось сохранить статистику проверки.")


def describe(event):
    lines = [_REASONS[event["status"]]]
    if event["digest"]:
        lines.append(f"Код +{event['added']} / −{event['removed']} · изменено строк тестов {event['tests']}.")
    if event["after"]:
        old = f"{event['before']} → " if event["before"] else ""
        lines.append(f"Тестов {old}{event['after']}.")
    if event["common"]:
        lines.append(f"Сопоставимых тестов {event['common']} · время {event['percent']:+.1f}% за один прогон.")
    if event["digest"]:
        lines.append("Идентификатор diff · " + event["digest"][:12])
    return "\n".join(lines)


def experience(updates, relative):
    """Only vetted labels for this module enter the coder's next request."""
    target = _digest(relative)
    hints = []
    for event in events(updates):
        if event["target"] != target or event["status"] == "draft":
            continue
        if event["status"] in _SUCCESS:
            hints.append("Ранее в Sandbox прошли проверки. " + _KINDS[event["kind"]]
                         + f", код +{event['added']} / −{event['removed']}.")
            break
        hint = _REASONS[event["status"]]
        if hint not in hints:
            hints.append(hint)
        if len(hints) >= 3:
            break
    return "\n".join(hints)


def history_rows(updates, modules):
    names = {_digest(path): path for path in modules}
    for event in events(updates):
        relative = names.get(event["target"], "")
        try:
            stamp = datetime.fromtimestamp(event["time"])
        except (OSError, ValueError, OverflowError):
            continue
        status = _REASONS[event["status"]].split(".")[0]
        title = f"{stamp:%d.%m %H:%M} · {relative or 'модуль недоступен'} · {status}"
        detail = describe(event)
        if event["digest"]:
            detail += "\n" + _KINDS[event["kind"]] + f" · шагов {event['steps']}"
        yield title, detail, relative

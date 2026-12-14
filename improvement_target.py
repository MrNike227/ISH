"""Find the owner of a workshop task locally, without importing project code."""
from __future__ import annotations

import ast
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from module_dependency_analyzer import MAX_ANALYZED_FILES, MAX_SOURCE_BYTES
from self_improvement import editable_project_files, project_dir


@dataclass(frozen=True)
class TargetChoice:
    path: str
    reason: str
    alternatives: tuple[str, ...] = ()


def _choose(paths: list[str], reason: str) -> TargetChoice:
    choices = tuple(sorted(set(paths)))
    if not choices:
        return TargetChoice("", "Укажи исходный модуль, для которого нужны тесты.")
    if len(choices) == 1:
        return TargetChoice(choices[0], reason)
    return TargetChoice("", "Есть несколько совпадений. Выбери файл в списке.", choices[:5])


def _named_target(prompt: str, files: list[str]) -> TargetChoice | None:
    # Old architecture reports can mention consumers after the owning module.
    report = re.match(r"(?:В (.+?\.py) около \d+ строк|У (.+?\.py) есть \d+ прямых потребител)", prompt, re.I)
    names = [report[1] or report[2]] if report else re.findall(
        r"(?<![\w./\\:-])([\w./\\:-]+\.py)\b", prompt, re.I,
    )
    if not names:
        return None
    matches = []
    for name in names:
        key = name.replace("\\", "/").casefold()
        if key.startswith("tests/") and len(names) > 1:
            continue
        found = [path for path in files if path.casefold() == key]
        if not found and "/" not in key:
            found = [path for path in files if Path(path).name.casefold() == key]
        if not found:
            return TargetChoice("", f"Файл {name} недоступен для изменения. Выбери файл проекта.")
        matches.extend(found)
    return _choose(matches, "Файл указан в задании.")


def _terms(text: str) -> set[str]:
    # Match common Russian word endings without a morphology dependency.
    return {word[:5] if re.fullmatch("[а-яё]{6,}", word) else word
            for word in re.findall(r"[^\W_]{4,}", text.casefold())}


def find_improvement_target(prompt: str) -> TargetChoice:
    prompt = prompt.strip()
    if not prompt:
        return TargetChoice("", "Опиши задачу или выбери файл вручную.")
    files = editable_project_files()
    named = _named_target(prompt, files)
    if named:
        return named
    root = project_dir()
    query = prompt.casefold()
    names = set(re.findall(r"\b\w+(?:\.\w+)?\b", query))
    terms = _terms(query) - _terms(
        "улучши исправь изменить измени добавь сделай создай нужно надо если чтобы почему после "
        "работать работает ошибка кнопка окно файл программа функция метод также можно"
    )
    definitions, labels, captions = {}, {}, {}
    modules = []
    overlaps = {}
    frequency = Counter()
    for path in files[:MAX_ANALYZED_FILES]:
        source = root / path
        try:
            if source.stat().st_size > MAX_SOURCE_BYTES:
                continue
            tree = ast.parse(source.read_text(encoding="utf-8-sig"), filename=path)
        except (OSError, UnicodeError, SyntaxError, RecursionError):
            continue
        stem = Path(path).stem.casefold()
        if stem in names or ("_" in stem and stem.replace("_", " ") in query):
            modules.append(path)
        words = _terms(stem)
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if node.name.casefold() in names:
                    definitions[path] = node.name
                if isinstance(node, ast.ClassDef):
                    for child in node.body:
                        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                            method = f"{node.name}.{child.name}"
                            if method.casefold() in names:
                                definitions[path] = method
                words.update(_terms(node.name))
            elif isinstance(node, ast.keyword) and node.arg in {"text", "label", "title"}:
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    text = node.value.value.strip().casefold()
                    if (4 <= len(text) <= 180 and text in query and len(text) > len(captions.get(path, ""))
                            and re.search(r"(?<!\w)" + re.escape(text) + r"(?!\w)", query)):
                        captions[path] = text
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                text = node.value.strip().casefold()
                if 8 <= len(text) <= 180 and " " in text and text in query and len(text) > len(labels.get(path, "")):
                    labels[path] = text
                words.update(_terms(text))
        hits = words & terms
        if hits:
            frequency.update(hits)
            overlaps[path] = hits
    if definitions:
        return _choose(list(definitions), f"Найдено определение {next(iter(definitions.values()))}.")
    if modules and not captions:
        return _choose(modules, "Название модуля совпадает с заданием.")
    labels = captions or labels
    if labels:
        longest = max(map(len, labels.values()))
        owners = [path for path, text in labels.items() if len(text) == longest]
        return _choose(owners, f"Найден текст «{labels[owners[0]]}».")
    # Count distinct matching words. Repeated boilerplate must not favour a large file.
    scores = {path: sum(1 / frequency[word] for word in sorted(hits)) for path, hits in overlaps.items()}
    ranked = sorted(scores, key=lambda path: (-scores[path], path))
    if ranked:
        best = ranked[0]
        if (len(overlaps[best]) >= 2 and scores[best] >= 0.5
                and (len(ranked) == 1 or scores[best] > scores[ranked[1]] * 1.5)):
            return TargetChoice(best, f"Совпало слов из описания — {len(overlaps[best])}.")
    return TargetChoice("", "Уточни задание или выбери файл вручную.", tuple(ranked[:5]))

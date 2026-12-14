"""Translate bounded model edits into patches without executing proposed code."""
from __future__ import annotations

import difflib
import json
import re

MAX_EDITS = 24
MAX_RESPONSE_CHARS = 48_000


def edit_instructions(sources: dict[str, str | None], allow_subset: bool) -> str:
    scope = "Можно пропустить неизменённые файлы." if allow_subset else "Измени каждый из них."
    new_tests = [path for path, source in sources.items() if source is None]
    instruction = (
        'Верни только JSON {"edits":[{"path":"путь.py","old":"точный фрагмент","new":"замена"}]}. '
        f"Разрешены только {', '.join(sources)}. {scope} "
        f"До {MAX_EDITS} непересекающихся замен. Копируй old из исходника с отступами, "
        "каждый фрагмент должен встречаться ровно один раз. Для вставки повтори в new строку-опору. "
        r"Кодируй переносы строк как \n. "
    )
    if new_tests:
        instruction += f'Только для новых тестов {", ".join(new_tests)} укажи old="" и весь код в new. '
    return instruction + "Если нужного кода нет, ответь UNABLE_TO_CREATE_PATCH и укажи причину."


def _distinct_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Повторяющиеся поля в JSON.")
    return result


def _read_edits(response: str) -> list[dict[str, str]]:
    if not isinstance(response, str) or len(response) > MAX_RESPONSE_CHARS:
        raise ValueError(f"Ожидался JSON длиной до {MAX_RESPONSE_CHARS} символов.")
    text = response.strip()
    fence = re.fullmatch(r"```(?:json)?(.*?)```", text, re.IGNORECASE | re.DOTALL)
    try:
        data = json.loads(fence[1] if fence else text, object_pairs_hook=_distinct_fields)
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("Ожидался один JSON-объект со списком edits.") from exc
    if not isinstance(data, dict) or set(data) != {"edits"}:
        raise ValueError("Нужно одно поле edits со списком замен.")
    edits = data["edits"]
    if not isinstance(edits, list) or not 1 <= len(edits) <= MAX_EDITS:
        raise ValueError(f"Нужно от 1 до {MAX_EDITS} замен.")
    for edit in edits:
        if (not isinstance(edit, dict) or set(edit) != {"path", "old", "new"}
                or not all(isinstance(value, str) for value in edit.values())):
            raise ValueError("Для каждой замены нужны три строки path, old, new.")
    return edits


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def apply_code_edits(sources: dict[str, str | None], response: str) -> dict[str, str]:
    """Resolve all offsets against the same snapshot, including overlapping matches."""
    originals = {path: _lf(text or "") for path, text in sources.items()}
    spans: dict[str, list[tuple[int, int, str]]] = {}
    for edit in _read_edits(response):
        path, old, new = edit["path"], _lf(edit["old"]), _lf(edit["new"])
        if path not in sources:
            raise ValueError("Указан путь вне списка разрешённых файлов.")
        original = originals[path]
        if sources[path] is None:
            if old or path in spans or not re.fullmatch(r"tests/test_[^/\\]+\.py", path):
                raise ValueError(f"{path}: новый тест требует одной замены с пустым old.")
            if not new.endswith("\n"):
                new += "\n"
            start = 0
        else:
            if not old.strip():
                raise ValueError(f"{path}: укажи непустой фрагмент old.")
            start = original.find(old)
            if start == -1:
                raise ValueError(f"{path}: фрагмент old не найден. Проверь текст и отступы.")
            if original.find(old, start + 1) != -1:
                raise ValueError(f"{path}: фрагмент old неоднозначен. Добавь соседние строки.")
        if old == new:
            raise ValueError(f"{path}: замена не меняет код.")
        spans.setdefault(path, []).append((start, start + len(old), new))

    updated = {}
    for path, changes in spans.items():
        original = originals[path]
        parts = []
        cursor = 0
        for start, end, replacement in sorted(changes):
            if start < cursor:
                raise ValueError(f"{path}: замены пересекаются. Объедини их.")
            parts.extend((original[cursor:start], replacement))
            cursor = end
        parts.append(original[cursor:])
        result = "".join(parts)
        if not result.strip() or result == original:
            raise ValueError(f"{path}: файл опустел или не изменился.")
        try:
            compile(result, path, "exec", dont_inherit=True)
        except (SyntaxError, ValueError, RecursionError, OverflowError) as exc:
            raise ValueError(f"{path}: ошибка Python после замены. {exc}") from exc
        updated[path] = result
    return updated


def make_unified_diff(sources: dict[str, str | None], updated: dict[str, str]) -> str:
    """Use canonical LF in the patch and preserve a missing final newline."""
    lines = []
    for path, source in sources.items():
        if path not in updated:
            continue
        for line in difflib.unified_diff(
            _lf(source or "").splitlines(keepends=True), _lf(updated[path]).splitlines(keepends=True),
            fromfile=f"a/{path}" if source is not None else "/dev/null", tofile=f"b/{path}",
        ):
            lines.append(line)
            if not line.endswith("\n"):
                lines.append("\n\\ No newline at end of file\n")
    return "".join(lines)

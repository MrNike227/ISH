"""Translate bounded model edits into patches without executing proposed code."""
from __future__ import annotations

import difflib
import json
import re

MAX_EDITS = 24
MAX_RESPONSE_CHARS = 48_000


class EditRequest(list):
    """Mark the coder/tester request without putting ISH metadata in API messages."""

    def __init__(self, messages, sources):
        super().__init__(dict(message) for message in messages)
        item = {
            "type": "object",
            "properties": {
                "path": {"type": "string", "enum": list(sources)},
                "old": {"type": "string"},
                "new": {"type": "string"},
            },
            "required": ["path", "old", "new"],
            "additionalProperties": False,
        }
        self.schema = {
            "type": "object",
            "properties": {"edits": {"type": "array", "items": item, "maxItems": MAX_EDITS}},
            "required": ["edits"],
            "additionalProperties": False,
        }


class EditResponseError(ValueError):
    """Retry this answer as a whole, without continuing it or changing provider."""


class EditRefusal(ValueError):
    """A deliberate refusal needs a smaller task, not a JSON formatting hint."""


def request_completion(messages, payload, send, *, online=False):
    """Use structured output only for exact edits. Ordinary chat is unchanged."""
    if not isinstance(messages, EditRequest):
        return send(payload)
    if online:
        options = {"response_format": {
            "type": "json_schema",
            "json_schema": {"name": "ish_edits", "strict": True, "schema": messages.schema},
        }}
    else:
        options = {"format": messages.schema}
        # Also cover manually selected Qwen3 models outside the managed profile.
        if payload["model"].lower().split("/")[-1].startswith("qwen3"):
            options["think"] = False
    try:
        result = send({**payload, **options})
    except RuntimeError as exc:
        # Some OpenAI-compatible servers and older Ollama builds reject schemas.
        # Retry once on the same endpoint, still validating all edits locally.
        if not re.search(r"\bHTTP (?:400|422)\b", str(exc)):
            raise
        fallback = dict(payload)
        if not online:
            fallback.pop("think", None)
            fallback["format"] = "json"
        result = send(fallback)

    answer = result
    if online and isinstance(result, dict):
        choices = result.get("choices")
        answer = choices[0] if isinstance(choices, list) and choices else None
    if not isinstance(answer, dict):
        raise EditResponseError("Не удалось прочитать ответ модели с JSON-заменами.")
    finish = answer.get("finish_reason" if online else "done_reason")
    if finish in ("length", "max_tokens", "max_output_tokens") or answer.get("done") is False:
        raise EditResponseError(
            "Ответ с JSON оборвался до завершения. Сократи изменение до одного небольшого фрагмента."
        )
    message = answer.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if online and isinstance(content, list):
        content = next((part["text"] for part in content if isinstance(part, dict)
                        and isinstance(part.get("text"), str) and part["text"].strip()), "")
    if not isinstance(content, str) or not content.strip():
        raise EditResponseError("Модель не вернула текст с заменами. Нужен короткий ответ в формате JSON.")
    return result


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
    return instruction + 'Если нужного кода нет, верни {"edits":[]}.'


def _distinct_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Повторяющиеся поля в JSON.")
    return result


def _read_edits(response: str) -> list[dict[str, str]]:
    if not isinstance(response, str) or len(response) > MAX_RESPONSE_CHARS:
        raise ValueError(f"Ожидался JSON длиной до {MAX_RESPONSE_CHARS} символов.")
    text = response.lstrip("\ufeff \n\t\r")
    if text.startswith("<think>"):
        _, end, text = text.partition("</think>")
        if not end:
            raise ValueError("Модель не закончила рассуждение. Верни короткий JSON без рассуждений.")
        text = text.lstrip()
    if re.match(r"UNABLE_TO_CREATE_PATCH\b", text, re.IGNORECASE):
        raise EditRefusal(" ".join(text[len("UNABLE_TO_CREATE_PATCH"):].lstrip(": ").split())[:240])
    if not text:
        raise ValueError("Ответ модели пуст. Нужен JSON со списком edits.")

    # Decode once at the first JSON boundary. Never salvage an inner object from
    # a broken array, or choose between two competing answers in the same reply.
    start = re.search(r"[\[{]", text)
    if not start:
        raise ValueError("В ответе нет JSON. Верни только объект edits с полями path, old и new.")
    try:
        data, end = json.JSONDecoder(object_pairs_hook=_distinct_fields).raw_decode(text, start.start())
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Неполный или неверный JSON в строке {exc.lineno}, столбце {exc.colno}. "
            r'Используй \n для переносов и \" для кавычек внутри строк.'
        ) from exc
    except RecursionError as exc:
        raise ValueError("Слишком глубокая вложенность JSON.") from exc

    before, after = text[:start.start()], text[end:]
    outside = before + "\n" + after
    if "```" in outside:
        if (outside.count("```") != 2 or not re.search(r"```(?:json)?\s*\Z", before, re.I)
                or not after.lstrip().startswith("```")):
            raise ValueError("Ожидался один завершённый блок JSON без других блоков кода.")
    if (re.search(r"[{}\[\]]|(?m:^[ \t]*(?:diff --git |--- |\+\+\+ |@@ ))", outside)
            or re.search(r'"[^"\n]*"\s*:\s*\Z', before) or after.lstrip().startswith(",")):
        raise ValueError("Ожидался один JSON с заменами. Удали лишние блоки и примеры.")
    if isinstance(data, dict) and set(data) == {"edits"}:
        edits = data["edits"]
        if edits == []:
            raise EditRefusal("Модель вернула пустой список edits.")
    elif isinstance(data, list):
        edits = data
    elif isinstance(data, dict) and set(data) == {"path", "old", "new"}:
        edits = [data]
    else:
        raise ValueError("Нужно одно поле edits со списком замен.")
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

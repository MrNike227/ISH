# -*- coding: utf-8 -*-
"""Deterministic verification of model-generated self-improvement findings."""
from __future__ import annotations

import ast
import hashlib
import json
import re
import textwrap
from pathlib import Path
from typing import Any


def _normalized_snippet(value: str) -> list[str]:
    value = str(value or "").replace("\r\n", "\n").replace("\r", "\n").strip("\n")
    if not value.strip():
        return []
    return [line.rstrip() for line in textwrap.dedent(value).splitlines()]


def _snippet_positions(source_lines: list[str], snippet_lines: list[str]) -> list[int]:
    if not snippet_lines or len(snippet_lines) > len(source_lines):
        return []
    positions: list[int] = []
    for start in range(len(source_lines) - len(snippet_lines) + 1):
        block = source_lines[start:start + len(snippet_lines)]
        if _normalized_snippet("\n".join(block)) == snippet_lines:
            positions.append(start)
    return positions


def _target_names(node: ast.AST) -> set[str]:
    names: set[str] = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
            names.add(child.id.casefold())
    return names


def _location_scope(
    tree: ast.Module,
    relative_path: str,
    location: str,
    start_line: int,
    end_line: int,
) -> tuple[bool, str]:
    location_text = str(location or "").strip()
    tokens = {token.casefold() for token in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", location_text)}
    file_name = Path(relative_path).name.casefold()
    file_stem = Path(relative_path).stem.casefold()
    if file_name not in location_text.casefold() and file_stem not in tokens:
        return False, "Поле location не указывает проверяемый файл."

    matched = []
    for node in ast.walk(tree):
        name = getattr(node, "name", None)
        if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and name:
            if str(name).casefold() not in tokens:
                continue
            node_start = int(getattr(node, "lineno", 0) or 0)
            node_end = int(getattr(node, "end_lineno", node_start) or node_start)
            if node_start <= start_line and end_line <= node_end:
                matched.append((node_end - node_start, str(name)))

    # Support module-level constants and assignments such as main.py.APP_VERSION.
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign, ast.NamedExpr)):
            node_start = int(getattr(node, "lineno", 0) or 0)
            node_end = int(getattr(node, "end_lineno", node_start) or node_start)
            if node_start <= start_line and end_line <= node_end:
                names = _target_names(node)
                if names.intersection(tokens):
                    matched.append((node_end - node_start, ",".join(sorted(names.intersection(tokens)))))

    if not matched:
        return False, "Заявленное место (класс/функция/переменная) не найдено вокруг указанного фрагмента."
    matched.sort()
    return True, f"Фрагмент найден в {matched[0][1]}: строки {start_line}–{end_line}."


def _replace_snippet_and_parse(
    source: str,
    source_lines: list[str],
    start: int,
    end: int,
    proposed_lines: list[str],
) -> tuple[bool, str]:
    if not proposed_lines:
        return False, "Предлагаемый фрагмент пуст."
    original_line = source_lines[start]
    indent_match = re.match(r"[ \t]*", original_line)
    base_indent = indent_match.group(0) if indent_match else ""
    replacement = [base_indent + line if line else "" for line in proposed_lines]
    result_lines = source_lines[:start] + replacement + source_lines[end:]
    newline = "\r\n" if "\r\n" in source else "\n"
    candidate = newline.join(result_lines)
    if source.endswith(("\n", "\r")):
        candidate += newline
    try:
        ast.parse(candidate, filename="<verified-proposal>")
    except SyntaxError as exc:
        return False, f"Замена не образует корректный Python-код: строка {exc.lineno}, {exc.msg}."
    return True, "Замена сохраняет синтаксическую корректность всего файла."


def verify_suggestion_against_source(
    suggestion: dict[str, Any],
    source: str,
    relative_path: str,
    *,
    require_proposal: bool = True,
) -> dict[str, Any]:
    """Verify one finding against the full, current file (never a truncated prompt excerpt).

    This check proves that the cited code and location exist, that the proposed
    replacement is a real code change, and that replacing it leaves the whole
    module syntactically valid. It does not claim to prove runtime semantics;
    a regression test and user review remain required.
    """
    item = suggestion if isinstance(suggestion, dict) else {}
    required = ("title", "problem", "location", "current", "failure_scenario", "test_strategy")
    if require_proposal:
        required += ("proposed", "benefit")
    missing = [key for key in required if not str(item.get(key, "")).strip()]
    if missing:
        return {"verified": False, "reason": "Не заполнены обязательные доказательства: " + ", ".join(missing)}

    source_text = str(source or "")
    source_hash = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
    try:
        tree = ast.parse(source_text, filename=relative_path)
    except SyntaxError as exc:
        return {
            "verified": False,
            "reason": f"Актуальный файл не разбирается как Python (строка {exc.lineno}); сначала нужна отдельная диагностика синтаксиса.",
            "source_sha256": source_hash,
        }

    current_lines = _normalized_snippet(str(item.get("current", "")))
    proposed_lines = _normalized_snippet(str(item.get("proposed", "")))
    if not current_lines:
        return {"verified": False, "reason": "Модель не указала фрагмент текущего кода.", "source_sha256": source_hash}
    if require_proposal and current_lines == proposed_lines:
        return {"verified": False, "reason": "Предлагаемый фрагмент не отличается от текущего кода.", "source_sha256": source_hash}

    source_lines = source_text.replace("\r\n", "\n").replace("\r", "\n").splitlines()
    positions = _snippet_positions(source_lines, current_lines)
    if not positions:
        return {
            "verified": False,
            "reason": "Заявленный текущий фрагмент не найден в полном актуальном файле. Возможно, проблема уже исправлена или модель её выдумала.",
            "source_sha256": source_hash,
        }

    scopes = []
    rejected_scope_reasons = []
    for start in positions:
        end = start + len(current_lines)
        ok, reason = _location_scope(tree, relative_path, str(item.get("location", "")), start + 1, end)
        if ok:
            scopes.append((start, end, reason))
        else:
            rejected_scope_reasons.append(reason)
    if len(scopes) != 1:
        reason = (
            "Фрагмент найден несколько раз в заявленном месте; точная цель неоднозначна."
            if len(scopes) > 1 else
            (rejected_scope_reasons[0] if rejected_scope_reasons else "Не удалось связать фрагмент с местом в AST.")
        )
        return {"verified": False, "reason": reason, "source_sha256": source_hash}

    start, end, location_reason = scopes[0]
    for key, actual in (("line_start", start + 1), ("line_end", end)):
        supplied = str(item.get(key, "")).strip()
        if supplied:
            try:
                claimed = int(supplied)
            except ValueError:
                return {"verified": False, "reason": f"{key} должен быть целым номером строки.", "source_sha256": source_hash}
            if claimed != actual:
                return {
                    "verified": False,
                    "reason": f"Указанный {key}={claimed} не совпадает с актуальным номером строки {actual}.",
                    "source_sha256": source_hash,
                }

    if require_proposal:
        syntactically_valid, syntax_reason = _replace_snippet_and_parse(
            source_text, source_lines, start, end, proposed_lines,
        )
        if not syntactically_valid:
            return {"verified": False, "reason": syntax_reason, "source_sha256": source_hash}
    else:
        syntax_reason = "Проблема подтверждена по актуальному коду; генерация исправления разрешена только после этой проверки."

    return {
        "verified": True,
        "reason": location_reason + " " + syntax_reason,
        "line_start": start + 1,
        "line_end": end,
        "source_sha256": source_hash,
    }


def verify_suggestions_against_source(
    suggestions: list[dict[str, Any]],
    source: str,
    relative_path: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Return only findings grounded in the actual file plus a rejection summary."""
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    for index, item in enumerate(suggestions[:5], 1):
        result = verify_suggestion_against_source(item, source, relative_path)
        if not result.get("verified"):
            rejected.append({
                "title": str(item.get("title", "") or f"Предложение {index}")[:180],
                "reason": str(result.get("reason", "Не удалось подтвердить проблему."))[:500],
            })
            continue
        accepted_item = dict(item)
        accepted_item.update({
            "verification_status": "verified",
            "verification_reason": str(result["reason"]),
            "verified_line_start": str(result["line_start"]),
            "verified_line_end": str(result["line_end"]),
            "source_sha256": str(result["source_sha256"]),
        })
        accepted.append(accepted_item)
    return accepted, {
        "checked": min(len(suggestions), 5),
        "accepted": len(accepted),
        "rejected": rejected,
    }


def revalidate_suggestion_before_patch(
    suggestion: dict[str, Any],
    current_source: str,
    relative_path: str,
) -> tuple[bool, str]:
    """Reject an old finding if its source file changed after analysis."""
    if str(suggestion.get("verification_status", "")) != "verified":
        return False, "Предложение не прошло проверку актуального кода. Запусти анализ повторно."
    actual_hash = hashlib.sha256(str(current_source or "").encode("utf-8")).hexdigest()
    expected_hash = str(suggestion.get("source_sha256", "")).strip()
    if not expected_hash or actual_hash != expected_hash:
        return False, "Файл изменился после анализа. Старое предложение больше нельзя применять — запусти анализ повторно."
    result = verify_suggestion_against_source(suggestion, current_source, relative_path)
    if not result.get("verified"):
        return False, str(result.get("reason", "Проблема больше не подтверждается актуальным кодом."))
    return True, str(result.get("reason", "Проверка актуального кода пройдена."))



def parse_model_change_proposals(response: str, expected_count: int) -> dict[int, dict[str, str]]:
    """Parse the second-stage code changes; indices refer to already verified findings."""
    if not isinstance(response, str) or not response.strip():
        raise ValueError("Модель не вернула варианты исправления после проверки проблемы.")
    text = response.strip().lstrip("\ufeff")
    payload = None
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            candidate, _end = decoder.raw_decode(text[index:])
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict) and "changes" in candidate:
            payload = candidate
            break
    if not isinstance(payload, dict) or not isinstance(payload.get("changes"), list):
        raise ValueError("Второй этап должен вернуть JSON-объект с массивом changes.")
    maximum = max(0, min(int(expected_count), 5))
    result: dict[int, dict[str, str]] = {}
    for item in payload["changes"][:maximum]:
        if not isinstance(item, dict):
            continue
        index = item.get("index")
        if type(index) is not int or index < 1 or index > maximum:
            continue
        proposed = str(item.get("proposed", "")).strip()[:1800]
        benefit = str(item.get("benefit", "")).strip()[:1800]
        if not proposed or not benefit or index in result:
            continue
        result[index] = {"proposed": proposed, "benefit": benefit}
    return result



def verify_model_finding_verdicts(
    response: str,
    candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Accept semantic review verdicts only when they cite the exact verified source anchor."""
    if not isinstance(response, str) or not response.strip():
        raise ValueError("Независимый ревизор не вернул заключение по найденным проблемам.")
    text = response.strip().lstrip("\ufeff")
    payload = None
    decoder = json.JSONDecoder()
    for offset, char in enumerate(text):
        if char != "{":
            continue
        try:
            candidate, _end = decoder.raw_decode(text[offset:])
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, dict) and "verdicts" in candidate:
            payload = candidate
            break
    if not isinstance(payload, dict) or not isinstance(payload.get("verdicts"), list):
        raise ValueError("Независимый ревизор должен вернуть JSON-массив verdicts.")

    by_index: dict[int, dict[str, Any]] = {}
    rejected: list[dict[str, str]] = []
    for verdict in payload["verdicts"][:max(1, min(len(candidates), 5))]:
        if not isinstance(verdict, dict):
            continue
        index = verdict.get("index")
        if type(index) is not int or index < 1 or index > len(candidates) or index in by_index:
            continue
        by_index[index] = verdict

    accepted: list[dict[str, Any]] = []
    for index, finding in enumerate(candidates, 1):
        verdict = by_index.get(index)
        title = str(finding.get("title", f"Кандидат {index}"))[:180]
        if verdict is None:
            rejected.append({"title": title, "reason": "Независимый ревизор не вынес отдельного заключения."})
            continue
        reason = str(verdict.get("reason", "")).strip()
        if verdict.get("confirmed") is not True:
            rejected.append({
                "title": title,
                "reason": reason[:500] or "Независимый ревизор не подтвердил причинно-следственную связь.",
            })
            continue
        evidence = _normalized_snippet(str(verdict.get("evidence", "")))
        expected_evidence = _normalized_snippet(str(finding.get("current", "")))
        if not evidence or evidence != expected_evidence:
            rejected.append({
                "title": title,
                "reason": "Ревизор не подтвердил проблему точной цитатой проверенного участка кода.",
            })
            continue
        if len(reason) < 20:
            rejected.append({
                "title": title,
                "reason": "Заключение ревизора слишком краткое и не объясняет причинно-следственную связь.",
            })
            continue
        accepted.append(dict(finding))
    return accepted, rejected

"""Role selection and deterministic coordination for self-development."""
from __future__ import annotations

import json
import math

# Keep the keys of previously saved architect, coder and reviewer models.
MODEL_ROLES = {
    "analyst": "Аналитик",
    "architect": "Архитектор",
    "coder": "Разработчик",
    "tester": "Тестировщик",
    "reviewer": "Критик",
}
ROLE_NAMES = {**MODEL_ROLES, "evaluator": "Оценщик", "coordinator": "Координатор"}


def role_prompt(role: str, instruction: str) -> str:
    return f"РОЛЬ: {MODEL_ROLES[role].upper()}. {instruction}"


def message_role(messages: list) -> str:
    """Only the fixed system header can select a configured model."""
    if not messages or messages[0].get("role") != "system":
        return ""
    header = str(messages[0].get("content", "")).partition(".")[0]
    for key, name in MODEL_ROLES.items():
        if header == f"РОЛЬ: {name.upper()}":
            return key
    return ""


def role_model(config: dict, messages: list) -> str:
    key = message_role(messages)
    return str(config.get(f"developer_{key}_model") or "").strip() if key else ""


def architecture_plan(response: str) -> dict | None:
    """A deliberate rejection stops the task. An invalid reply is a failed attempt."""
    try:
        text = response.strip() if isinstance(response, str) else ""
        if text.startswith(("```json\n", "```\n")) and text.endswith("```"):
            text = text.partition("\n")[2][:-3]
        plan = json.loads(text)
    except (ValueError, TypeError):
        raise ValueError("Архитектор вернул некорректный JSON.") from None
    if isinstance(plan, dict) and plan.get("proceed") is False:
        return None
    keys = ("plan", "contract")
    if (not isinstance(plan, dict) or plan.get("proceed") is not True
            or not all(isinstance(plan.get(k), str) and 0 < len(plan[k].strip()) <= 1600 for k in keys)):
        raise ValueError("Архитектор не подтвердил план и ожидаемое поведение.")
    return {k: plan[k].strip() for k in keys}


def critic_approved(review_data: object) -> bool:
    """Require an explicit approval and an empty structured findings list."""
    return (
        isinstance(review_data, dict)
        and review_data.get("approved") is True
        and isinstance(review_data.get("findings"), list)
        and not review_data["findings"]
    )


def quality_gate(report: dict) -> bool:
    """An autonomous candidate must meet all measured criteria regardless of model opinions."""
    base = report.get("baseline", {})
    timing = report.get("performance", {})
    percent = timing.get("percent")
    return bool(report.get("sandboxed") is True and base.get("passed") is True
                and report.get("passed") is True and report.get("tests_exit_code") == 0
                and report.get("failures") == report.get("errors") == 0
                and report.get("tests_run", 0) >= base.get("tests_run", 0) > 0
                and timing.get("count", 0) > 0 and type(percent) in (float, int)
                and math.isfinite(percent) and -100 <= percent <= 20)


def evaluate(report: dict, *, autonomous: bool) -> tuple[bool, str]:
    before = report.get("baseline", {}).get("tests_run")
    after = report.get("tests_run", 0)
    counts = f"Тестов {before} → {after}" if before is not None else f"Тестов {after}"
    if (report.get("passed") is not True or type(after) is not int or after <= 0
            or report.get("tests_exit_code") != 0 or report.get("failures") != 0 or report.get("errors") != 0):
        return False, counts + ". Проверки не пройдены."
    if autonomous and not quality_gate(report):
        return False, counts + ". Не выполнены требования к сравнению сборок в Sandbox."
    if before is not None and after < before:
        return False, counts + ". Число тестов уменьшилось."
    return True, counts + ". Проверки пройдены."

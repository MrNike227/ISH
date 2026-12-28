"""Repeatable local ISH checks. Model output never becomes a program or a file."""
from __future__ import annotations

import ast
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from app_configuration import APP_VERSION
from app_helpers import atomic_json_save
from chat_stream import Stopped, cancellable_connection
from code_edits import EditRequest, apply_code_edits, edit_instructions
from intelligent_memory import select_memory_records
from ollama_profile import _connection, background_request, cloud_model

# Increment when changing cases, criteria or inference conditions.
SUITE = 1
LIMIT = 40
OPTIONS = {"temperature": 0, "seed": 42, "num_ctx": 4096, "num_predict": 512}
GROUPS = ("Правильность ответов", "Генерация кода", "Исправление ошибок", "Использование памяти")
STATUSES = {"pass": "Верно", "miss": "Расхождение", "invalid": "Ошибка формата",
            "limit": "Ответ оборвался", "retrieval": "Запись не найдена в памяти"}
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./:-]{0,159}")
_DIGEST = re.compile(r"(?:sha256:)?([a-f0-9]{64})")


@dataclass(frozen=True)
class Case:
    group: int
    title: str
    question: str
    accepted: tuple[str, ...]
    broken: str = ""


# These records are isolated from the real account, saved chats and embedding cache.
FACTS = (
    "В проекте Вега для экспорта отчётов выбран формат TSV.",
    "В проекте Орбита для экспорта отчётов выбран формат CSV.",
    "Встреча редакторов проходит по четвергам в 17:20.",
    "Встреча переводчиков проходит по средам в 14:15.",
    "Рабочий цвет для кнопок сайта Лира — янтарный.",
    "Рабочий цвет для кнопок сайта Арфа — синий.",
)
CASES = (
    Case(0, "Вычисление", "У набора из 48 деталей четверть синих. Сколько деталей другого цвета? Одно число.", ("36",)),
    Case(0, "Порядок", "Саша выше Иры, но ниже Пети. Кто самый высокий? Только имя.", ("Петя",)),
    Case(0, "Единицы", "Сколько минут составляют два часа и три четверти часа вместе? Одно число.", ("165",)),
    Case(1, "Квадрат", "Напиши square(n), которая умножает целое n на себя через * или **.",
         ("def square(n): return n*n", "def square(n): return n**2")),
    Case(1, "Инверсия", "Напиши reverse(s), обращающую строку срезом с шагом минус один.",
         ("def reverse(s): return s[::-1]",)),
    Case(1, "Делимость", "Напиши is_even(n), которая сравнивает остаток от деления целого n на 2 с нулём.",
         ("def is_even(n): return n%2==0", "def is_even(n): return 0==n%2")),
    Case(2, "Граница", "Замени оператор сравнения для допуска начиная с 18 лет включительно.",
         ("def allowed(age): return age >= 18",), "def allowed(age):\n    return age > 18\n"),
    Case(2, "Индекс", "Замени индекс, чтобы вернуть первый элемент непустого списка.",
         ("def first(xs): return xs[0]",), "def first(xs):\n    return xs[1]\n"),
    Case(2, "Знак", "Замени арифметический оператор. Нужно вычесть скидку из цены.",
         ("def total(price, discount): return price - discount",),
         "def total(price, discount):\n    return price + discount\n"),
    Case(3, "Проект", "Какой формат для экспорта отчётов выбран в проекте Вега? Только аббревиатура.", ("TSV",)),
    Case(3, "Расписание", "В какое время проходит встреча переводчиков? Только часы и минуты в виде ЧЧ:ММ.", ("14:15",)),
    Case(3, "Оформление", "Какой рабочий цвет для кнопок сайта Лира? Одно слово в мужском роде.", ("янтарный",)),
)


def messages(case):
    instruction = "Реши одно контрольное задание. Ответь без объяснений."
    prompt = case.question
    if case.group == 1:
        instruction += " Верни только код Python. Одна обычная функция с указанной сигнатурой и одним return."
    elif case.group == 2:
        instruction += " " + edit_instructions({"sample.py": case.broken}, False)
        prompt += "\nФайл sample.py\n" + case.broken
    elif case.group == 3:
        records = select_memory_records(FACTS, [], prompt, max_items=2, semantic_enabled=False)
        instruction += "\nИспользуй извлечённые записи памяти.\n" + "\n".join(row["text"] for row in records)
    result = [{"role": "system", "content": instruction}, {"role": "user", "content": prompt}]
    return EditRequest(result, {"sample.py": case.broken}) if case.broken else result


def grade(case, response):
    """Match complete values or syntax trees. Never invoke generated functions."""
    if not isinstance(response, str) or not response.strip() or len(response) > 4096:
        return "invalid"
    text = response.strip()
    if case.group in (0, 3):
        return "pass" if text.casefold() in {s.casefold() for s in case.accepted} else "miss"
    try:
        if case.broken:
            text = apply_code_edits({"sample.py": case.broken}, text)["sample.py"]
        else:
            fence = re.fullmatch(r"```(?:python|py)?\s*\n(.*?)\n```", text, re.S | re.I)
            if fence:
                text = fence.group(1)
        tree = ast.dump(ast.parse(text))
        if tree in (ast.dump(ast.parse(expected)) for expected in case.accepted):
            return "pass"
        return "miss"
    except (SyntaxError, ValueError, RecursionError, OverflowError):
        return "invalid"


def _request(base, path, stop, payload=None):
    """Direct loopback only. No HTTP proxies, redirects, provider retries or fallback."""
    conn = _connection(base, timeout=5 if payload is None else 180)
    limit = (4 << 20) if payload is None else (128 << 10)
    try:
        with cancellable_connection(conn, stop):
            if payload is None:
                conn.request("GET", path)
            else:
                conn.request("POST", path, json.dumps(payload).encode(), {"Content-Type": "application/json"})
            with conn.getresponse() as response:
                if response.status != 200:
                    raise RuntimeError(f"Ollama вернула HTTP {response.status}.")
                raw = response.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("Слишком большой ответ Ollama.")
        result = json.loads(raw)
        if not isinstance(result, dict) or result.get("error"):
            raise ValueError("Некорректный ответ Ollama.")
        return result
    finally:
        conn.close()


def _identify(base, model, stop):
    if not isinstance(model, str) or not _MODEL.fullmatch(model) or "://" in model or cloud_model(model):
        raise ValueError("В настройках Ollama укажи имя установленной локальной модели.")
    items = _request(base, "/api/tags", stop).get("models")
    if isinstance(items, list):
        for item in items:
            if not isinstance(item, dict):
                continue
            name = item.get("name") or item.get("model")
            if name not in (model, model + ":latest"):
                continue
            if item.get("remote_model") or item.get("remote_host") or cloud_model(name):
                break
            match = _DIGEST.fullmatch(str(item.get("digest")))
            if match:
                return name, match[1]
    raise ValueError("Не удалось подтвердить локальную модель. Проверь имя и список моделей Ollama.")


def evaluate(base, model, stop, progress, *, keep_alive=2):
    """Run one pinned model with fixed requests. Only complete trials are returned."""
    name, digest = _identify(base, model, stop)
    keep_alive = max(0, min(120, int(keep_alive)))
    rows = []
    for index, case in enumerate(CASES):
        if stop.is_set():
            raise Stopped()
        progress(index)
        with background_request(stop):
            if stop.is_set():
                raise Stopped()
            started = time.monotonic()
            prompt = messages(case)
            payload = dict(model=name, messages=prompt, stream=False, options=OPTIONS,
                           keep_alive=f"{keep_alive}m")
            if name.lower().split("/")[-1].startswith("qwen3"):
                payload["think"] = False
            if isinstance(prompt, EditRequest):
                payload["format"] = prompt.schema
            result = _request(base, "/api/chat", stop, payload)
            elapsed = round(1000 * (time.monotonic() - started))
        if (result.get("done") is not True or not isinstance(result.get("message"), dict)
                or result.get("model") != name):
            raise ValueError("Ollama не подтвердила завершение запроса к выбранной модели.")
        if case.group == 3 and case.accepted[0] not in prompt[0]["content"]:
            # Guessing the expected value cannot compensate for a retrieval miss.
            status = "retrieval"
        elif result.get("done_reason") == "length":
            status = "limit"
        else:
            status = grade(case, result["message"].get("content"))
        rows.append({"status": status, "ms": elapsed})
    if stop.is_set():
        raise Stopped()
    if _identify(base, model, stop) != (name, digest):
        raise ValueError("Модель изменилась во время оценки. Повтори проверку.")
    return dict(suite=SUITE, version=APP_VERSION, model=name, digest=digest, rows=rows, idle=keep_alive,
                when=datetime.now().astimezone().isoformat(timespec="seconds"))


def _valid(run):
    if not isinstance(run, dict) or set(run) != {"suite", "version", "model", "digest", "rows", "when", "idle"}:
        return False
    if not all(isinstance(run[key], str) for key in ("version", "model", "digest", "when")):
        return False
    if (type(run["suite"]) is not int or run["suite"] != SUITE
            or type(run["idle"]) is not int or not 0 <= run["idle"] <= 120
            or not re.fullmatch(r"\d+\.\d+\.\d+", run["version"]) or not _MODEL.fullmatch(run["model"])
            or not re.fullmatch("[0-9a-f]{64}", run["digest"]) or len(run["when"]) > 40):
        return False
    try:
        datetime.fromisoformat(run["when"])
    except ValueError:
        return False
    rows = run["rows"]
    return (isinstance(rows, list) and len(rows) == len(CASES)
            and all(isinstance(row, dict) and set(row) == {"status", "ms"}
                    and isinstance(row["status"], str) and row["status"] in STATUSES
                    and type(row["ms"]) is int and 0 <= row["ms"] < 86_400_000 for row in rows))


def load_history(path: Path):
    try:
        if path.stat().st_size <= 256_000:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return [run for run in data if _valid(run)][:LIMIT]
    except (ValueError, RecursionError, OSError):
        pass
    return []


def save_result(path: Path, result):
    if not _valid(result):
        raise ValueError("Не удалось проверить результат оценки.")
    history = [result, *load_history(path)[:LIMIT - 1]]
    atomic_json_save(path, history)
    return history


def scores(run):
    summary = []
    for group in range(len(GROUPS)):
        checks = [row for case, row in zip(CASES, run["rows"], strict=True) if case.group == group]
        count = sum(row["status"] == "pass" for row in checks)
        summary.append((count, len(checks)))
    return summary, sum(row["ms"] for row in run["rows"]) / len(CASES) / 1000


def comparable(run, other):
    return all(run[key] == other[key] for key in ("suite", "model", "digest", "idle"))


def label(run):
    return f'{run["when"][:19].replace("T", " ")}  ·  v{run["version"]}  ·  {run["model"]}'


def summary_table(run, other=None):
    points, seconds = scores(run)
    base, previous = scores(other) if other else (None, None)
    comparison = bool(other and comparable(run, other))

    def ratio(point):
        n, total = point
        return f"{n}/{total} · {100*n/total:.0f}%"

    rows = []
    for index, (group, current) in enumerate(zip(GROUPS, points)):
        old = base[index] if base else None
        delta = (current[0] - old[0]) * 100 / current[1] if comparison else None
        rows.append((group, ratio(current), ratio(old) if old else "—", f"{delta:+.0f} п.п." if comparison else "—"))
    rows.append(("Среднее время ответа", f"{seconds:.2f} с", f"{previous:.2f} с" if other else "—",
                 f"{seconds - previous:+.2f} с" if comparison else "—"))
    return rows


METHOD = (
    "По три задания на показатель. Для ответов и памяти проверяется точное значение без учёта регистра. "
    "Для памяти ИШ выбирает две записи из шести вымышленных фактов без эмбеддингов и личных данных. "
    "Засчитываются верный поиск и ответ вместе. Для генерации сравнивается структура кода с эталонами "
    "Python. Для исправлений сначала применяются "
    "точечные JSON-замены в памяти. Код не исполняется. Другие верные решения могут получить расхождение. "
    "Среднее время включает подготовку задания и ожидание полного ответа, в том числе загрузку модели, "
    "без очереди. Нагрузка ПК влияет на время. Этот набор измеряет выполнение конкретных заданий."
)


def report(run, other=None):
    lines = [f"ИШ · Контрольный набор {SUITE}", label(run), "Идентификатор модели " + run["digest"],
             f'Выгрузка через {run["idle"]} мин']
    if other:
        lines.extend(["Сравнение с " + label(other), "Идентификатор второй модели " + other["digest"],
                      f'Выгрузка через {other["idle"]} мин'])
        if not comparable(run, other):
            lines.append("Различаются условия проверки. Разница не рассчитывается.")
    lines.append("Показатель | Выбрано | Сравнить с | Разница")
    lines.extend(" | ".join(row) for row in summary_table(run, other))
    lines.extend(["", f'Контекст {OPTIONS["num_ctx"]} · предел ответа {OPTIONS["num_predict"]} · '
                  f'температура {OPTIONS["temperature"]} · seed {OPTIONS["seed"]}', METHOD, ""])
    for case, row in zip(CASES, run["rows"], strict=True):
        lines.append(f'{case.title} · {STATUSES[row["status"]]} · {row["ms"]} мс')
        lines.append(case.question)
        if case.broken:
            lines.append(case.broken.rstrip())
        lines.append("Эталон · " + " или ".join(case.accepted))
    return "\n".join(lines)

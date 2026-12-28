from concurrent.futures import ThreadPoolExecutor
from typing import Literal
from uuid import uuid4

from .core import Model, NeedReview, UserError, ask_model
from .report import build_logic
from .sources import count, explain, names_of, plain_rows, read, resolve_mart
from .sql import bind_mart


ATTEMPTS = 3
SAMPLE_ROWS = 20
SPEC_LIMIT = 30000


class Hypothesis(Model):
    title: str
    description: str
    severity: Literal["low", "medium", "high"]


class Hypotheses(Model):
    checks: list[Hypothesis]


class CheckQuery(Model):
    possible: bool
    sql: str
    reason: str


HYPOTHESES_TASK = (
    "Составь от 8 до 20 логических проверок итоговой витрины по методологии. "
    "Каждая проверка описывает нарушение, которое можно найти запросом только к этой витрине. "
    "Проверь арифметику показателей, связь итогов с составными частями, знаки и допустимые границы, "
    "пустые ключи, дубли организации и периода, пропуски периодов, нарастающие итоги. "
    "Используй только показатели из методологии и колонки витрины. Не повторяй проверки. "
    "title короткий, description содержит точное правило на обычном языке."
)
QUERY_TASK = (
    "Переведи проверку в один запрос SELECT на указанном диалекте. "
    "Запрос читает только таблицу mart и возвращает строки с нарушениями. "
    "Если нарушений нет, запрос возвращает 0 строк. "
    "Выводи ключи организации и периода, сравниваемые значения и отклонение. "
    "Денежные суммы сравнивай с допуском 0.01, защищай деление от нуля, учитывай NULL. "
    "Не используй LIMIT. Если колонок недостаточно, верни possible=false, пустой sql и причину. "
    "Если передана ошибка прошлой попытки, исправь ее."
)


def intake(ctx):
    for file in ctx.request["files"]:
        document = ctx.library.save(file["name"], file["kind"], file["text"], "Файл пользователя")
        if file["kind"] == "spec":
            ctx.state.setdefault("specs", []).append(document)
    ctx.state["mart"] = resolve_mart(ctx)


def find_spec(ctx):
    if ctx.state.get("specs"):
        ctx.log("Методология приложена пользователем")
        return
    answer = ctx.answer("spec")
    if answer:
        files = [(file["name"], file["text"]) for file in answer["files"]]
        if answer["text"]:
            files.append(("Методология из ответа.txt", answer["text"]))
        ctx.state["specs"] = [ctx.library.save(name, "spec", text, "Ответ пользователя")
                              for name, text in files]
        if ctx.state["specs"]:
            return
    mart = ctx.state["mart"]
    about = {"mart": mart["name"], "tables": mart["tables"], "columns": list(mart["columns"])}
    found = ctx.library.find("spec", names_of(mart), about)
    if found:
        ctx.state["specs"] = [found["id"]]
        ctx.log("Методология найдена", {"name": found["name"], "place": found["place"]})
        return
    ctx.ask("spec", "Не нашла методологию этой витрины в базе знаний и git. "
            "Приложите файл с ТЗ или опишите правила расчета текстом.", "spec")


def generate(ctx):
    mart = ctx.state["mart"]
    text = ctx.library.excerpt(ctx.state["specs"], " ".join([mart["name"], *mart["columns"]]), SPEC_LIMIT)
    result = ask_model(HYPOTHESES_TASK, {"columns": mart["columns"], "methodology": text}, Hypotheses)
    checks = []
    for item in result.checks:
        checks.append({"id": uuid4().hex, "title": item.title, "description": item.description,
                       "severity": item.severity, "source": "agent", "enabled": True, "sql": "", "note": ""})
    if not checks:
        raise UserError("Модель не предложила проверок, повторите шаг")
    ctx.state["checks"] = checks
    ctx.log("Гипотезы составлены", {"checks": [item["title"] for item in checks]})


def prepare(profiles, mart, sql):
    profile = profiles[mart["profile"]]
    prepared = bind_mart(sql, profile.dialect, mart)
    explain(profile, prepared)
    return prepared


def write_query(ctx, check):
    mart = ctx.state["mart"]
    profile = ctx.profiles[mart["profile"]]
    previous = ""
    error = ""
    for attempt in range(ATTEMPTS):
        data = {"dialect": profile.dialect, "columns": mart["columns"], "title": check["title"],
                "rule": check["description"], "previous_sql": previous, "error": error}
        answer = ask_model(QUERY_TASK, data, CheckQuery)
        if not answer.possible:
            return {**check, "enabled": False, "note": answer.reason or "Недостаточно данных в витрине"}
        previous = answer.sql
        try:
            prepare(ctx.profiles, mart, answer.sql)
            return {**check, "sql": answer.sql}
        except ValueError as problem:
            error = str(problem)
    return {**check, "sql": previous, "enabled": False, "note": error}


def write_queries(ctx):
    def work(check):
        return write_query(ctx, check)

    with ThreadPoolExecutor(max_workers=4) as pool:
        ctx.state["checks"] = list(pool.map(work, ctx.state["checks"]))
    ready = sum(1 for check in ctx.state["checks"] if check["enabled"])
    ctx.log("SQL подготовлен", {"ready": ready, "total": len(ctx.state["checks"])})


def review(ctx):
    if not ctx.state.get("reviewed"):
        raise NeedReview()


def run_check(ctx, check):
    result = {"id": check["id"], "status": "skipped", "count": 0, "rows": [], "error": ""}
    if not check["enabled"]:
        return result
    mart = ctx.state["mart"]
    profile = ctx.profiles[mart["profile"]]
    try:
        sql = bind_mart(check["sql"], profile.dialect, mart)
        result["count"] = count(profile, sql)
        if result["count"]:
            result["rows"] = plain_rows(read(profile, sql, SAMPLE_ROWS))
        result["status"] = "fail" if result["count"] else "pass"
    except Exception as error:
        result["status"] = "error"
        result["error"] = str(error)[:600]
    return result


def run_checks(ctx):
    def work(check):
        return run_check(ctx, check)

    with ThreadPoolExecutor(max_workers=4) as pool:
        ctx.state["results"] = list(pool.map(work, ctx.state["checks"]))
    summary = {}
    for item in ctx.state["results"]:
        summary[item["status"]] = summary.get(item["status"], 0) + 1
    ctx.log("Проверки выполнены", summary)


def finish(ctx):
    ctx.state["report"] = build_logic(ctx.state)


STEPS = [
    ("Чтение витрины", intake),
    ("Поиск методологии", find_spec),
    ("Гипотезы", generate),
    ("Подготовка SQL", write_queries),
    ("Выбор проверок", review),
    ("Выполнение проверок", run_checks),
    ("Отчет", finish),
]
REVIEW_STEP = 4

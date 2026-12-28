import re
from typing import Literal

from .build_code import extract_build
from .compare import compare, load, mart_sql, reference_sql
from .core import Model, ask_model
from .drilldown import localize
from .report import build_reconcile
from .sources import explain, names_of, resolve_mart, resolve_tables
from .sql import guess_dialect, sources, split_name


ATTEMPTS = 3


class Key(Model):
    title: str
    role: Literal["organization", "period", "other"]
    mart_expression: str
    reference_expression: str


class Metric(Model):
    title: str
    mart_expression: str
    reference_expression: str


class Group(Model):
    title: str
    reference: str
    mart_filter: str
    reference_filter: str
    keys: list[Key]
    metrics: list[Metric]


class Plan(Model):
    groups: list[Group]
    unverified: list[str]


PLAN_TASK = (
    "Составь план сверки продуктовой витрины с вторичными витринами. "
    "Одна группа сравнивает показатели витрины с одной вторичной витриной, имя которой передается в reference. "
    "Ключи определи сам, обычно это медицинская организация и отчетный период. "
    "Для ключей напиши выражения без агрегатов, для метрик обязательно с агрегатом, например sum(amount). "
    "Приведи ключи обеих сторон к одному типу и одной детализации, период к первой дате месяца, если данные помесячные. "
    "mart_expression использует только колонки витрины, reference_expression только колонки этой вторичной витрины. "
    "mart_filter и reference_filter содержат условие WHERE без слова WHERE или пустую строку. "
    "Перенеси в reference_filter фильтры, которые применяются в коде сборки. "
    "Не складывай доли, проценты и нарастающие итоги, вычисляй их из числителя и знаменателя. "
    "Справочники и таблицы без показателей не сверяй. Показатели, которые нельзя сопоставить, перечисли в unverified. "
    "Используй диалекты mart_dialect и dialect вторичной витрины. "
    "Если передана ошибка или подсказка, учти ее."
)


def intake(ctx):
    ctx.state["specs"] = []
    for file in ctx.request["files"]:
        document = ctx.library.save(file["name"], file["kind"], file["text"], "Файл пользователя")
        if file["kind"] == "spec":
            ctx.state["specs"].append(document)
        elif not ctx.state.get("code"):
            set_code(ctx, file["text"], file["name"])
    ctx.state["mart"] = resolve_mart(ctx)
    if ctx.state["mart"]["sql"]:
        sql = ctx.request["mart"]
        ctx.state["code"] = {"sql": sql.strip().rstrip(";"), "dialect": guess_dialect(sql), "source": "Запрос витрины"}


def set_code(ctx, text, source):
    mart = ctx.state.get("mart")
    name = mart["name"] if mart else ctx.request["mart"].strip()
    code = extract_build(text, name, strict=False)
    if code:
        ctx.state["code"] = {**code, "source": source}
    return bool(code)


def require_code(ctx, can_skip):
    if ctx.state.get("code"):
        return True
    if ctx.state.get("code_skipped"):
        return False
    message = "Не нашла код сборки витрины в базе знаний и git. "
    answer = ctx.answer("code")
    if answer:
        if answer["skip"]:
            ctx.state["code_skipped"] = True
            return False
        files = [(file["name"], file["text"]) for file in answer["files"]]
        if answer["text"]:
            files.append((f"{ctx.state['mart']['name']}.sql", answer["text"]))
        for name, text in files:
            if set_code(ctx, text, name):
                ctx.library.save(name, "sql", text, "Ответ пользователя")
                return True
        message = "В ответе не удалось найти один запрос сборки этой витрины. "
    else:
        mart = ctx.state["mart"]
        about = {"mart": mart["name"], "columns": list(mart["columns"])}
        found = ctx.library.find("sql", names_of(mart), about)
        if found and set_code(ctx, found["text"], f"{found['place']}, {found['name']}"):
            ctx.log("Код сборки найден", {"name": found["name"], "place": found["place"]})
            return True
    ctx.ask("code", message + "Пришлите файл или текст SQL без шаблонов Jinja.", "sql", can_skip=can_skip)


def find_references(ctx):
    names = [name for name in re.split(r"[\s,;]+", ctx.request["references"].strip()) if name]
    if not names:
        require_code(ctx, can_skip=False)
        code = ctx.state["code"]
        names = sources(code["sql"], code["dialect"])
    references = ctx.state.setdefault("references", {})
    for name in dict.fromkeys(names):
        split_name(name)
        if name not in references:
            profile_id, tables = resolve_tables(ctx, [name])
            references[name] = {"profile": profile_id, **tables[name]}


def check_plan(ctx, plan):
    mart = ctx.state["mart"]
    mart_profile = ctx.profiles[mart["profile"]]
    groups = []
    errors = []
    for group in plan.groups:
        data = group.model_dump()
        try:
            if data["reference"] not in ctx.state["references"]:
                raise ValueError("Неизвестная вторичная витрина")
            if not data["keys"] or not data["metrics"]:
                raise ValueError("В группе нужны ключи и показатели")
            titles = {item["title"] for item in data["metrics"]}
            if len(titles) != len(data["metrics"]):
                raise ValueError("Названия показателей в группе повторяются")
            reference = ctx.state["references"][data["reference"]]
            profile = ctx.profiles[reference["profile"]]
            explain(mart_profile, mart_sql(mart_profile, mart, data))
            explain(profile, reference_sql(profile, reference, data))
            groups.append(data)
        except ValueError as error:
            errors.append(f"{data['title']}, {error}")
    return groups, errors


def make_plan(ctx):
    answer = ctx.answer("plan")
    if answer:
        ctx.state["hint"] = answer["text"]
    mart = ctx.state["mart"]
    references = {}
    for name, item in ctx.state["references"].items():
        references[name] = {"dialect": ctx.profiles[item["profile"]].dialect, "columns": item["columns"]}
    code = ctx.state.get("code") or {"sql": ""}
    about = " ".join([mart["name"], *mart["columns"]])
    data = {"mart": mart["name"], "mart_dialect": ctx.profiles[mart["profile"]].dialect,
            "mart_columns": mart["columns"], "references": references, "build_sql": code["sql"][:30000],
            "methodology": ctx.library.excerpt(ctx.state["specs"], about, 15000),
            "hint": ctx.state.get("hint", ""), "error": ""}
    for attempt in range(ATTEMPTS):
        plan = ask_model(PLAN_TASK, data, Plan)
        groups, errors = check_plan(ctx, plan)
        if groups and not errors:
            break
        data["error"] = "; ".join(errors) or "План не содержит групп"
        data["previous_plan"] = plan.model_dump()
    if not groups:
        ctx.ask("plan", "Не удалось сопоставить показатели витрины и ФВ. Напишите соответствие обычным текстом, "
                "например: доход в витрине равен сумме amount в ФВ по организации и месяцу.", "text")
    ctx.state["groups"] = groups
    ctx.state["unverified"] = plan.unverified + errors
    ctx.log("План сверки готов", {"groups": [item["title"] for item in groups]})


def compare_group(ctx, group):
    mart = ctx.state["mart"]
    reference = ctx.state["references"][group["reference"]]
    mart_profile = ctx.profiles[mart["profile"]]
    profile = ctx.profiles[reference["profile"]]
    left = mart_sql(mart_profile, mart, group)
    right = reference_sql(profile, reference, group)
    result = {"mart_sql": left, "reference_sql": right}
    try:
        actual = load(mart_profile, left, len(group["keys"]), len(group["metrics"]))
        expected = load(profile, right, len(group["keys"]), len(group["metrics"]))
    except Exception as error:
        return {**result, "status": "error", "error": str(error)[:600]}
    titles = [item["title"] for item in group["metrics"]]
    result.update(compare(actual, expected, group, titles))
    result["mart_keys"] = [" | ".join(key) for key in list(actual)[:5]]
    result["reference_keys"] = [" | ".join(key) for key in list(expected)[:5]]
    return result


def compare_groups(ctx):
    if "plan" in ctx.state.get("answers", {}):
        make_plan(ctx)
    results = [compare_group(ctx, group) for group in ctx.state["groups"]]
    different = [item for item in results if item["status"] in ("fail", "empty") and not item["common"]
                 and item["mart_keys"] and item["reference_keys"]]
    if different and not ctx.state.get("replanned"):
        ctx.state["replanned"] = True
        examples = [{"mart": item["mart_keys"], "reference": item["reference_keys"]} for item in different]
        previous = ctx.state.get("hint", "")
        ctx.state["hint"] = f"{previous} Ключи не совпали по формату, приведи их к одному виду, примеры {examples}"
        ctx.log("Ключи не совпали, уточняю план", {"examples": examples})
        make_plan(ctx)
        results = [compare_group(ctx, group) for group in ctx.state["groups"]]
    ctx.state["comparisons"] = results
    ctx.log("Сверка выполнена", {group["title"]: result["status"]
                                  for group, result in zip(ctx.state["groups"], results)})


def find_error(ctx):
    failed = [index for index, item in enumerate(ctx.state["comparisons"]) if item["status"] == "fail"]
    ctx.state["localization"] = []
    if not failed:
        ctx.log("Расхождений нет, глубокий анализ не нужен")
        return
    if require_code(ctx, can_skip=True):
        try:
            ctx.state["localization"] = localize(ctx, failed)
        except ValueError as error:
            ctx.state["unverified"].append(f"Глубокий анализ не выполнен, {error}")


def finish(ctx):
    ctx.state["report"] = build_reconcile(ctx.state)


STEPS = [
    ("Чтение витрины", intake),
    ("Поиск ФВ", find_references),
    ("План сверки", make_plan),
    ("Сверка данных", compare_groups),
    ("Поиск места ошибки", find_error),
    ("Отчет", finish),
]

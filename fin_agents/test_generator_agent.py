from typing import Literal

from pydantic import Field

from .core import LLM, Dialect, Model, YandexGPT, cli
from .sql import sources, validate


class Request(Model):
    mode: Literal["logical", "reconcile", "both"]
    dialect: Dialect
    methodology: str
    product: str
    related_products: list[str] = Field(default_factory=list)
    columns: dict[str, list[str]]
    sources: list[str] = Field(default_factory=list)
    cubes: dict[str, str] = Field(default_factory=dict)
    rebuild_sql: str = ""
    dimensions: list[str] = Field(default_factory=list)
    metrics: list[str] = Field(default_factory=list)
    filters: list[str] = Field(default_factory=list)


class Assertion(Model):
    rule: str = Field(min_length=1)
    level: Literal["source", "product", "cube"]
    evidence: str


class Rules(Model):
    assertions: list[Assertion]
    questions: list[str]


class Check(Model):
    sql: str
    blocked_reason: str


class Pair(Model):
    expected_sql: str
    actual_sql: str
    keys: list[str]
    metrics: list[str]
    blocked_reason: str


class Result(Model):
    assertions: list[Assertion] = Field(default_factory=list)
    checks: dict[str, Check] = Field(default_factory=dict)
    comparisons: dict[str, Pair] = Field(default_factory=dict)
    unverified: list[str] = Field(default_factory=list)
    rebuild_sql: str = ""
    cube_queries: dict[str, str] = Field(default_factory=dict)


def run(data: Request, llm: LLM | None = None) -> Result:
    result = Result()
    model = llm or YandexGPT()
    if not data.methodology or data.product not in data.columns:
        result.unverified.append("Уточните методологию и структуру продуктовой витрины")
        return result
    common = data.model_dump(
        include={"dialect", "methodology", "dimensions", "metrics", "filters"}
    )
    products = {data.product, *data.related_products}
    if products.intersection(data.sources) or (
        products | set(data.sources)
    ).intersection(data.cubes):
        raise ValueError("Имена разных уровней должны различаться")
    for cube, sql in data.cubes.items():
        try:
            used = validate(sql, data.dialect, products)
            if data.product not in used or cube not in data.columns:
                raise ValueError("Нет связи с витриной или схемы результата")
            result.cube_queries[cube] = sql
        except ValueError:
            result.unverified.append(
                f"{cube}, проверьте SQL куба, параметры и зависимости"
            )
    if data.mode != "reconcile":
        rules = model.ask(
            "Сформируй проверяемые тезисы по методологии на русском. Для каждого укажи "
            "основание и минимальный уровень проверки. Не придумывай правила.",
            common,
            Rules,
        )
        result.assertions = rules.assertions
        result.unverified.extend(rules.questions)
        if not rules.assertions:
            result.unverified.append("Не выделены проверяемые тезисы")
        for i, rule in enumerate(rules.assertions, 1):
            names = {
                "product": [data.product],
                "source": data.sources,
                "cube": list(result.cube_queries),
            }[rule.level]
            label = f"L{i}"
            if not names or not set(names).issubset(data.columns):
                result.unverified.append(f"{label}, нет описания нужного уровня")
                continue
            check = model.ask(
                "Один SELECT без Markdown, возвращающий только нарушающие тезис строки. "
                "Ноль нарушений ожидается. Если невозможно, укажи blocked_reason и пустой sql.",
                {
                    **common,
                    "rule": rule.model_dump(),
                    "columns": {n: data.columns[n] for n in names},
                },
                Check,
            )
            if check.blocked_reason:
                result.unverified.append(f"{label}, {check.blocked_reason}")
                continue
            validate(check.sql, data.dialect, set(names))
            result.checks[label] = check
    if data.mode == "logical":
        return result
    if not data.cubes:
        result.unverified.append("Получите SQL связанных кубов из каталога аккаунта")
    if data.rebuild_sql:
        validate(data.rebuild_sql, data.dialect, set(data.sources))
        result.rebuild_sql = data.rebuild_sql
    else:
        result.unverified.append("Нет SQL для отдельной проверки загрузки ПВ")
    targets = [(data.sources, data.product)]
    for cube, sql in result.cube_queries.items():
        targets.extend([(sources(sql, data.dialect), cube), (data.sources, cube)])
    for names, target in targets:
        label = f"{', '.join(names)} → {target}"
        if not names or not set(names + [target]).issubset(data.columns):
            result.unverified.append(f"{label}, не хватает метаданных")
            continue
        pair = model.ask(
            "Сформируй два независимых SELECT с одинаковыми ключами, метриками и срезом. "
            "expected_sql рассчитывает показатели только по left и методологии. "
            "actual_sql читает только right. Для куба right это уже материализованный "
            "результат SQL куба. Не смешивай методы и источники финансирования. "
            "Если сверка невозможна, объясни в blocked_reason. Не используй Markdown.",
            {
                **common,
                "left": {n: data.columns[n] for n in names},
                "right": {target: data.columns[target]},
            },
            Pair,
        )
        if pair.blocked_reason or not pair.metrics:
            result.unverified.append(f"{label}, {pair.blocked_reason or 'нет метрик'}")
            continue
        validate(pair.expected_sql, data.dialect, set(names))
        validate(pair.actual_sql, data.dialect, {target})
        result.comparisons[label] = pair
    return result


if __name__ == "__main__":
    cli(run, Request)

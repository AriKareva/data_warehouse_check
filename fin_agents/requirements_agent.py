from typing import Literal

from pydantic import Field

from .core import LLM, Dialect, Model, YandexGPT, cli
from .sql import sources


class Block(Model):
    location: str = Field(min_length=1)
    kind: Literal["text", "sql", "table", "formula"]
    content: str = Field(min_length=1)


class Request(Model):
    task: str
    blocks: list[Block] = Field(min_length=1)
    dialect: Dialect = "clickhouse"
    no_sample_confirmed: bool = False


class Checklist(Model):
    primary_sql_id: str
    fragment_ids: list[str]
    alternative_ids: list[str]
    sample_ids: list[str]
    sources: list[str]
    methodology: str
    metrics_and_formulas: list[str]
    output_columns: list[str]
    mo_fields: list[str]
    constraints: list[str]
    questions: list[str]


class Result(Model):
    checklist: Checklist
    scenario: Literal["S1", "S2", "S3", "S4"]
    primary_sql: str
    fragments: list[str]
    needs_input: bool


def run(data: Request, llm: LLM | None = None) -> Result:
    blocks = {b.location: b for b in data.blocks}
    if len(blocks) != len(data.blocks):
        raise ValueError("Координаты блоков должны быть уникальны")
    task = (
        "Заполни чек-лист для одной указанной ПВ. ID блока это точное location. "
        "Выбери один полный SQL, иначе пустую строку. Отличай детализацию от итогов. "
        "Раздели остальные SQL на обязательные фрагменты и альтернативы. "
        "Не выбирай версию только по слову new. При конфликте спроси пользователя. "
        "Семпл это эталон, не иллюстрация. Извлеки методологию, формулы, поля МО, "
        "ограничения и физические ФВ только данной задачи. Не включай CTE. "
        "Сохраняй координаты в описаниях правил. Для неизвестного верни пустые списки или строки."
    )
    c = (llm or YandexGPT()).ask(task, data.model_dump(), Checklist)
    sql_ids = c.fragment_ids + c.alternative_ids
    if c.primary_sql_id:
        sql_ids.append(c.primary_sql_id)
    if len(set(sql_ids)) != len(sql_ids) or any(
        k not in blocks or blocks[k].kind != "sql" for k in sql_ids
    ):
        raise ValueError("Некорректные ссылки на SQL")
    if any(k not in blocks or blocks[k].kind != "table" for k in c.sample_ids):
        raise ValueError("Некорректные ссылки на семпл")
    for k, block in blocks.items():
        if block.kind == "sql" and k not in sql_ids:
            c.questions.append(f"Уточните назначение SQL, {k}")
    sql = blocks[c.primary_sql_id].content if c.primary_sql_id else ""
    if sql:
        try:
            c.sources = sorted(set(c.sources).union(sources(sql, data.dialect)))
        except ValueError:
            c.questions.append("Уточните диалект и полноту первичного SQL")
    elif not c.metrics_and_formulas:
        c.questions.append("Пришлите правила расчёта показателей")
    if not c.sources or any(s.count(".") != 1 for s in c.sources):
        c.questions.append("Пришлите ФВ в любом порядке со схемой")
    if not c.sample_ids and not data.no_sample_confirmed:
        c.questions.append("Приложите семпл или подтвердите его отсутствие")
    scenario = {
        (True, True): "S1",
        (False, True): "S2",
        (True, False): "S3",
        (False, False): "S4",
    }
    return Result(
        checklist=c,
        scenario=scenario[bool(sql), bool(c.sample_ids)],
        primary_sql=sql,
        fragments=[blocks[k].content for k in c.fragment_ids],
        needs_input=bool(c.questions),
    )


if __name__ == "__main__":
    cli(run, Request)

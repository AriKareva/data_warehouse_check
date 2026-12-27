from pydantic import Field

from .core import LLM, Dialect, Model, YandexGPT, cli
from .sql import adapt, validate


class Request(Model):
    mapping: dict[str, str]
    columns: dict[str, list[str]]
    source_db: Dialect = "clickhouse"
    target_db: Dialect = "clickhouse"
    primary_sql: str = ""
    methodology: str = ""
    fragments: list[str] = Field(default_factory=list)
    output: list[str] = Field(default_factory=list)
    dictionary: str = ""
    join_rule: str = ""
    join_verified: bool = False
    previous_sql: str = ""
    diagnosis: str = ""


class Draft(Model):
    sql: str
    transformations: list[str]
    questions: list[str]


class Result(Model):
    baseline: str = ""
    sql: str = ""
    transformations: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)


def run(data: Request, llm: LLM | None = None) -> Result:
    result = Result()
    allowed = set(data.mapping.values())
    if not allowed or not allowed.issubset(data.columns):
        result.questions.append("Подтвердите источники и структуру ФВ")
        return result
    if data.dictionary and (
        data.dictionary not in data.columns
        or not data.join_rule
        or not data.join_verified
    ):
        result.questions.append("Проверьте справочник МО, ключ и кратность соединения")
        return result
    if data.primary_sql:
        result.baseline = adapt(
            data.primary_sql, data.source_db, data.target_db, data.mapping
        )
        if validate(result.baseline, data.target_db, allowed) != allowed:
            result.questions.append("Не все выбранные ФВ входят в исходный SQL")
            return result
        result.transformations.append("Адаптированы имена ФВ, базовый расчёт сохранён")
        if not (data.output or data.dictionary or data.fragments or data.diagnosis):
            result.sql = result.baseline
            return result
    elif not data.methodology and not data.fragments:
        result.questions.append("Уточните формулы расчёта")
        return result
    prompt = (
        "Подготовь один SELECT для target_db без Markdown и DDL. Только известные поля. "
        "Сохрани обязательные фрагменты, учитывай фильтры, период, метод, исключения, "
        "не складывай ОМС и ПДД вместе с их готовым итогом. При исправлении используй "
        "только подтверждённый диагноз. Не подгоняй значения. Если недостаточно данных, "
        "верни пустой sql и вопросы. При наличии dictionary используй LEFT JOIN по join_rule."
    )
    payload = data.model_dump(exclude={"primary_sql", "columns"})
    if result.baseline:
        prompt += (
            " Напиши ТОЛЬКО внешний SELECT из base_pv. Не объявляй base_pv, "
            "не меняй бизнес-логику, при необходимости её изменения задай вопрос."
        )
        payload["baseline"] = result.baseline
        allowed = {"base_pv"}
    else:
        prompt += " Раздели логику на именованные CTE. Используй локальные имена ФВ."
    if data.dictionary:
        allowed.add(data.dictionary)
    payload["columns"] = {k: v for k, v in data.columns.items() if k in allowed}
    draft = (llm or YandexGPT()).ask(prompt, payload, Draft)
    if draft.questions:
        result.questions = draft.questions
        return result
    used = validate(draft.sql, data.target_db, allowed)
    if used != allowed:
        raise ValueError("Не все обязательные источники использованы")
    result.sql = draft.sql
    if result.baseline:
        result.sql = f"WITH base_pv AS (\n{result.baseline}\n)\n{draft.sql}"
        validate(
            result.sql, data.target_db, set(data.mapping.values()) | {data.dictionary}
        )
    result.transformations.extend(draft.transformations)
    return result


if __name__ == "__main__":
    cli(run, Request)

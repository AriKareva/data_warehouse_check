from typing import Literal

from pydantic import Field

from .core import LLM, Dialect, Model, YandexGPT, cli
from .sql import split_name


class Table(Model):
    name: str
    columns: dict[str, str]
    access: Literal["readable", "denied", "unknown"]


class Server(Model):
    profile: str
    dialect: Dialect
    tables: list[Table]
    available: bool = True


class Request(Model):
    required: dict[str, list[str]]
    servers: list[Server] = Field(min_length=1)
    local_names: list[str] = Field(default_factory=list)
    selected_profile: str = ""
    metrics: list[str] = Field(default_factory=list)


class Match(Model):
    source: str
    profile: str
    dialect: Dialect
    local: str
    status: str
    missing: list[str]


class Analysis(Model):
    field_mapping: list[str]
    grain: str
    join_checks: list[str]
    questions: list[str]


class Result(Model):
    matrix: list[Match]
    recommendation: str
    mapping: dict[str, str]
    questions: list[str]
    analysis: Analysis | None = None


def run(data: Request, llm: LLM | None = None) -> Result:
    result = Result(matrix=[], recommendation="", mapping={}, questions=[])
    if not data.required:
        result.questions.append("Пришлите список ФВ со схемами в любом порядке")
        return result
    profiles = {s.profile for s in data.servers}
    if len(profiles) != len(data.servers):
        raise ValueError("Имена подключений должны быть уникальны")
    eligible = []
    for server in data.servers:
        mapping = {}
        for original, fields in data.required.items():
            schema, table = split_name(original)
            expected = f"{schema}__{table}"
            found = []
            for candidate in server.tables:
                name = split_name(candidate.name)[1]
                matches = (
                    candidate.name == original
                    if original in data.local_names
                    else name == expected
                )
                if server.available and matches:
                    found.append(candidate)
            if not found:
                status = "not_found" if server.available else "unavailable"
                result.matrix.append(
                    Match(
                        source=original,
                        profile=server.profile,
                        dialect=server.dialect,
                        local="",
                        status=status,
                        missing=[],
                    )
                )
            for candidate in found:
                missing = sorted(set(fields) - candidate.columns.keys())
                status = candidate.access
                if status == "readable" and missing:
                    status = "missing_fields"
                result.matrix.append(
                    Match(
                        source=original,
                        profile=server.profile,
                        dialect=server.dialect,
                        local=candidate.name,
                        status=status,
                        missing=missing,
                    )
                )
                if status == "readable" and len(found) == 1:
                    mapping[original] = candidate.name
            if len(found) > 1 and server.profile == data.selected_profile:
                result.questions.append(f"Уточните локальное имя для {original}")
        if len(mapping) == len(data.required):
            priority = 2
            if server.dialect == "clickhouse":
                priority = (
                    0 if any(t.startswith("fins.") for t in mapping.values()) else 1
                )
            eligible.append((priority, server.profile, mapping, server))
    for original in data.required:
        rows = [r for r in result.matrix if r.source == original]
        if not any(r.local for r in rows):
            result.questions.append(f"Укажите локальную схему и таблицу для {original}")
        elif not any(r.status == "readable" for r in rows):
            result.questions.append(f"Проверьте права и поля для {original}")
    if not eligible:
        result.questions.append(
            "Нет однозначного общего подключения, уточните источники"
        )
        return result
    eligible.sort()
    result.recommendation = eligible[0][1]
    selected = data.selected_profile
    if not selected and (
        len(eligible) > 1
        or any(r.status not in ("readable", "not_found") for r in result.matrix)
        or any(
            sum(r.source == name and bool(r.local) for r in result.matrix) > 1
            for name in data.required
        )
    ):
        result.questions.append("Проверьте матрицу доступов и выберите подключение")
        return result
    for _, profile, mapping, server in eligible:
        if selected and selected != profile:
            continue
        result.mapping = mapping
        if data.metrics:
            fields = {
                t.name: t.columns for t in server.tables if t.name in mapping.values()
            }
            result.analysis = (llm or YandexGPT()).ask(
                "Сопоставь финансовые показатели с полями доступных таблиц. "
                "Укажи предполагаемую гранулярность и проверки кратности справочника МО. "
                "Не утверждай уникальность без данных. Для неоднозначностей задай вопросы.",
                {"metrics": data.metrics, "columns": fields},
                Analysis,
            )
            result.questions.extend(result.analysis.questions)
        return result
    result.questions.append("Выбранный профиль не удовлетворяет требованиям")
    return result


if __name__ == "__main__":
    cli(run, Request)

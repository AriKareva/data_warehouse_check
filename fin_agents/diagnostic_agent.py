from typing import Literal

from pydantic import Field

from .core import LLM, Dialect, Model, YandexGPT, cli
from .sql import validate


class Difference(Model):
    level: str
    key: dict[str, str]
    metric: str
    expected: str
    actual: str


class Request(Model):
    dialect: Dialect
    mode: Literal["development", "audit"]
    methodology: str
    scripts: dict[str, str]
    allowed_tables: list[str]
    differences: list[Difference]
    evidence: dict[str, str] = Field(default_factory=dict)
    unverified: list[str] = Field(default_factory=list)
    iterations: int = Field(default=0, ge=0)
    stagnant: int = Field(default=0, ge=0)
    limit: int = Field(default=5, ge=1, le=10)
    editable_script: str = ""


class Finding(Model):
    reason: str
    script: str
    line_from: int
    line_to: int
    evidence_ids: list[str]
    diagnostic_sql: list[str]
    recommendation: str
    requires_approval: bool


class Result(Model):
    action: Literal[
        "no_differences", "incomplete", "report", "review", "propose_revision"
    ]
    findings: list[Finding]
    unverified: list[str]
    differences: list[Difference]


def run(data: Request, llm: LLM | None = None) -> Result:
    result = Result(
        action="report",
        findings=[],
        unverified=data.unverified,
        differences=data.differences,
    )
    if not data.differences:
        result.action = "incomplete" if data.unverified else "no_differences"
        return result
    scripts = {}
    for name, sql in data.scripts.items():
        scripts[name] = [f"{i}: {line}" for i, line in enumerate(sql.splitlines(), 1)]
    can_revise = (
        data.mode == "development"
        and data.iterations < data.limit
        and data.stagnant < 2
        and not data.unverified
    )
    for diff in data.differences:
        finding = (llm or YandexGPT()).ask(
            "Локализуй расхождение по уровню, метрике, CTE и строкам SQL. "
            "Если участок неизвестен, script пустой и номера 0. Гипотезы помечай явно. "
            "Указывай только ID фактических доказательств причины, иначе пустой список. "
            "Предложи диагностические SELECT. При конфликте XLSX, смене методологии "
            "или неопределённости поставь requires_approval. Не меняй данные.",
            {
                "difference": diff.model_dump(),
                "scripts": scripts,
                "evidence": data.evidence,
                "methodology": data.methodology,
                "dialect": data.dialect,
                "tables": data.allowed_tables,
            },
            Finding,
        )
        if finding.script:
            if (
                not 1
                <= finding.line_from
                <= finding.line_to
                <= len(scripts.get(finding.script, []))
            ):
                raise ValueError("Участок SQL не найден")
        elif finding.line_from or finding.line_to:
            raise ValueError("Для номера строки нужен скрипт")
        if not set(finding.evidence_ids).issubset(data.evidence):
            raise ValueError("Нет указанных доказательств")
        for sql in finding.diagnostic_sql:
            validate(sql, data.dialect, set(data.allowed_tables))
        result.findings.append(finding)
        if (
            not finding.evidence_ids
            or finding.requires_approval
            or not finding.script
            or finding.script != data.editable_script
        ):
            can_revise = False
    if can_revise:
        result.action = "propose_revision"
    elif (
        data.mode == "development"
        and data.iterations < data.limit
        and data.stagnant < 2
    ):
        result.action = "review"
    return result


if __name__ == "__main__":
    cli(run, Request)

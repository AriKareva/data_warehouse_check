from dataclasses import dataclass, field
from typing import Literal

from sqlglot import exp
from sqlglot.errors import SqlglotError

from . import diagnostic_agent as agent
from .core import Dialect, LLM
from .source_analysis_tools import Profile, connection
from .sql import dialect, query, validate
from .sql_developer_tools import _identifier, _select
from .test_generator_tools import Report, _read


@dataclass(frozen=True)
class Stage:
    script: str
    name: str
    sql: str
    operations: tuple[str, ...]
    outputs: tuple[str, ...]
    dependencies: tuple[str, ...]
    anchor_line: int | None


@dataclass(frozen=True)
class Probe:
    label: str
    profile: str
    db: Dialect
    sql: str
    scope: str


@dataclass
class Evidence:
    observations: dict[str, str] = field(default_factory=dict)
    queries: dict[str, Probe] = field(default_factory=dict)
    unverified: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Revision:
    sql: str
    counts: tuple[tuple[str, int], ...]
    complete: bool


@dataclass
class RevisionHistory:
    scope: str
    script: str
    limit: int = 5
    versions: list[Revision] = field(default_factory=list, init=False)
    best_index: int | None = field(default=None, init=False)
    stagnant: int = field(default=0, init=False)

    def __post_init__(self):
        if not self.scope or not self.script or not 1 <= self.limit <= 10:
            raise ValueError("Уточните срез, имя скрипта и предел исправлений")

    @property
    def iterations(self):
        return max(0, len(self.versions) - 1)

    @property
    def best_sql(self):
        if self.best_index is None:
            return ""
        return self.versions[self.best_index].sql

    @property
    def stopped(self):
        return self.iterations >= self.limit or self.stagnant >= 2

    def record(self, scope: str, sql: str, report: Report):
        if scope != self.scope or not sql.strip():
            raise ValueError("Для другой выборки нужна отдельная история")
        if self.stopped:
            raise ValueError("Достигнут предел исправлений")
        if any(version.sql.strip() == sql.strip() for version in self.versions):
            raise ValueError("Эта версия уже проверялась")
        counts = tuple(sorted(report.counts.items()))
        complete = bool(counts) and not report.unverified
        revision = Revision(sql, counts, complete)
        if self.best_index is not None and complete:
            previous = dict(self.versions[self.best_index].counts)
            if previous.keys() != report.counts.keys():
                raise ValueError("Изменился набор проверок, начните отдельную историю")
            better = all(n <= previous[k] for k, n in counts) and any(
                n < previous[k] for k, n in counts
            )
        else:
            better = complete
        if better:
            self.best_index = len(self.versions)
            self.stagnant = 0
        elif self.versions:
            self.stagnant += 1
        self.versions.append(revision)


@dataclass
class Diagnosis:
    result: agent.Result
    excerpts: list[str]
    probes: list[Probe]
    counts: dict[str, int]
    best_sql: str = ""


def _stage(script, name, body, statement, db, anchor):
    operations = []
    for node in body.walk():
        if node.key in {"join", "where", "group", "having", "union", "window",
                        "case", "distinct", "limit", "qualify"}:
            operation = node.key.upper()
            if isinstance(node, exp.Join):
                operation = f"{node.side} {node.kind} JOIN".replace("  ", " ").strip()
            if isinstance(node, exp.Union) and node.args.get("distinct") is False:
                operation = "UNION ALL"
            if operation not in operations:
                operations.append(operation)
    dependencies = tuple(dict.fromkeys(
        ".".join(part.name for part in table.parts)
        for table in body.find_all(exp.Table)
    ))
    return Stage(
        script=script, name=name,
        sql=statement.sql(dialect=dialect(db), comments=False, pretty=True),
        operations=tuple(operations), outputs=tuple(body.named_selects),
        dependencies=dependencies, anchor_line=anchor,
    )


def decompose_sql(script: str, sql: str, db: Dialect) -> list[Stage]:
    tree = query(sql, db)
    clause = tree.args.get("with_")
    stages = []
    body = tree.copy()
    if clause:
        if clause.args.get("recursive"):
            raise ValueError("Рекурсивный запрос требует отдельной диагностики")
        body.set("with_", None)
        for index, cte in enumerate(clause.expressions):
            alias = cte.args.get("alias")
            if not alias or not isinstance(cte.this, exp.Query):
                continue
            prefix = clause.copy()
            prefix.set("expressions", [item.copy() for item in clause.expressions[:index + 1]])
            statement = exp.select("*").from_(exp.Table(this=alias.this.copy()))
            statement.set("with_", prefix)
            stages.append(_stage(script, cte.alias_or_name, cte.this, statement, db,
                                 alias.this.meta.get("line")))
    stages.append(_stage(script, "Итог", body, tree, db, None))
    return stages


def _checked(sql, db, allowed):
    used = validate(sql, db, set(allowed))
    return _select(sql, db, sorted(used))


def stage_probe(
    profile: Profile,
    stage: Stage,
    allowed_tables: list[str],
    keys: list[str],
    metrics: list[str] | None = None,
    filters: dict[str, str | int] | None = None,
) -> Probe:
    db = profile.dialect
    metrics = metrics or []
    filters = filters or {}
    if len(set(keys + metrics)) != len(keys + metrics):
        raise ValueError("Измерения и метрики должны быть различными")
    required = set(keys + metrics) | set(filters)
    if "*" not in stage.outputs and not required.issubset(stage.outputs):
        raise ValueError("На этапе отсутствуют запрошенные поля, уточните срез")
    source = _checked(stage.sql, db, allowed_tables)
    fields = [_identifier(name, db) for name in keys]
    conditions = []
    for name, value in filters.items():
        if type(value) not in (str, int):
            raise ValueError("Ожидается текстовое или целое значение фильтра")
        literal = exp.convert(value).sql(dialect=dialect(db))
        conditions.append(f"{_identifier(name, db)} = {literal}")
    where = " WHERE " + " AND ".join(conditions) if conditions else ""
    parts = ["count(*) AS row_count"]
    for i, name in enumerate(metrics):
        column = _identifier(name, db)
        parts.append(f"sum({column}) AS metric_{i}")
        parts.append(f"count({column}) AS filled_{i}")
    if fields:
        key = ", ".join(fields)
        if db == "clickhouse":
            parts.append(f"uniqExact(tuple({key})) AS key_count")
        else:
            parts.append(f"count(DISTINCT ROW({key})) AS key_count")
        empty = " OR ".join(f"{column} IS NULL" for column in fields)
        parts.append(f"sum(CASE WHEN {empty} THEN 1 ELSE 0 END) AS empty_keys")
    sql = f"SELECT {', '.join(parts)} FROM (\n{source}\n) AS stage_data{where}"
    scope = f"Ключи {keys}, фильтры {filters}, метрики {dict(enumerate(metrics))}"
    return Probe(f"{stage.script}, {stage.name}", profile.name, db,
                 _checked(sql, db, allowed_tables), scope)


def collect_evidence(
    profile: Profile,
    probes: list[Probe],
    approved_sql: set[str],
    allowed_tables: list[str],
    row_limit: int = 10,
) -> Evidence:
    if not 1 <= row_limit <= 100:
        raise ValueError("Допустимо от одной до ста диагностических строк")
    evidence = Evidence()
    approved = []
    for i, probe in enumerate(probes, 1):
        if (probe.profile, probe.db) != (profile.name, profile.dialect):
            evidence.unverified.append(f"{probe.label}, другой профиль")
            continue
        if probe.sql not in approved_sql:
            evidence.unverified.append(f"{probe.label}, запрос не согласован")
            continue
        try:
            sql = _checked(probe.sql, profile.dialect, allowed_tables)
            if sql != probe.sql:
                evidence.unverified.append(f"{probe.label}, повторно согласуйте нормализованный SQL")
                continue
        except (ValueError, SqlglotError):
            evidence.unverified.append(f"{probe.label}, не подтверждены источники SQL")
            continue
        approved.append((f"E{i}", probe))
    if not approved:
        return evidence
    with connection(profile) as client:
        for uid, probe in approved:
            try:
                rows = _read(client, profile, probe.sql, row_limit)
            except Exception as error:
                evidence.unverified.append(f"{probe.label}, ошибка чтения, {type(error).__name__}")
                continue
            evidence.queries[uid] = probe
            if not rows:
                evidence.observations[uid] = f"{probe.label}, {probe.scope}, запрос не вернул строк"
                continue
            if any(row.get("row_count") == 0 for row in rows):
                evidence.unverified.append(f"{probe.label}, пустой диагностический срез")
            values = []
            for row in rows:
                values.append(", ".join(f"{key}={value}" for key, value in row.items()))
            evidence.observations[uid] = f"{probe.label}, {probe.scope}, " + " | ".join(values)
    return evidence


def diagnose(
    profile: Profile,
    report: Report,
    methodology: str,
    scripts: dict[str, str],
    allowed_tables: list[str],
    mode: Literal["audit", "development"] = "audit",
    history: RevisionHistory | None = None,
    evidence: Evidence | None = None,
    approved_evidence: set[str] | None = None,
    max_cases: int = 10,
    llm: LLM | None = None,
) -> Diagnosis:
    if not 1 <= max_cases <= 100:
        raise ValueError("Укажите от одного до ста примеров")
    evidence = evidence or Evidence()
    approved_evidence = approved_evidence or set()
    if not approved_evidence.issubset(evidence.observations):
        raise ValueError("Не найдены согласованные наблюдения")
    notes = list(report.unverified) + evidence.unverified
    chosen = []
    seen = set()
    for diff in report.differences:
        group = (diff.level, diff.metric)
        if group not in seen:
            chosen.append(diff)
            seen.add(group)
    if len(chosen) < max_cases:
        for diff in report.differences:
            if len(chosen) >= max_cases:
                break
            if diff not in chosen:
                chosen.append(diff)
    chosen = chosen[:max_cases]
    if max(len(report.differences), sum(report.counts.values())) > len(chosen):
        notes.append("Диагностика охватывает только часть расхождений")
    if not report.passed and not report.differences:
        notes.append("Нет подтверждённых результатов проверки")
    editable = ""
    if mode == "development":
        if not history or not history.versions:
            notes.append("Для предложения исправления нужна история текущей проверки")
        else:
            current = history.versions[-1]
            if current.sql != scripts.get(history.script) or current.counts != tuple(sorted(report.counts.items())):
                raise ValueError("Версия SQL или результаты не соответствуют текущей проверке")
            editable = history.script
    request = agent.Request(
        dialect=profile.dialect, mode=mode, methodology=methodology,
        scripts=scripts, allowed_tables=allowed_tables, differences=chosen,
        evidence={uid: evidence.observations[uid] for uid in sorted(approved_evidence)},
        unverified=notes, iterations=history.iterations if history else 0,
        stagnant=history.stagnant if history else 0,
        limit=history.limit if history else 5, editable_script=editable,
    )
    result = agent.run(request, llm)
    excerpts = []
    probes = []
    for index, finding in enumerate(result.findings):
        diff = chosen[index]
        if finding.script:
            lines = request.scripts[finding.script].splitlines()
            excerpt = "\n".join(
                f"{i}: {lines[i - 1]}" for i in range(finding.line_from, finding.line_to + 1)
            )
            excerpts.append(excerpt)
        else:
            excerpts.append("")
        for sql in finding.diagnostic_sql:
            statement = _checked(sql, profile.dialect, allowed_tables)
            probes.append(Probe(
                f"{diff.level}, {diff.metric}", profile.name, profile.dialect,
                statement, f"Пример {index + 1}, ключ {diff.key}",
            ))
    return Diagnosis(result, excerpts, probes, dict(report.counts),
                     history.best_sql if history else "")

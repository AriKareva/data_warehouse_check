import re
from collections import Counter
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any
from uuid import uuid4

from sqlglot import exp

from . import sql_developer_agent as agent
from .core import Dialect, LLM
from .source_analysis_agent import Result as SourceResult
from .source_analysis_tools import Profile, connection, get_inventory
from .sql import dialect, query, split_name, validate


@dataclass(frozen=True)
class OrganizationDictionary:
    table: str
    source_key: str = "uin"
    dictionary_key: str = "uin"
    name_column: str = "mo_name"
    output_column: str = "mo_name"


@dataclass
class Draft:
    profile: str
    db: Dialect
    sources: list[str]
    original_calculation: str = ""
    baseline: str = ""
    sql: str = ""
    dictionary: OrganizationDictionary | None = None
    transformations: list[str] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class BuildPlan:
    profile: str
    db: Dialect
    target: str
    ddl: str
    columns: tuple[str, ...]
    row_count: int
    totals: tuple[tuple[str, str], ...]


def _identifier(name: str, db: Dialect) -> str:
    if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name):
        raise ValueError("Укажите простой идентификатор поля или таблицы")
    mark = "`" if db == "clickhouse" else '"'
    return mark + name + mark


def _table(name: str, db: Dialect) -> str:
    return ".".join(_identifier(part, db) for part in split_name(name))


def _select(sql: str, db: Dialect, allowed: list[str]) -> str:
    if not sql.strip() or not allowed:
        raise ValueError("Не задан запрос или список источников")
    tree = query(sql, db)
    if not isinstance(tree, (exp.Select, exp.SetOperation)):
        raise ValueError("Для сборки нужен SELECT")
    for node in tree.walk():
        if node.key in {"command", "grant", "transaction", "copy", "execute", "into", "lock"}:
            raise ValueError("Недопустимая операция в запросе")
        if isinstance(node, exp.Query) and (node.args.get("settings") or node.args.get("format")):
            raise ValueError("Уберите настройки выполнения и формат вывода из SQL")
        if isinstance(node, exp.Table) and not isinstance(node.this, exp.Identifier):
            raise ValueError("Табличные функции требуют отдельного согласования")
    clean = tree.sql(dialect=dialect(db), pretty=True, comments=False)
    if validate(clean, db, set(allowed)) != set(allowed):
        raise ValueError("Состав ФВ отличается от согласованного")
    return clean


def _settings(profile: Profile):
    return {"max_execution_time": profile.timeout, "max_threads": 2}


def _one(client, profile: Profile, sql: str):
    if profile.dialect == "clickhouse":
        rows = client.query(sql, settings=_settings(profile)).result_rows
        return rows[0] if rows else None
    with client.cursor() as cursor:
        cursor.execute(sql)
        return cursor.fetchone()


def _columns(client, profile: Profile, sql: str) -> list[str]:
    prepared = f"SELECT * FROM (\n{sql}\n) AS pv_columns LIMIT 0"
    if profile.dialect == "clickhouse":
        result = client.query(prepared, settings=_settings(profile))
        names = list(result.column_names)
    else:
        with client.cursor() as cursor:
            cursor.execute(prepared)
            names = [column.name for column in cursor.description]
    duplicates = [name for name, count in Counter(names).items() if count > 1]
    if not names or duplicates:
        raise ValueError("Проверьте имена и уникальность выходных колонок")
    return names


def _dictionary_checks(client, profile: Profile, spec: OrganizationDictionary):
    db = profile.dialect
    table = _table(spec.table, db)
    key = _identifier(spec.dictionary_key, db)
    name = _identifier(spec.name_column, db)
    sql = f"""
        SELECT 1 FROM {table}
        GROUP BY {key}
        HAVING count(*) > 1 OR {key} IS NULL
        LIMIT 1
    """
    if _one(client, profile, sql) is not None:
        raise ValueError("Ключ справочника МО не уникален или пуст, уточните версию справочника")
    sql = f"SELECT 1 FROM {table} WHERE {name} IS NULL OR trim({name}) = '' LIMIT 1"
    if _one(client, profile, sql) is not None:
        raise ValueError("В справочнике есть пустые названия МО")


def _enrich(baseline: str, db: Dialect, spec: OrganizationDictionary) -> str:
    key = _identifier(spec.source_key, db)
    other = _identifier(spec.dictionary_key, db)
    name = _identifier(spec.name_column, db)
    output = _identifier(spec.output_column, db)
    table = _table(spec.table, db)
    return (
        f"SELECT pv.*, mo.{name} AS {output}\n"
        f"FROM (\n{baseline}\n) AS pv\n"
        f"LEFT JOIN {table} AS mo ON pv.{key} = mo.{other}"
    )


def _check_coverage(client, profile: Profile, baseline: str, spec: OrganizationDictionary):
    db = profile.dialect
    key = _identifier(spec.source_key, db)
    other = _identifier(spec.dictionary_key, db)
    table = _table(spec.table, db)
    sql = f"""
        SELECT count(*) FROM (
            SELECT DISTINCT {key} AS mo_key FROM (
                {baseline}
            ) AS pv
        ) AS keys_pv
        LEFT JOIN (
            SELECT {other} AS mo_key, 1 AS present FROM {table}
        ) AS keys_mo ON keys_pv.mo_key = keys_mo.mo_key
        WHERE coalesce(keys_mo.present, 0) = 0
    """
    missing = _one(client, profile, sql)[0]
    if missing:
        raise ValueError(f"Не найдены соответствия в справочнике МО, количество ключей {missing}")


def prepare_draft(
    profile: Profile,
    resolved: SourceResult,
    primary_sql: str = "",
    source_db: Dialect = "clickhouse",
    methodology: str = "",
    fragments: list[str] | None = None,
    output: list[str] | None = None,
    dictionary: OrganizationDictionary | None = None,
    previous_sql: str = "",
    diagnosis: str = "",
    llm: LLM | None = None,
) -> Draft:
    tables = sorted(set(resolved.mapping.values()))
    draft = Draft(profile.name, profile.dialect, tables, dictionary=dictionary)
    draft.questions.extend(resolved.questions)
    if not tables:
        draft.questions.append("Подтвердите соответствия фундаментальных витрин")
    for original, local in resolved.mapping.items():
        if not any(
            row.profile == profile.name and row.dialect == profile.dialect
            and row.source == original and row.local == local and row.status == "readable"
            for row in resolved.matrix
        ):
            draft.questions.append(f"Подтвердите чтение {local} на выбранном сервере")
    if draft.questions:
        return draft
    required = {table: [] for table in tables}
    if dictionary:
        if dictionary.table in required:
            draft.questions.append("Справочник уже участвует в исходном расчёте, уточните соединение")
            return draft
        required[dictionary.table] = [dictionary.dictionary_key, dictionary.name_column]
    inventory = get_inventory([profile], required, list(required))
    if inventory.errors:
        draft.questions.extend(inventory.errors.values())
        return draft
    columns = {}
    for table in inventory.servers[0].tables:
        if table.access == "readable" and set(required[table.name]).issubset(table.columns):
            columns[table.name] = list(table.columns)
    for name in sorted(set(required) - set(columns)):
        draft.questions.append(f"Уточните доступ и состав полей {name}")
    if draft.questions:
        return draft
    projection = list(output or [])
    if dictionary and projection:
        projection = [name for name in projection if name != dictionary.output_column]
        if dictionary.source_key not in projection:
            projection.append(dictionary.source_key)
    request = agent.Request(
        mapping=resolved.mapping,
        columns={table: columns[table] for table in tables},
        source_db=source_db,
        target_db=profile.dialect,
        primary_sql=primary_sql,
        methodology=methodology,
        fragments=fragments or [],
        output=projection,
        previous_sql=previous_sql,
        diagnosis=diagnosis,
    )
    answer = agent.run(request, llm)
    draft.questions.extend(answer.questions)
    draft.transformations.extend(answer.transformations)
    if draft.questions:
        return draft
    if answer.baseline:
        draft.original_calculation = _select(answer.baseline, profile.dialect, tables)
    draft.baseline = _select(answer.sql, profile.dialect, tables)
    draft.sql = draft.baseline
    if dictionary:
        draft.sql = _enrich(draft.baseline, profile.dialect, dictionary)
        draft.transformations.append("Подготовлен LEFT JOIN справочника МО после основного расчёта")
    return draft


def _summary(client, profile: Profile, sql: str, metrics: list[str]):
    expressions = ["count(*)"]
    for metric in metrics:
        column = _identifier(metric, profile.dialect)
        expressions.extend([f"count({column})", f"sum({column})"])
    statement = f"SELECT {', '.join(expressions)} FROM (\n{sql}\n) AS pv_summary"
    row = _one(client, profile, statement)
    if not row or not row[0]:
        raise ValueError("В контрольном срезе нет строк")
    return tuple(row)


def _compare(before, after, metrics, tolerance):
    if before[0] != after[0]:
        raise ValueError("Изменилось число строк после соединения")
    for i, metric in enumerate(metrics):
        offset = 1 + 2 * i
        if before[offset] != after[offset]:
            raise ValueError(f"Изменилось число заполненных значений {metric}")
        left, right = before[offset + 1], after[offset + 1]
        if left is None and right is None:
            continue
        if left is None or right is None:
            raise ValueError(f"Изменилась заполненность суммы {metric}")
        a, b = Decimal(str(left)), Decimal(str(right))
        if not a.is_finite() or not b.is_finite() or abs(a - b) > tolerance:
            raise ValueError(f"Не сходится контрольная сумма {metric}")


def plan_build(
    profile: Profile,
    draft: Draft,
    table_prefix: str,
    approved_sql: str,
    metrics: list[str] | None = None,
    expected_columns: list[str] | None = None,
    tolerance: Decimal = Decimal("0"),
) -> BuildPlan:
    if draft.questions or not draft.sql or approved_sql != draft.sql:
        raise ValueError("Согласуйте текущую версию SQL и ответьте на вопросы")
    if draft.profile != profile.name or draft.db != profile.dialect:
        raise ValueError("Подключение не соответствует согласованному профилю")
    if not tolerance.is_finite() or tolerance < 0:
        raise ValueError("Проверьте допустимое отклонение")
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,35}", table_prefix):
        raise ValueError("Укажите короткое имя тестовой витрины в нижнем регистре")
    db = profile.dialect
    metrics = list(dict.fromkeys(metrics or []))
    baseline = _select(draft.baseline, db, draft.sources)
    allowed = list(draft.sources)
    spec = draft.dictionary
    if spec:
        allowed.append(spec.table)
    expected = _enrich(draft.baseline, db, spec) if spec else draft.baseline
    if approved_sql != expected:
        raise ValueError("Базовый SQL и параметры обогащения изменились")
    sql = _select(approved_sql, db, allowed)
    with connection(profile) as client:
        base_columns = _columns(client, profile, baseline)
        if not set(metrics).issubset(base_columns):
            raise ValueError("Не найдены колонки для контрольных сумм")
        if spec:
            if spec.source_key not in base_columns or spec.output_column in base_columns:
                raise ValueError("Проверьте ключ МО и наличие готового наименования в витрине")
            _dictionary_checks(client, profile, spec)
            _check_coverage(client, profile, baseline, spec)
        columns = _columns(client, profile, sql)
        if expected_columns and columns != expected_columns:
            raise ValueError("Порядок или состав итоговых колонок не совпадает с ожидаемым")
        after = _summary(client, profile, sql, metrics)
        if spec:
            before = _summary(client, profile, baseline, metrics)
            _compare(before, after, metrics, tolerance)
    target = f"fin_sandbox.{table_prefix}_{uuid4().hex[:12]}"
    name = _table(target, db)
    if db == "clickhouse":
        ddl = f"CREATE TABLE {name} ENGINE = MergeTree ORDER BY tuple() AS\n{sql}"
    else:
        ddl = f"CREATE TABLE {name} AS\n{sql}\nDISTRIBUTED RANDOMLY"
    totals = tuple((key, str(after[2 + 2 * i])) for i, key in enumerate(metrics))
    return BuildPlan(profile.name, db, target, ddl, tuple(columns), after[0], totals)


def build_sandbox(
    profile: Profile,
    plan: BuildPlan,
    approved_ddl: str,
    writer: Any,
) -> str:
    if profile.name != plan.profile or profile.dialect != plan.db:
        raise ValueError("Подключение не соответствует плану сборки")
    if not re.fullmatch(r"fin_sandbox\.[a-z][a-z0-9_]{0,35}_[a-f0-9]{12}", plan.target):
        raise ValueError("Допускается только новая таблица в тестовой схеме")
    if not approved_ddl or approved_ddl != plan.ddl:
        raise ValueError("Подтвердите точный текст создания тестовой витрины")
    name = _table(plan.target, plan.db)
    prefix = f"CREATE TABLE {name} "
    suffix = ""
    if plan.db == "clickhouse":
        prefix += "ENGINE = MergeTree ORDER BY tuple() "
    else:
        suffix = "\nDISTRIBUTED RANDOMLY"
    prefix += "AS\n"
    if not approved_ddl.startswith(prefix) or not approved_ddl.endswith(suffix):
        raise ValueError("Некорректная команда сборки")
    body = approved_ddl[len(prefix):].removesuffix(suffix)
    query(body, plan.db)
    if plan.db == "clickhouse":
        if writer.host != profile.host or writer.database != profile.database:
            raise ValueError("Проверьте сервер и базу данных тестовой сборки")
        writer.command(approved_ddl, settings=_settings(profile))
    else:
        if writer.info.host != profile.host or writer.info.dbname != profile.database:
            raise ValueError("Проверьте сервер и базу данных тестовой сборки")
        with writer.transaction():
            with writer.cursor() as cursor:
                cursor.execute(f"SET LOCAL statement_timeout = {profile.timeout * 1000}")
                cursor.execute(approved_ddl)
    return plan.target

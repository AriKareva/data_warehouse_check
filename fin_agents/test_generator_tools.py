from collections import Counter
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Iterable

from sqlglot import exp

from . import test_generator_agent as agent
from .core import Dialect, LLM
from .diagnostic_agent import Difference
from .requirements_tools import sample_rows
from .source_analysis_tools import Profile, connection
from .sql import dialect, full_name, physical, query, sources, validate
from .sql_developer_tools import _identifier, _select, _table


@dataclass(frozen=True)
class CubeCatalog:
    profile: Profile
    table: str
    id_column: str
    sql_column: str
    profile_column: str = ""


@dataclass
class CubeSelection:
    queries: dict[str, str] = field(default_factory=dict)
    identifiers: dict[str, str] = field(default_factory=dict)
    unverified: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Sample:
    path: Path
    location: str
    actual_sql: str
    keys: list[str]
    metrics: list[str]
    rename: dict[str, str] = field(default_factory=dict)
    partial: bool = True


@dataclass
class Report:
    passed: list[str] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)
    differences: list[Difference] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    @property
    def status(self):
        if self.differences:
            return "failed"
        if self.unverified or not self.passed:
            return "incomplete"
        return "passed"


@dataclass(frozen=True)
class Job:
    label: str
    expected: str
    actual: str
    keys: tuple[str, ...]
    metrics: tuple[str, ...]
    logical: bool = False
    sample: Sample | None = None


@dataclass
class Plan:
    profile: str
    db: Dialect
    tables: tuple[str, ...]
    assertions: list[agent.Assertion]
    jobs: list[Job] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)
    pending_checks: dict[str, str] = field(default_factory=dict)


class CheckUnavailable(ValueError):
    pass


def _read(client, profile, sql, limit):
    if not 1 <= limit <= 500000:
        raise CheckUnavailable("Недопустимый лимит строк")
    statement = f"SELECT * FROM (\n{sql}\n) AS validation_rows LIMIT {limit + 1}"
    if profile.dialect == "clickhouse":
        response = client.query(statement, settings={
            "max_execution_time": profile.timeout, "max_threads": 2,
            "max_result_rows": limit + 1, "result_overflow_mode": "throw",
        })
        headers = list(response.column_names)
        rows = response.result_rows
    else:
        with client.cursor() as cursor:
            cursor.execute(statement)
            headers = [column.name for column in cursor.description]
            rows = cursor.fetchmany(limit + 1)
    if len(rows) > limit:
        raise CheckUnavailable("Превышен лимит строк, сузьте контрольный срез")
    if not headers or len(set(headers)) != len(headers):
        raise CheckUnavailable("Неоднозначные названия колонок")
    return [dict(zip(headers, row, strict=True)) for row in rows]


def read_cubes(
    catalog: CubeCatalog,
    target: Profile,
    product: str,
    related_products: list[str] | None = None,
    cube_ids: list[str] | None = None,
    limit: int = 5000,
) -> CubeSelection:
    db = catalog.profile.dialect
    identifier = _identifier(catalog.id_column, db)
    code = _identifier(catalog.sql_column, db)
    table = _table(catalog.table, db)
    extra = ""
    if catalog.profile_column:
        extra = f", {_identifier(catalog.profile_column, db)} AS source_profile"
    sql = f"SELECT {identifier} AS cube_id, {code} AS cube_sql{extra} FROM {table}"
    selected = set(cube_ids or [])
    if selected:
        ids = []
        for value in sorted(selected):
            if not value or not all(c.isalnum() or c in "_-" for c in value):
                raise ValueError("Некорректный идентификатор куба")
            ids.append(f"'{value}'")
        cast = f"toString({identifier})" if db == "clickhouse" else f"CAST({identifier} AS text)"
        sql += f" WHERE {cast} IN ({', '.join(ids)})"
    with connection(catalog.profile) as client:
        rows = _read(client, catalog.profile, sql, limit)
    result = CubeSelection()
    permitted = {product, *(related_products or [])}
    catalog_ids = Counter(str(row["cube_id"]) for row in rows)
    for missing in sorted(selected - set(catalog_ids)):
        result.unverified.append(f"Куб {missing}, не найден в каталоге")
    for index, row in enumerate(rows, 1):
        uid = str(row["cube_id"])
        if catalog.profile_column and str(row["source_profile"]) != target.name:
            if selected:
                result.unverified.append(f"Куб {uid}, проверьте профиль данных")
            continue
        body = str(row["cube_sql"] or "").strip()
        try:
            used = set(sources(body, target.dialect))
            if product not in used:
                if selected:
                    result.unverified.append(f"Куб {uid}, нет связи с выбранной ПВ")
                continue
            if not used.issubset(permitted):
                result.unverified.append(f"Куб {uid}, подтвердите дополнительные источники")
                continue
            if row["cube_id"] in (None, "") or catalog_ids[uid] != 1:
                result.unverified.append(f"Куб {uid}, неоднозначный идентификатор")
                continue
            alias = f"cube_result.c{index}"
            result.queries[alias] = _select(body, target.dialect, sorted(used))
            result.identifiers[alias] = uid
        except ValueError:
            result.unverified.append(f"Куб {uid}, уточните параметры и диалект SQL")
    if not result.queries:
        result.unverified.append("Не найдено доступных запросов кубов для выбранной ПВ")
    return result


def _expand(sql, db, allowed, cubes):
    validate(sql, db, allowed | set(cubes))
    tree = query(sql, db)
    for table in list(physical(tree)):
        name = full_name(table)
        if name not in cubes:
            continue
        body = cubes[name]
        validate(body, db, allowed)
        alias = table.alias_or_name
        for column in tree.find_all(exp.Column):
            if column.db == table.db and column.table == table.name:
                column.set("db", None)
                column.set("table", exp.to_identifier(alias))
        table.replace(query(body, db).subquery(alias=alias))
    expanded = tree.sql(dialect=dialect(db), pretty=True, comments=False)
    used = validate(expanded, db, allowed)
    return _select(expanded, db, sorted(used))


def generate_plan(
    profile: Profile,
    request: agent.Request,
    llm: LLM | None = None,
    selection: CubeSelection | None = None,
    coverage: dict[str, str] | None = None,
    samples: list[Sample] | None = None,
    product_slice_sql: str = "",
    slice_confirmed: bool = False,
) -> Plan:
    if profile.dialect != request.dialect:
        raise ValueError("Проверьте диалект подключения")
    data = request.model_copy(deep=True)
    if selection is not None:
        data.cubes = dict(selection.queries)
    allowed = {data.product, *data.sources, *data.related_products}
    for name in allowed:
        _table(name, data.dialect)
    generated = agent.run(data, llm)
    plan = Plan(profile.name, data.dialect, tuple(sorted(allowed)), generated.assertions)
    plan.unverified.extend(generated.unverified)
    if selection is not None:
        plan.unverified.extend(selection.unverified)
    cubes = generated.cube_queries

    def expand(sql):
        return _expand(sql, data.dialect, allowed, cubes)

    for label, check in generated.checks.items():
        control = (coverage or {}).get(label)
        if not control:
            plan.pending_checks[label] = expand(check.sql)
            continue
        plan.jobs.append(Job(label, expand(control), expand(check.sql), (), (), logical=True))
    for label, pair in generated.comparisons.items():
        title = label
        if selection:
            for alias, uid in selection.identifiers.items():
                if label.endswith(f"→ {alias}"):
                    title = f"{label.rsplit('→', 1)[0]}→ куб {uid}"
        plan.jobs.append(Job(title, expand(pair.expected_sql), expand(pair.actual_sql),
                             tuple(pair.keys), tuple(pair.metrics)))
    if generated.rebuild_sql:
        if not data.metrics or not data.dimensions:
            plan.unverified.append("Пересборка ПВ, нужны ключи и метрики")
        elif data.filters and not (product_slice_sql and slice_confirmed):
            plan.unverified.append("Пересборка ПВ, подтвердите одинаковые фильтры обеих сторон")
        else:
            actual = product_slice_sql or f"SELECT * FROM {_table(data.product, data.dialect)}"
            validate(actual, data.dialect, {data.product})
            plan.jobs.append(Job("Пересборка → ПВ", expand(generated.rebuild_sql),
                                 expand(actual), tuple(data.dimensions), tuple(data.metrics)))
    for i, sample in enumerate(samples or [], 1):
        validate(sample.actual_sql, data.dialect, {data.product, *cubes})
        plan.jobs.append(Job(f"XLSX {i}, {sample.location}", "", expand(sample.actual_sql),
                             tuple(sample.keys), tuple(sample.metrics), sample=sample))
    return plan


def attach_coverage(plan: Plan, label: str, slice_sql: str) -> Plan:
    if label not in plan.pending_checks:
        raise ValueError("Тезис отсутствует в списке ожидающих проверок")
    used = validate(slice_sql, plan.db, set(plan.tables))
    test_sql = plan.pending_checks[label]
    if not used.intersection(sources(test_sql, plan.db)):
        raise ValueError("Контрольный срез не связан с источниками тезиса")
    control = _select(slice_sql, plan.db, sorted(used))
    job = Job(label, control, test_sql, (), (), logical=True)
    pending = dict(plan.pending_checks)
    del pending[label]
    return replace(plan, jobs=[*plan.jobs, job], pending_checks=pending)


def _sample_records(sample: Sample, limit: int):
    rows = sample_rows(sample.path, sample.location)
    try:
        header = next(rows, None)
        if not header or any(value is None for value in header):
            raise CheckUnavailable("Уточните диапазон и заголовки семпла")
        names = [str(value).strip() for value in header]
        names = [sample.rename.get(name, name) for name in names]
        if not all(names) or len(names) != len(set(names)):
            raise CheckUnavailable("Колонки семпла неоднозначны")
        for index, row in enumerate(rows, 1):
            if index > limit:
                raise CheckUnavailable("Превышен лимит строк семпла")
            if any(value is not None for value in row):
                yield dict(zip(names, row, strict=True))
    finally:
        rows.close()


def _key(value):
    if value is None or not str(value).strip():
        raise CheckUnavailable("Обнаружен пустой компонент ключа")
    if isinstance(value, datetime) and value.time() == time.min and value.tzinfo is None:
        value = value.date()
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (float, Decimal)) and Decimal(str(value)).is_finite():
        if value == int(value):
            return str(int(value))
    return str(value).strip()


def _decimal(value):
    text = str(value).strip().replace("\u00a0", "").replace("\u202f", "").replace(" ", "")
    try:
        number = Decimal(text.replace(",", "."))
    except InvalidOperation as error:
        raise CheckUnavailable("Проверьте числовой формат и единицы измерения") from error
    if not number.is_finite():
        raise CheckUnavailable("Обнаружено неконечное значение")
    return number


def _index(rows, keys, metrics):
    result = {}
    counts = Counter()
    for row in rows:
        if not set(keys + metrics).issubset(row):
            raise CheckUnavailable("Нет обязательных колонок для сверки")
        key = tuple(_key(row[k]) for k in keys)
        counts[key] += 1
        result[key] = row
    return result, counts


def compare_rows(
    label: str,
    expected: Iterable[dict],
    actual: Iterable[dict],
    keys: Iterable[str],
    metrics: Iterable[str],
    tolerances: dict[str, Decimal] | None = None,
    partial: bool = False,
    max_examples: int = 100,
) -> Report:
    keys, metrics = tuple(keys), tuple(metrics)
    if not metrics or len(set(keys + metrics)) != len(keys + metrics) or max_examples < 1:
        raise CheckUnavailable("Проверьте список ключей, метрик и лимит примеров")
    limits = {name: _decimal((tolerances or {}).get(name, 0)) for name in metrics}
    if any(value < 0 for value in limits.values()):
        raise CheckUnavailable("Отрицательный допуск недопустим")
    left, lc = _index(expected, keys, metrics)
    right, rc = _index(actual, keys, metrics)
    report = Report(counts={label: 0})
    if not left:
        report.unverified.append(f"{label}, контрольный срез пуст")
        return report

    def mismatch(key, metric, a, b):
        report.counts[label] += 1
        if len(report.differences) < max_examples:
            report.differences.append(Difference(
                level=label, key=dict(zip(keys, key, strict=True)), metric=metric,
                expected="NULL" if a is None else str(a), actual="NULL" if b is None else str(b),
            ))

    for key in sorted(set(left) if partial else set(left) | set(right)):
        if lc[key] > 1 or rc[key] > 1:
            if lc[key] > 1:
                mismatch(key, "Уникальность ключа в контрольных данных", 1, lc[key])
            if rc[key] > 1:
                mismatch(key, "Уникальность ключа в проверяемых данных", 1, rc[key])
            continue
        if lc[key] != rc[key]:
            mismatch(key, "Количество строк по ключу", lc[key], rc[key])
            continue
        for metric in metrics:
            a, b = left[key][metric], right[key][metric]
            if a is None or b is None:
                if a is not b:
                    mismatch(key, metric, a, b)
                elif a is None:
                    note = f"{label}, нет значения для {metric} с обеих сторон"
                    if note not in report.unverified:
                        report.unverified.append(note)
                continue
            with localcontext() as context:
                context.prec = 80
                if abs(_decimal(a) - _decimal(b)) > limits[metric]:
                    mismatch(key, metric, a, b)
    if not report.differences and not report.unverified:
        report.passed.append(label)
    return report


def _execute_job(client, profile, job, limit, examples, tolerances):
    if job.logical:
        exists = f"SELECT 1 AS present FROM (\n{job.expected}\n) AS checked_slice LIMIT 1"
        if not _read(client, profile, exists, 1):
            raise CheckUnavailable("Контрольный срез пуст")
        count_sql = f"SELECT count(*) AS violations FROM (\n{job.actual}\n) AS violated"
        count = int(_read(client, profile, count_sql, 1)[0]["violations"])
        result = Report(counts={job.label: count})
        if count:
            result.differences.append(Difference(
                level=job.label, key={}, metric="Количество нарушений", expected="0", actual=str(count)
            ))
        else:
            result.passed.append(job.label)
        return result
    expected = (_sample_records(job.sample, limit) if job.sample
                else _read(client, profile, job.expected, limit))
    actual = _read(client, profile, job.actual, limit)
    return compare_rows(job.label, expected, actual, job.keys, job.metrics, tolerances,
                        partial=bool(job.sample and job.sample.partial), max_examples=examples)


def execute_plan(
    profile: Profile,
    plan: Plan,
    approved_sql: set[str],
    tolerances: dict[str, Decimal] | None = None,
    row_limit: int = 150000,
    max_examples: int = 100,
) -> Report:
    if (profile.name, profile.dialect) != (plan.profile, plan.db):
        raise ValueError("План подготовлен для другого подключения")
    if not 1 <= row_limit <= 500000 or max_examples < 1:
        raise ValueError("Проверьте лимиты сверки")
    report = Report(unverified=list(plan.unverified))
    for label in plan.pending_checks:
        report.unverified.append(f"{label}, нужен SELECT строк проверяемого среза")
    if not plan.jobs:
        report.unverified.append("Нет подготовленных проверок")
        return report
    with connection(profile) as client:
        for job in plan.jobs:
            try:
                statements = [job.actual] if job.sample else [job.expected, job.actual]
                for sql in statements:
                    if sql not in approved_sql:
                        raise CheckUnavailable("Запрос не согласован")
                    validate(sql, plan.db, set(plan.tables))
                result = _execute_job(client, profile, job, row_limit, max_examples, tolerances)
                report.counts.update(result.counts)
                report.passed.extend(result.passed)
                report.unverified.extend(result.unverified)
                report.differences.extend(result.differences)
            except CheckUnavailable as error:
                report.unverified.append(f"{job.label}, {error}")
            except Exception as error:
                report.unverified.append(f"{job.label}, ошибка проверки, {type(error).__name__}")
    return report

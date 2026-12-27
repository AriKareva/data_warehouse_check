from decimal import Decimal, localcontext
from typing import Literal

from sqlglot import exp
from pydantic import Field

from . import sql_developer_tools as dev
from . import test_generator_tools as checks
from .core import Model, YandexGPT
from .source_analysis_tools import connection, get_inventory
from .sql import dialect, query, validate
from .test_generator_agent import Pair, Request, run
from .workflow import FinancialWorkflow, _approve, _ask, _dump, _load
from .business_key import find_key


class Quality(Model):
    standalone: bool = False
    input_questions: list[str] = Field(default_factory=list)
    branch: Literal["export", "fundamental", "logical"]
    unique: bool = True
    non_null: bool = True
    metric_null: bool = True
    join_balance: bool = False
    check_totals: bool = True
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    hypotheses: bool = False
    date_field: str = ""
    start: str = ""
    end: str = ""
    diagnose: bool = True


class RecordedModel:
    def __init__(self, workflow):
        self.flow = workflow
        self.model = YandexGPT()

    def ask(self, task, data, schema):
        result = self.model.ask(task, data, schema)
        self.flow.record(self.flow.block, "Ответ агента", result.model_dump(mode="json"))
        return result


def totals(rows, metrics):
    result = {}
    with localcontext() as ctx:
        ctx.prec = 80
        for metric in metrics:
            values = [checks._decimal(row[metric]) for row in rows if row.get(metric) is not None]
            result[metric] = str(sum(values, Decimal(0))) if values else "NULL"
    return result


def formulas(sql, db, metrics):
    if not sql:
        return ["Скрипт не предоставлен, формула неизвестна"]
    try:
        tree = query(sql, db)
        result = []
        for i, select in enumerate(tree.find_all(exp.Select), 1):
            parts = [node.sql(dialect=dialect(db)) for node in select.expressions
                     if node.alias_or_name in metrics]
            for key in ("where", "group", "having"):
                if select.args.get(key):
                    parts.append(select.args[key].sql(dialect=dialect(db)))
            parts.extend(node.sql(dialect=dialect(db)) for node in select.args.get("joins", []))
            if parts:
                result.append(f"SELECT {i}: " + " · ".join(parts))
        return result or ["Для уточнения формулы нужен исходный SELECT с именами показателей"]
    except ValueError:
        return ["SQL не удалось разобрать, требуется ручная проверка"]


def compare(client, profile, job, tolerances):
    left = list(checks._sample_records(job.sample, 150000)) if job.sample else checks._read(
        client, profile, job.expected, 150000)
    right = checks._read(client, profile, job.actual, 150000)
    partial = bool(job.sample and job.sample.partial)
    result = checks.compare_rows(job.label, left, right, job.keys, job.metrics, tolerances, partial)
    if partial:
        keys = {tuple(checks._key(row[k]) for k in job.keys) for row in left}
        right = [row for row in right if tuple(checks._key(row[k]) for k in job.keys) in keys]
    examples = []
    for item in result.differences:
        kind = "changed"
        if item.metric == "Количество строк по ключу":
            kind = "source_only" if item.actual == "0" else "target_only"
        elif item.metric.startswith("Уникальность ключа"):
            kind = "duplicate"
        examples.append({"kind": kind, **item.model_dump()})
    expected = totals(left, job.metrics)
    actual = totals(right, job.metrics)
    summary = {}
    with localcontext() as ctx:
        ctx.prec = 80
        for key in job.metrics:
            if "NULL" not in (expected[key], actual[key]):
                summary[key] = str(Decimal(actual[key]) - Decimal(expected[key]))
    return result, {"expected_rows": len(left), "actual_rows": len(right),
                    "expected_totals": expected, "actual_totals": actual, "delta_totals": summary,
                    "partial": partial, "examples": examples}


def logical(client, profile, job):
    result = checks._execute_job(client, profile, job, 150000, 100, {})
    rows = []
    if result.differences:
        sql = f"SELECT * FROM (\n{job.actual}\n) AS violations LIMIT 10"
        rows = checks._read(client, profile, sql, 10)
    return result, {"violations": [{k: str(v) for k, v in row.items()} for row in rows]}


class QualityWorkflow(FinancialWorkflow):
    def __init__(self, profiles, files, writer, saver, options, record):
        self.options = options
        self.record = record
        self.block = "analyze_spec"
        super().__init__(profiles, files, None, writer, RecordedModel(self), saver)

    def _requirements(self, state, task):
        self.record("analyze_spec", "Параметры задачи", task.model_dump(mode="json"))
        result = super()._requirements(state, task)
        if result.get("checklist"):
            self.record("analyze_spec", "Разбор ТЗ", result["checklist"])
        return result

    def _confirm_input(self, state, task):
        if self.options.input_questions:
            _approve("input_questions", questions=self.options.input_questions,
                     message="Продолжить с текущими параметрами или отменить блок и уточнить ТЗ")
        if self.options.branch == "fundamental" and not task.samples:
            check = (state.get("checklist") or {}).get("checklist", {})
            if not check.get("sample_ids"):
                task = task.model_copy(update={"no_sample_confirmed": True})
        return super()._confirm_input(state, task)

    def _resolve(self, state, task):
        self.block = "analyze_spec"
        if task.mode == "audit" and (task.samples or self.options.branch == "logical") and not task.required:
            if task.profile in self.profiles and (not task.primary_sql or self.options.standalone):
                result = {"resolved": {}, "status": "ready", "route": "finish"}
                self.record("analyze_spec", "Входные данные согласованы", task.model_dump(mode="json"))
                return result
        result = super()._resolve(state, task)
        self.record("analyze_spec", "Поиск источников", result.get("resolved", {}))
        if result.get("status") == "ready":
            self.record("analyze_spec", "Входные данные согласованы", result.get("task", task.model_dump(mode="json")))
        return result

    def _draft(self, state, task):
        self.block = "build_mart"
        if len(state.get("versions", [])) > task.revision_limit:
            return {"status": "report", "route": "finish", "message": "Исчерпан лимит исправлений"}
        result = super()._draft(state, task)
        self.record(self.block, "Проект SQL", result.get("draft") or result)
        return result

    def _preflight(self, state, task):
        profile = self.profiles[task.profile]
        draft = _load(dev.Draft, state["draft"])
        tables = list(draft.sources)
        if draft.dictionary:
            tables.append(draft.dictionary.table)
        try:
            sql = dev._select(draft.sql, profile.dialect, tables)
            with connection(profile) as client:
                if profile.dialect == "clickhouse":
                    rows = client.query("EXPLAIN " + sql, settings=dev._settings(profile)).result_rows
                else:
                    rows = client.execute("EXPLAIN " + sql).fetchall()
            self.record("build_mart", "EXPLAIN", {"plan": "\n".join(str(r[0]) for r in rows)})
        except Exception as error:
            return {"message": f"Проверьте SQL и доступ к источникам, EXPLAIN: {type(error).__name__}",
                    "route": "preflight_issue"}
        result = super()._preflight(state, task)
        if result.get("build"):
            self.record("build_mart", "Схема и контрольные суммы", result["build"])
        return result

    def _materialize(self, state, task):
        result = super()._materialize(state, task)
        self.record("build_mart", "Таблица создана", result)
        return result

    def _catalog(self, state, task):
        return {"target": state.get("target") or task.product, "cubes": {"queries": {}},
                "route": "review_cubes", "diagnosis": {}, "evidence": {}}

    def _review_cubes(self, state, task):
        return {"route": "generate"}

    def _scope(self, profile, target):
        from datetime import date

        db = profile.dialect
        sql = "SELECT * FROM " + dev._table(target, db)
        opt = self.options
        if opt.date_field:
            start, end = date.fromisoformat(opt.start), date.fromisoformat(opt.end)
            if start >= end:
                raise ValueError("Проверьте границы периода")
            field = dev._identifier(opt.date_field, db)
            sql += f" WHERE {field} >= '{start}' AND {field} < '{end}'"
        return sql

    def _fundamental(self, plan, task, profile, columns, fv, target, scope):
        if not fv or not set([target, *fv]).issubset(columns):
            plan.unverified.append("ФВ: нужны доступные физические таблицы и их колонки")
            return
        pair = self.llm.ask(
            "Независимо рассчитай показатели по методологии только из ФВ. expected_sql читает только ФВ, "
            "actual_sql читает только продуктовую витрину из указанного среза. Ключи и метрики сохраняй точно. "
            "Используй одинаковые границы периода. Не придумывай фильтры. При нехватке данных заполни blocked_reason.",
            {"sources": {n: columns[n] for n in fv}, "product": columns[target], "slice": scope,
             "methodology": task.methodology, "keys": task.dimensions, "metrics": task.metrics,
             "dialect": profile.dialect}, Pair)
        if pair.blocked_reason or pair.keys != task.dimensions or pair.metrics != task.metrics:
            plan.unverified.append("ФВ: " + (pair.blocked_reason or "Проверьте ключи и метрики"))
            return
        try:
            used = validate(pair.expected_sql, plan.db, set(fv))
            expected = dev._select(pair.expected_sql, plan.db, sorted(used))
            actual = dev._select(pair.actual_sql, plan.db, [target])
        except ValueError as error:
            plan.unverified.append("ФВ: " + str(error))
            return
        plan.jobs.append(checks.Job("ФВ → ПВ", expected, actual, tuple(pair.keys), tuple(pair.metrics)))
        if self.options.check_totals:
            fields = [dev._identifier(name, plan.db) for name in pair.metrics]
            totals_sql = ", ".join(f"sum({name}) AS {name}" for name in fields)
            left = f"SELECT {totals_sql} FROM (\n{expected}\n) AS source_totals"
            right = f"SELECT {totals_sql} FROM (\n{actual}\n) AS product_totals"
            plan.jobs.append(checks.Job("ФВ → ПВ, контрольные суммы", left, right, (), tuple(pair.metrics)))

    def _rules(self, plan, task, scope, state):
        keys = [dev._identifier(k, plan.db) for k in task.dimensions]
        metrics = [dev._identifier(k, plan.db) for k in task.metrics]
        base = f" FROM ({scope}) AS quality_scope"
        fields = ", ".join(keys)
        selected = ", ".join([*keys, *metrics])

        def rule(label, sql):
            plan.jobs.append(checks.Job(label, scope, sql, (), (), logical=True))

        if self.options.unique and keys:
            rule("Уникальность ключа", f"SELECT {fields}, count(*) AS copies{base} GROUP BY {fields} HAVING count(*) > 1")
        if self.options.non_null and keys:
            rule("Ключ без NULL", f"SELECT {selected}{base} WHERE " + " OR ".join(k + " IS NULL" for k in keys))
        if self.options.metric_null and metrics:
            rule("Показатели без NULL", f"SELECT {selected}{base} WHERE " + " OR ".join(m + " IS NULL" for m in metrics))
        if self.options.join_balance:
            draft = state.get("draft") or {}
            if draft.get("dictionary") and draft.get("baseline") and draft.get("sql"):
                before = draft["baseline"]
                after = draft["sql"]
                source = draft["dictionary"]["table"]
                plan.tables = tuple(dict.fromkeys([*plan.tables, source]))
                sql = (f"SELECT a.n AS before_join, b.n AS after_join FROM "
                       f"(SELECT count(*) AS n FROM ({before}) AS base_rows) AS a CROSS JOIN "
                       f"(SELECT count(*) AS n FROM ({after}) AS joined_rows) AS b WHERE a.n <> b.n")
                plan.jobs.append(checks.Job("Число строк до и после JOIN справочника МО", before, sql, (), (), logical=True))
            else:
                plan.unverified.append("Для контроля JOIN нужны отдельные версии SQL до и после добавления справочника МО")
        for metric in metrics:
            bounds = []
            for sign, value in (("<", self.options.minimum), (">", self.options.maximum)):
                if value is not None and value.is_finite():
                    bounds.append(f"{metric} {sign} {value}")
            if bounds:
                rule("Диапазон " + metric, f"SELECT {selected}{base} WHERE " + " OR ".join(bounds))

    def _generate(self, state, task):
        profile = self.profiles[task.profile]
        target = state["target"]
        scope = self._scope(profile, target)
        fv = sorted(set(state.get("resolved", {}).get("mapping", {}).values()) - {target})
        tables = [target, *fv]
        plan = checks.Plan(profile.name, profile.dialect, tuple(tables), [])
        self.block = "reconcile_with_export" if task.samples else "reconcile_with_fundamental"
        if self.options.branch == "logical":
            self.block = "logical_tests"
        self.record(self.block, "Целевая витрина", {"target": target, "slice": scope, "sources": fv})
        if not task.dimensions:
            def log_key(data):
                self.record(self.block, "Подбор ключа МО и периода", data)
            keys, available = find_key(profile, target, scope, task, self.files, self.options.date_field, log_key)
            if not keys:
                reply = _ask("business_key", columns=available, target=target,
                             message="Не найден уникальный ключ МО и периода, уточните детализацию")
                keys = reply.get("keys", [])
                if not keys or not set(keys).issubset(available):
                    raise ValueError("Укажите поля из списка доступных колонок")
            task = task.model_copy(update={"dimensions": keys,
                                          "samples": [s.model_copy(update={"keys": keys}) for s in task.samples]})
            self.record(self.block, "Применённый ключ", {"keys": keys})
        inventory = get_inventory([profile], {n: [] for n in tables}, tables)
        columns = {t.name: list(t.columns) for server in inventory.servers for t in server.tables if t.access == "readable"}
        if self.options.branch != "logical":
            if task.samples:
                for i, ref in enumerate(task.samples, 1):
                    sql = ref.actual_sql.replace("{product}", target)
                    if ref.actual_sql.strip() == "SELECT * FROM {product}":
                        sql = scope
                    sql = dev._select(sql, plan.db, [target])
                    sample = checks.Sample(self._file(ref.file), ref.location, sql, ref.keys, ref.metrics, ref.rename, ref.partial)
                    plan.jobs.append(checks.Job(f"XLSX {i}, {ref.location}", "", sql, tuple(ref.keys),
                                                tuple(ref.metrics), sample=sample))
            elif self.options.branch == "fundamental":
                self._fundamental(plan, task, profile, columns, fv, target, scope)
            else:
                plan.unverified.append("XLSX: укажите контрольный файл и диапазон")
        self.block = "logical_tests"
        include_logic = not self.options.standalone or self.options.branch == "logical"
        if include_logic:
            self._rules(plan, task, scope, state)
        if self.options.hypotheses:
            generated = run(Request(mode="logical", dialect=plan.db, methodology=task.methodology,
                                    product=target, columns=columns, sources=fv, dimensions=task.dimensions,
                                    metrics=task.metrics, filters=[scope]), self.llm)
            plan.assertions = generated.assertions
            plan.unverified.extend(generated.unverified)
            for label, check in generated.checks.items():
                if check.sql:
                    plan.pending_checks[label] = check.sql
        if include_logic and not any(job.logical for job in plan.jobs) and not plan.pending_checks:
            plan.unverified.append("Нет выбранных логических проверок")
        return {"task": task.model_dump(mode="json"), "plan": _dump(plan), "route": "coverage"}

    def _coverage(self, state, task):
        result = super()._coverage(state, task)
        for job in result["plan"]["jobs"]:
            block = "logical_tests" if job["logical"] else ("reconcile_with_export" if job["sample"] else "reconcile_with_fundamental")
            self.record(block, "План проверки", {"label": job["label"], "actual_sql": job["actual"],
                                                 "expected_sql": job["expected"], "tables": result["plan"]["tables"],
                                                 "keys": job["keys"], "metrics": job["metrics"]})
        return result

    def _execute(self, state, task):
        profile = self.profiles[task.profile]
        plan = _load(checks.Plan, state["plan"])
        report = checks.Report(unverified=list(plan.unverified))
        report.unverified.extend(f"{k}, не подтверждён срез" for k in plan.pending_checks)
        for job in plan.jobs:
            block = "logical_tests" if job.logical else ("reconcile_with_export" if job.sample else "reconcile_with_fundamental")
            detail = {"label": job.label, "actual_sql": job.actual, "expected_sql": job.expected,
                      "keys": list(job.keys), "metrics": list(job.metrics)}
            if job.sample:
                detail["location"] = job.sample.location
            if not job.logical:
                original = (state.get("draft") or {}).get("sql") or task.primary_sql
                detail["product_formula"] = formulas(original, task.source_db if task.mode == "audit" else plan.db, job.metrics)
                detail["control_formula"] = (["Эталонные значения из выгрузки, формула не установлена"]
                                             if job.sample else formulas(job.expected, plan.db, job.metrics))
                if task.mode == "audit" and original:
                    detail["product_formula"].insert(0, "По предоставленному SQL, совпадение с развёрнутой версией не подтверждено")
            try:
                for sql in (job.actual, job.expected):
                    if sql:
                        validate(sql, plan.db, set(plan.tables))
                with connection(profile) as client:
                    if job.logical:
                        result, values = logical(client, profile, job)
                    else:
                        result, values = compare(client, profile, job, task.tolerances)
                detail.update(values)
                if not job.logical and values.get("examples"):
                    reasons = []
                    for example in values["examples"]:
                        reason = {"duplicate": "Ключ не уникален, однозначно сравнить показатель нельзя",
                                  "source_only": "В ПВ нет строки с контрольным ключом",
                                  "target_only": "Строка ПВ отсутствует в полном эталонном срезе"}.get(example["kind"])
                        if reason and reason not in reasons:
                            reasons.append(reason)
                    detail["observed"] = reasons
                detail["count"] = result.counts.get(job.label)
                detail["unverified"] = result.unverified
                detail["outcome"] = {"failed": "FAIL", "passed": "PASS", "incomplete": "NEEDS_DATA"}[result.status]
                report.counts.update(result.counts)
                report.passed.extend(result.passed)
                report.differences.extend(result.differences)
                report.unverified.extend(result.unverified)
            except Exception as error:
                message = str(error) if isinstance(error, checks.CheckUnavailable) else type(error).__name__
                report.unverified.append(f"{job.label}, {message}")
                detail.update(outcome="NEEDS_DATA", error=message)
            self.record(block, "Проверка", detail)
        versions = list(state["versions"])
        if task.mode == "develop_and_test":
            versions.append({"sql": state["draft"]["sql"], "counts": report.counts,
                             "unverified": report.unverified, "target": state["target"]})
        self.record("report", "Итог итерации", _dump(report))
        return {"report": _dump(report), "status": report.status, "route": "finish", "versions": versions}

    def _review_diagnosis(self, state, task):
        if not self.options.diagnose:
            return {"route": "finish"}
        return super()._review_diagnosis(state, task)

    def _diagnose(self, state, task):
        self.block = "report"
        result = super()._diagnose(state, task)
        self.record("report", "Диагностика", result["diagnosis"])
        return result

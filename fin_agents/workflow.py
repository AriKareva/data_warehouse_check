from contextlib import AbstractContextManager
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Literal, TypedDict
from uuid import uuid4

from langchain_core.runnables import RunnableLambda
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import Field, TypeAdapter

from . import diagnostic_tools as diagnostics
from . import requirements_agent as requirements
from . import requirements_tools as documents
from . import source_analysis_agent as sources
from . import source_analysis_tools as catalog
from . import sql_developer_tools as development
from . import test_generator_agent as tests
from . import test_generator_tools as validation
from .core import Dialect, LLM, Model, YandexGPT
from .sql import adapt, sources as sql_sources, split_name


class Reference(Model):
    file: str
    location: str
    actual_sql: str
    keys: list[str]
    metrics: list[str]
    rename: dict[str, str] = Field(default_factory=dict)
    partial: bool = True


class Task(Model):
    mode: Literal["develop", "develop_and_test", "audit"]
    task: str = Field(min_length=1)
    validation: Literal["logical", "reconcile", "both"] = "both"
    file: str = ""
    sheets: list[str] | None = None
    blocks: list[requirements.Block] = Field(default_factory=list)
    no_sample_confirmed: bool = False
    source_db: Dialect = "clickhouse"
    profile: str = ""
    required: dict[str, list[str]] = Field(default_factory=dict)
    local_mapping: dict[str, str] = Field(default_factory=dict)
    primary_sql: str = ""
    fragments: list[str] = Field(default_factory=list)
    methodology: str = ""
    output: list[str] = Field(default_factory=list)
    dictionary: development.OrganizationDictionary | None = None
    prefix: str = "finance"
    product: str = ""
    related_products: list[str] = Field(default_factory=list)
    dimensions: list[str] = Field(default_factory=list)
    metrics: list[str] = Field(default_factory=list)
    filters: list[str] = Field(default_factory=list)
    cube_ids: list[str] = Field(default_factory=list)
    cube_columns: dict[str, list[str]] = Field(default_factory=dict)
    samples: list[Reference] = Field(default_factory=list)
    product_slice: str = ""
    scope: str = ""
    tolerances: dict[str, Decimal] = Field(default_factory=dict)
    revision_limit: int = Field(default=5, ge=1, le=10)


class State(TypedDict, total=False):
    task: dict
    checklist: dict
    resolved: dict
    draft: dict
    build: dict
    target: str
    cubes: dict
    plan: dict
    report: dict
    evidence: dict
    diagnosis: dict
    versions: list[dict]
    correction: str
    status: str
    route: str
    message: str


class _Cancel(Exception):
    pass


def _ask(step, **payload):
    answer = interrupt({"step": step, **payload})
    if not isinstance(answer, dict) or answer.get("cancel"):
        raise _Cancel
    return answer


def _approve(step, **payload):
    answer = _ask(step, **payload)
    if answer.get("approve") is not True:
        raise _Cancel
    return answer


def _dump(value):
    return TypeAdapter(type(value)).dump_python(value, mode="json")


def _load(model, value):
    return TypeAdapter(model).validate_python(value)


def _update(task, values, allowed):
    if not isinstance(values, dict) or set(values) - set(allowed):
        raise ValueError("Недопустимые поля уточнения")
    return Task.model_validate({**task.model_dump(), **values}).model_dump(mode="json")


def _node(function):
    def invoke(state):
        try:
            return function(state, Task.model_validate(state["task"]))
        except _Cancel:
            return {"status": "cancelled", "route": "finish"}

    return RunnableLambda(invoke, name=function.__name__)


def _route(state):
    return state["route"]


def _subgraph(nodes, start, routes):
    graph = StateGraph(State)
    for name, function in nodes.items():
        graph.add_node(name, _node(function))
    graph.add_edge(START, start)
    for name, targets in routes.items():
        graph.add_conditional_edges(name, _route, {**{t: t for t in targets}, "finish": END})
    return graph.compile()


def _history(state, task):
    history = diagnostics.RevisionHistory(task.scope or task.task, "product", task.revision_limit)
    for item in state.get("versions", []):
        report = validation.Report(counts=item["counts"], unverified=item["unverified"])
        history.record(history.scope, item["sql"], report)
    return history


class FinancialWorkflow:
    def __init__(
        self,
        profiles: list[catalog.Profile],
        files: dict[str, Path] | None = None,
        cubes: validation.CubeCatalog | None = None,
        writer: Callable[[catalog.Profile], AbstractContextManager[Any]] | None = None,
        llm: LLM | None = None,
        checkpointer=None,
    ):
        self.profiles = {profile.name: profile for profile in profiles}
        if len(self.profiles) != len(profiles):
            raise ValueError("Имена профилей должны быть уникальны")
        self.files = dict(files or {})
        self.cubes = cubes
        self.writer = writer
        self.llm = llm or YandexGPT()
        self.graph = self._compile(checkpointer if checkpointer is not None else InMemorySaver())

    def _config(self, thread):
        return {"configurable": {"thread_id": thread}, "recursion_limit": 300}

    def start(self, task: Task):
        thread = uuid4().hex
        state = {"task": task.model_dump(mode="json"), "versions": [], "status": "started"}
        return thread, self.graph.invoke(state, self._config(thread))

    def resume(self, thread: str, answer: dict):
        config = self._config(thread)
        snapshot = self.graph.get_state(config)
        if not snapshot.next or not any(t.interrupts for t in snapshot.tasks):
            raise ValueError("Нет ожидающего ответа шага")
        return self.graph.invoke(Command(resume=answer), config)

    def _file(self, key):
        if key not in self.files:
            raise ValueError("Добавьте файл в реестр доступных вложений")
        return Path(self.files[key])

    def _requirements(self, state, task):
        if not task.file and not task.blocks:
            return {"checklist": {}, "route": "confirm_input"}
        result = documents.analyze_requirements(
            task.task, self._file(task.file) if task.file else None,
            task.sheets, task.blocks, task.source_db,
            task.no_sample_confirmed or bool(task.samples) or task.mode == "audit",
            self.llm,
        )
        return {"checklist": result.model_dump(mode="json"), "route": "confirm_input"}

    def _confirm_input(self, state, task):
        current = task.model_dump(mode="json")
        raw = state.get("checklist")
        questions = []
        if raw:
            result = requirements.Result.model_validate(raw)
            check = result.checklist
            current["primary_sql"] = task.primary_sql or result.primary_sql
            current["fragments"] = task.fragments or result.fragments
            current["methodology"] = task.methodology or "\n".join(
                [check.methodology, *check.metrics_and_formulas, *check.constraints]
            ).strip()
            current["output"] = task.output or check.output_columns
            if not task.required:
                current["required"] = {n: [] for n in check.sources if n.count(".") == 1}
            questions.extend(check.questions)
        if task.mode != "audit" and not task.samples and not task.no_sample_confirmed:
            questions.append("Привяжите контрольные диапазоны к SQL или подтвердите отсутствие семпла")
        if task.mode == "audit" and not task.product:
            questions.append("Укажите существующую ПВ со схемой")
        if not current["methodology"] and (task.mode != "develop" or not current["primary_sql"]):
            questions.append("Уточните правила расчёта")
        proposed = Task.model_validate(current)
        if raw or questions:
            reply = _approve("requirements", questions=questions, checklist=raw, proposed=current)
            updates = reply.get("changes", {})
            current = _update(proposed, updates, set(Task.model_fields) - {"mode"})
            if {"blocks", "file", "sheets"}.intersection(updates):
                current = _update(task, updates, set(Task.model_fields) - {"mode"})
                return {"task": current, "route": "requirements"}
        chosen = Task.model_validate(current)
        if (chosen.mode == "audit" and not chosen.product
                or chosen.mode != "audit" and not chosen.samples and not chosen.no_sample_confirmed
                or not chosen.methodology and (chosen.mode != "develop" or not chosen.primary_sql)):
            return {"task": current, "route": "confirm_input"}
        if chosen.product:
            split_name(chosen.product)
        return {"task": current, "route": "resolve"}

    def _resolve(self, state, task):
        required = dict(task.required)
        if task.primary_sql and (task.mode != "audit" or task.validation != "logical"):
            try:
                info = documents.inspect_sql(task.primary_sql, task.source_db)
            except ValueError as error:
                return {"resolved": {"questions": [str(error)]}, "route": "choose_source"}
            for table, fields in info.tables.items():
                if table in task.local_mapping.values():
                    continue
                if table not in required or not required[table]:
                    required[table] = fields
        if not required and task.mode == "audit" and task.profile in self.profiles:
            if task.validation == "logical":
                return {"resolved": {}, "route": "finish", "status": "ready"}
        if not required or not self.profiles or any(name.count(".") != 1 for name in required):
            return {"resolved": {"requested": required}, "route": "choose_source"}
        result = catalog.analyze_sources(
            list(self.profiles.values()), required, task.profile, task.local_mapping,
            task.metrics, self.llm,
        )
        current = _update(task, {"required": required}, {"required"})
        if result.questions or not result.mapping:
            return {"task": current, "resolved": result.model_dump(), "route": "choose_source"}
        profile = task.profile or result.recommendation
        return {"resolved": result.model_dump(), "status": "ready", "route": "finish",
                "task": _update(Task.model_validate(current), {"profile": profile}, {"profile"})}

    def _choose_source(self, state, task):
        reply = _ask("sources", matrix=state.get("resolved"), profiles=list(self.profiles),
                     required=task.required, message="Уточните профиль и ФВ со схемами")
        changes = reply.get("changes", {})
        if reply.get("tables"):
            names = catalog.parse_table_list(reply["tables"])
            changes["required"] = {**task.required, **{n: task.required.get(n, []) for n in names}}
        current = _update(task, changes, {"required", "profile", "local_mapping", "metrics",
                                          "primary_sql", "source_db"})
        return {"task": current, "route": "resolve"}

    def _draft(self, state, task):
        if task.mode == "audit":
            raise ValueError("Изменение витрины в режиме аудита запрещено")
        previous = state.get("draft", {}).get("sql", "")
        draft = development.prepare_draft(
            self.profiles[task.profile], sources.Result.model_validate(state["resolved"]),
            primary_sql=task.primary_sql, source_db=task.source_db,
            methodology=task.methodology, fragments=task.fragments, output=task.output,
            dictionary=task.dictionary, previous_sql=previous,
            diagnosis=state.get("correction", ""), llm=self.llm,
        )
        if draft.sql and any(v["sql"].strip() == draft.sql.strip() for v in state["versions"]):
            return {"status": "report", "message": "Повтор ранее проверенной версии", "route": "finish"}
        return {"draft": _dump(draft), "route": "review_sql"}

    def _review_sql(self, state, task):
        draft = _load(development.Draft, state["draft"])
        if draft.questions:
            answer = _ask("clarify_sql", questions=draft.questions)
            changes = answer.get("changes", {})
            current = _update(task, changes, {"dictionary", "output", "methodology", "fragments"})
            return {"task": current, "route": "draft_sql"}
        _approve("review_sql", profile=task.profile, draft=state["draft"])
        return {"route": "preflight"}

    def _preflight(self, state, task):
        draft = _load(development.Draft, state["draft"])
        try:
            build = development.plan_build(
                self.profiles[task.profile], draft, task.prefix, draft.sql,
                metrics=task.metrics, expected_columns=task.output or None,
            )
        except ValueError as error:
            return {"message": str(error), "route": "preflight_issue"}
        return {"build": _dump(build), "route": "review_ddl"}

    def _preflight_issue(self, state, task):
        answer = _ask("preflight_issue", reason=state["message"], draft=state["draft"])
        current = _update(task, answer.get("changes", {}), {"dictionary", "output", "metrics"})
        return {"task": current, "correction": answer.get("instruction", ""), "route": "draft_sql"}

    def _review_ddl(self, state, task):
        if not self.writer:
            return {"status": "planned", "message": "Нет профиля записи в fin_sandbox", "route": "finish"}
        _approve("create_sandbox", plan=state["build"])
        return {"route": "materialize"}

    def _materialize(self, state, task):
        if task.mode == "audit" or not self.writer:
            raise ValueError("Запись не разрешена")
        profile = self.profiles[task.profile]
        build = _load(development.BuildPlan, state["build"])
        with self.writer(profile) as client:
            target = development.build_sandbox(profile, build, build.ddl, client)
        return {"target": target, "status": "built", "route": "finish", "message": ""}

    def _catalog(self, state, task):
        target = state.get("target") or task.product
        profile = self.profiles[task.profile]
        selected = validation.CubeSelection()
        if self.cubes and (task.validation != "logical" or task.cube_ids):
            source = task.product or target
            selected = validation.read_cubes(
                self.cubes, profile, source, task.related_products, task.cube_ids or None
            )
            if source != target:
                for alias, sql in selected.queries.items():
                    mapping = {n: target if n == source else n for n in sql_sources(sql, profile.dialect)}
                    selected.queries[alias] = adapt(sql, profile.dialect, profile.dialect, mapping)
        return {"target": target, "cubes": _dump(selected), "route": "review_cubes",
                "evidence": {}, "diagnosis": {}}

    def _review_cubes(self, state, task):
        selection = _load(validation.CubeSelection, state["cubes"])
        missing = [uid for uid in selection.identifiers.values() if not task.cube_columns.get(uid)]
        if missing or selection.unverified or task.validation != "logical" and not selection.queries:
            reply = _ask("cube_metadata", missing_columns=missing, cubes=state["cubes"],
                         message="Укажите поля по ID куба, повторите поиск или продолжите с неполной проверкой")
            current = _update(task, reply.get("changes", {}), {"cube_ids", "cube_columns", "related_products"})
            if reply.get("retry") or reply.get("approve") is not True:
                return {"task": current, "route": "catalog"}
            return {"task": current, "route": "generate"}
        return {"route": "generate"}

    def _generate(self, state, task):
        profile = self.profiles[task.profile]
        target = state["target"]
        selection = _load(validation.CubeSelection, state["cubes"])
        mapping = state.get("resolved", {}).get("mapping", {})
        tables = sorted({target, *mapping.values(), *task.related_products})
        inventory = catalog.get_inventory([profile], {name: [] for name in tables}, tables)
        columns = {table.name: list(table.columns) for table in inventory.servers[0].tables
                   if table.access == "readable"}
        for alias, uid in selection.identifiers.items():
            if task.cube_columns.get(uid):
                columns[alias] = task.cube_columns[uid]
        rebuild = state.get("draft", {}).get("sql", "") if task.mode != "audit" else task.primary_sql
        if task.mode == "audit" and rebuild and task.validation != "logical":
            names = sql_sources(rebuild, task.source_db)
            replacements = {n: mapping.get(n, n) for n in names}
            rebuild = adapt(rebuild, task.source_db, profile.dialect, replacements)
        fv = list(mapping.values())
        if task.dictionary and task.dictionary.table not in fv:
            fv.append(task.dictionary.table)
            extra = catalog.get_inventory([profile], {task.dictionary.table: []}, [task.dictionary.table])
            for table in extra.servers[0].tables:
                if table.access == "readable":
                    columns[table.name] = list(table.columns)
        request = tests.Request(
            mode=task.validation, dialect=profile.dialect, methodology=task.methodology,
            product=target, related_products=task.related_products, columns=columns,
            sources=fv, rebuild_sql=rebuild, dimensions=task.dimensions,
            metrics=task.metrics, filters=task.filters,
        )
        samples = []
        for reference in task.samples:
            params = reference.model_dump(exclude={"file"})
            params["actual_sql"] = reference.actual_sql.replace("{product}", target)
            samples.append(validation.Sample(path=self._file(reference.file), **params))
        plan = validation.generate_plan(
            profile, request, self.llm, selection=selection, samples=samples,
            product_slice_sql=task.product_slice.replace("{product}", target),
            slice_confirmed=bool(task.product_slice),
        )
        plan.unverified.extend(inventory.errors.values())
        for name in set(tables) - set(columns):
            plan.unverified.append(f"Нет подтверждённых метаданных {name}")
        return {"plan": _dump(plan), "route": "coverage"}

    def _coverage(self, state, task):
        plan = _load(validation.Plan, state["plan"])
        if plan.pending_checks:
            reply = _ask("coverage", assertions=state["plan"]["assertions"],
                         pending=plan.pending_checks, target=state["target"])
            for label, sql in reply.get("coverage", {}).items():
                plan = validation.attach_coverage(plan, label, sql)
        return {"plan": _dump(plan), "route": "review_tests"}

    def _review_tests(self, state, task):
        _approve("test_queries", profile=task.profile, plan=state["plan"],
                 tolerances=state["task"]["tolerances"])
        return {"route": "execute"}

    def _execute(self, state, task):
        plan = _load(validation.Plan, state["plan"])
        approved = {sql for job in plan.jobs for sql in (job.actual, job.expected) if sql}
        report = validation.execute_plan(self.profiles[task.profile], plan, approved, task.tolerances)
        versions = list(state["versions"])
        if task.mode == "develop_and_test":
            if versions and set(versions[0]["counts"]) != set(report.counts):
                report.unverified.append("Изменился состав проверок, версии нельзя сравнивать автоматически")
            versions.append({"sql": state["draft"]["sql"], "counts": report.counts,
                             "unverified": report.unverified, "target": state["target"]})
        return {"report": _dump(report), "status": report.status, "route": "finish",
                "versions": versions}

    def _review_diagnosis(self, state, task):
        report = _load(validation.Report, state["report"])
        if not report.differences:
            return {"route": "finish"}
        groups = set()
        examples = []
        for diff in report.differences:
            group = (diff.level, diff.metric)
            if group not in groups:
                examples.append(diff)
                groups.add(group)
        for diff in report.differences:
            if len(examples) >= 10:
                break
            if diff not in examples:
                examples.append(diff)
        reply = _ask("diagnostic_input", counts=report.counts,
                     differences=[d.model_dump() for d in examples[:10]],
                     message="Разрешить анализ расхождений и SQL моделью")
        if reply.get("approve") is not True:
            return {"route": "finish"}
        return {"route": "diagnose"}

    def _diagnose(self, state, task):
        profile = self.profiles[task.profile]
        report = _load(validation.Report, state["report"])
        scripts = dict(state["cubes"]["queries"])
        audit = task.mode == "audit"
        sql = task.primary_sql if audit else state["draft"]["sql"]
        if sql:
            scripts["product"] = sql
        history = None if audit else _history(state, task)
        versions = list(state["versions"])
        evidence = _load(diagnostics.Evidence, state.get("evidence", {}))
        diagnosis = diagnostics.diagnose(
            profile, report, task.methodology, scripts, state["plan"]["tables"],
            mode="audit" if audit else "development", history=history,
            evidence=evidence, approved_evidence=set(evidence.observations), llm=self.llm,
        )
        return {"diagnosis": _dump(diagnosis), "versions": versions, "route": "decision"}

    def _decision(self, state, task):
        diagnosis = _load(diagnostics.Diagnosis, state["diagnosis"])
        if diagnosis.probes and not state.get("evidence"):
            answer = _ask("diagnostic_queries", probes=state["diagnosis"]["probes"])
            if answer.get("approve") is True:
                return {"route": "probe"}
        if task.mode == "develop_and_test" and diagnosis.result.action == "propose_revision":
            answer = _ask("revision", findings=state["diagnosis"]["result"]["findings"],
                          best_sql=diagnosis.best_sql)
            if answer.get("approve") is True:
                correction = "\n".join(item.recommendation for item in diagnosis.result.findings)
                return {"correction": correction, "route": "finish", "status": "revise"}
        return {"route": "finish", "status": "report"}

    def _probe(self, state, task):
        diagnosis = _load(diagnostics.Diagnosis, state["diagnosis"])
        evidence = diagnostics.collect_evidence(
            self.profiles[task.profile], diagnosis.probes,
            {p.sql for p in diagnosis.probes}, state["plan"]["tables"],
        )
        return {"evidence": _dump(evidence), "route": "review_evidence"}

    def _review_evidence(self, state, task):
        reply = _ask("share_evidence", evidence=state["evidence"],
                     message="Выберите ID разрешённых для передачи модели наблюдений")
        ids = set(reply.get("ids", []))
        if not ids:
            return {"route": "finish", "status": "report"}
        evidence = _load(diagnostics.Evidence, state["evidence"])
        if not ids.issubset(evidence.observations):
            raise ValueError("Неизвестный идентификатор наблюдения")
        evidence.observations = {k: evidence.observations[k] for k in ids}
        return {"evidence": _dump(evidence), "route": "diagnose"}

    def _compile(self, saver):
        preparation = _subgraph(
            {"requirements": self._requirements, "confirm_input": self._confirm_input,
             "resolve": self._resolve, "choose_source": self._choose_source},
            "requirements",
            {"requirements": ["confirm_input"], "confirm_input": ["requirements", "resolve", "confirm_input"],
             "resolve": ["choose_source"], "choose_source": ["resolve"]},
        )
        builder = _subgraph(
            {"draft_sql": self._draft, "review_sql": self._review_sql, "preflight": self._preflight,
             "preflight_issue": self._preflight_issue, "review_ddl": self._review_ddl,
             "materialize": self._materialize},
            "draft_sql",
            {"draft_sql": ["review_sql"], "review_sql": ["draft_sql", "preflight"],
             "preflight": ["preflight_issue", "review_ddl"], "preflight_issue": ["draft_sql"],
             "review_ddl": ["materialize"], "materialize": []},
        )
        checker = _subgraph(
            {"catalog": self._catalog, "review_cubes": self._review_cubes, "generate": self._generate,
             "coverage": self._coverage, "review_tests": self._review_tests, "execute": self._execute},
            "catalog",
            {"catalog": ["review_cubes"], "review_cubes": ["catalog", "generate"],
             "generate": ["coverage"], "coverage": ["review_tests"],
             "review_tests": ["execute"], "execute": []},
        )
        inspector = _subgraph(
            {"review_diagnosis": self._review_diagnosis, "diagnose": self._diagnose,
             "decision": self._decision, "probe": self._probe, "review_evidence": self._review_evidence},
            "review_diagnosis",
            {"review_diagnosis": ["diagnose"], "diagnose": ["decision"],
             "decision": ["probe"], "probe": ["review_evidence"], "review_evidence": ["diagnose"]},
        )
        graph = StateGraph(State)
        graph.add_node("prepare", preparation)
        graph.add_node("develop", builder)
        graph.add_node("validate", checker)
        graph.add_node("diagnostics", inspector)
        graph.add_edge(START, "prepare")
        graph.add_conditional_edges("prepare", _after_prepare, ["develop", "validate", END])
        graph.add_conditional_edges("develop", _after_build, ["validate", END])
        graph.add_conditional_edges("validate", _after_validation, ["diagnostics", END])
        graph.add_conditional_edges("diagnostics", _after_diagnosis, ["develop", END])
        return graph.compile(checkpointer=saver)


def _after_prepare(state):
    if state["status"] != "ready":
        return END
    return "validate" if state["task"]["mode"] == "audit" else "develop"


def _after_build(state):
    if state["status"] == "built" and state["task"]["mode"] == "develop_and_test":
        return "validate"
    return END


def _after_validation(state):
    return "diagnostics" if state["status"] == "failed" else END


def _after_diagnosis(state):
    if state["task"]["mode"] == "develop_and_test" and state["status"] == "revise":
        return "develop"
    return END

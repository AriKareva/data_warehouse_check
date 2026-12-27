import os
from uuid import UUID, uuid4

from fastapi import BackgroundTasks, HTTPException
from psycopg.types.json import Jsonb

import backend_store as store
import quality_log
from fin_agents.flow_contracts import Build, Check, Export, Flow, Fundamental, Output, Page, PORTS, Report, Spec
from fin_agents.materials import materials
from fin_agents.quality import Quality
from fin_agents.workflow import Task


def make_request(node, inputs, profile):
    if isinstance(node, Spec):
        blocks = [dict(location="Текст блока", kind="text", content=node.text)] if node.text else []
        task = Task(mode="develop", task=node.name, blocks=blocks, file=str(node.file or ""),
                    sheets=node.sheets or None, source_db=node.dialect, revision_limit=3)
        return dict(task=task.model_dump(mode="json"), analysis_only=True, allow_yandex=True)
    spec = next((v for v in inputs if v.kind == "spec"), None)
    prev = next((v for v in inputs if v.kind != "spec"), None)
    source = spec or prev
    build = isinstance(node, Build)
    fundamental = isinstance(node, Fundamental)
    export = isinstance(node, Export)
    method = node.methodology or (source.methodology if source else "")
    if not method and export:
        method = "Сопоставить значения показателей по ключу с контрольной выгрузкой"
    if not method and not build and not fundamental and not export and not node.hypotheses:
        method = "Проверить заданные ограничения по полям текущей витрины"
    metrics = node.metrics or (prev.metrics if prev else [])
    keys = node.keys or (prev.keys if prev and not build else [])
    sql = getattr(node, "sql", "")
    if source and source.primary_sql:
        if build and sql and sql != source.primary_sql:
            raise ValueError("Уберите конфликтующий SQL блока, в ТЗ уже задан исходный запрос")
        sql = source.primary_sql if build else sql or source.primary_sql
    required = list(getattr(node, "sources", []))
    if source and (build or fundamental):
        required.extend(source.sources)
    if not build and not metrics:
        raise ValueError("Укажите показатели в настройках проверки")
    target = "" if build else node.product or (prev.product if prev else "")
    if not build and not target:
        raise ValueError("Укажите ПВ со схемой или подключите выход сборки")
    if prev and prev.product and target and prev.product != target:
        raise ValueError("ПВ блока отличается от входной, удалите лишнюю связь")
    if prev and build and prev.product and not sql:
        required.append(prev.product)
    dictionary = None
    if build and node.dictionary:
        dictionary = dict(table=node.dictionary, source_key=node.source_key, dictionary_key=node.dictionary_key,
                          name_column=node.name_column, output_column=node.output_column)
    samples = []
    if export:
        samples.append(dict(file=str(node.file), location=node.location, actual_sql="SELECT * FROM {product}",
                            keys=keys, metrics=metrics, partial=node.partial))
    if build and spec and spec.sample_ranges:
        if not spec.sample_file or not metrics:
            raise ValueError("Для семпла из ТЗ укажите метрики в блоке сборки и проверьте исходную книгу")
        for location in spec.sample_ranges:
            samples.append(dict(file=str(spec.sample_file), location=location, actual_sql="SELECT * FROM {product}",
                                keys=keys, metrics=metrics, partial=True))
    mode = "develop_and_test" if build and samples else "develop" if build else "audit"
    task = Task(mode=mode, task=node.name, product=target,
                validation="reconcile" if fundamental or samples else "logical",
                profile=profile, dimensions=keys, metrics=metrics, samples=samples, dictionary=dictionary,
                methodology=method, required={k: [] for k in required if k.count(".") == 1},
                source_db=source.dialect if source else getattr(node, "dialect", "clickhouse"),
                primary_sql=sql if build or fundamental else (prev.executed_sql if prev else sql),
                fragments=source.fragments if source else [],
                output=source.columns if source else [], revision_limit=3,
                tolerances={k: getattr(node, "tolerance", 0) for k in metrics},
                no_sample_confirmed=build and not spec)
    options = node.model_dump(mode="json", include=set(Quality.model_fields))
    quality = Quality(branch="export" if samples else "fundamental" if fundamental or build else "logical",
                      input_questions=spec.questions if spec else [],
                      standalone=True, **options)
    return dict(task=task.model_dump(mode="json"), quality=quality.model_dump(mode="json"),
                profile_ids=[str(node.profile)], sandbox_profile_id=str(node.writer) if build else None,
                allow_yandex=True)


def output(node, row):
    result = row["result"] or {}
    task = result.get("task") or row["request"]["task"]
    check = result.get("checklist") or {}
    if not isinstance(node, Spec):
        check = {}
    status = {"built": "PASS", "passed": "PASS", "failed": "FAIL"}.get(result.get("status"), "NEEDS_DATA")
    report = result.get("report") or {}
    if report.get("differences"):
        status = "FAIL"
    elif report.get("unverified"):
        status = "NEEDS_DATA"
    if row["phase"] == "cancelled":
        status = "CANCELLED"
    elif isinstance(node, Spec) and check:
        status = "NEEDS_DATA" if result.get("needs_input") else "PASS"
    docs = materials(result)
    if row["journal"]:
        docs.update(quality_log.documents(row["journal"], row["phase"]))
    method = task.get("methodology") or "\n".join([check.get("methodology", ""),
              *check.get("metrics_and_formulas", []), *check.get("constraints", [])])
    return Output(producer=node.id, run_id=row["id"], kind=PORTS[node.kind][1], status=status,
                  sample_file=node.file if isinstance(node, Spec) else None,
                  sample_ranges=check.get("sample_ids", []),
                  executed_sql=(result.get("draft") or {}).get("sql", ""),
                  product=result.get("target") or task.get("product", ""), methodology=method,
                  keys=task.get("dimensions", []), metrics=task.get("metrics", []),
                  sources=check.get("sources", list(task.get("required", {}))),
                  primary_sql=result.get("primary_sql") or task.get("primary_sql", ""),
                  dialect=task["source_db"], fragments=result.get("fragments", task.get("fragments", [])),
                  columns=check.get("output_columns", task.get("output", [])), questions=check.get("questions", []),
                  documents=list(docs), summary=row["error"] or result.get("message") or
                  ("ПВ собрана, сверка не проводилась" if result.get("status") == "built" else status))


def aggregate(db, project, node, inputs, names):
    status = "FAIL" if any(i.status == "FAIL" for i in inputs) else "PASS"
    if status == "PASS" and any(i.status != "PASS" for i in inputs):
        status = "NEEDS_DATA"
    lines = ["# " + node.name, "Итог по входам: " + status]
    if not any(i.kind in ("check", "report") or "quality-report.md" in i.documents for i in inputs):
        lines.append("На входе нет результатов проверок, качество витрины не подтверждено")
    for item in inputs:
        lines.extend(["## " + names[item.producer], item.status, item.summary, item.product,
                      "Ключ: " + ", ".join(item.keys), *item.questions])
        if item.run_id:
            row = db.execute("SELECT result,settings->'journal' AS journal,phase FROM runs "
                             "WHERE id=%s AND project_id=%s", (item.run_id, project)).fetchone()
            if row["journal"] and (item.kind == "check" or (row["result"] or {}).get("report")):
                lines.append(quality_log.report(row["journal"], row["phase"]))
            elif row["result"]:
                docs = materials(row["result"])
                lines.append(docs.get("pipeline-report.md") or docs.get("requirements.md") or item.methodology)
    run = uuid4()
    db.execute("INSERT INTO runs(id,project_id,phase,request,settings,result) VALUES "
               "(%s,%s,'completed',%s,'{}',%s)", (run, project, Jsonb({"task": {"task": node.name}}),
               Jsonb({"pipeline_report": "\n\n".join(lines)})))
    return Output(producer=node.id, kind="report", status=status, run_id=run,
                  documents=["pipeline-report.md"], summary="Сводка входов, " + str(len(inputs)))


def advance(batch_id, previous):
    with store.database() as db:
        batch = db.execute("SELECT b.*,p.project_id,j.account_id FROM flow_batches b "
                           "JOIN flow_pages p ON p.id=b.page_id JOIN projects j ON j.id=p.project_id "
                           "WHERE b.id=%s AND NOT b.finished FOR UPDATE OF b", (batch_id,)).fetchone()
        if not batch or batch["current_run"] != previous:
            return
        flow = Flow.model_validate(batch["snapshot"])
        outputs = batch["outputs"]
        project, account = batch["project_id"], batch["account_id"]
        names = {n.id: n.name for n in flow.nodes}
        if previous:
            row = db.execute("SELECT id,phase,request,error,result,settings->'journal' AS journal "
                             "FROM runs WHERE id=%s", (previous,)).fetchone()
            if row["phase"] in ("running", "waiting", "queued"):
                return
            node = next(n for n in flow.nodes if n.id == batch["current_node"])
            outputs[str(node.id)] = output(node, row).model_dump(mode="json")
        for node in flow.ordered():
            if str(node.id) in outputs:
                continue
            inputs = [Output.model_validate(outputs[str(k)]) for k in node.inputs]
            try:
                if isinstance(node, Report):
                    item = aggregate(db, project, node, inputs, names)
                else:
                    if any(v.status == "CANCELLED" or (v.status == "NEEDS_DATA" and not
                           (v.kind == "spec" and v.run_id and v.documents)) for v in inputs):
                        raise ValueError("Сначала уточните данные входного блока")
                    profile = getattr(node, "profile", None)
                    settings = store.settings_snapshot(db, account, project, [profile] if profile else [],
                                                       False, getattr(node, "writer", None))
                    name = db.execute("SELECT name FROM profiles WHERE id=%s AND account_id=%s",
                                      (profile, account)).fetchone() if profile else None
                    request = make_request(node, inputs, name["name"] if name else "")
                    run = uuid4()
                    settings["thread"] = str(run)
                    files = {ref["file"] for ref in request["task"]["samples"]}
                    if request["task"]["file"]:
                        files.add(request["task"]["file"])
                    if not files.issubset(settings["files"]):
                        raise ValueError("Проверьте привязку файлов блока")
                    settings["files"] = sorted(files)
                    db.execute("INSERT INTO runs(id,project_id,phase,request,settings) "
                               "VALUES (%s,%s,'queued',%s,%s)", (run, project, Jsonb(request), Jsonb(settings)))
                    db.execute("UPDATE flow_batches SET current_run=%s,current_node=%s,outputs=%s WHERE id=%s",
                               (run, node.id, Jsonb(outputs), batch_id))
                    return run
            except ValueError as error:
                item = Output(producer=node.id, kind=PORTS[node.kind][1], status="NEEDS_DATA", summary=str(error))
            outputs[str(node.id)] = item.model_dump(mode="json")
        db.execute("UPDATE flow_batches SET current_run=NULL,current_node=NULL,finished=true,outputs=%s "
                   "WHERE id=%s", (Jsonb(outputs), batch_id))


def drive(batch_id, previous, execute):
    while True:
        run = advance(batch_id, previous)
        if not run:
            return
        execute(run)
        previous = run


def continue_after(run, execute):
    with store.database() as db:
        batch = db.execute("SELECT id FROM flow_batches WHERE current_run=%s", (run,)).fetchone()
    if batch:
        drive(batch["id"], run, execute)


def validate(db, project, account, node, launch=False):
    file = getattr(node, "file", None)
    if file and not db.execute("SELECT 1 FROM workbooks WHERE project_id=%s AND id=%s",
                               (project, file)).fetchone():
        raise HTTPException(422, "Выберите файл текущего проекта")
    for attr, role in (("profile", "data"), ("writer", "sandbox")):
        key = getattr(node, attr, None)
        if key and not db.execute("SELECT 1 FROM profiles WHERE account_id=%s AND id=%s AND role=%s",
                                  (account, key, role)).fetchone():
            raise HTTPException(422, "Проверьте подключение блока")
    if not launch:
        return
    issue = ""
    if isinstance(node, Spec) and not (file or node.text):
        issue = "добавьте ТЗ"
    elif isinstance(node, Report) and not node.inputs:
        issue = "выберите входы отчёта"
    elif isinstance(node, (Build, Check)) and not node.profile:
        issue = "выберите подключение"
    elif isinstance(node, Build) and not node.writer:
        issue = "выберите подключение для записи в песочницу"
    elif isinstance(node, Export) and not (file and node.location):
        issue = "выберите файл и диапазон"
    elif isinstance(node, Check) and any((node.date_field, node.start, node.end)):
        from datetime import date
        try:
            if not node.date_field or date.fromisoformat(node.start) >= date.fromisoformat(node.end):
                issue = "проверьте границы периода"
        except ValueError:
            issue = "укажите даты в формате ГГГГ-ММ-ДД"
    if issue:
        raise HTTPException(422, node.name + ", " + issue)


def register(app, User, project_for, execute):
    root = "/projects/{project_id}/pages"

    @app.get(root)
    def pages(project_id: UUID, session: User):
        with store.database() as db:
            project_for(db, project_id, session["account_id"])
            return db.execute("SELECT id,body FROM flow_pages WHERE project_id=%s ORDER BY created_at",
                              (project_id,)).fetchall()

    @app.put(root + "/{page_id}")
    def save(project_id: UUID, page_id: UUID, page: Page, session: User):
        with store.database() as db:
            account = session["account_id"]
            project_for(db, project_id, account)
            for flow in page.flows:
                for node in flow.nodes:
                    validate(db, project_id, account, node)
            body = page.model_dump(mode="json")
            body["revision"] += 1
            if page.revision == 0:
                db.execute("INSERT INTO flow_pages(id,project_id,body) VALUES (%s,%s,%s)",
                           (page_id, project_id, Jsonb(body)))
            elif not db.execute("UPDATE flow_pages SET body=%s WHERE id=%s AND project_id=%s "
                                "AND (body->>'revision')::int=%s RETURNING id",
                                (Jsonb(body), page_id, project_id, page.revision)).fetchone():
                raise HTTPException(409, "Страница уже изменена, откройте проект заново")
            return body

    @app.post(root + "/{page_id}/run/{flow_id}", status_code=202)
    def start(project_id: UUID, page_id: UUID, flow_id: UUID, revision: int, allow_yandex: bool,
              session: User, background: BackgroundTasks):
        if not allow_yandex or not all(os.getenv(k) for k in ("YANDEX_FOLDER_ID", "YANDEX_API_KEY")):
            raise HTTPException(422, "Проверьте настройки YandexGPT и согласие на передачу данных")
        with store.database() as db:
            account = session["account_id"]
            project_for(db, project_id, account)
            row = db.execute("SELECT body FROM flow_pages WHERE id=%s AND project_id=%s FOR UPDATE",
                             (page_id, project_id)).fetchone()
            if not row or row["body"]["revision"] != revision:
                raise HTTPException(409, "Обновите страницу проекта")
            flow = next((f for f in Page.model_validate(row["body"]).flows if f.id == flow_id), None)
            if not flow or not flow.nodes:
                raise HTTPException(422, "Добавьте блоки")
            for node in flow.nodes:
                validate(db, project_id, account, node, True)
            if db.execute("SELECT id FROM flow_batches WHERE page_id=%s AND flow_id=%s AND NOT finished",
                          (page_id, flow_id)).fetchone():
                raise HTTPException(409, "Пайплайн уже запущен")
            batch = uuid4()
            db.execute("INSERT INTO flow_batches(id,page_id,flow_id,snapshot) VALUES (%s,%s,%s,%s)",
                       (batch, page_id, flow_id, Jsonb(flow.model_dump(mode="json"))))
        background.add_task(drive, batch, None, execute)
        return {"id": batch}

    @app.get(root + "/{page_id}/history")
    def history(project_id: UUID, page_id: UUID, session: User):
        with store.database() as db:
            project_for(db, project_id, session["account_id"])
            return db.execute("SELECT b.id,b.flow_id,b.created_at,b.finished,b.current_node,b.current_run,"
                              "r.phase,r.revision,b.outputs,b.snapshot FROM flow_batches b JOIN flow_pages p "
                              "ON p.id=b.page_id LEFT JOIN runs r ON r.id=b.current_run "
                              "WHERE p.project_id=%s AND p.id=%s ORDER BY b.created_at DESC",
                              (project_id, page_id)).fetchall()

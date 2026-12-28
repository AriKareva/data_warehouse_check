import os
import re
import secrets
from contextlib import asynccontextmanager
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import Depends, FastAPI, Form, HTTPException, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg.errors import UniqueViolation
from pwdlib import PasswordHash
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from starlette.middleware.trustedhost import TrustedHostMiddleware

import runner
import store
from fin_agents import logic
from fin_agents.core import UserError
from fin_agents.reader import MAX_SIZE, read_file
from fin_agents.report import render_pdf
from fin_agents.sources import connection
from fin_agents.sql import is_query
from library import Library


@asynccontextmanager
async def lifespan(app):
    for run_id in store.initialize():
        runner.submit(run_id)
    yield
    runner.pool.shutdown(wait=False, cancel_futures=True)


app = FastAPI(title="Тестирование витрин", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]"])
passwords = PasswordHash.recommended()
bearer = HTTPBearer(auto_error=False)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Credentials(Input):
    login: str = Field(min_length=3, max_length=100, pattern=r"^[\w.@-]+$")
    password: SecretStr = Field(min_length=12, max_length=256)


class ConnectionInput(Input):
    name: str = Field(min_length=1, max_length=100)
    dialect: Literal["clickhouse", "greenplum"]
    host: str = Field(min_length=1, max_length=253, pattern=r"^[a-zA-Z0-9.:-]+$")
    port: int = Field(ge=1, le=65535)
    database: str = Field(min_length=1, max_length=128)
    username: str = Field(min_length=1, max_length=128)
    password: SecretStr = Field(min_length=1, max_length=1024)


class PasswordInput(Input):
    password: SecretStr = Field(min_length=1, max_length=1024)


class Check(Input):
    id: str = Field(default="", max_length=64)
    title: str = Field(min_length=1, max_length=300, pattern=r"\S")
    sql: str = Field(max_length=100000)
    enabled: bool = True


class Checks(Input):
    checks: list[Check] = Field(min_length=1, max_length=200)


class Query(Input):
    sql: str = Field(min_length=1, max_length=100000)


@app.exception_handler(RequestValidationError)
async def invalid_input(request, error):
    fields = [str(item["loc"][-1]) for item in error.errors()]
    return JSONResponse(status_code=422, content={"detail": "Проверьте поля " + ", ".join(fields)})


@app.exception_handler(UniqueViolation)
async def duplicate(request, error):
    return JSONResponse(status_code=409, content={"detail": "Такое имя уже используется"})


def required(row):
    if row is None:
        raise HTTPException(404, "Объект не найден")
    return row


def current_user(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
    if credentials:
        with store.database() as db:
            row = db.execute("SELECT account_id,token_hash FROM sessions WHERE token_hash=%s AND expires_at>now()",
                             (store.digest(credentials.credentials),)).fetchone()
        if row:
            return row
    raise HTTPException(401, "Необходима авторизация")


User = Annotated[dict, Depends(current_user)]


@app.post("/auth/register", status_code=201)
def register(data: Credentials):
    with store.database() as db:
        return db.execute("INSERT INTO accounts(id,login,password_hash) VALUES (%s,%s,%s) RETURNING id,login",
                          (uuid4(), data.login.casefold(),
                           passwords.hash(data.password.get_secret_value()))).fetchone()


@app.post("/auth/login")
def login(data: Credentials):
    with store.database() as db:
        row = db.execute("SELECT id,password_hash FROM accounts WHERE login=%s", (data.login.casefold(),)).fetchone()
        if not row or not passwords.verify(data.password.get_secret_value(), row["password_hash"]):
            raise HTTPException(401, "Неверный логин или пароль")
        token = secrets.token_urlsafe(48)
        db.execute("DELETE FROM sessions WHERE expires_at<=now()")
        db.execute("INSERT INTO sessions(token_hash,account_id,expires_at) VALUES (%s,%s,now()+interval '12 hours')",
                   (store.digest(token), row["id"]))
    return {"access_token": token}


@app.post("/auth/logout", status_code=204)
def logout(user: User):
    with store.database() as db:
        db.execute("DELETE FROM sessions WHERE token_hash=%s", (user["token_hash"],))


@app.get("/connections")
def list_connections(user: User):
    with store.database() as db:
        return db.execute("SELECT id,name,dialect,host,port,dbname AS database,username FROM profiles "
                          "WHERE account_id=%s AND role='data' ORDER BY name", (user["account_id"],)).fetchall()


@app.post("/connections", status_code=201)
def add_connection(data: ConnectionInput, user: User):
    allowed = {item.strip().lower() for item in os.getenv("FIN_ALLOWED_SOURCES", "").split(",")}
    if f"{data.host.lower()}:{data.port}" not in allowed:
        raise HTTPException(403, "Добавьте адрес источника в FIN_ALLOWED_SOURCES")
    secret = store.cipher().encrypt(data.password.get_secret_value().encode())
    with store.database() as db:
        return db.execute(
            "INSERT INTO profiles(id,account_id,name,role,dialect,host,port,dbname,username,secret) "
            "VALUES (%s,%s,%s,'data',%s,%s,%s,%s,%s,%s) RETURNING id,name",
            (uuid4(), user["account_id"], data.name.strip(), data.dialect, data.host, data.port,
             data.database, data.username, secret)).fetchone()


@app.put("/connections/{profile_id}/password", status_code=204)
def change_password(profile_id: UUID, data: PasswordInput, user: User):
    secret = store.cipher().encrypt(data.password.get_secret_value().encode())
    with store.database() as db:
        required(db.execute("UPDATE profiles SET secret=%s WHERE id=%s AND account_id=%s RETURNING id",
                            (secret, profile_id, user["account_id"])).fetchone())


@app.post("/connections/{profile_id}/check", status_code=204)
def check_connection(profile_id: UUID, user: User):
    profile = required(store.load_profiles(user["account_id"]).get(str(profile_id)))
    try:
        with connection(profile) as client:
            if profile.dialect == "clickhouse":
                client.query("SELECT 1")
            else:
                client.execute("SELECT 1")
    except Exception as error:
        raise HTTPException(502, f"Нет подключения, {type(error).__name__}") from error


def read_upload(file):
    body = file.file.read(MAX_SIZE + 1)
    try:
        return read_file(file.filename or "", body)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


def read_uploads(files):
    if len(files) > 10:
        raise HTTPException(422, "Приложите не больше 10 файлов")
    return [read_upload(file) for file in files]


@app.get("/knowledge")
def list_documents(user: User):
    with store.database() as db:
        return db.execute("SELECT id,name,kind,source,created_at FROM documents WHERE account_id=%s "
                          "ORDER BY created_at DESC", (user["account_id"],)).fetchall()


@app.post("/knowledge", status_code=201)
def add_document(file: UploadFile, user: User):
    document = read_upload(file)
    Library(user["account_id"]).save(document["name"], document["kind"], document["text"], "Загружен вручную")
    return {"name": document["name"], "kind": document["kind"]}


@app.delete("/knowledge/{document_id}", status_code=204)
def delete_document(document_id: UUID, user: User):
    with store.database() as db:
        required(db.execute("DELETE FROM documents WHERE id=%s AND account_id=%s RETURNING id",
                            (document_id, user["account_id"])).fetchone())


def find_run(db, run_id, user, lock=False):
    sql = "SELECT * FROM test_runs WHERE id=%s AND account_id=%s"
    if lock:
        sql += " FOR UPDATE"
    return required(db.execute(sql, (run_id, user["account_id"])).fetchone())


def queue_run(db, run_id, state=None):
    db.execute("UPDATE test_runs SET status='queued',state=COALESCE(%s,state),question=NULL,error='',"
               "updated_at=clock_timestamp() WHERE id=%s",
               (store.to_json(state) if state is not None else None, run_id))


def run_title(mart):
    if not is_query(mart):
        return mart[:120]
    match = re.search(r"\bfrom\s+([\w.]+)", mart, re.I)
    return "Запрос" + (f" из {match.group(1)}" if match else "")


@app.get("/runs")
def list_runs(user: User):
    with store.database() as db:
        return db.execute("SELECT id,kind,title,status,created_at FROM test_runs WHERE account_id=%s "
                          "ORDER BY created_at DESC LIMIT 200", (user["account_id"],)).fetchall()


@app.post("/runs", status_code=202)
def start_run(user: User, kind: Annotated[Literal["logic", "reconcile"], Form()],
              mart: Annotated[str, Form(min_length=1, max_length=200000)],
              references: Annotated[str, Form(max_length=10000)] = "", files: list[UploadFile] = []):
    request = {"mart": mart.strip(), "references": references, "files": read_uploads(files)}
    if not request["mart"]:
        raise HTTPException(422, "Укажите витрину")
    run_id = uuid4()
    with store.database() as db:
        db.execute("INSERT INTO test_runs(id,account_id,kind,title,request) VALUES (%s,%s,%s,%s,%s)",
                   (run_id, user["account_id"], kind, run_title(request["mart"]), store.to_json(request)))
    runner.submit(run_id)
    return {"id": run_id}


@app.get("/runs/{run_id}")
def get_run(run_id: UUID, user: User):
    with store.database() as db:
        run = find_run(db, run_id, user)
    state = run["state"]
    steps = [title for title, step in runner.PIPELINES[run["kind"]]]
    return {"id": run["id"], "kind": run["kind"], "title": run["title"], "status": run["status"],
            "step": state["step"], "steps": steps, "question": run["question"], "error": run["error"],
            "checks": state.get("checks", []), "report": state.get("report"), "journal": run["journal"],
            "updated_at": run["updated_at"]}


@app.post("/runs/{run_id}/answer", status_code=202)
def answer_run(run_id: UUID, user: User, text: Annotated[str, Form(max_length=200000)] = "",
               skip: Annotated[bool, Form()] = False, files: list[UploadFile] = []):
    documents = read_uploads(files)
    with store.database() as db:
        run = find_run(db, run_id, user, lock=True)
        if run["status"] != "needs_input":
            raise HTTPException(409, "Этот вопрос уже обработан")
        question = run["question"]
        if skip and not question["can_skip"]:
            raise HTTPException(422, "Этот шаг нельзя пропустить")
        if not skip and question["key"] != "tables" and not text.strip() and not documents:
            raise HTTPException(422, "Приложите файл или напишите ответ")
        state = run["state"]
        state.setdefault("answers", {})[question["key"]] = {
            "text": text.strip(), "files": documents, "skip": skip, "question": question}
        queue_run(db, run_id, state)
    runner.submit(run_id)


def editable_run(run):
    if run["kind"] != "logic" or run["status"] not in ("awaiting_review", "ok"):
        raise HTTPException(409, "Сейчас проверки нельзя изменить")


def validate_query(run, user, sql):
    try:
        logic.prepare(store.load_profiles(user["account_id"]), run["state"]["mart"], sql)
    except KeyError as error:
        raise HTTPException(409, "Подключение этого запуска не найдено") from error
    except ValueError as error:
        raise HTTPException(422, str(error)) from error


@app.post("/runs/{run_id}/validate", status_code=204)
def validate_check(run_id: UUID, data: Query, user: User):
    with store.database() as db:
        run = find_run(db, run_id, user)
    editable_run(run)
    validate_query(run, user, data.sql)


def merge_check(data, old):
    if old is None:
        return {"id": uuid4().hex, "title": data.title, "description": data.title, "severity": "medium",
                "source": "user", "enabled": data.enabled, "sql": data.sql, "note": ""}
    changed = data.title != old["title"] or data.sql != old["sql"]
    source = "user_edited" if changed and old["source"] == "agent" else old["source"]
    description = data.title if data.title != old["title"] else old["description"]
    note = "" if data.sql != old["sql"] else old["note"]
    if not data.enabled and not note:
        note = "Отключена пользователем"
    return {**old, "title": data.title, "description": description, "source": source,
            "enabled": data.enabled, "sql": data.sql, "note": note}


@app.put("/runs/{run_id}/checks", status_code=202)
def run_checks(run_id: UUID, data: Checks, user: User):
    with store.database() as db:
        run = find_run(db, run_id, user)
    editable_run(run)
    if not any(item.enabled for item in data.checks):
        raise HTTPException(422, "Включите хотя бы одну проверку")
    old = {item["id"]: item for item in run["state"]["checks"]}
    checks = []
    for item in data.checks:
        if item.enabled:
            try:
                validate_query(run, user, item.sql)
            except HTTPException as error:
                raise HTTPException(error.status_code, f"{item.title}, {error.detail}") from error
        checks.append(merge_check(item, old.get(item.id)))
    with store.database() as db:
        fresh = find_run(db, run_id, user, lock=True)
        if fresh["updated_at"] != run["updated_at"]:
            raise HTTPException(409, "Запуск уже изменился, обновите страницу")
        state = fresh["state"]
        state.update(checks=checks, reviewed=True, step=logic.REVIEW_STEP)
        state.pop("report", None)
        queue_run(db, run_id, state)
    runner.submit(run_id)


@app.post("/runs/{run_id}/retry", status_code=202)
def retry_run(run_id: UUID, user: User):
    with store.database() as db:
        run = find_run(db, run_id, user, lock=True)
        if run["status"] != "error":
            raise HTTPException(409, "Повтор доступен после ошибки")
        queue_run(db, run_id)
    runner.submit(run_id)


@app.post("/runs/{run_id}/stop", status_code=204)
def stop_run(run_id: UUID, user: User):
    with store.database() as db:
        run = find_run(db, run_id, user, lock=True)
        if run["status"] in ("ok", "stopped"):
            raise HTTPException(409, "Запуск уже завершен")
        db.execute("UPDATE test_runs SET status='stopped',question=NULL,updated_at=clock_timestamp() WHERE id=%s",
                   (run_id,))


@app.get("/runs/{run_id}/report.pdf")
def download_report(run_id: UUID, user: User):
    with store.database() as db:
        run = find_run(db, run_id, user)
    report = required(run["state"].get("report"))
    try:
        body = render_pdf(report, run_id)
    except UserError as error:
        raise HTTPException(503, str(error)) from error
    return Response(body, media_type="application/pdf",
                    headers={"Content-Disposition": f'attachment; filename="report-{run_id}.pdf"'})

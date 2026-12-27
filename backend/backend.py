import os
import secrets
from functools import partial
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID, uuid4
from zipfile import BadZipFile, ZipFile

from fastapi import BackgroundTasks, Depends, FastAPI, HTTPException, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from langgraph.checkpoint.postgres import PostgresSaver
from langgraph.types import Command
from openpyxl import load_workbook
from psycopg.errors import UniqueViolation
from psycopg.types.json import Jsonb
from pwdlib import PasswordHash
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from starlette.middleware.trustedhost import TrustedHostMiddleware

import backend_store as store
import quality_log
from fin_agents.quality import Quality, QualityWorkflow
from fin_agents.materials import materials
import flow_service
from fin_agents.core import Dialect
from fin_agents.requirements_tools import analyze_requirements
from fin_agents.source_analysis_tools import connection
from fin_agents.workflow import FinancialWorkflow, Task


@asynccontextmanager
async def lifespan(app):
    store.initialize()
    yield


app = FastAPI(title="Финансовые витрины МО", lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1", "[::1]"])
passwords = PasswordHash.recommended()
auth = HTTPBearer(auto_error=False)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Credentials(Input):
    login: str = Field(min_length=3, max_length=100, pattern=r"^[\w.@-]+$")
    password: SecretStr = Field(min_length=12, max_length=256)


class Project(Input):
    name: str = Field(min_length=1, max_length=160, pattern=r"\S")
    description: str = Field(default="", max_length=4000)


class ConnectionInput(Input):
    name: str = Field(min_length=1, max_length=100, pattern=r"^[\w.-]+$")
    role: Literal["data", "catalog", "sandbox"] = "data"
    dialect: Dialect
    host: str = Field(min_length=1, max_length=253, pattern=r"^[a-zA-Z0-9.:-]+$")
    port: int = Field(ge=1, le=65535)
    database: str = Field(min_length=1, max_length=128)
    username: str = Field(min_length=1, max_length=128)
    password: SecretStr = Field(min_length=1, max_length=1024)


Column = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,126}$")]


class CubeInput(Input):
    profile_id: UUID
    table_name: str = Field(pattern=r"^[A-Za-z_]\w*\.[A-Za-z_]\w*$")
    id_column: Column
    sql_column: Column
    profile_column: Column | None = None


class Start(Input):
    task: Task
    quality: Quality | None = None
    analysis_only: bool = False
    profile_ids: list[UUID] = Field(default_factory=list, max_length=24)
    use_catalog: bool = False
    sandbox_profile_id: UUID | None = None
    allow_yandex: bool = False


class Resume(Input):
    revision: int = Field(ge=0)
    answer: dict
    confirm_target: str | None = None


class PasswordChange(Input):
    password: SecretStr = Field(min_length=1, max_length=1024)


@app.exception_handler(RequestValidationError)
async def invalid_input(request, error):
    fields = [{"field": list(e["loc"]), "type": e["type"]} for e in error.errors()]
    return JSONResponse(status_code=422, content={"detail": "Проверьте поля", "fields": fields})


@app.exception_handler(UniqueViolation)
async def duplicate(request, error):
    return JSONResponse(status_code=409, content={"detail": "Такое имя уже используется"})


def required(row):
    if row is None:
        raise HTTPException(404, "Объект не найден")
    return row


def user(credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(auth)]):
    if credentials:
        with store.database() as db:
            result = db.execute(
                "SELECT account_id, token_hash FROM sessions WHERE token_hash=%s AND expires_at>now()",
                (store.digest(credentials.credentials),),
            ).fetchone()
        if result:
            return result
    raise HTTPException(401, "Необходима авторизация", headers={"WWW-Authenticate": "Bearer"})


User = Annotated[dict, Depends(user)]


def project_for(db, project_id, account):
    return required(db.execute(
        "SELECT id,name,description,created_at FROM projects WHERE id=%s AND account_id=%s",
        (project_id, account),
    ).fetchone())


def run_for(db, run_id, account, lock=False):
    statement = (
        "SELECT r.id,r.project_id,r.phase,r.revision,r.pending,r.result,r.error,"
        "r.created_at,r.updated_at,r.request->'quality' AS quality,r.settings->'journal' AS journal "
        "FROM runs r JOIN projects p ON r.project_id=p.id "
        "WHERE r.id=%s AND p.account_id=%s"
    )
    if lock:
        statement += " FOR UPDATE OF r"
    return required(db.execute(statement, (run_id, account)).fetchone())


@app.get("/health")
def health():
    with store.database() as db:
        db.execute("SELECT 1")
    return {"status": "ok"}


@app.post("/auth/register", status_code=201)
def register(data: Credentials):
    hashed = passwords.hash(data.password.get_secret_value())
    with store.database() as db:
        return db.execute(
            "INSERT INTO accounts(id,login,password_hash) VALUES (%s,%s,%s) RETURNING id,login",
            (uuid4(), data.login.casefold(), hashed),
        ).fetchone()


@app.post("/auth/login")
def login(data: Credentials):
    with store.database() as db:
        row = db.execute("SELECT id,password_hash FROM accounts WHERE login=%s",
                         (data.login.casefold(),)).fetchone()
        if not row or not passwords.verify(data.password.get_secret_value(), row["password_hash"]):
            raise HTTPException(401, "Неверный логин или пароль")
        token = secrets.token_urlsafe(48)
        db.execute("DELETE FROM sessions WHERE expires_at<=now()")
        result = db.execute(
            "INSERT INTO sessions(token_hash,account_id,expires_at) "
            "VALUES (%s,%s,now()+interval '12 hours') RETURNING expires_at",
            (store.digest(token), row["id"]),
        ).fetchone()
    return {"access_token": token, "token_type": "bearer", **result}


@app.post("/auth/logout", status_code=204)
def logout(session: User):
    with store.database() as db:
        db.execute("DELETE FROM sessions WHERE token_hash=%s", (session["token_hash"],))


@app.get("/account")
def account(session: User):
    with store.database() as db:
        return db.execute("SELECT id,login,created_at FROM accounts WHERE id=%s",
                          (session["account_id"],)).fetchone()


@app.post("/projects", status_code=201)
def create_project(data: Project, session: User):
    with store.database() as db:
        return db.execute(
            "INSERT INTO projects(id,account_id,name,description) VALUES (%s,%s,%s,%s) "
            "RETURNING id,name,description,created_at",
            (uuid4(), session["account_id"], data.name.strip(), data.description),
        ).fetchone()


@app.get("/projects")
def projects(session: User):
    with store.database() as db:
        return db.execute(
            "SELECT id,name,description,created_at FROM projects WHERE account_id=%s "
            "ORDER BY created_at DESC", (session["account_id"],),
        ).fetchall()


@app.get("/projects/{project_id}")
def project_details(project_id: UUID, session: User):
    with store.database() as db:
        project = project_for(db, project_id, session["account_id"])
        project["files"] = db.execute(
            "SELECT id,filename,size_bytes,sheets,created_at FROM workbooks "
            "WHERE project_id=%s ORDER BY created_at DESC", (project_id,),
        ).fetchall()
        project["runs"] = db.execute(
            "SELECT id,phase,revision,created_at,updated_at,request->'task'->>'task' AS title, "
            "request->'task'->>'file' AS file_id,request->'task'->'sheets' AS sheets, "
            "COALESCE(settings->>'thread',id::text) AS thread,request->>'material_name' AS material_name, "
            "request->>'material_run' AS material_run,request->'quality' AS quality "
            "FROM runs WHERE project_id=%s ORDER BY created_at DESC", (project_id,),
        ).fetchall()
    return project


@app.get("/projects/{project_id}/files/{file_id}")
def download_book(project_id: UUID, file_id: UUID, session: User):
    with store.database() as db:
        project_for(db, project_id, session["account_id"])
        row = required(db.execute("SELECT filename FROM workbooks WHERE project_id=%s AND id=%s",
                                  (project_id, file_id)).fetchone())
    path = store.file_path(file_id)
    if not path.is_file():
        raise HTTPException(404, "Файл не найден на диске сервера")
    return FileResponse(path, filename=row["filename"], headers={"Cache-Control": "no-store"})


def run_materials(row):
    files = materials(row["result"] or {}) if row["phase"] == "completed" else {}
    if row.get("quality"):
        files.update(quality_log.documents(row.get("journal") or [], row["phase"]))
    return files


def material(db, project_id, run_id, name):
    row = required(db.execute("SELECT result,phase,request->'quality' AS quality,settings->'journal' AS journal "
                              "FROM runs WHERE id=%s AND project_id=%s",
                              (run_id, project_id)).fetchone())
    return required(run_materials(row).get(name))


@app.get("/projects/{project_id}/materials")
def list_materials(project_id: UUID, session: User):
    items = []
    with store.database() as db:
        project_for(db, project_id, session["account_id"])
        rows = db.execute("SELECT id,created_at,request->'task'->>'task' AS title,result,phase,"
                          "request->'quality' AS quality,settings->'journal' AS journal FROM runs "
                          "WHERE project_id=%s AND (phase='completed' OR settings ? 'journal') "
                          "ORDER BY created_at DESC", (project_id,))
        for row in rows:
            for name, content in run_materials(row).items():
                items.append(dict(run_id=row["id"], name=name, title=row["title"][:100],
                                  created_at=row["created_at"], size_bytes=len(content.encode())))
    return items


@app.get("/projects/{project_id}/materials/{run_id}/{name}")
def download_material(project_id: UUID, run_id: UUID, name: str, session: User):
    with store.database() as db:
        project_for(db, project_id, session["account_id"])
        body = material(db, project_id, run_id, name)
    return Response(body, media_type="text/plain", headers={"Cache-Control": "no-store",
                    "Content-Disposition": f'attachment; filename="{name}"'})


def save_workbook(upload, path):
    size = 0
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with path.open("xb") as output:
        path.chmod(0o600)
        while chunk := upload.file.read(1024 * 1024):
            size += len(chunk)
            if size > 64 * 1024 * 1024:
                raise HTTPException(413, "Размер книги превышает 64 МБ")
            output.write(chunk)
    with ZipFile(path) as archive:
        parts = archive.infolist()
        if len(parts) > 5000 or sum(p.file_size for p in parts) > 512 * 1024 * 1024:
            raise HTTPException(413, "Слишком большой объём распакованных данных")
        if any(p.filename.lower().endswith("vbaproject.bin") for p in parts):
            raise HTTPException(422, "Макросы не поддерживаются")
    book = load_workbook(path, read_only=True, keep_links=False)
    try:
        sheets = [{"name": s.title, "rows": s.max_row, "columns": s.max_column}
                  for s in book.worksheets]
    finally:
        book.close()
    return size, sheets


@app.post("/projects/{project_id}/files", status_code=201)
def upload_workbook(project_id: UUID, file: UploadFile, session: User):
    with store.database() as db:
        project_for(db, project_id, session["account_id"])
    filename = Path(file.filename or "").name
    if not filename.lower().endswith(".xlsx"):
        raise HTTPException(415, "Ожидается файл XLSX")
    file_id = uuid4()
    path = store.file_path(file_id)
    saved = False
    try:
        size, sheets = save_workbook(file, path)
        with store.database() as db:
            workbook = db.execute(
                "INSERT INTO workbooks(id,project_id,filename,size_bytes,sheets) VALUES (%s,%s,%s,%s,%s) "
                "RETURNING id,filename,size_bytes,sheets,created_at",
                (file_id, project_id, filename, size, Jsonb(sheets)),
            ).fetchone()
        saved = True
        return workbook
    except (BadZipFile, KeyError, ValueError, SyntaxError):
        raise HTTPException(422, "Не удалось прочитать книгу XLSX") from None
    finally:
        if not saved:
            path.unlink(missing_ok=True)


@app.post("/account/connections", status_code=201)
def add_connection(data: ConnectionInput, session: User):
    # allowed = {v.strip().lower() for v in os.getenv("FIN_ALLOWED_SOURCES", "").split(",") if v.strip()}
    # if f"{data.host.lower()}:{data.port}" not in allowed:
        # raise HTTPException(403, "Адрес источника не включён в FIN_ALLOWED_SOURCES")
    secret = store.cipher().encrypt(data.password.get_secret_value().encode())
    with store.database() as db:
        return db.execute(
            "INSERT INTO profiles(id,account_id,name,role,dialect,host,port,dbname,username,secret) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id,name,dialect,role",
            (uuid4(), session["account_id"], data.name, data.role, data.dialect, data.host,
             data.port, data.database, data.username, secret),
        ).fetchone()


@app.get("/account/connections")
def list_connections(session: User):
    with store.database() as db:
        return db.execute(
            "SELECT id,name,role,dialect,host,port,dbname AS database,username,created_at "
            "FROM profiles WHERE account_id=%s ORDER BY name", (session["account_id"],),
        ).fetchall()


@app.put("/account/connections/{profile_id}/password", status_code=204)
def change_connection_password(profile_id: UUID, data: PasswordChange, session: User):
    secret = store.cipher().encrypt(data.password.get_secret_value().encode())
    with store.database() as db:
        required(db.execute(
            "UPDATE profiles SET secret=%s WHERE id=%s AND account_id=%s RETURNING id",
            (secret, profile_id, session["account_id"]),
        ).fetchone())


@app.post("/account/connections/{profile_id}/check")
def check_connection(profile_id: UUID, session: User):
    with store.database() as db:
        row = required(db.execute("SELECT * FROM profiles WHERE id=%s AND account_id=%s",
                                  (profile_id, session["account_id"])).fetchone())
    profile = store.as_profile(row)
    try:
        with connection(profile) as client:
            if profile.dialect == "clickhouse":
                client.query("SELECT 1")
            else:
                client.execute("SELECT 1").fetchone()
    except Exception as error:
        raise HTTPException(502, f"Не удалось проверить подключение, {type(error).__name__}") from None
    return {"connected": True, "profile": profile.name}


@app.put("/account/cubes")
def save_cube_catalog(data: CubeInput, session: User):
    with store.database() as db:
        required(db.execute(
            "SELECT id FROM profiles WHERE id=%s AND account_id=%s AND role IN ('catalog','data')",
            (data.profile_id, session["account_id"]),
        ).fetchone())
        db.execute(
            "INSERT INTO cube_catalogs(account_id,profile_id,table_name,id_column,sql_column,profile_column) "
            "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT(account_id) DO UPDATE SET "
            "profile_id=excluded.profile_id, table_name=excluded.table_name, "
            "id_column=excluded.id_column, sql_column=excluded.sql_column, "
            "profile_column=excluded.profile_column",
            (session["account_id"], data.profile_id, data.table_name, data.id_column,
             data.sql_column, data.profile_column or ""),
        )
    return data


@app.get("/account/cubes")
def get_cube_catalog(session: User):
    with store.database() as db:
        return required(db.execute(
            "SELECT profile_id,table_name,id_column,sql_column,profile_column FROM cube_catalogs "
            "WHERE account_id=%s", (session["account_id"],),
        ).fetchone())


def validate_files(task, available):
    keys = {ref.file for ref in task.samples}
    if task.file:
        keys.add(task.file)
    if not keys.issubset(available):
        raise HTTPException(422, "Используйте ID файлов текущего проекта")


def execute_run(run_id):
    execute_block(run_id)
    flow_service.continue_after(run_id, execute_block)


def execute_block(run_id):
    row = store.claim_run(run_id)
    if not row:
        return
    try:
        request = Start.model_validate({k: v for k, v in row["request"].items() if k in Start.model_fields})
        task = request.task
        profiles, files, cubes, writer = store.load_resources(row["account_id"], row["settings"])
        if request.analysis_only:
            analysis = analyze_requirements(
                task.task, files.get(task.file), task.sheets, task.blocks, task.source_db,
                task.no_sample_confirmed or bool(task.samples),
            )
            store.finish_run(run_id, "completed", result=analysis.model_dump(mode="json"))
            return
        with PostgresSaver.from_conn_string(store.dsn()) as saver:
            if request.quality:
                workflow = QualityWorkflow(profiles, files, writer, saver, request.quality,
                                           partial(quality_log.record, run_id))
            else:
                workflow = FinancialWorkflow(profiles, files, cubes, writer, checkpointer=saver)
            config = {"configurable": {"thread_id": str(run_id)}, "recursion_limit": 300}
            if row["answer"] is None:
                payload = {"task": task.model_dump(mode="json"), "versions": [], "status": "started"}
            else:
                payload = Command(resume=row["answer"])
            state = workflow.graph.invoke(payload, config)
        pauses = state.get("__interrupt__", ())
        if pauses:
            if request.quality:
                pause = jsonable_encoder(pauses[0].value)
                quality_log.record(run_id, quality_log.STEPS.get(pause["step"], "report"), "Запрос подтверждения", pause)
            store.finish_run(run_id, "waiting", pending=jsonable_encoder(pauses[0].value))
        else:
            if request.quality and state.get("message"):
                quality_log.record(run_id, "report", "Остановка", {"message": state["message"]})
            phase = "cancelled" if state.get("status") == "cancelled" else "completed"
            store.finish_run(run_id, phase, result=jsonable_encoder(state))
    except Exception as error:
        if row["request"].get("quality"):
            quality_log.record(run_id, "report", "Ошибка выполнения", {"message": f"Ошибка выполнения, {type(error).__name__}"})
        store.finish_run(run_id, "failed", error=f"Ошибка выполнения, {type(error).__name__}")


@app.post("/projects/{project_id}/runs", status_code=202)
def start_run(project_id: UUID, data: Start, session: User, background: BackgroundTasks):
    if data.quality:
        if data.use_catalog or data.task.cube_ids or data.analysis_only:
            raise HTTPException(422, "Проверка качества запускается отдельно без каталога кубов")
        if data.task.mode not in ("audit", "develop_and_test") or data.task.revision_limit > 3:
            raise HTTPException(422, "Выберите аудит или разработку с проверкой, максимум три исправления")
        if not data.task.metrics:
            raise HTTPException(422, "Укажите метрики")
        if data.quality.branch == "export" and not data.task.samples:
            raise HTTPException(422, "Укажите контрольную выгрузку и диапазон")
    if not data.allow_yandex:
        raise HTTPException(422, "Подтвердите передачу материалов задачи в YandexGPT")
    if not all(os.getenv(k) for k in ("YANDEX_FOLDER_ID", "YANDEX_API_KEY")):
        raise HTTPException(503, "Не настроено подключение к YandexGPT")
    if data.analysis_only and not (data.task.file or data.task.blocks):
        raise HTTPException(422, "Приложите XLSX или текстовые блоки ТЗ")
    if not data.analysis_only and not data.profile_ids:
        raise HTTPException(422, "Выберите подключения к данным")
    if data.sandbox_profile_id and (data.task.mode == "audit" or data.analysis_only):
        raise HTTPException(422, "Запись в этом режиме запрещена")
    run_id = uuid4()
    with store.database() as db:
        project_for(db, project_id, session["account_id"])
        try:
            settings = store.settings_snapshot(db, session["account_id"], project_id,
                                               data.profile_ids, data.use_catalog, data.sandbox_profile_id)
        except ValueError as error:
            raise HTTPException(422, str(error)) from None
        validate_files(data.task, settings["files"])
        settings["thread"] = str(run_id)
        db.execute(
            "INSERT INTO runs(id,project_id,phase,request,settings) VALUES (%s,%s,'queued',%s,%s)",
            (run_id, project_id, Jsonb(data.model_dump(mode="json")), Jsonb(settings)),
        )
    background.add_task(execute_run, run_id)
    return {"id": run_id, "phase": "queued", "revision": 0, "thread": settings["thread"]}


@app.get("/runs/{run_id}")
def get_run(run_id: UUID, session: User):
    with store.database() as db:
        row = run_for(db, run_id, session["account_id"])
        row["materials"] = list(run_materials(row))
        return row


@app.post("/runs/{run_id}/resume", status_code=202)
def resume(run_id: UUID, data: Resume, session: User, background: BackgroundTasks):
    with store.database() as db:
        run = run_for(db, run_id, session["account_id"], lock=True)
        if run["phase"] != "waiting" or data.revision != run["revision"]:
            raise HTTPException(409, "Эта пауза уже обработана или задача не ожидает ответа")
        pending = run["pending"]
        answer = data.answer
        if not answer:
            raise HTTPException(422, "Передайте решение для текущего шага")
        if pending["step"] == "create_sandbox" and answer.get("approve") is True:
            if data.confirm_target != pending["plan"]["target"]:
                raise HTTPException(422, "Подтвердите точное имя тестовой таблицы")
        changes = answer.get("changes", {})
        if run.get("quality"):
            if isinstance(changes, dict) and set(changes).intersection({"revision_limit", "cube_ids", "cube_columns"}):
                raise HTTPException(422, "Настройки цикла и кубов нельзя менять на этом шаге")
            quality_log.append(db, run_id, quality_log.STEPS.get(pending["step"], "report"), "Решение пользователя", answer)
        if not isinstance(changes, dict) or "mode" in changes:
            raise HTTPException(422, "Нельзя менять режим текущего запуска")
        if pending["step"] == "requirements" and not answer.get("cancel"):
            try:
                task = Task.model_validate({**pending["proposed"], **changes})
            except ValueError:
                raise HTTPException(422, "Проверьте уточнения ТЗ") from None
            files = db.execute("SELECT id::text FROM workbooks WHERE project_id=%s",
                               (run["project_id"],)).fetchall()
            ids = [f["id"] for f in files]
            validate_files(task, ids)
            selected = {s.file for s in task.samples}
            if task.file:
                selected.add(task.file)
            db.execute("UPDATE runs SET settings=jsonb_set(settings,'{files}',%s) WHERE id=%s",
                       (Jsonb(sorted(selected)), run_id))
        db.execute(
            "UPDATE runs SET phase='queued',answer=%s,pending=NULL,revision=revision+1,"
            "updated_at=now() WHERE id=%s", (Jsonb(answer), run_id),
        )
    background.add_task(execute_run, run_id)
    return {"id": run_id, "phase": "queued", "revision": data.revision + 1}


@app.post("/runs/{run_id}/cancel")
def cancel(run_id: UUID, session: User, background: BackgroundTasks):
    with store.database() as db:
        run = run_for(db, run_id, session["account_id"], lock=True)
        if run["phase"] not in ("queued", "waiting"):
            raise HTTPException(409, "Отмена доступна в очереди или на паузе")
        db.execute(
            "UPDATE runs SET phase='cancelled',pending=NULL,answer=NULL,"
            "revision=revision+1,updated_at=now() WHERE id=%s", (run_id,),
        )
    background.add_task(flow_service.continue_after, run_id, execute_block)
    return {"id": run_id, "phase": "cancelled"}


flow_service.register(app, User, project_for, execute_block)

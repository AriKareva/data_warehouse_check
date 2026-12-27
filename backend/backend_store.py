import hashlib
import os
from contextlib import contextmanager
from pathlib import Path
from uuid import UUID

import psycopg
from cryptography.fernet import Fernet
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from fin_agents.source_analysis_tools import Profile
from fin_agents.test_generator_tools import CubeCatalog


SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id uuid PRIMARY KEY,
    login text NOT NULL UNIQUE,
    password_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash text PRIMARY KEY,
    account_id uuid NOT NULL REFERENCES accounts ON DELETE CASCADE,
    expires_at timestamptz NOT NULL
);
CREATE TABLE IF NOT EXISTS projects (
    id uuid PRIMARY KEY,
    account_id uuid NOT NULL REFERENCES accounts ON DELETE CASCADE,
    name text NOT NULL,
    description text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (account_id, name)
);
CREATE TABLE IF NOT EXISTS workbooks (
    id uuid PRIMARY KEY,
    project_id uuid NOT NULL REFERENCES projects ON DELETE CASCADE,
    filename text NOT NULL,
    size_bytes bigint NOT NULL,
    sheets jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS profiles (
    id uuid PRIMARY KEY,
    account_id uuid NOT NULL REFERENCES accounts ON DELETE CASCADE,
    name text NOT NULL,
    role text NOT NULL CHECK (role IN ('data','catalog','sandbox')),
    dialect text NOT NULL CHECK (dialect IN ('clickhouse','greenplum')),
    host text NOT NULL,
    port integer NOT NULL CHECK (port BETWEEN 1 AND 65535),
    dbname text NOT NULL,
    username text NOT NULL,
    secret bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (account_id, name)
);
CREATE TABLE IF NOT EXISTS cube_catalogs (
    account_id uuid PRIMARY KEY REFERENCES accounts ON DELETE CASCADE,
    profile_id uuid NOT NULL REFERENCES profiles,
    table_name text NOT NULL,
    id_column text NOT NULL,
    sql_column text NOT NULL,
    profile_column text NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS runs (
    id uuid PRIMARY KEY,
    project_id uuid NOT NULL REFERENCES projects,
    phase text NOT NULL CHECK (phase IN
        ('queued','running','waiting','completed','failed','cancelled')),
    request jsonb NOT NULL,
    settings jsonb NOT NULL,
    pending jsonb,
    answer jsonb,
    result jsonb,
    error text,
    revision integer NOT NULL DEFAULT 0,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS runs_by_project ON runs(project_id, created_at DESC);
CREATE TABLE IF NOT EXISTS flow_pages (
    id uuid PRIMARY KEY,
    project_id uuid NOT NULL REFERENCES projects ON DELETE CASCADE,
    body jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS flow_batches (
    id uuid PRIMARY KEY,
    page_id uuid NOT NULL REFERENCES flow_pages,
    flow_id uuid NOT NULL,
    snapshot jsonb NOT NULL,
    outputs jsonb NOT NULL DEFAULT '{}',
    current_node uuid,
    current_run uuid REFERENCES runs,
    finished boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS active_flow ON flow_batches(page_id,flow_id) WHERE NOT finished;
CREATE INDEX IF NOT EXISTS flow_history ON flow_batches(page_id,flow_id,created_at DESC);
CREATE INDEX IF NOT EXISTS files_by_project ON workbooks(project_id);
CREATE INDEX IF NOT EXISTS sessions_by_expiry ON sessions(expires_at);
"""


def digest(token: str):
    return hashlib.sha256(token.encode()).hexdigest()


def cipher():
    return Fernet(os.environ["FIN_SECRET_KEY"].encode("ascii"))


def dsn():
    return make_conninfo(os.environ["DATABASE_URL"], options="-c search_path=fin_app",
                         connect_timeout=10)


@contextmanager
def database():
    with psycopg.connect(dsn(), row_factory=dict_row) as conn:
        yield conn


def file_path(file_id: UUID):
    root = Path(os.environ.get("FIN_DATA_DIR", "~/.fin_agents/uploads")).expanduser()
    return root.resolve() / f"{UUID(str(file_id))}.xlsx"


def initialize():
    cipher()
    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=10) as conn:
        conn.execute("CREATE SCHEMA IF NOT EXISTS fin_app")
    with database() as conn:
        conn.execute(SCHEMA)
    with PostgresSaver.from_conn_string(dsn()) as saver:
        saver.setup()


def as_profile(row):
    def get_password():
        return cipher().decrypt(bytes(row["secret"])).decode()

    return Profile(
        name=row["name"], dialect=row["dialect"], host=row["host"], port=row["port"],
        database=row["dbname"], user=row["username"], password=get_password,
        ca_file=os.getenv("FIN_SOURCE_CA") or None,
    )


def settings_snapshot(conn, account, project, profile_ids, use_catalog, writer_id):
    rows = conn.execute(
        "SELECT id FROM profiles WHERE account_id=%s AND role='data' AND id=ANY(%s::uuid[])",
        (account, list(profile_ids)),
    ).fetchall()
    if {r["id"] for r in rows} != set(profile_ids):
        raise ValueError("Проверьте выбранные подключения к данным")
    catalog = None
    if use_catalog:
        catalog = conn.execute(
            "SELECT profile_id::text, table_name, id_column, sql_column, profile_column "
            "FROM cube_catalogs WHERE account_id=%s", (account,),
        ).fetchone()
        if not catalog:
            raise ValueError("Не настроено подключение к таблице кубов")
    if writer_id:
        writer = conn.execute(
            "SELECT id FROM profiles WHERE account_id=%s AND id=%s AND role='sandbox'",
            (account, writer_id),
        ).fetchone()
        if not writer:
            raise ValueError("Не найден профиль записи в тестовую схему")
    files = conn.execute("SELECT id::text FROM workbooks WHERE project_id=%s", (project,)).fetchall()
    return {"profiles": [str(i) for i in profile_ids], "catalog": catalog,
            "writer": str(writer_id) if writer_id else None, "files": [f["id"] for f in files]}


def load_resources(account, settings):
    required = set(settings["profiles"])
    catalog = settings["catalog"]
    if catalog:
        required.add(catalog["profile_id"])
    if settings["writer"]:
        required.add(settings["writer"])
    with database() as conn:
        rows = conn.execute(
            "SELECT * FROM profiles WHERE account_id=%s AND id=ANY(%s::uuid[])",
            (account, [UUID(i) for i in required]),
        ).fetchall()
    registry = {str(row["id"]): as_profile(row) for row in rows}
    profiles = [registry[i] for i in settings["profiles"]]
    files = {i: file_path(UUID(i)) for i in settings["files"]}
    cubes = None
    if catalog:
        cubes = CubeCatalog(registry[catalog["profile_id"]], catalog["table_name"],
                            catalog["id_column"], catalog["sql_column"], catalog["profile_column"])
    writer = None
    if settings["writer"]:
        writer = sandbox_writer(registry[settings["writer"]])
    return profiles, files, cubes, writer


def sandbox_writer(target):
    @contextmanager
    def connect(profile):
        if (target.dialect, target.host, target.port, target.database) != (
            profile.dialect, profile.host, profile.port, profile.database
        ):
            raise ValueError("Профиль записи не соответствует серверу витрины")
        if target.dialect == "clickhouse":
            from fin_agents.source_analysis_tools import connection

            with connection(target) as client:
                yield client
        else:
            options = {"sslrootcert": target.ca_file} if target.ca_file else {}
            with psycopg.connect(
                host=target.host, port=target.port, user=target.user, password=target.password(),
                dbname=target.database, sslmode="verify-full", connect_timeout=target.timeout,
                autocommit=True, **options,
            ) as client:
                yield client

    return connect


def claim_run(run_id):
    with database() as conn:
        return conn.execute(
            "UPDATE runs AS r SET phase='running', updated_at=now() FROM projects AS p "
            "WHERE r.id=%s AND r.phase='queued' AND p.id=r.project_id "
            "RETURNING r.*, p.account_id", (run_id,),
        ).fetchone()


def finish_run(run_id, phase, pending=None, result=None, error=None):
    with database() as conn:
        conn.execute(
            "UPDATE runs SET phase=%s, pending=%s, result=%s, error=%s, answer=NULL, "
            "updated_at=now() WHERE id=%s AND phase='running'",
            (phase, Jsonb(pending) if pending is not None else None,
             Jsonb(result) if result is not None else None, error, run_id),
        )

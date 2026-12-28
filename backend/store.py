import hashlib
import json
import os
from contextlib import contextmanager
from datetime import datetime

import psycopg
from cryptography.fernet import Fernet
from psycopg.conninfo import make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from fin_agents.sources import Profile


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
CREATE TABLE IF NOT EXISTS profiles (
    id uuid PRIMARY KEY,
    account_id uuid NOT NULL REFERENCES accounts ON DELETE CASCADE,
    name text NOT NULL,
    role text NOT NULL CHECK (role IN ('data','catalog','sandbox')),
    dialect text NOT NULL CHECK (dialect IN ('clickhouse','greenplum')),
    host text NOT NULL,
    port integer NOT NULL,
    dbname text NOT NULL,
    username text NOT NULL,
    secret bytea NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (account_id, name)
);
CREATE TABLE IF NOT EXISTS test_runs (
    id uuid PRIMARY KEY,
    account_id uuid NOT NULL REFERENCES accounts ON DELETE CASCADE,
    kind text NOT NULL,
    title text NOT NULL,
    status text NOT NULL DEFAULT 'queued',
    request jsonb NOT NULL,
    state jsonb NOT NULL DEFAULT '{"step": 0}',
    question jsonb,
    journal jsonb NOT NULL DEFAULT '[]',
    error text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS test_runs_by_account ON test_runs(account_id, created_at DESC);
CREATE TABLE IF NOT EXISTS documents (
    id uuid PRIMARY KEY,
    account_id uuid NOT NULL REFERENCES accounts ON DELETE CASCADE,
    name text NOT NULL,
    kind text NOT NULL CHECK (kind IN ('sql','spec')),
    source text NOT NULL,
    content text NOT NULL,
    digest text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (account_id, kind, digest)
);
CREATE TABLE IF NOT EXISTS chunks (
    document_id uuid NOT NULL REFERENCES documents ON DELETE CASCADE,
    position integer NOT NULL,
    content text NOT NULL,
    vector double precision[],
    PRIMARY KEY (document_id, position)
);
"""


def digest(text):
    return hashlib.sha256(text.encode()).hexdigest()


def cipher():
    return Fernet(os.environ["FIN_SECRET_KEY"].encode("ascii"))


@contextmanager
def database():
    dsn = make_conninfo(os.environ["DATABASE_URL"], options="-c search_path=fin_app", connect_timeout=10)
    with psycopg.connect(dsn, row_factory=dict_row) as connection:
        yield connection


def initialize():
    cipher()
    with psycopg.connect(os.environ["DATABASE_URL"], connect_timeout=10) as connection:
        connection.execute("CREATE SCHEMA IF NOT EXISTS fin_app")
    with database() as connection:
        connection.execute(SCHEMA)
        rows = connection.execute(
            "UPDATE test_runs SET status='queued' WHERE status IN ('running','queued') RETURNING id").fetchall()
    return [row["id"] for row in rows]


def as_profile(row):
    def password():
        return cipher().decrypt(bytes(row["secret"])).decode()

    return Profile(
        id=str(row["id"]), name=row["name"], dialect=row["dialect"], host=row["host"], port=row["port"],
        database=row["dbname"], user=row["username"], password=password,
        ca_file=os.getenv("FIN_SOURCE_CA") or None, timeout=int(os.getenv("FIN_QUERY_TIMEOUT", "60")),
    )


def load_profiles(account):
    with database() as connection:
        rows = connection.execute("SELECT * FROM profiles WHERE account_id=%s AND role='data' ORDER BY name",
                                  (account,)).fetchall()
    return {str(row["id"]): as_profile(row) for row in rows}


def to_json(value):
    return Jsonb(json.loads(json.dumps(value, ensure_ascii=False, default=str).replace("\\u0000", "")))


def claim_run(run_id):
    with database() as connection:
        return connection.execute(
            "UPDATE test_runs SET status='running', question=NULL, error='', updated_at=clock_timestamp() "
            "WHERE id=%s AND status='queued' RETURNING *", (run_id,)).fetchone()


def save_run(run_id, status, state=None, question=None, error=""):
    with database() as connection:
        row = connection.execute(
            "UPDATE test_runs SET status=%s, state=COALESCE(%s,state), question=%s, error=%s, "
            "updated_at=clock_timestamp() WHERE id=%s AND status='running' RETURNING id",
            (status, to_json(state) if state is not None else None,
             to_json(question) if question else None, error, run_id)).fetchone()
    return row is not None


def add_event(run_id, step, text, data=None):
    event = {"time": datetime.now().strftime("%H:%M:%S"), "step": step, "text": text, "data": data or {}}
    with database() as connection:
        connection.execute(
            "UPDATE test_runs SET journal=journal || %s, updated_at=clock_timestamp() WHERE id=%s",
            (to_json([event]), run_id))

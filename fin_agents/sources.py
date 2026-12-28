import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Callable

import clickhouse_connect
import psycopg
from clickhouse_connect import common

from .build_code import spellings
from .sql import adapt, dialect, guess_dialect, is_query, query, sources, split_name


common.set_setting("invalid_setting_action", "drop")


@dataclass(frozen=True)
class Profile:
    id: str
    name: str
    dialect: str
    host: str
    port: int
    database: str
    user: str
    password: Callable = field(repr=False)
    ca_file: str | None = None
    timeout: int = 60


@contextmanager
def connection(profile):
    if profile.dialect == "clickhouse":
        local = profile.host in ("localhost", "127.0.0.1") and profile.port == 8123
        client = clickhouse_connect.get_client(
            host=profile.host, port=profile.port, username=profile.user, password=profile.password(),
            database=profile.database, secure=not local, verify=True, ca_cert=profile.ca_file,
            connect_timeout=10, send_receive_timeout=profile.timeout + 10,
            settings={"max_execution_time": profile.timeout},
        )
    else:
        options = {}
        if profile.ca_file:
            options["sslrootcert"] = profile.ca_file
        client = psycopg.connect(
            host=profile.host, port=profile.port, user=profile.user, password=profile.password(),
            dbname=profile.database, connect_timeout=10, sslmode="verify-full", autocommit=True,
            options=f"-c default_transaction_read_only=on -c statement_timeout={profile.timeout * 1000}",
            **options,
        )
    try:
        yield client
    finally:
        client.close()


def select(profile, sql):
    with connection(profile) as client:
        if profile.dialect == "clickhouse":
            result = client.query(sql)
            return [dict(zip(result.column_names, row)) for row in result.result_rows]
        cursor = client.execute(sql)
        names = [column.name for column in cursor.description]
        return [dict(zip(names, row)) for row in cursor.fetchall()]


def read(profile, sql, limit):
    body = query(sql, profile.dialect).sql(dialect=dialect(profile.dialect))
    return select(profile, f"SELECT * FROM ({body}) AS result LIMIT {limit}")


def count(profile, sql):
    rows = select(profile, f"SELECT count(*) AS total FROM ({sql}) AS result")
    return int(rows[0]["total"])


def explain(profile, sql):
    try:
        with connection(profile) as client:
            if profile.dialect == "clickhouse":
                client.command(f"EXPLAIN {sql}")
            else:
                client.execute(f"EXPLAIN {sql}")
    except Exception as error:
        raise ValueError(f"База не приняла запрос, {str(error)[:600]}") from error


def describe(profile, sql):
    with connection(profile) as client:
        if profile.dialect == "clickhouse":
            rows = client.query(f"DESCRIBE TABLE ({sql})").result_rows
            return {row[0]: row[1] for row in rows}
        cursor = client.execute(f"SELECT * FROM ({sql}) AS result LIMIT 0")
        columns = {}
        for column in cursor.description:
            info = client.adapters.types.get(column.type_code)
            columns[column.name] = info.name if info else "unknown"
        return columns


def plain(value):
    if value is None:
        return ""
    if isinstance(value, datetime) and (value.hour, value.minute, value.second) == (0, 0, 0):
        return value.date().isoformat()
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    return str(value)


def plain_rows(rows):
    return [{name: plain(value) for name, value in row.items()} for row in rows]


def catalog(profile, names):
    if profile.dialect == "clickhouse":
        sql = """
            SELECT c.database, c.table, c.name, c.type
            FROM system.columns AS c
            WHERE c.table IN {names:Array(String)}
            ORDER BY c.database, c.table, c.position
        """
        with connection(profile) as client:
            return client.query(sql, parameters={"names": names}).result_rows
    sql = """
        SELECT n.nspname, t.relname, a.attname, pg_catalog.format_type(a.atttypid, a.atttypmod)
        FROM pg_catalog.pg_class AS t
        JOIN pg_catalog.pg_namespace AS n ON n.oid = t.relnamespace
        JOIN pg_catalog.pg_attribute AS a ON a.attrelid = t.oid AND a.attnum > 0 AND NOT a.attisdropped
        WHERE t.relkind IN ('r', 'v', 'm', 'f', 'p') AND t.relname::text = ANY(%s::text[])
          AND n.nspname NOT LIKE 'pg_temp_%%'
        ORDER BY n.nspname, t.relname, a.attnum
    """
    with connection(profile) as client:
        return client.execute(sql, (names,)).fetchall()


def local_names(name):
    if "." not in name:
        return [name]
    schema, table = split_name(name)
    return [f"{schema}__{table}", table]


def fins_first(table):
    return (not table.startswith("fins."), table)


def match_table(name, tables):
    local = local_names(name)
    copies = [table for table in tables if table.split(".", 1)[1] == local[0]]
    if copies:
        copies.sort(key=fins_first)
        return copies[0]
    if name in tables:
        return name
    return ""


def locate(profiles, names, overrides):
    wanted = {name: overrides.get(name, name) for name in names}
    lookup = sorted({local for name in wanted.values() for local in local_names(name)})
    found = {}
    errors = []
    for profile in profiles:
        try:
            rows = catalog(profile, lookup)
        except Exception as error:
            errors.append(f"{profile.name}, {type(error).__name__}")
            continue
        tables = {}
        for schema, table, column, column_type in rows:
            tables.setdefault(f"{schema}.{table}", {})[column] = column_type
        found[profile.id] = {}
        for original, name in wanted.items():
            table = name if name in tables and original in overrides else match_table(name, tables)
            if table:
                found[profile.id][original] = {"table": table, "columns": tables[table]}
    return found, errors


def read_mapping(text, missing):
    mapping = {}
    for line in re.split(r"[\n;]+", text):
        if "=" in line:
            source, target = [part.strip() for part in line.split("=", 1)]
            split_name(target)
            mapping[source] = target
        elif line.strip() and len(missing) == 1:
            split_name(line.strip())
            mapping[missing[0]] = line.strip()
    return mapping


def rank(tables, profile):
    in_fins = any(item["table"].startswith("fins.") for item in tables.values())
    return (profile.dialect != "clickhouse", not in_fins)


def resolve_tables(ctx, names, can_skip=False):
    overrides = ctx.state.setdefault("overrides", {})
    answer = ctx.answer("tables")
    if answer:
        if answer["skip"]:
            return None, {}
        try:
            overrides.update(read_mapping(answer["text"], answer["question"]["missing"]))
        except ValueError as error:
            ctx.log("Не удалось прочитать имена таблиц", {"error": str(error)})
    found, errors = locate(list(ctx.profiles.values()), names, overrides)
    suitable = []
    for profile_id, tables in found.items():
        if set(tables) == set(names):
            suitable.append((rank(tables, ctx.profiles[profile_id]), profile_id))
    if suitable:
        profile_id = min(suitable)[1]
        ctx.log("Таблицы найдены", {"connection": ctx.profiles[profile_id].name,
                                    "tables": {name: item["table"] for name, item in found[profile_id].items()}})
        return profile_id, found[profile_id]
    missing = [name for name in names if not any(name in tables for tables in found.values())]
    if missing:
        text = ("Не нашла таблицы: " + ", ".join(missing) + ". Напишите, где они лежат, "
                "в виде исходное_имя = схема.таблица, каждую с новой строки. "
                "Если добавили подключение или доступ, отправьте ответ пустым, и я поищу снова.")
    else:
        text = ("Таблицы лежат на разных серверах, для этой проверки нужен один сервер: " + ", ".join(names)
                + ". Укажите имена копий в виде исходное_имя = схема.таблица.")
    if errors:
        text += " Не удалось проверить подключения: " + "; ".join(errors) + "."
    ctx.ask("tables", text, "text", can_skip=can_skip, missing=missing)


def resolve_mart(ctx):
    value = ctx.request["mart"].strip().rstrip(";")
    if not is_query(value):
        profile_id, tables = resolve_tables(ctx, [value])
        return {"name": value, "profile": profile_id, "table": tables[value]["table"],
                "sql": "", "columns": tables[value]["columns"], "tables": []}
    source_db = guess_dialect(value)
    names = sources(value, source_db)
    if not names:
        raise ValueError("В запросе витрины нет таблиц")
    profile_id, tables = resolve_tables(ctx, names)
    profile = ctx.profiles[profile_id]
    mapping = {name: item["table"] for name, item in tables.items()}
    sql = adapt(value, source_db, profile.dialect, mapping)
    explain(profile, sql)
    return {"name": "mart", "profile": profile_id, "table": "", "sql": sql,
            "columns": describe(profile, sql), "tables": names}


def names_of(mart):
    if mart["table"]:
        return sorted(set(spellings(mart["name"]) + spellings(mart["table"])))
    return []

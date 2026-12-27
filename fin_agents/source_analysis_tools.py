import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Callable

from . import source_analysis_agent as agent
from .core import Dialect, LLM
from .sql import split_name


@dataclass(frozen=True)
class Profile:
    name: str
    dialect: Dialect
    host: str
    user: str
    database: str
    password: Callable[[], str] = field(repr=False)
    port: int | None = None
    ca_file: str | None = None
    timeout: int = 10

    def __post_init__(self):
        if self.dialect not in ("clickhouse", "greenplum"):
            raise ValueError("Неизвестный тип подключения")
        if not all((self.name, self.host, self.user, self.database)):
            raise ValueError("Заполните параметры подключения")
        if not 1 <= self.timeout <= 120:
            raise ValueError("Проверьте ограничение времени запроса")


@dataclass
class Inventory:
    servers: list[agent.Server] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)


def parse_table_list(text: str) -> list[str]:
    names = []
    for item in re.split(r"[\s,;]+", text.strip()):
        if item:
            split_name(item)
            if item not in names:
                names.append(item)
    if not names:
        raise ValueError("Пришлите список ФВ со схемами")
    return names


def local_table_name(original: str) -> str:
    schema, table = split_name(original)
    return f"{schema}__{table}"


@contextmanager
def connection(profile: Profile):
    if profile.dialect == "clickhouse":
        import clickhouse_connect

        client = clickhouse_connect.get_client(
            host=profile.host,
            port=profile.port or 8443,
            username=profile.user,
            password=profile.password(),
            database=profile.database,
            secure=True,
            verify=True,
            ca_cert=profile.ca_file,
            connect_timeout=profile.timeout,
            send_receive_timeout=profile.timeout,
        )
    else:
        import psycopg

        options = {}
        if profile.ca_file:
            options["sslrootcert"] = profile.ca_file
        client = psycopg.connect(
            host=profile.host,
            port=profile.port or 5432,
            user=profile.user,
            password=profile.password(),
            dbname=profile.database,
            connect_timeout=profile.timeout,
            sslmode="verify-full",
            autocommit=True,
            options=f"-c default_transaction_read_only=on -c statement_timeout={profile.timeout * 1000}",
            **options,
        )
    try:
        yield client
    finally:
        client.close()


def _catalog(client, profile, names):
    if profile.dialect == "clickhouse":
        sql = """
            SELECT t.database, t.name, c.name, c.type
            FROM system.tables AS t
            LEFT JOIN system.columns AS c
              ON t.database = c.database AND t.name = c.table
            WHERE t.name IN {names:Array(String)}
              AND t.is_temporary = 0
            ORDER BY t.database, t.name, c.position
        """
        return client.query(
            sql,
            parameters={"names": names},
            settings={"max_execution_time": profile.timeout},
        ).result_rows
    sql = """
        SELECT n.nspname, t.relname, a.attname,
               pg_catalog.format_type(a.atttypid, a.atttypmod)
        FROM pg_catalog.pg_class AS t
        JOIN pg_catalog.pg_namespace AS n ON n.oid = t.relnamespace
        LEFT JOIN pg_catalog.pg_attribute AS a
          ON a.attrelid = t.oid AND a.attnum > 0 AND NOT a.attisdropped
        WHERE t.relkind IN ('r', 'v', 'm', 'f', 'p')
          AND t.relname::text = ANY(%s::text[])
          AND n.nspname NOT LIKE 'pg_temp_%%'
        ORDER BY n.nspname, t.relname, a.attnum
    """
    with client.cursor() as cursor:
        cursor.execute(sql, (names,))
        return cursor.fetchall()


def _denied(error):
    if getattr(error, "sqlstate", None) == "42501":
        return True
    if getattr(error, "code", None) in (497, 516):
        return True
    return bool(re.search(r"ACCESS_DENIED|NOT_ENOUGH_PRIVILEGES|Code:\s*497\b", str(error)))


def _quote(name, db):
    mark = "`" if db == "clickhouse" else '"'
    return mark + name.replace(mark, mark + mark) + mark


def _probe(client, profile, table, fields):
    db = profile.dialect
    schema, name = split_name(table.name)
    target = _quote(schema, db) + "." + _quote(name, db)
    columns = [name for name in fields if name in table.columns]
    if not columns:
        columns = list(table.columns)
    if not columns:
        return "unknown"
    projection = ", ".join(_quote(column, db) for column in columns)
    sql = f"SELECT {projection} FROM {target} LIMIT 1"
    try:
        if db == "clickhouse":
            client.query(sql, settings={"max_execution_time": profile.timeout,
                                        "max_result_rows": 1, "max_threads": 1})
        else:
            with client.cursor() as cursor:
                cursor.execute(sql)
                cursor.fetchone()
    except Exception as error:
        if _denied(error):
            return "denied"
        return "unknown"
    return "readable"


def _inspect(client, profile, required, local_names):
    expected = {}
    for source, fields in required.items():
        name = split_name(source)[1] if source in local_names else local_table_name(source)
        expected.setdefault(name, []).append((source, fields))
    tables = {}
    for schema, name, column, col_type in _catalog(client, profile, sorted(expected)):
        local = f"{schema}.{name}"
        if name not in expected:
            continue
        matches = [s for s, _ in expected[name] if s not in local_names or local == s]
        if not matches:
            continue
        split_name(local)
        if local not in tables:
            tables[local] = agent.Table(name=local, columns={}, access="unknown")
        if column:
            tables[local].columns[column] = col_type or ""
    for table in tables.values():
        name = split_name(table.name)[1]
        fields = set()
        for source, needed in expected[name]:
            if source not in local_names or table.name == source:
                fields.update(needed)
        table.access = _probe(client, profile, table, sorted(fields))
    return list(tables.values())


def get_inventory(
    profiles: list[Profile],
    required: dict[str, list[str]],
    local_names: list[str] | None = None,
) -> Inventory:
    if not profiles or len({p.name for p in profiles}) != len(profiles):
        raise ValueError("Укажите подключения с уникальными именами")
    for source in required:
        split_name(source)
    inventory = Inventory()
    for profile in profiles:
        server = agent.Server(profile=profile.name, dialect=profile.dialect, tables=[])
        inventory.servers.append(server)
        if not required:
            continue
        try:
            with connection(profile) as client:
                server.tables = _inspect(client, profile, required, set(local_names or []))
        except ImportError:
            server.available = False
            inventory.errors[profile.name] = "Не установлен драйвер подключения"
        except Exception as error:
            server.available = False
            if _denied(error):
                inventory.errors[profile.name] = "Нет доступа к каталогу"
            else:
                inventory.errors[profile.name] = "Не удалось проверить подключение и метаданные"
    return inventory


def analyze_sources(
    profiles: list[Profile],
    required: dict[str, list[str]],
    selected_profile: str = "",
    local_mapping: dict[str, str] | None = None,
    metrics: list[str] | None = None,
    llm: LLM | None = None,
) -> agent.Result:
    local_mapping = local_mapping or {}
    if not set(local_mapping).issubset(required):
        raise ValueError("Неизвестная исходная ФВ в сопоставлении")
    original = {local_mapping.get(key, key): key for key in required}
    if len(original) != len(required):
        raise ValueError("Несколько ФВ сопоставлены одной таблице, уточните источники")
    inputs = {name: required[key] for name, key in original.items()}
    local_names = list(local_mapping.values())
    inventory = get_inventory(profiles, inputs, local_names)
    request = agent.Request(
        required=inputs,
        servers=inventory.servers,
        local_names=local_names,
        selected_profile=selected_profile,
        metrics=metrics or [],
    )
    result = agent.run(request, llm)
    for row in result.matrix:
        row.source = original[row.source]
    result.mapping = {original[k]: v for k, v in result.mapping.items()}
    for profile, error in inventory.errors.items():
        if not selected_profile or selected_profile == profile:
            result.questions.append(f"{profile}, {error}")
    return result

import re

from sqlglot import exp, parse
from sqlglot.errors import ErrorLevel, SqlglotError
from sqlglot.optimizer.scope import traverse_scope


CLICKHOUSE = re.compile(
    r"\b(toStartOf\w+|toDate\w*|toYYYYMM|\w+If\s*\(|ENGINE\s*=|arrayJoin|GLOBAL\s+\w+\s+JOIN|"
    r"LowCardinality|toDecimal\w+|toString)", re.I)
GREENPLUM = re.compile(r"\b(DISTRIBUTED|plpgsql|string_agg|to_char|generate_series|appendonly)\b", re.I)


def dialect(db):
    return "postgres" if db == "greenplum" else "clickhouse"


def guess_dialect(sql, default="clickhouse"):
    if GREENPLUM.search(sql):
        return "greenplum"
    if CLICKHOUSE.search(sql):
        return "clickhouse"
    return default


def is_query(text):
    return bool(re.match(r"\s*(--[^\n]*\n\s*|/\*.*?\*/\s*)*\(?\s*(with|select)\b", text, re.I | re.S))


def query(sql, db):
    try:
        statements = [item for item in parse(sql, read=dialect(db)) if item is not None]
    except SqlglotError as error:
        raise ValueError(f"Не удалось разобрать SQL, {str(error)[:300]}") from error
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise ValueError("Нужен один запрос SELECT")
    tree = statements[0]
    if tree.find(exp.DDL, exp.DML, exp.Into, exp.Command, exp.Lock):
        raise ValueError("Разрешено только чтение данных")
    return tree


def physical(tree):
    seen = set()
    for scope in traverse_scope(tree):
        for table in scope.tables:
            source = scope.sources.get(table.alias_or_name)
            if not table.db and not isinstance(source, exp.Table):
                continue
            if not isinstance(table.this, exp.Identifier) or table.catalog:
                raise ValueError("Табличные функции и внешние каталоги не поддерживаются")
            if id(table) not in seen:
                seen.add(id(table))
                yield table


def full_name(table):
    return ".".join(part.name for part in table.parts)


def sources(sql, db):
    return sorted({full_name(table) for table in physical(query(sql, db))})


def split_name(name):
    parts = name.split(".")
    if len(parts) != 2 or not all(re.fullmatch(r"\w[\w$]*", part) for part in parts):
        raise ValueError(f"Укажите таблицу в формате схема.таблица, получено {name}")
    return parts


def quote(name, db):
    mark = "`" if db == "clickhouse" else '"'
    return mark + name.replace(mark, mark + mark) + mark


def table_sql(name, db):
    schema, table = split_name(name)
    return f"{quote(schema, db)}.{quote(table, db)}"


def adapt(sql, source_db, target_db, mapping):
    tree = query(sql, source_db)
    for table in list(physical(tree)):
        name = full_name(table)
        if name not in mapping:
            raise ValueError(f"Нет сопоставления для {name}")
        schema, local = split_name(mapping[name])
        if not table.alias:
            table.set("alias", exp.TableAlias(this=table.this.copy()))
        table.set("db", exp.to_identifier(schema))
        table.set("this", exp.to_identifier(local))
    if any(column.db for column in tree.find_all(exp.Column)):
        raise ValueError("Замените ссылки вида схема.таблица.поле на псевдоним.поле")
    try:
        return tree.sql(dialect=dialect(target_db), pretty=True, unsupported_level=ErrorLevel.RAISE)
    except SqlglotError as error:
        raise ValueError(f"Запрос нельзя перенести на другой сервер, {str(error)[:300]}") from error


def bind_mart(sql, db, mart):
    tree = query(sql, db)
    tables = list(physical(tree))
    if not tables:
        raise ValueError("Запрос должен читать данные из витрины")
    allowed = {"mart", mart["name"], mart["table"]}
    for table in tables:
        if full_name(table) not in allowed:
            raise ValueError(f"Разрешена только итоговая витрина, лишняя таблица {full_name(table)}")
        alias = table.alias or table.name
        if mart["table"]:
            schema, name = split_name(mart["table"])
            table.set("alias", exp.TableAlias(this=exp.to_identifier(alias)))
            table.set("db", exp.to_identifier(schema))
            table.set("this", exp.to_identifier(name))
        else:
            table.replace(query(mart["sql"], db).subquery(alias))
    return tree.sql(dialect=dialect(db), pretty=True)


def grouped(source, db, allowed, keys, metrics, condition):
    fields = []
    groups = []
    for index, expression in enumerate(keys):
        fields.append(f"{expression} AS fin_key_{index}")
        groups.append(f"fin_key_{index}")
    for index, expression in enumerate(metrics):
        fields.append(f"{expression} AS fin_metric_{index}")
    sql = f"SELECT {', '.join(fields)} FROM {source}"
    if condition:
        sql += f" WHERE {condition}"
    sql += f" GROUP BY {', '.join(groups)}"
    tree = query(sql, db)
    extra = {full_name(table) for table in physical(tree)} - set(allowed)
    if extra:
        raise ValueError(f"В выражениях есть лишние таблицы {', '.join(sorted(extra))}")
    return tree.sql(dialect=dialect(db), pretty=True)

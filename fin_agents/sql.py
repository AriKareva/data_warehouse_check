import re

from sqlglot import exp, parse
from sqlglot.errors import ErrorLevel, SqlglotError
from sqlglot.optimizer.scope import traverse_scope


def dialect(name):
    return "postgres" if name == "greenplum" else "clickhouse"


def split_name(name):
    parts = name.split(".")
    if len(parts) != 2 or not all(re.fullmatch(r"[A-Za-z_][\w$]*", p) for p in parts):
        raise ValueError("Укажите имя в формате схема и таблица через точку")
    return parts


def query(sql, db):
    try:
        statements = [s for s in parse(sql, read=dialect(db)) if s is not None]
    except SqlglotError as error:
        raise ValueError("Не удалось разобрать SQL") from error
    if len(statements) != 1 or not isinstance(statements[0], exp.Query):
        raise ValueError("Ожидается один запрос SELECT")
    tree = statements[0]
    if tree.find(exp.DDL, exp.DML, exp.Into, exp.Command, exp.Lock):
        raise ValueError("Обнаружена недопустимая операция")
    return tree


def physical(tree):
    seen = set()
    for scope in traverse_scope(tree):
        for table in scope.tables:
            if not table.db and not isinstance(
                scope.sources.get(table.alias_or_name), exp.Table
            ):
                continue
            if not isinstance(table.this, exp.Identifier) or table.catalog:
                raise ValueError("Нужна проверка нестандартного источника")
            if id(table) not in seen:
                seen.add(id(table))
                yield table


def full_name(table):
    return ".".join(part.name for part in table.parts)


def sources(sql, db):
    return sorted({full_name(t) for t in physical(query(sql, db))})


def validate(sql, db, allowed):
    used = set(sources(sql, db))
    if not used or not used.issubset(allowed):
        raise ValueError("Проверьте состав таблиц запроса")
    return used


def adapt(sql, source_db, target_db, mapping):
    tree = query(sql, source_db)
    for table in physical(tree):
        name = full_name(table)
        if name not in mapping:
            raise ValueError(f"Нет сопоставления для {name}")
        schema, local = split_name(mapping[name])
        if name == mapping[name]:
            continue
        if not table.alias:
            table.set("alias", exp.TableAlias(this=table.this.copy()))
        table.set("db", exp.to_identifier(schema))
        table.set("this", exp.to_identifier(local))
    for col in tree.find_all(exp.Column):
        if col.db:
            raise ValueError("Требуется проверка трёхчастной ссылки на поле")
    return tree.sql(
        dialect=dialect(target_db), pretty=True, unsupported_level=ErrorLevel.RAISE
    )

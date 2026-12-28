import re

from sqlglot import exp, parse_one
from sqlglot.dialects.dialect import Dialect
from sqlglot.errors import SqlglotError
from sqlglot.tokens import TokenType

from .sql import dialect, full_name, guess_dialect


DISTRIBUTED = re.compile(r"\bDISTRIBUTED\s+(BY\s*\([^)]*\)|RANDOMLY|REPLICATED)", re.I)
BODY = re.compile(r"\$(\w*)\$(.*?)\$\1\$", re.S)
START = re.compile(r"\b(insert\s+into|create\s+(\w+\s+)*?(table|view)|with\s+\w+\s+as|select)\b", re.I)


def plain_name(name):
    return name.casefold().replace(".", "__").replace('"', "").replace("`", "")


def same_table(first, second):
    left = plain_name(first)
    right = plain_name(second)
    return left == right or left.endswith("__" + right) or right.endswith("__" + left)


def spellings(name):
    clean = name.casefold()
    result = {clean, clean.replace(".", "__")}
    if "." in clean:
        local = clean.split(".", 1)[1]
        if "__" in local:
            result.add(local)
            result.add(local.replace("__", ".", 1))
    elif "__" in clean:
        result.add(clean.replace("__", ".", 1))
    return sorted(result)


def split_script(text, db):
    tokens = Dialect.get_or_raise(dialect(db)).tokenize(text)
    pieces = []
    start = 0
    for token in tokens:
        if token.token_type == TokenType.SEMICOLON:
            pieces.append(text[start:token.start])
            start = token.end + 1
    pieces.append(text[start:])
    return [piece for piece in pieces if piece.strip()]


def parse_piece(piece, db):
    variants = [piece]
    match = START.search(piece)
    if match and match.start() > 0:
        variants.append(piece[match.start():])
    for variant in variants:
        try:
            statement = parse_one(variant, read=dialect(db))
        except SqlglotError:
            continue
        if isinstance(statement, (exp.Create, exp.Insert, exp.Query)):
            return statement
    return None


def set_column_names(body, target):
    if not isinstance(target, exp.Schema):
        return
    select = body
    while isinstance(select, (exp.SetOperation, exp.Subquery)):
        select = select.this
    names = [item.name for item in target.expressions]
    if not isinstance(select, exp.Select) or select.is_star or len(names) != len(select.expressions):
        return
    fields = []
    for expression, name in zip(select.expressions, names):
        fields.append(exp.alias_(expression.unalias(), name, quoted=True))
    select.set("expressions", fields)


def definition(statement):
    body = statement.args.get("expression")
    if not isinstance(statement, (exp.Create, exp.Insert)) or not isinstance(body, exp.Query):
        return "", None
    target = statement.this
    destination = statement.find(exp.ToTableProperty)
    table = destination.this if destination else target.find(exp.Table)
    if table is None:
        return "", None
    if isinstance(statement, exp.Insert):
        set_column_names(body, target)
        outer = statement.args.get("with_")
        if outer:
            own = body.args.get("with_")
            expressions = list(outer.expressions)
            if own:
                expressions.extend(own.expressions)
            body.set("with_", exp.With(expressions=expressions))
    return full_name(table), body


def combine(old, new):
    if old is None:
        return new
    left = exp.select("*").from_(old.subquery("part_1"))
    right = exp.select("*").from_(new.subquery("part_2"))
    return exp.union(left, right, distinct=False)


def uses(tree, name):
    return any(full_name(table) == name for table in tree.find_all(exp.Table))


def inline_stages(final, stages):
    needed = set()
    queue = [final]
    while queue:
        tree = queue.pop()
        for name, body in stages.items():
            if name not in needed and uses(tree, name) and not uses(body, name):
                needed.add(name)
                queue.append(body)
    names = [name for name in stages if name in needed]
    if not names:
        return final
    for tree in [final] + [stages[name] for name in names]:
        for table in list(tree.find_all(exp.Table)):
            name = full_name(table)
            if name in needed:
                if not table.alias:
                    table.set("alias", exp.TableAlias(this=table.this.copy()))
                table.set("this", exp.to_identifier(name.replace(".", "__")))
                table.set("db", None)
    ctes = []
    for name in names:
        alias = exp.TableAlias(this=exp.to_identifier(name.replace(".", "__")))
        ctes.append(exp.CTE(this=stages[name], alias=alias))
    own = final.args.get("with_")
    if own:
        ctes.extend(own.expressions)
    final.set("with_", exp.With(expressions=ctes, recursive=bool(own and own.recursive)))
    return final


def collect(text, mart, strict, db):
    try:
        pieces = split_script(text, db)
    except SqlglotError:
        return None
    final = None
    stages = {}
    selects = []
    for piece in pieces:
        statement = parse_piece(piece, db)
        if statement is None:
            continue
        name, body = definition(statement)
        if body is None:
            if isinstance(statement, exp.Query):
                selects.append(statement)
        elif mart and same_table(name, mart):
            final = combine(final, body)
        else:
            stages[name] = combine(stages.get(name), body)
    if final is None and not strict:
        if len(selects) == 1:
            final = selects[0]
        elif not selects and len(stages) == 1:
            final = stages.popitem()[1]
    if final is None:
        return None
    sql = inline_stages(final, stages).sql(dialect=dialect(db), pretty=True)
    return {"sql": sql, "dialect": db}


def extract_build(text, mart, strict):
    main = guess_dialect(text)
    text = DISTRIBUTED.sub("", text)
    other = "greenplum" if main == "clickhouse" else "clickhouse"
    bodies = [match.group(2) for match in BODY.finditer(text)]
    for script in bodies + [text]:
        for db in (main, other):
            result = collect(script, mart, strict, db)
            if result:
                return result
    return None

from dataclasses import dataclass, field

from sqlglot import exp

from .sql import dialect, query


MAX_NODES = 200


@dataclass
class Node:
    id: int
    parent: int | None
    depth: int
    kind: str
    title: str
    sql: str
    children: list = field(default_factory=list)
    joins: list = field(default_factory=list)


class QueryTree:
    def __init__(self, sql, db):
        self.db = dialect(db)
        self.nodes = {}
        self.visit(query(sql, db), {}, None, 0, "root", "Итоговый запрос")

    def visit(self, tree, visible, parent, depth, kind, title):
        tree = tree.copy()
        while isinstance(tree, exp.Subquery):
            tree = tree.this
        visible = dict(visible)
        clause = tree.args.get("with_")
        if clause and not clause.recursive:
            for cte in clause.expressions:
                previous = dict(visible)
                visible.pop(cte.alias, None)
                visible[cte.alias] = (cte, previous)
            tree.set("with_", None)
        node = Node(len(self.nodes), parent, depth, kind, title, self.standalone(tree, visible))
        self.nodes[node.id] = node
        if parent is not None:
            self.nodes[parent].children.append(node.id)
        if clause and clause.recursive:
            return node
        if isinstance(tree, exp.SetOperation):
            for index, branch in enumerate(self.branches(tree), 1):
                self.add_child(branch, visible, node, "union", f"Часть UNION {index}")
        elif isinstance(tree, exp.Select):
            self.visit_select(tree, visible, node)
        return node

    def visit_select(self, tree, visible, node):
        used = {}
        source = tree.args.get("from_")
        if source:
            self.source_sql(source.this, visible, node, used)
        for join in tree.args.get("joins") or []:
            sql = self.source_sql(join.this, visible, node, used)
            check = self.join_check(join, sql)
            if check:
                node.joins.append(check)

    def source_sql(self, source, visible, node, used):
        if isinstance(source, exp.Subquery) and isinstance(source.this, exp.Query):
            title = f"Подзапрос {source.alias or 'без имени'}"
            child = self.add_child(source.this, visible, node, "subquery", title)
            return f"({child.sql})" if child else ""
        if not isinstance(source, exp.Table):
            return ""
        if source.db or source.name not in visible:
            table = source.copy()
            table.set("alias", None)
            table.set("joins", None)
            return table.sql(dialect=self.db)
        cte, previous = visible[source.name]
        if not isinstance(cte.this, exp.Query):
            return ""
        if source.name not in used:
            used[source.name] = self.add_child(cte.this, previous, node, "cte", f"CTE {source.name}")
        child = used[source.name]
        return f"({child.sql})" if child else ""

    def add_child(self, tree, visible, node, kind, title):
        if len(self.nodes) >= MAX_NODES:
            return None
        return self.visit(tree, visible, node.id, node.depth + 1, kind, title)

    def branches(self, tree):
        result = []
        for branch in (tree.this, tree.expression):
            if isinstance(branch, exp.SetOperation) and not branch.args.get("with_"):
                result.extend(self.branches(branch))
            else:
                result.append(branch)
        return result

    def required(self, tree, visible, names):
        for table in tree.find_all(exp.Table):
            if not table.db and table.name in visible and table.name not in names:
                names.add(table.name)
                cte, previous = visible[table.name]
                self.required(cte.this, previous, names)

    def standalone(self, tree, visible):
        names = set()
        self.required(tree, visible, names)
        for name, item in visible.items():
            if not isinstance(item[0].this, exp.Query):
                names.add(name)
                self.required(item[0].this, item[1], names)
        parts = []
        for name, item in visible.items():
            if name in names:
                parts.append(item[0].sql(dialect=self.db, pretty=True))
        body = tree.sql(dialect=self.db, pretty=True)
        if not parts:
            return body
        return "WITH " + ",\n".join(parts) + "\n" + body

    def join_check(self, join, source):
        if not source:
            return None
        alias = join.this.alias_or_name
        keys = [exp.column(item.name, quoted=True) for item in join.args.get("using") or []]
        condition = join.args.get("on")
        if condition:
            for equality in condition.find_all(exp.EQ):
                for side in (equality.this, equality.expression):
                    if isinstance(side, exp.Column) and side.table == alias:
                        keys.append(exp.column(side.this.copy()))
        fields = sorted({key.sql(dialect=self.db) for key in keys})
        if not fields:
            return None
        columns = ", ".join(fields)
        present = " AND ".join(f"{name} IS NOT NULL" for name in fields)
        sql = (f"SELECT count(*) AS duplicates FROM (SELECT {columns} FROM {source} AS joined "
               f"WHERE {present} GROUP BY {columns} HAVING count(*) > 1) AS repeated")
        return {"title": alias, "keys": columns, "condition": join.sql(dialect=self.db)[:1000], "sql": sql}

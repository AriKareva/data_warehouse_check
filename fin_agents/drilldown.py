from .compare import compare, load, reference_sql
from .core import Model, UserError, ask_model
from .query_tree import QueryTree
from .sources import explain, resolve_tables, select
from .sql import adapt, grouped, sources


MAX_DEPTH = 8
MAX_PROBES = 40


class NodeMetric(Model):
    title: str
    expression: str


class NodeMapping(Model):
    comparable: bool
    reason: str
    filter: str
    keys: list[str]
    metrics: list[NodeMetric]


class Explanation(Model):
    cause: str
    fragment: str
    fix: str


MAPPING_TASK = (
    "Сопоставь результат подзапроса с эталоном сверки. "
    "keys содержит выражения подзапроса для всех ключей из keys в том же порядке, без агрегатов. "
    "metrics содержит выражения с агрегатом для показателей из metrics, которые полностью есть в подзапросе. "
    "filter переносит условия родительского запроса, применяемые к этому подзапросу, или пустая строка. "
    "Верни comparable=false, если нет ключа, показателя либо подзапрос содержит только часть показателя, "
    "например одну часть UNION или одно слагаемое. Не подгоняй выражение под ожидаемое значение. "
    "Используй только колонки подзапроса. Если передана ошибка, исправь ее."
)
EXPLAIN_TASK = (
    "Объясни причину расхождения в найденном месте запроса. "
    "Опирайся только на переданные факты и SQL. Если причина не доказана, назови ее вероятной. "
    "fragment это дословный короткий фрагмент из node_sql, где находится ошибка, или пустая строка. "
    "fix содержит конкретное исправление обычным языком."
)


class Search:
    def __init__(self, ctx, group, profile, tree, expected, periods, allowed):
        self.ctx = ctx
        self.group = group
        self.profile = profile
        self.tree = tree
        self.expected = expected
        self.periods = periods
        self.allowed = allowed
        self.path = []
        self.limited = False

    def measure(self, node, mapping, titles):
        expressions = {item["title"]: item["expression"] for item in mapping["metrics"]}
        chosen = [title for title in titles if title in expressions]
        if not chosen:
            raise ValueError("В подзапросе нет проверяемых показателей")
        if len(mapping["keys"]) != len(self.group["keys"]):
            raise ValueError("Нужны выражения для всех ключей")
        sql = grouped(f"({node.sql}) AS node", self.profile.dialect, self.allowed, mapping["keys"],
                      [expressions[title] for title in chosen], mapping["filter"])
        explain(self.profile, sql)
        actual = load(self.profile, sql, len(mapping["keys"]), len(chosen))
        result = compare(actual, self.expected, self.group, chosen, self.periods)
        if result["status"] != "empty" and not result["common"]:
            raise ValueError(f"Ключи не совпали с эталоном, получено {list(actual)[:3]}, "
                             f"нужно {list(self.expected)[:3]}")
        return {**result, "checked": chosen}

    def ask_mapping(self, node, parent, parent_mapping, titles, error):
        data = {
            "dialect": self.profile.dialect,
            "keys": self.group["keys"],
            "metrics": [item for item in self.group["metrics"] if item["title"] in titles],
            "parent_sql": parent.sql[:20000] if parent else "",
            "parent_mapping": parent_mapping,
            "node_title": node.title,
            "node_sql": node.sql[:30000],
            "error": error,
        }
        return ask_model(MAPPING_TASK, data, NodeMapping).model_dump()

    def probe(self, node, parent, parent_mapping, titles):
        entry = {"id": node.id, "depth": node.depth, "title": node.title, "sql": node.sql,
                 "status": "unknown", "reason": "", "failed": [], "checked": [], "examples": []}
        self.path.append(entry)
        mapping = parent_mapping if parent is None else None
        error = ""
        for attempt in range(3):
            try:
                if mapping is None:
                    mapping = self.ask_mapping(node, parent, parent_mapping, titles, error)
                if not mapping["comparable"]:
                    entry["reason"] = mapping["reason"]
                    return entry, mapping
                result = self.measure(node, mapping, titles)
                if result["status"] == "empty":
                    entry["reason"] = "Подзапрос не вернул строк за период эталона"
                    entry["status"] = "fail"
                    entry["failed"] = result["checked"]
                else:
                    entry["status"] = result["status"]
                    entry["failed"] = result["failed"]
                entry["checked"] = result["checked"]
                entry["examples"] = result["examples"]
                return entry, mapping
            except UserError:
                raise
            except Exception as problem:
                error = str(problem)[:600]
                mapping = None
        entry["reason"] = error
        return entry, None

    def join_evidence(self, node):
        facts = []
        for join in node.joins:
            try:
                duplicates = int(select(self.profile, join["sql"])[0]["duplicates"])
            except Exception as error:
                facts.append(f"JOIN {join['title']} не проверен, {type(error).__name__}")
                continue
            if duplicates:
                facts.append(f"JOIN {join['title']}, {duplicates} повторяющихся ключей {join['keys']}, "
                             f"строки могут размножиться, условие {join['condition']}")
        return facts

    def place(self, node, titles, kind, text, examples):
        facts = self.join_evidence(node)
        place = {"group": self.group["title"], "kind": kind, "title": node.title, "depth": node.depth,
                 "metrics": sorted(titles), "sql": node.sql, "evidence": [text, *facts],
                 "examples": examples, "cause": "", "fragment": "", "fix": ""}
        try:
            data = {"node_sql": node.sql[:30000], "metrics": place["metrics"], "facts": place["evidence"],
                    "children": [self.tree.nodes[child].title for child in node.children],
                    "differences": examples[:10]}
            answer = ask_model(EXPLAIN_TASK, data, Explanation)
            place["cause"] = answer.cause
            place["fix"] = answer.fix
            if answer.fragment in node.sql:
                place["fragment"] = answer.fragment
        except UserError as error:
            place["cause"] = f"Место определено, пояснение не получено, {error}"
        return place

    def descend(self, root, mapping, entry):
        places = []
        queue = [(root, mapping, set(entry["failed"]), entry["examples"])]
        while queue:
            node, mapping, failed, examples = queue.pop(0)
            explained = set()
            passed = set()
            limited = node.depth >= MAX_DEPTH
            for child_id in [] if limited else node.children:
                if len(self.path) >= MAX_PROBES:
                    limited = True
                    break
                child = self.tree.nodes[child_id]
                result, child_mapping = self.probe(child, node, mapping, sorted(failed))
                if result["failed"]:
                    explained.update(result["failed"])
                    queue.append((child, child_mapping, set(result["failed"]), result["examples"]))
                passed.update(set(result["checked"]) - set(result["failed"]))
            rest = failed - explained
            if not rest:
                continue
            if limited:
                self.limited = True
                places.append(self.place(node, rest, "limit", "Достигнут лимит глубины или числа проверок, "
                                         "это последний проверенный уровень с расхождением", examples))
            elif not node.children:
                places.append(self.place(node, rest, "located", "Расхождение есть уже на последнем уровне, "
                                         "проверьте чтение источника, фильтры и агрегаты этого запроса", examples))
            elif rest <= passed:
                places.append(self.place(node, rest, "located", "Вложенные данные сходятся с эталоном, "
                                         "расхождение появляется на этом уровне", examples))
            else:
                places.append(self.place(node, rest, "unclear", "Вложенные запросы нельзя напрямую сравнить с эталоном, "
                                         "это самый глубокий подтвержденный уровень с расхождением", examples))
        return places


def stale_place(group, tree):
    return {"group": group["title"], "kind": "stale", "title": "Таблица витрины", "depth": 0,
            "metrics": [item["title"] for item in group["metrics"]], "sql": tree.nodes[0].sql,
            "evidence": ["Код сборки дает данные, которые сходятся с ФВ, а таблица витрины нет"],
            "examples": [], "fragment": "",
            "cause": "Таблица витрины не обновлена после изменения данных или собрана другой версией кода",
            "fix": "Пересоберите витрину этим кодом и повторите сверку"}


def localize_group(ctx, index, profile, tree, allowed):
    group = ctx.state["groups"][index]
    reference = ctx.state["references"][group["reference"]]
    reference_profile = ctx.profiles[reference["profile"]]
    expected = load(reference_profile, reference_sql(reference_profile, reference, group),
                    len(group["keys"]), len(group["metrics"]))
    comparison = ctx.state["comparisons"][index]
    search = Search(ctx, group, profile, tree, expected, comparison["periods"], allowed)
    failed = comparison["failed"]
    metrics = [{"title": item["title"], "expression": item["mart_expression"]} for item in group["metrics"]]
    mapping = {"comparable": True, "reason": "", "filter": group["mart_filter"],
               "keys": [item["mart_expression"] for item in group["keys"]], "metrics": metrics}
    entry, mapping = search.probe(tree.nodes[0], None, mapping, failed)
    if entry["status"] == "pass" and set(entry["checked"]) == set(failed):
        places = [stale_place(group, tree)]
    elif entry["status"] == "fail":
        places = search.descend(tree.nodes[0], mapping, entry)
    else:
        places = [search.place(tree.nodes[0], failed, "unclear",
                               f"Итог кода не удалось сравнить с ФВ, {entry['reason']}", [])]
    return {"group": group["title"], "path": search.path, "places": places, "limited": search.limited}


def localize(ctx, failed):
    code = ctx.state["code"]
    names = sources(code["sql"], code["dialect"])
    profile_id, tables = resolve_tables(ctx, names, can_skip=True)
    if profile_id is None:
        ctx.log("Глубокий анализ пропущен, источники кода не указаны")
        return []
    profile = ctx.profiles[profile_id]
    mapping = {name: item["table"] for name, item in tables.items()}
    sql = adapt(code["sql"], code["dialect"], profile.dialect, mapping)
    explain(profile, sql)
    tree = QueryTree(sql, profile.dialect)
    ctx.log("Запрос разобран", {"levels": [[node.depth, node.title] for node in tree.nodes.values()]})
    results = []
    for index in failed:
        try:
            result = localize_group(ctx, index, profile, tree, set(mapping.values()))
        except UserError:
            raise
        except Exception as error:
            title = ctx.state["groups"][index]["title"]
            result = {"group": title, "path": [], "places": [], "limited": False, "error": str(error)[:600]}
        results.append(result)
        ctx.log("Проверка вложенных запросов", {
            "group": result["group"],
            "path": [[item["depth"], item["title"], item["status"], item["reason"]] for item in result["path"]],
        })
    return results

import math
from uuid import uuid4

import git_search
import store
from fin_agents.build_code import extract_build
from fin_agents.core import Model, ask_model, embed


CHUNK = 1800
OVERLAP = 200
CANDIDATES = 6


class Choice(Model):
    number: int
    reason: str


CHOICE_TASK = {
    "sql": "Выбери документ с SQL, который собирает именно указанную витрину. ",
    "spec": "Выбери методологию с правилами расчета показателей именно указанной витрины. ",
}
CHOICE_RULE = "Верни number документа. Если уверенного совпадения нет, верни 0. Одной общей темы недостаточно."


def split_text(text):
    parts = []
    start = 0
    while start < len(text):
        parts.append(text[start:start + CHUNK])
        start += CHUNK - OVERLAP
    return parts


def similarity(left, right):
    product = sum(first * second for first, second in zip(left, right))
    size = math.sqrt(sum(value * value for value in left) * sum(value * value for value in right))
    return product / size if size else 0


def preview(text, names):
    lowered = text.casefold()
    positions = [lowered.find(name) for name in names if name in lowered]
    start = max(0, min(positions) - 1000) if positions else 0
    return text[start:start + 3000]


class Library:
    def __init__(self, account, log=None):
        self.account = account
        self.log = log

    def note(self, text, data=None):
        if self.log:
            self.log(text, data)

    def save(self, name, kind, text, source):
        document = uuid4()
        with store.database() as db:
            row = db.execute(
                "INSERT INTO documents(id,account_id,name,kind,source,content,digest) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s) ON CONFLICT(account_id,kind,digest) DO NOTHING RETURNING id",
                (document, self.account, name, kind, source, text, store.digest(text))).fetchone()
            if not row:
                old = db.execute("SELECT id FROM documents WHERE account_id=%s AND kind=%s AND digest=%s",
                                 (self.account, kind, store.digest(text))).fetchone()
                return str(old["id"])
        self.index(document, text)
        self.note("Документ сохранен в базе знаний", {"name": name})
        return str(document)

    def index(self, document, text):
        parts = split_text(text)
        try:
            vectors = embed(parts, "doc")
        except Exception as error:
            self.note("Документ сохранен без смыслового индекса", {"error": type(error).__name__})
            vectors = [None] * len(parts)
        with store.database() as db:
            for position, (part, vector) in enumerate(zip(parts, vectors)):
                db.execute("INSERT INTO chunks(document_id,position,content,vector) VALUES (%s,%s,%s,%s) "
                           "ON CONFLICT DO NOTHING", (document, position, part, vector))

    def ranked_chunks(self, documents, text):
        with store.database() as db:
            rows = db.execute("SELECT c.document_id::text,c.position,c.content,c.vector FROM chunks c "
                              "JOIN documents d ON d.id=c.document_id WHERE d.account_id=%s "
                              "AND c.document_id=ANY(%s::uuid[]) ORDER BY c.document_id,c.position",
                              (self.account, documents)).fetchall()
        try:
            target = embed([text[:CHUNK]], "query")[0]
        except Exception as error:
            self.note("Смысловой поиск недоступен", {"error": type(error).__name__})
            return rows
        ranked = []
        for index, row in enumerate(rows):
            score = similarity(target, row["vector"]) if row["vector"] else -1
            ranked.append((score, -index, row))
        ranked.sort(reverse=True, key=score_of)
        return [item[2] for item in ranked]

    def excerpt(self, documents, text, limit):
        if not documents:
            return ""
        with store.database() as db:
            rows = db.execute("SELECT content FROM documents WHERE account_id=%s AND id=ANY(%s::uuid[])",
                              (self.account, documents)).fetchall()
        full = "\n\n".join(row["content"] for row in rows)
        if len(full) <= limit:
            return full
        parts = []
        size = 0
        for row in self.ranked_chunks(documents, text):
            if size + len(row["content"]) > limit:
                break
            parts.append(row)
            size += len(row["content"])
        parts.sort(key=place_of)
        return "\n\n".join(row["content"] for row in parts)

    def candidates(self, kind, names, about):
        with store.database() as db:
            rows = db.execute("SELECT id::text,name,content AS text FROM documents "
                              "WHERE account_id=%s AND kind=%s ORDER BY created_at DESC",
                              (self.account, kind)).fetchall()
        exact = [row for row in rows if any(name in row["text"].casefold() for name in names)]
        if not rows:
            return []
        known = {row["id"]: row for row in rows}
        result = {row["id"]: row for row in exact}
        for chunk in self.ranked_chunks(list(known), " ".join(str(value) for value in about.values())):
            if len(result) >= max(CANDIDATES, len(exact)):
                break
            result.setdefault(chunk["document_id"], known[chunk["document_id"]])
        return list(result.values())

    def choose(self, kind, names, about, items):
        if kind == "sql":
            for name in names:
                for item in items:
                    if extract_build(item["text"], name, strict=True):
                        return item
        items = items[:CANDIDATES]
        if not items:
            return None
        documents = [{"number": number, "name": item["name"], "text": preview(item["text"], names)}
                     for number, item in enumerate(items, 1)]
        answer = ask_model(CHOICE_TASK[kind] + CHOICE_RULE, {"mart": about, "documents": documents}, Choice)
        if 1 <= answer.number <= len(items):
            return items[answer.number - 1]
        return None

    def find(self, kind, names, about):
        self.note("Ищу в базе знаний")
        found = self.choose(kind, names, about, self.candidates(kind, names, about))
        if found:
            return {**found, "place": "База знаний"}
        self.note("В базе знаний не найдено, ищу в git")
        items, errors = git_search.search(kind, names)
        for error in errors:
            self.note(error)
        found = self.choose(kind, names, about, items)
        if found:
            document = self.save(found["name"], kind, found["text"], "git")
            return {**found, "id": document, "place": "git"}
        return None


def score_of(item):
    return item[:2]


def place_of(row):
    return row["document_id"], row["position"]

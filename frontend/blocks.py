from functools import partial
from pathlib import Path
from uuid import uuid4

from nicegui import ui

from api_client import ApiError, action
from connections import DATABASES
from library import document_link, download
from pipeline import csv_book, readable
from review import names, review
from theme import area, field, select


SPEC = "analyze_spec"
BUILD = "build_mart"
EXPORT = "reconcile_with_export"
FV = "reconcile_with_fundamental"
LOGIC = "logical_tests"
REPORT = "report"
TYPES = {
    SPEC: ("Разбор ТЗ", "description", "ТЗ"),
    BUILD: ("Сборка витрины", "storage", "ПВ"),
    EXPORT: ("Сверка с выгрузкой", "table_view", "Проверка"),
    FV: ("Сверка с ФВ", "difference", "Проверка"),
    LOGIC: ("Логические проверки", "rule", "Проверка"),
    REPORT: ("Сводный отчёт", "summarize", "Отчёт"),
}
SCHEMAS = {
    "ТЗ": "Методология, исходный SQL и фрагменты, ФВ, поля, вопросы",
    "ПВ": "Таблица со схемой, методология, источники, SQL и метрики",
    "Проверка": "ПВ, ключ, показатели, статус, протокол и документы",
    "Отчёт": "Общий статус, сводка входов и файл отчёта",
}


def books(project):
    return {f["id"]: f["filename"] + " · " + f["id"][:6] for f in project["files"]}


def possible(flow, node):
    blocked = {node["id"]}
    for _ in flow["nodes"]:
        blocked.update(n["id"] for n in flow["nodes"] if blocked.intersection(n["inputs"]))
    return {n["id"]: n for n in flow["nodes"] if n["id"] not in blocked and
            (n["kind"] != REPORT or node["kind"] == REPORT)}


class Settings:
    def __init__(self, ws, flow, existing=None, kind=None):
        self.ws, self.flow, self.existing = ws, flow, existing
        self.kind = kind or existing["kind"]
        title, icon, port = TYPES[self.kind]
        self.node = existing or dict(id=str(uuid4()), kind=kind, inputs=[], name=title)
        self.widgets = {}
        self.lists = set()
        self.links = []
        with ui.dialog() as self.dialog, ui.card().style("width:680px"):
            with ui.row().classes("items-center w-full"):
                ui.icon(icon, color="primary", size="26px")
                ui.label(title).classes("brand")
                ui.space()
                ui.button(icon="close", on_click=self.dialog.close).props("flat round")
            self.add("name", "Название блока")
            ui.label("Выход · " + port + " / " + SCHEMAS[port]).classes("muted text-sm")
            if self.kind != SPEC:
                self.inputs()
            if self.kind in (SPEC, EXPORT):
                self.file_fields()
            if self.kind in (SPEC, BUILD, FV):
                self.widgets["dialect"] = select("Диалект исходного SQL", DATABASES,
                                                  self.node.get("dialect", "clickhouse"))
            if self.kind == SPEC:
                self.add("text", "Текст ТЗ или дополнение к книге", "area")
            elif self.kind != REPORT:
                self.database()
            with ui.row().classes("w-full items-center"):
                if existing:
                    ui.button("Удалить", icon="delete_outline", on_click=self.remove, color="negative").props("flat")
                ui.space()
                self.submit = ui.button("Сохранить блок", on_click=self.save).props("unelevated")
        self.dialog.open()

    def add(self, key, label, mode="input", default=""):
        value = self.node.get(key, default)
        if mode == "list":
            self.lists.add(key)
            value = ", ".join(value)
        if mode == "bool":
            widget = ui.checkbox(label, value=bool(value))
        elif mode == "area":
            widget = area(label, value)
        else:
            widget = field(label, str(value) if value is not None else "")
        self.widgets[key] = widget
        return widget

    def inputs(self):
        choices = possible(self.flow, self.node)
        labels = {k: v["name"] + " · " + TYPES[v["kind"]][2] + " · " + k[:5] for k, v in choices.items()}
        if self.kind == REPORT:
            self.links.append(select("Входы отчёта", labels, self.node["inputs"], multiple=True))
            return
        for spec, label in ((True, "ТЗ"), (False, "Витрина или результат проверки")):
            options = {k: v for k, v in labels.items() if (choices[k]["kind"] == SPEC) == spec}
            chosen = next((k for k in self.node["inputs"] if k in options), None)
            self.links.append(select("Вход · " + label, options, chosen).props("clearable"))

    def file_fields(self):
        self.book = select("Файл блока", books(self.ws.project), self.node.get("file")).props("clearable")
        self.widgets["file"] = self.book
        if self.kind == SPEC:
            self.sheets = select("Листы, по умолчанию все", self.sheet_names(), self.node.get("sheets", []),
                                 multiple=True)
            self.widgets["sheets"] = self.sheets
        else:
            self.add("location", "Диапазон с заголовком, Сверка!A1:F200")
            self.add("partial", "Проверять только ключи семпла", "bool", True)
        self.book.on_value_change(self.changed)
        accept = ".xlsx,.csv" if self.kind == EXPORT else ".xlsx"
        ui.upload(label="Загрузить " + accept, auto_upload=True, on_upload=self.upload,
                  max_file_size=64 * 1024 * 1024).props("flat accept=" + accept).classes("w-full")
        self.notice = ui.label("Привязка к блоку сохранится после нажатия «Сохранить блок»").classes("muted text-xs")

    def sheet_names(self):
        for book in self.ws.project["files"]:
            if book["id"] == self.book.value:
                return [s["name"] for s in book["sheets"]]
        return []

    def changed(self):
        if self.kind == SPEC:
            self.sheets.set_options(self.sheet_names(), value=[])
        else:
            self.widgets["location"].value = ""

    @action
    async def upload(self, event):
        self.submit.disable()
        try:
            name = event.file.name
            self.notice.set_text("Сохраняю " + name)
            content = await event.file.read()
            address = ""
            if self.kind == EXPORT and name.lower().endswith(".csv"):
                content, address = csv_book(content)
                name = Path(name).stem + ".xlsx"
            project = self.ws.project
            book = await self.ws.api.request("/projects/" + project["id"] + "/files", "POST",
                                             files={"file": (name, content)})
            project["files"].insert(0, book)
            self.book.set_options(books(project), value=book["id"])
            if address:
                self.widgets["location"].value = address
            self.notice.set_text("В проекте сохранён файл " + name + ", сохраните блок для привязки")
        finally:
            self.submit.enable()

    def database(self):
        profiles = self.ws.connections.options
        self.widgets["profile"] = select("Чтение данных", profiles("data"), self.node.get("profile"))
        if self.kind == BUILD:
            self.widgets["writer"] = select("Запись в песочницу", profiles("sandbox"), self.node.get("writer"))
        else:
            self.add("product", "ПВ, схема.таблица, если нет входной витрины")
        self.add("metrics", "Показатели через запятую", "list")
        self.add("keys", "Ключ через запятую, иначе входной ключ или подбор МО и периода", "list")
        self.add("methodology", "Методология, если не передана на вход", "area")
        if self.kind in (BUILD, FV):
            self.add("sources", "ФВ со схемами через запятую", "list")
            self.add("sql", "Исходный SQL", "area")
        if self.kind == BUILD:
            with ui.expansion("Справочник медицинских организаций"):
                self.add("dictionary", "Схема и таблица")
                for key, label, default in (("source_key", "Ключ источника", "uin"),
                                            ("dictionary_key", "Ключ справочника", "uin"),
                                            ("name_column", "Название МО", "mo_name"),
                                            ("output_column", "Поле в ПВ", "mo_name")):
                    self.add(key, label, default=default)
            return
        if self.kind == LOGIC:
            for key, label in (("unique", "Уникальность ключа"), ("non_null", "Ключ без NULL"),
                               ("metric_null", "Показатели без NULL"), ("hypotheses", "Гипотезы по методологии")):
                self.add(key, label, "bool", key != "hypotheses")
            self.add("minimum", "Минимум показателя")
            self.add("maximum", "Максимум показателя")
        else:
            self.add("tolerance", "Абсолютный допуск", default="0")
            if self.kind == FV:
                self.add("check_totals", "Проверить также суммы", "bool", True)
        with ui.expansion("Период проверки", value=bool(self.node.get("date_field"))):
            self.add("date_field", "Поле даты")
            self.add("start", "С даты включительно, ГГГГ-ММ-ДД")
            self.add("end", "До даты не включительно, ГГГГ-ММ-ДД")
        self.add("diagnose", "Диагностика расхождений", "bool", True)

    @action
    async def save(self):
        node = dict(self.node)
        for key, widget in self.widgets.items():
            value = widget.value
            if key in self.lists:
                value = names(value)
            if key in ("minimum", "maximum") and not value:
                value = None
            node[key] = value
        node["inputs"] = []
        for select_input in self.links:
            val = select_input.value
            if val:
                node["inputs"].extend(val if isinstance(val, list) else [val])
        if not node["name"].strip():
            raise ApiError("Задайте название блока")
        nodes = [node if n["id"] == node["id"] else n for n in self.flow["nodes"]]
        if not self.existing:
            nodes.append(node)
        await self.ws.set_nodes(self.flow, nodes)
        self.dialog.close()

    def remove(self):
        @action
        async def confirm():
            key = self.node["id"]
            nodes = [dict(n, inputs=[k for k in n["inputs"] if k != key])
                     for n in self.flow["nodes"] if n["id"] != key]
            await self.ws.set_nodes(self.flow, nodes)
            dialog.close()
            self.dialog.close()

        with ui.dialog() as dialog, ui.card():
            ui.label("Удалить блок и его связи? Файлы и история останутся в проекте")
            ui.button("Удалить блок", on_click=confirm, color="negative")
            ui.button("Отмена", on_click=dialog.close).props("flat")
        dialog.open()


@action
async def inspect_node(ws, batch, node):
    output = batch["outputs"].get(node["id"], {})
    run = output.get("run_id")
    if batch["current_node"] == node["id"]:
        run = batch["current_run"]
    state = await ws.api.request("/runs/" + run) if run else {}
    prefix = "/projects/" + ws.project["id"]

    async def resume(answer, target):
        await ws.api.request("/runs/" + run + "/resume", "POST",
                             dict(revision=state["revision"], answer=answer, confirm_target=target))
        dialog.close()
        await ws.refresh()

    @action
    async def cancel():
        await ws.api.request("/runs/" + run + "/cancel", "POST")
        dialog.close()
        await ws.refresh()

    with ui.dialog() as dialog, ui.card().style("width:900px"):
        with ui.row().classes("w-full items-center"):
            ui.label(node["name"]).classes("brand")
            ui.space()
            ui.button(icon="close", on_click=dialog.close).props("flat round")
        if state.get("phase") == "waiting":
            review(state["pending"], books(ws.project), resume)
            ui.button("Отменить блок", on_click=cancel, color="negative").props("flat")
        if state.get("error"):
            ui.label(state["error"]).classes("text-negative")
        if output:
            ui.label(output["summary"] if output["status"] == output["summary"]
                     else output["status"] + " · " + output["summary"])
        with ui.expansion("Параметры на момент запуска"):
            readable(node)
            if node.get("file"):
                filename = books(ws.project).get(node["file"], "Книга").split(" · ")[0]
                ui.button(filename, icon="download", on_click=partial(download, ws.api,
                          prefix + "/files/" + node["file"], filename)).props("flat")
        if state.get("materials"):
            ui.label("Документы блока").classes("brand")
            for name in state["materials"]:
                document_link(ws.api, ws.project["id"], run, name)
        result = state.get("result") or {}
        if result.get("pipeline_report"):
            ui.label(result["pipeline_report"]).classes("raw")
        if node["kind"] == SPEC and result:
            readable(result)
        for i, event in enumerate(state.get("journal") or [], 1):
            with ui.expansion(f'{i} · {event["title"]}', value=event["title"] in
                              ("Ответ агента", "Проверка", "Диагностика", "Применённый ключ")):
                readable(event["data"])
        if output:
            with ui.expansion("Выход блока"):
                readable(output)
        if not output and not state:
            ui.label("Блок ожидает выполнения")
    dialog.open()

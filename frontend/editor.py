from functools import partial
from graphlib import TopologicalSorter
from uuid import uuid4

from nicegui import ui

from api_client import ApiError, action
from blocks import TYPES, Settings, inspect_node, books
from library import library
from theme import brand, field


PHASE = {"queued": "В очереди", "running": "В работе", "waiting": "Требуется решение",
         "completed": "Завершено", "failed": "Ошибка", "cancelled": "Отменено",
         "PASS": "Готово", "FAIL": "Расхождения", "NEEDS_DATA": "Нужны данные", "CANCELLED": "Отменено"}


def graph(flow):
    levels = {}
    indexed = {n["id"]: n for n in flow["nodes"]}
    for key in TopologicalSorter({k: n["inputs"] for k, n in indexed.items()}).static_order():
        levels[key] = max((levels[v] + 1 for v in indexed[key]["inputs"]), default=0)
    counts, pos = {}, {}
    for key, level in levels.items():
        pos[key] = (16 + level * 300, 16 + counts.get(level, 0) * 198)
        counts[level] = counts.get(level, 0) + 1
    width = len(counts) * 300
    height = max(counts.values(), default=1) * 198 + 12
    paths = []
    for key, (x, y) in pos.items():
        for src in indexed[key]["inputs"]:
            a, b = pos[src]
            a += 238
            b += 86
            end = y + 86
            if x - a > 100:
                via = min(y, b - 86) - 9
                path = f'M {a} {b} H {a+20} V {via} H {x-20} V {end} H {x}'
            else:
                path = f'M {a} {b} C {a+36} {b} {x-36} {end} {x} {end}'
            paths.append(f'<path d="{path}"/><path d="M{x-7} {end-5} l7 5 -7 5"/>')
    svg = (f'<svg width="{width}" height="{height}" fill="none" stroke="#70b5aa" stroke-width="2">'
           + "".join(paths) + "</svg>")
    return width, height, pos, svg


class Workspace:
    def __init__(self, api, login, projects, connections):
        self.api, self.projects, self.connections = api, projects, connections
        self.project = self.page = self.selected = None
        self.pages, self.batches = [], []
        self.busy = False
        ui.add_css("""
        .board {background:radial-gradient(#333a45 1px, transparent 1px) 0 0/19px 19px;
          border-radius:12px;overflow:auto;width:100%;background-color:#14181f}
        .flowbox {width:100%;border:1px solid #333b48;border-radius:16px;padding:14px;background:#1b2028}
        .flowbox.chosen {border-color:#537f79}
        .unit {position:absolute;width:238px;height:172px;border:1px solid #414b5b;
          background:#222a35;border-radius:13px;padding:12px;gap:6px;overflow:hidden}
        .unit:hover {border-color:#82dbc6}
        .unit .q-btn {max-width:100%}
        .unit .block {overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
        .unit .q-btn__content {flex-wrap:nowrap}
        """)
        with ui.left_drawer(value=None).props("width=255 bordered breakpoint=820").classes("p-0") as drawer:
            with ui.column().classes("rail w-full overflow-auto"):
                brand()
                self.tree = ui.column().classes("w-full gap-1")
                ui.separator()
                ui.label("ДОБАВИТЬ БЛОК").classes("mini")
                for kind, (name, icon, _) in TYPES.items():
                    ui.button(name, icon=icon, on_click=partial(self.add, kind)).props("flat").classes("railbtn")
                ui.space()
                ui.separator()
                ui.button("Подключения", icon="dns", on_click=connections.open).props("flat").classes("railbtn")
                ui.button("Материалы", icon="folder_open", on_click=partial(library, self)).props("flat").classes("railbtn")
                ui.button(login, icon="logout", on_click=self.logout).props("flat").classes("railbtn").tooltip("Выйти")
        with ui.header().classes("items-center gap-2 px-4 py-2"):
            ui.button(icon="menu", on_click=drawer.toggle).props("flat round")
            self.title = ui.label("Финансовые витрины МО").classes("flex-1 font-medium")
            ui.button("Страница", icon="add", on_click=partial(self.naming, "page")).props("flat")
            ui.button("Пайплайн", icon="add", on_click=partial(self.naming, "flow")).props("unelevated")
        self.canvas = ui.column().classes("w-full p-5 gap-5")
        self.sidebar()
        self.timer = ui.timer(3, self.poll)

    @action
    async def logout(self):
        await self.api.request("/auth/logout", "POST")
        self.api.token = ""
        ui.navigate.to("/")

    def create(self):
        self.naming("project")

    def naming(self, kind, old=None):
        if kind != "project" and not self.project:
            return self.create()
        if kind == "flow" and not self.page:
            return self.naming("page")

        @action
        async def save():
            value = name.value.strip()
            if not value:
                raise ApiError("Введите название")
            if kind == "project":
                project = await self.api.request("/projects", "POST", {"name": value})
                self.projects.insert(0, project)
                await self.open_project(project["id"])
            elif kind == "page" and not old:
                key = str(uuid4())
                body = await self.api.request(self.root + "/" + key, "PUT", dict(name=value))
                item = dict(id=key, body=body)
                self.pages.append(item)
                await self.open_page(item)
            elif kind == "page":
                await self.persist(dict(self.page["body"], name=value))
            else:
                flow = dict(old, name=value) if old else dict(id=str(uuid4()), name=value, nodes=[])
                await self.set_flow(flow)
            dialog.close()

        with ui.dialog() as dialog, ui.card():
            ui.label({"project": "Проект", "page": "Страница", "flow": "Пайплайн"}[kind]).classes("brand")
            name = field("Название", old["name"] if old else "").props("autofocus maxlength=120")
            ui.button("Сохранить", on_click=save).props("unelevated")
        dialog.open()

    def sidebar(self):
        self.tree.clear()
        with self.tree:
            ui.button("Создать проект", icon="create_new_folder", on_click=self.create).props("flat").classes("railbtn")
            for p in self.projects:
                ui.button(p["name"], icon="folder", on_click=partial(self.open_project, p["id"])).props("flat").classes("railbtn")
                if self.project and self.project["id"] == p["id"]:
                    for page in self.pages:
                        ui.button(page["body"]["name"], icon="layers", on_click=partial(self.open_page, page)).props(
                            "flat dense").classes("railbtn pl-5" + (" active" if page is self.page else ""))

    @action
    async def open_project(self, key):
        path = "/projects/" + key
        project = await self.api.request(path)
        pages = await self.api.request(path + "/pages")
        self.project, self.pages, self.root = project, pages, path + "/pages"
        await self.open_page(pages[0] if pages else None)

    @action
    async def open_page(self, page):
        self.page, self.batches = page, []
        flows = page["body"]["flows"] if page else []
        self.selected = flows[0]["id"] if flows else None
        self.sidebar()
        self.draw()
        if page:
            await self.refresh()

    async def persist(self, body):
        if self.busy:
            raise ApiError("Сохранение уже выполняется")
        self.busy = True
        page = self.page
        try:
            page["body"] = await self.api.request(self.root + "/" + page["id"], "PUT", body)
            self.sidebar()
            self.draw()
        finally:
            self.busy = False

    async def set_flow(self, flow):
        body = self.page["body"]
        flows = [flow if f["id"] == flow["id"] else f for f in body["flows"]]
        if not any(f["id"] == flow["id"] for f in flows):
            flows.append(flow)
        old = self.selected
        self.selected = flow["id"]
        try:
            await self.persist(dict(body, flows=flows))
        except ApiError:
            self.selected = old
            raise

    async def set_nodes(self, flow, nodes):
        await self.set_flow(dict(flow, nodes=nodes))

    def choose(self, key):
        self.selected = key
        self.draw()

    def add(self, kind):
        if not self.selected:
            return self.naming("flow")
        flow = next(f for f in self.page["body"]["flows"] if f["id"] == self.selected)
        Settings(self, flow, kind=kind)

    @action
    async def refresh(self):
        page = self.page
        if page:
            items = await self.api.request(self.root + "/" + page["id"] + "/history")
            if page is self.page and items != self.batches:
                self.batches = items
                self.draw()

    async def poll(self):
        if any(not b["finished"] for b in self.batches):
            await self.refresh()

    def launch(self, flow):
        page = self.page
        url = self.root + "/" + page["id"] + "/run/" + flow["id"]
        version = page["body"]["revision"]

        @action
        async def start():
            if not consent.value:
                raise ApiError("Подтвердите передачу данных")
            await self.api.request(url + f"?revision={version}&allow_yandex=true", "POST")
            dialog.close()
            await self.refresh()

        with ui.dialog() as dialog, ui.card():
            ui.label(flow["name"]).classes("brand")
            for n in flow["nodes"]:
                ui.label(n["name"] + " · " + TYPES[n["kind"]][0])
            consent = ui.checkbox("Разрешаю передать материалы этих блоков в YandexGPT")
            ui.label("Запись в песочницу потребует отдельного подтверждения").classes("muted")
            ui.button("Запустить", icon="play_arrow", on_click=start).props("unelevated")
        dialog.open()

    def history(self):
        with ui.dialog() as dialog, ui.card().style("width:770px"):
            ui.label("История страницы").classes("brand")
            for batch in self.batches:
                flow = batch["snapshot"]
                title = flow["name"] + " · " + batch["created_at"][:19].replace("T", " ")
                with ui.expansion(title, value=not batch["finished"]):
                    for n in flow["nodes"]:
                        status = self.status(batch, n)
                        ui.button(n["name"] + " · " + status, icon="article",
                                  on_click=partial(inspect_node, self, batch, n)).props("flat")
            ui.button("Закрыть", on_click=dialog.close).props("flat")
        dialog.open()

    def status(self, batch, node):
        key = node["id"]
        code = batch["phase"] if batch["current_node"] == key else batch["outputs"].get(key, {}).get("status")
        return PHASE.get(code, "Ожидает")

    def draw(self):
        self.canvas.clear()
        title = self.project["name"]
        if self.page:
            title += " / " + self.page["body"]["name"]
        self.title.set_text(title)
        with self.canvas:
            if not self.page:
                ui.button("Создать тематическую страницу", icon="layers", on_click=partial(self.naming, "page"))
                return
            body = self.page["body"]
            with ui.row().classes("items-center w-full gap-2"):
                ui.label(body["name"]).classes("text-2xl font-medium")
                ui.button(icon="edit", on_click=partial(self.naming, "page", body)).props("flat dense")
                ui.space()
                ui.button("История", icon="history", on_click=self.history).props("flat")
                ui.button(icon="refresh", on_click=self.refresh).props("flat round")
            if not body["flows"]:
                ui.label("Создайте пайплайн и выберите его первый блок слева").classes("muted")
            for flow in body["flows"]:
                self.draw_flow(flow)

    def draw_flow(self, flow):
        chosen = self.selected == flow["id"]
        batch = next((b for b in self.batches if b["flow_id"] == flow["id"]), None)
        with ui.column().classes("flowbox" + (" chosen" if chosen else "")):
            with ui.row().classes("items-center w-full gap-2"):
                ui.button(flow["name"], icon="radio_button_checked" if chosen else "radio_button_unchecked",
                          on_click=partial(self.choose, flow["id"])).props("flat").tooltip("Выбрать для добавления блоков")
                ui.button(icon="edit", on_click=partial(self.naming, "flow", flow)).props("flat dense")
                ui.space()
                if chosen:
                    ui.label("Сюда добавляются блоки").classes("muted text-xs")
                if batch and not batch["finished"]:
                    ui.button(PHASE.get(batch["phase"], "В очереди"), icon="schedule",
                              on_click=self.history).props("outline")
                elif flow["nodes"]:
                    ui.button("Запустить", icon="play_arrow", on_click=partial(self.launch, flow)).props("unelevated")
            if batch and batch["snapshot"] != flow:
                ui.label("Схема изменена, предыдущие результаты доступны в истории").classes("muted")
                batch = None
            if not flow["nodes"]:
                ui.label("Выберите этот пайплайн и добавьте блок из бокового меню").classes("muted p-4")
                return
            width, height, pos, svg = graph(flow)
            with ui.element("div").classes("board"):
                with ui.element("div").style(f"position:relative;width:{width}px;height:{height}px"):
                    ui.html(svg, sanitize=False)
                    for node in flow["nodes"]:
                        x, y = pos[node["id"]]
                        with ui.column().classes("unit").style(f"left:{x}px;top:{y}px"):
                            title, icon, port = TYPES[node["kind"]]
                            ui.label(title + " · " + node["id"][:5]).classes("muted text-xs")
                            ui.button(node["name"], icon=icon, on_click=partial(Settings, self, flow, node)).props(
                                "flat dense").tooltip("Настроить блок")
                            resource = books(self.project).get(node.get("file")) or self.connections.options("data").get(node.get("profile"))
                            ui.label(resource or "Входов: " + str(len(node["inputs"]))).classes("truncate w-full text-xs")
                            ui.label("Выход · " + port).classes("muted text-xs")
                            if batch:
                                result = batch["outputs"].get(node["id"], {})
                                label = self.status(batch, node) + " · " + str(len(result.get("documents", []))) + " док."
                                ui.button(label, icon="article", on_click=partial(inspect_node, self, batch, node)).props("flat dense")
                            else:
                                ui.button("Настроить", icon="tune", on_click=partial(Settings, self, flow, node)).props("flat dense")

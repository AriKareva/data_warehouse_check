import asyncio
import os
from functools import partial

from nicegui import ui

from api_client import Api, ApiError, action
from composer import Composer, books
from connections import Connections
from library import document_link, library
from review import answer_message, results, review
from theme import brand, field, theme


PHASES = {"queued": "В очереди", "running": "В работе", "waiting": "Нужен ваш ответ",
          "completed": "Выполнение завершено", "failed": "Ошибка выполнения", "cancelled": "Отменено"}


class Workspace:
    def __init__(self, api, login, projects, connections):
        self.api = api
        self.projects = projects
        self.connections = connections
        self.project = None
        self.current = None
        self.editor = None
        self.cache = {}
        self.version = 0
        self.lock = asyncio.Lock()
        with ui.left_drawer(value=None).props("width=270 bordered breakpoint=850").classes("p-0") as self.left:
            with ui.column().classes("rail w-full"):
                brand()
                ui.button("Новый чат", icon="edit_square", on_click=self.new_chat).props("unelevated").classes("w-full mt-3")
                with ui.row().classes("items-center w-full mt-4"):
                    ui.label("ПРОЕКТЫ").classes("mini")
                    ui.space()
                    ui.button(icon="add", on_click=self.create).props("flat round dense").tooltip("Новый проект")
                self.history = ui.column().classes("w-full flex-1 overflow-auto flex-nowrap gap-1")
                ui.separator()
                ui.button("Источники данных", icon="dns", on_click=connections.open).props("flat").classes("railbtn")
                with ui.row().classes("items-center w-full gap-2"):
                    with ui.avatar(color="blue-grey-9", size="32px"):
                        ui.label(login[0].upper())
                    ui.label(login).classes("truncate flex-1")
                    ui.button(icon="logout", on_click=self.logout).props("flat round dense").tooltip("Выйти")
        with ui.header().classes("items-center gap-2 px-4 py-2"):
            ui.button(icon="menu", on_click=self.left.toggle).props("flat round")
            self.title = ui.label("Финансовые витрины МО").classes("font-medium truncate flex-1")
            ui.button("Файлы проекта", icon="folder_open", on_click=partial(library, self)).props("flat dense")
            self.output = ui.button(icon="view_sidebar", on_click=self.toggle_results).props("flat round")
            self.output.tooltip("Результаты")
            self.output.set_visibility(False)
        self.right = ui.right_drawer(value=False).props("width=520 bordered overlay").style("max-width:100vw")
        self.main = ui.column().classes("w-full flex-nowrap px-4 py-8").style("min-height:calc(100dvh - 60px)")
        self.timer = ui.timer(3, self.refresh, active=False)

    @action
    async def logout(self):
        try:
            await self.api.request("/auth/logout", "POST")
        finally:
            self.api.token = ""
            ui.navigate.to("/")

    def sidebar(self):
        self.history.clear()
        with self.history:
            for p in self.projects:
                active = self.project and p["id"] == self.project["id"]
                ui.button(p["name"], icon="folder_open" if active else "folder",
                          on_click=partial(self.open_project, p["id"])).props("flat").classes(
                              "railbtn font-medium").tooltip(p["name"])
                if active:
                    titles = {item["thread"]: item["title"] for item in self.project["runs"]}
                    seen = set()
                    for run in self.project["runs"]:
                        if run["thread"] in seen:
                            continue
                        seen.add(run["thread"])
                        selected = self.current and self.current["id"] == run["id"]
                        icon = {"waiting": "help_outline", "running": "sync", "failed": "error_outline",
                                "queued": "schedule"}.get(run["phase"], "chat_bubble_outline")
                        ui.button(titles[run["thread"]][:90], icon=icon, on_click=partial(self.show_run, run)).props(
                            "flat dense").classes("railbtn text-sm pl-6" + (" active" if selected else "")).tooltip(
                                PHASES[run["phase"]])

    def create(self):
        @action
        async def save():
            if not name.value.strip():
                raise ApiError("Укажите название проекта")
            project = await self.api.request("/projects", "POST", {"name": name.value.strip()})
            self.projects.insert(0, project)
            dialog.close()
            await self.open_project(project["id"])

        with ui.dialog() as dialog, ui.card():
            ui.label("Новый проект").classes("brand")
            name = field("Название проекта").props("autofocus maxlength=160")
            ui.button("Создать проект", on_click=save).props("unelevated")
        dialog.open()

    @action
    async def open_project(self, project_id):
        data = await self.api.request("/projects/" + project_id)
        self.project = data
        self.title.set_text(data["name"])
        self.new_chat()

    def reset(self, run=None):
        self.version += 1
        self.current = run
        self.editor = None
        self.timer.deactivate()
        self.right.hide()
        self.right.clear()
        self.output.set_visibility(False)
        self.main.clear()
        self.sidebar()

    def new_chat(self):
        if not self.project:
            self.create()
            return
        self.reset()
        with self.main, ui.column().classes("centercol"):
            Composer(self)

    def welcome(self):
        with self.main, ui.column().classes("centercol items-center"):
            ui.icon("stacked_line_chart", color="primary", size="48px")
            ui.label("Создайте первый проект").classes("welcome")
            ui.label("В проекте сохранятся файлы и история работы с витринами").classes("muted text-center")
            ui.button("Новый проект", icon="add", on_click=self.create).props("unelevated")

    def show_run(self, run):
        self.reset(run)
        with self.main, ui.column().classes("centercol").style("margin-top:0"):
            self.earlier = ui.column().classes("w-full gap-5")
            self.message(run)
            self.body = ui.column().classes("w-full gap-3")
            with self.body:
                ui.spinner()
            ui.timer(0.05, self.load_thread, once=True)

    @action
    async def load_thread(self):
        version = self.version
        run = self.current
        if not run:
            return
        turns = [item for item in reversed(self.project["runs"])
                 if item["thread"] == run["thread"] and item["id"] != run["id"]]
        try:
            for item in turns:
                state = self.cache.get(item["id"])
                if state is None:
                    state = await self.api.request("/runs/" + item["id"])
                if version != self.version:
                    return
                self.cache[item["id"]] = state
                with self.earlier:
                    self.message(item)
                    if state.get("result") and state["phase"] == "completed":
                        self.answer(state)
                    else:
                        ui.label(state.get("error") or PHASES[state["phase"]]).classes("muted")
        finally:
            if version == self.version:
                await self.refresh()

    def message(self, run):
        with ui.column().classes("w-full gap-3"):
            with ui.column().classes("bubble gap-2"):
                filename = books(self.project).get(run.get("file_id"))
                if filename:
                    with ui.row().classes("items-center gap-2 text-primary"):
                        ui.icon("description")
                        ui.label(filename).classes("text-sm break-all")
                    if run.get("sheets"):
                        ui.label(", ".join(run["sheets"])).classes("text-xs muted")
                if run.get("material_name"):
                    ui.label(f'{run["material_run"][:8]}-{run["material_name"]}').classes("text-sm text-primary")
                ui.label(run["title"]).classes("whitespace-pre-wrap")
            with ui.row().classes("w-full flex-nowrap items-start gap-3"):
                with ui.avatar(color="blue-grey-10", size="36px"):
                    ui.icon("stacked_line_chart", color="primary", size="22px")
                ui.label("Fin Agent").classes("font-medium text-primary self-center")

    def answer(self, state):
        with ui.column().classes("w-full gap-3 text-base").style(
                "background:#1e232b;padding:18px 21px;border-radius:4px 18px 18px 18px;overflow-wrap:anywhere"):
            answer_message(state["result"])
            for name in state.get("materials", []):
                if name.startswith("document.") or name in {"mart.sql", "report.md"}:
                    document_link(self.api, self.project["id"], state["id"], name)

    async def refresh(self):
        if not self.current or self.lock.locked():
            if self.current:
                self.timer.activate()
            return
        async with self.lock:
            version = self.version
            try:
                state = await self.api.request("/runs/" + self.current["id"])
            except ApiError as error:
                if version == self.version:
                    self.timer.deactivate()
                    self.body.clear()
                    with self.body:
                        ui.label(str(error))
                        ui.button("Обновить", on_click=self.refresh)
                return
            if version != self.version:
                return
            self.render_run(state)

    def toggle_results(self):
        self.right.toggle()

    def render_run(self, state):
        phase = state["phase"]
        if phase in ("running", "queued"):
            self.timer.activate()
        else:
            self.timer.deactivate()
        self.current["phase"] = phase
        self.sidebar()
        self.body.clear()
        with self.body:
            if phase != "completed":
                with ui.row().classes("items-center"):
                    if phase in ("running", "queued"):
                        ui.spinner()
                    ui.label(PHASES[phase]).classes("muted")
                    if phase in ("waiting", "queued"):
                        ui.button("Отменить задачу", on_click=partial(self.change, state, "cancel")).props("flat dense color=negative")
            if state.get("error"):
                ui.label(state["error"]).classes("text-red-300")
            if phase == "waiting":
                review(state["pending"], books(self.project), partial(self.change, state, "resume"))
            if phase == "completed" and state.get("result") is not None:
                data = state["result"]
                self.cache[state["id"]] = state
                self.answer(state)
                if not data.get("reply"):
                    ui.button("SQL и подробности", icon="view_sidebar", on_click=self.right.show).props("flat dense")
                    self.output.set_visibility(True)
                self.right.clear()
                with self.right:
                    with ui.row().classes("items-center w-full"):
                        ui.label("Результаты").classes("brand")
                        ui.space()
                        ui.button(icon="close", on_click=self.right.hide).props("flat round")
                    results(data)
            if phase in ("completed", "failed", "cancelled"):
                Composer(self)

    @action
    async def change(self, state, operation, answer=None, target=None):
        if not self.current or state["id"] != self.current["id"] or self.lock.locked():
            return
        async with self.lock:
            version = self.version
            payload = None
            if operation == "resume":
                payload = dict(revision=state["revision"], answer=answer, confirm_target=target)
            try:
                update = await self.api.request(f'/runs/{state["id"]}/{operation}', "POST", payload)
            except ApiError:
                if self.version == version:
                    ui.notify("Если состояние изменилось, откройте задачу заново")
                raise
            if version == self.version:
                self.render_run(update)


@ui.page("/")
def index():
    theme()
    api = Api()
    busy = False

    @action
    async def enter():
        nonlocal busy
        if busy:
            return
        busy = True
        submit.disable()
        try:
            payload = {"login": login.value.strip(), "password": password.value}
            if register.value:
                await api.request("/auth/register", "POST", payload)
                register.value = False
            session = await api.request("/auth/login", "POST", payload)
            password.value = ""
            api.token = session["access_token"]
            root = ui.context.client.content
            with root:
                connections = Connections(api)
            await connections.load()
            projects = await api.request("/projects")
            screen.delete()
            with root:
                workspace = Workspace(api, payload["login"], projects, connections)
                if projects:
                    workspace.sidebar()
                    await workspace.open_project(projects[0]["id"])
                else:
                    workspace.welcome()
        finally:
            busy = False
            if not submit.is_deleted:
                submit.enable()

    with ui.column().classes("w-full min-h-screen items-center justify-center px-4") as screen:
        with ui.card().classes("w-full").style("max-width:410px;padding:30px"):
            brand()
            ui.label("Финансовые витрины МО").classes("text-2xl font-medium my-2")
            login = field("Логин").props("autocomplete=username")
            password = field("Пароль", password=True, password_toggle_button=True)
            password.on("keydown.enter", enter)
            register = ui.checkbox("Создать новый аккаунт")
            ui.label("Логин от 3 символов, пароль от 12 символов").classes("muted text-xs")
            submit = ui.button("Войти", on_click=enter).props("unelevated").classes("w-full")
            register.on_value_change(lambda e: submit.set_text("Зарегистрироваться" if e.value else "Войти"))


if __name__ == "__main__":
    ui.run(title="Fin Agent", host="127.0.0.1", port=int(os.getenv("FIN_UI_PORT", "8080")),
           dark=True, show=False, reload=False, language="ru")

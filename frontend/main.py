import os
from functools import partial

from nicegui import ui

from api_client import Api, ApiError, action
from connections import ConnectionsPage
from knowledge import KnowledgePage
from run_view import RunPage
from start_form import StartForm
from theme import STATUSES, field, theme


class Workspace:
    def __init__(self, api):
        self.api = api
        with ui.left_drawer(value=True).props("width=300"):
            ui.label("Тестирование витрин").classes("text-lg font-medium")
            ui.button("Новая проверка", icon="add", on_click=self.new).props("unelevated").classes("w-full")
            self.runs = ui.column().classes("w-full gap-1")
            ui.space()
            ui.button("База знаний", icon="menu_book", on_click=self.knowledge).props("flat align=left").classes("w-full")
            ui.button("Подключения", icon="storage", on_click=self.connections).props("flat align=left").classes("w-full")
            ui.button("Выйти", icon="logout", on_click=self.logout).props("flat align=left").classes("w-full")
        self.content = ui.column().classes("w-full max-w-5xl mx-auto p-6 gap-4")
        self.start_form = StartForm(api, self.content, self.open_run)
        self.run_page = RunPage(api, self.content, self.load_runs)
        self.knowledge_page = KnowledgePage(api, self.content)
        self.connections_page = ConnectionsPage(api, self.content)
        self.items = None
        self.updating = False
        self.timer = ui.timer(3, self.update, immediate=False)

    async def load_runs(self):
        items = await self.api.get("/runs")
        if items == self.items:
            return
        self.items = items
        self.runs.clear()
        with self.runs:
            for item in items:
                icon, text, color = STATUSES[item["status"]]
                button = ui.button(item["title"], icon=icon, color=color, on_click=partial(self.select_run, item["id"]))
                button.props("flat dense").classes("w-full run-button").tooltip(text)

    async def update(self):
        if self.updating or not self.api.token:
            return
        self.updating = True
        try:
            await self.load_runs()
            if self.run_page.status in ("", "queued", "running"):
                await self.run_page.refresh()
        except ApiError:
            return
        finally:
            self.updating = False

    def new(self):
        self.run_page.run_id = ""
        self.start_form.show()

    async def open_run(self, run_id):
        await self.run_page.open(run_id)
        await self.load_runs()

    @action
    async def select_run(self, run_id):
        await self.open_run(run_id)

    @action
    async def knowledge(self):
        self.run_page.run_id = ""
        await self.knowledge_page.show()

    @action
    async def connections(self):
        self.run_page.run_id = ""
        await self.connections_page.show()

    @action
    async def logout(self):
        self.timer.cancel()
        await self.api.post("/auth/logout")
        self.api.token = ""
        ui.navigate.to("/")


@ui.page("/")
def index():
    theme()
    api = Api()
    root = ui.context.client.content

    @action
    async def enter():
        data = {"login": login.value.strip(), "password": password.value}
        if register.value:
            await api.post("/auth/register", data)
            register.set_value(False)
        session = await api.post("/auth/login", data)
        api.token = session["access_token"]
        screen.delete()
        with root:
            workspace = Workspace(api)
        workspace.new()
        await workspace.load_runs()

    with ui.column().classes("w-full items-center pt-24") as screen:
        with ui.card().classes("w-96 p-6"):
            ui.label("Тестирование витрин").classes("text-xl")
            login = field("Логин")
            password = field("Пароль от 12 символов", password=True)
            password.on("keydown.enter", enter)
            register = ui.checkbox("Создать аккаунт")
            ui.button("Войти", on_click=enter).props("unelevated").classes("w-full")


if __name__ == "__main__":
    ui.run(title="Тестирование витрин", host="127.0.0.1", port=int(os.getenv("FIN_UI_PORT", "8080")),
           dark=True, show=False, reload=False, language="ru")

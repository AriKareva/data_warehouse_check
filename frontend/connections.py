from functools import partial

from nicegui import ui

from api_client import action
from theme import field


DATABASES = {"clickhouse": "ClickHouse", "greenplum": "Greenplum"}
PORTS = {"clickhouse": 8443, "greenplum": 5432}


class ConnectionsPage:
    def __init__(self, api, content):
        self.api = api
        self.content = content

    async def show(self):
        items = await self.api.get("/connections")
        self.content.clear()
        with self.content:
            ui.label("Подключения").classes("text-2xl")
            ui.label("Агент сам выбирает подключение, в котором есть нужные таблицы").classes("muted")
            for item in items:
                self.draw(item)
            self.draw_form()

    def draw(self, item):
        with ui.card().classes("w-full"), ui.row().classes("w-full items-center"):
            with ui.column().classes("gap-0"):
                ui.label(item["name"]).classes("font-medium")
                ui.label(f"{DATABASES[item['dialect']]}, {item['host']}:{item['port']}/{item['database']}").classes("muted")
            ui.space()
            ui.button("Проверить", on_click=partial(self.check, item)).props("flat")
            ui.button("Сменить пароль", on_click=partial(self.change_password, item)).props("flat")

    def draw_form(self):
        with ui.expansion("Добавить подключение", icon="add").classes("w-full"):
            name = field("Название")
            database_type = ui.select(DATABASES, label="База данных", value="clickhouse")
            database_type.props("outlined dense").classes("w-full")
            host = field("Сервер")
            port = ui.number("Порт", value=8443, min=1, max=65535, precision=0)
            port.props("outlined dense").classes("w-full")
            database = field("Имя базы")
            username = field("Пользователь")
            password = field("Пароль", password=True)

            def change_port():
                port.set_value(PORTS[database_type.value])

            @action
            async def save():
                await self.api.post("/connections", {
                    "name": name.value.strip(), "dialect": database_type.value, "host": host.value.strip(),
                    "port": int(port.value or 0), "database": database.value.strip(),
                    "username": username.value.strip(), "password": password.value})
                await self.show()

            database_type.on_value_change(change_port)
            ui.button("Сохранить", on_click=save).props("unelevated")

    @action
    async def check(self, item):
        await self.api.post(f"/connections/{item['id']}/check")
        ui.notify("Подключение работает", type="positive")

    def change_password(self, item):
        with self.content, ui.dialog() as dialog, ui.card():
            ui.label(item["name"])
            password = field("Новый пароль", password=True)

            @action
            async def save():
                await self.api.put(f"/connections/{item['id']}/password", {"password": password.value})
                dialog.close()
                ui.notify("Пароль изменен")

            ui.button("Сохранить", on_click=save).props("unelevated")
        dialog.open()

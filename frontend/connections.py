from functools import partial

from nicegui import ui

from api_client import ApiError, action
from theme import field, select


DATABASES = {"clickhouse": "ClickHouse", "greenplum": "Greenplum"}
ROLES = {"data": "Чтение данных", "sandbox": "Запись в fin_sandbox", "catalog": "Каталог кубов"}


class Connections:
    def __init__(self, api):
        self.api = api
        self.items = []
        self.catalog = {}
        self.dialog = ui.dialog()

    async def load(self):
        self.items = await self.api.request("/account/connections")
        self.catalog = await self.api.request("/account/cubes", optional=True) or {}

    def options(self, *roles):
        return {p["id"]: p["name"] for p in self.items if p["role"] in roles}

    def open(self):
        self.dialog.clear()
        with self.dialog, ui.card():
            with ui.row().classes("w-full items-center"):
                ui.label("Источники данных").classes("brand")
                ui.space()
                ui.button(icon="close", on_click=self.dialog.close).props("flat round")
            for item in self.items:
                with ui.row().classes("items-center w-full gap-2"):
                    ui.icon("dns", color="primary", size="24px")
                    with ui.column().classes("flex-1 gap-0 min-w-0"):
                        ui.label(item["name"]).classes("font-medium break-all")
                        ui.label(f'{DATABASES[item["dialect"]]} · {ROLES[item["role"]]}').classes("muted text-xs")
                        ui.label(f'{item["host"]}:{item["port"]} / {item["database"]}').classes("text-xs break-all")
                    ui.button(icon="key", on_click=partial(self.password, item)).props("flat round").tooltip("Сменить пароль")
                    ui.button(icon="network_check", on_click=partial(self.check, item)).props("flat round").tooltip("Проверить подключение")
            ui.button("Добавить подключение", icon="add", on_click=self.add).props("unelevated")
            ui.separator()
            # ui.label("Каталог кубов Luxms BI").classes("font-medium")
            # options = self.options("catalog", "data")
            # if options:
            #     data = self.catalog
            #     profile = select("Подключение", options, data.get("profile_id"))
            #     table = field("Схема и таблица", data.get("table_name", ""))
            #     uid = field("Колонка ID куба", data.get("id_column", ""))
            #     sql = field("Колонка SQL", data.get("sql_column", ""))
            #     alias = field("Колонка профиля, необязательно", data.get("profile_column", ""))

            #     @action
            #     async def save():
            #         payload = dict(profile_id=profile.value, table_name=table.value.strip(),
            #                        id_column=uid.value.strip(), sql_column=sql.value.strip(),
            #                        profile_column=alias.value.strip() or None)
            #         self.catalog = await self.api.request("/account/cubes", "PUT", payload)
            #         ui.notify("Каталог сохранён")
            #         self.dialog.close()

            #     ui.button("Сохранить каталог", on_click=save).props("outline")
            # else:
            #     ui.label("Сначала добавьте подключение для чтения или каталога").classes("muted")
        self.dialog.open()

    @action
    async def check(self, item):
        await self.api.request(f'/account/connections/{item["id"]}/check', "POST")
        ui.notify("Подключение установлено, " + item["name"])

    def password(self, item):
        @action
        async def save():
            await self.api.request(f'/account/connections/{item["id"]}/password', "PUT",
                                   {"password": password.value})
            password.value = ""
            dialog.close()
            ui.notify("Пароль изменён")

        with ui.dialog() as dialog, ui.card():
            ui.label(item["name"]).classes("brand")
            password = field("Новый пароль", password=True)
            ui.button("Сохранить", on_click=save)
        dialog.on("hide", lambda: password.set_value(""))
        dialog.open()

    def add(self):
        @action
        async def save():
            if not name.value.strip() or not password.value or not port.value:
                raise ApiError("Заполните название, порт и пароль")
            payload = dict(name=name.value.strip(), dialect=db.value, role=role.value,
                           host=host.value.strip(), port=int(port.value), database=database.value.strip(),
                           username=user.value.strip(), password=password.value)
            await self.api.request("/account/connections", "POST", payload)
            password.value = ""
            dialog.close()
            await self.load()
            self.open()

        with ui.dialog() as dialog, ui.card():
            ui.label("Новое подключение").classes("brand")
            name = field("Название без пробелов")
            role = select("Назначение", ROLES, "data")
            db = select("СУБД", DATABASES, "clickhouse")
            host = field("Сервер")
            port = ui.number("Порт", value=8443, min=1, max=65535, precision=0).props("outlined dense").classes("w-full")
            db.on_value_change(lambda e: port.set_value(8443 if e.value == "clickhouse" else 5432))
            database = field("База данных")
            user = field("Пользователь")
            password = field("Пароль", password=True)
            ui.button("Сохранить", on_click=save).props("unelevated")
        dialog.on("hide", lambda: password.set_value(""))
        dialog.open()

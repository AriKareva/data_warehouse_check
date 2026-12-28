from nicegui import ui

from api_client import action
from theme import FilePicker, area


KINDS = {"reconcile": "Сверить с ФВ", "logic": "Проверить логику"}


class StartForm:
    def __init__(self, api, content, open_run):
        self.api = api
        self.content = content
        self.open_run = open_run

    def show(self):
        self.content.clear()
        with self.content:
            ui.label("Новая проверка").classes("text-2xl")
            kind = ui.toggle(KINDS, value="reconcile")
            mart = area("Витрина: имя таблицы или SQL-запрос")
            references = area("ФВ для сверки, если пусто, возьму из кода сборки")
            references.bind_visibility_from(kind, "value", value="reconcile")
            picker = FilePicker("Код витрины или методология, необязательно")

            @action
            async def start():
                if not mart.value.strip():
                    ui.notify("Укажите витрину", type="negative")
                    return
                button.disable()
                try:
                    data = {"kind": kind.value, "mart": mart.value,
                            "references": references.value if kind.value == "reconcile" else ""}
                    run = await self.api.form("/runs", data, picker.files)
                    await self.open_run(run["id"])
                finally:
                    if not button.is_deleted:
                        button.enable()

            button = ui.button("Запустить", icon="play_arrow", on_click=start).props("unelevated")
            ui.label("Структура таблиц, методология, SQL и примеры расхождений передаются в YandexGPT").classes("muted text-sm")

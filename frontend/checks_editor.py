from functools import partial

from nicegui import ui

from api_client import action
from theme import area, field


class ChecksEditor:
    def __init__(self, api, run, after_save):
        self.api = api
        self.run = run
        self.after_save = after_save
        self.checks = [dict(check) for check in run["checks"]]
        self.rows = ui.column().classes("w-full gap-2")
        self.draw()
        with ui.row():
            ui.button("Добавить проверку", icon="add", on_click=self.add).props("outline")
            ui.button("Запустить выбранные", icon="play_arrow", on_click=self.save).props("unelevated")

    def draw(self):
        self.rows.clear()
        with self.rows:
            for check in self.checks:
                with ui.card().classes("w-full"), ui.row().classes("w-full items-center no-wrap"):
                    ui.switch().bind_value(check, "enabled")
                    with ui.column().classes("gap-0 flex-1"):
                        ui.label(check["title"]).classes("font-medium")
                        ui.label(check["description"]).classes("muted text-sm")
                        if check["note"]:
                            ui.label(check["note"]).classes("text-warning text-sm")
                    ui.button("SQL", icon="edit", on_click=partial(self.edit, check)).props("flat")

    def add(self):
        self.edit(None)

    def edit(self, check):
        with self.rows, ui.dialog() as dialog, ui.card().style("width:800px;max-width:95vw"):
            title = field("Название проверки", check["title"] if check else "")
            sql = area("SQL к таблице mart", check["sql"] if check else "SELECT *\nFROM mart\nWHERE ")
            ui.label("mart это ваша витрина. Запрос должен вернуть строки с ошибками, "
                     "0 строк означает, что проверка пройдена.").classes("muted text-sm")

            @action
            async def save():
                if not title.value.strip():
                    ui.notify("Напишите название проверки", type="negative")
                    return
                await self.api.post(f"/runs/{self.run['id']}/validate", {"sql": sql.value})
                values = {"title": title.value.strip(), "sql": sql.value, "enabled": True, "note": ""}
                if check:
                    check.update(values)
                else:
                    self.checks.append({"id": "", "description": "Добавлена пользователем", **values})
                dialog.close()
                self.draw()

            with ui.row():
                ui.button("Проверить и сохранить", on_click=save).props("unelevated")
                ui.button("Отмена", on_click=dialog.close).props("flat")
        dialog.open()

    @action
    async def save(self):
        checks = [{"id": item["id"], "title": item["title"], "sql": item["sql"], "enabled": item["enabled"]}
                  for item in self.checks]
        await self.api.put(f"/runs/{self.run['id']}/checks", {"checks": checks})
        await self.after_save()

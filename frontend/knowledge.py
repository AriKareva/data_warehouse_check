from functools import partial

from nicegui import ui

from api_client import action
from theme import FilePicker


KINDS = {"sql": "Код витрины", "spec": "Методология"}


class KnowledgePage:
    def __init__(self, api, content):
        self.api = api
        self.content = content

    async def show(self):
        documents = await self.api.get("/knowledge")
        self.content.clear()
        with self.content:
            ui.label("База знаний").classes("text-2xl")
            ui.label("Файлы из запусков и найденные в git попадают сюда автоматически").classes("muted")
            picker = FilePicker("Добавить методологии или код")

            @action
            async def save():
                for file in list(picker.files):
                    await self.api.form("/knowledge", {}, [file], name="file")
                await self.show()

            ui.button("Сохранить в базу", on_click=save).props("unelevated")
            for document in documents:
                with ui.row().classes("w-full items-center"):
                    ui.icon("code" if document["kind"] == "sql" else "description", color="primary")
                    with ui.column().classes("gap-0"):
                        ui.label(document["name"]).classes("break-all")
                        ui.label(f"{KINDS[document['kind']]}, {document['source']}").classes("muted text-sm")
                    ui.space()
                    ui.button(icon="delete", on_click=partial(self.confirm, document)).props("flat round")

    def confirm(self, document):
        with self.content, ui.dialog() as dialog, ui.card():
            ui.label(f"Удалить {document['name']} из базы знаний")

            @action
            async def delete():
                await self.api.delete(f"/knowledge/{document['id']}")
                dialog.close()
                await self.show()

            with ui.row():
                ui.button("Удалить", on_click=delete).props("unelevated color=negative")
                ui.button("Отмена", on_click=dialog.close).props("flat")
        dialog.open()

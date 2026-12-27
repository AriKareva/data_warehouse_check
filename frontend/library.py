from functools import partial

from nicegui import ui

from api_client import action


@action
async def download(api, path, name):
    content = await api.request(path, binary=True)
    ui.download(content, name)


def document_link(api, project_id, run_id, name):
    path = f"/projects/{project_id}/materials/{run_id}/{name}"
    filename = f"{run_id[:8]}-{name}"
    ui.button(filename, icon="download", on_click=partial(download, api, path, filename)).props("dense flat")


@action
async def library(workspace):
    project = workspace.project
    if not project:
        workspace.create()
        return
    prefix = "/projects/" + project["id"]
    latest = await workspace.api.request(prefix)
    items = await workspace.api.request(prefix + "/materials")
    if workspace.project is not project:
        return
    project["files"] = latest["files"]

    def attach(book=None, material=None):
        if not workspace.editor:
            ui.notify("Дождитесь ответа агента или откройте новый чат")
            return
        editor = workspace.editor
        if book:
            editor.select_book(book["id"])
        if material:
            editor.attach_material(material)
        dialog.close()
        editor.text.run_method("focus")

    with ui.dialog() as dialog, ui.card().style("width:660px;max-height:85vh;overflow:auto"):
        with ui.row().classes("w-full items-center"):
            ui.label("Файлы проекта").classes("brand")
            ui.space()
            ui.button(icon="close", on_click=dialog.close).props("round flat")
        ui.label(project["name"]).classes("muted")
        ui.label("ЗАГРУЖЕННЫЕ КНИГИ").classes("mini")
        if not project["files"]:
            ui.label("Пока нет книг").classes("muted")
        for book in project["files"]:
            with ui.column().classes("gap-1 w-full"):
                ui.label(book["filename"]).classes("break-all font-medium")
                ui.label(f'{book["created_at"][:16].replace("T", " ")} UTC · {book["size_bytes"]/1024:.1f} КБ · '
                         f'листов: {len(book["sheets"])}').classes("muted text-xs")
                with ui.row():
                    ui.button("Прикрепить", icon="attach_file", on_click=partial(attach, book)).props("flat dense")
                    path = prefix + "/files/" + book["id"]
                    ui.button("Скачать", icon="download",
                              on_click=partial(download, workspace.api, path, book["filename"])).props("flat dense")
        ui.separator()
        ui.label("МАТЕРИАЛЫ АГЕНТА").classes("mini")
        if not items:
            ui.label("Материалы появятся после завершения задачи").classes("muted")
        last = None
        for item in items:
            if item["run_id"] != last:
                last = item["run_id"]
                ui.label(item["title"]).classes("font-medium break-words")
                ui.label(item["created_at"][:16].replace("T", " ") + " UTC").classes("muted text-xs")
            with ui.row().classes("items-center w-full"):
                document_link(workspace.api, project["id"], last, item["name"])
                ui.space()
                ui.button("Обсудить", on_click=partial(attach, None, item)).props("flat dense")
    dialog.open()

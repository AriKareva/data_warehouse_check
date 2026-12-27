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

    with ui.dialog() as dialog, ui.card().style("width:760px"):
        ui.label("Материалы проекта").classes("brand")
        for file in project["files"]:
            path = prefix + "/files/" + file["id"]
            ui.button(file["filename"], icon="download",
                      on_click=partial(download, workspace.api, path, file["filename"])).props("flat")
        ui.separator()
        for item in items:
            with ui.row().classes("items-center"):
                ui.label(item["title"]).classes("muted")
                document_link(workspace.api, project["id"], item["run_id"], item["name"])
        if not items and not project["files"]:
            ui.label("Добавьте первый файл в настройках блока")
        ui.button("Закрыть", on_click=dialog.close).props("flat")
    dialog.open()

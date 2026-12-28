import json

from nicegui import ui

from api_client import action
from checks_editor import ChecksEditor
from report_view import show_report
from theme import STATUSES, FilePicker, area, raw


class RunPage:
    def __init__(self, api, content, reload_list):
        self.api = api
        self.content = content
        self.reload_list = reload_list
        self.run_id = ""
        self.updated_at = ""
        self.status = ""

    async def open(self, run_id):
        self.run_id = run_id
        self.updated_at = ""
        await self.refresh()

    async def refresh(self):
        run_id = self.run_id
        if not run_id:
            return
        run = await self.api.get(f"/runs/{run_id}")
        if run_id != self.run_id or run["updated_at"] == self.updated_at:
            return
        self.updated_at = run["updated_at"]
        self.status = run["status"]
        self.draw(run)

    async def reload(self):
        await self.refresh()
        await self.reload_list()

    def draw(self, run):
        self.content.clear()
        with self.content:
            self.draw_header(run)
            if run["error"]:
                self.draw_error(run)
            if run["question"]:
                self.draw_question(run)
            if run["status"] == "awaiting_review":
                ui.label("Выберите проверки").classes("text-lg")
                ChecksEditor(self.api, run, self.reload)
            if run["report"]:
                show_report(run["report"])
                if run["kind"] == "logic" and run["status"] == "ok":
                    with ui.expansion("Изменить проверки и запустить снова", icon="edit").classes("w-full"):
                        ChecksEditor(self.api, run, self.reload)
            with ui.expansion("Журнал", icon="terminal").classes("w-full"):
                raw(json.dumps(run["journal"], ensure_ascii=False, indent=2))

    def draw_header(self, run):
        icon, text, color = STATUSES[run["status"]]

        @action
        async def stop():
            await self.api.post(f"/runs/{run['id']}/stop")
            await self.reload()

        @action
        async def download():
            body = await self.api.download(f"/runs/{run['id']}/report.pdf")
            ui.download.content(body, f"{run['title'][:60]}.pdf")

        with ui.row().classes("w-full items-center"):
            ui.label(run["title"]).classes("text-2xl break-all")
            ui.space()
            if run["report"]:
                ui.button("Скачать PDF", icon="download", on_click=download).props("outline")
            if run["status"] not in ("ok", "stopped"):
                ui.button("Остановить", on_click=stop).props("flat")
        with ui.row().classes("items-center"):
            if run["status"] == "running":
                ui.spinner(size="22px")
            else:
                ui.icon(icon, color=color, size="22px")
            step = run["steps"][run["step"]] if run["step"] < len(run["steps"]) else ""
            ui.label(f"{text}, {step}" if step else text)
        if run["status"] not in ("ok", "stopped"):
            ui.linear_progress(run["step"] / len(run["steps"]), show_value=False)

    def draw_error(self, run):
        @action
        async def retry():
            await self.api.post(f"/runs/{run['id']}/retry")
            await self.reload()

        with ui.card().classes("w-full"):
            ui.label(run["error"]).classes("text-negative")
            ui.button("Повторить шаг", icon="refresh", on_click=retry).props("outline")

    def draw_question(self, run):
        question = run["question"]
        picker = None

        async def send(skip):
            files = picker.files if picker and not skip else []
            text = "" if skip else answer.value
            await self.api.form(f"/runs/{run['id']}/answer", {"text": text, "skip": str(skip).lower()}, files)
            await self.reload()

        @action
        async def submit():
            await send(False)

        @action
        async def skip():
            await send(True)

        with ui.card().classes("w-full"):
            ui.label(question["text"])
            if question["accept"] != "text":
                picker = FilePicker("Приложить файл")
            answer = area("Ответ текстом")
            with ui.row():
                ui.button("Отправить", on_click=submit).props("unelevated")
                if question["can_skip"]:
                    ui.button("Продолжить без этого", on_click=skip).props("flat")

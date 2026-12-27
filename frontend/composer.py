from functools import partial

from nicegui import ui

from api_client import ApiError, action
from connections import DATABASES
from theme import area, field, select
from review import names
from library import library


MODES = {
    "chat": "Чат по материалам",
    "develop_and_test": "Разработка и проверка",
    "develop": "Разработка",
    "analysis": "Полный чек-лист ТЗ",
    "logical": "Логическая проверка",
    "reconcile": "Сверка данных",
    "both": "Полная проверка",
}


def books(project):
    options = {}
    for book in project["files"]:
        stamp = (book.get("created_at") or "")[:16].replace("T", " ")
        options[book["id"]] = " · ".join(filter(None, [book["filename"], stamp]))
    return options


class Composer:
    def __init__(self, workspace):
        self.workspace = workspace
        self.project = workspace.project
        self.connections = workspace.connections
        self.path = f'/projects/{self.project["id"]}'
        self.busy = False
        self.uploading = False
        self.previous = workspace.current
        self.material = None
        workspace.editor = self
        self.attachments()
        self.sources()
        self.parameters()
        self.render()
        if self.previous and self.previous.get("file_id") in books(self.project):
            self.select_book(self.previous["file_id"])
            self.sheets.value = self.previous.get("sheets") or []
        if self.previous and self.previous.get("material_run"):
            self.attach_material({"run_id": self.previous["material_run"], "name": self.previous["material_name"]})

    def select_book(self, uid):
        self.book.set_options(books(self.project), value=uid)
        self.update_sheets()

    def attach_material(self, item):
        self.material = item
        self.consent.value = False
        self.document.set_visibility(bool(item))
        if item:
            self.mode.value = "chat"
            self.document.set_text(f'{item["run_id"][:8]}-{item["name"]} · убрать')

    def attachments(self):
        with ui.dialog().props("persistent") as self.files, ui.card():
            ui.label("Книга проекта").classes("brand")
            ui.label("Сохранить в проекте: " + self.project["name"]).classes("muted")
            self.uploader = ui.upload(label="Выберите XLSX до 64 МБ", auto_upload=False,
                                      max_file_size=64*1024**2, on_upload=self.upload,
                                      on_rejected=self.rejected).props("accept=.xlsx flat").classes("w-full")
            ui.button("Сохранить выбранный файл", icon="cloud_upload",
                      on_click=self.save_book).props("outline")
            self.notice = ui.label("").classes("text-sm text-primary break-all")
            self.book = select("Файл проекта", books(self.project), clearable=True)
            self.sheets = select("Листы, по умолчанию все", [], [], multiple=True).props("use-chips")
            self.book.on_value_change(self.update_sheets)
            with ui.row():
                self.done = ui.button("Готово", on_click=self.files.close)
                ui.button("Закрыть", on_click=self.close_books).props("flat")
            self.uploader.on("added", self.queued, args=[])
            self.uploader.on("removed", self.removed, args=[])
            self.uploader.on("failed", self.failed_upload, args=[])

    def queued(self):
        self.done.disable()
        self.notice.set_text("Проверьте имя книги и нажмите Сохранить выбранный файл")

    def close_books(self):
        if not self.uploading:
            self.uploader.reset()
            self.notice.set_text("")
            self.done.enable()
            self.files.close()

    def removed(self):
        if not self.uploading:
            self.done.enable()

    def failed_upload(self):
        self.done.enable()
        self.notice.set_text("Загрузка прервана, повторите выбор файла")

    def save_book(self):
        self.uploader.run_method("upload")

    def rejected(self):
        ui.notify("Выберите XLSX размером до 64 МБ", type="negative")

    @action
    async def upload(self, event):
        self.uploading = True
        self.done.disable()
        self.send.disable()
        self.notice.set_text(f"Сохраняю {event.file.name} в проекте {self.project['name']}")
        try:
            content = await event.file.read()
            data = await self.workspace.api.request(self.path + "/files", "POST",
                                                    files={"file": (event.file.name, content)})
            self.project["files"].insert(0, data)
            self.select_book(data["id"])
            self.notice.set_text(f'Сохранено в проекте: {data["filename"]} · листов: {len(data["sheets"])}')
            self.uploader.reset()
        except ApiError as error:
            self.notice.set_text(str(error))
            self.uploader.reset()
            raise
        except OSError:
            self.notice.set_text("Не удалось прочитать файл, выберите его повторно")
            self.uploader.reset()
        finally:
            self.uploading = False
            if not self.done.is_deleted:
                self.done.enable()
                self.send.enable()

    def update_sheets(self):
        self.consent.value = False
        options = []
        for item in self.project["files"]:
            if item["id"] == self.book.value:
                options = [s["name"] for s in item["sheets"]]
        self.sheets.set_options(options, value=[])
        self.attachment.set_text(books(self.project).get(self.book.value, ""))
        self.attachment.set_visibility(bool(self.book.value))

    def sources(self):
        with ui.dialog() as self.source_dialog, ui.card():
            ui.label("Источники задачи").classes("brand")
            self.readers = select("Чтение данных", self.connections.options("data"), [], multiple=True)
            self.writer = select("Запись в fin_sandbox", self.connections.options("sandbox"), clearable=True)
            ui.label("Без профиля записи разработка завершится на плане SQL без создания витрины").classes("muted")
            self.catalog = ui.checkbox("Проверять кубы по каталогу")
            self.cubes = field("ID кубов через запятую, необязательно")
            ui.button("Управление подключениями", icon="settings", on_click=self.manage).props("flat")
            ui.button("Готово", on_click=self.source_dialog.close)

    def manage(self):
        self.source_dialog.close()
        self.connections.open()

    def show_sources(self):
        self.readers.set_options(self.connections.options("data"))
        self.writer.set_options(self.connections.options("sandbox"))
        self.catalog.set_enabled(bool(self.connections.catalog) and self.mode.value not in {"analysis", "chat"})
        self.source_dialog.open()

    def parameters(self):
        with ui.dialog() as self.params, ui.card():
            ui.label("Параметры задачи").classes("brand")
            self.product = field("Существующая витрина, схема.таблица")
            self.dialect = select("Диалект исходного SQL", DATABASES, "clickhouse")
            self.sql = area("Исходный SQL")
            self.method = area("Методология")
            self.metrics = field("Показатели через запятую")
            self.dimensions = field("Измерения через запятую")
            self.scope = field("Период и область проверки")
            ui.button("Готово", on_click=self.params.close)

    def render(self):
        if not self.previous:
            with ui.column().classes("w-full items-center gap-1 mb-2"):
                ui.icon("stacked_line_chart", size="42px", color="primary")
                ui.label("Что сделаем с витриной?").classes("welcome text-center")
                ui.label(self.project["name"]).classes("muted")
        with ui.column().classes("composer w-full"):
            self.attachment = ui.button("", icon="description", on_click=self.files.open).props("flat dense")
            self.attachment.set_visibility(False)
            self.document = ui.button("", icon="close", on_click=partial(self.attach_material, None)).props("flat dense")
            self.document.set_visibility(False)
            hint = "Задайте следующий вопрос" if self.previous else "Спросите о ТЗ или прикрепите файл проекта"
            self.text = ui.textarea(placeholder=hint).props(
                "borderless autogrow rows=3").classes("w-full")
            with ui.row().classes("w-full items-center gap-1"):
                ui.button(icon="add", on_click=self.files.open).props("flat round").tooltip("Прикрепить XLSX")
                ui.button(icon="folder_open", on_click=partial(library, self.workspace)).props("flat round").tooltip("Файлы проекта")
                sources = ui.button("Источники", icon="dns", on_click=self.show_sources).props("flat dense")
                self.readers.on_value_change(lambda e: sources.set_text(f"Источники · {len(e.value)}"))
                ui.button(icon="tune", on_click=self.params.open).props("flat round").tooltip("Витрина, SQL и методология")
                self.mode = ui.select(MODES, value="chat").props("borderless dense").classes("mx-1")
                ui.space()
                self.send = ui.button(icon="arrow_upward", on_click=self.start).props("round unelevated")
                self.send.tooltip("Отправить, Ctrl и Enter")
            self.text.on("keydown.ctrl.enter.prevent", self.start)
        self.consent = ui.checkbox("Разрешаю передать вопрос, контекст чата и выбранные материалы в YandexGPT").classes("muted text-sm")
        self.mode.on_value_change(self.mode_changed)
        self.mode_changed()
        if self.previous:
            return
        with ui.row().classes("w-full justify-center gap-2"):
            for key, icon in (("analysis", "description"), ("develop", "code"), ("reconcile", "compare_arrows")):
                ui.button(MODES[key], icon=icon, on_click=partial(self.choose, key)).props("flat").classes("quick")

    def choose(self, key):
        self.mode.value = key
        if key == "analysis":
            self.files.open()
        else:
            self.params.open()

    def mode_changed(self):
        self.consent.value = False
        analysis = self.mode.value in {"analysis", "chat"}
        if self.mode.value != "chat" and self.material:
            self.attach_material(None)
        self.writer.set_enabled(self.mode.value in {"develop", "develop_and_test"})
        self.readers.set_enabled(not analysis)
        self.cubes.set_enabled(not analysis)
        if self.mode.value == "analysis":
            ui.notify("Анализ ТЗ выполняется без подключения к базам данных")

    def payload(self):
        mode = self.mode.value
        analysis = mode in {"analysis", "chat"}
        audit = mode in {"logical", "reconcile", "both"}
        text = self.text.value.strip()
        if not text or not self.consent.value:
            raise ApiError("Введите задачу и подтвердите передачу материалов в YandexGPT")
        if not analysis and not self.readers.value:
            self.show_sources()
            raise ApiError("Выберите источники для чтения")
        if audit and not self.product.value.strip():
            self.params.open()
            raise ApiError("Укажите существующую витрину")
        if self.cubes.value.strip() and not self.catalog.value and not analysis:
            raise ApiError("Для проверки выбранных кубов подключите каталог")
        blocks = []
        if not self.book.value or analysis:
            blocks.append(dict(kind="text", location="Задача", content=text))
        if self.sql.value.strip():
            blocks.append(dict(kind="sql", location="SQL", content=self.sql.value.strip()))
        if self.method.value.strip():
            blocks.append(dict(kind="text", location="Методология", content=self.method.value.strip()))
        task = dict(task=text, mode="audit" if audit else "develop" if analysis else mode,
                    validation=mode if audit else "both", file=self.book.value or "",
                    sheets=self.sheets.value or None, blocks=blocks, product=self.product.value.strip(),
                    source_db=self.dialect.value, primary_sql=self.sql.value.strip(),
                    methodology=self.method.value.strip(), metrics=names(self.metrics.value),
                    dimensions=names(self.dimensions.value), scope=self.scope.value.strip(),
                    cube_ids=names(self.cubes.value) if not analysis else [])
        return dict(task=task, analysis_only=analysis, chat=mode == "chat", allow_yandex=True,
                    previous_id=self.previous["id"] if self.previous else None,
                    material_run=self.material["run_id"] if self.material else None,
                    material_name=self.material["name"] if self.material else "",
                    profile_ids=[] if analysis else self.readers.value,
                    sandbox_profile_id=None if analysis or audit else self.writer.value,
                    use_catalog=not analysis and self.catalog.value)

    @action
    async def start(self):
        if self.busy or self.uploading or self.project is not self.workspace.project:
            return
        payload = self.payload()
        self.busy = True
        self.send.disable()
        try:
            run = await self.workspace.api.request(self.path + "/runs", "POST", payload)
            if self.project is self.workspace.project and self.workspace.editor is self:
                task = payload["task"]
                self.project["runs"].insert(0, {**run, "title": task["task"], "file_id": task["file"],
                                               "sheets": task["sheets"], "material_name": payload["material_name"],
                                               "material_run": payload["material_run"]})
                self.workspace.show_run(self.project["runs"][0])
        finally:
            self.busy = False
            if not self.send.is_deleted:
                self.send.enable()

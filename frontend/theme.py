from nicegui import ui


STATUSES = {
    "queued": ("schedule", "В очереди", "grey"),
    "running": ("sync", "Выполняется", "primary"),
    "needs_input": ("help", "Нужен ваш ответ", "warning"),
    "awaiting_review": ("checklist", "Выберите проверки", "warning"),
    "ok": ("check_circle", "Готово", "positive"),
    "error": ("error", "Ошибка", "negative"),
    "stopped": ("cancel", "Остановлен", "grey"),
}
RESULTS = {
    "pass": ("check_circle", "positive"),
    "fail": ("cancel", "negative"),
    "error": ("error", "warning"),
    "empty": ("help", "warning"),
    "skipped": ("remove_circle_outline", "grey"),
    "unknown": ("help_outline", "grey"),
    "inconclusive": ("help", "warning"),
}
FILES = ".sql,.py,.txt,.md,.xlsx,.docx"


def theme():
    ui.dark_mode().enable()
    ui.colors(primary="#82dbc6", secondary="#99abda", positive="#6fcf97", negative="#e57380",
              warning="#e8bd6d", dark="#1c2027")
    ui.add_css("""
    body.body--dark {background:#15181e;color:#e9edf3;font-family:Inter,Arial,sans-serif}
    .q-drawer {background:#111419!important}
    .q-btn {text-transform:none;letter-spacing:0;border-radius:10px}
    .q-btn.bg-primary {color:#10231f!important}
    .q-card {background:#1d2129!important;border:1px solid #323843;border-radius:14px!important}
    .muted {color:#9ca7b7}
    .raw {white-space:pre-wrap;overflow-wrap:anywhere;width:100%;font:12px/1.6 monospace;
        background:#11151b;color:#c7dedb;padding:12px;border-radius:10px;max-height:420px;overflow:auto}
    .run-button .q-btn__content {justify-content:flex-start;flex-wrap:nowrap;text-align:left}
    .run-button .block {overflow:hidden;white-space:nowrap;text-overflow:ellipsis}
    """)


def field(label, value="", **options):
    return ui.input(label, value=value, **options).props("outlined dense").classes("w-full")


def area(label, value=""):
    return ui.textarea(label, value=value).props("outlined autogrow").classes("w-full")


def raw(text):
    ui.label(text).classes("raw")


def table(rows):
    if rows:
        columns = [{"name": name, "label": name, "field": name, "align": "left"} for name in rows[0]]
        ui.table(columns=columns, rows=rows, pagination=10).props("flat dense").classes("w-full")


class FilePicker:
    def __init__(self, label):
        self.files = []
        self.upload = ui.upload(label=label, multiple=True, auto_upload=True, max_file_size=20 * 1024 * 1024,
                                on_upload=self.add, on_rejected=self.reject)
        self.upload.props(f'accept="{FILES}" flat bordered').classes("w-full")
        self.names = ui.label("").classes("muted text-sm")
        self.clear_button = ui.button("Убрать файлы", on_click=self.clear).props("flat dense")
        self.clear_button.set_visibility(False)

    async def add(self, event):
        self.files.append({"name": event.file.name, "body": await event.file.read()})
        self.show()

    def reject(self):
        ui.notify("Файл не подходит по формату или размеру", type="negative")

    def clear(self):
        self.files.clear()
        self.upload.reset()
        self.show()

    def show(self):
        self.names.set_text(", ".join(file["name"] for file in self.files))
        self.clear_button.set_visibility(bool(self.files))

import os

from nicegui import ui

from api_client import Api, action
from connections import Connections
from editor import Workspace
from theme import brand, field, theme


@ui.page("/")
def index():
    theme()
    api = Api()
    busy = False

    @action
    async def enter():
        nonlocal busy
        if busy:
            return
        busy = True
        submit.disable()
        try:
            payload = {"login": login.value.strip(), "password": password.value}
            if register.value:
                await api.request("/auth/register", "POST", payload)
                register.value = False
            session = await api.request("/auth/login", "POST", payload)
            password.value = ""
            api.token = session["access_token"]
            root = ui.context.client.content
            with root:
                connections = Connections(api)
            await connections.load()
            projects = await api.request("/projects")
            screen.delete()
            with root:
                workspace = Workspace(api, payload["login"], projects, connections)
                if projects:
                    await workspace.open_project(projects[0]["id"])
                else:
                    workspace.create()
        finally:
            busy = False
            if not submit.is_deleted:
                submit.enable()

    with ui.column().classes("w-full min-h-screen items-center justify-center px-4") as screen:
        with ui.card().classes("w-full").style("max-width:410px;padding:30px"):
            brand()
            ui.label("Финансовые витрины МО").classes("text-2xl font-medium my-2")
            login = field("Логин").props("autocomplete=username")
            password = field("Пароль", password=True, password_toggle_button=True)
            password.on("keydown.enter", enter)
            register = ui.checkbox("Создать новый аккаунт")
            ui.label("Логин от 3 символов, пароль от 12 символов").classes("muted text-xs")
            submit = ui.button("Войти", on_click=enter).props("unelevated").classes("w-full")
            register.on_value_change(lambda e: submit.set_text("Зарегистрироваться" if e.value else "Войти"))


if __name__ == "__main__":
    ui.run(title="Fin Agent", host="127.0.0.1", port=int(os.getenv("FIN_UI_PORT", "8080")),
           dark=True, show=False, reload=False, language="ru")

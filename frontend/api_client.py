import os
from functools import wraps

import httpx
from nicegui import ui


class ApiError(Exception):
    pass


def action(fn):
    @wraps(fn)
    async def handle(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except ApiError as error:
            ui.notify(str(error), type="negative")
    return handle


class Api:
    def __init__(self):
        self.url = os.getenv("FIN_API_URL", "http://127.0.0.1:8000").rstrip("/")
        self.token = ""

    async def request(self, path, method="GET", data=None, files=None, optional=False, binary=False):
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            async with httpx.AsyncClient(timeout=90, trust_env=False) as client:
                response = await client.request(method, self.url + path, headers=headers,
                                                json=data, files=files)
        except httpx.HTTPError as error:
            raise ApiError("Нет ответа от сервера, проверьте состояние задачи перед повтором") from error
        if optional and response.status_code == 404:
            return None
        if response.status_code == 401 and self.token:
            self.token = ""
            ui.navigate.to("/")
            raise ApiError("Сессия завершена, войдите снова")
        if response.is_error:
            try:
                body = response.json()
            except ValueError:
                body = {}
            fields = [str(f["field"][-1]) for f in body.get("fields", []) if f.get("field")]
            message = body.get("detail", "Ошибка сервера")
            raise ApiError(", ".join([str(message), *fields]))
        if binary:
            return response.content
        if response.content:
            return response.json()

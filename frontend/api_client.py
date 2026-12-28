import os
from functools import wraps

import httpx
from nicegui import ui


class ApiError(Exception):
    pass


def action(function):
    @wraps(function)
    async def handle(*args, **kwargs):
        try:
            return await function(*args, **kwargs)
        except ApiError as error:
            ui.notify(str(error), type="negative", multi_line=True)
    return handle


class Api:
    def __init__(self):
        self.url = os.getenv("FIN_API_URL", "http://127.0.0.1:8000").rstrip("/")
        self.token = ""

    async def send(self, method, path, **options):
        headers = {"Authorization": f"Bearer {self.token}"} if self.token else {}
        try:
            async with httpx.AsyncClient(timeout=180, trust_env=False) as client:
                response = await client.request(method, self.url + path, headers=headers, **options)
        except httpx.HTTPError as error:
            raise ApiError("Нет ответа от сервера") from error
        if response.status_code == 401 and self.token:
            self.token = ""
            ui.navigate.to("/")
            raise ApiError("Сессия завершена, войдите снова")
        if response.is_error:
            try:
                message = response.json().get("detail", "Ошибка сервера")
            except ValueError:
                message = "Ошибка сервера"
            raise ApiError(str(message))
        return response

    async def get(self, path):
        response = await self.send("GET", path)
        return response.json()

    async def post(self, path, data=None):
        response = await self.send("POST", path, json=data)
        return response.json() if response.content else None

    async def put(self, path, data):
        await self.send("PUT", path, json=data)

    async def delete(self, path):
        await self.send("DELETE", path)

    async def form(self, path, data, files, name="files"):
        parts = [(name, (file["name"], file["body"])) for file in files]
        response = await self.send("POST", path, data=data, files=parts or None)
        return response.json() if response.content else None

    async def download(self, path):
        response = await self.send("GET", path)
        return response.content

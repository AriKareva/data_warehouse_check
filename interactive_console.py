import os
import sys
import warnings

for flag in ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING"):
    os.environ[flag] = "false"

import json
from contextlib import contextmanager
from getpass import GetPassWarning, getpass
from pathlib import Path

from pydantic import ValidationError

from fin_agents.core import YandexGPT
from fin_agents.requirements_agent import Block
from fin_agents.requirements_tools import analyze_requirements
from fin_agents.source_analysis_tools import Profile
from fin_agents.test_generator_tools import CubeCatalog
from fin_agents.workflow import FinancialWorkflow, Task


class Cancelled(Exception):
    pass


def show(value):
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def hidden(label):
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        return getpass(label)


def ask(label, default=None):
    suffix = f" [{default}]" if default not in (None, "") else ""
    while True:
        value = input(f"{label}{suffix}: ").strip()
        if value == "/отмена":
            raise Cancelled
        if value:
            return value
        if default is not None:
            return default


def confirm(label):
    return ask(f"{label} [да/нет]", "нет").casefold() in {"да", "д", "yes", "y"}


def choose(label, choices):
    print(f"\n{label}")
    for key, title in choices.items():
        print(f"  {key}  {title}")
    while True:
        value = ask("Выбор")
        if value in choices:
            return value
        print("Выберите один из предложенных вариантов")


def names(label):
    return [s.strip() for s in ask(label, "").split(",") if s.strip()]


def number(label, default):
    while True:
        value = str(ask(label, str(default)))
        if value.isdigit() and 0 < int(value) <= 65535:
            return int(value)
        print("Укажите целое число от 1 до 65535")


def multiline(label):
    print(label, "Завершите ввод отдельной строкой с точкой")
    lines = []
    while True:
        line = input()
        if line == "/отмена":
            raise Cancelled
        if line == ".":
            return "\n".join(lines).strip()
        lines.append(line)


def path_input(label):
    while True:
        path = Path(ask(label).strip('"').strip("'")).expanduser()
        if path.is_file():
            return path.resolve()
        print("Файл не найден")


def add_book(files):
    from openpyxl import load_workbook

    path = path_input("Путь к XLSX")
    book = load_workbook(path, read_only=True, keep_links=False)
    try:
        for i, sheet in enumerate(book.worksheets, 1):
            print(i, sheet.title, "строк", sheet.max_row, "колонок", sheet.max_column)
        while True:
            selected = names("Номера листов через запятую, Enter для всех")
            if all(s.isdigit() and 1 <= int(s) <= len(book.sheetnames) for s in selected):
                break
            print("Проверьте номера листов")
        sheets = list(dict.fromkeys(book.sheetnames[int(i) - 1] for i in selected))
    finally:
        book.close()
    key = f"xlsx_{len(files) + 1}"
    files[key] = path
    return key, sheets or None


class InteractiveYandexGPT:
    def __init__(self):
        self.model = YandexGPT()
        self.calls = 0
        self.allow_session = False

    def ask(self, task, data, schema):
        labels = {
            "Checklist": "Анализ требований",
            "Analysis": "Сопоставление источников",
            "Draft": "Формирование SQL",
            "Rules": "Формирование тезисов",
            "Check": "Генерация логической проверки",
            "Pair": "Генерация контрольного расчёта",
            "Finding": "Локализация расхождения",
        }
        print(f"\nYandexGPT, запрос {self.calls + 1}, {labels.get(schema.__name__, schema.__name__)}")
        if not self.allow_session:
            print("В облако будут переданы следующие данные")
            show(data)
            decision = choose("Разрешение на передачу в YandexGPT", {
                "1": "Отправить только этот запрос",
                "2": "Разрешить все запросы в рамках этой задачи, включая SQL и результаты",
                "0": "Отменить без отправки",
            })
            if decision == "0":
                raise Cancelled
            self.allow_session = decision == "2"
        self.calls += 1
        result = self.model.ask(task, data, schema)
        show(result.model_dump(mode="json"))
        return result


@contextmanager
def credentials():
    temporary = []
    try:
        if not os.environ.get("YANDEX_FOLDER_ID"):
            os.environ["YANDEX_FOLDER_ID"] = ask("Идентификатор каталога Yandex Cloud")
            temporary.append("YANDEX_FOLDER_ID")
        if not os.environ.get("YANDEX_API_KEY"):
            if not sys.stdin.isatty():
                raise ValueError("Для скрытого ввода ключа нужен интерактивный терминал")
            secret = hidden("API ключ YandexGPT, ввод скрыт: ").strip()
            if not secret:
                raise Cancelled
            os.environ["YANDEX_API_KEY"] = secret
            temporary.append("YANDEX_API_KEY")
        print("Модель", os.environ.get("YANDEX_MODEL", "yandexgpt-5.1"))
        yield
    finally:
        for name in temporary:
            os.environ.pop(name, None)


def read_profile():
    name = ask("Имя подключения")
    db = choose("СУБД", {"1": "ClickHouse HTTPS", "2": "Greenplum TLS"})
    host = ask("Хост")
    port = number("Порт", 8443 if db == "1" else 5432)
    database = ask("База данных")
    user = ask("Пользователь с правами чтения")
    ca = ask("Путь к корневому сертификату, Enter для стандартного", "")
    password = hidden("Пароль БД, ввод скрыт: ")

    def get_password():
        return password

    return Profile(
        name=name, dialect="clickhouse" if db == "1" else "greenplum",
        host=host, database=database, user=user, port=port,
        password=get_password, ca_file=ca or None,
    )


@contextmanager
def sandbox_writer(profile):
    print("Подключение для записи только в fin_sandbox", profile.name, profile.host)
    user = ask("Пользователь тестовой схемы")
    password = hidden("Пароль для тестовой схемы, ввод скрыт: ")
    if profile.dialect == "clickhouse":
        import clickhouse_connect

        client = clickhouse_connect.get_client(
            host=profile.host, port=profile.port or 8443, database=profile.database,
            username=user, password=password, secure=True, verify=True,
            ca_cert=profile.ca_file, connect_timeout=profile.timeout,
            send_receive_timeout=profile.timeout,
        )
    else:
        import psycopg

        options = {"sslrootcert": profile.ca_file} if profile.ca_file else {}
        client = psycopg.connect(
            host=profile.host, port=profile.port or 5432, dbname=profile.database,
            user=user, password=password, sslmode="verify-full",
            connect_timeout=profile.timeout, autocommit=True, **options,
        )
    try:
        yield client
    finally:
        client.close()


def setup_connections(use_cubes):
    profiles = []
    while True:
        profile = read_profile()
        if any(p.name == profile.name for p in profiles):
            print("Такое имя подключения уже занято")
            continue
        profiles.append(profile)
        if not confirm("Добавить ещё один сервер данных"):
            break
    cubes = None
    if use_cubes and confirm("Настроить чтение таблицы запросов кубов"):
        options = {str(i): p.name for i, p in enumerate(profiles, 1)}
        options["0"] = "Отдельное подключение к каталогу"
        choice = int(choose("Подключение для чтения SQL кубов", options))
        db = profiles[choice - 1] if choice else read_profile()
        cubes = CubeCatalog(
            profile=db, table=ask("Таблица запросов кубов со схемой"),
            id_column=ask("Колонка ID куба"), sql_column=ask("Колонка SQL"),
            profile_column=ask("Колонка имени подключения, Enter если нет", ""),
        )
    return profiles, cubes


def read_sql():
    path = ask("Путь к SQL файлу, Enter для ручного ввода", "")
    if path:
        return Path(path.strip('"')).expanduser().read_text(encoding="utf-8-sig")
    return multiline("Введите SQL запроса")


def inputs(files):
    task = ask("Какую витрину нужно разработать или проверить")
    key, sheets = "", None
    blocks = []
    if confirm("Загрузить техническое задание из XLSX"):
        key, sheets = add_book(files)
    if not key or confirm("Добавить текстовую методологию"):
        text = multiline("Введите методологию и формулы расчёта")
        if text:
            blocks.append(Block(location="Ввод!Методология", kind="text", content=text))
    if confirm("Добавить отдельный SQL"):
        sql = read_sql()
        if sql:
            blocks.append(Block(location="Ввод!SQL", kind="sql", content=sql))
    if not blocks and not key:
        blocks.append(Block(location="Ввод!Задача", kind="text", content=task))
    db = choose("Диалект первичного SQL", {"1": "ClickHouse", "2": "Greenplum"})
    return Task(task=task, mode="develop", file=key, sheets=sheets, blocks=blocks,
                source_db="clickhouse" if db == "1" else "greenplum")


def requirements_only(task, files, model):
    while True:
        result = analyze_requirements(
            task.task, files.get(task.file), task.sheets, task.blocks,
            task.source_db, task.no_sample_confirmed, model,
        )
        print("\nПредварительный сценарий" if result.needs_input else "\nСценарий", result.scenario)
        if result.primary_sql:
            print("\nИсходный SQL\n", result.primary_sql)
        for question in result.checklist.questions:
            print("Уточнение", question)
        if not confirm("Дополнить ТЗ и повторить анализ"):
            return
        if confirm("Изменить выбор листов или файл"):
            task.file, task.sheets = add_book(files)
        if not result.checklist.sample_ids and confirm("Подтвердить отсутствие семпла"):
            task.no_sample_confirmed = True
        text = multiline("Введите уточнения")
        if text:
            task.blocks.append(Block(location=f"Уточнение {len(task.blocks) + 1}",
                                     kind="text", content=text))


def object_input(label):
    while True:
        raw = ask(label + ", JSON в одну строку или Enter", "")
        if not raw:
            return {}
        try:
            value = json.loads(raw)
            if isinstance(value, dict):
                return value
        except json.JSONDecodeError:
            pass
        print("Нужен JSON объект")


def sample_input(files, proposed, sample_ids):
    if confirm("Использовать отдельный XLSX для сверки"):
        key, _ = add_book(files)
    else:
        key = proposed["file"]
        if not key:
            key, _ = add_book(files)
    location = ask("Лист и диапазон с заголовком, например Сверка!A1:C20",
                   sample_ids[0] if len(sample_ids) == 1 and key == proposed["file"] else None)
    keys = names("Поля ключа через запятую") or proposed["dimensions"]
    metrics = names("Сверяемые метрики через запятую") or proposed["metrics"]
    if not metrics:
        raise ValueError("Для сверки нужны метрики")
    print("Вместо имени ПВ используйте {product}")
    sql = multiline("Введите SELECT для сопоставления, пустой ввод выберет все поля ПВ")
    return {
        "file": key, "location": location, "keys": keys, "metrics": metrics,
        "actual_sql": sql or "SELECT * FROM {product}",
        "rename": object_input("Соответствие заголовков XLSX именам колонок"),
        "partial": not confirm("Семпл содержит все строки контрольного среза"),
    }


def review_input(event, files):
    proposed = event["proposed"]
    show(proposed)
    for question in event["questions"]:
        print("Уточнение", question)
    changes = {}
    if confirm("Дополнить или исправить требования"):
        for field in ("methodology", "primary_sql"):
            if confirm(f"Изменить {field}"):
                changes[field] = multiline("Введите новое значение")
        for field in ("dimensions", "metrics", "output"):
            if confirm(f"Изменить {field}"):
                changes[field] = names("Имена полей через запятую")
        changes.update(object_input("Другие изменяемые поля задачи"))
    current = {**proposed, **changes}
    ids = event.get("checklist", {}).get("checklist", {}).get("sample_ids", [])
    if ids:
        print("Обнаруженные области сверки", ", ".join(ids))
    if confirm("Привязать семпл для сверки"):
        samples = []
        while True:
            samples.append(sample_input(files, current, ids))
            if not confirm("Добавить ещё один диапазон"):
                break
        changes["samples"] = samples
    elif not current["samples"] and current["mode"] != "audit":
        if current["mode"] == "develop":
            print("Выбран режим без проверки семпла")
        if not confirm("Продолжить без привязанного семпла"):
            return {"cancel": True}
        changes["no_sample_confirmed"] = True
    Task.model_validate({**proposed, **changes})
    if changes:
        show(changes)
    return {"approve": confirm("Подтвердить требования и начать поиск источников"),
            "changes": changes}


def respond(event, files):
    step = event["step"]
    print("\nШаг", step)
    if step == "requirements":
        return review_input(event, files)
    show({k: v for k, v in event.items() if k != "step"})
    if step == "sources":
        changes = {}
        profile = ask("Выбранное подключение, Enter без изменения", "")
        if profile:
            if profile not in event["profiles"]:
                print("Неизвестное подключение")
                return respond(event, files)
            changes["profile"] = profile
        tables = ask("Дополнительные ФВ со схемами, Enter если нет", "")
        if tables:
            catalog_names = [s.strip() for s in tables.replace(",", " ").split()]
            if any(name.count(".") != 1 for name in catalog_names):
                print("Для каждой таблицы укажите схему")
                return respond(event, files)
        changes.update(object_input("Дополнительные поля, например local_mapping"))
        return {"tables": tables, "changes": changes}
    if step in {"clarify_sql", "preflight_issue"}:
        return {"changes": object_input("Исправленные параметры задачи"),
                "instruction": ask("Инструкция для корректировки SQL", "")}
    if step == "cube_metadata":
        columns = {}
        for uid in event["missing_columns"]:
            fields = names(f"Выходные поля куба {uid} через запятую")
            if fields:
                columns[uid] = fields
        changes = object_input("Дополнительные параметры кубов")
        if columns:
            changes.setdefault("cube_columns", {}).update(columns)
        if confirm("Повторить поиск кубов"):
            return {"retry": True, "changes": changes}
        if not confirm("Принять параметры и продолжить, пропуски останутся непроверенными"):
            return {"cancel": True}
        return {"approve": True, "changes": changes}
    if step == "coverage":
        checks = {}
        for label in event["pending"]:
            print("Срез для", label, "целевая таблица", event["target"])
            sql = multiline("Введите SELECT строк среза, пустой ввод пропустит проверку")
            if sql:
                checks[label] = sql.replace("{product}", event["target"])
        return {"coverage": checks}
    if step == "share_evidence":
        return {"ids": names("Разрешённые для YandexGPT ID наблюдений через запятую")}
    if step == "create_sandbox":
        target = event["plan"]["target"]
        value = ask("Для записи в БД введите точное имя новой таблицы, Enter отменит", "")
        return {"approve": value == target}
    prompts = {
        "review_sql": "Разрешить чтение данных и предварительную проверку показанного SQL",
        "test_queries": "Выполнить показанные проверки в БД",
        "diagnostic_input": "Перейти к диагностике с YandexGPT",
        "diagnostic_queries": "Выполнить предложенные диагностические запросы",
        "revision": "Подготовить исправленную версию SQL",
    }
    if step not in prompts:
        print("Неизвестный шаг, выполнение остановлено")
        return {"cancel": True}
    return {"approve": confirm(prompts[step])}


def run_workflow(task, files, model):
    if task.mode != "develop":
        task.validation = choose("Режим проверки", {
            "logical": "Логические тезисы",
            "reconcile": "Сверка ФВ, ПВ и кубов",
            "both": "Комплексная проверка",
        })
    task.product = ask("Имя существующей ПВ со схемой",
                       None if task.mode == "audit" else "")
    task.dimensions = names("Колонки ключа через запятую")
    task.metrics = names("Числовые метрики через запятую")
    task.filters = names("Ограничения контрольного среза через запятую")
    task.required = {name: [] for name in names("ФВ со схемами, Enter для извлечения из SQL")}
    if task.mode != "audit":
        task.prefix = ask("Префикс тестовой таблицы", "finance")
    profiles, cubes = setup_connections(task.mode != "develop")
    if cubes:
        task.cube_ids = names("ID кубов, Enter для автоматического поиска")
        task.related_products = names("Другие ПВ кубов со схемами через запятую")
    writer = None
    if task.mode != "audit" and confirm("Разрешить запрос согласования записи в fin_sandbox"):
        writer = sandbox_writer
    if not writer and task.mode != "audit":
        print("Граф остановится на плане сборки, новая таблица не создаётся")
    workflow = FinancialWorkflow(profiles, files=files, cubes=cubes, writer=writer, llm=model)
    workflow.files = files
    thread, state = workflow.start(task)
    while state.get("__interrupt__"):
        event = state["__interrupt__"][0].value
        while True:
            try:
                answer = respond(event, files)
                break
            except ValidationError as error:
                for item in error.errors(include_input=False):
                    print("Проверьте поле", *item["loc"])
        state = workflow.resume(thread, answer)
    print("\nСтатус", state.get("status", "не определён"))
    for key in ("message", "target", "build", "report", "diagnosis"):
        if state.get(key):
            print(key)
            show(state[key])


def main():
    if not sys.stdin.isatty():
        print("Запустите программу в интерактивном терминале", file=sys.stderr)
        return 2
    print("Финансовые витрины МО, для остановки введите /отмена или нажмите Ctrl+C")
    mode = choose("Задача", {
        "1": "Только анализ ТЗ с YandexGPT, без БД",
        "2": "Разработка без тестирования, запись только по подтверждению",
        "3": "Разработка и проверка",
        "4": "Аудит существующей витрины без записи",
        "0": "Выход",
    })
    if mode == "0":
        return 0
    files = {}
    task = inputs(files)
    model = InteractiveYandexGPT()
    with credentials():
        if mode == "1":
            requirements_only(task, files, model)
        else:
            task.mode = {"2": "develop", "3": "develop_and_test", "4": "audit"}[mode]
            run_workflow(task, files, model)
    print("Количество запросов к YandexGPT", model.calls)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (Cancelled, KeyboardInterrupt, EOFError):
        print("\nВыполнение отменено")
        sys.exit(130)
    except ValidationError as error:
        for item in error.errors(include_input=False):
            print("Ошибка формата", *item["loc"], item["type"], file=sys.stderr)
        sys.exit(2)
    except (ValueError, FileNotFoundError) as error:
        print("Ошибка", str(error), file=sys.stderr)
        sys.exit(1)
    except Exception as error:
        print("Ошибка выполнения", type(error).__name__, file=sys.stderr)
        if getattr(error, "status_code", None):
            print("Код ответа", error.status_code, file=sys.stderr)
        sys.exit(1)

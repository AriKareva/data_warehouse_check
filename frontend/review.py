import json
from functools import partial

from nicegui import ui

from api_client import ApiError, action
from theme import area, field, select


STEPS = {
    "requirements": "Проверьте требования к витрине",
    "sources": "Уточните расположение исходных витрин",
    "clarify_sql": "Уточните правила расчёта",
    "preflight_issue": "Как исправить SQL после предварительной проверки",
    "review_sql": "Разрешить чтение данных для проверки SQL",
    "create_sandbox": "Подтвердите создание тестовой таблицы",
    "cube_metadata": "Проверьте состав кубов",
    "coverage": "Укажите SQL для контрольных срезов",
    "test_queries": "Разрешить выполнение контрольных запросов",
    "diagnostic_input": "Передать расхождения и SQL в YandexGPT для диагностики",
    "diagnostic_queries": "Выполнить диагностические запросы",
    "revision": "Подготовить исправленную версию SQL",
    "share_evidence": "Выберите наблюдения для передачи в YandexGPT",
}


def names(text):
    return [v.strip() for v in text.split(",") if v.strip()]


def raw(value):
    ui.label(value).classes("raw")


def as_dict(text):
    try:
        data = json.loads(text.strip() or "{}")
    except ValueError as error:
        raise ApiError("Проверьте формат JSON") from error
    if not isinstance(data, dict):
        raise ApiError("Ожидается объект JSON")
    return data


def line(text):
    if text:
        ui.label(str(text)).classes("whitespace-pre-wrap break-words w-full leading-relaxed")


def section(title, items):
    if items:
        ui.label(title).classes("font-medium text-primary mt-2")
        for item in items:
            line("• " + str(item))


def key_text(key):
    return ", ".join(f"{k}: {v}" for k, v in key.items()) or "Общий итог"


def requirements_message(data, questions=True):
    check = data.get("checklist") or {}
    if data.get("scenario"):
        line({"S1": "В ТЗ есть основной SQL и контрольный семпл.",
              "S2": "В ТЗ есть контрольный семпл, но нет полного SQL для сборки.",
              "S3": "В ТЗ есть основной SQL, но я не нашёл контрольный семпл.",
              "S4": "Я не нашёл в ТЗ полного SQL и контрольного семпла."}.get(data["scenario"]))
    if check.get("primary_sql_id"):
        line("Основной запрос: " + check["primary_sql_id"])
    if check.get("sample_ids"):
        line("Данные для сверки: " + ", ".join(check["sample_ids"]))
    line(check.get("methodology"))
    section("Показатели и формулы", check.get("metrics_and_formulas"))
    section("Фундаментальные витрины", check.get("sources"))
    section("Ограничения расчёта", check.get("constraints"))
    if check.get("output_columns"):
        line("Колонки результата: " + ", ".join(check["output_columns"]))
    if check.get("mo_fields"):
        line("Поля медицинских организаций: " + ", ".join(check["mo_fields"]))
    if questions:
        section("Что нужно уточнить", check.get("questions"))


def findings(items):
    for item in items:
        if item.get("script"):
            location = item["script"]
            if item.get("line_from"):
                location += f', строки {item["line_from"]}–{item["line_to"]}'
            line(location)
        line("Возможная причина: " + item["reason"])
        if item.get("recommendation"):
            line("Рекомендация: " + item["recommendation"])


def differences(rows):
    for row in rows:
        line(f'{row["metric"]} · {key_text(row["key"])}\n'
             f'Ожидалось {row["expected"]}, получено {row["actual"]}')


def answer_message(data):
    if data.get("reply"):
        line(data["reply"])
        return
    if data.get("scenario"):
        requirements_message(data)
        return
    report = data.get("report") or {}
    target = data.get("target")
    if report:
        rows = report.get("differences", [])
        count = sum(report.get("counts", {}).values()) or len(rows)
        if count:
            line(f"При сверке обнаружены расхождения: {count}.")
        elif report.get("unverified") or not report.get("passed"):
            line("Проверка завершена не полностью. Подтвердить совпадение всех данных пока нельзя.")
        else:
            line("Данные совпали по всем выполненным проверкам.")
        if target:
            line("Проверяемая витрина: " + target)
        line(f'Пройдено проверок: {len(report.get("passed", []))}.')
        differences(rows[:3])
        if count > 3:
            line("В сообщении показаны первые примеры. Остальные доступные примеры есть в деталях сверки.")
        section("Не удалось проверить", report.get("unverified"))
        diagnosis = (data.get("diagnosis") or {}).get("result") or {}
        findings(diagnosis.get("findings", []))
    elif data.get("status") == "planned":
        line("Я подготовил SQL. Таблица не создана, для записи нужен профиль тестовой среды.")
    elif data.get("status") == "built":
        line("Создана тестовая витрина: " + (target or "fin_sandbox"))
    elif not data.get("message"):
        line("Задача завершена без отчёта о сверке.")
    if data.get("status") != "planned":
        line(data.get("message"))


def show_sql(title, sql):
    if sql:
        with ui.expansion(title, icon="code"):
            raw(sql)
            ui.button("Скачать SQL", icon="download",
                      on_click=lambda: ui.download(sql.encode(), "mart.sql")).props("flat")


def results(data):
    source = data.get("primary_sql") or (data.get("task") or {}).get("primary_sql")
    sql = (data.get("draft") or {}).get("sql")
    show_sql("SQL витрины", sql)
    if source != sql:
        show_sql("Исходный SQL", source)
    for index, fragment in enumerate(data.get("fragments", []), 1):
        show_sql(f"Фрагмент SQL {index}", fragment)
    check = data.get("checklist") or {}
    if check.get("checklist"):
        with ui.expansion("Требования"):
            requirements_message(check)
    section("Другие версии запроса", check.get("alternative_ids"))
    section("Обязательные фрагменты", check.get("fragment_ids"))
    for original, physical in (data.get("resolved") or {}).get("mapping", {}).items():
        line(f"{original} → {physical}")
    for name, query in (data.get("cubes") or {}).get("queries", {}).items():
        show_sql(f"Куб {name}", query)
    for i, version in enumerate(data.get("versions", []), 1):
        show_sql(f"Версия {i}", version.get("sql"))
    report = data.get("report") or {}
    section("Проверки пройдены", report.get("passed"))
    section("Не проверено", report.get("unverified"))
    for name, count in report.get("counts", {}).items():
        line(f"{name}, расхождений: {count}")
    rows = [{"id": i, **item, "key": key_text(item["key"])}
            for i, item in enumerate(report.get("differences", []))]
    if rows:
        labels = {"level": "Уровень", "key": "Ключ", "metric": "Показатель",
                  "expected": "Ожидалось", "actual": "Получено"}
        columns = [dict(name=k, label=v, field=k, align="left") for k, v in labels.items()]
        ui.table(columns=columns, rows=rows, row_key="id", pagination=10).props("dense flat")
    if data.get("scenario") and not source and not data.get("fragments"):
        requirements_message(data)


def step_details(event):
    step = event["step"]
    if event.get("profile"):
        line("Подключение: " + event["profile"])
    if step == "requirements" and event.get("checklist"):
        requirements_message(event["checklist"], questions=False)
    elif step in {"review_sql", "preflight_issue"}:
        raw(event["draft"]["sql"])
    elif step == "create_sandbox":
        plan = event["plan"]
        line(f'Подключение: {plan["profile"]}, строк: {plan["row_count"]}')
        raw(plan["ddl"])
    elif step == "test_queries":
        for job in event["plan"]["jobs"]:
            line(job["label"])
            show_sql("Эталонный запрос", job.get("expected"))
            show_sql("Проверяемый запрос", job.get("actual"))
        for name, value in event.get("tolerances", {}).items():
            line(f"Допуск для {name}: {value}")
        section("Не будут проверены", event["plan"].get("unverified"))
    elif step == "diagnostic_queries":
        for probe in event["probes"]:
            line(probe["profile"] + " · " + probe["label"])
            raw(probe["sql"])
    elif step == "diagnostic_input":
        differences(event["differences"])
    elif step == "revision":
        findings(event["findings"])
        show_sql("Текущая версия SQL", event.get("best_sql"))
    elif step == "share_evidence":
        for uid, text in event["evidence"]["observations"].items():
            line(f"{uid}: {text}")
    elif step == "sources":
        matrix = event.get("matrix") or {}
        section("Искомые таблицы", list(event.get("required", {})))
        section("Нужно уточнить", matrix.get("questions"))
        for name, table in matrix.get("mapping", {}).items():
            line(f"{name} → {table}")
    elif step == "coverage":
        line("Витрина: " + event["target"])
        for item in event["assertions"]:
            line(item["rule"])
    elif step == "cube_metadata":
        section("Пропуски в проверке", event["cubes"].get("unverified"))
        for name, query in event["cubes"].get("queries", {}).items():
            show_sql(f"Куб {name}", query)


def task_fields(proposed, files):
    inputs = {}
    for key, label in (("methodology", "Методология"), ("primary_sql", "Исходный SQL"),
                       ("product", "Продуктовая витрина со схемой"), ("output", "Выходные колонки"),
                       ("dimensions", "Измерения"), ("metrics", "Показатели")):
        value = proposed.get(key, "")
        if isinstance(value, list):
            value = ", ".join(value)
        inputs[key] = area(label, value) if key in ("methodology", "primary_sql") else field(label, value)
    no_sample = ui.checkbox("Подтверждаю отсутствие семпла", value=proposed["no_sample_confirmed"])
    with ui.expansion("Добавить контрольный семпл", icon="table_view"):
        book = select("Книга проекта", files, proposed.get("file") or None)
        location = field("Диапазон с заголовком, Сверка!A1:C20")
        keys = field("Ключи через запятую")
        metrics = field("Метрики через запятую")
        sql = area("SQL для сверки", "SELECT * FROM {product}")
        rename = field("Переименование полей в JSON", "{}")
        full = ui.checkbox("Семпл содержит весь срез")

    def collect():
        changes = {}
        for key, widget in inputs.items():
            value = widget.value.strip()
            if isinstance(proposed.get(key), list):
                value = names(value)
            if value != proposed.get(key):
                changes[key] = value
        samples = list(proposed.get("samples", []))
        if location.value.strip():
            measures = names(metrics.value) or names(inputs["metrics"].value)
            if not book.value or not measures:
                raise ApiError("Укажите книгу и метрики семпла")
            samples.append(dict(file=book.value, location=location.value.strip(), metrics=measures,
                                keys=names(keys.value) or names(inputs["dimensions"].value),
                                actual_sql=sql.value.strip(), rename=as_dict(rename.value), partial=not full.value))
            changes["samples"] = samples
        if no_sample.value and samples:
            raise ApiError("Для указанного семпла снимите отметку об отсутствии данных")
        changes["no_sample_confirmed"] = no_sample.value
        return changes
    return collect


def review(event, files, resume):
    step = event["step"]
    ui.label(STEPS.get(step, "Неизвестный этап")).classes("text-lg font-medium")
    for question in event.get("questions", []):
        ui.label(str(question))
    for key in ("message", "reason"):
        if event.get(key):
            ui.label(str(event[key])).classes("muted")
    if step not in STEPS:
        line("Для этого этапа пока нет формы ответа")
        return
    step_details(event)
    extra = None
    columns = {}
    if step == "requirements":
        with ui.expansion("Проверить и изменить параметры ТЗ", icon="tune",
                          value=bool(event.get("questions"))):
            collect = task_fields(event["proposed"], files)
    elif step == "sources":
        profile = select("Подключение", event["profiles"])
        tables = field("Дополнительные ФВ со схемами через запятую")
        with ui.expansion("Указать соответствие таблиц"):
            mapping = area("Соответствие исходных и физических таблиц в JSON", "{}")
    elif step == "clarify_sql":
        method = area("Уточнённая методология")
    elif step == "preflight_issue":
        instruction = area("Инструкция для исправления SQL")
    elif step == "create_sandbox":
        ui.label(event["plan"]["target"]).classes("text-primary font-mono")
        confirm = field("Введите точное имя таблицы")
    elif step == "cube_metadata":
        for uid in event["missing_columns"]:
            columns[uid] = field(f"Колонки куба {uid} через запятую")
    elif step == "coverage":
        ui.label("Пустые срезы останутся непроверенными").classes("muted")
        for label in event["pending"]:
            columns[label] = area(str(label))
    elif step == "share_evidence":
        ids = select("ID наблюдений", list(event["evidence"]["observations"]), [], multiple=True)
    if step in {"requirements", "sources", "clarify_sql", "preflight_issue", "cube_metadata"}:
        with ui.expansion("Дополнительные параметры"):
            extra = area("Изменения полей задачи в JSON", "{}")

    @action
    async def submit(choice):
        answer = {"approve": choice == "yes"}
        target = None
        if extra is not None:
            changes = as_dict(extra.value)
            answer["changes"] = changes
        if step == "requirements":
            changes.update(collect())
        elif step == "sources":
            if profile.value:
                changes["profile"] = profile.value
            if as_dict(mapping.value):
                changes["local_mapping"] = as_dict(mapping.value)
            answer["tables"] = tables.value.strip()
        elif step == "clarify_sql" and method.value.strip():
            changes["methodology"] = method.value.strip()
        elif step == "preflight_issue":
            answer["instruction"] = instruction.value.strip()
        elif step == "create_sandbox":
            target = confirm.value
            if target != event["plan"]["target"]:
                raise ApiError("Имя таблицы не совпадает")
        elif step == "cube_metadata":
            answer["retry"] = choice == "retry"
            for uid, widget in columns.items():
                if widget.value.strip():
                    changes.setdefault("cube_columns", {})[uid] = names(widget.value)
        elif step == "coverage":
            answer["coverage"] = {k: v.value.replace("{product}", event["target"])
                                  for k, v in columns.items() if v.value.strip()}
        elif step == "share_evidence":
            answer["ids"] = ids.value if choice == "yes" else []
            if choice == "yes" and not ids.value:
                raise ApiError("Выберите наблюдения")
        await resume(answer, target)

    labels = {"create_sandbox": "Создать таблицу", "test_queries": "Выполнить проверки",
              "review_sql": "Разрешить проверку", "share_evidence": "Передать выбранное",
              "cube_metadata": "Продолжить с возможными пропусками"}
    with ui.row():
        ui.button(labels.get(step, "Подтвердить"), on_click=partial(submit, "yes")).props("unelevated")
        if step == "cube_metadata":
            ui.button("Повторить поиск", on_click=partial(submit, "retry")).props("outline")
        if step in {"revision", "diagnostic_input", "diagnostic_queries", "share_evidence"}:
            ui.button("Отказаться", on_click=partial(submit, "no")).props("flat")

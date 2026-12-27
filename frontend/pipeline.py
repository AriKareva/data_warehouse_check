import csv
from io import BytesIO, StringIO

from nicegui import ui
from openpyxl import Workbook
from openpyxl.cell import WriteOnlyCell
from openpyxl.utils import get_column_letter

from api_client import ApiError
from review import line, raw


def csv_book(content):
    try:
        text = content.decode("utf-8-sig")
        dialect = csv.Sniffer().sniff(text[:8192], delimiters=";,\t")
    except (UnicodeError, csv.Error) as error:
        raise ApiError("Нужен CSV в UTF-8 с разделителем запятая, точка с запятой или табуляция") from error
    book = Workbook(write_only=True)
    sheet = book.create_sheet("Выгрузка")
    count = width = 0
    for values in csv.reader(StringIO(text), dialect):
        if not values:
            continue
        width = width or len(values)
        if len(values) != width or width > 512 or count > 150000 or any(len(v) > 32767 for v in values):
            raise ApiError("Проверьте ширину CSV и лимит в 150000 строк")
        cells = []
        for value in values:
            cell = WriteOnlyCell(sheet, value=value)
            cell.data_type = "s"
            cells.append(cell)
        sheet.append(cells)
        count += 1
    if count < 2:
        raise ApiError("В CSV нужны заголовки и данные")
    stream = BytesIO()
    book.save(stream)
    return stream.getvalue(), f"Выгрузка!A1:{get_column_letter(width)}{count}"


LABELS = {
    "product_formula": "Расчёт продуктовой витрины", "control_formula": "Расчёт эталона",
    "observed": "Подтверждённые факты", "delta_totals": "Разница контрольных сумм",
    "kind": "Тип расхождения", "key": "Ключ", "metric": "Показатель",
    "expected": "Эталон", "actual": "Витрина", "level": "Уровень",
    "methodology": "Методология", "output": "Результат", "metrics": "Показатели", "dimensions": "Ключ",
    "required": "Требуемые источники", "tables": "Таблицы", "mapping": "Сопоставление источников",
    "target": "Целевая таблица", "scope": "Период", "task": "Задача", "label": "Проверка",
    "location": "Диапазон", "expected_rows": "Строк в эталоне", "actual_rows": "Строк в ПВ",
    "expected_totals": "Суммы по эталону", "actual_totals": "Суммы по ПВ", "count": "Нарушений",
    "outcome": "Статус", "actual_sql": "SQL проверки ПВ", "expected_sql": "Контрольный SQL",
    "questions": "Вопросы", "columns": "Схема", "row_count": "Число строк", "totals": "Суммы",
    "unverified": "Не проверено", "passed": "Пройдено", "counts": "Количество нарушений",
    "differences": "Примеры расхождений", "sql": "SQL", "sources": "Источники", "profile": "Подключение",
    "reason": "Возможная причина", "recommendation": "Рекомендация", "evidence": "Основание",
    "rule": "Проверяемое правило", "transformations": "Изменения", "primary_sql": "Первичный SQL",
    "error": "Ошибка", "message": "Сообщение", "examples": "Примеры", "violations": "Примеры нарушений",
    "keys": "Ключи", "tolerances": "Допуски", "partial": "Только ключи семпла", "plan": "План",
}


def readable(data):
    if isinstance(data, dict):
        for key, value in data.items():
            if value is None or value == "" or value == [] or value == {} or key == "path":
                continue
            label = LABELS.get(key, key)
            if isinstance(value, (dict, list)):
                ui.label(label).classes("text-primary font-medium")
                with ui.column().classes("w-full pl-3 gap-1"):
                    readable(value)
            elif isinstance(value, str) and (key.endswith("sql") or key in {"ddl", "baseline", "original_calculation", "plan"}):
                ui.label(label).classes("font-medium")
                raw(value)
            else:
                if isinstance(value, bool):
                    value = "Да" if value else "Нет"
                line(f"{label}: {value}")
    elif isinstance(data, list):
        for i, value in enumerate(data):
            if i and isinstance(value, dict):
                ui.separator()
            readable(value)
    else:
        line(str(data))

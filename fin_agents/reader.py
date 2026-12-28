import ast
import io
import re
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from docx import Document
from openpyxl import load_workbook

from .sql import is_query


SUFFIXES = {".sql", ".py", ".txt", ".md", ".xlsx", ".docx"}
MAX_SIZE = 20 * 1024 * 1024
MAX_UNPACKED = 300 * 1024 * 1024


def read_text(body):
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return body.decode("cp1251", errors="replace")


def read_python(text):
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        return ""
    queries = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            if re.search(r"\b(select|insert\s+into)\b", node.value, re.I):
                queries.append(node.value.strip().rstrip(";"))
    return ";\n".join(queries)


def read_xlsx(body):
    book = load_workbook(io.BytesIO(body), read_only=True, keep_links=False)
    parts = []
    try:
        for sheet in book.worksheets:
            parts.append(f"Лист {sheet.title}")
            for row in sheet.iter_rows(values_only=True):
                cells = [str(value).strip() for value in row if value is not None]
                if cells:
                    parts.append(" | ".join(cells))
    finally:
        book.close()
    return "\n".join(parts)


def read_docx(body):
    document = Document(io.BytesIO(body))
    parts = [paragraph.text for paragraph in document.paragraphs]
    for table in document.tables:
        for row in table.rows:
            parts.append(" | ".join(cell.text.strip() for cell in row.cells))
    return "\n".join(parts)


def read_file(name, body):
    suffix = Path(name).suffix.lower()
    if suffix not in SUFFIXES:
        raise ValueError("Поддерживаются файлы SQL, PY, TXT, MD, XLSX и DOCX")
    if len(body) > MAX_SIZE:
        raise ValueError("Размер файла превышает 20 МБ")
    if suffix in (".xlsx", ".docx"):
        try:
            with ZipFile(io.BytesIO(body)) as archive:
                if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED:
                    raise ValueError("Слишком большой объем данных в файле")
            text = read_xlsx(body) if suffix == ".xlsx" else read_docx(body)
        except (BadZipFile, KeyError, SyntaxError) as error:
            raise ValueError(f"Не удалось прочитать файл {name}") from error
    else:
        text = read_text(body)
    if suffix == ".py":
        text = read_python(text)
    text = text.replace("\x00", "").strip()
    if not text:
        raise ValueError(f"В файле {name} нет подходящего текста")
    return {"name": Path(name).name, "kind": kind_of(suffix, text), "text": text}


def kind_of(suffix, text):
    if suffix in (".sql", ".py"):
        return "sql"
    if suffix in (".txt", ".md"):
        if is_query(text) or re.match(r"\s*(insert\s+into|create\s)", text, re.I):
            return "sql"
    return "spec"

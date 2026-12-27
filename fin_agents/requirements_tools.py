import re
from dataclasses import dataclass, field
from pathlib import Path

from openpyxl import load_workbook
from openpyxl.utils import get_column_letter, range_boundaries
from sqlglot import exp
from sqlglot.optimizer.scope import traverse_scope

from . import requirements_agent as agent
from .core import Dialect, LLM
from .sql import full_name, query, sources


SQL_START = re.compile(
    r"^\s*(?:with\b|select\b|(?:left\s+|inner\s+)?join\b|where\b|case\s+when\b|"
    r"from\s+\w+\.|(?:sumIf|countIf|sum|avg|count)\s*\()",
    re.I,
)
SQL_LINE = re.compile(
    r"^\s*(?:select|with|from|where|group\s+by|order\s+by|union|having|"
    r"limit|join|left|right|full|inner|cross|and|or|as|when|then|else|end)\b",
    re.I,
)


@dataclass
class SQLInfo:
    tables: dict[str, list[str]]
    output: list[str]
    ctes: list[str]
    unresolved: list[str]


def inspect_sql(sql: str, dialect: Dialect = "clickhouse") -> SQLInfo:
    tree = query(sql, dialect)
    fields = {name: set() for name in sources(sql, dialect)}
    unresolved = set()
    for scope in traverse_scope(tree):
        physical = {}
        for alias, table in scope.sources.items():
            if isinstance(table, exp.Table) and full_name(table) in fields:
                physical[alias] = full_name(table)
        for column in scope.columns:
            name = physical.get(column.table)
            if not column.table and len(scope.selected_sources) == 1 and len(physical) == 1:
                name = next(iter(physical.values()))
            if name and not column.is_star:
                fields[name].add(column.name)
            elif not column.table and physical:
                unresolved.add(column.sql())
        if scope.expression.is_star and physical:
            unresolved.add("*")
    return SQLInfo(
        tables={name: sorted(cols) for name, cols in fields.items()},
        output=list(tree.named_selects),
        ctes=[cte.alias_or_name for cte in tree.find_all(exp.CTE)],
        unresolved=sorted(unresolved),
    )


def _address(sheet, top, bottom, left, right):
    return f"{sheet}!{get_column_letter(left)}{top}:{get_column_letter(right)}{bottom}"


def _sql_blocks(sheet, column, lines):
    blocks = []
    start = None
    body = []
    for row, text in lines:
        stripped = text.strip()
        if start is None:
            if not SQL_START.match(stripped) and not SQL_LINE.match(stripped) and not stripped.startswith(("--", "/*")):
                blocks.append(agent.Block(
                    location=_address(sheet, row, row, column, column),
                    kind="text", content=stripped,
                ))
                continue
            start = row
        while start + len(body) < row:
            body.append("")
        body.append(text)
        if stripped.endswith(";"):
            blocks.append(agent.Block(
                location=_address(sheet, start, row, column, column),
                kind="sql", content="\n".join(body),
            ))
            body = []
            start = None
    if body:
        blocks.append(agent.Block(
            location=_address(sheet, start, lines[-1][0], column, column),
            kind="sql", content="\n".join(body),
        ))
    return blocks


@dataclass
class _Region:
    top: int
    left: int
    right: int
    bottom: int = 0
    preview: list[str] = field(default_factory=list)
    formulas: list[str] = field(default_factory=list)
    lines: list[tuple[int, str]] = field(default_factory=list)
    numeric: bool = False

    def append(self, row, cells):
        self.bottom = row
        row_text = []
        for cell in cells:
            value = str(cell.value)
            if cell.data_type == "f" and len(self.formulas) < 12:
                self.formulas.append(f"{cell.coordinate} {value}")
            if cell.data_type in {"n", "d", "b"}:
                self.numeric = True
            if len(self.preview) < 12:
                row_text.append(f"{cell.coordinate} {value[:500]}")
            if self.left == self.right and not self.numeric:
                self.lines.append((row, value))
        if row_text:
            self.preview.append(" | ".join(row_text))

    def blocks(self, sheet, sql_sheet):
        address = _address(sheet, self.top, self.bottom, self.left, self.right)
        if self.lines and not self.numeric and not self.formulas:
            first = self.lines[0][1]
            sql = any(SQL_START.match(text) for _, text in self.lines[:6])
            if not sql:
                sql = any(re.match(r"^\s*(select|with)\b", text, re.I) for _, text in self.lines)
            if sql or (sql_sheet and SQL_LINE.match(first)):
                return _sql_blocks(sheet, self.left, self.lines)
            text = "\n".join(f"{row}: {value}" for row, value in self.lines)
            return [agent.Block(location=address, kind="text", content=text)]
        if self.left == self.right and self.formulas:
            return [agent.Block(location=address, kind="formula", content="\n".join(self.formulas))]
        length = self.bottom - self.top + 1
        if length == 1 and not self.numeric and not self.formulas:
            return [agent.Block(location=address, kind="text", content=self.preview[0])]
        summary = [f"Строк в области {length}", *self.preview[:1]]
        if length <= 12 and not self.numeric:
            summary.extend(self.preview[1:])
        if self.formulas:
            summary.extend(self.formulas)
        return [agent.Block(location=address, kind="table", content="\n".join(summary))]


def _groups(row):
    group = []
    for cell in row:
        if cell.value is None or not str(cell.value).strip():
            continue
        if group and cell.column > group[-1].column + 1:
            yield group
            group = []
        group.append(cell)
    if group:
        yield group


def _sheet_blocks(sheet):
    active = []
    sql_sheet = "sql" in sheet.title.casefold()
    for number, row in enumerate(sheet.iter_rows(), 1):
        groups = list(_groups(row))
        for group in groups:
            first = group[0]
            if len(group) == 1 and re.match(r"^\s*(select|with)\b", str(first.value), re.I):
                for region in list(active):
                    if region.left == region.right == first.column and region.lines:
                        if not any(SQL_START.match(text) for _, text in region.lines):
                            yield from region.blocks(sheet.title, sql_sheet)
                            active.remove(region)
        next_active = []
        for region in active:
            matches = []
            for group in groups:
                if group[0].column >= region.left and group[-1].column <= region.right:
                    matches.extend(group)
            if matches:
                region.append(number, matches)
                next_active.append(region)
                groups = [g for g in groups if g[0].column < region.left or g[-1].column > region.right]
            elif (not groups and region.left == region.right and region.lines
                  and (sql_sheet or SQL_START.match(region.lines[0][1]))
                  and not region.lines[-1][1].strip().endswith(";")
                  and number - region.bottom <= 12):
                next_active.append(region)
            else:
                yield from region.blocks(sheet.title, sql_sheet)
        for group in groups:
            region = _Region(number, group[0].column, group[-1].column)
            region.append(number, group)
            next_active.append(region)
        active = next_active
    for region in active:
        yield from region.blocks(sheet.title, sql_sheet)


def parse_xlsx(path: str | Path, sheets: list[str] | None = None) -> list[agent.Block]:
    book = load_workbook(path, read_only=True, data_only=False, keep_links=False)
    try:
        blocks = []
        for name in sheets if sheets is not None else book.sheetnames:
            if name not in book.sheetnames:
                raise ValueError(f"Не найден лист {name}")
            blocks.extend(_sheet_blocks(book[name]))
        return blocks
    finally:
        book.close()


def sample_rows(path: str | Path, location: str):
    sheet, address = location.rsplit("!", 1)
    left, top, right, bottom = range_boundaries(address)
    if not all((left, top, right, bottom)):
        raise ValueError("Нужен точный диапазон семпла")
    book = load_workbook(path, read_only=True, data_only=True, keep_links=False)
    try:
        yield from book[sheet].iter_rows(
            min_row=top, max_row=bottom, min_col=left, max_col=right, values_only=True
        )
    finally:
        book.close()


def analyze_requirements(
    task: str,
    path: str | Path | None = None,
    sheets: list[str] | None = None,
    extra_blocks: list[agent.Block] | None = None,
    dialect: Dialect = "clickhouse",
    no_sample_confirmed: bool = False,
    llm: LLM | None = None,
    max_chars: int = 60000,
) -> agent.Result:
    blocks = parse_xlsx(path, sheets) if path else []
    blocks.extend(extra_blocks or [])
    if not blocks:
        raise ValueError("Пришлите ТЗ или выберите заполненные листы")
    if sum(len(b.content) + len(b.location) for b in blocks) > max_chars:
        raise ValueError("Выберите листы одной задачи, объём входных данных превышен")
    request = agent.Request(task=task, blocks=blocks, dialect=dialect,
                            no_sample_confirmed=no_sample_confirmed)
    return agent.run(request, llm)

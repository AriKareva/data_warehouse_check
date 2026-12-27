import argparse
import json
import os
import sqlite3
import sys
from contextlib import ExitStack, closing, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

os.environ["LANGSMITH_TRACING"] = "false"
os.environ["LANGCHAIN_TRACING_V2"] = "false"

from openpyxl import Workbook

from fin_agents import diagnostic_tools as diagnostics
from fin_agents import source_analysis_agent as source
from fin_agents import source_analysis_tools as catalog
from fin_agents import sql_developer_tools as developer
from fin_agents import test_generator_tools as validation
from fin_agents.workflow import FinancialWorkflow, Reference, Task


CASES = {
    "s1": "Первичный SQL и сверка с XLSX",
    "s2": "Генерация по формуле и сверка с XLSX",
    "s3": "Первичный SQL без семпла",
    "s4": "Только методология без SQL и семпла",
    "cube": "Аудит, удвоение доходов в кубе",
    "cancel": "Отмена создания тестовой таблицы",
    "access": "Выбор сервера при отказе в доступе на GP",
    "empty": "Пустой срез не должен пройти логическую проверку",
}
SOURCE = "fin_sb.revenue"
LOCAL = "fins.fin_sb__revenue"
PRODUCT = "fins.income"
RULE = "Доход МО равен сумме summ по uin, одна строка на МО"
SQL = "SELECT uin, sum(summ) AS income FROM fin_sb.revenue GROUP BY uin"
LOCAL_SQL = SQL.replace(SOURCE, LOCAL)


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def offline_password():
    raise RuntimeError("Внешние подключения в демонстрации запрещены")


class LocalModel:
    def ask(self, task, data, schema):
        name = schema.__name__
        if name == "Checklist":
            blocks = data["blocks"]
            sql = [b["location"] for b in blocks if b["kind"] == "sql"]
            samples = [b["location"] for b in blocks if b["kind"] == "table"]
            return schema(
                primary_sql_id=sql[0] if sql else "",
                fragment_ids=[],
                alternative_ids=[],
                sample_ids=samples,
                sources=[SOURCE],
                methodology=RULE,
                metrics_and_formulas=["income = sum(summ)"],
                output_columns=[],
                mo_fields=["uin"],
                constraints=[],
                questions=[],
            )
        if name == "Analysis":
            return schema(
                field_mapping=["summ → income"],
                grain="uin",
                join_checks=[],
                questions=[],
            )
        if name == "Draft":
            return schema(
                sql=LOCAL_SQL, transformations=["Суммирование по МО"], questions=[]
            )
        if name == "Rules":
            return schema(
                assertions=[
                    {
                        "rule": "Каждая МО встречается один раз",
                        "level": "product",
                        "evidence": RULE,
                    }
                ],
                questions=[],
            )
        if name == "Check":
            table = next(iter(data["columns"]))
            return schema(
                sql=f"SELECT uin FROM {table} GROUP BY uin HAVING count(*) > 1",
                blocked_reason="",
            )
        if name == "Pair":
            left = next(iter(data["left"]))
            right = next(iter(data["right"]))
            expected = LOCAL_SQL if left == LOCAL else f"SELECT uin, income FROM {left}"
            return schema(
                expected_sql=expected,
                actual_sql=f"SELECT uin, income FROM {right}",
                keys=["uin"],
                metrics=["income"],
                blocked_reason="",
            )
        if name == "Finding":
            script = next(k for k in data["scripts"] if k.startswith("cube_result."))
            return schema(
                reason="В SQL куба сумма умножена на два",
                script=script,
                line_from=1,
                line_to=len(data["scripts"][script]),
                evidence_ids=[],
                diagnostic_sql=[],
                recommendation="Убрать множитель из SQL куба",
                requires_approval=True,
            )
        raise ValueError(f"Нет локального ответа для {name}")


class LocalDatabase:
    def __init__(self, case):
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.host = "offline"
        self.database = "fins"
        self.writes = 0
        self.db.executescript("""
            ATTACH DATABASE ':memory:' AS fins;
            ATTACH DATABASE ':memory:' AS fin_sandbox;
            CREATE TABLE fins.fin_sb__revenue (uin INTEGER, summ INTEGER);
            INSERT INTO fins.fin_sb__revenue VALUES (101,100),(101,50),(102,80);
            CREATE TABLE fins.income AS SELECT uin, SUM(summ) AS income
                FROM fins.fin_sb__revenue GROUP BY uin;
            CREATE TABLE fins.cubes (id TEXT, body TEXT);
        """)
        expression = "income * 2" if case == "cube" else "income"
        cube = f"SELECT uin, {expression} AS income FROM {PRODUCT}"
        self.db.execute("INSERT INTO fins.cubes VALUES (?, ?)", ("demo", cube))
        if case == "empty":
            self.db.execute("DELETE FROM fins.income")

    def query(self, sql, settings=None):
        cursor = self.db.execute(sql)
        return SimpleNamespace(
            column_names=[c[0] for c in cursor.description],
            result_rows=cursor.fetchall(),
        )

    def connect(self, profile):
        require(profile.host == "offline", "Разрешена только локальная база")
        return nullcontext(self)

    def command(self, sql, settings=None):
        require(
            sql.startswith("CREATE TABLE `fin_sandbox`."), "Неожиданная команда записи"
        )
        self.db.execute(sql.replace(" ENGINE = MergeTree ORDER BY tuple()", ""))
        self.writes += 1

    def inventory(self, profiles, required, local_names=None):
        servers = []
        for profile in profiles:
            tables = []
            for original in required:
                local = (
                    original
                    if original in (local_names or [])
                    else "fins." + original.replace(".", "__")
                )
                schema, name = local.split(".")
                if schema not in {"fins", "fin_sandbox"}:
                    continue
                rows = self.db.execute(
                    f"PRAGMA {schema}.table_info('{name}')"
                ).fetchall()
                if rows:
                    access = "denied" if profile.name == "GP" else "readable"
                    tables.append(
                        source.Table(
                            name=local,
                            columns={r[1]: r[2] for r in rows},
                            access=access,
                        )
                    )
            servers.append(
                source.Server(
                    profile=profile.name, dialect=profile.dialect, tables=tables
                )
            )
        return catalog.Inventory(servers=servers)

    def close(self):
        self.db.close()


def make_task(case, path):
    audit = case in {"cube", "empty"}
    has_sql = case not in {"s2", "s4"}
    sample = case in {"s1", "s2"}
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Методика"
    sheet.append([RULE])
    if has_sql:
        workbook.create_sheet("SQL").append([SQL])
    if sample:
        sheet = workbook.create_sheet("Сверка")
        for row in [("uin", "income"), (101, 150), (102, 80)]:
            sheet.append(row)
    workbook.save(path)
    workbook.close()
    return Task(
        mode="audit" if audit else "develop_and_test",
        task="Доходы медицинских организаций",
        file="demo",
        product=PRODUCT,
        profile="" if case == "access" else "CH",
        validation="logical" if case == "empty" else "both",
        primary_sql=SQL if audit else "",
        required={SOURCE: ["uin", "summ"]},
        no_sample_confirmed=not sample,
        dimensions=["uin"],
        metrics=["income"],
        cube_columns={"demo": ["uin", "income"]},
        samples=[
            Reference(
                file="demo",
                location="Сверка!A1:B3",
                actual_sql="SELECT uin, income FROM {product}",
                keys=["uin"],
                metrics=["income"],
                partial=False,
            )
        ]
        if sample
        else [],
    )


def answer(case, event):
    step = event["step"]
    if step == "requirements":
        scenario = event["checklist"]["scenario"]
        if case.startswith("s"):
            require(scenario.lower() == case, f"Выбран неожиданный сценарий {scenario}")
        print("  Сценарий", scenario)
        return {"approve": True}
    if step == "sources" and case == "access":
        matrix = event["matrix"]["matrix"]
        require(
            any(r["profile"] == "GP" and r["status"] == "denied" for r in matrix),
            "Не обнаружен отказ в доступе",
        )
        print("  GP недоступен, выбран CH")
        return {"changes": {"profile": "CH"}}
    if step == "coverage":
        return {"coverage": {"L1": f"SELECT uin FROM {event['target']}"}}
    if step == "create_sandbox" and case == "cancel":
        return {"cancel": True}
    if step in {"review_sql", "create_sandbox", "test_queries", "diagnostic_input"}:
        return {"approve": True}
    raise AssertionError(f"Неожиданный шаг {step}")


def verify(case, result, db, steps):
    expected = {"cube": "report", "empty": "incomplete", "cancel": "cancelled"}.get(
        case, "passed"
    )
    require(
        result["status"] == expected,
        f"Ожидалось {expected}, получено {result['status']}",
    )
    writes = 0 if case in {"cube", "empty", "cancel"} else 1
    require(db.writes == writes, "Неожиданное число созданных таблиц")
    if case == "cancel":
        require("test_queries" not in steps, "Проверка запущена после отмены")
        return
    report = result["report"]
    if case == "access":
        require("sources" in steps, "Отсутствовал выбор сервера")
    if case == "empty":
        require(
            not report["passed"] and report["unverified"],
            "Пустая выборка принята за успех",
        )
    elif case == "cube":
        errors = report["differences"]
        require(
            len(errors) == 4 and all("куб demo" in d["level"] for d in errors),
            "Ошибка должна быть только в двух сверках куба",
        )
        require(
            all(int(d["actual"]) == 2 * int(d["expected"]) for d in errors),
            "Суммы не соответствуют сценарию",
        )
        require(
            result["diagnosis"]["result"]["action"] == "report",
            "Аудит предложил запись",
        )
    else:
        require(
            len(report["passed"]) == (6 if case in {"s1", "s2"} else 5),
            "Не все проверки выполнены",
        )
        require(
            not report["unverified"] and not report["differences"], "Найдены нарушения"
        )
        if case in {"s1", "s2"}:
            require(
                any(name.startswith("XLSX") for name in report["passed"]),
                "Не проверен XLSX",
            )
    print("  Пройдено проверок", len(report["passed"]))
    for note in report["unverified"]:
        print("  Не проверено", note)
    for diff in report["differences"]:
        print(
            " ",
            diff["level"],
            diff["key"],
            "ожидалось",
            diff["expected"],
            "получено",
            diff["actual"],
        )


def run_case(case, verbose):
    print(f"\n{case}  {CASES[case]}")
    with ExitStack() as stack:
        folder = Path(stack.enter_context(TemporaryDirectory()))
        path = folder / "demo.xlsx"
        data = make_task(case, path)
        db = stack.enter_context(closing(LocalDatabase(case)))
        profile = catalog.Profile(
            "CH", "clickhouse", "offline", "demo", "fins", offline_password
        )
        profiles = [profile]
        if case == "access":
            profiles.append(
                catalog.Profile(
                    "GP", "greenplum", "offline", "demo", "fins", offline_password
                )
            )
        stack.enter_context(patch.object(catalog, "get_inventory", db.inventory))
        stack.enter_context(patch.object(developer, "get_inventory", db.inventory))
        for module in (developer, validation, diagnostics, catalog):
            stack.enter_context(patch.object(module, "connection", db.connect))
        workflow = FinancialWorkflow(
            profiles,
            files={"demo": path},
            cubes=validation.CubeCatalog(profile, "fins.cubes", "id", "body"),
            writer=db.connect,
            llm=LocalModel(),
        )
        thread, result = workflow.start(data)
        steps = []
        while result.get("__interrupt__"):
            event = result["__interrupt__"][0].value
            steps.append(event["step"])
            require(len(steps) <= 15, "Превышен лимит пауз")
            if verbose:
                print(json.dumps(event, ensure_ascii=False, indent=2, default=str))
            result = workflow.resume(thread, answer(case, event))
        print("  Маршрут", " → ".join(steps))
        verify(case, result, db, steps)
        print("  Ожидаемый результат подтверждён", result["status"])


def main():
    parser = argparse.ArgumentParser(
        description="Локальные сценарии финансовых витрин МО"
    )
    parser.add_argument("case", nargs="?", default="all", choices=["all", *CASES])
    parser.add_argument("--list", action="store_true", help="Показать сценарии")
    parser.add_argument(
        "--verbose", action="store_true", help="Показать все паузы и SQL"
    )
    args = parser.parse_args()
    if args.list:
        for name, title in CASES.items():
            print(name, title)
        return 0
    cases = list(CASES) if args.case == "all" else [args.case]
    failed = []
    for case in cases:
        try:
            run_case(case, args.verbose)
        except Exception as error:
            failed.append(case)
            print("  Ошибка", type(error).__name__, str(error), file=sys.stderr)
            if args.verbose:
                raise
    print("\nУспешно", len(cases) - len(failed), "из", len(cases))
    return int(bool(failed))


if __name__ == "__main__":
    sys.exit(main())

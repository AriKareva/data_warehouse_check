from datetime import datetime
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, select_autoescape

from .core import Model, UserError, ask_model


STATUS = {"pass": "Пройдена", "fail": "Не пройдена", "error": "Ошибка", "skipped": "Отключена",
          "empty": "Нет данных", "unknown": "Не сравнивается"}
VERDICTS = {"pass": "Проверки пройдены", "fail": "Найдены ошибки", "inconclusive": "Проверено не полностью"}
SOURCES = {"agent": "Агент", "user": "Пользователь", "user_edited": "Изменена пользователем"}


class Narrative(Model):
    summary: str
    recommendations: list[str]


TASK = (
    "Напиши итог проверки витрины для аналитика. summary до четырех предложений, "
    "recommendations до пяти конкретных действий. Используй только переданные числа и факты, "
    "не делай вывод об успехе по проверкам, которые не выполнились."
)


def verdict_of(statuses):
    if "fail" in statuses:
        return "fail"
    if not statuses or any(status != "pass" for status in statuses):
        return "inconclusive"
    return "pass"


def narrate(report, facts):
    try:
        answer = ask_model(TASK, {"verdict": VERDICTS[report["verdict"]], "facts": facts}, Narrative)
        report["summary"] = answer.summary
        report["recommendations"] = answer.recommendations
    except UserError as error:
        report["summary"] = VERDICTS[report["verdict"]]
        report["notes"].append(f"Текстовый вывод не сформирован, {error}")
    return report


def base(state, title, verdict):
    mart = state["mart"]
    return {"title": title, "mart": mart["table"] or "Запрос пользователя", "verdict": verdict,
            "verdict_text": VERDICTS[verdict], "created_at": datetime.now().strftime("%d.%m.%Y %H:%M"),
            "summary": "", "recommendations": [], "checks": [], "groups": [], "localization": [], "notes": []}


def build_logic(state):
    results = {item["id"]: item for item in state["results"]}
    checks = []
    for check in state["checks"]:
        result = results[check["id"]]
        checks.append({**check, **result, "status_text": STATUS[result["status"]],
                       "source_text": SOURCES[check["source"]]})
    statuses = [item["status"] for item in checks if item["status"] != "skipped"]
    report = base(state, "Логическое тестирование", verdict_of(statuses))
    report["checks"] = checks
    for item in checks:
        if item["status"] == "skipped" and item["note"]:
            report["notes"].append(f"{item['title']}, не проверено, {item['note']}")
    facts = [{"title": item["title"], "status": item["status_text"], "violations": item["count"],
              "severity": item["severity"]} for item in checks]
    return narrate(report, facts)


def build_reconcile(state):
    groups = []
    for group, result in zip(state["groups"], state["comparisons"]):
        groups.append({**result, "title": group["title"], "reference": group["reference"],
                       "table": state["references"][group["reference"]]["table"],
                       "keys": [item["title"] for item in group["keys"]],
                       "status_text": {"pass": "Сходится", "fail": "Не сходится"}.get(
                           result["status"], STATUS.get(result["status"], ""))})
    report = base(state, "Сверка с ФВ", verdict_of([item["status"] for item in groups]))
    report["groups"] = groups
    report["localization"] = state["localization"]
    report["notes"] = list(state["unverified"])
    gaps = any(item.get("missing_periods") for item in groups)
    if (report["notes"] or gaps) and report["verdict"] == "pass":
        report["verdict"] = "inconclusive"
        report["verdict_text"] = VERDICTS["inconclusive"]
    for item in groups:
        if item.get("outside_periods"):
            report["notes"].append(f"{item['title']}, периоды есть в ФВ и отсутствуют в витрине, "
                                   + ", ".join(item["outside_periods"]))
    if report["verdict"] == "fail" and not state["localization"]:
        report["notes"].append("Место ошибки не определено, нужен код сборки и доступ к его источникам")
    for item in state["localization"]:
        if item.get("error"):
            report["notes"].append(f"{item['group']}, глубокий анализ не выполнен, {item['error']}")
    facts = {"groups": [{"title": item["title"], "status": item["status_text"], "metrics": item.get("metrics", {}),
                         "error": item.get("error", "")} for item in groups],
             "places": [{"title": place["title"], "metrics": place["metrics"], "evidence": place["evidence"],
                         "cause": place["cause"], "fix": place["fix"]}
                        for item in state["localization"] for place in item["places"]],
             "notes": report["notes"]}
    return narrate(report, facts)


def render_pdf(report, run_id):
    try:
        from weasyprint import HTML
    except OSError as error:
        raise UserError("Для PDF установите системную библиотеку Pango, на macOS brew install pango") from error
    folder = Path(__file__).parent / "templates"
    environment = Environment(loader=FileSystemLoader(folder), autoescape=select_autoescape(["html"]))
    html = environment.get_template("report.html").render(report=report, run_id=run_id, status=STATUS)
    return HTML(string=html).write_pdf()

import json
from decimal import Decimal, InvalidOperation

from psycopg.types.json import Jsonb

import backend_store as store


STEPS = {"requirements": "analyze_spec", "sources": "analyze_spec", "review_sql": "build_mart",
         "create_sandbox": "build_mart", "clarify_sql": "build_mart", "preflight_issue": "build_mart",
         "coverage": "logical_tests", "test_queries": "logical_tests"}


def append(db, run_id, block, title, data):
    event = {"block": block, "title": title, "data": data}
    db.execute("UPDATE runs SET settings=jsonb_set(settings,'{journal}',"
               "COALESCE(settings->'journal','[]'::jsonb) || %s::jsonb) WHERE id=%s",
               (Jsonb([event]), run_id))


def record(run_id, block, title, data):
    with store.database() as db:
        append(db, run_id, block, title, data)


def report(events, phase):
    rounds = [e["data"] for e in events if e["title"] == "Итог итерации"]
    final = rounds[-1] if rounds else {}
    passed = bool(final.get("passed") and not final.get("unverified") and not final.get("differences"))
    status = "Проверки пройдены" if passed and phase == "completed" else "Требует внимания"
    lines = ["# Отчёт о качестве данных", status,
             f"Завершено итераций: {len(rounds)}", "Отклонение рассчитано как ПВ минус эталон."]
    for i, event in enumerate(events, 1):
        data = event["data"]
        title = event["title"]
        ref = f"Шаг {i} · {event['block']}"
        if title == "Входные данные согласованы":
            lines.extend([f"## {ref}", data.get("task", ""), data.get("scope", ""),
                          "Ключ: " + ", ".join(data.get("dimensions", [])),
                          "Метрики: " + ", ".join(data.get("metrics", [])),
                          "Допуски: " + str(data.get("tolerances", {})), data.get("methodology", "")])
            if data.get("mode") == "audit" and data.get("primary_sql"):
                lines.extend(["Скрипт ПВ из ТЗ, соответствие развёрнутой версии не подтверждено",
                              "```sql", data["primary_sql"], "```"])
        elif title == "Проект SQL" and data.get("sql"):
            lines.extend([f"## {ref} · Расчёт в продуктовой витрине", "```sql", data["sql"], "```"])
        elif title == "EXPLAIN":
            lines.extend([f"### {ref} · План", "```", data["plan"], "```"])
        elif title == "Проверка":
            lines.extend([f"## {ref} · {data['label']} · {data['outcome']}",
                          f"Нарушений: {data.get('count', 'не определено')}"])
            if data.get("error"):
                lines.append(data["error"])
            if data.get("location"):
                lines.append("Контрольный диапазон: " + data["location"])
            if "partial" in data:
                if data["partial"]:
                    lines.append("Сверка ограничена ключами семпла, дополнительные ключи ПВ не проверялись.")
                for k, label in (("expected", "Эталон"), ("actual", "ПВ")):
                    lines.append(f"{label}: строк {data[k + '_rows']}, суммы {data[k + '_totals']}")
                lines.append("Разница контрольных сумм: " + str(data.get("delta_totals", {})))
            for key, label in (("product_formula", "Расчёт ПВ"), ("control_formula", "Эталон"),
                               ("observed", "Что установлено")):
                if data.get(key):
                    lines.append("### " + label)
                    lines.extend(data[key])
            for item in data.get("examples", []):
                delta = ""
                try:
                    delta = ", отклонение " + str(Decimal(item["actual"]) - Decimal(item["expected"]))
                except InvalidOperation:
                    pass
                lines.append(f"- {item['kind']} · {item['key']} · {item['metric']}: "
                             f"эталон {item['expected']}, ПВ {item['actual']}{delta}")
            for row in data.get("violations", []):
                lines.append("- " + str(row))
            for key, label in (("expected_sql", "Контрольный запрос"), ("actual_sql", "Проверяемый запрос")):
                if data.get(key):
                    lines.extend([label, "```sql", data[key], "```"])
        elif title == "Итог итерации":
            lines.extend([f"## {ref} · Итог", "Пройдено: " + ", ".join(data.get("passed", []))])
            lines.extend("Не проверено: " + note for note in data.get("unverified", []))
        elif title == "Диагностика":
            for finding in data["result"]["findings"]:
                lines.extend([f"### {ref} · Гипотеза", f"{finding['script']} · строки "
                              f"{finding['line_from']}–{finding['line_to']}", finding["reason"],
                              "Основания: " + ", ".join(finding["evidence_ids"]), finding["recommendation"]])
        elif title in ("Ошибка выполнения", "Остановка"):
            lines.append(data["message"])
    if final.get("differences"):
        lines.extend(["## Что проверить", "Причина не подтверждена. Сопоставьте фильтры, формулы, ключи "
                      "и кратность JOIN на приведённых примерах. Гипотезы диагностики требуют отдельной проверки."])
    elif not passed:
        lines.append("Полная сверка не подтверждена. Устраните пропуски и повторите проверку.")
    return "\n\n".join(lines)


def documents(events, phase):
    files = {}
    for i, event in enumerate(events, 1):
        data = event["data"]
        prefix = f"{i:02d}-{event['block']}"
        files[prefix + ".md"] = "# " + event["title"] + "\n\n```json\n" + json.dumps(
            data, ensure_ascii=False, indent=2) + "\n```"
        for key in ("primary_sql", "sql", "ddl", "expected_sql", "actual_sql"):
            if data.get(key) and isinstance(data[key], str):
                files[f"{prefix}-{key}.sql"] = data[key]
    if phase in {"completed", "failed", "cancelled"} and any(
            e["title"] in ("Итог итерации", "Проверка", "Ошибка выполнения") for e in events):
        files["quality-report.md"] = report(events, phase)
    return files

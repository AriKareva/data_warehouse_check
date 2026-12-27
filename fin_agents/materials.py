def materials(result):
    files = {}

    def add(name, content):
        if content and content.strip():
            files[name] = content

    add("answer.md", result.get("reply"))
    add("mart.sql", (result.get("draft") or {}).get("sql"))
    add("source.sql", result.get("primary_sql") or (result.get("task") or {}).get("primary_sql"))
    add("sandbox.sql", (result.get("build") or {}).get("ddl"))
    for i, fragment in enumerate(result.get("fragments", []), 1):
        add(f"fragment-{i}.sql", fragment)
    for i, version in enumerate(result.get("versions", []), 1):
        add(f"version-{i}.sql", version.get("sql"))
    for i, sql in enumerate((result.get("cubes") or {}).get("queries", {}).values(), 1):
        add(f"cube-{i}.sql", sql)
    for i, job in enumerate((result.get("plan") or {}).get("jobs", []), 1):
        add(f"check-{i}.sql", job.get("actual"))
        add(f"reference-{i}.sql", job.get("expected"))
    report = result.get("report") or {}
    if report:
        lines = ["# Сверка данных", result.get("target", "")]
        for label, count in report.get("counts", {}).items():
            lines.append(f"- {label}, расхождений: {count}")
        for label in report.get("passed", []):
            lines.append(f"- Пройдено: {label}")
        for label in report.get("unverified", []):
            lines.append(f"- Не проверено: {label}")
        for item in report.get("differences", []):
            key = ", ".join(f"{k}: {v}" for k, v in item["key"].items())
            lines.append(f'- {key}, {item["metric"]}: ожидалось {item["expected"]}, получено {item["actual"]}')
        for item in (result.get("diagnosis") or {}).get("result", {}).get("findings", []):
            lines.append(f'- {item["script"]} {item["line_from"]}:{item["line_to"]}, '
                         f'возможная причина: {item["reason"]}, {item["recommendation"]}')
        add("report.md", "\n".join(lines))
    if result.get("scenario"):
        check = result["checklist"]
        lines = ["# Анализ ТЗ", check.get("methodology", "")]
        for key in ("sources", "metrics_and_formulas", "constraints", "questions"):
            lines.extend("- " + text for text in check.get(key, []))
        add("requirements.md", "\n".join(lines))
    if result.get("file_type") in {"md", "sql"}:
        add("document." + result["file_type"], result.get("file_body"))
    add("pipeline-report.md", result.get("pipeline_report"))
    return files

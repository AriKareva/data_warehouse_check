from nicegui import ui

from theme import RESULTS, raw, table


LEVELS = {"pass": "сходится", "fail": "не сходится", "unknown": "не сравнивается"}


def status_icon(status):
    name, color = RESULTS[status]
    ui.icon(name, color=color, size="22px")


def show_report(report):
    with ui.card().classes("w-full"):
        with ui.row().classes("items-center"):
            status_icon(report["verdict"])
            ui.label(report["verdict_text"]).classes("text-xl")
        ui.label(report["summary"])
        for item in report["recommendations"]:
            ui.label(f"• {item}")
    if report["checks"]:
        show_checks(report["checks"])
    for item in report["localization"]:
        show_localization(item)
    if report["groups"]:
        ui.label("Проверенные группы данных").classes("text-lg")
        for group in report["groups"]:
            show_group(group)
    if report["notes"]:
        with ui.expansion("Ограничения проверки", icon="info").classes("w-full"):
            for note in report["notes"]:
                ui.label(note)


def show_checks(checks):
    @ui.refreshable
    def items():
        for check in checks:
            if only_failed.value and check["status"] not in ("fail", "error"):
                continue
            with ui.card().classes("w-full"):
                with ui.row().classes("w-full items-center no-wrap"):
                    status_icon(check["status"])
                    ui.label(check["title"]).classes("font-medium flex-1")
                    ui.badge(check["source_text"]).props("outline")
                    if check["status"] == "fail":
                        ui.label(f"Нарушений {check['count']}").classes("text-negative")
                    else:
                        ui.label(check["status_text"]).classes("muted")
                if check["error"]:
                    ui.label(check["error"]).classes("text-warning")
                with ui.expansion("Подробнее").classes("w-full"):
                    ui.label(check["description"])
                    table(check["rows"])
                    raw(check["sql"])

    with ui.row().classes("w-full items-center"):
        ui.label("Проверки").classes("text-lg")
        ui.space()
        only_failed = ui.switch("Только ошибки")
    with ui.column().classes("w-full gap-2"):
        items()
    only_failed.on_value_change(items.refresh)


def show_group(group):
    with ui.card().classes("w-full"):
        with ui.row().classes("w-full items-center no-wrap"):
            status_icon(group["status"])
            ui.label(group["title"]).classes("font-medium flex-1")
            ui.label(group["status_text"]).classes("muted")
        ui.label(f"{group['reference']}, группировка: {', '.join(group['keys'])}").classes("muted text-sm")
        if group.get("error"):
            ui.label(group["error"]).classes("text-warning")
        rows = []
        for title, item in group.get("metrics", {}).items():
            rows.append({"Показатель": title, "Витрина": item["actual"], "ФВ": item["expected"],
                         "Групп с ошибкой": item["mismatches"]})
        table(rows)
        with ui.expansion("Подробнее").classes("w-full"):
            table(group.get("examples", []))
            raw(group["mart_sql"])
            raw(group["reference_sql"])


def show_localization(item):
    for place in item["places"]:
        with ui.card().classes("w-full"):
            ui.label("Место ошибки" if place["kind"] in ("located", "stale") else "Последний проверенный уровень")
            ui.label(place["title"]).classes("text-lg text-negative")
            ui.label("Показатели: " + ", ".join(place["metrics"])).classes("muted")
            ui.label(place["cause"])
            for fact in place["evidence"]:
                ui.label(f"• {fact}")
            if place["fragment"]:
                raw(place["fragment"])
            if place["fix"]:
                ui.label(place["fix"])
            with ui.expansion("SQL этого уровня и примеры").classes("w-full"):
                table(place["examples"])
                raw(place["sql"])
    if item["path"]:
        with ui.expansion(f"Как искали: {item['group']}", icon="account_tree").classes("w-full"):
            for node in item["path"]:
                with ui.row().classes("items-center no-wrap").style(f"margin-left:{node['depth'] * 24}px"):
                    status_icon(node["status"])
                    ui.label(f"{node['title']}, {LEVELS[node['status']]}")
                    if node["reason"]:
                        ui.icon("info", size="18px").tooltip(node["reason"])

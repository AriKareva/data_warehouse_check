import os
from decimal import Decimal, InvalidOperation

from .sources import plain, read
from .sql import grouped, sources, table_sql


MAX_GROUPS = 200000
MAX_EXAMPLES = 20


def number(value):
    if value is None:
        return Decimal(0)
    try:
        result = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError(f"Показатель содержит нечисловое значение {value}") from error
    return result if result.is_finite() else None


def tolerance():
    return Decimal(os.getenv("FIN_TOLERANCE", "0.01"))


def mart_source(mart, db):
    if mart["table"]:
        return table_sql(mart["table"], db), [mart["table"]]
    return f"({mart['sql']}) AS mart", sources(mart["sql"], db)


def load(profile, sql, key_count, metric_count):
    rows = read(profile, sql, MAX_GROUPS + 1)
    if len(rows) > MAX_GROUPS:
        raise ValueError(f"Получилось больше {MAX_GROUPS} групп, нужна более крупная группировка")
    result = {}
    for row in rows:
        key = tuple(plain(row[f"fin_key_{index}"]).strip().casefold() for index in range(key_count))
        values = [number(row[f"fin_metric_{index}"]) for index in range(metric_count)]
        if key in result:
            raise ValueError(f"Ключ повторяется после приведения к тексту, {key}")
        result[key] = values
    return result


def mart_sql(profile, mart, group):
    source, allowed = mart_source(mart, profile.dialect)
    return grouped(source, profile.dialect, allowed,
                   [item["mart_expression"] for item in group["keys"]],
                   [item["mart_expression"] for item in group["metrics"]], group["mart_filter"])


def reference_sql(profile, reference, group):
    return grouped(table_sql(reference["table"], profile.dialect), profile.dialect, [reference["table"]],
                   [item["reference_expression"] for item in group["keys"]],
                   [item["reference_expression"] for item in group["metrics"]], group["reference_filter"])


def period_of(key, group):
    return tuple(value for value, item in zip(key, group["keys"]) if item["role"] == "period")


def compare(actual, expected, group, titles, periods=None):
    if periods is None:
        present = {period_of(key, group) for key in actual}
    else:
        present = {tuple(period) for period in periods}
        actual = {key: values for key, values in actual.items() if period_of(key, group) in present}
    first = " ".join(min(present)) if present else ""
    outside = set()
    reference = {}
    for key, values in expected.items():
        period = period_of(key, group)
        if period in present:
            reference[key] = values
        else:
            outside.add(" ".join(period))
    positions = {item["title"]: index for index, item in enumerate(group["metrics"])}
    metrics = {title: {"mismatches": 0, "actual": Decimal(0), "expected": Decimal(0)} for title in titles}
    examples = []
    limit = tolerance()
    for key in sorted(set(actual) | set(reference)):
        for order, title in enumerate(titles):
            left = actual[key][order] if key in actual else Decimal(0)
            right = reference[key][positions[title]] if key in reference else Decimal(0)
            total = metrics[title]
            total["actual"] += left or 0
            total["expected"] += right or 0
            if left is not None and right is not None and abs(left - right) <= limit:
                continue
            total["mismatches"] += 1
            if len(examples) < MAX_EXAMPLES:
                examples.append({"Группа": " | ".join(key), "Показатель": title,
                                 "Проверяемое": "нет строки" if key not in actual else plain(left),
                                 "Эталон": "нет строки" if key not in reference else plain(right),
                                 "Отклонение": plain(left - right) if None not in (left, right) else ""})
    failed = [title for title in titles if metrics[title]["mismatches"]]
    for item in metrics.values():
        item["actual"] = plain(item["actual"])
        item["expected"] = plain(item["expected"])
    common = len(set(actual) & set(reference))
    empty = not actual or not reference
    status = "fail" if failed else "pass"
    if empty:
        status = "empty"
    return {"status": status, "failed": failed, "common": common, "actual_groups": len(actual),
            "reference_groups": len(reference), "metrics": metrics, "examples": examples,
            "outside_periods": sorted(outside)[:50],
            "missing_periods": [period for period in sorted(outside) if period > first][:50],
            "periods": [list(period) for period in sorted(present)]}

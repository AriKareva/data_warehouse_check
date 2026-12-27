import re

from .requirements_tools import sample_rows
from .source_analysis_tools import connection, get_inventory
from .sql_developer_tools import _identifier, _one


ORG = ("mo_id", "org_id", "organization_id", "medical_organization_id", "id_mo", "uin", "mo_code",
       "код_мо", "ид_мо", "mo_name", "org_name", "organization_name", "name_mo", "наименование_мо",
       "название_мо", "медицинская_организация", "medical_organization_name", "mo_full_name",
       "mo_short_name", "name_org", "mo", "мо")
PERIOD = ("period", "report_period", "reporting_period", "date_period", "period_date", "year_month",
          "month_date", "report_date", "период", "отчетный_период", "дата", "date")


def candidates(columns, date_field):
    index = {re.sub(r"\s+", "_", c.casefold().replace("ё", "е")): c for c in columns}
    org = [index[k] for k in ORG if k in index]
    periods = []
    if date_field in columns:
        periods.append([date_field])
    for year, month in (("year", "month"), ("год", "месяц"), ("report_year", "report_month")):
        if year in index and month in index:
            periods.append([index[year], index[month]])
    periods.extend([index[k]] for k in (*PERIOD, "year", "год") if k in index)
    if "year" not in index and "год" not in index:
        periods.extend([index[k]] for k in ("month", "месяц") if k in index)
    for name in org:
        for parts in periods:
            yield [name, *parts]


def find_key(profile, target, scope, task, files, date_field, record):
    info = get_inventory([profile], {target: []}, [target])
    columns = [c for server in info.servers for table in server.tables
               if table.name == target and table.access == "readable" for c in table.columns]
    available = [c for c in columns if c not in task.metrics and re.fullmatch(r"[A-Za-z_][\w]*", c, re.ASCII)]
    for ref in task.samples:
        rows = sample_rows(files[ref.file], ref.location)
        try:
            headers = {str(v).strip() for v in next(rows, ())}
        finally:
            rows.close()
        available = [c for c in available if c in headers]
    tried = []
    for keys in candidates(available, date_field):
        if keys in tried:
            continue
        if len(tried) >= 6:
            break
        tried.append(keys)
        fields = [_identifier(c, profile.dialect) for c in keys]
        group = ", ".join(fields)
        empty = " OR ".join(f"{c} IS NULL OR trim(CAST({c} AS " +
                            ("String" if profile.dialect == "clickhouse" else "text") + ")) = ''" for c in fields)
        sql = (f"SELECT count(*), max(n), max(missing) FROM (SELECT {group}, count(*) AS n, "
               f"CASE WHEN {empty} THEN 1 ELSE 0 END AS missing "
               f"FROM ({scope}) AS key_scope GROUP BY {group}) AS key_groups")
        try:
            with connection(profile) as client:
                row = _one(client, profile, sql)
        except Exception as error:
            record({"keys": keys, "sql": sql, "error": type(error).__name__})
            break
        valid = bool(row and row[0] and row[1] == 1 and row[2] == 0)
        record({"keys": keys, "sql": sql, "groups": int(row[0]) if row else 0,
                "unique_nonempty": valid, "scope": "Выбранный срез ПВ"})
        if valid:
            return keys, available
    return [], available

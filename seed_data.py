"""seed_fv.py — тестовые ФВ и продуктовая витрина для проверки агентов.

Заливает ФВ в ClickHouse (database `fins`) и Greenplum (schema `fins`),
собирает `fins.product_revenue` (с ошибками) и эталон `dq_expected.product_revenue_ref`,
печатает сводку ожидаемых расхождений.

Запуск:
  python seed_fv.py                 # CH + GP
  python seed_fv.py --skip-gp       # только ClickHouse
"""
from __future__ import annotations

import argparse
import os
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
MART_SQL = BASE_DIR / "mart_product_revenue.sql"
REF_SQL = BASE_DIR / "mart_product_revenue_reference.sql"

BASE_DATE = date(2025, 1, 1)


def money(cents: int) -> Decimal:
    return (Decimal(cents) / Decimal(100)).quantize(Decimal("0.01"))


def gen_mo():
    return [
        (1, "МО №1", "Москва"),
        (2, "МО №2", "Москва"),
        (3, "МО №3", "СПб"),
        (3, "МО №3 (филиал)", "СПб"),   # намеренный дубль mo_id
        (4, "МО №4", "СПб"),
        (5, "МО №5", "Казань"),
        (6, "МО №6", "Казань"),
        (7, "МО №7", "Новосибирск"),
        (8, "МО №8", "Новосибирск"),
        (9, "МО №9", "Екатеринбург"),
        (10, "МО №10", "Екатеринбург"),
    ]


def gen_contracts():
    types = ["oms", "paid", "vmi"]
    rows = []
    for cid in range(1, 31):
        mo = (cid - 1) % 10 + 1
        status = "terminated" if cid % 11 == 0 else "active"
        rows.append(
            (cid, mo, types[cid % 3], BASE_DATE,
             BASE_DATE + timedelta(days=364), status)
        )
    return rows


def gen_services():
    codes = ["A1", "B2", "C3", "D4", "E5"]
    rows = []
    for sid in range(1, 301):
        cid = (sid - 1) % 30 + 1
        mo = (cid - 1) % 10 + 1
        dt = BASE_DATE + timedelta(days=sid % 20)          # дни 0..19
        qty = (sid % 5) + 1
        amount = None if sid % 37 == 0 else money((sid * 731) % 5000 + 1000)
        if sid % 20 == 19:
            status = "cancelled"
        elif sid % 25 == 24:
            status = "refunded"
        else:
            status = "completed"
        rows.append((sid, cid, mo, dt, codes[sid % 5], qty, amount, status))
    return rows


def gen_payments():
    rows = []
    for pid in range(1, 81):
        cid = (pid - 1) % 30 + 1
        mo = (cid - 1) % 10 + 1
        dt = BASE_DATE + timedelta(days=pid % 25)          # дни 0..24
        amt = money((pid * 1137) % 3000 + 500)
        if pid % 10 == 0:
            status = "failed"
        elif pid % 13 == 0:
            status = "pending"
        else:
            status = "paid"
        rows.append((pid, cid, mo, dt, amt, status))
    return rows


CH_DDL = [
    "CREATE DATABASE IF NOT EXISTS fins",
    "DROP TABLE IF EXISTS fins.fv_mo",
    """CREATE TABLE fins.fv_mo (
        mo_id UInt64,
        mo_name String,
        region String
    ) ENGINE = MergeTree ORDER BY mo_id""",
    "DROP TABLE IF EXISTS fins.fv_contracts",
    """CREATE TABLE fins.fv_contracts (
        contract_id UInt64,
        mo_id UInt64,
        contract_type String,
        start_date Date,
        end_date Date,
        status String
    ) ENGINE = MergeTree ORDER BY contract_id""",
    "DROP TABLE IF EXISTS fins.fv_services",
    """CREATE TABLE fins.fv_services (
        service_id UInt64,
        contract_id UInt64,
        mo_id UInt64,
        service_date Date,
        service_code String,
        quantity UInt32,
        amount Nullable(Decimal(12, 2)),
        status String
    ) ENGINE = MergeTree ORDER BY service_id""",
    "DROP TABLE IF EXISTS fins.fv_payments",
    """CREATE TABLE fins.fv_payments (
        payment_id UInt64,
        contract_id UInt64,
        mo_id UInt64,
        payment_date Date,
        amount Decimal(12, 2),
        status String
    ) ENGINE = MergeTree ORDER BY payment_id""",
]

GP_DDL = [
    "CREATE SCHEMA IF NOT EXISTS fins",
    "DROP TABLE IF EXISTS fins.fv_mo",
    """CREATE TABLE fins.fv_mo (
        mo_id BIGINT,
        mo_name TEXT,
        region TEXT
    ) DISTRIBUTED BY (mo_id)""",
    "DROP TABLE IF EXISTS fins.fv_contracts",
    """CREATE TABLE fins.fv_contracts (
        contract_id BIGINT,
        mo_id BIGINT,
        contract_type TEXT,
        start_date DATE,
        end_date DATE,
        status TEXT
    ) DISTRIBUTED BY (contract_id)""",
    "DROP TABLE IF EXISTS fins.fv_services",
    """CREATE TABLE fins.fv_services (
        service_id BIGINT,
        contract_id BIGINT,
        mo_id BIGINT,
        service_date DATE,
        service_code TEXT,
        quantity INTEGER,
        amount NUMERIC(12, 2),
        status TEXT
    ) DISTRIBUTED BY (service_id)""",
    "DROP TABLE IF EXISTS fins.fv_payments",
    """CREATE TABLE fins.fv_payments (
        payment_id BIGINT,
        contract_id BIGINT,
        mo_id BIGINT,
        payment_date DATE,
        amount NUMERIC(12, 2),
        status TEXT
    ) DISTRIBUTED BY (payment_id)""",
]

MART_DDL = """CREATE TABLE {table} (
    mo_id UInt64,
    dt Date,
    services_count UInt64,
    contracts_count UInt64,
    services_amount Decimal(14, 2),
    paid_amount Decimal(14, 2),
    region String
) ENGINE = MergeTree ORDER BY (mo_id, dt)"""


def load_clickhouse(host: str, port: int, user: str, password: str):
    import clickhouse_connect

    client = clickhouse_connect.get_client(
        host=host, port=port, username=user, password=password
    )
    for stmt in CH_DDL:
        client.command(stmt)

    client.insert(
        "fins.fv_mo", gen_mo(),
        column_names=["mo_id", "mo_name", "region"],
    )
    client.insert(
        "fins.fv_contracts", gen_contracts(),
        column_names=["contract_id", "mo_id", "contract_type",
                      "start_date", "end_date", "status"],
    )
    client.insert(
        "fins.fv_services", gen_services(),
        column_names=["service_id", "contract_id", "mo_id", "service_date",
                      "service_code", "quantity", "amount", "status"],
    )
    client.insert(
        "fins.fv_payments", gen_payments(),
        column_names=["payment_id", "contract_id", "mo_id", "payment_date",
                      "amount", "status"],
    )
    print("ClickHouse: ФВ загружены (database fins)")
    return client


def load_greenplum(dsn: str):
    import psycopg2
    from psycopg2.extras import execute_values

    conn = psycopg2.connect(dsn)
    conn.autocommit = True
    with conn.cursor() as cur:
        for stmt in GP_DDL:
            cur.execute(stmt)
        execute_values(
            cur, "INSERT INTO fins.fv_mo (mo_id, mo_name, region) VALUES %s",
            gen_mo(),
        )
        execute_values(
            cur,
            "INSERT INTO fins.fv_contracts (contract_id, mo_id, contract_type, "
            "start_date, end_date, status) VALUES %s",
            gen_contracts(),
        )
        execute_values(
            cur,
            "INSERT INTO fins.fv_services (service_id, contract_id, mo_id, "
            "service_date, service_code, quantity, amount, status) VALUES %s",
            gen_services(),
        )
        execute_values(
            cur,
            "INSERT INTO fins.fv_payments (payment_id, contract_id, mo_id, "
            "payment_date, amount, status) VALUES %s",
            gen_payments(),
        )
    conn.close()
    print("Greenplum: ФВ загружены (schema fins)")


def build_marts(client):
    client.command("CREATE DATABASE IF NOT EXISTS dq_expected")

    mart_sql = MART_SQL.read_text(encoding="utf-8").strip().rstrip(";")
    ref_sql = REF_SQL.read_text(encoding="utf-8").strip().rstrip(";")

    client.command("DROP TABLE IF EXISTS fins.product_revenue")
    client.command(MART_DDL.format(table="fins.product_revenue"))
    client.command(f"INSERT INTO fins.product_revenue {mart_sql}")

    client.command("DROP TABLE IF EXISTS dq_expected.product_revenue_ref")
    client.command(MART_DDL.format(table="dq_expected.product_revenue_ref"))
    client.command(f"INSERT INTO dq_expected.product_revenue_ref {ref_sql}")

    print("ClickHouse: собраны fins.product_revenue (с ошибками) "
          "и dq_expected.product_revenue_ref (эталон)")


def print_expected(client):
    cols = ["mo_id", "dt", "services_count", "contracts_count",
            "services_amount", "paid_amount", "region"]
    select_cols = ", ".join(cols)

    buggy_rows = client.query(
        f"SELECT {select_cols} FROM fins.product_revenue"
    ).result_rows
    ref_rows = client.query(
        f"SELECT {select_cols} FROM dq_expected.product_revenue_ref"
    ).result_rows

    buggy_by_key = defaultdict(list)
    for row in buggy_rows:
        buggy_by_key[(row[0], row[1])].append(row)

    ref_by_key = {(row[0], row[1]): row for row in ref_rows}

    duplicates = {k: v for k, v in buggy_by_key.items() if len(v) > 1}
    missing = sorted(k for k in ref_by_key if k not in buggy_by_key)
    extra = sorted(k for k in buggy_by_key if k not in ref_by_key)

    mismatched = []
    for key, ref_row in ref_by_key.items():
        if key in duplicates or key not in buggy_by_key:
            continue
        buggy_row = buggy_by_key[key][0]
        diffs = []
        for idx in range(2, 6):
            name = cols[idx]
            bval, rval = buggy_row[idx], ref_row[idx]
            if name in ("services_amount", "paid_amount"):
                if abs(Decimal(str(bval)) - Decimal(str(rval))) > Decimal("0.01"):
                    diffs.append(f"{name}: mart={bval} ref={rval}")
            elif bval != rval:
                diffs.append(f"{name}: mart={bval} ref={rval}")
        if diffs:
            mismatched.append((key, diffs))

    print("\n=== Ожидаемые расхождения mart vs эталон ===")
    print(f"строк в mart: {len(buggy_rows)}, в эталоне: {len(ref_rows)}")
    print(f"дублей ключа (mo_id, dt) в mart: {len(duplicates)}")
    print(f"отсутствует в mart (есть в эталоне): {len(missing)}")
    print(f"лишних ключей в mart: {len(extra)}")
    print(f"расхождений значений по остальным ключам: {len(mismatched)}")

    if duplicates:
        print("\n-- Дубли ключа (первые 5):")
        for key, rows in list(duplicates.items())[:5]:
            print(f"  {key}: {len(rows)} строк")
    if missing:
        print("\n-- Отсутствующие ключи (первые 10):")
        for key in missing[:10]:
            print(" ", key)
    if mismatched:
        print("\n-- Расхождения значений (первые 10):")
        for key, diffs in mismatched[:10]:
            print(f"  {key}: " + "; ".join(diffs))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--skip-gp", action="store_true")
    parser.add_argument("--skip-mart", action="store_true")
    parser.add_argument("--ch-host", default=os.getenv("CH_HOST", "localhost"))
    parser.add_argument("--ch-port", type=int, default=int(os.getenv("CH_PORT", "8123")))
    parser.add_argument("--ch-user", default=os.getenv("CH_USER", "default"))
    parser.add_argument("--ch-password", default=os.getenv("CH_PASSWORD", ""))
    parser.add_argument(
        "--gp-dsn",
        default=os.getenv("GP_DSN", "postgresql://gpadmin:gpadmin@localhost:5432/demo"),
    )
    args = parser.parse_args()

    client = load_clickhouse(
        args.ch_host, args.ch_port, args.ch_user, args.ch_password
    )

    if not args.skip_gp:
        try:
            load_greenplum(args.gp_dsn)
        except Exception as exc:  # noqa: BLE001
            print(f"Greenplum пропущен: {exc}")

    if not args.skip_mart:
        build_marts(client)
        print_expected(client)


if __name__ == "__main__":
    main()
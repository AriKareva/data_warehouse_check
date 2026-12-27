from decimal import Decimal
from graphlib import CycleError, TopologicalSorter
from typing import Literal
from uuid import UUID

from pydantic import Field, model_validator

from .core import Dialect, Model


class Common(Model):
    id: UUID
    name: str = Field(min_length=1, max_length=120)
    inputs: list[UUID] = Field(default_factory=list, max_length=40)


class Spec(Common):
    kind: Literal["analyze_spec"]
    file: UUID | None = None
    sheets: list[str] = Field(default_factory=list)
    text: str = ""
    dialect: Dialect = "clickhouse"


class Database(Common):
    profile: UUID | None = None
    metrics: list[str] = Field(default_factory=list)
    keys: list[str] = Field(default_factory=list)
    methodology: str = ""


class Build(Database):
    kind: Literal["build_mart"]
    writer: UUID | None = None
    sql: str = ""
    sources: list[str] = Field(default_factory=list)
    dialect: Dialect = "clickhouse"
    dictionary: str = ""
    source_key: str = "uin"
    dictionary_key: str = "uin"
    name_column: str = "mo_name"
    output_column: str = "mo_name"


class Check(Database):
    product: str = ""
    date_field: str = ""
    start: str = ""
    end: str = ""
    diagnose: bool = True


class Export(Check):
    kind: Literal["reconcile_with_export"]
    file: UUID | None = None
    location: str = ""
    partial: bool = False
    tolerance: Decimal = Field(default=Decimal(0), ge=0, allow_inf_nan=False)


class Fundamental(Check):
    kind: Literal["reconcile_with_fundamental"]
    sources: list[str] = Field(default_factory=list)
    sql: str = ""
    dialect: Dialect = "clickhouse"
    tolerance: Decimal = Field(default=Decimal(0), ge=0, allow_inf_nan=False)
    check_totals: bool = True


class Logical(Check):
    kind: Literal["logical_tests"]
    unique: bool = True
    non_null: bool = True
    metric_null: bool = True
    minimum: Decimal | None = None
    maximum: Decimal | None = None
    hypotheses: bool = False


class Report(Common):
    kind: Literal["report"]


class Output(Model):
    producer: UUID
    kind: Literal["spec", "mart", "check", "report"]
    run_id: UUID | None = None
    sample_file: UUID | None = None
    sample_ranges: list[str] = Field(default_factory=list)
    executed_sql: str = ""
    status: Literal["PASS", "FAIL", "NEEDS_DATA", "CANCELLED"]
    product: str = ""
    methodology: str = ""
    metrics: list[str] = Field(default_factory=list)
    keys: list[str] = Field(default_factory=list)
    sources: list[str] = Field(default_factory=list)
    primary_sql: str = ""
    dialect: Dialect = "clickhouse"
    fragments: list[str] = Field(default_factory=list)
    columns: list[str] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    documents: list[str] = Field(default_factory=list)
    summary: str = ""


PORTS = {
    "analyze_spec": ([], "spec"),
    "build_mart": (["spec", "mart", "check"], "mart"),
    "reconcile_with_export": (["mart", "spec", "check"], "check"),
    "reconcile_with_fundamental": (["mart", "spec", "check"], "check"),
    "logical_tests": (["mart", "spec", "check"], "check"),
    "report": (["spec", "mart", "check", "report"], "report"),
}


class Flow(Model):
    id: UUID
    name: str = Field(min_length=1, max_length=120)
    nodes: list[Spec | Build | Export | Fundamental | Logical | Report] = Field(default_factory=list, max_length=60)

    def ordered(self):
        index = {n.id: n for n in self.nodes}
        if len(index) != len(self.nodes):
            raise ValueError("Повтор идентификатора блока")
        for node in self.nodes:
            if len(set(node.inputs)) != len(node.inputs):
                raise ValueError("Повтор связи")
            for key in node.inputs:
                if key not in index or PORTS[index[key].kind][1] not in PORTS[node.kind][0]:
                    raise ValueError("Несовместимые вход и выход")
            if not isinstance(node, Report):
                kinds = [PORTS[index[k].kind][1] for k in node.inputs]
                if kinds.count("spec") > 1 or kinds.count("mart") + kinds.count("check") > 1:
                    raise ValueError("У блока может быть один источник ТЗ и одна входная витрина")
        try:
            order = TopologicalSorter({n.id: n.inputs for n in self.nodes}).static_order()
            return [index[k] for k in order]
        except CycleError as error:
            raise ValueError("Циклические связи запрещены") from error

    @model_validator(mode="after")
    def valid(self):
        self.ordered()
        return self


class Page(Model):
    name: str = Field(min_length=1, max_length=120)
    revision: int = Field(default=0, ge=0)
    flows: list[Flow] = Field(default_factory=list, max_length=40)

    @model_validator(mode="after")
    def distinct(self):
        ids = [f.id for f in self.flows] + [n.id for f in self.flows for n in f.nodes]
        if len(ids) != len(set(ids)):
            raise ValueError("Идентификаторы страницы должны быть уникальны")
        return self

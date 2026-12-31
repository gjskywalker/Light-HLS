"""Forward contract only. SDC uses start(v) - start(u) <= rhs."""

from dataclasses import dataclass

from pydantic import NonNegativeInt, PositiveInt

from .common import LoopId, Op, Record, Version


@dataclass
class Constraint(Record):
    u: str
    v: str
    rhs: int
    kind: str


@dataclass
class Binding(Record):
    fu_id: str
    clique_id: str | None = None


@dataclass
class Gate2Report(Record):
    passed: bool
    checks: dict[str, bool]
    errors: list[str]


@dataclass
class Schedule(Record):
    schema_version: Version
    design_id: str
    op_schedule: dict[Op, NonNegativeInt]
    loop_ii: dict[LoopId, PositiveInt]
    gate2_report: Gate2Report
    sdc_constraints: list[Constraint] | None = None
    resource_binding: dict[Op, Binding] | None = None

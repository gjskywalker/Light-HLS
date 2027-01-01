"""Stage II contract. Every difference atom means s(u) - s(v) <= rhs."""

from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import Field, NonNegativeFloat, NonNegativeInt, PositiveInt

from .common import HB, Digest, LoopId, Op, Record, Version


@dataclass
class DiffAtom(Record):
    u: str
    v: str
    rhs: int


@dataclass
class SDCConstraint(Record):
    name: str
    u: str
    v: str
    rhs: int
    kind: Literal[
        "data", "ctrl", "chaining", "resource", "port", "modulo", "latency", "binding", "aux"
    ]


@dataclass
class SATClause(Record):
    """An OR of one or more difference inequalities."""

    name: str
    kind: Literal["resource", "port", "modulo", "binding", "aux"]
    atoms: Annotated[list[DiffAtom], Field(min_length=1)]


@dataclass
class Binding(Record):
    fu_id: str
    clique_id: str | None = None


@dataclass
class HBSchedule(Record):
    hb_id: HB
    latency_cycles: NonNegativeInt
    op_cycles: dict[Op, NonNegativeInt]
    sdc_constraints: list[SDCConstraint]
    sat_clauses: list[SATClause]
    objective: dict[str, int]
    resource_binding: dict[Op, Binding] | None = None


@dataclass
class ScheduleMetrics(Record):
    expected_total_cycles: NonNegativeFloat
    estimated_lut: NonNegativeInt
    estimated_ff: NonNegativeInt
    estimated_dsp: NonNegativeInt


@dataclass
class Gate2Checks(Record):
    identity_and_coverage: bool
    dependency_legality: bool
    timing_chaining: bool
    resource_and_port_capacity: bool
    binding_consistency: bool
    formulation_soundness: bool

    @classmethod
    def uniform(cls, value: bool) -> "Gate2Checks":
        return cls(**{name: value for name in cls.__annotations__})


@dataclass
class Gate2Report(Record):
    passed: bool
    checks: Gate2Checks
    errors: list[str]


@dataclass
class Schedule(Record):
    schema_version: Version
    design_id: str
    cdfg_sha256: Digest
    hyperblock_sha256: Digest
    device_sha256: Digest
    hb_schedules: list[HBSchedule]
    loop_ii: dict[LoopId, PositiveInt]
    summary_metrics: ScheduleMetrics
    gate2_report: Gate2Report

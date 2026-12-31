"""Source graph in SSA form. Distances are iteration distances, not cycles."""

from dataclasses import dataclass, field
from typing import Literal

from pydantic import NonNegativeFloat, NonNegativeInt, PositiveInt

from .common import BB, Digest, Effect, LoopId, Mem, Op, Probability, Record, Token, Version


@dataclass
class Hazards(Record):
    has_call: bool
    has_unresolved_mem: bool
    has_side_effect: bool


@dataclass
class BasicBlock(Record):
    id: BB
    orig_label: str
    op_ids: list[Op]
    preds: list[BB]
    succs: list[BB]
    dom_parent: BB | None
    hazards: Hazards
    exec_freq: NonNegativeFloat


@dataclass
class ControlEdge(Record):
    src: BB
    dst: BB
    cond_op_id: Op | None
    branch_sense: bool | None
    prob: Probability


@dataclass
class CFG(Record):
    entry_bb: BB
    exit_bbs: list[BB]
    basic_blocks: list[BasicBlock]
    control_edges: list[ControlEdge]


@dataclass
class Incoming(Record):
    bb: BB
    value: Token


@dataclass
class Operation(Record):
    id: Op
    bb: BB
    opcode: str
    bitwidth: NonNegativeInt
    fu_type: str
    inputs: list[Token]
    output: Op | None
    is_phi: bool
    phi_incoming: list[Incoming]
    side_effect: Effect
    mem_id: Mem | None
    bank_id: NonNegativeInt | None
    comparison: str
    plain: bool
    volatile: bool


@dataclass(frozen=True)
class Edge(Record):
    src: Op
    dst: Op
    kind: Literal["SSA_RAW", "MEM_RAW", "MEM_WAR", "MEM_WAW", "REG_WAW", "CTRL"]
    distance: NonNegativeInt
    may_alias: bool


@dataclass
class Loop(Record):
    id: LoopId
    header_bb: BB
    body_bbs: list[BB]
    latch_bbs: list[BB]
    exiting_bbs: list[BB]
    parent_loop: LoopId | None
    trip_count_est: PositiveInt | None
    carried_dep_edges: list[Edge] = field(default_factory=list)


@dataclass
class Partition(Record):
    kind: Literal["none", "complete", "cyclic", "block"]
    dim: NonNegativeInt
    factor: PositiveInt
    banks: PositiveInt


@dataclass
class Memory(Record):
    id: Mem
    name_anon: Mem
    kind: Literal["arg_ram", "local_ram", "rom", "external"]
    read_ports: NonNegativeInt
    write_ports: NonNegativeInt
    partition: Partition


@dataclass
class Applied(Record):
    kind: Literal["array_partition", "loop_unroll", "interface"]
    mem_id: Mem | None = None
    loop_id: LoopId | None = None
    factor: NonNegativeInt | None = None
    dim: NonNegativeInt | None = None
    mode: str | None = None


@dataclass
class Pipeline(Record):
    kind: Literal["loop_pipeline"]
    loop_id: LoopId
    target_ii: PositiveInt


@dataclass
class Limit(Record):
    kind: Literal["latency", "resource_limit"]
    parameters: dict[str, str]
    loop_id: LoopId | None = None


@dataclass
class Pragmas(Record):
    applied: list[Applied]
    constraints: list[Pipeline | Limit]


@dataclass
class Profile(Record):
    source: Literal["dynamic", "static_est"]
    bb_counts: dict[BB, NonNegativeFloat]
    edge_probs: dict[str, Probability]
    tool_note: str


@dataclass
class CDFG(Record):
    schema_version: Version
    design_id: str
    top_function: str
    annotated_input_ir_ref: Literal["annotated_input_ir.ll"]
    annotated_input_ir_sha256: Digest
    cfg: CFG
    ops: list[Operation]
    dep_edges: list[Edge]
    loops: list[Loop]
    memories: list[Memory]
    pragmas: Pragmas
    profile: Profile

    @property
    def blocks(self) -> dict[str, BasicBlock]:
        return {b.id: b for b in self.cfg.basic_blocks}

    @property
    def by_id(self) -> dict[str, Operation]:
        return {op.id: op for op in self.ops}

"""Explicit block instances, exits, predicate definitions and auditable rewrites."""

from dataclasses import dataclass, field
from typing import Literal

from pydantic import NonNegativeFloat, NonNegativeInt, PositiveInt

from .cdfg import Edge, Incoming
from .common import BB, HB, Digest, Effect, LoopId, Op, Pred, Record, Token, Version


@dataclass
class Exclusion(Record):
    bb: BB
    score: NonNegativeFloat
    reason: Literal["cold", "large", "hazard"]


@dataclass
class Clone(Record):
    bb: BB
    clone_of: BB
    op_map: dict[Op, Op]  # instance -> original (including lowered terminators)


@dataclass
class Peel(Record):
    loop_id: LoopId
    peel_count: PositiveInt
    peeled_bbs: list[BB]
    residual_bbs: list[BB]


@dataclass
class Legalization(Record):
    tail_duplications: list[Clone]
    loop_peelings: list[Peel]
    peeled_clones: list[Clone]


@dataclass
class Route(Record):
    src: BB
    dst: BB
    sense: bool | None
    external: bool
    predicate: Pred


@dataclass
class Predicate(Record):
    id: Pred
    expr: str
    parent: Pred | None
    defining_op: Token | None
    sense: bool | None


@dataclass
class PHG(Record):
    root_pred: Pred
    nodes: list[Predicate]
    disjoint_pairs: list[tuple[Pred, Pred]]


@dataclass
class PredicatedOp(Record):
    id: Op
    orig_op_id: Op
    clone_of: Op | None
    bb_origin: BB
    bb: BB
    opcode: str
    bitwidth: NonNegativeInt
    fu_type: str
    predicate: Pred
    inputs: list[Token]
    output: Op | None
    side_effect: Effect
    phi_incoming: list[Incoming]


@dataclass(frozen=True)
class DAGEdge(Edge):
    kind: Literal["SSA_RAW", "MEM_RAW", "MEM_WAR", "MEM_WAW", "REG_WAW", "CTRL"]


@dataclass
class Pruned(Record):
    edge: DAGEdge
    proof_pair: tuple[Pred, Pred]


@dataclass
class DAG(Record):
    edges: list[DAGEdge]
    pruned_waw_edges: list[Pruned]


@dataclass
class Split(Record):
    join_bb: BB
    fast_pred: BB
    clone: Clone
    fsv_delta: float


@dataclass
class Promotion(Record):
    op_id: Op
    kind: Literal["Type 1", "Type 2", "Rename"]
    from_pred: Pred
    to_pred: Pred
    safety_passed: bool
    renamed_to: Op | None


@dataclass
class Merge(Record):
    kept: Op
    removed: Op
    predicates: tuple[Pred, Pred]
    to_pred: Pred


@dataclass
class Optimizations(Record):
    node_splits: list[Split] = field(default_factory=list)
    promotions: list[Promotion] = field(default_factory=list)
    mergings: list[Merge] = field(default_factory=list)


@dataclass
class Hyperblock(Record):
    id: HB
    entry_bb: BB
    selected_bbs: list[BB]
    excluded_bbs: list[Exclusion]
    scores: dict[BB, NonNegativeFloat]
    legalization: Legalization
    routes: list[Route]
    phg: PHG
    operations: list[PredicatedOp]
    pruned_dag: DAG
    optimizations: Optimizations


@dataclass
class Checks(Record):
    single_entry: bool
    acyclic_body: bool
    clone_provenance: bool
    phg_soundness: bool
    promotion_safety: bool
    waw_pruning_soundness: bool
    semantic_equivalence: bool

    @classmethod
    def uniform(cls, value: bool) -> "Checks":
        return cls(**{name: value for name in cls.__annotations__})


@dataclass
class GateReport(Record):
    passed: bool
    checks: Checks
    errors: list[str]


@dataclass
class Hyperblocks(Record):
    schema_version: Version
    design_id: str
    cdfg_sha256: Digest
    hyperblocks: list[Hyperblock]
    gate1_report: GateReport

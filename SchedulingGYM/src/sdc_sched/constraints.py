"""Scheduling semantics shared by the producer and independent Gate II replay."""

from collections import Counter, defaultdict
from graphlib import TopologicalSorter
from itertools import product

from ir.cdfg import CDFG, Edge, Loop, Operation
from ir.device import Cost, Device
from ir.hyperblock import Hyperblock, PredicatedOp
from ir.schedule import Binding

from .resources import (  # Public constraint helpers
    disjoint_predicates,
    max_clique_demand,
    resource_limits,
    resource_groups,
)

__all__ = [
    "chaining_paths",
    "dep_lat",
    "disjoint_predicates",
    "latency_limits",
    "max_clique_demand",
    "op_cost",
    "pipeline_targets",
    "resource_limits",
    "resource_groups",
    "recurrences",
    "loop_for",
    "duration",
]

CONTROL = set(
    "phi br ret bitcast ptrtoint inttoptr trunc zext sext getelementptr alloca addrspacecast".split()
)


def op_cost(op: PredicatedOp | Operation, device: Device) -> Cost:
    for width in (op.bitwidth, 0):
        if cost := device.operators.get(f"{op.fu_type}:{width}"):
            return cost
    if op.opcode in CONTROL:
        return Cost(0, 0, 0, 0, 0)
    # LLVM narrows induction variables (e.g. i6), while some boards start at i8.
    widths = [int(k.split(":")[1]) for k in device.operators if k.startswith(op.fu_type + ":")]
    wider = min((w for w in widths if w >= op.bitwidth), default=None)
    if wider is None:
        raise ValueError(f"no device cost for {op.fu_type}:{op.bitwidth}")
    return device.operators[f"{op.fu_type}:{wider}"]


def dep_lat(src: PredicatedOp, kind: str, device: Device) -> int:
    if kind in {"SSA_RAW", "CTRL"}:
        return op_cost(src, device).latency_cycles
    if kind == "MEM_RAW":
        return max(1, op_cost(src, device).latency_cycles)
    return {"MEM_WAW": 1, "MEM_WAR": 0, "REG_WAW": 0}[kind]


def duration(hb: Hyperblock, device: Device, cycles: dict[str, int]) -> int:
    return max(
        (cycles[o.id] + max(1, op_cost(o, device).latency_cycles) for o in hb.operations),
        default=0,
    )


def latency_limits(cdfg: CDFG) -> dict[str | None, tuple[int, int | None]]:
    """Intersect constraints in each scope. None denotes the top function."""
    limits = {}
    for c in cdfg.pragmas.constraints:
        if c.kind != "latency":
            continue
        low, high = limits.get(c.loop_id, (0, None))
        low = max(low, int(c.parameters.get("min", 0)))
        if "max" in c.parameters:
            bound = int(c.parameters["max"])
            high = bound if high is None else min(bound, high)
        limits[c.loop_id] = low, high
    return limits


def pipeline_targets(cdfg: CDFG) -> dict[str, int]:
    targets = {}
    for c in cdfg.pragmas.constraints:
        if c.kind == "loop_pipeline":
            targets[c.loop_id] = max(c.target_ii, targets.get(c.loop_id, 1))
    return targets


def loop_for(cdfg: CDFG, hb: Hyperblock, targets: dict[str, int]) -> Loop | None:
    for loop in cdfg.loops:
        if loop.id in targets and hb.entry_bb == loop.header_bb:
            origins = set(hb.selected_bbs) | {o.bb_origin for o in hb.operations}
            origins.update(c.clone_of for c in hb.legalization.tail_duplications)
            if not set(loop.body_bbs) <= origins:
                raise ValueError(f"{loop.id} spans multiple hyperblocks")
            return loop
    return None


def recurrences(loop: Loop, hb: Hyperblock) -> list[Edge]:
    """Lift original loop-carried endpoints to their scheduled instances."""
    instances = defaultdict(list)
    for op in hb.operations:
        instances[op.orig_op_id].append(op.id)
    result = []
    for e in loop.carried_dep_edges:
        if not instances[e.src] or not instances[e.dst] or e.distance <= 0:
            raise ValueError(f"{loop.id}: unmapped or invalid recurrence {e}")
        for src, dst in product(instances[e.src], instances[e.dst]):
            result.append(Edge(src, dst, e.kind, e.distance, e.may_alias))
    return result


def chaining_paths(
    hb: Hyperblock,
    device: Device,
    op_cycles_or_none: dict[str, int] | None,
    binding: dict[str, Binding] | None = None,
) -> dict[tuple[str, str], float]:
    """Return minimal over-clock endpoint pairs, or longest paths to each scheduled op."""
    cycles = op_cycles_or_none
    fanin = Counter(b.fu_id for b in (binding or {}).values())
    delay = {}
    for op in hb.operations:
        cost = op_cost(op, device)
        if cost.latency_cycles == 0:
            n = fanin[binding[op.id].fu_id] if binding and op.id in binding else 1
            delay[op.id] = cost.delay_ns + (n - 1) * device.mux_delay_model.per_fanin_ns
    preds = {v: set() for v in delay}
    succs = defaultdict(set)
    for e in hb.pruned_dag.edges:
        if e.kind == "REG_WAW" or e.src not in delay or e.dst not in delay:
            continue
        if cycles is None or cycles[e.src] == cycles[e.dst]:
            preds[e.dst].add(e.src)
            succs[e.src].add(e.dst)

    order = list(TopologicalSorter(preds).static_order())
    if cycles is not None:
        # Replay does not rely on any emitted cut. Include isolated zero-latency ops.
        longest = {}
        for v in order:
            prefix, start = max((longest[u] for u in preds[v]), default=(0.0, v))
            longest[v] = (prefix + delay[v], start)
        return {(u, v): d for v, (d, u) in longest.items()}

    cuts = {}
    for start in order:
        stack, seen = [(start, delay[start])], set()
        while stack:
            end, total = stack.pop()
            if (end, total) in seen:
                continue
            seen.add((end, total))
            if total > device.clock_period_ns + 1e-6:
                # Stopping here makes the prefix minimal. The suffix must also fit.
                if total - delay[start] <= device.clock_period_ns + 1e-6:
                    cuts[start, end] = max(total, cuts.get((start, end), 0))
                continue
            stack.extend((v, total + delay[v]) for v in succs[end])
    return cuts

"""Conservative intraiteration and loop-carried conflict analysis."""

from graphlib import TopologicalSorter
from itertools import combinations, product

from ir.cdfg import CDFG, Edge, Hazards, Operation


def conflict(a: Operation, b: Operation, distance: int) -> Edge | None:
    if a.mem_id and b.mem_id and a.mem_id != b.mem_id:
        return None
    if a.bank_id is not None and b.bank_id is not None and a.bank_id != b.bank_id:
        return None
    kind = {
        ("load", "store"): "MEM_WAR",
        ("store", "load"): "MEM_RAW",
        ("store", "store"): "MEM_WAW",
    }.get((a.opcode, b.opcode))
    if not kind:
        return None
    return Edge(a.id, b.id, kind, distance, bool(distance or a.inputs[-1] != b.inputs[-1]))


def analyze(g: CDFG) -> None:
    ops, blocks = g.by_id, g.blocks
    backs = {(b, loop.header_bb): loop for loop in g.loops for b in loop.latch_bbs}
    order = list(
        TopologicalSorter(
            {b.id: [p for p in b.preds if (p, b.id) not in backs] for b in blocks.values()}
        ).static_order()
    )
    accesses = []
    edges: dict[Edge, None] = {}
    for key in order:
        b = blocks[key]
        items = [ops[o] for o in b.op_ids]
        b.hazards = Hazards(
            any(o.side_effect == "call" for o in items),
            any(o.volatile or (o.side_effect in {"load", "store"} and not o.mem_id) for o in items),
            any(o.side_effect in {"store", "call"} or o.volatile for o in items),
        )
        for o in items:
            if o.side_effect in {"load", "store"}:
                accesses.append(o)
            for i, src in enumerate(o.inputs):
                if src not in ops:
                    continue
                loop = backs.get((o.phi_incoming[i].bb, key)) if o.is_phi else None
                edge = Edge(src, o.id, "SSA_RAW", int(loop is not None), False)
                edges[edge] = None
                if loop:
                    loop.carried_dep_edges.append(edge)
        for dst in b.succs:
            if (key, dst) not in backs:
                for target in blocks[dst].op_ids:
                    edges[Edge(b.op_ids[-1], target, "CTRL", 0, False)] = None
    for a, b in combinations(accesses, 2):
        if edge := conflict(a, b, 0):
            edges[edge] = None
    # TODO(phase2): Replace conservative distance=1 loop-carried MEM_* conflicts
    # with exact iteration-distance / alias analysis (e.g., LLVM ScalarEvolution
    # or HI_LoopDependenceAnalysis) so Modulo Scheduling RecMII is not inflated.
    for loop in g.loops:
        members = [o for o in accesses if o.bb in loop.body_bbs]
        for a, b in product(members, repeat=2):
            if edge := conflict(a, b, 1):
                loop.carried_dep_edges.append(edge)
                edges[edge] = None
    g.dep_edges = list(edges)

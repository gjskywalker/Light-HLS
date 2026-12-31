"""Intra-iteration and LLVM SCEV-backed loop-carried conflict analysis."""

import math
from graphlib import TopologicalSorter
from itertools import combinations, product

from ir.cdfg import CDFG, Edge, Hazards, Loop, Operation


def _ceil_div(x: int, y: int) -> int:
    return -((-x) // y)


def _edge_kind(a: Operation, b: Operation) -> str | None:
    return {
        ("load", "store"): "MEM_WAR",
        ("store", "load"): "MEM_RAW",
        ("store", "store"): "MEM_WAW",
    }.get((a.opcode, b.opcode))


def _compatible(a: Operation, b: Operation) -> bool:
    if a.mem_id and b.mem_id and a.mem_id != b.mem_id:
        return False
    if a.bank_id is not None and b.bank_id is not None and a.bank_id != b.bank_id:
        return False
    return True


def _same_affine_space(sa: dict | None, sb: dict | None) -> bool:
    if not sa or not sb or not (sa.get("affine") and sb.get("affine")):
        return False
    if sa["base"] != sb["base"] or sa["element_indexed"] != sb["element_indexed"]:
        return False
    if sa["element_indexed"] and sa["element_bytes"] != sb["element_bytes"]:
        return False
    return True


def _steps(scev: dict) -> dict[str, int]:
    return {t["loop_header"]: int(t["step"]) for t in scev.get("terms", []) if t["step"]}


def _solve_2d_distance(
    diff: int, step_outer: int, step_inner: int, trip_outer: int | None, trip_inner: int
) -> int | None:
    bound = trip_inner - 1
    if step_outer == 0:
        if diff % step_inner == 0 and abs(diff // step_inner) <= bound:
            return 1
        return None
    modulus = abs(step_inner)
    g = math.gcd(abs(step_outer), modulus)
    if diff % g != 0:
        return None
    step_d = modulus // g
    d0 = ((diff // g) * pow((step_outer // g) % step_d, -1, step_d)) % step_d
    num_lo = diff - bound * modulus
    num_hi = diff + bound * modulus
    if step_outer > 0:
        lo_d = _ceil_div(num_lo, step_outer)
        hi_d = num_hi // step_outer
    else:
        lo_d = _ceil_div(-num_hi, -step_outer)
        hi_d = (-num_lo) // (-step_outer)
    lo_d = max(1, lo_d)
    if trip_outer is not None:
        hi_d = min(trip_outer - 1, hi_d)
    if lo_d > hi_d:
        return None
    d = lo_d + (d0 - lo_d) % step_d
    return d if d <= hi_d else None


def _carried_distance(
    loop: Loop, sa: dict | None, sb: dict | None, by_header: dict[str, Loop]
) -> tuple[int, bool] | None:
    """Return (distance, may_alias), or None when provably loop-independent."""
    if not _same_affine_space(sa, sb):
        return (1, True)
    assert sa is not None and sb is not None
    steps_a, steps_b = _steps(sa), _steps(sb)
    body = set(loop.body_bbs)
    outer_headers = {h for h in (*steps_a, *steps_b) if h != loop.header_bb and h not in body}
    if any(steps_a.get(h, 0) != steps_b.get(h, 0) for h in outer_headers):
        return (1, True)
    step_l = steps_a.get(loop.header_bb, 0)
    if step_l != steps_b.get(loop.header_bb, 0):
        return (1, True)
    inner_headers = sorted({h for h in (*steps_a, *steps_b) if h != loop.header_bb and h in body})
    diff = int(sa["offset"]) - int(sb["offset"])
    if not inner_headers:
        if step_l == 0:
            return (1, False) if diff == 0 else None
        if diff % step_l != 0:
            return None
        d = diff // step_l
        if d <= 0 or (loop.trip_count_est is not None and d >= loop.trip_count_est):
            return None
        return (d, False)
    if len(inner_headers) == 1:
        inner = by_header.get(inner_headers[0])
        step_in = steps_a.get(inner_headers[0], 0)
        if (
            inner is not None
            and inner.trip_count_est is not None
            and step_in != 0
            and step_in == steps_b.get(inner_headers[0], 0)
        ):
            d = _solve_2d_distance(diff, step_l, step_in, loop.trip_count_est, inner.trip_count_est)
            return (d, False) if d is not None else None
    return (1, True)


def conflict(
    a: Operation, b: Operation, distance: int, sa: dict | None = None, sb: dict | None = None
) -> Edge | None:
    if not _compatible(a, b):
        return None
    kind = _edge_kind(a, b)
    if not kind:
        return None
    if distance == 0 and _same_affine_space(sa, sb) and _steps(sa) == _steps(sb):
        if int(sa["offset"]) != int(sb["offset"]):
            return None
        return Edge(a.id, b.id, kind, 0, False)
    return Edge(a.id, b.id, kind, distance, bool(distance or a.inputs[-1] != b.inputs[-1]))


def analyze(g: CDFG, access_scev: dict[str, dict] | None = None) -> None:
    ops, blocks = g.by_id, g.blocks
    scev = access_scev or {}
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
        if edge := conflict(a, b, 0, scev.get(a.id), scev.get(b.id)):
            edges[edge] = None
    by_header = {loop.header_bb: loop for loop in g.loops}
    for loop in g.loops:
        members = [o for o in accesses if o.bb in loop.body_bbs]
        for a, b in product(members, repeat=2):
            kind = _edge_kind(a, b)
            if not kind or not _compatible(a, b):
                continue
            resolved = _carried_distance(loop, scev.get(a.id), scev.get(b.id), by_header)
            if resolved is None:
                continue
            dist, alias = resolved
            edge = Edge(a.id, b.id, kind, dist, alias)
            loop.carried_dep_edges.append(edge)
            edges[edge] = None
    g.dep_edges = list(edges)

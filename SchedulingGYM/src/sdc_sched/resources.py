"""Port and FU demands with exact predicate-compatible cliques."""

from collections import defaultdict

from ir.cdfg import CDFG
from ir.device import Device
from ir.hyperblock import Hyperblock, PredicatedOp

Resource = tuple[str, ...] | tuple[str, str, int]
Groups = dict[Resource, tuple[int, list[PredicatedOp]]]


def resource_limits(cdfg: CDFG, device: Device) -> dict[Resource, int]:
    limits = {}
    for c in cdfg.pragmas.constraints:
        if c.kind != "resource_limit" or "limit" not in c.parameters:
            continue
        attrs = c.parameters
        fu = next(
            (attrs[k] for k in ("fu_type", "core", "variable", "instances") if k in attrs), None
        )
        if not fu:
            raise ValueError("missing FU name in resource limit")
        key = ("fu", fu, c.loop_id) if c.loop_id else ("fu", fu)
        cap = int(attrs["limit"])
        if cap < 1:
            raise ValueError(f"invalid resource capacity for {fu}")
        limits[key] = min(cap, limits.get(key, cap))
    for m in cdfg.memories:
        for b in range(m.partition.banks):
            limits["read", m.id, b] = m.read_ports or device.default_ports.read_ports
            limits["write", m.id, b] = m.write_ports or device.default_ports.write_ports
    return limits


def resource_groups(cdfg: CDFG, hb: Hyperblock, device: Device) -> Groups:
    limits = resource_limits(cdfg, device)
    ops, loops = cdfg.by_id, {loop.id: set(loop.body_bbs) for loop in cdfg.loops}
    banks = {m.id: m.partition.banks for m in cdfg.memories}
    groups = defaultdict(list)
    for op in hb.operations:
        key = ("fu", op.fu_type)
        if key in limits:
            groups[key].append(op)
        for lid, body in loops.items():
            if op.bb_origin in body and (*key, lid) in limits:
                groups[*key, lid].append(op)
        if op.side_effect not in {"load", "store"}:
            continue
        access = ops[op.orig_op_id]
        mem, bank = access.mem_id, access.bank_id
        if mem not in banks or (bank is not None and not 0 <= bank < banks[mem]):
            raise ValueError(f"invalid memory/bank for {op.id}")
        direction = "read" if op.side_effect == "load" else "write"
        for b in range(banks[mem]) if bank is None else (bank,):
            groups[direction, mem, b].append(op)
    return {k: (limits[k], users) for k, users in groups.items()}


def disjoint_predicates(hb: Hyperblock) -> set[tuple[str, str]]:
    pairs = set(hb.phg.disjoint_pairs)
    return pairs | {(v, u) for u, v in pairs}


def max_clique(
    ops_in_slot: list[PredicatedOp], disjoint: set[tuple[str, str]]
) -> list[PredicatedOp]:
    """Weighted Bron-Kerbosch. Operations with the same guard always occur together."""
    if not disjoint or len(ops_in_slot) <= 1:
        return list(ops_in_slot)
    groups = defaultdict(list)
    for op in ops_in_slot:
        groups[op.predicate].append(op)
    neighbors = {p: {q for q in groups if p != q and (p, q) not in disjoint} for p in groups}
    best = []

    def expand(chosen, candidates, excluded):
        nonlocal best
        if len(chosen) > len(best):
            best = chosen
        if not candidates or len(chosen) + sum(len(groups[p]) for p in candidates) <= len(best):
            return
        pivot = max(candidates | excluded, key=lambda p: (len(neighbors[p] & candidates), p))
        for p in sorted(candidates - neighbors[pivot]):
            expand(chosen + groups[p], candidates & neighbors[p], excluded & neighbors[p])
            candidates.remove(p)
            excluded.add(p)

    expand([], set(groups), set())
    return best


def max_clique_demand(ops_in_slot, disjoint) -> int:
    return len(max_clique(ops_in_slot, disjoint))


def slots(ops, cycles: dict[str, int], ii: int | None):
    result = defaultdict(list)
    for op in ops:
        t = cycles[op.id]
        result[t % ii if ii else t].append(op)
    return result

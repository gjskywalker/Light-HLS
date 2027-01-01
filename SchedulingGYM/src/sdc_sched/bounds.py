"""Longest-path, resource-aware ALAP and modulo lower bounds."""

from dataclasses import dataclass
from graphlib import TopologicalSorter

from ir.cdfg import Edge
from ir.device import Device
from ir.hyperblock import Hyperblock
from ir.schedule import SDCConstraint

from .constraints import chaining_paths, dep_lat, op_cost
from .resources import Groups, max_clique_demand


def base_constraints(hb: Hyperblock, device: Device) -> list[SDCConstraint]:
    ops = {o.id: o for o in hb.operations}
    hard = []
    for i, e in enumerate(hb.pruned_dag.edges):
        kind = "ctrl" if e.kind == "CTRL" else "data"
        lag = dep_lat(ops[e.src], e.kind, device)
        hard.append(SDCConstraint(f"{e.kind}_{i}", e.src, e.dst, -lag, kind))
    for u, v in sorted(chaining_paths(hb, device, None)):
        if u == v:
            raise ValueError(f"{u} alone exceeds the clock period")
        hard.append(SDCConstraint(f"chain_{u}_{v}", u, v, -1, "chaining"))
    return hard


def ceil_div(n: int, d: int) -> int:
    return (n + d - 1) // d


@dataclass
class Bounds:
    spans: dict[str, int]
    latency: int
    resource_ii: int
    recurrence_ii: int

    @property
    def serial(self) -> int:
        return sum(self.spans.values())


def lower_bounds(
    hb: Hyperblock,
    device: Device,
    hard: list[SDCConstraint],
    groups: Groups,
    disjoint: set[tuple[str, str]],
    carried: list[Edge],
) -> Bounds:
    ops = {o.id: o for o in hb.operations}
    spans = {v: max(1, op_cost(o, device).latency_cycles) for v, o in ops.items()}
    preds = {v: {} for v in ops}
    for c in hard:
        preds[c.v][c.u] = max(-c.rhs, preds[c.v].get(c.u, 0))
    order = list(TopologicalSorter(preds).static_order())

    def longest(source=None):
        starts = {}
        for v in order:
            if source is None or v == source:
                starts[v] = 0
            for u, lag in preds[v].items():
                if u in starts:
                    starts[v] = max(starts.get(v, 0), starts[u] + lag)
        return starts

    asap = longest()
    tail = spans.copy()
    for v in reversed(order):
        for u, lag in preds[v].items():
            tail[u] = max(tail[u], lag + tail[v])
    latency = max(tail.values(), default=0)
    resource_ii = 1
    for cap, users in groups.values():
        resource_ii = max(resource_ii, ceil_div(max_clique_demand(users, disjoint), cap))
        # Starts with tail >= d must fit by ALAP L-d. Apply the pigeonhole
        # bound also to every suffix of the ASAP release times.
        for times, adjustment in ((tail, -1), (asap, 0)):
            for t in {times[o.id] for o in users}:
                subset = [o for o in users if times[o.id] >= t]
                slots = ceil_div(max_clique_demand(subset, disjoint), cap)
                latency = max(latency, t + slots + adjustment)

    recurrence_ii = 1
    for edge in carried:
        offset = longest(edge.dst).get(edge.src)
        if offset is not None:
            lag = dep_lat(ops[edge.src], edge.kind, device)
            recurrence_ii = max(recurrence_ii, ceil_div(lag + offset, edge.distance))
    return Bounds(spans, latency, resource_ii, recurrence_ii)

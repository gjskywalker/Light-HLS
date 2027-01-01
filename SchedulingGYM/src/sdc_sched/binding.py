"""LegUp-style timing- and MUX-cost-aware Weighted Bipartite Matching binding.

Reference: Canis et al. (FPGA 2011 / TACO 2013), LegUp resource binding,
paired with min-latency slack leveling prior to binding.
"""

from collections import defaultdict

from ir.cdfg import CDFG
from ir.device import Device
from ir.hyperblock import Hyperblock, PredicatedOp
from ir.schedule import Binding, HBSchedule

from .constraints import chaining_paths, op_cost
from .metrics import mux_lut_cost
from .resources import (
    disjoint_predicates,
    max_clique_demand,
    resource_groups,
    resource_limits,
    slots,
)
from .solver import ZERO


def _unit_score(op: PredicatedOp, device: Device) -> int:
    cost = op_cost(op, device)
    return cost.lut + 10 * cost.dsp


def _timing_ok(
    hb: Hyperblock, device: Device, cycles: dict[str, int], binding: dict[str, Binding] | None
) -> bool:
    paths = chaining_paths(hb, device, cycles, binding)
    return all(delay <= device.clock_period_ns + 1e-6 for delay in paths.values())


def _holds_formulation(row: HBSchedule, cycles: dict[str, int]) -> bool:
    vals = {**cycles, ZERO: 0, "__L__": row.latency_cycles}
    if any(vals[c.u] - vals[c.v] > c.rhs for c in row.sdc_constraints):
        return False
    return all(
        any(vals[a.u] - vals[a.v] <= a.rhs for a in clause.atoms) for clause in row.sat_clauses
    )


def _hungarian_max(weights: list[list[int]]) -> list[int]:
    """Exact maximum-weight matching for an n x m nonnegative matrix (returns col per row or -1)."""
    n = len(weights)
    m = len(weights[0]) if n else 0
    if not n or not m:
        return [-1] * n
    size = max(n, m)
    cost = [[0] * (size + 1) for _ in range(size + 1)]
    top = max((max(row) for row in weights), default=0)
    for i in range(size):
        for j in range(size):
            w = weights[i][j] if i < n and j < m else 0
            cost[i + 1][j + 1] = top - w
    u = [0] * (size + 1)
    v = [0] * (size + 1)
    p = [0] * (size + 1)
    way = [0] * (size + 1)
    for i in range(1, size + 1):
        p[0] = i
        j0 = 0
        minv = [10**18] * (size + 1)
        used = [False] * (size + 1)
        while True:
            used[j0] = True
            i0 = p[j0]
            delta = 10**18
            j1 = 0
            for j in range(1, size + 1):
                if used[j]:
                    continue
                cur = cost[i0][j] - u[i0] - v[j]
                if cur < minv[j]:
                    minv[j] = cur
                    way[j] = j0
                if minv[j] < delta:
                    delta = minv[j]
                    j1 = j
            for j in range(size + 1):
                if used[j]:
                    u[p[j]] += delta
                    v[j] -= delta
                else:
                    minv[j] -= delta
            j0 = j1
            if p[j0] == 0:
                break
        while True:
            j1 = way[j0]
            p[j0] = p[j1]
            j0 = j1
            if j0 == 0:
                break
    match = [-1] * n
    for j in range(1, size + 1):
        if 1 <= p[j] <= n and j <= m and weights[p[j] - 1][j - 1] > 0:
            match[p[j] - 1] = j - 1
    return match


def level_schedule(
    cdfg: CDFG, hb: Hyperblock, device: Device, row: HBSchedule, ii: int | None
) -> dict[str, int]:
    """Shift costly ops within slack to lower peak same-(fu_type, bitwidth) concurrency."""
    cycles = dict(row.op_cycles)
    if ii == 1 or row.latency_cycles <= 1:
        return cycles
    disjoint = disjoint_predicates(hb)
    groups = resource_groups(cdfg, hb, device)
    costly = [o for o in hb.operations if _unit_score(o, device) > 0]
    if len(costly) <= 1:
        return cycles
    by_kind = defaultdict(list)
    for o in costly:
        by_kind[o.fu_type, o.bitwidth].append(o)

    def peak_cost(cur: dict[str, int]) -> tuple[int, int]:
        total = spread = 0
        for (ft, bw), members in by_kind.items():
            score = _unit_score(members[0], device)
            slot_demands = [
                max_clique_demand(g, disjoint) for g in slots(members, cur, ii).values()
            ]
            total += max(slot_demands) * score
            spread += sum(d * d for d in slot_demands)
        return total, spread

    def feasible(cur: dict[str, int]) -> bool:
        if not _holds_formulation(row, cur) or not _timing_ok(hb, device, cur, None):
            return False
        for limit, users in groups.values():
            for group in slots(users, cur, ii).values():
                if max_clique_demand(group, disjoint) > limit:
                    return False
        return True

    best_score = peak_cost(cycles)
    order = sorted(costly, key=lambda o: (-_unit_score(o, device), o.id))
    for _ in range(2):
        improved = False
        for op in order:
            span = max(1, op_cost(op, device).latency_cycles)
            max_t = row.latency_cycles - span
            cur_t = cycles[op.id]
            best_t = cur_t
            for cand in range(max_t + 1):
                if cand == cur_t:
                    continue
                cycles[op.id] = cand
                if feasible(cycles):
                    score = peak_cost(cycles)
                    if score < best_score:
                        best_score, best_t = score, cand
            cycles[op.id] = best_t
            if best_t != cur_t:
                improved = True
        if not improved:
            break
    return cycles


def _slot_lanes(
    group: list[PredicatedOp],
    disjoint: set[tuple[str, str]],
    unit_score: int,
    cap: int | None = None,
) -> list[list[PredicatedOp]]:
    """Pack pairwise-disjoint ops in one slot when sharing saves cost or enforces a hard FU cap."""
    lanes: list[list[PredicatedOp]] = []
    for op in group:
        best_idx = -1
        best_gain = -10**9 if cap is not None and len(lanes) >= cap else 0
        for idx, lane in enumerate(lanes):
            if any((op.predicate, other.predicate) not in disjoint for other in lane):
                continue
            delta_mux = mux_lut_cost([*lane, op]) - mux_lut_cost(lane)
            gain = unit_score - delta_mux
            if gain > best_gain:
                best_gain, best_idx = gain, idx
        if best_idx >= 0:
            lanes[best_idx].append(op)
        else:
            lanes.append([op])
    return lanes


def _fu_cap(cdfg: CDFG, hb: Hyperblock, device: Device, fu_type: str) -> int | None:
    limits = resource_limits(cdfg, device)
    caps = []
    if ("fu", fu_type) in limits:
        caps.append(limits["fu", fu_type])
    origins = {o.bb_origin for o in hb.operations}
    for loop in cdfg.loops:
        if ("fu", fu_type, loop.id) in limits and origins & set(loop.body_bbs):
            caps.append(limits["fu", fu_type, loop.id])
    return min(caps) if caps else None


def bind_hb(
    cdfg: CDFG, hb: Hyperblock, device: Device, cycles: dict[str, int], ii: int | None
) -> dict[str, Binding] | None:
    """LegUp-style per-slot Weighted Bipartite Matching with MUX timing & LUT net-gain checks."""
    disjoint = disjoint_predicates(hb)
    by_kind = defaultdict(list)
    for op in hb.operations:
        if _unit_score(op, device) > 0:
            by_kind[op.fu_type, op.bitwidth].append(op)
    if not by_kind:
        return None
    binding: dict[str, Binding] = {}
    for (ft, bw), members in sorted(by_kind.items()):
        unit_score = _unit_score(members[0], device)
        cap = _fu_cap(cdfg, hb, device, ft)
        units: list[list[PredicatedOp]] = []
        unit_ids: list[str] = []

        def assign_new(ops_list: list[PredicatedOp]) -> None:
            idx = len(units)
            fu_id = f"{hb.id}_{ft}_{bw}_u{idx}"
            clique_id = f"c_{idx}"
            units.append(list(ops_list))
            unit_ids.append(fu_id)
            for op in ops_list:
                binding[op.id] = Binding(fu_id, clique_id)

        by_slot = slots(members, cycles, ii)
        for t in sorted(by_slot):
            raw_lanes = _slot_lanes(by_slot[t], disjoint, unit_score, cap)
            # Split any intra-slot lane whose MUX delay would violate clock_period_ns.
            lanes: list[list[PredicatedOp]] = []
            for lane in raw_lanes:
                if len(lane) > 1:
                    probe = dict(binding)
                    for op in lane:
                        probe[op.id] = Binding("__probe__")
                    if not _timing_ok(hb, device, cycles, probe):
                        lanes.extend([[op] for op in lane])
                        continue
                lanes.append(lane)
            if not units:
                for lane in lanes:
                    assign_new(lane)
                continue
            must_share = cap is not None and len(units) >= cap
            weights = []
            for lane in lanes:
                lane_mux = mux_lut_cost(lane)
                row_w = []
                for u_idx, u_ops in enumerate(units):
                    delta_mux = mux_lut_cost([*u_ops, *lane]) - mux_lut_cost(u_ops)
                    gain = (unit_score + lane_mux) - delta_mux
                    if gain <= 0 and not must_share:
                        row_w.append(0)
                        continue
                    probe = dict(binding)
                    fu_id = unit_ids[u_idx]
                    for op in lane:
                        probe[op.id] = Binding(fu_id, f"c_{u_idx}")
                    if not _timing_ok(hb, device, cycles, probe):
                        row_w.append(0)
                        continue
                    # LegUp tie-break: maximize net LUT+DSP gain (shifted positive when cap binds).
                    base_w = (gain + 10**6) if must_share else gain
                    row_w.append(base_w * 1024 + max(0, 512 - len(u_ops)))
                weights.append(row_w)
            matched = _hungarian_max(weights)
            for l_idx, lane in enumerate(lanes):
                u_idx = matched[l_idx]
                if u_idx >= 0:
                    fu_id = unit_ids[u_idx]
                    trial = dict(binding)
                    for op in lane:
                        trial[op.id] = Binding(fu_id, f"c_{u_idx}")
                    if _timing_ok(hb, device, cycles, trial):
                        binding = trial
                        units[u_idx].extend(lane)
                        continue
                assign_new(lane)
        if cap is not None and len(units) > cap:
            # MUX delay prevented timing-safe sharing within the hard FU cap under this schedule.
            for op in members:
                binding.pop(op.id, None)
    return binding or None

"""Dai, Liu & Zhang (FPGA 2018) joint SDC+SAT, extended to modulo resource slots."""

from itertools import combinations
from time import monotonic

from ir.cdfg import CDFG, Loop
from ir.device import Device
from ir.hyperblock import Hyperblock
from ir.schedule import DiffAtom, HBSchedule, SATClause, SDCConstraint

from .bounds import base_constraints, lower_bounds
from .constraints import dep_lat, duration, recurrences
from .resources import Groups, disjoint_predicates, max_clique, resource_groups, slots
from .solver import ZERO, Formulation, SDCSATSolver


def separation(
    groups: Groups,
    disjoint: set[tuple[str, str]],
    cycles: dict[str, int],
    ii: int | None,
    index: int,
) -> SATClause | None:
    """Exclude exactly the observed relative shifts of one minimal conflicting clique."""
    for key, (cap, users) in groups.items():
        for group in slots(users, cycles, ii).values():
            if len(group) <= cap:
                continue
            clique = max_clique(group, disjoint)
            if len(clique) <= cap:
                continue
            atoms = []
            for a, b in combinations(clique[: cap + 1], 2):
                u, v = a.id, b.id
                shift = cycles[u] - cycles[v]  # zero, or a multiple of II
                atoms.extend([DiffAtom(u, v, shift - 1), DiffAtom(v, u, -shift - 1)])
            kind = "modulo" if ii else "resource" if key[0] == "fu" else "port"
            return SATClause(f"{kind}_{index}", kind, atoms)
    return None


def schedule_hb(
    cdfg: CDFG,
    hb: Hyperblock,
    device: Device,
    loop: Loop | None,
    target_ii: int,
    limits: tuple[int, int | None],
    *,
    timeout_s: float = 10.0,
) -> tuple[HBSchedule, int | None]:
    deadline = monotonic() + timeout_s
    solver = SDCSATSolver()
    base = base_constraints(hb, device)
    groups = resource_groups(cdfg, hb, device)
    disjoint = disjoint_predicates(hb)
    carried = recurrences(loop, hb) if loop else []
    bounds = lower_bounds(hb, device, base, groups, disjoint, carried)
    ops = {op.id: op for op in hb.operations}
    objective = dict.fromkeys(ops, 1)
    for v, span in bounds.spans.items():
        base.append(SDCConstraint(f"finish_{v}", v, "__L__", -span, "latency"))

    def solve(hard, clauses):
        problem = Formulation([*ops, "__L__"], hard, clauses, objective=objective)
        result = solver.solve_typed(problem, timeout_s=deadline - monotonic())
        if result.status == "timeout":
            raise TimeoutError(f"{hb.id}: scheduling deadline exceeded")
        if result.status == "error":
            raise ValueError(f"{hb.id}: {result.error}")
        return result

    low, high = limits
    if not ops and low:
        raise ValueError(f"{hb.id}: empty block cannot meet minimum latency")
    first = max(target_ii, bounds.resource_ii, bounds.recurrence_ii) if loop else 0
    # An II at least the serial duration permits a completely nonoverlapping schedule.
    last = max(first, bounds.serial, low) if loop else 0
    for candidate in range(first, last + 1):
        ii = candidate or None
        hard = base.copy()
        for i, e in enumerate(carried):
            rhs = candidate * e.distance - dep_lat(ops[e.src], e.kind, device)
            hard.append(SDCConstraint(f"rec_{i}", e.src, e.dst, rhs, "modulo"))
        # A positive recurrence cycle cannot be repaired by increasing L.
        initial = solve(hard, [])
        if initial.status == "unsat":
            continue
        start = max(low, bounds.latency, initial.values["__L__"])
        # Fixing residues costs at most II-1 extra cycles per operation on
        # a simple longest path. Learned clauses remain valid as L grows.
        stop = max(low, bounds.serial) + len(ops) * ((ii or 1) - 1)
        if high is not None:
            stop = min(high, stop)
        learned = []
        if low > bounds.latency:
            atoms = [DiffAtom(ZERO, v, span - low) for v, span in bounds.spans.items()]
            learned.append(SATClause("minimum_latency", "aux", atoms))
        for horizon in range(start, stop + 1):
            bounded = hard + [
                SDCConstraint(f"latest_{v}", v, ZERO, horizon - span, "latency")
                for v, span in bounds.spans.items()
            ]
            while True:
                result = solve(bounded, learned)
                if result.status == "unsat":
                    break
                cycles = {v: result.values[v] for v in ops}
                conflict = separation(groups, disjoint, cycles, ii, len(learned))
                if conflict is None:
                    latency = duration(hb, device, cycles)
                    return HBSchedule(hb.id, latency, cycles, bounded, learned, objective), ii
                learned.append(conflict)
    raise ValueError(f"{hb.id}: no feasible schedule within latency limits {limits}")

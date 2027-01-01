"""Independent replay of schedule legality. No scheduler state or saved verdict is used."""

import re
from collections import Counter, defaultdict
from pathlib import Path

from pydantic import ValidationError

from ir.cdfg import CDFG
from ir.device import Device
from ir.hyperblock import Hyperblocks
from ir.schedule import Gate2Checks, Gate2Report, Schedule, ScheduleMetrics, SDCConstraint
from ir.validation import adapter, digest, read, serialize

from .constraints import (
    chaining_paths,
    dep_lat,
    duration,
    latency_limits,
    loop_for,
    pipeline_targets,
    recurrences,
)
from .metrics import compute_metrics
from .resources import (
    disjoint_predicates,
    max_clique_demand,
    resource_groups,
    resource_limits,
    slots,
)
from .solver import ZERO, Formulation, SDCSATSolver


def require(ok, message):
    if not ok:
        raise ValueError(message)


def _formulation(row):
    values = {**row.op_cycles, ZERO: 0, "__L__": row.latency_cycles}
    hard, clauses = row.sdc_constraints, row.sat_clauses
    atoms = [*hard, *(a for c in clauses for a in c.atoms)]
    extra = {v for a in atoms for v in (a.u, a.v)} - values.keys()
    if extra:
        # Auxiliary variables have no field in op_cycles. Check for a single
        # common extension, fixing every submitted cycle and L to its value.
        require(
            not any(re.fullmatch(r"op_[0-9]+", v) for v in extra),
            "unknown operation in formulation",
        )
        pins = [SDCConstraint(f"pin_{v}", ZERO, v, -t, "aux") for v, t in values.items()]
        f = Formulation([*values, *sorted(extra)], hard + pins, clauses, upper_bounds=values)
        result = SDCSATSolver().solve_typed(f)
        require(
            result.status == "sat", f"no auxiliary witness: {result.error or result.unsat_core}"
        )
        return

    def holds(a):
        return values[a.u] - values[a.v] <= a.rhs

    for c in hard:
        require(holds(c), f"violated inequality {c.name}")
    for c in clauses:
        require(any(map(holds, c.atoms)), f"unsatisfied clause {c.name}")


def _capacity(g, hb, device, row, ii):
    disjoint = disjoint_predicates(hb)
    for key, (limit, ops) in resource_groups(g, hb, device).items():
        for t, group in slots(ops, row.op_cycles, ii).items():
            demand = max_clique_demand(group, disjoint)
            require(demand <= limit, f"{key} slot {t}: demand {demand} > {limit}")


def _binding(g, hb, device, row, ii):
    ops = {o.id: o for o in hb.operations}
    bindings = defaultdict(list)
    for v, b in (row.resource_binding or {}).items():
        require(v in ops, f"unknown bound op {v}")
        bindings[b.fu_id].append(ops[v])
    disjoint = disjoint_predicates(hb)
    for fu, users in bindings.items():
        require(
            len({(o.fu_type, o.bitwidth) for o in users}) == 1, f"incompatible operations on {fu}"
        )
        for t, group in slots(users, row.op_cycles, ii).items():
            require(max_clique_demand(group, disjoint) <= 1, f"binding conflict on {fu} slot {t}")
    if bindings:
        limits = resource_limits(g, device)
        loops = {loop.id: set(loop.body_bbs) for loop in g.loops}
        for key, cap in limits.items():
            if key[0] != "fu":
                continue
            ft = key[1]
            body = loops[key[2]] if len(key) == 3 else None
            used = {
                fu
                for fu, users in bindings.items()
                if users[0].fu_type == ft
                and (body is None or any(o.bb_origin in body for o in users))
            }
            require(len(used) <= cap, f"bound {ft} units {len(used)} > limit {cap}")


def _dependencies(g, hb, device, row, loop_ii):
    ops = {o.id: o for o in hb.operations}
    cycles = row.op_cycles
    loop = loop_for(g, hb, loop_ii)

    def check(e, allowance):
        lag = dep_lat(ops[e.src], e.kind, device)
        require(cycles[e.src] + lag <= cycles[e.dst] + allowance, f"violated {e}")

    for e in hb.pruned_dag.edges:
        check(e, 0)
    if loop:
        for e in recurrences(loop, hb):
            check(e, loop_ii[loop.id] * e.distance)


def _directives(g, blocks, schedule):
    targets = pipeline_targets(g)
    rows = {r.hb_id: r for r in schedule.hb_schedules}
    loops = {loop.id: loop for loop in g.loops}
    headers = {h.entry_bb: h for h in blocks}
    require(targets.keys() <= schedule.loop_ii.keys(), "missing pipeline II")
    for lid, ii in schedule.loop_ii.items():
        require(type(ii) is int and ii >= targets.get(lid, 1), f"invalid II for {lid}")
        hb = headers[loops[lid].header_bb]
        require(loop_for(g, hb, schedule.loop_ii) == loops[lid], f"invalid pipeline {lid}")
    for lid, (low, high) in latency_limits(g).items():
        if lid is None:
            length = sum(r.latency_cycles for r in rows.values())
        else:
            length = rows[headers[loops[lid].header_bb].id].latency_cycles
        require(
            low <= length and (high is None or length <= high), f"latency limit for {lid}: {length}"
        )


def verify_and_measure(
    cdfg: CDFG,
    hyperblocks: Hyperblocks,
    device: Device,
    schedule: Schedule,
    *,
    cdfg_bytes: bytes | None = None,
    hyperblock_bytes: bytes | None = None,
    device_bytes: bytes | None = None,
) -> tuple[Gate2Report, ScheduleMetrics | None]:
    checks, errors = Gate2Checks.uniform(True), []
    blocks = hyperblocks.hyperblocks
    rows = {r.hb_id: r for r in schedule.hb_schedules}

    def check(name, action, prefix=""):
        try:
            action()
        except (KeyError, TypeError, AttributeError, ValueError, IndexError, RecursionError) as exc:
            setattr(checks, name, False)
            errors.append(f"{name}: {prefix}{exc}")

    def identity():
        require(schedule.design_id == cdfg.design_id == hyperblocks.design_id, "design mismatch")
        require(
            schedule.cdfg_sha256
            == hyperblocks.cdfg_sha256
            == digest(cdfg_bytes if cdfg_bytes is not None else serialize(cdfg)),
            "CDFG digest mismatch",
        )
        require(
            schedule.hyperblock_sha256
            == digest(hyperblock_bytes if hyperblock_bytes is not None else serialize(hyperblocks)),
            "hyperblock digest mismatch",
        )
        require(
            schedule.device_sha256
            == digest(device_bytes if device_bytes is not None else serialize(device)),
            "device digest mismatch",
        )
        counts = Counter(r.hb_id for r in schedule.hb_schedules)
        require(
            len(rows) == len(blocks) and counts == {h.id: 1 for h in blocks}, "HB coverage mismatch"
        )

    check("identity_and_coverage", identity)
    check("dependency_legality", lambda: _directives(cdfg, blocks, schedule))
    iis = {
        loop.header_bb: schedule.loop_ii.get(loop.id)
        for loop in cdfg.loops
        if loop.id in schedule.loop_ii
    }
    for hb in blocks:
        if hb.id not in rows:
            continue
        row, ii = rows[hb.id], iis.get(hb.entry_bb)
        prefix = f"{hb.id}: "

        def coverage():
            require(
                set(row.op_cycles) == {o.id for o in hb.operations}, "operation coverage mismatch"
            )
            require(all(type(t) is int and t >= 0 for t in row.op_cycles.values()), "invalid cycle")
            require(
                type(row.latency_cycles) is int
                and row.latency_cycles >= duration(hb, device, row.op_cycles),
                "invalid latency",
            )

        def timing():
            paths = chaining_paths(hb, device, row.op_cycles, row.resource_binding)
            for pair, delay in paths.items():
                require(
                    delay <= device.clock_period_ns + 1e-6,
                    f"{pair} delay {delay:g} ns exceeds clock",
                )

        check("identity_and_coverage", coverage, prefix)
        check(
            "dependency_legality",
            lambda: _dependencies(cdfg, hb, device, row, schedule.loop_ii),
            prefix,
        )
        check("timing_chaining", timing, prefix)
        check("resource_and_port_capacity", lambda: _capacity(cdfg, hb, device, row, ii), prefix)
        check("binding_consistency", lambda: _binding(cdfg, hb, device, row, ii), prefix)
        check("formulation_soundness", lambda: _formulation(row), prefix)
    metrics = None if errors else compute_metrics(cdfg, hyperblocks, device, schedule)
    return Gate2Report(not errors, checks, errors), metrics


def verify(
    cdfg: CDFG, hyperblocks: Hyperblocks, device: Device, schedule: Schedule, **inputs
) -> Gate2Report:
    return verify_and_measure(cdfg, hyperblocks, device, schedule, **inputs)[0]


def read_inputs(cdfg: Path, hyperblock: Path, device: Path):
    """Decode and hash the same snapshots even if the input files change during replay."""
    g, h, d = (p.read_bytes() for p in (cdfg, hyperblock, device))
    return (
        adapter(CDFG).validate_json(g, strict=True),
        adapter(Hyperblocks).validate_json(h, strict=True),
        adapter(Device).validate_json(d, strict=True),
        dict(cdfg_bytes=g, hyperblock_bytes=h, device_bytes=d),
    )


def verify_files(cdfg: Path, hyperblock: Path, device: Path, schedule: Path) -> Gate2Report:
    try:
        g, h, d, inputs = read_inputs(cdfg, hyperblock, device)
        return verify(g, h, d, read(schedule, Schedule), **inputs)
    except ValidationError as exc:
        messages = [f"{e['loc']}: {e['msg']}" for e in exc.errors(include_input=False)]
        return Gate2Report(False, Gate2Checks.uniform(False), messages)

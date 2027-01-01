"""Deterministic profile-weighted time and per-hyperblock hardware estimates."""

from collections import defaultdict

from ir.cdfg import CDFG, Loop
from ir.device import Device
from ir.hyperblock import Hyperblock, Hyperblocks, PredicatedOp
from ir.schedule import HBSchedule, Schedule, ScheduleMetrics

from .constraints import op_cost
from .resources import disjoint_predicates, max_clique_demand, slots


def mux_lut_cost(users: list[PredicatedOp]) -> int:
    """Estimate input steering MUX LUTs for a shared FU on 6-LUT FPGAs.

    Two 2:1 MUX bits sharing a select line fit in one 6-LUT (~ceil(w / 2) LUTs
    per extra distinct source on each operand port). Common inputs need no MUX.
    """
    if len(users) <= 1:
        return 0
    width = max(o.bitwidth for o in users)
    if width <= 0:
        return 0
    per_extra = (width + 1) // 2
    arity = max((len(o.inputs) for o in users), default=0)
    total = 0
    for idx in range(arity):
        distinct = len({o.inputs[idx] for o in users if idx < len(o.inputs)})
        if distinct > 1:
            total += (distinct - 1) * per_extra
    return total


def _cycles(g: CDFG, hb: Hyperblock, row: HBSchedule, loop: Loop | None, ii: int | None) -> float:
    blocks = g.blocks
    frequency = blocks[hb.entry_bb].exec_freq
    if loop is None:
        return frequency * max(1, row.latency_cycles)
    trip = loop.trip_count_est
    if trip is None:
        parent = next((item for item in g.loops if item.id == loop.parent_loop), None)
        outer = blocks[parent.header_bb if parent else g.cfg.entry_bb].exec_freq
        if outer <= 0 or hb.entry_bb == g.cfg.entry_bb or frequency < outer:
            return frequency * ii
        trip = frequency / outer
    invocations = max(1.0, frequency / trip)
    return invocations * (ii * max(trip - 1, 0) + row.latency_cycles)


def _hardware(hb: Hyperblock, row: HBSchedule, device: Device, ii: int | None):
    disjoint = disjoint_predicates(hb)
    bound, unbound = defaultdict(list), defaultdict(list)
    for op in hb.operations:
        binding = (row.resource_binding or {}).get(op.id)
        if binding:
            bound[binding.fu_id].append(op)
        else:
            unbound[op.fu_type, op.bitwidth].append(op)
    for users in bound.values():
        costs = [op_cost(op, device) for op in users]
        lut = max(c.lut for c in costs)
        ff = max(c.ff for c in costs)
        dsp = max(c.dsp for c in costs)
        if lut or dsp:
            lut += mux_lut_cost(users)
        yield lut, ff, dsp
    for ops in unbound.values():
        demand = max(
            max_clique_demand(group, disjoint) for group in slots(ops, row.op_cycles, ii).values()
        )
        cost = op_cost(ops[0], device)
        yield demand * cost.lut, demand * cost.ff, demand * cost.dsp


def compute_metrics(
    cdfg: CDFG, hyperblocks: Hyperblocks, device: Device, schedule: Schedule
) -> ScheduleMetrics:
    """Ignore the submitted metrics and aggregate costs across hyperblocks."""
    rows = {row.hb_id: row for row in schedule.hb_schedules}
    loops = {loop.header_bb: loop for loop in cdfg.loops if loop.id in schedule.loop_ii}
    total, lut, ff, dsp = 0.0, 0, 0, 0
    for hb in hyperblocks.hyperblocks:
        row = rows[hb.id]
        loop = loops.get(hb.entry_bb)
        ii = schedule.loop_ii[loop.id] if loop else None
        total += _cycles(cdfg, hb, row, loop, ii)
        for a, b, c in _hardware(hb, row, device, ii):
            lut += a
            ff += b
            dsp += c
    return ScheduleMetrics(total, lut, ff, dsp)

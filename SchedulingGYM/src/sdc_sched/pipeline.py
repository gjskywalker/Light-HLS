"""Stage II reference pipeline. File identities always use the original bytes."""

import math
from pathlib import Path
from time import monotonic

from ir.cdfg import CDFG
from ir.device import Device
from ir.hyperblock import Hyperblocks
from ir.schedule import Gate2Checks, Gate2Report, Schedule, ScheduleMetrics
from ir.validation import digest, serialize

from .binding import bind_hb, level_schedule
from .constraints import latency_limits, loop_for, pipeline_targets
from .gate2 import read_inputs, verify_and_measure
from .sdc_sat import schedule_hb


def build(
    cdfg: CDFG,
    hyperblocks: Hyperblocks,
    device: Device,
    *,
    cdfg_bytes: bytes | None = None,
    hyperblock_bytes: bytes | None = None,
    device_bytes: bytes | None = None,
    timeout_s: float = 10.0,
) -> Schedule:
    if not math.isfinite(timeout_s) or timeout_s <= 0:
        raise ValueError("timeout must be finite and positive")
    deadline = monotonic() + timeout_s
    targets, limits = pipeline_targets(cdfg), latency_limits(cdfg)
    local = {loop.header_bb: limits[loop.id] for loop in cdfg.loops if loop.id in limits}
    rows, iis = [], {}

    def schedule(hb, bounds):
        loop = loop_for(cdfg, hb, targets)
        row, ii = schedule_hb(
            cdfg,
            hb,
            device,
            loop,
            targets[loop.id] if loop else 1,
            bounds,
            timeout_s=deadline - monotonic(),
        )
        if loop:
            iis[loop.id] = ii
        return row

    for hb in hyperblocks.hyperblocks:
        rows.append(schedule(hb, local.get(hb.entry_bb, (0, None))))

    # Function LATENCY refers to a static traversal, distinct from profile-weighted
    # execution time. Meet a minimum by delaying real operations, never padding L.
    low, high = limits.get(None, (0, None))
    total = sum(r.latency_cycles for r in rows)
    # A larger II may shorten an iteration. The non-modulo optimum gives
    # the minimum possible length when iterations need not overlap.
    for i, hb in enumerate(hyperblocks.hyperblocks):
        if high is None or total <= high:
            break
        if loop_for(cdfg, hb, targets) is None:
            continue
        bounds = local.get(hb.entry_bb, (0, None))
        shortest, _ = schedule_hb(
            cdfg, hb, device, None, 1, bounds, timeout_s=deadline - monotonic()
        )
        old = rows[i].latency_cycles
        cap = max(shortest.latency_cycles, old - (total - high))
        if cap < old:
            rows[i] = schedule(hb, (bounds[0], cap))
            total += rows[i].latency_cycles - old

    for i, hb in enumerate(hyperblocks.hyperblocks):
        if total >= low:
            break
        old = rows[i].latency_cycles
        _, cap = local.get(hb.entry_bb, (0, None))
        extra = low - total if cap is None else min(cap - old, low - total)
        if hb.operations and extra > 0:
            rows[i] = schedule(hb, (old + extra, cap))
            total += rows[i].latency_cycles - old
    if total < low or (high is not None and total > high):
        raise ValueError(f"function latency {total} outside limits {(low, high)}")

    by_header = {loop.header_bb: iis[loop.id] for loop in cdfg.loops if loop.id in iis}
    for hb, row in zip(hyperblocks.hyperblocks, rows):
        ii = by_header.get(hb.entry_bb)
        row.op_cycles = level_schedule(cdfg, hb, device, row, ii)
        row.resource_binding = bind_hb(cdfg, hb, device, row.op_cycles, ii)

    inputs = (
        cdfg_bytes if cdfg_bytes is not None else serialize(cdfg),
        hyperblock_bytes if hyperblock_bytes is not None else serialize(hyperblocks),
        device_bytes if device_bytes is not None else serialize(device),
    )
    result = Schedule(
        "1.0",
        cdfg.design_id,
        *map(digest, inputs),
        rows,
        iis,
        ScheduleMetrics(0, 0, 0, 0),
        Gate2Report(False, Gate2Checks.uniform(False), []),
    )
    result.gate2_report, metrics = verify_and_measure(
        cdfg,
        hyperblocks,
        device,
        result,
        cdfg_bytes=inputs[0],
        hyperblock_bytes=inputs[1],
        device_bytes=inputs[2],
    )
    if metrics is not None:
        result.summary_metrics = metrics
    return result


def run(
    cdfg_path: Path,
    hyperblock_path: Path,
    device_path: Path,
    *,
    output: Path | None = None,
    timeout_s: float = 10.0,
) -> Schedule:
    g, h, d, inputs = read_inputs(cdfg_path, hyperblock_path, device_path)
    result = build(g, h, d, timeout_s=timeout_s, **inputs)
    dest = output or cdfg_path.with_name("schedule.json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(serialize(result))
    return result

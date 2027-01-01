"""Replay proposals against immutable input bytes, independently of the reference."""

import json
import math
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import fmean

from pydantic import ValidationError

from hyperblock_opt.gate1 import verify as verify_hyperblocks
from ir.cdfg import CDFG
from ir.device import Device
from ir.hyperblock import Hyperblocks
from ir.schedule import Schedule, ScheduleMetrics
from ir.validation import adapter, serialize
from llm.privacy import sanitize_text
from llm.sandbox import run_schedule_policy
from sdc_sched import gate2, pipeline

from .prompts import sanitized_stage2_inputs

REFERENCE_BASELINE = "sdc_sat_fpga18_legup_wbm"


def _metrics(schedule: Schedule) -> dict:
    return dict(**asdict(schedule.summary_metrics), loop_ii=schedule.loop_ii)


@dataclass
class Stage2Kernel:
    graph: CDFG
    hyperblocks: Hyperblocks
    device: Device
    inputs: dict[str, bytes]
    view: tuple[dict, dict, dict]
    reference: dict | None
    reference_errors: list[str]

    @classmethod
    def load(
        cls,
        cdfg_path: Path,
        hyperblock_path: Path,
        device_path: Path,
        *,
        with_reference: bool = True,
        timeout_s: float = 10.0,
    ) -> "Stage2Kernel":
        g, h, d, inputs = gate2.read_inputs(
            Path(cdfg_path), Path(hyperblock_path), Path(device_path)
        )
        h.gate1_report = verify_hyperblocks(g, h, source_bytes=inputs["cdfg_bytes"])
        if not h.gate1_report.passed:
            raise ValueError("Gate I failed: " + "; ".join(h.gate1_report.errors))
        view = sanitized_stage2_inputs(
            g, inputs["cdfg_bytes"], h, inputs["hyperblock_bytes"], d, inputs["device_bytes"]
        )
        kernel = cls(g, h, d, inputs, view, None, [])
        if with_reference:
            if not math.isfinite(timeout_s) or timeout_s <= 0:
                raise ValueError("reference timeout must be finite and positive")
            try:
                baseline = pipeline.build(g, h, d, timeout_s=timeout_s, **inputs)
                if baseline.gate2_report.passed:
                    kernel.reference = _metrics(baseline)
                kernel.reference_errors = baseline.gate2_report.errors
            except (TimeoutError, ValueError) as exc:
                # A reference timeout must not suppress independent candidate verification.
                kernel.reference_errors = [sanitize_text(str(exc))]
        return kernel


def evaluate_schedule_policy(
    policy: str | None,
    kernel: Stage2Kernel,
    *,
    sandbox_timeout: float = 20,
    max_solver_calls: int = 200,
    solver_timeout: float = 5.0,
) -> tuple[dict, Schedule | None]:
    hb, dev, graph = kernel.view
    row = dict(
        design_id=kernel.graph.design_id,
        cdfg_sha256=graph["cdfg_sha256"],
        hyperblock_sha256=hb["hyperblock_sha256"],
        device_sha256=dev["device_sha256"],
        stage="Provider",
        exec=False,
        schema=False,
        gate2=False,
        gate2_report=None,
        metrics=None,
        reference=kernel.reference,
        reference_errors=kernel.reference_errors,
        cycle_ratio=None,
        runtime_seconds=None,
        solver_calls=0,
        error_kind=None,
        error_message=None,
    )
    if policy is None:
        return row, None
    run = run_schedule_policy(
        policy,
        hb,
        dev,
        graph,
        timeout=sandbox_timeout,
        max_solver_calls=max_solver_calls,
        solver_timeout=solver_timeout,
    )
    row.update(
        stage="Exec",
        exec=run.ok,
        solver_calls=run.solver_calls,
        runtime_seconds=run.runtime_seconds,
        error_kind=run.error_kind,
        error_message=run.error_message,
    )
    if not run.ok:
        return row, None
    row["stage"] = "Schema"
    try:
        candidate = adapter(Schedule).validate_json(
            json.dumps(run.output, allow_nan=False), strict=True
        )
    except ValidationError as exc:
        errors = [f"{e['loc']}: {e['msg']}" for e in exc.errors(include_input=False)]
        row.update(error_kind="invalid_schema", error_message=sanitize_text("\n".join(errors)))
        return row, None
    except (ValueError, RecursionError) as exc:
        row.update(error_kind="invalid_schema", error_message=sanitize_text(str(exc)))
        return row, None
    row.update(stage="Gate II", schema=True)
    try:
        report, metrics = gate2.verify_and_measure(
            kernel.graph, kernel.hyperblocks, kernel.device, candidate, **kernel.inputs
        )
        if metrics and not math.isfinite(metrics.expected_total_cycles):
            raise OverflowError("non-finite cycle count")
    except OverflowError as exc:
        row.update(error_kind="invalid_metrics", error_message=sanitize_text(str(exc)))
        return row, None
    candidate.gate2_report = report
    candidate.summary_metrics = metrics or ScheduleMetrics(0, 0, 0, 0)
    row.update(gate2=report.passed, gate2_report=asdict(report))
    if report.passed and metrics is not None:
        row["metrics"] = _metrics(candidate)
        if kernel.reference is not None:
            base = kernel.reference["expected_total_cycles"]
            if base > 0:
                row["cycle_ratio"] = metrics.expected_total_cycles / base
    return row, candidate


def score_schedule_policy(policy: str | None, kernel: Stage2Kernel, **limits) -> dict:
    return evaluate_schedule_policy(policy, kernel, **limits)[0]


def run_schedule_policy_file(
    cdfg_path: Path,
    hyperblock_path: Path,
    device_path: Path,
    policy_path: Path,
    *,
    output: Path | None = None,
    **limits,
) -> tuple[dict, Schedule | None]:
    kernel = Stage2Kernel.load(cdfg_path, hyperblock_path, device_path, with_reference=False)
    row, candidate = evaluate_schedule_policy(policy_path.read_text(), kernel, **limits)
    if candidate is not None and row["gate2"]:
        dest = output or cdfg_path.with_name("schedule.json")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(serialize(candidate))
    return row, candidate


def aggregate(rows: list[dict]) -> dict:
    valid = [r for r in rows if r["gate2"]]
    ratios = [r["cycle_ratio"] for r in valid if r["cycle_ratio"] is not None]
    costs = [r["metrics"]["estimated_lut"] + 10 * r["metrics"]["estimated_dsp"] for r in valid]
    return {
        "kernel_count": len(rows),
        "exec_valid_count": sum(r["exec"] for r in rows),
        "schema_valid_count": sum(r["schema"] for r in rows),
        "gate2_valid_count": len(valid),
        "gate2_valid_rate": len(valid) / len(rows) if rows else None,
        "mean_cycle_ratio": fmean(ratios) if ratios else None,
        "mean_hardware_cost": fmean(costs) if costs else None,
        "solver_calls": sum(r["solver_calls"] for r in rows),
    }


def rank(summary: dict) -> tuple[int, float, float]:
    ratio, cost = summary["mean_cycle_ratio"], summary["mean_hardware_cost"]
    return (
        summary["gate2_valid_count"],
        -ratio if ratio is not None else -math.inf,
        -cost if cost is not None else -math.inf,
    )

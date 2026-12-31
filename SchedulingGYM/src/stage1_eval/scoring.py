"""Independent execution, contract validation, Gate I replay and structural comparison."""

import json
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path
from statistics import fmean

from pydantic import ValidationError

from hyperblock_opt.gate1 import verify
from hyperblock_opt.pipeline import build as build_vericert
from ir.cdfg import CDFG
from ir.hyperblock import Hyperblocks
from ir.validation import adapter, serialize
from llm.privacy import sanitize_text
from llm.sandbox import run_policy

from .prompts import sanitized_cdfg

REFERENCE_BASELINE = "vericert_pldi24"


def structural_metrics(graph: CDFG, artifact: Hyperblocks) -> dict:
    """Only for verified regions. Gate I proves that operations are topologically sorted."""
    # TODO(phase2): Replace/augment this interim Stage I proxy once Stage II closes the loop.
    # Minimizing max per-hyperblock `dag_critical_depth` alone can be reward-hacked by refusing
    # if-conversion (leaving tiny single-BB hyperblocks with high dynamic cross-HB transitions);
    # Phase 2 should rank Stage I policies by SDC-scheduled expected total cycles (and/or RTL PPA).
    covered = set()
    depth = prunes = changes = 0
    for hb in artifact.hyperblocks:
        log, opts = hb.legalization, hb.optimizations
        clones = log.peeled_clones + log.tail_duplications + [s.clone for s in opts.node_splits]
        origins = {c.bb: c.clone_of for c in clones}
        covered.update(origins.get(b, b) for b in hb.selected_bbs)
        parents = defaultdict(list)
        for edge in hb.pruned_dag.edges:
            parents[edge.dst].append(edge.src)
        lengths = {}
        for op in hb.operations:
            lengths[op.id] = 1 + max((lengths[p] for p in parents[op.id]), default=0)
            depth = max(depth, lengths[op.id])
        prunes += len(hb.pruned_dag.pruned_waw_edges)
        changes += len(opts.node_splits) + len(opts.promotions) + len(opts.mergings)
    total = sum(b.exec_freq for b in graph.cfg.basic_blocks)
    hot = sum(b.exec_freq for b in graph.cfg.basic_blocks if b.id in covered)
    return {
        "hot_freq_coverage": hot / total if total else 0.0,
        "dag_critical_depth": depth,
        "pruned_waw_count": prunes,
        "opt_count": changes,
    }


@dataclass
class Kernel:
    graph: CDFG
    source: bytes
    view: dict
    reference: dict | None
    reference_errors: list[str]

    @classmethod
    def load(cls, path: Path, *, with_reference: bool = True) -> "Kernel":
        raw = path.read_bytes()
        graph = adapter(CDFG).validate_json(raw, strict=True)
        view = sanitized_cdfg(graph, raw)
        if not with_reference:
            return cls(graph, raw, view, None, [])
        baseline = build_vericert(graph, source_bytes=raw)
        metrics = structural_metrics(graph, baseline) if baseline.gate1_report.passed else None
        return cls(graph, raw, view, metrics, baseline.gate1_report.errors)


def evaluate_policy(
    policy: str | None, kernel: Kernel, sandbox_timeout: float = 15
) -> tuple[dict, Hyperblocks | None]:
    row = dict(
        design_id=kernel.graph.design_id,
        cdfg_sha256=kernel.view["cdfg_sha256"],
        stage="Provider",
        exec=False,
        schema=False,
        gate1=False,
        gate1_report=None,
        metrics=None,
        reference=kernel.reference,
        reference_errors=kernel.reference_errors,
        dag_depth_ratio=None,
        runtime_seconds=None,
        error_kind=None,
        error_message=None,
    )
    if policy is None:
        return row, None
    run = run_policy(policy, kernel.view, timeout=sandbox_timeout)
    row.update(
        stage="Exec",
        exec=run.ok,
        runtime_seconds=run.runtime_seconds,
        error_kind=run.error_kind,
        error_message=run.error_message,
    )
    if not run.ok:
        return row, None
    row["stage"] = "Schema"
    try:
        candidate = adapter(Hyperblocks).validate_json(
            json.dumps(run.output, allow_nan=False), strict=True
        )
    except ValidationError as exc:
        errors = [f"{e['loc']}: {e['msg']}" for e in exc.errors(include_input=False)]
        row.update(error_kind="invalid_schema", error_message=sanitize_text("\n".join(errors)))
        return row, None
    except (ValueError, RecursionError) as exc:
        row.update(error_kind="invalid_schema", error_message=sanitize_text(str(exc)))
        return row, None
    report = verify(kernel.graph, candidate, source_bytes=kernel.source)
    candidate.gate1_report = report
    row.update(stage="Gate I", schema=True, gate1=report.passed, gate1_report=asdict(report))
    if report.passed:
        metrics = structural_metrics(kernel.graph, candidate)
        row["metrics"] = metrics
        if kernel.reference is not None:
            base = kernel.reference["dag_critical_depth"]
            depth = metrics["dag_critical_depth"]
            row["dag_depth_ratio"] = depth / base if base else 1.0 + depth
    return row, candidate


def score_policy(policy: str | None, kernel: Kernel, sandbox_timeout: float = 15) -> dict:
    return evaluate_policy(policy, kernel, sandbox_timeout)[0]


def run_policy_file(
    cdfg_path: Path,
    policy_path: Path,
    *,
    output: Path | None = None,
    sandbox_timeout: float = 15,
) -> tuple[dict, Hyperblocks | None]:
    kernel = Kernel.load(cdfg_path, with_reference=False)
    row, candidate = evaluate_policy(policy_path.read_text(), kernel, sandbox_timeout)
    if candidate is not None:
        dest = output or cdfg_path.with_name("hyperblock.json")
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(serialize(candidate))
    return row, candidate


def aggregate(rows: list[dict]) -> dict:
    valid = [r["metrics"] for r in rows if r["gate1"]]
    ratios = [r["dag_depth_ratio"] for r in rows if r["dag_depth_ratio"] is not None]
    return {
        "kernel_count": len(rows),
        "exec_valid_count": sum(r["exec"] for r in rows),
        "schema_valid_count": sum(r["schema"] for r in rows),
        "gate1_valid_count": len(valid),
        "gate1_valid_rate": len(valid) / len(rows) if rows else None,
        "mean_hot_freq_coverage": fmean(m["hot_freq_coverage"] for m in valid) if valid else None,
        "mean_dag_depth_ratio": fmean(ratios) if ratios else None,
        "pruned_waw_count": sum(m["pruned_waw_count"] for m in valid),
        "opt_count": sum(m["opt_count"] for m in valid),
    }


def rank(summary: dict) -> tuple[int, float, float, int]:
    ratio = summary["mean_dag_depth_ratio"]
    return (
        summary["gate1_valid_count"],
        summary["mean_hot_freq_coverage"] or 0.0,
        -ratio if ratio is not None else float("-inf"),
        summary["pruned_waw_count"] + summary["opt_count"],
    )

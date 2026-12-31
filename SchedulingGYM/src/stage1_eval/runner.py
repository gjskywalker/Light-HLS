"""Budgeted development proposals followed by one frozen transfer evaluation."""

import json
import math
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path

from ir.hyperblock import Hyperblocks
from ir.validation import digest, serialize
from llm.adapter import MockSource, call_provider

from .prompts import SYSTEM, Proposal, build_prompt, format_feedback
from .scoring import REFERENCE_BASELINE, Kernel, aggregate, evaluate_policy, rank


def _save(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n")
    temporary.replace(path)


def _save_hyperblocks(
    root: Path, split: str, pairs: Sequence[tuple[dict, Hyperblocks | None]]
) -> list[str]:
    paths, seen = [], {}
    for row, artifact in pairs:
        if not row["gate1"] or artifact is None:
            continue
        design = row["design_id"]
        seen[design] = seen.get(design, 0) + 1
        stem = design if seen[design] == 1 else f"{design}_{seen[design]}"
        target = root / "hyperblocks" / split / f"{stem}.hyperblock.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".tmp")
        temporary.write_bytes(serialize(artifact))
        temporary.replace(target)
        paths.append(target.relative_to(root).as_posix())
    return paths


def evaluate_stage1(
    dev_cdfgs: Sequence[Path],
    *,
    output: Path,
    eval_cdfgs: Sequence[Path] = (),
    provider: str = "codex",
    model: str | None = None,
    effort: str = "medium",
    budget: int = 3,
    feedback: str = "fixed_diagnostics",
    timeout: float = 120,
    sandbox_timeout: float = 15,
    mock: MockSource | None = None,
    agy_schema: bool = False,
) -> dict:
    if not dev_cdfgs or budget < 1:
        raise ValueError("provide at least one development kernel and one proposal")
    if feedback not in ("outcome_only", "fixed_diagnostics"):
        raise ValueError("unknown feedback mode")
    if not all(math.isfinite(t) and t > 0 for t in (timeout, sandbox_timeout)):
        raise ValueError("timeouts must be finite and positive")
    dev = [Kernel.load(Path(p)) for p in dev_cdfgs]
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    config = dict(
        provider=provider,
        model=model,
        effort=effort,
        budget=budget,
        feedback=feedback,
        timeout=timeout,
        sandbox_timeout=sandbox_timeout,
        agy_schema=agy_schema,
    )
    iterations = []
    trajectory = dict(config=config, iterations=iterations, best_iteration=None, eval=[])
    previous, diagnostics, best, best_dev_pairs = None, {}, None, []
    for number in range(1, budget + 1):
        prompt = build_prompt([k.view for k in dev], number, previous, diagnostics)
        result = call_provider(
            provider,
            SYSTEM,
            prompt,
            response_model=Proposal,
            model=model,
            effort=effort,
            timeout=timeout,
            mock=mock,
            iteration=number,
            agy_schema=agy_schema,
        )
        policy = result.answer["policy"] if result.answer is not None else None
        pairs = [evaluate_policy(policy, k, sandbox_timeout) for k in dev]
        rows = [row for row, _ in pairs]
        trial = dict(
            iteration=number,
            prompt={"system": SYSTEM, "user": prompt},
            provider=asdict(result),
            dev=rows,
            summary=aggregate(rows),
        )
        iterations.append(trial)
        if policy is not None:
            previous, diagnostics = policy, format_feedback(rows, feedback)
            if best is None or rank(trial["summary"]) > rank(best["summary"]):
                best = trial
                best_dev_pairs = pairs
                trajectory["best_iteration"] = number
        else:
            diagnostics = {**diagnostics, "provider_status": result.status}
        _save(output / "trajectory.json", trajectory)

    # Never include transfer graphs or their reference results in development messages.
    frozen = best["provider"]["answer"]["policy"] if best else None
    saved = {"dev": [], "eval": []}
    if frozen is not None:
        (output / "best_policy.py").write_bytes(frozen.encode())
        saved["dev"] = _save_hyperblocks(output, "dev", best_dev_pairs)
        eval_pairs = [
            evaluate_policy(frozen, Kernel.load(Path(p)), sandbox_timeout) for p in eval_cdfgs
        ]
        trajectory["eval"] = [row for row, _ in eval_pairs]
        saved["eval"] = _save_hyperblocks(output, "eval", eval_pairs)
    summary = dict(
        reference_baseline=REFERENCE_BASELINE,
        config=config,
        best_iteration=trajectory["best_iteration"],
        best_policy_sha256=digest(frozen.encode()) if frozen is not None else None,
        hyperblocks=saved,
        dev=best["summary"] if best else None,
        eval=aggregate(trajectory["eval"]),
        iterations=[
            dict(
                iteration=t["iteration"],
                status=t["provider"]["status"],
                tokens=t["provider"]["tokens"],
                latency_seconds=t["provider"]["latency_seconds"],
                **t["summary"],
            )
            for t in iterations
        ],
    )
    _save(output / "trajectory.json", trajectory)
    _save(output / "summary.json", summary)
    return summary

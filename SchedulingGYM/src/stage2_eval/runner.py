"""Budgeted schedule proposals and single-pass transfer on withheld input triples."""

from collections.abc import Sequence
from functools import partial
from pathlib import Path

from llm.adapter import MockSource
from llm.refinement import Refinement

from .prompts import SYSTEM, Proposal, build_prompt, format_feedback
from .scoring import REFERENCE_BASELINE, Stage2Kernel, aggregate, evaluate_schedule_policy, rank


def resolve_spec(spec: str) -> tuple[Path, Path, Path]:
    parts = str(spec).split(":")
    if len(parts) == 1 and parts[0]:
        root = Path(spec)
        return root / "cdfg.json", root / "hyperblock.json", root / "device.json"
    if len(parts) == 3 and all(parts):
        return Path(parts[0]), Path(parts[1]), Path(parts[2])
    raise ValueError("expected a directory or a cdfg:hyperblock:device triple")


def evaluate_stage2(
    dev_specs: Sequence[str | Path],
    *,
    output: Path,
    eval_specs: Sequence[str | Path] = (),
    provider: str = "codex",
    model: str | None = None,
    effort: str = "medium",
    budget: int = 3,
    feedback: str = "fixed_diagnostics",
    timeout: float = 120,
    sandbox_timeout: float = 20,
    max_solver_calls: int = 200,
    solver_timeout: float = 5.0,
    mock: MockSource | None = None,
    agy_schema: bool = False,
) -> dict:
    if type(max_solver_calls) is not int or max_solver_calls < 0:
        raise ValueError("max_solver_calls must be a nonnegative integer")
    limits = dict(
        sandbox_timeout=sandbox_timeout,
        max_solver_calls=max_solver_calls,
        solver_timeout=solver_timeout,
    )
    config = dict(
        provider=provider,
        model=model,
        effort=effort,
        budget=budget,
        feedback=feedback,
        timeout=timeout,
        agy_schema=agy_schema,
        **limits,
    )
    search = Refinement(
        system=SYSTEM,
        proposal=Proposal,
        load=lambda spec: Stage2Kernel.load(*resolve_spec(str(spec))),
        build_prompt=partial(build_prompt, **limits),
        format_feedback=format_feedback,
        evaluate=partial(evaluate_schedule_policy, **limits),
        aggregate=aggregate,
        rank=rank,
        baseline=REFERENCE_BASELINE,
        gate="gate2",
        artifact="schedule",
    )
    return search.run(
        dev_specs,
        eval_specs,
        output=Path(output),
        config=config,
        mock=mock,
    )

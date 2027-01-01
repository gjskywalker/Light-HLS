"""Budgeted hyperblock proposals followed by one frozen transfer evaluation."""

from collections.abc import Sequence
from functools import partial
from pathlib import Path

from llm.adapter import MockSource
from llm.refinement import Refinement

from .prompts import SYSTEM, Proposal, build_prompt, format_feedback
from .scoring import REFERENCE_BASELINE, Kernel, aggregate, evaluate_policy, rank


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
    search = Refinement(
        system=SYSTEM,
        proposal=Proposal,
        load=lambda path: Kernel.load(Path(path)),
        build_prompt=build_prompt,
        format_feedback=format_feedback,
        evaluate=partial(evaluate_policy, sandbox_timeout=sandbox_timeout),
        aggregate=aggregate,
        rank=rank,
        baseline=REFERENCE_BASELINE,
        gate="gate1",
        artifact="hyperblock",
    )
    return search.run(
        dev_cdfgs,
        eval_cdfgs,
        output=Path(output),
        config=config,
        mock=mock,
    )

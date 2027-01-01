"""Identical proposal budgets, selection, artifact handling and frozen transfer for both stages."""

import json
import math
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from pydantic import BaseModel

from ir.validation import digest, serialize

from .adapter import MockSource, call_provider


def _save(path: Path, data: dict) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, allow_nan=False, indent=2) + "\n")
    temporary.replace(path)


def _save_artifacts(root: Path, split: str, pairs: Sequence, gate: str, name: str) -> list[str]:
    paths, used = [], set()
    for row, artifact in pairs:
        if not row[gate] or artifact is None:
            continue
        design = row["design_id"]
        if not design or Path(design).name != design or design in {".", ".."}:
            raise ValueError("expected a filename-safe design_id")
        stem, index = design, 1
        while stem in used:
            index += 1
            stem = f"{design}_{index}"
        used.add(stem)
        target = root / (name + "s") / split / f"{stem}.{name}.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_suffix(".tmp")
        temporary.write_bytes(serialize(artifact))
        temporary.replace(target)
        paths.append(target.relative_to(root).as_posix())
    return paths


@dataclass(frozen=True)
class Refinement:
    system: str
    proposal: type[BaseModel]
    load: Callable
    build_prompt: Callable
    format_feedback: Callable
    evaluate: Callable
    aggregate: Callable
    rank: Callable
    baseline: str
    gate: str
    artifact: str

    def run(
        self,
        dev_specs: Sequence,
        eval_specs: Sequence,
        *,
        output: Path,
        config: dict,
        mock: MockSource | None,
    ) -> dict:
        budget, feedback = config["budget"], config["feedback"]
        if not dev_specs or budget < 1:
            raise ValueError("provide at least one development kernel and one proposal")
        if feedback not in ("outcome_only", "fixed_diagnostics"):
            raise ValueError("unknown feedback mode")
        for key in ("timeout", "sandbox_timeout", "solver_timeout"):
            if key in config and not (math.isfinite(config[key]) and config[key] > 0):
                raise ValueError("timeouts must be finite and positive")
        dev = [self.load(spec) for spec in dev_specs]
        output.mkdir(parents=True, exist_ok=True)
        iterations = []
        trajectory = dict(config=config, iterations=iterations, best_iteration=None, eval=[])
        previous, diagnostics, best, best_pairs = None, {}, None, []
        for number in range(1, budget + 1):
            prompt = self.build_prompt([k.view for k in dev], number, previous, diagnostics)
            result = call_provider(
                config["provider"],
                self.system,
                prompt,
                response_model=self.proposal,
                model=config["model"],
                effort=config["effort"],
                timeout=config["timeout"],
                mock=mock,
                iteration=number,
                agy_schema=config["agy_schema"],
            )
            policy = result.answer["policy"] if result.answer is not None else None
            pairs = [self.evaluate(policy, k) for k in dev]
            rows = [row for row, _ in pairs]
            trial = dict(
                iteration=number,
                prompt={"system": self.system, "user": prompt},
                provider=asdict(result),
                dev=rows,
                summary=self.aggregate(rows),
            )
            iterations.append(trial)
            if policy is not None:
                previous, diagnostics = policy, self.format_feedback(rows, feedback)
                if best is None or self.rank(trial["summary"]) > self.rank(best["summary"]):
                    best, best_pairs = trial, pairs
                    trajectory["best_iteration"] = number
            else:
                diagnostics = {**diagnostics, "provider_status": result.status}
            _save(output / "trajectory.json", trajectory)

        # Do not even load the transfer inputs until policy selection is final.
        frozen = best["provider"]["answer"]["policy"] if best else None
        saved = {"dev": [], "eval": []}
        if frozen is not None:
            (output / "best_policy.py").write_bytes(frozen.encode())
            saved["dev"] = _save_artifacts(output, "dev", best_pairs, self.gate, self.artifact)
            eval_pairs = [self.evaluate(frozen, self.load(spec)) for spec in eval_specs]
            trajectory["eval"] = [row for row, _ in eval_pairs]
            saved["eval"] = _save_artifacts(output, "eval", eval_pairs, self.gate, self.artifact)
        summary = dict(
            reference_baseline=self.baseline,
            config=config,
            best_iteration=trajectory["best_iteration"],
            best_policy_sha256=digest(frozen.encode()) if frozen is not None else None,
            dev=best["summary"] if best else None,
            eval=self.aggregate(trajectory["eval"]),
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
        summary[self.artifact + "s"] = saved
        _save(output / "trajectory.json", trajectory)
        _save(output / "summary.json", summary)
        return summary

"""Command-line entry points for Phase 1, Gate I replay and policy evaluation."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from frontend.pipeline import frontend
from hyperblock_opt.gate1 import verify_files
from hyperblock_opt.pipeline import run
from stage1_eval.runner import evaluate_stage1
from stage1_eval.scoring import run_policy_file


def frequency(value: str) -> float:
    return float(value.lower().removesuffix("mhz"))


def nonnegative(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative integer")
    return number


def main() -> int:
    parser = argparse.ArgumentParser(prog="scheduling-gym")
    commands = parser.add_subparsers(dest="command", required=True)
    phase = commands.add_parser("phase1")
    phase.add_argument("source", type=Path)
    phase.add_argument("--top", required=True)
    phase.add_argument("--output", type=Path, required=True)
    phase.add_argument("--board", default="u250")
    phase.add_argument("--freq", type=frequency, default=100)
    phase.add_argument("--driver", type=Path)
    phase.add_argument("--timeout", type=float, default=30)
    phase.add_argument("--skip-profile", action="store_true")
    engine = commands.add_parser("hyperblock")
    engine.add_argument("cdfg", type=Path)
    engine.add_argument("--policy", type=Path, help="run a Stage I Python policy in the sandbox")
    engine.add_argument("--output", type=Path, help="destination hyperblock.json path")
    engine.add_argument("--sandbox-timeout", type=float, default=15)
    for sub in (phase, engine):
        sub.add_argument("--rounds", type=nonnegative, default=3, help="IfConversion rounds (3)")
        sub.add_argument(
            "--max-inline-ops",
            type=nonnegative,
            default=50,
            help="maximum lowered successor length (50)",
        )
        sub.add_argument(
            "--max-succs",
            type=nonnegative,
            default=2,
            help="maximum unique goto targets per main block (2)",
        )
    gate = commands.add_parser("verify")
    gate.add_argument("cdfg", type=Path)
    gate.add_argument("hyperblock", type=Path)
    evaluation = commands.add_parser("eval-stage1", help="develop and freeze a hyperblock policy")
    evaluation.add_argument("--dev", type=Path, nargs="+", required=True)
    evaluation.add_argument("--eval", type=Path, nargs="+", default=[])
    evaluation.add_argument("--provider", choices=("codex", "agy", "mock"), default="codex")
    evaluation.add_argument("--model")
    evaluation.add_argument("--effort", choices=("low", "medium", "high"), default="medium")
    evaluation.add_argument("--budget", type=int, default=3)
    evaluation.add_argument(
        "--feedback", choices=("fixed_diagnostics", "outcome_only"), default="fixed_diagnostics"
    )
    evaluation.add_argument("--timeout", type=float, default=120)
    evaluation.add_argument("--sandbox-timeout", type=float, default=15)
    evaluation.add_argument("--output", type=Path, required=True)
    evaluation.add_argument("--agy-schema", action="store_true")
    evaluation.add_argument("--mock-policy", nargs="+", type=Path, help="one Python file per round")
    args = parser.parse_args()
    if args.command == "eval-stage1":
        if args.provider == "mock" and len(args.mock_policy or []) < args.budget:
            parser.error("mock requires one --mock-policy file per proposal")
        try:
            summary = evaluate_stage1(
                args.dev,
                eval_cdfgs=args.eval,
                provider=args.provider,
                model=args.model,
                effort=args.effort,
                budget=args.budget,
                feedback=args.feedback,
                output=args.output,
                timeout=args.timeout,
                sandbox_timeout=args.sandbox_timeout,
                agy_schema=args.agy_schema,
                mock=[p.read_text() for p in args.mock_policy] if args.provider == "mock" else None,
            )
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
        print(json.dumps(summary, indent=2))
        return 0 if summary["dev"] and summary["dev"]["gate1_valid_count"] else 1
    if args.command == "verify":
        report = verify_files(args.cdfg, args.hyperblock)
    elif args.command == "hyperblock" and args.policy is not None:
        if args.sandbox_timeout <= 0:
            parser.error("--sandbox-timeout must be positive")
        row, _ = run_policy_file(
            args.cdfg, args.policy, output=args.output, sandbox_timeout=args.sandbox_timeout
        )
        payload = row["gate1_report"] or {
            "passed": False,
            "stage": row["stage"],
            "error_kind": row["error_kind"],
            "error_message": row["error_message"],
        }
        print(json.dumps(payload, indent=2))
        return 0 if row["gate1"] else 1
    else:
        output = None
        if args.command == "phase1":
            frontend(
                args.source,
                args.top,
                args.output,
                board=args.board,
                mhz=args.freq,
                driver=None if args.skip_profile else args.driver,
                timeout=args.timeout,
            )
            args.cdfg = args.output / "cdfg.json"
        else:
            output = args.output
        report = run(
            args.cdfg,
            output=output,
            rounds=args.rounds,
            max_inline_ops=args.max_inline_ops,
            max_succs=args.max_succs,
        ).gate1_report
    print(json.dumps(asdict(report), indent=2))
    return 0 if report.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())

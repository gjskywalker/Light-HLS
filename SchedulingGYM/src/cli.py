"""Command-line entry points for both scheduling stages, replay and policy evaluation."""

import argparse
import json
from dataclasses import asdict
from pathlib import Path

from frontend.pipeline import frontend
from hyperblock_opt.gate1 import verify_files
from hyperblock_opt.pipeline import run
from sdc_sched.gate2 import verify_files as verify_schedule
from sdc_sched.pipeline import run as schedule
from stage1_eval.runner import evaluate_stage1
from stage1_eval.scoring import run_policy_file
from stage2_eval.runner import evaluate_stage2
from stage2_eval.scoring import run_schedule_policy_file


def frequency(value: str) -> float:
    return float(value.lower().removesuffix("mhz"))


def nonnegative(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("expected a nonnegative integer")
    return number


def _solver_options(parser):
    parser.add_argument("--sandbox-timeout", type=float, default=20)
    parser.add_argument("--max-solver-calls", type=nonnegative, default=200)
    parser.add_argument("--solver-timeout", type=float, default=5.0)


def _evaluation_options(commands, stage):
    name = "hyperblock" if stage == 1 else "schedule"
    sub = commands.add_parser(f"eval-stage{stage}", help=f"develop and freeze a {name} policy")
    spec = (
        dict(type=Path, metavar="CDFG")
        if stage == 1
        else dict(metavar="SPEC", help="directory or cdfg:hyperblock:device triple")
    )
    sub.add_argument("--dev", nargs="+", required=True, **spec)
    sub.add_argument("--eval", nargs="+", default=[], **spec)
    sub.add_argument("--provider", choices=("codex", "agy", "mock"), default="codex")
    sub.add_argument("--model")
    sub.add_argument("--effort", choices=("low", "medium", "high"), default="medium")
    sub.add_argument("--budget", type=int, default=3)
    sub.add_argument(
        "--feedback", choices=("fixed_diagnostics", "outcome_only"), default="fixed_diagnostics"
    )
    sub.add_argument("--timeout", type=float, default=120)
    if stage == 1:
        sub.add_argument("--sandbox-timeout", type=float, default=15)
    else:
        _solver_options(sub)
    sub.add_argument("--output", type=Path, required=True)
    sub.add_argument("--agy-schema", action="store_true")
    sub.add_argument("--mock-policy", nargs="+", type=Path, help="one Python file per round")


def _evaluate(args, parser) -> int:
    if args.provider == "mock" and len(args.mock_policy or []) < args.budget:
        parser.error("mock requires one --mock-policy file per proposal")
    options = dict(
        provider=args.provider,
        model=args.model,
        effort=args.effort,
        budget=args.budget,
        feedback=args.feedback,
        output=args.output,
        timeout=args.timeout,
        sandbox_timeout=args.sandbox_timeout,
        agy_schema=args.agy_schema,
    )
    try:
        if args.provider == "mock":
            options["mock"] = [p.read_text() for p in args.mock_policy]
        if args.command == "eval-stage1":
            summary = evaluate_stage1(args.dev, eval_cdfgs=args.eval, **options)
            key = "gate1_valid_count"
        else:
            summary = evaluate_stage2(
                args.dev,
                eval_specs=args.eval,
                max_solver_calls=args.max_solver_calls,
                solver_timeout=args.solver_timeout,
                **options,
            )
            key = "gate2_valid_count"
    except (ValueError, OSError) as exc:
        parser.error(str(exc))
    print(json.dumps(summary, indent=2))
    return 0 if summary["dev"] and summary["dev"][key] else 1


def _policy_report(row, gate) -> int:
    payload = row[gate + "_report"] or {
        "passed": False,
        "stage": row["stage"],
        "error_kind": row["error_kind"],
        "error_message": row["error_message"],
    }
    print(json.dumps(payload, indent=2))
    return 0 if row[gate] else 1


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
    produce = commands.add_parser("schedule", help="schedule hyperblocks with SDC+SAT")
    replay = commands.add_parser("verify-schedule", help="independently replay Gate II")
    for sub in (produce, replay):
        sub.add_argument("cdfg", type=Path)
        sub.add_argument("hyperblock", type=Path)
        sub.add_argument("device", type=Path)
    produce.add_argument("--output", type=Path)
    produce.add_argument("--timeout", type=float, default=10.0)
    replay.add_argument("schedule", type=Path)
    produce.add_argument("--policy", type=Path, help="run a Stage II policy in the sandbox")
    _solver_options(produce)
    for stage in (1, 2):
        _evaluation_options(commands, stage)
    args = parser.parse_args()
    if args.command in {"eval-stage1", "eval-stage2"}:
        return _evaluate(args, parser)
    if args.command in {"schedule", "verify-schedule"}:
        inputs = args.cdfg, args.hyperblock, args.device
        try:
            if args.command == "schedule":
                if args.policy is not None:
                    row, _ = run_schedule_policy_file(
                        *inputs,
                        args.policy,
                        output=args.output,
                        sandbox_timeout=args.sandbox_timeout,
                        max_solver_calls=args.max_solver_calls,
                        solver_timeout=args.solver_timeout,
                    )
                    return _policy_report(row, "gate2")
                result = schedule(*inputs, output=args.output, timeout_s=args.timeout)
                report = result.gate2_report
            else:
                report = verify_schedule(*inputs, args.schedule)
        except (ValueError, OSError) as exc:
            parser.error(str(exc))
    elif args.command == "verify":
        report = verify_files(args.cdfg, args.hyperblock)
    elif args.command == "hyperblock" and args.policy is not None:
        if args.sandbox_timeout <= 0:
            parser.error("--sandbox-timeout must be positive")
        row, _ = run_policy_file(
            args.cdfg, args.policy, output=args.output, sandbox_timeout=args.sandbox_timeout
        )
        return _policy_report(row, "gate1")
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

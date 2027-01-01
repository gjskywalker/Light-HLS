"""Exercise the real sandbox, host solver, independent replay and frozen transfer."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from frontend.pipeline import frontend
from hyperblock_opt.pipeline import build
from ir.validation import digest, serialize
from llm import sandbox
from sdc_sched.gate2 import verify_files
from stage2_eval.runner import evaluate_stage2, resolve_spec
from stage2_eval import scoring
from stage2_eval.scoring import Stage2Kernel, rank, score_schedule_policy

FIXTURES = Path(__file__).parent / "fixtures"
POLICY_PATH = FIXTURES / "schedule_policy.py"
POLICY = POLICY_PATH.read_text()
ENTRY = "def build_schedule(hyperblock, device, cdfg, solver):\n    "


@pytest.mark.parametrize(
    "code",
    [
        "import os",
        "import subprocess",
        "from sdc_sched.solver import SDCSATSolver",
        "import socket",
        "import urllib.request",
        "open('/home')",
        "open('/proc/self/status')",
        "open('/usr/bin/z3')",
        "solver.solve.__globals__",
        "from dataclasses import sys",
    ],
)
def test_stage2_denies(code):
    result = sandbox.run_schedule_policy(ENTRY + code, {}, {}, {})
    assert not result.ok and result.error_kind == "ast" and result.solver_calls == 0


def test_stage2_namespace_and_limits():
    probe = """
import importlib.util, os, socket
assert all(name == "lo" for _, name in socket.if_nameindex())
assert not any(os.path.exists(p) for p in ("/proc", "/home", "/usr/bin/z3"))
assert importlib.util.find_spec("sdc_sched") is None
"""
    cmd = sandbox._command()
    subprocess.run(cmd[:-1] + ["-c", probe], env={}, check=True, timeout=5)
    call = "solver.solve(dict(variables=['x']))"
    limited = sandbox.run_schedule_policy(
        ENTRY + "while True: " + call, {}, {}, {}, max_solver_calls=1
    )
    assert limited.error_kind == "runtime" and limited.solver_calls == 2
    assert "solver call limit exceeded" in limited.error_message
    stalled = sandbox.run_schedule_policy(
        ENTRY + call + "\n    while True: pass", {}, {}, {}, timeout=0.4
    )
    assert stalled.error_kind == "timeout" and stalled.runtime_seconds < 2


def test_partial_and_oversize_responses(monkeypatch):
    oversized = sandbox.run_schedule_policy(ENTRY + "return 'x' * (17 << 20)", {}, {}, {})
    assert oversized.error_kind == "sandbox" and "16 MiB" in oversized.error_message
    invalid = sandbox.run_schedule_policy(ENTRY + "return {1}", {}, {}, {})
    assert invalid.error_kind == "serialization"
    cmd = sandbox._command()
    stub = "import sys; sys.stdin.readline(); print('{',end='',flush=True)\nwhile True: pass"
    monkeypatch.setattr(sandbox, "_command", lambda: cmd[:-1] + ["-c", stub])
    partial = sandbox.run_schedule_policy("", {}, {}, {}, timeout=0.2)
    assert partial.error_kind == "timeout" and partial.runtime_seconds < 2


def test_rpc_validation_and_small_budget():
    body = """
    try:
        solver.solve({}, timeout_s=-1)
    except RuntimeError:
        return solver.solve({"variables":["x"]}, timeout_s=1e-12)
    """
    run = sandbox.run_schedule_policy(ENTRY + body, {}, {}, {})
    assert run.ok and run.solver_calls == 2 and run.output["status"] == "timeout"
    for kwargs in (dict(timeout=0), dict(solver_timeout=float("nan")), dict(max_solver_calls=-1)):
        with pytest.raises(ValueError):
            sandbox.run_schedule_policy("", {}, {}, {}, **kwargs)


def _write(root, graph, device):
    root.mkdir(exist_ok=True)
    paths = resolve_spec(str(root))
    raw = serialize(graph) + b"  \n"
    hb = build(graph, source_bytes=raw)
    assert hb.gate1_report.passed
    hb.gate1_report.errors = ["/home/private/report.txt"]
    for path, data in zip(paths, (raw, serialize(hb) + b"\n", serialize(device) + b" \n")):
        path.write_bytes(data)
    return paths


@pytest.fixture
def unroll(tmp_path):
    graph, device = frontend(FIXTURES / "unroll.cpp", "kernel", tmp_path)
    graph.top_function = "private_top"
    graph.cfg.basic_blocks[0].orig_label = "private_block"
    graph.profile.tool_note = "/home/private/profile"
    return _write(tmp_path / "unroll", graph, device)


def test_iterative_schedule_and_funnel(unroll):
    kernel = Stage2Kernel.load(*unroll)
    row, schedule = scoring.evaluate_schedule_policy(POLICY, kernel)
    assert row["gate2"], row
    assert len(row["gate2_report"]["checks"]) == 6 and all(row["gate2_report"]["checks"].values())
    assert row["solver_calls"] == 2 * len(schedule.hb_schedules)
    assert all(len(c.atoms) == 2 for r in schedule.hb_schedules for c in r.sat_clauses)
    assert any(r.sat_clauses for r in schedule.hb_schedules)
    cycles = row["metrics"]["expected_total_cycles"]
    assert cycles == schedule.summary_metrics.expected_total_cycles > 0
    assert row["cycle_ratio"] == cycles / kernel.reference["expected_total_cycles"]
    assert not schedule.gate2_report.errors
    for path in unroll:
        assert getattr(schedule, path.stem + "_sha256") == digest(path.read_bytes())
    assert score_schedule_policy(None, kernel)["stage"] == "Provider"
    assert score_schedule_policy("def build_hyperblock(cdfg): pass", kernel)["error_kind"] == "ast"
    assert score_schedule_policy(ENTRY + "return {}", kernel)["error_kind"] == "invalid_schema"
    summary = scoring.aggregate([row])
    metrics = row["metrics"]
    assert summary["mean_hardware_cost"] == metrics["estimated_lut"] + 10 * metrics["estimated_dsp"]
    assert rank(summary) > rank(dict(summary, gate2_valid_count=0, mean_cycle_ratio=0))
    assert rank(summary) > rank(dict(summary, mean_cycle_ratio=100, mean_hardware_cost=0))
    assert rank(summary) > rank(dict(summary, mean_hardware_cost=1e9))
    unroll[0].write_bytes(unroll[0].read_bytes() + b" ")
    with pytest.raises(ValueError, match="digest mismatch"):
        Stage2Kernel.load(*unroll, with_reference=False)


def test_refinement_and_frozen_transfer(tmp_path, unroll, dynamic, partition):
    branch = _write(tmp_path / "dynamic", *dynamic[:2])
    held = _write(tmp_path / "partition", *partition[:2])
    triple = ":".join(map(str, branch))
    assert resolve_spec(triple) == branch
    with pytest.raises(ValueError):
        resolve_spec("missing:device")
    prompts = []

    def propose(prompt):
        prompts.append(prompt)
        assert all(
            s not in prompt
            for s in ("private_top", "private_block", "/home", partition[0].design_id)
        )
        assert all(digest(p.read_bytes()) in prompt for p in unroll)
        assert "kernel_anon" in prompt and "solver.solve" in prompt and "unsat_core" in prompt
        if len(prompts) == 1:
            return POLICY.replace('device["device_sha256"]', '"0"*64')
        if len(prompts) == 2:
            assert "device digest mismatch" in prompt and '"identity_and_coverage": false' in prompt
        return POLICY if len(prompts) == 2 else POLICY + "\n# same score"

    out = tmp_path / "run"
    dev, held_out = [unroll[0].parent, triple], [held[0].parent]
    summary = evaluate_stage2(
        dev, eval_specs=held_out, output=out, provider="mock", mock=propose, budget=3
    )
    assert len(prompts) == 3 and summary["best_iteration"] == 2
    assert summary == json.loads((out / "summary.json").read_text())
    assert summary["reference_baseline"] == "sdc_sat_fpga18_legup_wbm"
    assert (out / "best_policy.py").read_text() == POLICY
    assert summary["best_policy_sha256"] == digest(POLICY.encode())
    trajectory = json.loads((out / "trajectory.json").read_text())
    first = trajectory["iterations"][0]["dev"][0]
    assert first["schema"] and not first["gate2"] and first["metrics"] is None
    assert trajectory["eval"][0]["metrics"]["loop_ii"]
    assert trajectory["eval"][0]["reference"]["loop_ii"]
    for split, specs in [("dev", [unroll, branch]), ("eval", [held])]:
        assert summary[split]["gate2_valid_count"] == len(specs)
        assert len(summary["schedules"][split]) == len(specs)
        for files, rel in zip(specs, summary["schedules"][split]):
            design = json.loads(files[0].read_text())["design_id"]
            assert rel == f"schedules/{split}/{design}.schedule.json"
            assert verify_files(*files, out / rel).passed
            assert json.loads((out / rel).read_text())["gate2_report"]["passed"]


def test_cli_stage2(tmp_path, unroll):
    def cli(*args):
        result = subprocess.run(
            [sys.executable, "-m", "cli", *args], capture_output=True, text=True, timeout=15
        )
        assert result.stdout, result.stderr
        return result.returncode, json.loads(result.stdout)

    dest = tmp_path / "custom" / "schedule.json"
    rc, report = cli("schedule", *unroll, "--policy", POLICY_PATH, "--output", dest)
    assert rc == 0 and report["passed"] and verify_files(*unroll, dest).passed
    bad = tmp_path / "bad.py"
    bad.write_text(ENTRY + "import os")
    rc, report = cli("schedule", *unroll, "--policy", bad)
    assert rc == 1 and report["error_kind"] == "ast"
    assert not unroll[0].with_name("schedule.json").exists()
    out = tmp_path / "offline"
    inputs = ["--dev", unroll[0].parent, "--output", out]
    mock = ["--provider", "mock", "--mock-policy", bad, POLICY_PATH, "--budget", "2"]
    limits = ["--solver-timeout", "2", "--max-solver-calls", "5"]
    rc, summary = cli("eval-stage2", *inputs, *mock, *limits, "--feedback", "outcome_only")
    assert rc == 0 and summary["best_iteration"] == 2
    second = json.loads((out / "trajectory.json").read_text())["iterations"][1]
    assert "forbidden import" not in second["prompt"]["user"]
    assert verify_files(*unroll, out / summary["schedules"]["dev"][0]).passed

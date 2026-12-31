import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from agent_examples import peeled_nested

from hyperblock_opt.gate1 import verify_files
from hyperblock_opt.pipeline import build
from ir.cdfg import CDFG, CFG, BasicBlock, Hazards, Operation, Pragmas, Profile
from ir.hyperblock import Checks
from ir.validation import digest, serialize
from llm.sandbox import _command, run_policy
from stage1_eval.runner import evaluate_stage1
from stage1_eval.scoring import Kernel, rank, score_policy, structural_metrics


def test_project_isolation():
    forbidden = {"experiments", "registry", "model_adapters", "Light_HLS"}
    for path in (Path(__file__).parents[1] / "src").rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names]
                if isinstance(node, ast.ImportFrom) and node.module:
                    names.append(node.module)
                for name in names:
                    assert not forbidden.intersection(name.split(".")), (path, name)


@pytest.mark.parametrize(
    "code",
    [
        "import os",
        "import subprocess",
        "from hyperblock_opt import pipeline",
        "import socket",
        "from . import json",
        "from dataclasses import sys",
        "open('x')",
        "eval('1')",
        "exec('pass')",
        "__import__('sys')",
        "import json; json.__dict__",
        "import pathlib",
    ],
)
def test_sandbox_denies(code):
    result = run_policy("def build_hyperblock(cdfg):\n    " + code, {})
    assert not result.ok and result.error_kind == "ast"


def test_timeout_and_namespace():
    result = run_policy("def build_hyperblock(cdfg):\n    while True: pass", {}, 0.2)
    assert not result.ok and result.error_kind == "timeout"
    assert result.runtime_seconds < 2
    cmd = _command()
    assert "--unshare-all" in cmd and "--share-net" not in cmd
    assert "/proc" not in cmd and "--clearenv" in cmd
    assert not any("hyperblock_opt" in arg for arg in cmd)
    # Inspect the actual namespace using a trusted probe in place of the policy worker.
    probe = """
import importlib.util, os, socket
assert os.listdir('/tmp') == []
assert all(name == 'lo' for _, name in socket.if_nameindex())
assert importlib.util.find_spec('hyperblock_opt') is None
assert 'TEST_SECRET' not in os.environ
assert not any(os.path.exists(path) for path in ('/home', '/profile', '/proc'))
"""
    subprocess.run(cmd[:-1] + ["-c", probe], env={"TEST_SECRET": "dummy"}, check=True, timeout=5)


def _fixture(path: Path, name: str) -> Path:
    block = BasicBlock(
        "bb_0", "private_label", ["op_0"], [], [], None, Hazards(False, False, False), 1.0
    )
    op = Operation(
        "op_0", "bb_0", "ret", 0, "ret", [], None, False, [], "ret", None, None, "", True, False
    )
    graph = CDFG(
        "1.0",
        name,
        "private_top",
        "annotated_input_ir.ll",
        "1" * 64,
        CFG("bb_0", ["bb_0"], [block], []),
        [op],
        [],
        [],
        [],
        Pragmas([], []),
        Profile("static_est", {}, {}, "/home/private/file"),
    )
    path.write_bytes(serialize(graph) + b"  \n")  # byte hash differs from re-serialization
    return path


POLICY = """
def build_hyperblock(cdfg: dict) -> dict:
    from copy import deepcopy
    block = cdfg['cfg']['entry_bb']
    op = deepcopy(cdfg['ops'][0])
    keep = ('id','bb','opcode','bitwidth','fu_type','inputs','output','side_effect','phi_incoming')
    item = {k:op[k] for k in keep}
    item.update(orig_op_id=op['id'], clone_of=None, bb_origin=block, predicate='p_0')
    root = dict(id='p_0', expr='true', parent=None, defining_op=None, sense=None)
    hb = dict(id='hb_0', entry_bb=block, selected_bbs=[block], excluded_bbs=[], scores={},
              legalization=dict(tail_duplications=[],loop_peelings=[],peeled_clones=[]),
              routes=[], phg=dict(root_pred='p_0', nodes=[root], disjoint_pairs=[]),
              operations=[item],pruned_dag=dict(edges=[], pruned_waw_edges=[]),optimizations={})
    return dict(schema_version='1.0',design_id=cdfg['design_id'],cdfg_sha256=cdfg['cdfg_sha256'],
                hyperblocks=[hb],gate1_report=dict(passed=True,checks=CHECKS,errors=[]))
""".replace("CHECKS", repr(dict.fromkeys(Checks.__annotations__, True)))
BAD = POLICY.replace("selected_bbs=[block]", "selected_bbs=[]")


def test_mock_refinement_and_frozen_transfer(tmp_path):
    dev = _fixture(tmp_path / "dev.json", "visible")
    hidden = _fixture(tmp_path / "eval.json", "withheld")
    prompts = []

    def propose(prompt):
        prompts.append(prompt)
        assert all(x not in prompt for x in ("private_top", "private_label", "/home", "withheld"))
        assert "kernel_anon" in prompt and digest(dev.read_bytes()) in prompt
        if len(prompts) == 1:
            return BAD
        assert "single_entry: invalid entry" in prompt and '"single_entry": false' in prompt
        return POLICY

    out = tmp_path / "results"
    summary = evaluate_stage1(
        [dev], eval_cdfgs=[hidden], budget=2, provider="mock", mock=propose, output=out
    )
    assert len(prompts) == 2 and summary == json.loads((out / "summary.json").read_text())
    assert summary["reference_baseline"] == "vericert_pldi24"
    assert summary["best_iteration"] == 2
    assert (out / "best_policy.py").read_text() == POLICY
    data = json.loads((out / "trajectory.json").read_text())
    first, last = data["iterations"]
    row = first["dev"][0]
    assert row["exec"] and row["schema"] and not row["gate1"] and row["metrics"] is None
    assert last["provider"]["answer"]["policy"] == POLICY
    assert last["prompt"]["user"] == prompts[1]
    assert summary["dev"]["gate1_valid_rate"] == summary["eval"]["gate1_valid_rate"] == 1
    assert data["eval"][0]["design_id"] == "withheld"
    assert data["eval"][0]["metrics"] == data["eval"][0]["reference"]
    assert summary["hyperblocks"] == {
        "dev": ["hyperblocks/dev/visible.hyperblock.json"],
        "eval": ["hyperblocks/eval/withheld.hyperblock.json"],
    }
    dev_hb = out / "hyperblocks/dev/visible.hyperblock.json"
    eval_hb = out / "hyperblocks/eval/withheld.hyperblock.json"
    assert verify_files(dev, dev_hb).passed and verify_files(hidden, eval_hb).passed
    assert json.loads(dev_hb.read_text())["gate1_report"]["passed"]


def test_cli_hyperblock_policy(tmp_path):
    cdfg = _fixture(tmp_path / "cdfg.json", "design_cli")
    good_policy = tmp_path / "good.py"
    good_policy.write_text(POLICY)
    out = tmp_path / "custom" / "hb.json"
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")}
    res = subprocess.run(
        [sys.executable, "-m", "cli", "hyperblock", str(cdfg), "--policy", str(good_policy), "--output", str(out)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert res.returncode == 0, res.stderr + res.stdout
    assert json.loads(res.stdout)["passed"] and verify_files(cdfg, out).passed

    bad_policy = tmp_path / "bad.py"
    bad_policy.write_text("def build_hyperblock(cdfg):\n    import os\n    return {}")
    fail = subprocess.run(
        [sys.executable, "-m", "cli", "hyperblock", str(cdfg), "--policy", str(bad_policy), "--output", str(tmp_path / "nope.json")],
        capture_output=True,
        text=True,
        env=env,
    )
    assert fail.returncode == 1 and not (tmp_path / "nope.json").exists()
    assert json.loads(fail.stdout)["error_kind"] == "ast"


def test_canned_outcome_and_funnel(tmp_path):
    path = _fixture(tmp_path / "dev.json", "dev")
    out = tmp_path / "results"
    failure = "def build_hyperblock(cdfg): return {}"
    evaluate_stage1(
        [path],
        budget=3,
        provider="mock",
        mock=[failure, POLICY, BAD],
        output=out,
        feedback="outcome_only",
    )
    data = json.loads((out / "trajectory.json").read_text())
    assert data["best_iteration"] == 2
    first, second, _ = data["iterations"]
    assert first["dev"][0]["stage"] == "Schema" and not first["dev"][0]["schema"]
    assert "Field required" not in second["prompt"]["user"]
    kernel = Kernel.load(path)
    assert score_policy("import os", kernel)["stage"] == "Exec"
    wrong = POLICY.replace("cdfg['cdfg_sha256']", "'0'*64")
    row = score_policy(wrong, kernel)
    assert row["gate1_report"]["errors"] == [
        "semantic_equivalence: CDFG identity or digest mismatch"
    ]


def test_metrics_and_rank(diamond):
    hb = build(diamond)
    assert hb.gate1_report.passed
    metrics = structural_metrics(diamond, hb)
    assert metrics["hot_freq_coverage"] == 1 and metrics["dag_critical_depth"] >= 2
    assert metrics["pruned_waw_count"] and metrics["opt_count"] == 0
    stats = dict(
        gate1_valid_count=1,
        mean_hot_freq_coverage=1,
        mean_dag_depth_ratio=1,
        pruned_waw_count=1,
        opt_count=0,
    )
    assert rank(stats) > rank(dict(stats, gate1_valid_count=0, opt_count=100))
    assert rank(stats) > rank(dict(stats, mean_hot_freq_coverage=0.5, mean_dag_depth_ratio=0.1))
    assert rank(stats) > rank(dict(stats, mean_dag_depth_ratio=1.5, opt_count=100))
    assert rank(stats) < rank(dict(stats, opt_count=1))


def test_frequency_counts_each_peeled_origin_once(dynamic):
    graph, _, _ = dynamic
    first = peeled_nested(graph, 1)
    second = peeled_nested(graph, 2)
    assert first.gate1_report.passed and second.gate1_report.passed
    a = structural_metrics(graph, first)
    b = structural_metrics(graph, second)
    assert 0 < a["hot_freq_coverage"] == b["hot_freq_coverage"] <= 1
    assert a["dag_critical_depth"] < b["dag_critical_depth"]

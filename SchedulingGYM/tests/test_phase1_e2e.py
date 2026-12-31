import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from conftest import FIXTURES, NESTED, PARTITION, TOP

from hyperblock_opt.gate1 import verify_files
from ir.validation import digest


@pytest.mark.parametrize(
    "source,top,extra,profile",
    [
        (NESTED, "f", ["--driver", FIXTURES / "driver.c"], "dynamic"),
        (PARTITION, TOP, [], "static_est"),
    ],
)
def test_phase1_cli(tmp_path, source, top, extra, profile):
    env = dict(
        os.environ,
        PYTHONPATH=str(Path(__file__).parents[1] / "src")
        + os.pathsep
        + os.environ.get("PYTHONPATH", ""),
    )
    cmd = [sys.executable, "-m", "cli"]
    run = subprocess.run(
        [
            *cmd,
            "phase1",
            source,
            "--top",
            top,
            "--output",
            tmp_path,
            "--board",
            "u250",
            "--freq",
            "100MHz",
            *extra,
        ],
        capture_output=True,
        text=True,
        env=env,
    )
    assert run.returncode == 0, run.stderr + run.stdout
    assert json.loads(run.stdout)["passed"]
    assert {p.name for p in tmp_path.iterdir()} == {
        "annotated_input_ir.ll",
        "cdfg.json",
        "device.json",
        "hyperblock.json",
    }
    cdfg, hb = tmp_path / "cdfg.json", tmp_path / "hyperblock.json"
    assert json.loads(cdfg.read_text())["profile"]["source"] == profile
    data = json.loads(hb.read_text())
    assert data["cdfg_sha256"] == digest(cdfg.read_bytes())
    assert verify_files(cdfg, hb).passed
    data["hyperblocks"][0]["operations"].pop()
    hb.write_text(json.dumps(data))
    verdict = subprocess.run([*cmd, "verify", cdfg, hb], capture_output=True, text=True, env=env)
    assert (
        verdict.returncode == 1 and not json.loads(verdict.stdout)["checks"]["semantic_equivalence"]
    )


@pytest.mark.parametrize(
    "options,expected",
    [
        (["--rounds", "0"], 4),
        (["--max-inline-ops", "1"], 4),
        (["--max-succs", "1"], 3),
        (["--rounds", "3", "--max-inline-ops", "50", "--max-succs", "2"], 1),
    ],
)
def test_hyperblock_cli_parameters(diamond, tmp_path, options, expected):
    from ir.validation import serialize

    path = tmp_path / "cdfg.json"
    path.write_bytes(serialize(diamond))
    output = subprocess.check_output(
        [sys.executable, "-m", "cli", "hyperblock", path, *options], text=True
    )
    assert json.loads(output)["passed"]
    data = json.loads((tmp_path / "hyperblock.json").read_text())
    assert len(data["hyperblocks"]) == expected

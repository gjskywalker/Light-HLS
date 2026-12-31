"""Only this boundary knows the layout of the host compiler's reports."""

import json
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(os.environ.get("SG_ROOT", Path(__file__).resolve().parents[3]))
LIB = ROOT / "Light_HLS/HLS_Data_Lib"
BINARY = ROOT / "Light_HLS/Tests/Light_HLS_Top/build/Light_HLS_Top"
RUNS = ROOT / "runs/scheduling_gym"
LLVM = Path("/usr/local/bin")


@dataclass
class Reports:
    ir: Path
    config: str
    schedule: dict
    binding: dict
    source: str


def extract(source: Path, top: str, board: str, mhz: float, work: Path) -> Reports:
    args = [
        BINARY,
        source.resolve(),
        top,
        "--freq",
        f"{mhz:g}MHz",
        "--board",
        board,
        "--synthesis",
        "disable",
        "--output",
        work,
    ]
    env = dict(
        os.environ, HI_HLS_LIB_PATH=str(LIB), TMPDIR=str(work), PATH=f"{LLVM}:{os.environ['PATH']}"
    )
    proc = subprocess.run(
        args,
        cwd=work,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=180,
        text=True,
        errors="replace",
    )
    reports = work / "reports"
    hidden = reports / ".lighthls"
    if proc.returncode or not (hidden / "top_output.ll").exists():
        raise RuntimeError(f"front-end failed ({proc.returncode})\n{proc.stdout[-2500:]}")
    config = (hidden / "effective_config.cfg").read_text()
    schedule = json.loads((reports / "scheduling/schedule.json").read_text())
    binding = reports / "binding/binding.json"
    return Reports(
        hidden / "top_output.ll",
        config,
        schedule,
        json.loads(binding.read_text()) if binding.exists() else {},
        (hidden / "tmp_loopLabeled.cc").read_text()
        if (hidden / "tmp_loopLabeled.cc").exists()
        else source.read_text(),
    )

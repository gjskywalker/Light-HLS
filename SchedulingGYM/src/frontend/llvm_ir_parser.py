"""Use LLVM's IRReader, DominatorTree, LoopInfo and ScalarEvolution, then detach."""

import json
import os
import shlex
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

from ir.cdfg import CFG, BasicBlock, ControlEdge, Hazards, Incoming, Loop, Operation
from ir.validation import digest

from .light_hls_bridge import LLVM, RUNS


def _adapter() -> Path:
    src = Path(__file__).with_name("extract.cpp")
    cfg = LLVM / "llvm-config"
    flags = subprocess.check_output(
        [cfg, "--cxxflags", "--ldflags", "--libs", "core", "irreader", "analysis", "--system-libs"]
    )
    key = digest(src.read_bytes() + flags + str(cfg.stat().st_mtime_ns).encode())[:16]
    cache = RUNS / "cache"
    cache.mkdir(parents=True, exist_ok=True)
    binary = cache / f"llvm-reader-{key}"
    if not binary.exists():
        with TemporaryDirectory(dir=cache) as tmp:
            out = Path(tmp) / "reader"
            subprocess.run(
                ["g++", src, *shlex.split(flags.decode()), "-o", out],
                check=True,
                env=dict(os.environ, TMPDIR=tmp),
                timeout=180,
            )
            out.replace(binary)
    return binary


def parse(
    ir: Path, top: str, annotated_ir: Path
) -> tuple[CFG, list[Operation], list[Loop], dict[str, str], dict[str, int], dict[str, dict]]:
    raw = json.loads(subprocess.check_output([_adapter(), ir, top, annotated_ir], timeout=90))
    # Strip the ephemeral working directory, retaining all debug locations.
    records = annotated_ir.read_text().splitlines(keepends=True)
    annotated_ir.write_text(
        "".join(
            record.replace(str(ir.parent), ".")
            if record.startswith("; ModuleID") or " = !DIFile(" in record
            else record
            for record in records
        )
    )
    ops, lines = [], {}
    for info in raw["ops"]:
        code = info["opcode"]
        lines[info["id"]] = info.pop("line")
        info["phi_incoming"] = [Incoming(**pair) for pair in info["phi_incoming"]]
        effect = {"br": "branch", "ret": "ret", "load": "load", "store": "store", "call": "call"}
        fu = "d" + code[1:] if code.startswith("f") and info["bitwidth"] == 64 else code
        ops.append(
            Operation(
                **info, fu_type=fu, side_effect=effect.get(code, "none"), mem_id=None, bank_id=None
            )
        )
    by_id = {o.id: o for o in ops}
    blocks = {
        b["id"]: BasicBlock(**b, preds=[], hazards=Hazards(False, False, False), exec_freq=0)
        for b in raw["blocks"]
    }
    edges = []
    for bb in blocks.values():
        term = by_id[bb.op_ids[-1]]
        for i, dst in enumerate(bb.succs):
            blocks[dst].preds.append(bb.id)
            cond = term.inputs[0] if term.inputs else None
            edges.append(
                ControlEdge(
                    bb.id,
                    dst,
                    cond if cond in by_id else None,
                    i == 0 if cond else None,
                    1 / len(bb.succs),
                )
            )
    cfg = CFG(
        next(iter(blocks)),
        [b.id for b in blocks.values() if not b.succs],
        list(blocks.values()),
        edges,
    )
    loops = []
    for i, item in enumerate(raw["loops"]):
        parent = next((x.id for x in reversed(loops) if item["header_bb"] in x.body_bbs), None)
        item["trip_count_est"] = item["trip_count_est"] or None
        loops.append(Loop(id=f"loop_{i}", parent_loop=parent, **item))
    return cfg, ops, loops, raw["roots"], lines, raw.get("accesses", {})

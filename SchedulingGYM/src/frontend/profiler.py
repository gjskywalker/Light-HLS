"""Source coverage projected through LLVM debug locations and loop structure."""

import json
import os
import subprocess
from pathlib import Path

from ir.cdfg import CDFG, Profile

from .light_hls_bridge import LLVM


def collect(source: Path, driver: Path, top: str, work: Path, timeout: float) -> dict:
    binary, raw, merged = (work / name for name in ("profile", "run.profraw", "run.profdata"))

    def run(tool: str | Path, *args: str | Path) -> bytes:
        return subprocess.check_output(
            [tool, *args],
            cwd=work,
            timeout=timeout,
            env=dict(os.environ, TMPDIR=str(work), LLVM_PROFILE_FILE=str(raw)),
        )

    run(
        LLVM / "clang++",
        "-O1",
        "-fprofile-instr-generate",
        "-fcoverage-mapping",
        "-Wno-deprecated",
        "-Wno-unknown-pragmas",
        source.resolve(),
        driver.resolve(),
        "-o",
        binary,
    )
    run(binary)
    run(LLVM / "llvm-profdata", "merge", raw, "-o", merged)
    data = json.loads(run(LLVM / "llvm-cov", "export", binary, f"-instr-profile={merged}"))
    functions = [
        f
        for f in data["data"][0]["functions"]
        if Path(f["filenames"][0]).resolve() == source.resolve()
    ]
    for f in functions:
        name = run(LLVM / "llvm-cxxfilt", f["name"]).decode().strip().split("(")[0]
        if name == top:
            if not f["count"]:
                raise ValueError("driver did not exercise the top function")
            return f
    raise ValueError("no coverage record for top function")


def estimate(g: CDFG, lines: dict[str, int], coverage: dict | None) -> Profile:
    blocks = g.blocks
    counts = {b: 1.0 for b in blocks}
    back = {}
    for loop in g.loops:
        trips = loop.trip_count_est or 8
        for b in loop.body_bbs:
            counts[b] *= trips
        for b in loop.latch_bbs:
            back[b] = (loop.header_bb, 1 - 1 / trips)
    if coverage is not None:
        factors = {
            d.loop_id: d.factor
            for d in g.pragmas.applied
            if d.kind == "loop_unroll" and d.loop_id and d.factor
        }
        branches = {r[0]: r[4:6] for r in coverage["branches"]}
        regions = [r for r in coverage["regions"] if r[7] == 0 and r[5] == 0]
        for b, block in blocks.items():
            counts[b] *= coverage["count"]
            locations = [lines[o] for o in block.op_ids if lines[o]]
            matches = [r for r in regions if any(r[0] <= line <= r[2] for line in locations)]
            if matches:
                counts[b] = min(matches, key=lambda r: (r[2] - r[0], r[3] - r[1]))[4]
        counts[g.cfg.entry_bb] = coverage["count"]
        for loop in g.loops:
            for latch in loop.latch_bbs:
                loc = lines[blocks[latch].op_ids[-1]]
                if loc not in branches:
                    continue
                taken, exits = branches[loc]
                # Coverage counts scalar iterations. The residual loop visits one
                # group per unrolled iteration, with a possible scalar epilogue.
                factor = factors.get(loop.id, 1)
                if factor > 1:
                    taken = (
                        min(taken // factor, exits * loop.trip_count_est)
                        if loop.trip_count_est
                        else taken // factor
                    )
                    for member in loop.body_bbs:
                        if counts[member] > taken:
                            counts[member] /= factor
                # Rotated counted loops execute the latch N times and return N-1 times.
                counts[loop.header_bb] = counts[latch] = taken
                back[latch] = (loop.header_bb, max(0, 1 - exits / taken) if taken else 0)
        for b in g.cfg.exit_bbs:
            if len(g.cfg.exit_bbs) == 1:
                counts[b] = coverage["count"]
    probs = {}
    for e in g.cfg.control_edges:
        src = blocks[e.src]
        if len(src.succs) == 2:
            if e.src in back:
                header, p = back[e.src]
                e.prob = p if e.dst == header else 1 - p
            elif coverage:
                # Optimizations may invert a source comparison. Prefer successor
                # region counts where they partition the executions of this BB.
                weights = [counts[s] for s in src.succs]
                measured = branches.get(lines[src.op_ids[-1]])
                if measured and sum(weights) != sum(measured):
                    weights = measured
                if sum(weights):
                    e.prob = weights[0 if e.branch_sense else 1] / sum(weights)
                    counts[e.src] = sum(weights)
        probs[f"{e.src}->{e.dst}"] = e.prob
    for b, block in blocks.items():
        block.exec_freq = counts[b]
    if coverage:
        return Profile(
            "dynamic",
            counts,
            probs,
            "Source regions projected by debug lines; structural fallback for unmapped blocks.",
        )
    return Profile(
        "static_est",
        counts,
        probs,
        "Loop trip products (unknown = 8); equal non-loop branch weights.",
    )

"""Vericert PLDI 2024 baseline, ymherklotz/vericert @ 8df09a18.

Compiler.v:255-269 orders CondElim.v:31-40, 3 x IfConversion.v:50-254,
DeadBlocks.v:32-81 and GiblePargen (Schedule.ml:663-735).
"""

from pathlib import Path

from ir.cdfg import CDFG
from ir.hyperblock import Checks, GateReport, Hyperblocks
from ir.validation import digest, read, serialize

from .gate1 import verify
from .lowering import Lowerer
from .vericert import transform


def build(
    g: CDFG,
    *,
    rounds: int = 3,
    max_inline_ops: int = 50,
    max_succs: int = 2,
    source_bytes: bytes | None = None,
) -> Hyperblocks:
    live = transform(g, rounds, max_inline_ops, max_succs)
    lowerer = Lowerer(g, live)
    result = Hyperblocks(
        "1.0",
        g.design_id,
        digest(source_bytes or serialize(g)),
        [lowerer.emit(i, block) for i, block in enumerate(live.values())],
        GateReport(False, Checks.uniform(True), []),
    )
    result.gate1_report = verify(g, result, source_bytes=source_bytes)
    return result


def run(path: Path, *, output: Path | None = None, **options) -> Hyperblocks:
    result = build(read(path, CDFG), source_bytes=path.read_bytes(), **options)
    dest = output or path.with_name("hyperblock.json")
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(serialize(result))
    return result

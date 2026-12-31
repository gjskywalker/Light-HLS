from pathlib import Path
from tempfile import TemporaryDirectory

from ir.cdfg import CDFG, Pragmas, Profile
from ir.device import Device
from ir.validation import digest, serialize

from . import directives, light_hls_bridge, llvm_ir_parser, profiler
from .dependencies import analyze
from .device_loader import load_device


def frontend(
    source: Path,
    top: str,
    output: Path,
    *,
    board: str = "u250",
    mhz: float = 100,
    driver: Path | None = None,
    timeout: float = 30,
) -> tuple[CDFG, Device]:
    device = load_device(board, mhz)
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=output) as workdir:
        work = Path(workdir)
        reports = light_hls_bridge.extract(source, top, board, mhz, work)
        annotated_ir = work / "annotated_input_ir.ll"
        cfg, ops, loops, roots, lines, accesses = llvm_ir_parser.parse(
            reports.ir, top, annotated_ir
        )
        sha = digest(annotated_ir.read_bytes())
        graph = CDFG(
            "1.0",
            "design_" + sha[:16],
            top,
            annotated_ir.name,
            sha,
            cfg,
            ops,
            [],
            loops,
            [],
            Pragmas([], []),
            Profile("static_est", {}, {}, ""),
        )
        directives.annotate(graph, reports, roots, accesses)
        analyze(graph, accesses)
        coverage = profiler.collect(source, driver, top, work, timeout) if driver else None
        graph.profile = profiler.estimate(graph, lines, coverage)
        for name, obj in (("cdfg", graph), ("device", device)):
            (work / f"{name}.json").write_bytes(serialize(obj))
        for name in ("annotated_input_ir.ll", "cdfg.json", "device.json"):
            (work / name).replace(output / name)
    return graph, device

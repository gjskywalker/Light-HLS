from pathlib import Path

import pytest

from frontend.dependencies import analyze
from frontend.directives import resolve_addresses
from frontend.light_hls_bridge import ROOT
from frontend.llvm_ir_parser import parse
from frontend.pipeline import frontend
from frontend.profiler import estimate
from ir.cdfg import CDFG, Memory, Partition, Pragmas, Profile
from ir.validation import digest

FIXTURES = Path(__file__).parent / "fixtures"
APP = ROOT / "Light_HLS/App"
NESTED = APP / "2dloop2darray_ifinloop/2dloop2darray_ifinloop.c"
TOP = "backend_array_partition_pipeline_complete"
PARTITION = APP / "backend_array_partition" / (TOP + ".cpp")


@pytest.fixture(scope="session")
def dynamic(tmp_path_factory):
    path = tmp_path_factory.mktemp("dynamic")
    g, d = frontend(NESTED, "f", path, driver=FIXTURES / "driver.c")
    return g, d, path


@pytest.fixture(scope="session")
def partition(tmp_path_factory):
    path = tmp_path_factory.mktemp("partition")
    g, d = frontend(PARTITION, TOP, path, board="artix7_a12t")
    return g, d, path


@pytest.fixture
def parse_graph(tmp_path):
    def make(text: str) -> CDFG:
        ir, annotated_ir = tmp_path / "input.ll", tmp_path / "annotated_input_ir.ll"
        ir.write_text(text)
        cfg, ops, loops, roots, lines, accesses = parse(ir, "kernel", annotated_ir)
        memories = [
            Memory(f"mem_{i}", f"mem_{i}", "arg_ram", 1, 1, Partition("none", 0, 1, 1))
            for i in range(len(roots))
        ]
        g = CDFG(
            "1.0",
            "fixture",
            "kernel",
            annotated_ir.name,
            digest(annotated_ir.read_bytes()),
            cfg,
            ops,
            [],
            loops,
            memories,
            Pragmas([], []),
            Profile("static_est", {}, {}, ""),
        )
        resolve_addresses(g, {r: m.id for r, m in zip(roots, memories)}, {}, {}, accesses=accesses)
        analyze(g, accesses)
        g.profile = estimate(g, lines, None)
        return g

    return make


@pytest.fixture
def diamond(parse_graph):
    return parse_graph("""
define i32 @kernel(i1 %p, i32 %x, ptr %out) {
entry:
  br i1 %p, label %yes, label %no
yes:
  %a = add i32 %x, 3
  %u = mul i32 %x, 2
  store i32 %u, ptr %out
  br label %join
no:
  %b = add i32 %x, 3
  %v = xor i32 %x, 1
  store i32 %v, ptr %out
  br label %join
join:
  %result = phi i32 [ %a, %yes ], [ %b, %no ]
  ret i32 %result
}
""")

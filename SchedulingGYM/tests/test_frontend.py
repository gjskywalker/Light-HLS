import re
import subprocess

import pytest
from conftest import FIXTURES, NESTED

from frontend.directives import resolve_addresses
from frontend.pipeline import frontend
from ir.cdfg import Partition
from ir.validation import digest


def test_annotated_input_ir_and_loop_analysis(dynamic):
    g, d, path = dynamic
    ir = path / "annotated_input_ir.ll"
    subprocess.run(["/usr/local/bin/llvm-as", ir, "-o", path / "verified.bc"], check=True)
    assert digest(ir.read_bytes()) == g.annotated_input_ir_sha256
    ll = ir.read_text()
    assert "llvm.dbg.value" in ll and "sg.op" in ll
    ids = dict(re.findall(r'!(\d+) = !\{!"(\w+)"\}', ll))
    assert [ids[k] for k in re.findall(r"!sg.op !(\d+)", ll)] == list(g.by_id)
    assert [ids[k] for k in re.findall(r"!sg.bb !(\d+)", ll)] == list(g.blocks)
    assert not any("llvm.dbg." in line and "!sg.op" in line for line in ll.splitlines())
    assert [(loop.parent_loop, loop.trip_count_est) for loop in g.loops] == [
        (None, 99),
        ("loop_0", 50),
    ]
    assert all(
        any(e.kind == "SSA_RAW" and e.distance == 1 for e in loop.carried_dep_edges)
        for loop in g.loops
    )
    inner_mem = [e for e in g.loops[1].carried_dep_edges if e.kind.startswith("MEM_")]
    outer_mem = [e for e in g.loops[0].carried_dep_edges if e.kind.startswith("MEM_")]
    assert [(e.kind, e.distance, e.may_alias) for e in inner_mem] == [("MEM_RAW", 1, False)]
    assert len(outer_mem) == 3 and all(
        (e.kind, e.distance, e.may_alias) == ("MEM_RAW", 1, False) for e in outer_mem
    )
    assert {"MEM_RAW", "CTRL", "SSA_RAW"} == {e.kind for e in g.dep_edges}
    assert g.blocks["bb_7"].dom_parent == "bb_4"
    assert {o.mem_id for o in g.ops if o.side_effect in {"load", "store"}} == {"mem_0"}
    assert d.board == "u250" and d.operators["add:32"].delay_ns == 0.88
    assert d.operators["load:0"].latency_cycles == 1


def test_real_pgo(dynamic):
    g, _, _ = dynamic
    assert g.profile.source == "dynamic"
    counts = {b.orig_label: b.exec_freq for b in g.blocks.values()}
    assert counts["if.then"] == counts["if.else"] == 2475
    assert counts["for.body4"] == counts["for.inc"] == 4950
    assert g.profile.edge_probs["bb_7->bb_4"] == pytest.approx(49 / 50)
    assert g.profile.edge_probs["bb_4->bb_6"] == 0.5


def test_partition_and_pipeline(partition):
    g, d, _ = partition
    assert g.profile.source == "static_est" and g.loops[0].trip_count_est == 4
    assert d.board == "artix7_a12t" and d.clock_period_ns == 10
    assert d.part == "xa7a12tcsg325-1q"
    assert [a.kind for a in g.pragmas.applied].count("interface") == 2
    p = next(a for a in g.pragmas.applied if a.kind == "array_partition")
    assert p.mem_id == "mem_0" and p.factor == g.memories[0].partition.banks == 4
    assert p.mode == "complete" and g.memories[0].partition.dim == 1
    assert next(o for o in g.ops if o.opcode == "load").bank_id is None
    assert next(o for o in g.ops if o.opcode == "store").mem_id == "mem_1"
    (ii,) = g.pragmas.constraints
    assert (ii.kind, ii.loop_id, ii.target_ii) == ("loop_pipeline", "loop_0", 1)


def test_real_unroll_and_limits(tmp_path):
    g, _ = frontend(FIXTURES / "unroll.cpp", "kernel", tmp_path)
    assert g.loops[0].trip_count_est == 4
    assert sum(o.opcode == "store" for o in g.ops) == 2
    assert any(a.kind == "loop_unroll" and a.factor == 2 for a in g.pragmas.applied)
    assert {c.kind for c in g.pragmas.constraints} == {"latency", "resource_limit"}


def test_static_reproducible(dynamic, tmp_path):
    g, _, path = dynamic
    other, _ = frontend(NESTED, "f", tmp_path)
    assert other.profile.source == "static_est"
    assert g.annotated_input_ir_sha256 == other.annotated_input_ir_sha256
    assert (tmp_path / "annotated_input_ir.ll").read_bytes() == (
        path / "annotated_input_ir.ll"
    ).read_bytes()
    assert other.profile.bb_counts["bb_4"] == 4950


def test_parse_special_instructions(parse_graph):
    g = parse_graph("""
declare float @helper(float)
define void @other() { ret void }
define float @kernel(ptr %a, float %x) {
  %addr = getelementptr float, ptr %a, i32 1
  %v = load float, ptr %addr
  %test = fcmp olt float %v, %x
  %pick = select i1 %test, float %x, float %v
  %ret = call float @helper(float %pick)
  ret float %ret
}
""")
    assert g.ops[2].comparison == "olt" and g.ops[1].mem_id == "mem_0"
    assert g.cfg.basic_blocks[0].hazards.has_call
    assert g.ops[3].inputs == ["op_2", "arg_1", "op_1"]


def test_unrolled_coverage_is_projected_to_residual_iterations(tmp_path):
    driver = tmp_path / "driver.c"
    driver.write_text("""
void kernel(int in[8], int out[8]);
int main(void) {
    int in[8] = {0}, out[8] = {0};
    kernel(in, out);
    return out[3];
}
""")
    g, _ = frontend(FIXTURES / "unroll.cpp", "kernel", tmp_path, driver=driver)
    (loop,) = g.loops
    assert g.profile.source == "dynamic"
    assert g.profile.bb_counts[loop.header_bb] == 4
    assert g.profile.edge_probs[f"{loop.latch_bbs[0]}->{loop.header_bb}"] == 0.75


def test_scev_loop_carried_distances(parse_graph):
    # 1) A[i] = A[i] + 1: zero loop-carried MEM edges, exact intra-iteration MEM_WAR.
    indep = parse_graph("""
define void @kernel(ptr %a) {
entry:
  br label %loop
loop:
  %i = phi i64 [ 0, %entry ], [ %next, %loop ]
  %p = getelementptr inbounds i32, ptr %a, i64 %i
  %v = load i32, ptr %p
  %u = add i32 %v, 1
  store i32 %u, ptr %p
  %next = add nuw nsw i64 %i, 1
  %done = icmp eq i64 %next, 16
  br i1 %done, label %exit, label %loop
exit:
  ret void
}
""")
    assert not [e for e in indep.loops[0].carried_dep_edges if e.kind.startswith("MEM_")]
    assert [
        (e.kind, e.distance, e.may_alias) for e in indep.dep_edges if e.kind.startswith("MEM_")
    ] == [("MEM_WAR", 0, False)]

    # 2) A[i] = A[i-2] + 1: exact distance=2 MEM_RAW, no false WAW/WAR.
    dist2 = parse_graph("""
define void @kernel(ptr %a) {
entry:
  br label %loop
loop:
  %i = phi i64 [ 2, %entry ], [ %next, %loop ]
  %im2 = add nsw i64 %i, -2
  %p_r = getelementptr inbounds i32, ptr %a, i64 %im2
  %p_w = getelementptr inbounds i32, ptr %a, i64 %i
  %v = load i32, ptr %p_r
  %u = add i32 %v, 1
  store i32 %u, ptr %p_w
  %next = add nuw nsw i64 %i, 1
  %done = icmp eq i64 %next, 16
  br i1 %done, label %exit, label %loop
exit:
  ret void
}
""")
    carried = [e for e in dist2.loops[0].carried_dep_edges if e.kind.startswith("MEM_")]
    assert [(e.kind, e.distance, e.may_alias) for e in carried] == [("MEM_RAW", 2, False)]

    # 3) Indirect addressing A[idx[i]] = A[idx[i]] + 1: conservative sound fallback.
    indirect = parse_graph("""
define void @kernel(ptr %a, ptr %idx) {
entry:
  br label %loop
loop:
  %i = phi i64 [ 0, %entry ], [ %next, %loop ]
  %pi = getelementptr inbounds i64, ptr %idx, i64 %i
  %k = load i64, ptr %pi
  %pa = getelementptr inbounds i32, ptr %a, i64 %k
  %v = load i32, ptr %pa
  %u = add i32 %v, 1
  store i32 %u, ptr %pa
  %next = add nuw nsw i64 %i, 1
  %done = icmp eq i64 %next, 16
  br i1 %done, label %exit, label %loop
exit:
  ret void
}
""")
    carried_ind = [e for e in indirect.loops[0].carried_dep_edges if e.kind.startswith("MEM_")]
    assert carried_ind and all(e.distance == 1 and e.may_alias for e in carried_ind)


def test_multibank_partition_resolution(tmp_path, parse_graph):
    from frontend.light_hls_bridge import ROOT

    src = ROOT / "Light_HLS/App/backend_array_partition/backend_array_partition_cyclic.cpp"
    g, _ = frontend(src, "backend_array_partition_cyclic", tmp_path, board="artix7_a12t")
    loads = [o for o in g.ops if o.opcode == "load"]
    stores = [o for o in g.ops if o.opcode == "store"]
    assert [o.bank_id for o in loads] == [0, 1, 2, 3]
    assert [o.bank_id for o in stores] == [0]

    # Per-BB matching still resolves exact banks when bindings omit another BB's access,
    # and pure LLVM SCEV infers cyclic/block banks when Light-HLS bindings are absent.
    g2 = parse_graph("""
define void @kernel(ptr %a, ptr %b) {
entry:
  %p0 = getelementptr inbounds i32, ptr %a, i64 0
  %p1 = getelementptr inbounds i32, ptr %a, i64 1
  %v0 = load i32, ptr %p0
  %v1 = load i32, ptr %p1
  %s = add i32 %v0, %v1
  %q = getelementptr inbounds i32, ptr %b, i64 5
  store i32 %s, ptr %q
  ret void
}
""")
    g2.memories[0].partition = Partition("cyclic", 1, 4, 4)
    g2.memories[1].partition = Partition("block", 1, 2, 2)
    for o in g2.ops:
        o.bank_id = None
    scev = {
        o.id: {
            "affine": True,
            "base": "arg_0" if o.opcode == "load" else "arg_1",
            "offset": 0 if o.id == "op_2" else (1 if o.id == "op_3" else 5),
            "element_indexed": True,
            "element_bytes": 4,
            "terms": [],
        }
        for o in g2.ops
        if o.side_effect in {"load", "store"}
    }
    resolve_addresses(
        g2,
        {"arg_0": "mem_0", "arg_1": "mem_1"},
        {"memory_objects": [{"name": "b", "bank_depth": 4}]},
        {"a": "mem_0", "b": "mem_1"},
        accesses=scev,
    )
    assert [o.bank_id for o in g2.ops if o.opcode == "load"] == [0, 1]
    assert [o.bank_id for o in g2.ops if o.opcode == "store"] == [1]

"""Loop-carried distances, lazy MRT separation and scoped latency bounds."""

from copy import deepcopy

import pytest

from frontend.light_hls_bridge import ROOT
from frontend.pipeline import frontend
from hyperblock_opt.pipeline import build as hyperblock
from ir.cdfg import Limit, Pipeline
from ir.device import Cost, Device, MuxModel, Ports
from ir.schedule import Binding
from sdc_sched.gate2 import compute_metrics, verify
from sdc_sched.pipeline import build


@pytest.fixture
def board():
    logic = Cost(0.1, 0, 1, 0, 0)
    costs = {"load:0": Cost(1, 1, 0, 1, 0), "store:0": logic, "add:0": logic, "icmp:0": logic}
    return Device("1.0", "toy", "test", 5, 200, costs, MuxModel(0.1), Ports(1, 1))


def pipelined(g, board):
    g.pragmas.constraints.append(Pipeline("loop_pipeline", "loop_0", 1))
    h = hyperblock(g)
    s = build(g, h, board)
    assert s.gate2_report.passed, s.gate2_report.errors
    return g, h, board, s


@pytest.mark.parametrize("distance,expected", [(0, 1), (1, 2), (2, 1)])
def test_recurrence_distances(parse_graph, board, distance, expected):
    source = "%i" if not distance else "%prev"
    g = parse_graph(f"""
define void @kernel(ptr %a) {{
entry:
  br label %loop
loop:
  %i = phi i64 [ 2, %entry ], [ %next, %loop ]
  %prev = add nsw i64 %i, -{distance}
  %r = getelementptr inbounds i32, ptr %a, i64 {source}
  %w = getelementptr inbounds i32, ptr %a, i64 %i
  %v = load i32, ptr %r
  %u = add i32 %v, 1
  store i32 %u, ptr %w
  %next = add nuw nsw i64 %i, 1
  %done = icmp eq i64 %next, 16
  br i1 %done, label %exit, label %loop
exit:
  ret void
}}
""")
    (loop,) = g.loops
    assert [e.distance for e in loop.carried_dep_edges if e.kind == "MEM_RAW"] == (
        [distance] if distance else []
    )
    g, h, d, s = pipelined(g, board)
    assert s.loop_ii == {"loop_0": expected}
    # The entry is an empty HB, charged one cycle per invocation.
    assert s.summary_metrics.expected_total_cycles == 1 + 13 * expected + 2
    if distance == 1:
        s.loop_ii[loop.id] = 1
        assert not verify(g, h, d, s).checks.dependency_legality
    s.loop_ii.clear()
    assert not verify(g, h, d, s).checks.dependency_legality


@pytest.fixture
def indirect(parse_graph, board):
    board.operators["load:0"].latency_cycles = 2
    return parse_graph("""
define void @kernel(ptr %a) {
entry:
  br label %loop
loop:
  %i = phi i64 [ 0, %entry ], [ %next, %loop ]
  %p = getelementptr i32, ptr %a, i64 %i
  %first = load i32, ptr %p
  %q = getelementptr i32, ptr %a, i32 %first
  %second = load i32, ptr %q
  %next = add nuw nsw i64 %i, 1
  %done = icmp eq i64 %next, 16
  br i1 %done, label %exit, label %loop
exit:
  ret void
}
""")


def test_nonzero_shift_and_mrt_replay(indirect, board):
    g, h, d, s = pipelined(indirect, board)
    assert s.loop_ii == {"loop_0": 2}
    row = next(r for r in s.hb_schedules if r.sat_clauses)
    a, b = [o.id for o in g.ops if o.opcode == "load"]
    assert row.latency_cycles == 5 and (row.op_cycles[a], row.op_cycles[b]) == (0, 3)
    (clause,) = row.sat_clauses
    assert clause.kind == "modulo" and {atom.rhs for atom in clause.atoms} == {-3, 1}
    assert s.summary_metrics.estimated_ff == 1
    row.resource_binding = {a: Binding("read"), b: Binding("read")}
    assert verify(g, h, d, s).passed
    assert compute_metrics(g, h, d, s).estimated_ff == 1
    row.op_cycles[b] = 2
    row.sat_clauses.clear()
    checks = verify(g, h, d, s).checks
    assert not checks.resource_and_port_capacity and not checks.binding_consistency


@pytest.mark.parametrize("scope", ["loop_0", None])
def test_mrt_increase_ii_under_latency_cap(indirect, board, scope):
    indirect.pragmas.constraints.append(Limit("latency", {"max": "4"}, scope))
    g, h, d, s = pipelined(indirect, board)
    assert s.loop_ii == {"loop_0": 3}
    row = next(r for r in s.hb_schedules if r.latency_cycles)
    assert row.latency_cycles == 4 and not row.sat_clauses
    row.latency_cycles = 5
    assert not verify(g, h, d, s).checks.dependency_legality


def test_unknown_inner_trip_count_uses_parent_frequency(dynamic):
    source, d, _ = dynamic
    g = deepcopy(source)
    outer, inner = g.loops
    inner.trip_count_est = None
    g.pragmas.constraints.append(Pipeline("loop_pipeline", inner.id, 1))
    h = hyperblock(g)
    s = build(g, h, d)
    assert s.gate2_report.passed
    assert g.blocks[outer.header_bb].exec_freq == 99
    total = 0
    for hb, row in zip(h.hyperblocks, s.hb_schedules):
        if hb.entry_bb == inner.header_bb:
            total += 99 * (49 * s.loop_ii[inner.id] + row.latency_cycles)
        else:
            total += g.blocks[hb.entry_bb].exec_freq * max(1, row.latency_cycles)
    assert s.summary_metrics.expected_total_cycles == total


def test_fu_limits_and_minimum_latency(parse_graph, board):
    g = parse_graph("""
define i32 @kernel(i32 %i) {
entry:
  %a = add i32 %i, 1
  %b = add i32 %i, 2
  %c = add i32 %a, %b
  ret i32 %c
}
""")
    g.pragmas.constraints = [Limit("resource_limit", {"fu_type": "add", "limit": "1"})]
    h = hyperblock(g)
    s = build(g, h, board)
    (row,) = s.hb_schedules
    assert s.gate2_report.passed and row.latency_cycles == 3
    assert {c.kind for c in row.sat_clauses} == {"resource"}
    assert row.resource_binding and len({b.fu_id for b in row.resource_binding.values()}) == 1
    assert s.summary_metrics.estimated_lut == 49  # 1 shared add + 48 input MUX LUTs
    row.op_cycles["op_1"] = row.op_cycles["op_0"]
    assert not verify(g, h, board, s).checks.resource_and_port_capacity
    g.pragmas.constraints.append(Limit("latency", {"min": "5", "max": "5"}))
    s = build(g, hyperblock(g), board)
    (row,) = s.hb_schedules
    assert s.gate2_report.passed and row.latency_cycles == max(row.op_cycles.values()) + 1 == 5
    g.pragmas.constraints[-1].parameters = {"max": "2"}
    with pytest.raises(ValueError, match="latency"):
        build(g, hyperblock(g), board)


def test_real_cyclic_partition(tmp_path):
    name = "backend_array_partition_cyclic"
    src = ROOT / "Light_HLS/App/backend_array_partition" / f"{name}.cpp"
    g, d = frontend(src, name, tmp_path, board="artix7_a12t")
    assert [o.bank_id for o in g.ops if o.opcode == "load"] == [0, 1, 2, 3]
    h = hyperblock(g)
    s = build(g, h, d)
    assert s.gate2_report.passed and s.loop_ii == {"loop_0": 1}
    assert s.summary_metrics.expected_total_cycles == 6
    for key in ("device_sha256", "cdfg_sha256", "hyperblock_sha256", "design_id"):
        altered = deepcopy(s)
        setattr(altered, key, "0" * 64)
        assert not verify(g, h, d, altered).checks.identity_and_coverage
    s.hb_schedules.append(s.hb_schedules[0])
    assert not verify(g, h, d, s).checks.identity_and_coverage

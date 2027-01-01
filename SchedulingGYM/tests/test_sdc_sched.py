"""Reference scheduling, independent replay and Phase 1 integration."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from frontend.pipeline import frontend
from hyperblock_opt.pipeline import build as hyperblock
from ir.cdfg import Limit, Partition
from ir.device import Cost, Device, MuxModel, Ports
from ir.schedule import Binding, DiffAtom, SATClause, SDCConstraint
from ir.validation import digest, serialize
from sdc_sched.constraints import dep_lat, disjoint_predicates, max_clique_demand
from sdc_sched.gate2 import compute_metrics, verify
from sdc_sched.pipeline import build
from sdc_sched.solver import Formulation, SDCSATSolver


@pytest.fixture
def device():
    costs = {
        f"{fu}:0": Cost(delay, 0, 1, 2, 0)
        for fu, delay in dict(add=1, load=3, store=1, mul=1, xor=1).items()
    }
    return Device("1.0", "toy", "test", 5, 200, costs, MuxModel(1.1), Ports(2, 1))


@pytest.fixture
def fig2(parse_graph, device):
    # Dai, Liu & Zhang, FPGA 2018, Figs. 1-2. v0 bypasses the first adder.
    g = parse_graph("""
define void @kernel(ptr %a, ptr %b) {
entry:
  %v0 = load i32, ptr %a
  %v1 = load i32, ptr %a
  %v2 = load i32, ptr %a
  %v3 = add i32 %v1, %v2
  %v4 = add i32 %v0, %v3
  store i32 %v4, ptr %b
  ret void
}
""")
    g.memories[0].read_ports = 2
    h = hyperblock(g)
    return g, h, device, build(g, h, device)


def test_dai_fig2(fig2):
    g, h, d, schedule = fig2
    (row,) = schedule.hb_schedules
    assert row.latency_cycles == 2 and schedule.gate2_report.passed
    assert [row.op_cycles[f"op_{i}"] for i in range(6)] == [1, 0, 0, 0, 1, 1]
    assert {(c.u, c.v) for c in row.sdc_constraints if c.kind == "chaining"} == {
        ("op_1", "op_5"),
        ("op_2", "op_5"),
    }
    assert len(row.sat_clauses[0].atoms) == 6 and row.sat_clauses[0].kind == "port"
    # Imposing a greedy v0-before-v1 order costs one more cycle.
    hard = [c for c in row.sdc_constraints if not c.name.startswith("latest_")]
    hard.append(SDCConstraint("greedy", "op_0", "op_1", -1, "resource"))
    f = Formulation([*row.op_cycles, "__L__"], hard, objective={"__L__": 1})
    assert SDCSATSolver().solve(f).objective_value == 3
    schedule.gate2_report.passed = False
    schedule.summary_metrics.expected_total_cycles = 999
    assert verify(g, h, d, schedule).passed
    assert compute_metrics(g, h, d, schedule).expected_total_cycles == 2


def test_chain_and_binding_mux(parse_graph, device):
    g = parse_graph("""
define i32 @kernel(i32 %v) {
entry:
  %a = add i32 %v, 1
  %b = add i32 %a, 2
  %c = add i32 %b, 3
  ret i32 %c
}
""")
    device.operators["add:0"].delay_ns = 2
    h = hyperblock(g)
    s = build(g, h, device)
    (row,) = s.hb_schedules
    assert s.gate2_report.passed and row.latency_cycles == 2
    assert [row.op_cycles[f"op_{i}"] for i in range(3)] == [0, 0, 1]
    row.resource_binding = {"op_0": Binding("adder"), "op_2": Binding("adder")}
    checks = verify(g, h, device, s).checks
    assert checks.binding_consistency and not checks.timing_chaining
    assert compute_metrics(g, h, device, s).estimated_lut == 34  # 1 + 32 MUX + 1 unbound
    row.resource_binding = None
    row.op_cycles["op_2"] = 0
    row.sdc_constraints.clear()
    assert not verify(g, h, device, s).checks.timing_chaining


def test_disjoint_stores(diamond, device):
    h = hyperblock(diamond)
    (hb,) = h.hyperblocks
    stores = [o for o in hb.operations if o.opcode == "store"]
    assert len(stores) == 2 and max_clique_demand(stores, disjoint_predicates(hb)) == 1
    s = build(diamond, h, device)
    (row,) = s.hb_schedules
    assert {row.op_cycles[o.id] for o in stores} == {0}
    row.resource_binding = {o.id: Binding("shared") for o in stores}
    assert verify(diamond, h, device, s).passed


@pytest.mark.parametrize(
    "check,corrupt",
    [
        ("identity_and_coverage", lambda r: r.op_cycles.pop("op_3")),
        ("identity_and_coverage", lambda r: r.op_cycles.update(op_99=1)),
        ("identity_and_coverage", lambda r: setattr(r, "latency_cycles", 1)),
        ("dependency_legality", lambda r: r.op_cycles.update(op_4=0)),
        ("resource_and_port_capacity", lambda r: r.op_cycles.update(op_0=0)),
        (
            "binding_consistency",
            lambda r: setattr(
                r, "resource_binding", {v: Binding("port") for v in ("op_1", "op_2")}
            ),
        ),
        (
            "binding_consistency",
            lambda r: setattr(
                r, "resource_binding", {v: Binding("unit") for v in ("op_0", "op_3")}
            ),
        ),
        ("binding_consistency", lambda r: setattr(r, "resource_binding", {"op_99": Binding("x")})),
        (
            "formulation_soundness",
            lambda r: r.sdc_constraints.append(SDCConstraint("lie", "__L__", "__zero__", 0, "aux")),
        ),
        (
            "formulation_soundness",
            lambda r: r.sat_clauses.append(SATClause("lie", "aux", [DiffAtom("op_0", "op_1", -1)])),
        ),
    ],
)
def test_independent_checks(fig2, check, corrupt):
    g, h, d, s = fig2
    corrupt(s.hb_schedules[0])
    report = verify(g, h, d, s)
    assert s.gate2_report.passed and not report.passed and not getattr(report.checks, check)


def test_auxiliary_variables_share_a_witness(fig2):
    g, h, d, s = fig2
    row = s.hb_schedules[0]
    row.sdc_constraints.append(SDCConstraint("after", "__L__", "aux", 0, "aux"))
    assert verify(g, h, d, s).passed
    row.sat_clauses.append(SATClause("before", "aux", [DiffAtom("aux", "__zero__", 1)]))
    assert not verify(g, h, d, s).checks.formulation_soundness


def test_dynamic_banks_and_limits(fig2):
    g, _, d, _ = fig2
    g.memories[0].partition = Partition("cyclic", 1, 2, 2)
    g.memories[0].read_ports = 0
    d.default_ports.read_ports = 1
    for op, bank in zip(g.ops, [None, 0, 1]):
        op.bank_id = bank
    g.pragmas.constraints = [Limit("resource_limit", {"core": "add", "limit": "1"})]
    h = hyperblock(g)
    s = build(g, h, d)
    row = s.hb_schedules[0]
    assert s.gate2_report.passed and row.latency_cycles == 2
    assert row.op_cycles["op_3"] != row.op_cycles["op_4"]
    row.op_cycles["op_0"] = 0
    assert not verify(g, h, d, s).checks.resource_and_port_capacity
    op = h.hyperblocks[0].operations[0]
    d.operators["load:0"].latency_cycles = 3
    assert [
        dep_lat(op, k, d) for k in ("SSA_RAW", "CTRL", "MEM_RAW", "MEM_WAR", "MEM_WAW", "REG_WAW")
    ] == [3, 3, 3, 0, 1, 0]


@pytest.mark.parametrize("case", ["dynamic", "partition", "unroll"])
def test_phase1_to_gate2(case, request, tmp_path):
    if case == "unroll":
        g, d = frontend(Path(__file__).parent / "fixtures/unroll.cpp", "kernel", tmp_path)
    else:
        g, d, _ = request.getfixturevalue(case)
    files = [tmp_path / f"{k}.json" for k in ("cdfg", "hyperblock", "device")]
    for path, data in zip(files, [g, hyperblock(g), d]):
        path.write_bytes(serialize(data))
    files[1].write_bytes(files[1].read_bytes() + b"\n")
    target = tmp_path / "results/schedule.json"
    cmd = [sys.executable, "-m", "cli"]
    for args in (
        ["schedule", *files, "--output", target, "--timeout", "10"],
        ["verify-schedule", *files, target],
    ):
        result = subprocess.run([*cmd, *args], text=True, capture_output=True)
        assert result.returncode == 0, result.stderr + result.stdout
        assert json.loads(result.stdout)["passed"]
    data = json.loads(target.read_text())
    assert data["hyperblock_sha256"] == digest(files[1].read_bytes())
    assert data["summary_metrics"]["expected_total_cycles"] > 0
    data["hb_schedules"].pop()
    target.write_text(json.dumps(data))
    failed = subprocess.run(
        [*cmd, "verify-schedule", *files, target], text=True, capture_output=True
    )
    assert (
        failed.returncode == 1 and not json.loads(failed.stdout)["checks"]["identity_and_coverage"]
    )


def test_bitwidth_mux_cost_and_legup_wbm_binding(parse_graph, device):
    from sdc_sched.binding import bind_hb
    from sdc_sched.metrics import mux_lut_cost

    # Same fu_type with mismatched bitwidth must fail Gate II binding_consistency.
    g_mix = parse_graph("""
define i32 @kernel(i32 %a, i16 %b) {
entry:
  %x = add i32 %a, 1
  %y = add i16 %b, 1
  %ye = zext i16 %y to i32
  %z = add i32 %x, %ye
  ret i32 %z
}
""")
    h_mix = hyperblock(g_mix)
    s_mix = build(g_mix, h_mix, device)
    assert s_mix.gate2_report.passed
    row = s_mix.hb_schedules[0]
    add32 = next(o.id for o in h_mix.hyperblocks[0].operations if o.opcode == "add" and o.bitwidth == 32)
    add16 = next(o.id for o in h_mix.hyperblocks[0].operations if o.opcode == "add" and o.bitwidth == 16)
    row.resource_binding = {add32: Binding("bad_mix"), add16: Binding("bad_mix")}
    assert not verify(g_mix, h_mix, device, s_mix).checks.binding_consistency

    # LegUp WBM binding prefers sharing ops with a common operand (lower MUX LUT) and shares DSP muls.
    g_share = parse_graph("""
define i32 @kernel(i32 %a, i32 %b, i32 %c) {
entry:
  %m0 = mul i32 %a, %b
  %m1 = mul i32 %m0, %c
  %s0 = add i32 %a, %m0
  %s1 = add i32 %a, %m1
  %out = add i32 %s0, %s1
  ret i32 %out
}
""")
    d_tight = Device(
        "1.0",
        "test",
        "part",
        5.0,
        200.0,
        {
            "mul:32": Cost(4.0, 1, 20, 0, 3),
            "add:32": Cost(1.0, 0, 32, 0, 0),
        },
        MuxModel(0.2),
        Ports(1, 1),
    )
    h_share = hyperblock(g_share)
    s_share = build(g_share, h_share, d_tight)
    assert s_share.gate2_report.passed
    hb0 = h_share.hyperblocks[0]
    rb = s_share.hb_schedules[0].resource_binding
    assert rb is not None
    muls = [o for o in hb0.operations if o.opcode == "mul"]
    assert len(muls) == 2 and rb[muls[0].id].fu_id == rb[muls[1].id].fu_id
    # Shared mul saves 3 DSP while paying 32 LUT MUX (2 ports x 16 LUT); verify exact mux_lut_cost.
    assert mux_lut_cost(muls) == 32
    assert s_share.summary_metrics.estimated_dsp == 3
    # Two adds sharing %a on port 0 pay only 16 LUT MUX (not 32), so net LUT saved is 16 > 0!
    adds_with_a = [o for o in hb0.operations if o.opcode == "add" and "arg_0" in o.inputs]
    assert len(adds_with_a) == 2 and mux_lut_cost(adds_with_a) == 16
    assert bind_hb(g_share, hb0, d_tight, {o.id: i for i, o in enumerate(hb0.operations)}, None) is not None

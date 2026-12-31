"""Conformance to ymherklotz/vericert 8df09a18 and the documented CDFG adaptations."""

from dataclasses import replace

import pytest

from hyperblock_opt.gate1 import verify
from hyperblock_opt.pipeline import build
from hyperblock_opt.vericert import (
    Block,
    cond_elim,
    dead_blocks,
    decide_if_convert,
    if_conversion,
    if_convert_block,
    ifconv_list,
)
from ir.hyperblock import Optimizations
from ir.validation import serialize
from stage1_eval.scoring import Kernel, structural_metrics


def regions(g, **opts):
    result = build(g, **opts)
    assert result.gate1_report.passed, result.gate1_report.errors
    assert all(
        h.optimizations == Optimizations()
        and not h.legalization.loop_peelings
        and not h.legalization.peeled_clones
        for h in result.hyperblocks
    )
    return {h.entry_bb: h for h in result.hyperblocks}


@pytest.mark.parametrize("length", [50, 51])
def test_lowered_successor_cap(parse_graph, length):
    # A conditional terminator contributes one setpred and two gotos.
    adds = "\n".join(f"%a{i} = add i32 %x, 1" for i in range(length - 3))
    g = parse_graph(f"""
define void @kernel(i1 %p, i32 %x) {{
entry: br label %body
body:
  {adds}
  br i1 %p, label %a, label %b
a: ret void
b: ret void
}}
""")
    code = cond_elim(g)
    assert code["bb_1"].length == length
    assert ("bb_1" in regions(g, rounds=1)["bb_0"].selected_bbs) == (length <= 50)
    assert "bb_1" in regions(g, rounds=1, max_inline_ops=length)["bb_0"].selected_bbs
    assert "bb_1" in regions(g, rounds=1, max_inline_ops=length - 1)


def test_three_snapshot_rounds_and_dead_blocks(parse_graph):
    chain = "\n".join(f"b{i}: br label %b{i + 1}" for i in range(8))
    g = parse_graph("define void @kernel() {\n" + chain + "\nb8: ret void\ndead: ret void\n}")
    for rounds, width in enumerate((1, 2, 4, 8)):
        live = regions(g, rounds=rounds)
        assert live["bb_0"].selected_bbs == [f"bb_{i}" for i in range(width)]
        assert set(live) == {f"bb_{i}" for i in range(0, 9, width)}
    assert regions(g) == regions(g, rounds=3)
    assert list(regions(g, rounds=4)) == ["bb_0"]


def test_diamond_snapshot_gotos_and_shared_join(diamond):
    orig = cond_elim(diamond)
    a, b, c, d = orig.values()
    assert a.length == 3 and a.predicates == {"op_0"}
    assert [(e.sense, e.dst) for e in a.sections[0].exits] == [(True, "bb_1"), (False, "bb_2")]
    assert decide_if_convert(a, b, 50) and decide_if_convert(a, c, 50)
    assert not decide_if_convert(if_convert_block(a, b), c, 50)  # shared target D
    first = if_conversion(orig, set(), set(), 50, 2)
    assert orig["bb_0"] == a and a.targets == ("bb_1", "bb_2")
    assert first["bb_0"].targets == ("bb_3",)
    assert [s.bb for s in first["bb_0"].sections] == ["bb_0", "bb_1", "bb_2"]
    assert all(first[k].sections[-1] == d.sections[0] for k in ("bb_1", "bb_2"))
    assert set(dead_blocks(first, "bb_0")) == {"bb_0", "bb_3"}
    assert list(regions(diamond, max_succs=1)) == ["bb_0", "bb_1", "bb_2"]
    assert list(regions(diamond, rounds=2)) == ["bb_0"]
    (h,) = regions(diamond).values()
    assert h.selected_bbs == list(diamond.blocks)
    assert not h.scores and not h.excluded_bbs and not h.legalization.tail_duplications
    assert all(op.opcode != "br" for op in h.operations)
    assert len([o for o in h.operations if o.opcode == "add"]) == 2
    phi = next(o for o in h.operations if o.opcode == "phi")
    assert phi.predicate == "p_0" and {p.bb for p in phi.phi_incoming} == {"bb_1", "bb_2"}
    assert {proof.edge.kind for proof in h.pruned_dag.pruned_waw_edges} == {"REG_WAW", "MEM_WAW"}
    for proof in h.pruned_dag.pruned_waw_edges:
        assert proof.proof_pair == ("p_1_T", "p_1_F")
        assert proof.proof_pair in h.phg.disjoint_pairs and proof.edge not in h.pruned_dag.edges


def test_predicate_ssa_and_transition(diamond):
    a, b, _, _ = cond_elim(diamond).values()
    # Synthetic conflicting setpred in an otherwise eligible tail.
    clash = Block((replace(b.sections[0], predicate_def=a.sections[0].predicate_def),))
    assert not decide_if_convert(a, clash, 50)
    assert if_convert_block(a, clash) == a


def test_inner_loop_barrier_and_reentry(dynamic):
    g, _, _ = dynamic
    headers = {loop.header_bb for loop in g.loops}
    edges = ifconv_list(cond_elim(g), headers, set(), 2)
    assert not any(dst in headers for _, dst in edges)
    live = regions(g)
    assert headers <= live.keys()
    h = live["bb_4"]
    assert {"bb_5", "bb_6", "bb_7"} <= set(h.selected_bbs)
    assert any(r.src == "bb_7" and r.external and r.dst == h.entry_bb for r in h.routes)
    assert all(op.bb_origin not in headers - {h.entry_bb} for op in h.operations)
    (proof,) = h.pruned_dag.pruned_waw_edges
    assert proof.edge.kind == "REG_WAW" and proof.proof_pair in h.phg.disjoint_pairs
    assert {g.by_id[k].bb for k in (proof.edge.src, proof.edge.dst)} == {"bb_5", "bb_6"}


def test_self_loop_phi_is_live_in(parse_graph):
    g = parse_graph("""
define i32 @kernel(i32 %x) {
entry: br label %loop
loop:
  %i = phi i32 [ %x, %entry ], [ %j, %loop ]
  %j = add i32 %i, 1
  %p = icmp slt i32 %j, 10
  br i1 %p, label %loop, label %end
end: ret i32 %j
}
""")
    h = regions(g)["bb_1"]
    phi, update = h.operations[:2]
    assert update.id in phi.inputs and phi.id in update.inputs
    assert any(e.src == phi.id and e.dst == update.id for e in h.pruned_dag.edges)
    assert not any(e.dst == phi.id for e in h.pruned_dag.edges)
    assert any(r.external and r.dst == r.src == h.entry_bb for r in h.routes)
    artifact = build(g)
    back = next(r for r in artifact.hyperblocks[1].routes if r.external)
    back.external = False
    checks = verify(g, artifact).checks
    assert not checks.single_entry and not checks.acyclic_body


def test_reference_uses_default_and_raw_digest(diamond, tmp_path):
    path = tmp_path / "cdfg.json"
    path.write_bytes(serialize(diamond) + b"  \n")
    kernel = Kernel.load(path)
    assert kernel.reference == structural_metrics(diamond, build(diamond))
    assert kernel.reference["pruned_waw_count"] == 2
    assert kernel.reference["opt_count"] == 0 and not kernel.reference_errors


def test_distinct_predicates_for_reused_condition(parse_graph):
    g = parse_graph("""
define i32 @kernel(i1 %p) {
entry: br i1 %p, label %inner, label %a
inner: br i1 %p, label %b, label %c
a: ret i32 0
b: ret i32 1
c: ret i32 2
}
""")
    a, b, *_ = cond_elim(g).values()
    assert a.predicates.isdisjoint(b.predicates)
    assert decide_if_convert(a, b, 50)
    (h,) = regions(g).values()
    assert [n.defining_op for n in h.phg.nodes[1:]] == ["arg_0"] * 4
    assert h.phg.nodes[3].parent == "p_1_T"


def test_real_call_is_never_inlined(parse_graph):
    g = parse_graph("""
declare void @side_effect()
define void @kernel(i1 %p) {
entry: br i1 %p, label %unsafe, label %end
unsafe:
  call void @side_effect()
  br label %end
end: ret void
}
""")
    live = regions(g)
    assert live["bb_1"].selected_bbs == ["bb_1"]
    calls = [op for h in live.values() for op in h.operations if op.opcode == "call"]
    assert [(op.bb, op.predicate, op.clone_of) for op in calls] == [("bb_1", "p_0", None)]

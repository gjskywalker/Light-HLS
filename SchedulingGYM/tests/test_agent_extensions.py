"""General Gate I accepts logged Stage I extensions beyond the reference policy."""

from agent_examples import candidate, layout, peeled_nested, promote, rewrite_uses

from hyperblock_opt.gate1 import verify
from hyperblock_opt.pipeline import build
from ir.hyperblock import Merge, Split
from stage1_eval.scoring import structural_metrics


def test_merge_promotion_and_disjoint_writes(diamond):
    h = build(diamond).hyperblocks[0]
    a, b = [o for o in h.operations if o.opcode == "add"]
    h.optimizations.mergings.append(Merge(a.id, b.id, (a.predicate, b.predicate), "p_0"))
    a.predicate = "p_0"
    h.operations.remove(b)
    rewrite_uses(h, b.id, a.id)
    for op in h.operations:
        if op.opcode in {"mul", "xor"}:
            promote(h, op, "Type 1")
    artifact = candidate(diamond, h)
    assert structural_metrics(diamond, artifact)["opt_count"] == 3
    assert len(h.optimizations.mergings) == 1
    assert {p.kind for p in h.optimizations.promotions} == {"Type 1"}
    assert sum(o.opcode == "add" for o in h.operations) == 1
    assert not any(o.opcode == "br" for o in h.operations)
    (proof,) = h.pruned_dag.pruned_waw_edges
    assert proof.edge.kind == "MEM_WAW"
    assert set(proof.proof_pair) == set(h.phg.disjoint_pairs[0])
    assert proof.edge not in h.pruned_dag.edges


def test_split_and_rename(parse_graph):
    g = parse_graph("""
define i32 @kernel(i1 %p, i32 %x) {
entry:
  br i1 %p, label %a, label %b
a:
  %fast = add i32 %x, 1
  br label %join
b:
  %m = mul i32 %x, 2
  %n = mul i32 %m, 2
  %slow = add i32 %n, 3
  br label %join
join:
  %v = phi i32 [ %fast, %a ], [ %slow, %b ]
  ret i32 %v
}
""")
    h = layout(g, [(0, 1, 2), (1, 3), (2, 4), (3,), (3,)])
    fast = h.legalization.tail_duplications.pop(0)
    h.optimizations.node_splits.append(Split(h.selected_bbs[4], "bb_1", fast, 1.0))
    promote(h, next(o for o in h.operations if o.bb == "bb_1"), "Rename", "op_999")
    artifact = candidate(g, h)
    (split,) = h.optimizations.node_splits
    assert split.fsv_delta == 1 and split.fast_pred == "bb_1"
    assert len([o for o in h.operations if o.opcode == "ret"]) == 2
    rename = next(p for p in h.optimizations.promotions if p.kind == "Rename")
    assert rename.renamed_to in [i for o in h.operations for i in o.inputs]
    rename.renamed_to = "op_0"
    assert not verify(g, artifact).checks.promotion_safety


def test_multiple_definition_guard_and_faults(parse_graph):
    g = parse_graph("""
define i32 @kernel(i1 %p, i1 %q, i32 %x) {
entry:
  br i1 %p, label %join, label %cond
cond:
  br i1 %q, label %join, label %other
join:
  %a = add i32 %x, 1
  %b = sdiv i32 5, %a
  ret i32 %b
other:
  ret i32 0
}
""")
    h = layout(g, [(0, 2, 1), (1, 2, 3), (2,), (3,)])
    promote(h, next(o for o in h.operations if o.opcode == "add"), "Type 2")
    candidate(g, h)
    assert [p.kind for p in h.optimizations.promotions] == ["Type 2"]
    assert next(o for o in h.operations if o.opcode == "sdiv").predicate != "p_0"


def test_peeling_and_cross_iteration_phi(dynamic):
    g, _, _ = dynamic
    artifact = peeled_nested(g, 2)
    (h,) = artifact.hyperblocks
    assert [x.peel_count for x in h.legalization.loop_peelings] == [2, 2]
    assert {r.dst for r in h.routes if r.external} == {loop.header_bb for loop in g.loops}
    assert any(
        o.opcode == "phi"
        and any(x.bb in h.selected_bbs and int(x.bb[3:]) >= len(g.blocks) for x in o.phi_incoming)
        for o in h.operations
    )
    h.legalization.loop_peelings[0].peel_count = 1
    assert not verify(g, artifact).checks.semantic_equivalence
    h.legalization.loop_peelings[0].peel_count = 2
    h.legalization.loop_peelings.pop()
    assert not verify(g, artifact).checks.semantic_equivalence

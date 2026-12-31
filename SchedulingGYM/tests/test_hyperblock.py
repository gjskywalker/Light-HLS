import pytest

from hyperblock_opt.gate1 import verify
from hyperblock_opt.pipeline import build
from ir.cdfg import Edge
from ir.hyperblock import Promotion, Pruned, Route


def checked(g, **options):
    artifact = build(g, **options)
    assert artifact.gate1_report.passed, artifact.gate1_report.errors
    return artifact, artifact.hyperblocks[0]


def rejected(g, artifact, check):
    assert artifact.gate1_report.passed  # stale success is deliberately left in place
    report = verify(g, artifact)
    assert not report.passed and not getattr(report.checks, check), report
    assert report.errors


def test_tail_duplication(diamond):
    diamond.blocks["bb_2"].hazards.has_unresolved_mem = True
    artifact, h = checked(diamond)
    (clone,) = h.legalization.tail_duplications
    assert clone.clone_of == "bb_3" and clone.bb in h.selected_bbs
    assert set(clone.op_map.values()) == set(diamond.blocks["bb_3"].op_ids)
    assert "bb_3" in {hb.entry_bb for hb in artifact.hyperblocks}
    clone.op_map[next(iter(clone.op_map))] = "op_991"
    rejected(diamond, artifact, "clone_provenance")


@pytest.mark.parametrize("hazard", ["has_call", "has_unresolved_mem"])
def test_hazard_gating(diamond, hazard):
    setattr(diamond.blocks["bb_2"].hazards, hazard, True)
    artifact, h = checked(diamond)
    hazard_hb = next(hb for hb in artifact.hyperblocks if hb.entry_bb == "bb_2")
    assert hazard_hb.selected_bbs == ["bb_2"]
    assert all(op.predicate == "p_0" for op in hazard_hb.operations)
    assert h.excluded_bbs[0].reason == "hazard"
    assert "bb_2" not in h.selected_bbs


def test_gate_side_entry(diamond):
    artifact, h = checked(diamond)
    h.routes.append(Route("bb_99", "bb_1", None, False, "p_0"))
    rejected(diamond, artifact, "single_entry")


def test_gate_inner_cycle(diamond):
    artifact, h = checked(diamond)
    h.routes.append(Route("bb_3", "bb_1", None, False, "p_0"))
    rejected(diamond, artifact, "acyclic_body")


def test_gate_illegal_store_promotion(diamond):
    artifact, h = checked(diamond)
    store = next(o for o in h.operations if o.opcode == "store")
    h.optimizations.promotions.append(
        Promotion(store.id, "Type 1", store.predicate, "p_0", True, None)
    )
    store.predicate = "p_0"
    rejected(diamond, artifact, "promotion_safety")


def test_gate_fabricated_waw(diamond):
    artifact, h = checked(diamond)
    h.pruned_dag.pruned_waw_edges.append(
        Pruned(Edge("op_1", "op_2", "MEM_WAW", 0, True), h.phg.disjoint_pairs[0])
    )
    rejected(diamond, artifact, "waw_pruning_soundness")


def test_gate_wrong_waw_proof(diamond):
    artifact, h = checked(diamond)
    h.pruned_dag.pruned_waw_edges[0].proof_pair = ("p_0", "p_0")
    rejected(diamond, artifact, "waw_pruning_soundness")


def test_gate_false_predicate_pair(diamond):
    artifact, h = checked(diamond)
    h.phg.disjoint_pairs.append(("p_0", "p_1_T"))
    rejected(diamond, artifact, "phg_soundness")


def test_gate_wrong_phi(diamond):
    artifact, h = checked(diamond)
    phi = next(o for o in h.operations if o.opcode == "phi")
    phi.phi_incoming[0].value = phi.inputs[0] = "const:i32 123"
    rejected(diamond, artifact, "semantic_equivalence")


def test_gate_wrong_reaching_value(diamond):
    artifact, h = checked(diamond)
    next(o for o in h.operations if o.opcode == "store").inputs[0] = "arg_1"
    rejected(diamond, artifact, "semantic_equivalence")


def test_phi_register_waw(parse_graph):
    graph = parse_graph("""
define i32 @kernel(i1 %p, i32 %x) {
entry:
  br i1 %p, label %a, label %b
a:
  %a1 = sdiv i32 40, %x
  br label %end
b:
  %b1 = srem i32 11, %x
  br label %end
end:
  %out = phi i32 [ %a1, %a ], [ %b1, %b ]
  ret i32 %out
}
""")
    _, h = checked(graph)
    (proof,) = h.pruned_dag.pruned_waw_edges
    assert proof.edge.kind == "REG_WAW"
    assert set(proof.proof_pair) == {"p_1_T", "p_1_F"}


def test_gate_reversed_cross_block_stores(parse_graph):
    g = parse_graph("""
define void @kernel(ptr %out) {
entry:
  store i32 1, ptr %out
  br label %next
next:
  store i32 2, ptr %out
  ret void
}
""")
    artifact, h = checked(g)
    h.operations[0], h.operations[1] = h.operations[1], h.operations[0]
    rejected(g, artifact, "semantic_equivalence")


def test_gate_rejects_malformed_file(dynamic, tmp_path):
    from hyperblock_opt.gate1 import verify_files

    _, _, path = dynamic
    invalid = tmp_path / "hyperblock.json"
    invalid.write_text('{"hyperblocks":[]}')
    verdict = verify_files(path / "cdfg.json", invalid)
    assert not verdict.passed and verdict.errors


def test_gate_ignores_claimed_success_on_changed_input(diamond):
    artifact, _ = checked(diamond)
    artifact.cdfg_sha256 = "0" * 64
    rejected(diamond, artifact, "semantic_equivalence")


def test_gate_external_cannot_target_nonentry(diamond):
    artifact, h = checked(diamond)
    h.routes[0].external = True
    rejected(diamond, artifact, "single_entry")


def test_gate_no_synthetic_loop_exit(diamond):
    artifact, h = checked(diamond)
    h.routes[0].dst = h.entry_bb
    h.routes[0].external = True
    rejected(diamond, artifact, "semantic_equivalence")


def test_gate_no_unlogged_header_via_internal_route(dynamic):
    from agent_examples import layout

    g, _, _ = dynamic
    artifact, _ = checked(g)
    # A correctly mapped private copy of a loop header cannot masquerade as a tail.
    h = layout(g, [(0, 1), (1, None)], residual=True)
    artifact.hyperblocks = [h]
    assert verify(g, artifact).checks.clone_provenance
    rejected(g, artifact, "semantic_equivalence")


def test_gate_source_cycle_even_if_routes_acyclic(diamond):
    from ir.validation import digest, serialize

    artifact, _ = checked(diamond)
    diamond.blocks["bb_3"].succs = ["bb_1"]
    artifact.cdfg_sha256 = digest(serialize(diamond))
    rejected(diamond, artifact, "acyclic_body")


def test_gate_no_undeclared_header_backedge(parse_graph):
    graph = parse_graph("""
define void @kernel(i1 %p) {
entry: br label %head
head: br i1 %p, label %head, label %exit
exit: ret void
}
""")
    graph.loops.clear()
    report = build(graph, rounds=0).gate1_report
    assert not report.passed and not report.checks.semantic_equivalence
    assert not report.checks.acyclic_body
    assert any("invalid loop exit" in e for e in report.errors)


@pytest.mark.parametrize("hazard", ["has_call", "has_unresolved_mem"])
def test_gate_no_guarded_hazard(diamond, hazard):
    from ir.validation import digest, serialize

    artifact, _ = checked(diamond)
    setattr(diamond.blocks["bb_1"].hazards, hazard, True)
    artifact.cdfg_sha256 = digest(serialize(diamond))
    rejected(diamond, artifact, "semantic_equivalence")

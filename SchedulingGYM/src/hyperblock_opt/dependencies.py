"""Lift CDFG dependences to instances and prune proven WAW conflicts.

ymherklotz/vericert @ 8df09a18, Schedule.ml:481-488,560-577,654-681,710-735.
Its predicate filter can remove other edges too. Gate I retains every non-WAW.
"""

from itertools import combinations

from ir.cdfg import CDFG
from ir.hyperblock import DAG, DAGEdge, Hyperblock, Pruned


def required_edges(g: CDFG, hb: Hyperblock) -> set[DAGEdge]:
    producers = {op.output: op.id for op in hb.operations if op.output}
    conditions: dict[str, set[str]] = {}
    for node in hb.phg.nodes:
        deps = set()
        if node.defining_op:
            deps.update(conditions[node.parent])
            if node.defining_op in producers:
                deps.add(producers[node.defining_op])
        elif node.parent:
            for name in node.expr.split(" | "):
                deps.update(conditions[name])
        conditions[node.id] = deps
    edges = set()
    for op in hb.operations:
        # A latch value read by an entry PHI came from the previous invocation.
        # Its current producer feeds the next iteration, outside this DAG.
        local_inputs = () if op.bb == hb.entry_bb and op.phi_incoming else op.inputs
        for x in local_inputs:
            if x in producers and producers[x] != op.id:
                edges.add(DAGEdge(producers[x], op.id, "SSA_RAW", 0, False))
        guards = [op.predicate]
        if op.phi_incoming:
            guards.extend(r.predicate for r in hb.routes if not r.external and r.dst == op.bb)
        for guard in guards:
            for src in conditions[guard]:
                edges.add(DAGEdge(src, op.id, "CTRL", 0, False))
    # Conflicting accesses can change order when a loop is peeled. Preserve
    # the original alias relation and orient conflicts in instance order.
    conflicts = {
        frozenset((e.src, e.dst)): e.may_alias for e in g.dep_edges if e.kind.startswith("MEM_")
    }
    memory = [op for op in hb.operations if op.side_effect in {"load", "store"}]
    for a, b in combinations(memory, 2):
        key = frozenset((a.orig_op_id, b.orig_op_id))
        if key not in conflicts:
            continue
        kind = {
            ("store", "load"): "MEM_RAW",
            ("load", "store"): "MEM_WAR",
            ("store", "store"): "MEM_WAW",
        }[a.side_effect, b.side_effect]
        edges.add(DAGEdge(a.id, b.id, kind, 0, conflicts[key]))
    # Distinct predicated definitions feeding the same PHI are logical
    # writers of its destination. Keep SSA names separate from this hazard.
    rank = {op.id: i for i, op in enumerate(hb.operations)}
    by_id = {op.id: op for op in hb.operations}
    for phi in hb.operations:
        writers = {
            producers[p.value]
            for p in phi.phi_incoming
            if p.value in producers and by_id[producers[p.value]].bb == p.bb
        }
        for a, b in combinations(sorted(writers, key=rank.get), 2):
            edges.add(DAGEdge(a, b, "REG_WAW", 0, False))
    return edges


def prune(g: CDFG, hb: Hyperblock) -> DAG:
    guard = {o.id: o.predicate for o in hb.operations}
    disjoint = {frozenset(p) for p in hb.phg.disjoint_pairs}
    dag = DAG([], [])
    for e in sorted(required_edges(g, hb), key=lambda e: (e.src, e.dst, e.kind)):
        pair = guard[e.src], guard[e.dst]
        if e.kind.endswith("_WAW") and frozenset(pair) in disjoint:
            dag.pruned_waw_edges.append(Pruned(e, pair))
        else:
            dag.edges.append(e)
    return dag

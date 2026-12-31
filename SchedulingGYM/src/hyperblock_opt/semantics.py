"""Path-condition and reaching-definition validation over the submitted region."""

from collections import Counter

from .evidence import View, require
from .rewrite_checks import check_merges


def check_routes(
    v: View, b: str, env: dict[str, str], visits: dict[str, set[int]], limits: dict[str, int]
) -> None:
    block = v.blocks[v.origin[b]]
    term = v.src[block.op_ids[-1]]
    selected = set(v.origin.values())
    headers = {loop.header_bb: loop for loop in v.g.loops}
    require(len(v.outgoing[b]) == len(block.succs), "lost or added exit")
    for i, dst in enumerate(block.succs):
        sense = i == 0 if len(block.succs) == 2 else None
        routes = [r for r in v.outgoing[b] if r.sense == sense]
        require(len(routes) == 1, "wrong branch senses")
        route = routes[0]
        target = route.dst if route.external else v.origin[route.dst]
        require(target == dst, "wrong branch target")
        if route.external and dst == v.hb.entry_bb:
            require(dst in headers and block.id in headers[dst].latch_bbs, "invalid loop exit")
        if route.external and dst in selected and dst in headers:
            loop = headers[dst]
            if dst != v.hb.entry_bb or loop.id in limits:
                require(
                    loop.id in limits and visits[loop.id] == {limits[loop.id]},
                    "early residual exit",
                )
        guard = v.guards[b]
        if sense is not None:
            cond = term.inputs[0]
            test = v.logic.literal(env.get(cond, cond), sense)
            guard = v.logic.both(guard, test)
        require(v.masks[route.predicate] == guard, "incorrect branch path condition")


def semantics(v: View) -> None:
    h = v.hb
    merged = check_merges(v)
    # Compare reaching values on each guarded incoming edge, before updating PHIs.
    outputs: dict[str, dict[str, str]] = {}
    # Reconstruct order from source paths even if both the submitted operation
    # order and the proposed dependence orientation were tampered with.
    memory_before: dict[str, set[str]] = {}
    conflicts = {frozenset((e.src, e.dst)) for e in v.g.dep_edges if e.kind.startswith("MEM_")}
    indices = {o.id: i for i, o in enumerate(h.operations)}
    limits = {x.loop_id: x.peel_count for x in h.legalization.loop_peelings}
    counts: dict[str, dict[str, set[int]]] = {}
    headers = {loop.header_bb: loop for loop in v.g.loops}
    for b in v.order:
        origin = v.origin[b]
        block = v.blocks[origin]
        if block.hazards.has_call or block.hazards.has_unresolved_mem:
            require(
                h.selected_bbs == [origin]
                and b == h.entry_bb
                and not h.optimizations.promotions
                and not h.optimizations.mergings
                and all(o.predicate == h.phg.root_pred for o in h.operations),
                "hazard must remain an unmodified standalone block",
            )
        paths = v.incoming[b]
        memory_before[b] = set().union(*(memory_before[r.src] for r in paths))
        envs = [outputs[r.src] for r in paths] or [{}]
        env = {k: value for table in envs for k, value in table.items()}
        # Preserve all visit counts at joins so a later path cannot hide an
        # early residual exit on a shorter path.
        visits = {
            key: set().union(*(counts[r.src][key] for r in paths)) if paths else {0}
            for key in limits
        }
        if origin in headers:
            loop = headers[origin]
            if loop.id not in limits:
                require(b == origin == h.entry_bb and not paths, "unlogged loop header")
            else:
                visits[loop.id] = {n + 1 for n in visits[loop.id]}
                require(max(visits[loop.id]) <= limits[loop.id], "peel limit exceeded")
            for child in v.g.loops:
                if child.parent_loop == loop.id and child.id in limits:
                    visits[child.id] = {0}
        counts[b] = visits
        previous = -1
        for oid in block.op_ids:
            original = v.src[oid]
            if original.opcode == "br":
                continue
            key = v.versions[b][oid]
            op = v.ops[merged[key].kept if key in merged else key]
            require(
                (original.opcode, original.bitwidth, original.fu_type, original.side_effect)
                == (op.opcode, op.bitwidth, op.fu_type, op.side_effect),
                "changed operation",
            )
            if key not in merged:
                require(indices[key] > previous, "reordered source operations")
                previous = indices[key]
            if original.is_phi:
                raw = {pair.bb: pair.value for pair in original.phi_incoming}
                expected = []
                for r in paths:
                    token = raw[v.origin[r.src]]
                    expected.append((r.src, outputs[r.src].get(token, token)))
                if not paths:
                    expected = [(p.bb, p.value) for p in original.phi_incoming]
                require(
                    Counter(expected) == Counter((p.bb, p.value) for p in op.phi_incoming)
                    and op.inputs == [p.value for p in op.phi_incoming],
                    "wrong PHI reaching value",
                )
            else:
                require(
                    not op.phi_incoming and op.inputs == [env.get(t, t) for t in original.inputs],
                    f"wrong reaching definition at {op.id}",
                )
                for token in original.inputs:
                    if token in v.src and v.src[token].bb != origin:
                        require(
                            all(table.get(token, token) == env.get(token, token) for table in envs),
                            "ambiguous live-in",
                        )
            if original.side_effect in ("load", "store"):
                for prev in memory_before[b]:
                    if frozenset((v.ops[prev].orig_op_id, oid)) in conflicts:
                        require(indices[prev] < indices[key], "reversed memory conflict")
                memory_before[b].add(key)
            if original.output:
                env[oid] = op.output
        outputs[b] = env
        check_routes(v, b, env, visits, limits)
    for key, limit in limits.items():
        require(max(max(row[key]) for row in counts.values()) == limit, "missing peeled iteration")

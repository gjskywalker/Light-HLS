"""Independent Gate I checks for optional policy promotions and merges."""

from ir.hyperblock import Merge

from .evidence import View, require


def promotions(v: View) -> None:
    h = v.hb
    changes = {x.op_id: x for x in h.optimizations.promotions}
    require(
        len(changes) == len(h.optimizations.promotions) and changes.keys() <= v.ops.keys(),
        "unknown or repeated promotion",
    )
    outputs = {o.output: o for o in h.operations if o.output}
    require(len(outputs) == sum(o.output is not None for o in h.operations), "clobbered definition")
    occupied = set(v.src).union(*(c.op_map.keys() for c in v.clones))
    for o in h.operations:
        original = v.src[o.orig_op_id]
        if o.id not in changes:
            require(o.output == (o.id if original.output else None), "unlogged rename")
            if not any(m.kept == o.id for m in h.optimizations.mergings):
                require(v.masks[o.predicate] == v.guards[o.bb], "unlogged promotion")
            continue
        x = changes[o.id]
        guard = v.nodes[x.from_pred]
        require(
            original.plain
            and original.side_effect == "none"
            and original.opcode in {"add", "sub", "mul", "and", "or", "xor"},
            "unsafe speculation",
        )
        require(
            x.safety_passed
            and x.to_pred == o.predicate == guard.parent
            and v.masks[x.from_pred] == v.guards[o.bb],
            "invalid promotion guard",
        )
        for token in o.inputs:
            if token in outputs:
                require(
                    v.logic.implies(v.masks[o.predicate], v.masks[outputs[token].predicate]),
                    "promoted input unavailable",
                )
        if x.kind == "Rename":
            require(
                o.output and o.output == x.renamed_to and o.output not in occupied,
                "non-fresh rename",
            )
        else:
            require(
                o.output == o.id
                and x.renamed_to is None
                and (x.kind == "Type 1") == bool(guard.defining_op),
                "invalid promotion type",
            )
            require(
                not any(op.bb != original.bb and original.id in op.inputs for op in v.g.ops),
                "live-out must be renamed",
            )


def check_merges(v: View) -> dict[str, Merge]:
    h = v.hb
    require(set(v.order) == v.body and v.order, "incomplete traversal")
    versions = {
        i: (b, o) for b in v.body for o, i in v.versions[b].items() if v.src[o].opcode != "br"
    }
    merged = {m.removed: m for m in h.optimizations.mergings}
    require(
        len(merged) == len(h.optimizations.mergings)
        and set(merged).isdisjoint(v.ops)
        and set(versions) == set(v.ops) | set(merged),
        "missing or extra operation",
    )
    for m in merged.values():
        a = v.ops[m.kept]
        b, original = versions[m.removed]
        left, r = (v.nodes[p] for p in m.predicates)
        require(
            left.defining_op
            and left.defining_op == r.defining_op
            and left.sense != r.sense
            and left.parent == r.parent == m.to_pred == a.predicate
            and v.masks[left.id] == v.guards[a.bb]
            and v.masks[r.id] == v.guards[b],
            "not complementary",
        )
        require(
            a.opcode in {"add", "sub", "mul", "and", "or", "xor"}
            and v.src[original].plain
            and v.src[a.orig_op_id].plain,
            "unsafe merge",
        )
    return merged

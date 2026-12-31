"""Read submitted evidence without invoking a selection or transformation pass."""

from collections import Counter
from dataclasses import dataclass
from graphlib import TopologicalSorter

from ir.cdfg import CDFG
from ir.hyperblock import Hyperblock

from .logic import Logic


def require(test: object, message: str) -> None:
    if not test:
        raise ValueError(message)


@dataclass
class View:
    g: CDFG
    hb: Hyperblock

    def __post_init__(self) -> None:
        h = self.hb
        self.blocks, self.src = self.g.blocks, self.g.by_id
        self.ops = {o.id: o for o in h.operations}
        self.body = set(h.selected_bbs)
        self.clones = [
            *h.legalization.tail_duplications,
            *h.legalization.peeled_clones,
            *(x.clone for x in h.optimizations.node_splits),
        ]
        self.origin = {b: b for b in self.body}
        self.versions = {b: {o: o for o in block.op_ids} for b, block in self.blocks.items()}
        for c in self.clones:
            self.origin[c.bb] = c.clone_of
            self.versions[c.bb] = {o: i for i, o in c.op_map.items()}
        self.incoming = {
            b: [r for r in h.routes if r.dst == b and not r.external] for b in self.body
        }
        self.outgoing = {b: [r for r in h.routes if r.src == b] for b in self.body}
        self.nodes = {n.id: n for n in h.phg.nodes}
        self.logic = Logic()
        self.masks: dict[str, int] = {}
        self.guards: dict[str, int] = {}
        self.order: list[str] = []

    def single_entry(self) -> None:
        h = self.hb
        require(h.entry_bb in self.body and not self.incoming[h.entry_bb], "invalid entry")
        for b in self.body:
            if b == h.entry_bb:
                continue
            require(self.incoming[b], f"disconnected entry {b}")
            if b in self.blocks:
                preds = set(self.blocks[b].preds)
                preds.update(e.src for e in self.g.cfg.control_edges if e.dst == b)
                preds.update(k for k, v in self.blocks.items() if b in v.succs)
                require(preds <= self.body, f"outside predecessor of {b}")
        for r in h.routes:
            require(r.src in self.body, "side entry")
            if r.external:
                require(r.dst in self.blocks, "unknown exit")
                require(r.dst not in self.body or r.dst == h.entry_bb, "exit into body")
            else:
                require(r.dst in self.body and r.dst != h.entry_bb, "invalid internal route")

    def acyclic(self) -> None:
        self.order = list(
            TopologicalSorter(
                {b: [r.src for r in self.incoming[b]] for b in self.hb.selected_bbs}
            ).static_order()
        )
        # Break only declared latch edges that actually exit to the entry.
        # Hiding an inner source cycle behind different routes must still fail.
        original = self.body.intersection(self.blocks)
        source = {b: set(self.blocks[b].succs) & original for b in original}
        for loop in self.g.loops:
            if loop.header_bb == self.hb.entry_bb:
                for b in original.intersection(loop.latch_bbs):
                    if any(r.external and r.dst == loop.header_bb for r in self.outgoing[b]):
                        source[b].discard(loop.header_bb)
        tuple(TopologicalSorter(source).static_order())

    def provenance(self) -> None:
        h = self.hb
        require(
            len(h.selected_bbs) == len(self.body) and len(self.ops) == len(h.operations),
            "duplicate IDs",
        )
        require(len({c.bb for c in self.clones}) == len(self.clones), "duplicate clone")
        allocated = set(self.src)
        for c in self.clones:
            require(c.bb in self.body and c.bb not in self.blocks, "invalid clone block")
            require(
                Counter(c.op_map.values()) == Counter(self.blocks[c.clone_of].op_ids),
                f"incomplete clone map on {c.bb}",
            )
            require(allocated.isdisjoint(c.op_map), "clone reuses an operation ID")
            allocated.update(c.op_map)
        for op in h.operations:
            require(op.bb in self.body and op.bb_origin == self.origin[op.bb], "wrong block origin")
            require(
                self.versions[op.bb][op.orig_op_id] == op.id
                and self.src[op.orig_op_id].bb == op.bb_origin,
                f"invalid origin of {op.id}",
            )
            require(
                op.clone_of == (op.orig_op_id if op.bb != op.bb_origin else None),
                "invalid clone_of",
            )
        loops = {loop.id: loop for loop in self.g.loops}
        peeled = {c.bb for c in h.legalization.peeled_clones}
        covered = set()
        records = h.legalization.loop_peelings
        require(len({r.loop_id for r in records}) == len(records), "duplicate peel record")
        for record in records:
            loop = loops[record.loop_id]
            expected = {b for b in peeled if self.origin[b] in loop.body_bbs}
            require(
                expected
                and set(record.peeled_bbs) == expected
                and record.residual_bbs == loop.body_bbs,
                "incorrect peeled or residual body",
            )
            require(
                0 < record.peel_count <= (loop.trip_count_est or record.peel_count),
                "invalid peel count",
            )
            covered.update(expected)
        require(covered == peeled, "unaccounted peeled block")
        for split in h.optimizations.node_splits:
            require(
                split.fsv_delta > 0
                and split.clone.clone_of == self.origin[split.join_bb]
                and [r.src for r in self.incoming[split.clone.bb]] == [split.fast_pred],
                "invalid split",
            )

    def predicates(self) -> None:
        h, logic = self.hb, self.logic
        require(
            h.phg.root_pred == "p_0"
            and "p_0" in self.nodes
            and len(self.nodes) == len(h.phg.nodes),
            "invalid predicate IDs",
        )
        available = {op.output for op in h.operations if op.output}
        available.update(
            term.inputs[0] for term in self.g.ops if term.opcode == "br" and term.inputs
        )
        for n in h.phg.nodes:
            if n.id == "p_0":
                require(
                    (n.expr, n.parent, n.defining_op, n.sense) == ("true", None, None, None),
                    "invalid root",
                )
                value = 1
            elif n.defining_op:
                require(
                    n.defining_op in available
                    and n.sense is not None
                    and n.expr == f"{n.parent} & {'' if n.sense else '!'}{n.defining_op}",
                    "predicate expression disagrees with definition",
                )
                value = logic.both(self.masks[n.parent], logic.literal(n.defining_op, n.sense))
            else:
                terms = n.expr.split(" | ")
                require(
                    len(terms) > 1 and n.sense is None and n.parent in self.masks,
                    "invalid predicate join",
                )
                value = 0
                for term in terms:
                    value = logic.either(value, self.masks[term])
                require(logic.implies(value, self.masks[n.parent]), "join escapes parent")
            self.masks[n.id] = value
        for a, b in h.phg.disjoint_pairs:
            require(
                a != b and not logic.both(self.masks[a], self.masks[b]), "false disjointness claim"
            )
        for b in self.order:
            mask = int(b == h.entry_bb)
            for r in self.incoming[b]:
                mask = logic.either(mask, self.masks[r.predicate])
            self.guards[b] = mask

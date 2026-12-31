"""Lower guarded, shared CDFG continuations to the universal Hyperblock schema."""

from collections import Counter
from functools import reduce
from itertools import combinations, count

from ir.cdfg import CDFG, Incoming
from ir.hyperblock import (
    DAG,
    PHG,
    Clone,
    Exclusion,
    Hyperblock,
    Legalization,
    Optimizations,
    Predicate,
    PredicatedOp,
    Route,
)

from .dependencies import prune
from .logic import Logic
from .vericert import Block


class Guards:
    def __init__(self) -> None:
        self.logic = Logic()
        self.nodes = [Predicate("p_0", "true", None, None, None)]
        self.values = {"p_0": 1}

    def branch(self, parent: str, cond: str) -> dict[bool, str]:
        n = len(self.nodes)
        result = {}
        for sense, suffix, sign in ((True, "T", ""), (False, "F", "!")):
            name = f"p_{n}_{suffix}"
            self.nodes.append(Predicate(name, f"{parent} & {sign}{cond}", parent, cond, sense))
            self.values[name] = self.logic.both(
                self.values[parent], self.logic.literal(cond, sense)
            )
            result[sense] = name
        return result

    def join(self, incoming: list[str]) -> str:
        if not incoming:
            return "p_0"
        value = reduce(self.logic.either, (self.values[p] for p in incoming))
        for name, known in self.values.items():
            if value == known:
                return name
        name = f"p_{len(self.nodes)}"
        self.nodes.append(Predicate(name, " | ".join(incoming), "p_0", None, None))
        self.values[name] = value
        return name

    def graph(self) -> PHG:
        pairs = [
            (a, b)
            for a, b in combinations(self.values, 2)
            if not self.logic.both(self.values[a], self.values[b])
        ]
        return PHG("p_0", self.nodes, pairs)


class Lowerer:
    """Allocate fresh identities for copied tails, including lowered terminators."""

    def __init__(self, g: CDFG, live: dict[str, Block]) -> None:
        self.g, self.blocks, self.ops = g, g.blocks, g.by_id
        self.next_bb = count(1 + max(int(b[3:]) for b in self.blocks))
        self.next_op = count(1 + max(int(o[3:]) for o in self.ops))
        self.copies = Counter(s.bb for block in live.values() for s in block.sections)

    def instances(self, block: Block) -> tuple[list[str], list[Clone]]:
        # A sole, private occurrence can keep its original IDs after DeadBlocks.
        # Clone downstream originals too if a source predecessor was cloned.
        originals, ids, clones = set(), [], []
        for i, section in enumerate(block.sections):
            b = section.bb
            if not i or (self.copies[b] == 1 and set(self.blocks[b].preds) <= originals):
                originals.add(b)
                ids.append(b)
            else:
                ids.append(f"bb_{next(self.next_bb)}")
                mapping = {f"op_{next(self.next_op)}": o for o in self.blocks[b].op_ids}
                clones.append(Clone(ids[-1], b, mapping))
        return ids, clones

    def emit(self, index: int, block: Block) -> Hyperblock:
        ids, clones = self.instances(block)
        versions = {c.bb: {o: i for i, o in c.op_map.items()} for c in clones}
        origins = {b: section.bb for b, section in zip(ids, block.sections)}
        guards = Guards()
        operations, routes = [], []
        reaching: dict[str, dict[str, str]] = {}
        for b, section in zip(ids, block.sections):
            incoming = [r for r in routes if r.dst == b and not r.external]
            guard = guards.join([r.predicate for r in incoming])
            env = {k: v for r in incoming for k, v in reaching[r.src].items()}
            for oid in section.ops:
                op = self.ops[oid]
                instance = versions.get(b, {}).get(oid, oid)
                values = [env.get(x, x) for x in op.inputs]
                pairs = op.phi_incoming.copy()
                if op.is_phi and incoming:
                    raw = {p.bb: p.value for p in pairs}
                    pairs = []
                    for r in incoming:
                        token = raw[origins[r.src]]
                        pairs.append(Incoming(r.src, reaching[r.src].get(token, token)))
                    values = [p.value for p in pairs]
                operations.append(
                    PredicatedOp(
                        instance,
                        oid,
                        oid if oid != instance else None,
                        section.bb,
                        b,
                        op.opcode,
                        op.bitwidth,
                        op.fu_type,
                        guard,
                        values,
                        instance if op.output else None,
                        op.side_effect,
                        pairs,
                    )
                )
                if op.output:
                    env[oid] = instance
            reaching[b] = env
            outcomes = {}
            if section.predicate_def:
                cond = self.ops[section.predicate_def].inputs[0]
                outcomes = guards.branch(guard, env.get(cond, cond))
            for e in section.exits:
                dst = e.dst if e.local is None else ids[e.local]
                routes.append(Route(b, dst, e.sense, e.local is None, outcomes.get(e.sense, guard)))

        excluded = [
            Exclusion(dst, 0, "hazard")
            for dst in block.targets
            if self.blocks[dst].hazards.has_call or self.blocks[dst].hazards.has_unresolved_mem
        ]
        hb = Hyperblock(
            f"hb_{index}",
            ids[0],
            ids,
            excluded,
            {},
            Legalization(clones, [], []),
            routes,
            guards.graph(),
            operations,
            DAG([], []),
            Optimizations(),
        )
        hb.pruned_dag = prune(self.g, hb)
        return hb

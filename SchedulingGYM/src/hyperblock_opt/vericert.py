"""CDFG adaptation of ymherklotz/vericert @ 8df09a18, PLDI 2024.

Compiler.v:255-269 runs CondElim.v:31-40, three IfConversion.v:50-254 passes
and DeadBlocks.v:32-81 before scheduling. A section retains source identity
for Gate I. Its conditional br ID names a fresh set-predicate, even when two
branches read the same SSA value. Local goto indices point strictly forward.
"""

from dataclasses import dataclass, replace
from functools import cached_property

from ir.cdfg import CDFG


@dataclass(frozen=True)
class Goto:
    dst: str
    sense: bool | None
    local: int | None = None


@dataclass(frozen=True)
class Section:
    bb: str
    ops: tuple[str, ...]
    predicate_def: str | None
    exits: tuple[Goto, ...]


@dataclass(frozen=True)
class Block:
    sections: tuple[Section, ...]

    @cached_property
    def targets(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(e.dst for s in self.sections for e in s.exits if e.local is None)
        )

    @cached_property
    def predicates(self) -> frozenset[str]:
        return frozenset(s.predicate_def for s in self.sections if s.predicate_def)

    @cached_property
    def length(self) -> int:
        # SeqBB counts each substituted copy, even when the CDFG shares a join.
        sizes = [0] * len(self.sections)
        for i in reversed(range(len(sizes))):
            s = self.sections[i]
            sizes[i] = len(s.ops) + int(s.predicate_def is not None)
            sizes[i] += sum(1 if e.local is None else sizes[e.local] for e in s.exits)
        return sizes[0]


def cond_elim(g: CDFG) -> dict[str, Block]:
    """CondElim.v:33-42. Keep ret, replace br with setpred and signed gotos."""
    code = {}
    for b in g.cfg.basic_blocks:
        ids = tuple(b.op_ids)
        pred = ids[-1] if len(b.succs) == 2 else None
        exits = tuple(Goto(dst, i == 0 if pred else None) for i, dst in enumerate(b.succs))
        code[b.id] = Block((Section(b.id, ids[:-1] if exits else ids, pred, exits),))
    return code


def ifconv_list(
    code: dict[str, Block], headers: set[str], hazards: set[str], max_succs: int
) -> list[tuple[str, str]]:
    """IfConversion.v:186-193,219-241. Keep hazardous CDFG blocks standalone."""
    return [
        (main, dst)
        for main in sorted(code, key=lambda b: int(b[3:]))
        if main not in hazards and len(code[main].targets) <= max_succs
        for dst in code[main].targets
        if dst not in headers and dst not in hazards
    ]


def decide_if_convert(main: Block, tail: Block, max_inline_ops: int) -> bool:
    """IfConversion.v:101-125. The cap applies to the lowered successor only."""
    return (
        tail.length <= max_inline_ops
        and main.predicates.isdisjoint(tail.predicates)
        and set(main.targets).isdisjoint(tail.targets)
    )


def if_convert_block(main: Block, tail: Block) -> Block:
    """IfConversion.v:53-85. Bind each matching goto to the snapshot tail.

    Local edges carry the enclosing guards. Lowering ANDs each guard
    with the nested literal, and ORs incoming guards at a shared PHI join.
    """
    start = len(main.sections)
    dst = tail.sections[0].bb
    uses = [set() for _ in main.sections]
    sections = []
    changed = False
    for i, section in enumerate(main.sections):
        if section.predicate_def:
            uses[i].add(section.predicate_def)
        exits = []
        for edge in section.exits:
            if edge.local is not None:
                uses[edge.local].update(uses[i])
            elif edge.dst == dst and uses[i].isdisjoint(tail.predicates):  # wf_transition
                edge = replace(edge, local=start)
                changed = True
            exits.append(edge)
        sections.append(replace(section, exits=tuple(exits)))
    if not changed:
        return main
    for section in tail.sections:
        exits = tuple(
            e if e.local is None else replace(e, local=start + e.local) for e in section.exits
        )
        sections.append(replace(section, exits=exits))
    return Block(tuple(sections))


def if_conversion(
    orig_code: dict[str, Block],
    headers: set[str],
    hazards: set[str],
    max_inline_ops: int,
    max_succs: int,
) -> dict[str, Block]:
    """One snapshot round, with accumulated edits for the CDFG.

    IfConversion.v:127-134,247-248 reads BOTH bodies from orig_c. Its PTree.set
    rebuilds main from that snapshot, so a later success overwrites an earlier
    one. Here decisions still read orig_code, but replacements compose on the
    current main, preserving both arms. Never import a freshly grown successor.

    For A -> B,C -> D, {B,C} is disjoint from {D} for BOTH tests in round 1.
    Retesting the updated gotos would reject the second arm. Round 2 can bind
    both exits to D's snapshot under their joined guard. Round 3 considers its
    remaining exits. Keep predicate definitions unique across sibling edits.
    """
    code = orig_code.copy()
    for main, dst in ifconv_list(orig_code, headers, hazards, max_succs):
        tail = orig_code[dst]
        if not decide_if_convert(orig_code[main], tail, max_inline_ops):
            continue
        if code[main].predicates.isdisjoint(tail.predicates):
            code[main] = if_convert_block(code[main], tail)
    return code


def dead_blocks(code: dict[str, Block], entry: str) -> dict[str, Block]:
    """DeadBlocks.v:32-81. Walk only remaining gotos after the final round."""
    live = {}
    stack = [entry]
    while stack:
        key = stack.pop()
        if key not in live:
            live[key] = code[key]
            stack.extend(reversed(code[key].targets))
    return live


def transform(g: CDFG, rounds: int, max_inline_ops: int, max_succs: int) -> dict[str, Block]:
    if min(rounds, max_inline_ops, max_succs) < 0:
        raise ValueError("rounds, max_inline_ops and max_succs must be nonnegative")
    headers = {loop.header_bb for loop in g.loops}
    hazards = {
        b.id for b in g.cfg.basic_blocks if b.hazards.has_call or b.hazards.has_unresolved_mem
    }
    code = cond_elim(g)
    for _ in range(rounds):
        code = if_conversion(code, headers, hazards, max_inline_ops, max_succs)
    return dead_blocks(code, g.cfg.entry_bb)

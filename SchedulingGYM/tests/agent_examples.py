"""Explicit Stage I candidate layouts, independent of baseline selection decisions."""

from dataclasses import replace

from hyperblock_opt.dependencies import prune
from hyperblock_opt.gate1 import verify
from hyperblock_opt.lowering import Lowerer
from hyperblock_opt.vericert import Block, cond_elim
from ir.hyperblock import Checks, GateReport, Hyperblocks, Peel, Promotion
from ir.validation import digest, serialize


def layout(g, rows, *, residual=False):
    """Each row specifies a source BB number followed by local successor indices."""
    code = cond_elim(g)
    sections = []
    for bb, *targets in rows:
        (s,) = code[f"bb_{bb}"].sections
        exits = tuple(replace(e, local=i) for e, i in zip(s.exits, targets, strict=True))
        sections.append(replace(s, exits=exits))
    plan = Block(tuple(sections))
    live = dict(code) if residual else {}
    live[g.cfg.entry_bb] = plan
    return Lowerer(g, live).emit(0, plan)


def candidate(g, h):
    artifact = Hyperblocks(
        "1.0", g.design_id, digest(serialize(g)), [h], GateReport(False, Checks.uniform(False), [])
    )
    h.pruned_dag = prune(g, h)
    artifact.gate1_report = verify(g, artifact)
    assert artifact.gate1_report.passed, artifact.gate1_report.errors
    return artifact


def rewrite_uses(h, old, new):
    for op in h.operations:
        op.inputs = [new if value == old else value for value in op.inputs]
        op.phi_incoming = [replace(p, value=new) if p.value == old else p for p in op.phi_incoming]


def promote(h, op, kind, name=None):
    h.optimizations.promotions.append(Promotion(op.id, kind, op.predicate, "p_0", True, name))
    op.predicate = "p_0"
    if name:
        rewrite_uses(h, op.output, name)
        op.output = name


def peeled_nested(g, k):
    """Explicit k x k prefix of the two-loop driver fixture, plus original residuals."""
    rows = [(0, 1)]
    ret = 1 + k * (2 + 4 * k)
    for outer in range(k):
        latch = len(rows) + 1 + 4 * k
        rows.append((1, len(rows) + 1))
        for inner in range(k):
            i = len(rows)
            rows.extend(
                [
                    (4, i + 1, i + 2),
                    (6, i + 3),
                    (5, i + 3),
                    (7, latch, i + 4 if inner + 1 < k else None),
                ]
            )
        rows.append((3, ret, latch + 1 if outer + 1 < k else None))
    rows.append((2,))
    h = layout(g, rows, residual=True)
    log = h.legalization
    for clone in log.tail_duplications.copy():
        if any(clone.clone_of in loop.body_bbs for loop in g.loops):
            log.tail_duplications.remove(clone)
            log.peeled_clones.append(clone)
    for loop in g.loops:
        body = [c.bb for c in log.peeled_clones if c.clone_of in loop.body_bbs]
        log.loop_peelings.append(Peel(loop.id, k, body, loop.body_bbs.copy()))
    return candidate(g, h)

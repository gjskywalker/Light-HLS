"""Gate I recomputes all verdicts, ignoring the producer's saved report."""

from collections import Counter
from dataclasses import asdict
from pathlib import Path
from typing import Callable

from pydantic import ValidationError

from ir.cdfg import CDFG
from ir.hyperblock import Checks, GateReport, Hyperblocks
from ir.validation import digest, read, serialize

from .dependencies import required_edges
from .evidence import View, require
from .rewrite_checks import promotions
from .semantics import semantics


def dependencies(v: View) -> None:
    dag = v.hb.pruned_dag
    required = required_edges(v.g, v.hb)
    actual = dag.edges + [p.edge for p in dag.pruned_waw_edges]
    require(Counter(actual) == Counter(required), "missing, duplicate or fabricated dependence")
    indices = {op.id: i for i, op in enumerate(v.hb.operations)}
    for e in required:
        require(indices[e.src] < indices[e.dst], "dependence violates DAG order")
    pairs = {frozenset(pair) for pair in v.hb.phg.disjoint_pairs}
    for prune in dag.pruned_waw_edges:
        e = prune.edge
        a, b = prune.proof_pair
        require(
            e.kind in ("MEM_WAW", "REG_WAW")
            and frozenset((a, b)) in pairs
            and (a, b) == (v.ops[e.src].predicate, v.ops[e.dst].predicate)
            and not v.logic.both(v.masks[a], v.masks[b]),
            "unjustified WAW pruning",
        )


def verify(g: CDFG, artifact: Hyperblocks, *, source_bytes: bytes | None = None) -> GateReport:
    checks, errors = Checks.uniform(True), []

    def check(name: str, action: Callable[[], None]) -> None:
        try:
            action()
        except (ValueError, KeyError, IndexError, TypeError, AttributeError, RecursionError) as exc:
            setattr(checks, name, False)
            errors.append(f"{name}: {exc}")

    check(
        "semantic_equivalence",
        lambda: require(
            g.design_id == artifact.design_id
            and artifact.cdfg_sha256 == digest(source_bytes or serialize(g)),
            "CDFG identity or digest mismatch",
        ),
    )
    check(
        "single_entry",
        lambda: require(
            artifact.hyperblocks
            and len({h.id for h in artifact.hyperblocks}) == len(artifact.hyperblocks),
            "empty or duplicate region",
        ),
    )
    for hb in artifact.hyperblocks:
        v = View(g, hb)
        check("single_entry", v.single_entry)
        check("acyclic_body", v.acyclic)
        check("clone_provenance", v.provenance)
        check("phg_soundness", v.predicates)
        check("promotion_safety", lambda: promotions(v))
        check("waw_pruning_soundness", lambda: dependencies(v))
        check("semantic_equivalence", lambda: semantics(v))
    return GateReport(all(asdict(checks).values()), checks, errors)


def verify_files(cdfg: Path, hyperblock: Path) -> GateReport:
    try:
        return verify(
            read(cdfg, CDFG), read(hyperblock, Hyperblocks), source_bytes=cdfg.read_bytes()
        )
    except ValidationError as exc:
        # A malformed contract cannot support any verification claims.
        checks = Checks.uniform(False)
        messages = [f"{e['loc']}: {e['msg']}" for e in exc.errors(include_input=False)]
        return GateReport(False, checks, messages)

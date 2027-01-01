"""One JSON/typed entry point for nonnegative integer SDC and disjunctive scheduling."""

# TODO(baseline): Add a classic heuristic SDC + Modulo SDC baseline
# (Cong & Zhang DAC '06 + Zhang & Liu TCAD '13) using the pure-SDC path of
# SDCSATSolver as a heuristic comparator alongside the FPGA '18 SDC+SAT exact oracle.

import math
import re
import subprocess
from dataclasses import dataclass, field
from time import monotonic
from typing import Literal

from ir.schedule import DiffAtom, SATClause, SDCConstraint

ZERO = "__zero__"


@dataclass
class SolveResult:
    status: Literal["sat", "unsat", "timeout", "error"]
    values: dict[str, int] = field(default_factory=dict)
    objective_value: int | None = None
    unsat_core: list[str] = field(default_factory=list)
    error: str | None = None


def _identifier(name: str) -> str:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
        raise ValueError(f"invalid variable name: {name!r}")
    return name


def _atom(row: dict) -> DiffAtom:
    return DiffAtom(row["u"], row["v"], row["rhs"])


@dataclass
class Formulation:
    variables: list[str]
    hard_constraints: list[SDCConstraint] = field(default_factory=list)
    sat_clauses: list[SATClause] = field(default_factory=list)
    bool_clauses: list[list[str] | dict] = field(default_factory=list)
    reified: dict[str, DiffAtom] = field(default_factory=dict)
    objective: dict[str, int] | None = None
    upper_bounds: dict[str, int] | None = None

    @classmethod
    def from_dict(cls, data: dict) -> "Formulation":
        """Accept raw CNF rows or named {name, literals} rows, plus b => atom mappings."""

        def hard(row):
            return SDCConstraint(
                row["name"], row["u"], row["v"], row["rhs"], row.get("kind", "aux")
            )

        def clause(row):
            return SATClause(row["name"], row.get("kind", "aux"), [_atom(a) for a in row["atoms"]])

        reified = dict(data.get("reified", {}))
        rows = data.get("bool_clauses", [])
        if not isinstance(rows, list):
            raise ValueError("expected a CNF list")
        cnf = []
        for row in rows:
            if isinstance(row, dict) and ("reified" in row or "cnf" in row or "clauses" in row):
                # The RPC may bundle a set of implications and its CNF together.
                for b, a in row.get("reified", {}).items():
                    if b in reified and reified[b] != a:
                        raise ValueError(f"conflicting reification for {b}")
                    reified[b] = a
                cnf.extend(row.get("cnf", row.get("clauses", [])))
            else:
                cnf.append(row)

        return cls(
            data["variables"],
            [hard(c) for c in data.get("hard_constraints", [])],
            [clause(c) for c in data.get("sat_clauses", [])],
            cnf,
            {k: _atom(v) for k, v in reified.items()},
            data.get("objective"),
            data.get("upper_bounds"),
        )

    def cnf(self):
        for i, row in enumerate(self.bool_clauses):
            if isinstance(row, dict):
                literals = row.get("literals", row.get("lits", row.get("clause")))
                yield row.get("name", f"bool_{i}"), literals
            else:
                yield f"bool_{i}", row

    def validate(self) -> None:
        if not isinstance(self.variables, list):
            raise ValueError("variables must be a list")
        names = {_identifier(v) for v in self.variables}
        if len(names) != len(self.variables):
            raise ValueError("duplicate variable")
        names.add(ZERO)

        def integer(var, value):
            if _identifier(var) not in names or type(value) is not int:
                raise ValueError(f"undeclared variable or invalid integer for {var}")

        def atom(a):
            integer(a.u, a.rhs)
            integer(a.v, a.rhs)

        for mapping in (self.objective, self.upper_bounds):
            if mapping is not None:
                for var, value in mapping.items():
                    integer(var, value)
        for c in self.hard_constraints:
            atom(c)
        for c in self.sat_clauses:
            if not c.atoms:
                raise ValueError("empty SAT clause")
            for a in c.atoms:
                atom(a)
        for c in [*self.hard_constraints, *self.sat_clauses]:
            if not isinstance(c.name, str):
                raise ValueError("expected a constraint name")
        for b, a in self.reified.items():
            if _identifier(b) in names:
                raise ValueError(f"integer/boolean name collision: {b}")
            atom(a)
        if not isinstance(self.bool_clauses, list):
            raise ValueError("expected a CNF list")
        for name, literals in self.cnf():
            if not isinstance(name, str) or not isinstance(literals, list):
                raise ValueError("invalid CNF clause")
            for literal in literals:
                if _identifier(literal.removeprefix("!")) in names:
                    raise ValueError(f"integer/boolean name collision: {literal}")

    def inequalities(self):
        yield from self.hard_constraints
        for var, bound in (self.upper_bounds or {}).items():
            yield SDCConstraint(f"upper_{var}", var, ZERO, bound, "aux")

    def solution(self, values: dict[str, int]) -> SolveResult:
        score = None
        if self.objective:
            score = sum(w * values[v] for v, w in self.objective.items())
        return SolveResult("sat", {v: values[v] for v in self.variables}, score)


def _asap(problem: Formulation, deadline: float) -> SolveResult:
    """Bellman-Ford on s(v) >= s(u) - rhs. Relaxing from zero finds the least model."""
    starts = dict.fromkeys([ZERO, *problem.variables], 0)
    pred: dict[str, SDCConstraint] = {}
    edges = list(problem.inequalities())

    def conflict(node: str) -> SolveResult:
        # A positive cycle, or a path from an implicit lower bound back to fixed zero.
        seen, path = {}, []
        while node in pred and node not in seen:
            seen[node] = len(path)
            path.append(pred[node].name)
            node = pred[node].u
        return SolveResult("unsat", unsat_core=path[seen.get(node, 0) :])

    for _ in starts:
        if monotonic() >= deadline:
            raise TimeoutError
        updated = None
        for edge in edges:
            candidate = starts[edge.u] - edge.rhs
            if candidate > starts[edge.v]:
                pred[edge.v] = edge
                if edge.v == ZERO:
                    return conflict(ZERO)
                starts[edge.v] = candidate
                updated = edge.v
        if updated is None:
            return problem.solution(starts)
    return conflict(updated)


class SDCSATSolver:
    def __init__(self, timeout_s: float = 10.0):
        self.timeout_s = timeout_s

    def solve(
        self, formulation: dict | Formulation, *, timeout_s: float | None = None
    ) -> SolveResult:
        try:
            budget = self.timeout_s if timeout_s is None else timeout_s
            if not math.isfinite(budget):
                raise ValueError("expected a finite timeout")
            deadline = monotonic() + budget
            f = Formulation.from_dict(formulation) if isinstance(formulation, dict) else formulation
            f.validate()
            if monotonic() >= deadline:
                raise TimeoutError
            if not (f.sat_clauses or f.bool_clauses or f.reified) and all(
                w >= 0 for w in (f.objective or {}).values()
            ):
                return _asap(f, deadline)
            from ._z3 import solve_z3

            return solve_z3(f, deadline)
        except (TimeoutError, subprocess.TimeoutExpired):
            return SolveResult("timeout", error="solver deadline exceeded")
        except (ValueError, KeyError, TypeError, AttributeError, OSError, OverflowError) as exc:
            return SolveResult("error", error=str(exc))

    def solve_typed(
        self, formulation: Formulation, *, timeout_s: float | None = None
    ) -> SolveResult:
        return self.solve(formulation, timeout_s=timeout_s)

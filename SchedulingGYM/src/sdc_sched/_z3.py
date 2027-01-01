"""SMT-LIB transport. Only generated symbols and validated integers enter the script."""

import re
import subprocess
from time import monotonic

from .solver import ZERO, Formulation, SolveResult


def _number(value: int) -> str:
    return str(value) if value >= 0 else f"(- {-value})"


class Script:
    def __init__(self, f: Formulation):
        self.ints = {v: f"x{i}" for i, v in enumerate(f.variables) if v != ZERO}
        self.bools = {}
        self.rows = []
        self.objective = ""
        for c in f.inequalities():
            self.rows.append((c.name, self.atom(c)))
        for c in f.sat_clauses:
            atoms = " ".join(map(self.atom, c.atoms))
            self.rows.append((c.name, f"(or {atoms})"))
        for b, a in f.reified.items():
            self.rows.append((b, f"(=> {self.literal(b)} {self.atom(a)})"))
        for name, clause in f.cnf():
            body = " ".join(map(self.literal, clause))
            self.rows.append((name, f"(or {body})" if body else "false"))
        if f.objective:
            terms = [f"(* {_number(w)} {self.var(v)})" for v, w in f.objective.items()]
            self.objective = "(minimize (+ " + " ".join(terms) + "))"

    def var(self, v: str) -> str:
        return "0" if v == ZERO else self.ints[v]

    def atom(self, a) -> str:
        return f"(<= (- {self.var(a.u)} {self.var(a.v)}) {_number(a.rhs)})"

    def literal(self, lit: str) -> str:
        b = self.bools.setdefault(lit.removeprefix("!"), f"b{len(self.bools)}")
        return f"(not {b})" if lit.startswith("!") else b

    def render(self, core: bool) -> str:
        optimize = self.objective and not core
        lines = ["(set-logic QF_LIA)" if optimize else "(set-logic QF_IDL)"]
        if core:
            lines.insert(0, "(set-option :produce-unsat-cores true)")
        for x in self.ints.values():
            lines.extend([f"(declare-const {x} Int)", f"(assert (>= {x} 0))"])
        lines.extend(f"(declare-const {b} Bool)" for b in self.bools.values())
        for i, (_, body) in enumerate(self.rows):
            if core:
                body = f"(! {body} :named c{i})"
            lines.append(f"(assert {body})")
        if optimize:
            lines.append(self.objective)
        lines.append("(check-sat)")
        if core:
            lines.append("(get-unsat-core)")
        else:
            if optimize:
                lines.append("(get-objectives)")
            if self.ints:
                lines.append(f"(get-value ({' '.join(self.ints.values())}))")
        return "\n".join(lines) + "\n"

    def run(self, deadline: float, *, core: bool = False) -> tuple[str, str]:
        script = self.render(core)
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise TimeoutError
        result = subprocess.run(
            ["/usr/bin/z3", "-in"], input=script, text=True, capture_output=True, timeout=remaining
        )
        status, _, body = result.stdout.partition("\n")
        if status == "unknown":
            raise TimeoutError
        # A batched model query after UNSAT has no model. Request a named core separately.
        if status == "unsat" and not core:
            return status, ""
        if result.returncode or status not in {"sat", "unsat"} or "(error" in body:
            raise ValueError((result.stderr or result.stdout or "Z3 failed")[:500])
        return status, body


def solve_z3(problem: Formulation, deadline: float) -> SolveResult:
    script = Script(problem)
    status, body = script.run(deadline)
    if status == "unsat":
        status, body = script.run(deadline, core=True)
        if status != "unsat":
            raise ValueError("Z3 failed to reproduce UNSAT")
        names = [script.rows[int(i)][0] for i in re.findall(r"\bc(\d+)\b", body)]
        return SolveResult("unsat", unsat_core=names)
    if re.search(r"\boo\b", body):
        raise ValueError("unbounded objective")
    model = dict(re.findall(r"\((x\d+)\s+(\d+)\)", body))
    values = {v: int(model[x]) for v, x in script.ints.items()}
    values[ZERO] = 0
    return problem.solution(values)

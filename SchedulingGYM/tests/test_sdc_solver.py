"""Shared solver API, including negative cores and untrusted JSON inputs."""

import subprocess
from dataclasses import asdict

import pytest

from ir.schedule import SDCConstraint
from sdc_sched.solver import ZERO, Formulation, SDCSATSolver


def atom(u, v, rhs):
    return dict(u=u, v=v, rhs=rhs)


def solve(**options):
    return SDCSATSolver().solve({"variables": ["a", "b"], **options})


def test_asap_and_typed_wrapper(monkeypatch):
    def fail(*args, **kwargs):
        pytest.fail("pure SDC must not invoke Z3")

    monkeypatch.setattr(subprocess, "run", fail)
    edges = [
        SDCConstraint("lag", "a", "b", -2, "data"),
        SDCConstraint("release", ZERO, "a", -3, "aux"),
    ]
    f = Formulation(["a", "b"], edges, objective={"a": 2, "b": 3})
    result = SDCSATSolver().solve_typed(f)
    assert result.status == "sat" and result.values == {"a": 3, "b": 5}
    assert result.objective_value == 21 and result.unsat_core == []
    assert SDCSATSolver().solve(asdict(f)) == result
    f.objective = None
    assert SDCSATSolver().solve(f).objective_value is None
    f.upper_bounds = {"b": 4}
    failed = SDCSATSolver().solve(f)
    assert failed.status == "unsat" and set(failed.unsat_core) == {"lag", "release", "upper_b"}


def test_core_excludes_irrelevant_edges():
    result = solve(
        hard_constraints=[
            dict(name="other", **atom(ZERO, "b", -2)),
            dict(name="forward", **atom("a", "b", -2)),
            dict(name="backward", **atom("b", "a", 1)),
        ]
    )
    assert result.status == "unsat"
    assert set(result.unsat_core) == {"forward", "backward"}


def test_mixed_linear_objective():
    result = solve(
        hard_constraints=[dict(name="lag", **atom("a", "b", -2))],
        objective={"a": -3, "b": 1},
        upper_bounds={"b": 7},
    )
    assert result.status == "sat" and result.values == {"a": 5, "b": 7}
    assert result.objective_value == -8
    assert solve(objective={"a": -1}).status == "error"


@pytest.mark.parametrize("objective", [None, {"a": 1, "b": 2}])
def test_disjunction_and_named_z3_core(objective):
    clause = dict(name="different", atoms=[atom("a", "b", -1), atom("b", "a", -1)])
    result = solve(sat_clauses=[clause], objective=objective)
    assert result.status == "sat" and result.values["a"] != result.values["b"]
    if objective:
        assert result.objective_value == 1
    failed = solve(sat_clauses=[clause], objective=objective, upper_bounds={"a": 0, "b": 0})
    assert failed.status == "unsat"
    assert set(failed.unsat_core) == {"different", "upper_a", "upper_b"}


def test_reification_is_implication_and_cnf():
    f = dict(
        reified={"choose": atom(ZERO, "a", -5), "other": atom(ZERO, "b", -2)},
        bool_clauses=[["choose", "other"], {"name": "avoid", "literals": ["!choose"]}],
        objective={"a": 1, "b": 1},
    )
    assert solve(**f).values == {"a": 0, "b": 2}
    # A false boolean does not imply the negation of its difference atom.
    assert solve(**f, hard_constraints=[dict(name="pin", **atom(ZERO, "a", -7))]).values["a"] == 7
    failed = solve(**f, upper_bounds={"b": 1})
    assert failed.status == "unsat" and "avoid" in failed.unsat_core


def test_bundled_cnf():
    group = {"reified": {"b1": atom(ZERO, "a", -3)}, "cnf": [["b1", "!b2"], ["b2"]]}
    result = solve(bool_clauses=[group], objective={"a": 1})
    assert result.status == "sat" and result.objective_value == 3


@pytest.mark.parametrize(
    "data",
    [
        {"variables": ["x) (exit)"]},
        {"variables": ["hello\n"]},
        {"variables": ["a", "a"]},
        {"objective": {"bogus": 1}},
        {"upper_bounds": {"a": True}},
        {"hard_constraints": [dict(name="bad", **atom("x", "a", 1))]},
        {"hard_constraints": [dict(name="bad", **atom("b", "a", "1"))]},
        {"sat_clauses": [dict(name="bad", atoms=[])]},
        {"bool_clauses": [["!x )"]]},
        {"reified": {"a": atom("a", "b", 1)}},
    ],
)
def test_bad_formulation(data):
    result = solve(**data)
    assert result.status == "error" and result.error and not result.values


def test_budget_and_safe_assertion_labels(monkeypatch):
    label = "a) (exit) ("
    bad = solve(sat_clauses=[dict(name=label, atoms=[atom("a", "a", -1)])])
    assert bad.status == "unsat" and bad.unsat_core == [label]
    assert SDCSATSolver(0).solve({"variables": []}).status == "timeout"

    def timeout(cmd, **kwargs):
        assert cmd == ["/usr/bin/z3", "-in"] and 0 < kwargs["timeout"] <= 10.0
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    assert solve(bool_clauses=[["go"]]).status == "timeout"

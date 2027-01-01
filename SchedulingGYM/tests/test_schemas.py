import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError
from pydantic import ValidationError as ContractError

from hyperblock_opt.pipeline import build
from ir.schedule import (
    Binding,
    DiffAtom,
    Gate2Checks,
    Gate2Report,
    HBSchedule,
    SATClause,
    Schedule,
    ScheduleMetrics,
    SDCConstraint,
)
from ir.validation import CONTRACTS, adapter, schema, serialize


def validator(name):
    path = Path(__file__).parents[1] / "schemas" / f"{name}.schema.json"
    doc = json.loads(path.read_text())
    Draft202012Validator.check_schema(doc)
    assert doc == schema(CONTRACTS[name])
    return Draft202012Validator(doc)


@pytest.fixture
def schedule():
    hb = HBSchedule(
        "hb_0",
        3,
        {"op_0": 2},
        [SDCConstraint("finish", "op_0", "__L__", -1, "latency")],
        [SATClause("choice", "port", [DiffAtom("__zero__", "op_0", -1)])],
        {"op_0": 1, "aux": -1},
        {"op_0": Binding("fu_0", "clique_1")},
    )
    return Schedule(
        "1.0",
        "design",
        "0" * 64,
        "a" * 64,
        "f" * 64,
        [hb],
        {"loop_0": 1},
        ScheduleMetrics(3.5, 1, 2, 0),
        Gate2Report(True, Gate2Checks.uniform(True), []),
    )


def test_contracts(dynamic, schedule):
    graph, device, _ = dynamic
    for name, data in zip(CONTRACTS, [graph, device, build(graph), schedule]):
        encoded = serialize(data)
        validator(name).validate(json.loads(encoded))
        assert adapter(type(data)).validate_json(encoded, strict=True) == data


@pytest.mark.parametrize(
    "path,value",
    [
        ("schema_version", "2.0"),
        ("device_sha256", "short"),
        ("hyperblock_sha256", "G" * 64),
        ("cdfg_sha256", None),
        ("hb_schedules.0.hb_id", "bb_0"),
        ("hb_schedules.0.latency_cycles", -1),
        ("hb_schedules.0.op_cycles", {"op_0": -1}),
        ("hb_schedules.0.op_cycles", {"op_1": True}),
        ("hb_schedules.0.op_cycles", {"x": 0}),
        ("hb_schedules.0.sat_clauses.0.atoms", []),
        ("hb_schedules.0.sat_clauses.0.atoms.0.rhs", "1"),
        ("hb_schedules.0.sat_clauses.0.atoms.0.extra", False),
        ("hb_schedules.0.sat_clauses.0.kind", "data"),
        ("hb_schedules.0.sdc_constraints.0.kind", "bogus"),
        ("hb_schedules.0.sdc_constraints.0.extra", 0),
        ("hb_schedules.0.resource_binding.op_0.extra", 0),
        ("hb_schedules.0.objective", {"x": 1.5}),
        ("loop_ii", {"loop_2": 0}),
        ("loop_ii", {"unknown": 1}),
        ("summary_metrics.estimated_ff", -1),
        ("summary_metrics.expected_total_cycles", -0.1),
        ("gate2_report.checks", {}),
        ("gate2_report.checks.feasible", True),
        ("op_schedule", {}),
    ],
)
def test_invalid_schedule(schedule, path, value):
    doc = json.loads(serialize(schedule))
    sub = doc
    *parents, key = path.split(".")
    for k in parents:
        sub = sub[int(k) if k.isdigit() else k]
    sub[key] = value
    with pytest.raises(ValidationError):
        validator("schedule").validate(doc)
    with pytest.raises(ContractError):
        adapter(Schedule).validate_json(json.dumps(doc), strict=True)


def test_invalid_records(dynamic):
    g, d, _ = dynamic
    for name, doc, path in [
        ("cdfg", g, ["ops", 0, "inputs"]),
        ("device", d, ["operators"]),
        ("hyperblock", build(g), ["hyperblocks", 0, "phg", "nodes", 0, "id"]),
    ]:
        obj = json.loads(serialize(doc))
        sub = obj
        for k in path[:-1]:
            sub = sub[k]
        sub[path[-1]] = "illegal"
        with pytest.raises(ValidationError):
            validator(name).validate(obj)

import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator, ValidationError

from hyperblock_opt.pipeline import build
from ir.schedule import Binding, Constraint, Gate2Report, Schedule
from ir.validation import CONTRACTS, adapter, schema, serialize


def validator(name):
    path = Path(__file__).parents[1] / "schemas" / f"{name}.schema.json"
    doc = json.loads(path.read_text())
    Draft202012Validator.check_schema(doc)
    assert doc == schema(CONTRACTS[name])
    return Draft202012Validator(doc)


def test_contracts(dynamic):
    graph, device, _ = dynamic
    schedule = Schedule(
        "1.0",
        graph.design_id,
        {"op_0": 2},
        {"loop_0": 1},
        Gate2Report(True, {"feasible": True}, []),
        [Constraint("op_0", "op_1", 3, "data")],
        {"op_0": Binding("fu_0", "clique_1")},
    )
    for name, data in zip(CONTRACTS, [graph, device, build(graph), schedule]):
        encoded = serialize(data)
        validator(name).validate(json.loads(encoded))
        assert adapter(type(data)).validate_json(encoded, strict=True) == data


@pytest.mark.parametrize(
    "key,value",
    [
        ("op_schedule", {"op_0": -1}),
        ("op_schedule", {"x": 0}),
        ("loop_ii", {"loop_2": 0}),
        ("tool_specific", 1),
    ],
)
def test_invalid_schedule(key, value):
    doc = dict(
        schema_version="1.0",
        design_id="d",
        op_schedule={},
        loop_ii={},
        gate2_report=dict(passed=True, checks={}, errors=[]),
    )
    check = validator("schedule")
    check.validate(doc)
    doc[key] = value
    with pytest.raises(ValidationError):
        check.validate(doc)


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

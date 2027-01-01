"""Conservative mock policy. Run through the sandbox with schedule --policy."""


def schedule_block(hb, device, solver):
    spans = {}
    costs = device["operators"]
    for op in hb["operations"]:
        fu, width = op["fu_type"], op["bitwidth"]
        cost = costs.get(f"{fu}:{width}") or costs.get(f"{fu}:0")
        if cost is None:
            larger = [int(k.split(":")[1]) for k in costs if k.startswith(fu + ":")]
            width = min((w for w in larger if w >= width), default=0)
            cost = costs.get(f"{fu}:{width}", {})
        spans[op["id"]] = max(1, cost.get("latency_cycles", 0))

    hard, clauses = [], []
    ids = list(spans)
    for v, span in spans.items():
        hard.append(dict(name="finish_" + v, kind="latency", u=v, v="__L__", rhs=-span))
    for u, v in zip(ids, ids[1:]):
        # Keep list order but allow ties at first. Separate the tied starts on retry.
        gap = spans[u] if spans[u] > 1 else 0
        hard.append(dict(name="order_" + u, kind="aux", u=u, v=v, rhs=-gap))
    objective = {"__L__": 1}
    problem = dict(variables=ids + ["__L__"], hard_constraints=hard, objective=objective)
    if ids:
        tight = solver.solve(dict(problem, upper_bounds={"__L__": 0}))
        assert tight["status"] == "unsat" and "upper___L__" in tight["unsat_core"]
        for u, v in zip(ids, ids[1:]):
            atoms = [dict(u=u, v=v, rhs=-1), dict(u=v, v=u, rhs=-1)]
            clauses.append(dict(name="separate_" + u, kind="resource", atoms=atoms))
    result = solver.solve(dict(problem, sat_clauses=clauses), timeout_s=2.0)
    assert result["status"] == "sat", result["error"]
    starts = result["values"]
    length = starts.pop("__L__")
    assert length == result["objective_value"]
    return dict(
        hb_id=hb["id"],
        latency_cycles=length,
        op_cycles=starts,
        sdc_constraints=hard,
        sat_clauses=clauses,
        objective=objective,
    )


def build_schedule(hyperblock: dict, device: dict, cdfg: dict, solver) -> dict:
    rows = [schedule_block(hb, device, solver) for hb in hyperblock["hyperblocks"]]
    serial = sum(row["latency_cycles"] for row in rows)
    iis = {
        c["loop_id"]: max(serial, c["target_ii"])
        for c in cdfg["pragmas"]["constraints"]
        if c["kind"] == "loop_pipeline"
    }
    checks = dict(
        identity_and_coverage=False,
        dependency_legality=False,
        timing_chaining=False,
        resource_and_port_capacity=False,
        binding_consistency=False,
        formulation_soundness=False,
    )
    return dict(
        schema_version="1.0",
        design_id=cdfg["design_id"],
        cdfg_sha256=cdfg["cdfg_sha256"],
        hyperblock_sha256=hyperblock["hyperblock_sha256"],
        device_sha256=device["device_sha256"],
        hb_schedules=rows,
        loop_ii=iis,
        summary_metrics=dict(
            expected_total_cycles=0, estimated_lut=0, estimated_ff=0, estimated_dsp=0
        ),
        gate2_report=dict(passed=False, checks=checks, errors=["ignore this placeholder"]),
    )

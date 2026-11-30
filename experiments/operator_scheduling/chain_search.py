"""Develop ordinary-block chaining policies on the fixed Vericert split."""
import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
from pathlib import Path
from statistics import geometric_mean

from flow_pilot import COMPILER, HERE, ROOT, model_call, read_json, write_json
from paper_final_arrays import digest, simulate as inspect_arrays
from paper_order_flow import BOARD, BOARD_PATH, hashfile, launch, simulate
from paper_physical_final_route import final_rtl

SINGLE = ROOT / "runs/collection_repaired_20261125"
JOINT = ROOT / "runs/collection_repaired_joint_20261125"
NATIVE = [70, False, 0]
INSTRUCTIONS = """Propose one global policy to reduce full-program RTL cycles on HLS integer kernels with
fixed frontend, operator library, per-type functional unit budget, RAMs, ports, pipeline directives
and 10 ns target. For ordinary basic blocks the allocator greedily inlines scalar zero-cycle
arithmetic with local users, using the longest arrival time of its operands. When a chain overflows
the budget it registers all direct producers and tries the consumer again. The default triple is
[70,false,0]. Propose three JSON values inside the string field policy:
[percent 55..95, selective true/false, maxFanout 0..8]. Percent is the fraction of the 10 ns
period available to this local delay model. Selective cuts just the overflowing input legs and
keeps their short siblings combinational. Nonzero maxFanout registers arithmetic values with
more IR uses than that count. The default pipeline scheduler is kept for pipelined blocks.
Different policies can generate identical RTL. Any extra type/width-specific bound operator above
baseline is rejected before deployment, even if cycles improve. Routing is measured separately.
Choose a non-default candidate. Return also a short hypothesis. No program-specific rules."""
ARMS = ["first", "feedback"]


def valid_policy(values):
    return (isinstance(values, list) and len(values) == 3 and type(values[0]) is int
            and 55 <= values[0] <= 95 and type(values[1]) is bool
            and type(values[2]) is int and 0 <= values[2] <= 8)


def request(folder, label, model):
    prompt = INSTRUCTIONS
    if label == "feedback":
        feedback = read_json(folder/"first-dev.json")
        prompt += "\nPrevious policy and development-only measurements:\n" + json.dumps({
            "policy": feedback["policy"], "cases": {
                name: {key: row[key] for key in ("base", "cycles", "eligible", "excess_units", "same_rtl")}
                for name, row in feedback["cases"].items()}})
        prompt += "\nPropose a distinct triple to address the observed result."
    reply, receipt = model_call(prompt, ["policy","hypothesis"], folder/label, model, "medium")
    if reply is None:
        raise RuntimeError(f"model generation failed: {receipt['status']}")
    policy = json.loads(reply["policy"])
    if not valid_policy(policy) or policy == NATIVE:
        raise ValueError(f"unexpected policy {policy!r}")
    write_json(folder/(label+"-policy.json"), {"policy":policy, "hypothesis":reply["hypothesis"],
               "model":model, "usage":receipt["usage"], "prompt":prompt})


def resources(binding):
    units = Counter((item["opcode"], tuple(item["operand_widths"]), item["bit_width"])
                    for item in binding["operator_instances"])
    memory = [(o["name"],o["implementation"],o["depth"],o["banks"],o["ports"],
               o["read_latency"],o["access_mode"]) for o in binding["memory_objects"]]
    return units, sorted(memory)


def frontend_hash(reports):
    work = reports/".lighthls"
    ir = (work/"top_output.ll").read_text()
    ir = ir.replace(f'directory: "{work.resolve()}"', 'directory: "<build>"')
    return hashlib.sha256(ir.encode()).hexdigest()


def evaluate(run, label, split, policy, name, compiler, protocol, deployed, arrays):
    folder = run/(label+"-"+split)/name
    folder.mkdir(parents=True)
    archive, choice = final_rtl(SINGLE, JOINT, name, "agent", deployed[name])
    inputs = SINGLE/"input"/name
    if hashfile(inputs/"kernel.cpp") != protocol["source_hashes"][name]["adapter"]:
        raise ValueError(f"frozen source mismatch: {name}")
    configuration = list(archive.parents[3].glob("*.cfg"))
    if len(configuration) > 1:
        raise ValueError(f"ambiguous frozen configuration: {name}")
    env = {k:v for k,v in os.environ.items() if not k.startswith("HI_EXPERIMENT_")}
    env["HI_HLS_LIB_PATH"] = str(BOARD_PATH)
    if policy != NATIVE:
        env["HI_EXPERIMENT_CHAIN_POLICY"] = json.dumps(policy)
    if choice == "policy":
        env["HI_EXPERIMENT_ORDER_WEIGHTS"] = json.dumps(protocol["order"])
    command = [str(compiler),str(inputs/"kernel.cpp"),"benchmark_main",*map(str,configuration),
               "--board", BOARD,"--freq","100MHz","--synthesis","disable","--output"]
    control = archive.parents[1]
    frozen_ir = frontend_hash(control)
    rejected_ir = []
    for attempt in range(6):
        work = folder if not attempt else folder/f"retry-{attempt}"
        work.mkdir(exist_ok=True)
        if launch([*command, str(work/"hls")], work, "compile.log", env=env):
            raise RuntimeError(f"HLS failed: {work}/compile.log")
        ir_sha = frontend_hash(work/"hls/reports")
        if ir_sha == frozen_ir:
            if attempt:
                (folder/"hls").rename(folder/"first-unmatched-hls")
                (folder/"hls").symlink_to(work/"hls", target_is_directory=True)
            break
        # Accept solely by frontend IR identity, before looking at QoR.
        rejected_ir.append(ir_sha)
    else:
        raise ValueError(f"{name}: could not reproduce frozen frontend IR")
    reports = folder/"hls/reports"
    rtl = reports/"rtl/top.v"
    rtl_sha = hashfile(rtl)
    same = rtl_sha == hashfile(archive)
    if policy == NATIVE and not same:
        raise ValueError(f"{name}: default RTL hash differs from pre-experiment deployment")
    current, memory = resources(read_json(reports/"binding/binding.json"))
    original, frozen_memory = resources(read_json(control/"binding/binding.json"))
    if memory != frozen_memory:
        raise ValueError(f"{name}: storage configuration differs")
    base = deployed[name]["agent"]["cycles"]
    reference = arrays[name]["agent"]
    if reference["rtl_sha256"] != hashfile(archive) or reference["cycles"] != base:
        raise ValueError("output array reference provenance mismatch")
    excess = current - original
    bounds = {str(k):v for k,v in sorted(excess.items())}
    row = {"base":base, "same_rtl":same, "rtl_sha256":rtl_sha,"ir_sha256":ir_sha,
           "config_sha256":hashfile(configuration[0]) if configuration else None,
           "extra_units":bounds, "excess_units":sum(excess.values()), "eligible":not excess}
    if rejected_ir:
        row["rejected_frontend_ir"] = rejected_ir
    result = simulate(inputs, folder, {"status":"compiled"})
    ref_arrays = reference["arrays"]
    if result["status"] != "valid" or result["checksum"] != arrays[name]["checksum"]:
        row.update(status=result["status"] if result["status"] != "valid" else "checksum_mismatch",
                   eligible=False, cycles=None)
    else:
        count = result["cycles"]
        if same and count != base:
            raise ValueError("identical RTL gave different cycles")
        # Frozen array hashes were measured against independent -O0 and -O1 C oracles.
        shapes = {key:v["dims"] for key,v in ref_arrays.items()}
        if same:
            hashes = {key:v["rtl_sha256"] for key,v in ref_arrays.items()}
        else:
            words = inspect_arrays(folder/"array_check", rtl, shapes, result["checksum"], count)
            hashes = {key:digest(values) for key,values in words.items()}
        correct = all(hashes[key] == v["native_sha256"] for key,v in ref_arrays.items())
        row.update(status="valid" if correct else "array_mismatch", cycles=count,
                   eligible=not excess and correct, output_sha256=hashes, checksum=result["checksum"])
    write_json(folder/"measurement.json", row)
    return name, row


def score(rows):
    if any(v["status"] != "valid" for v in rows.values()):
        return math.inf
    # A structural rejection uses the native schedule, independent of measured cycles.
    return geometric_mean(v["cycles"]/v["base"] if v["eligible"] else 1 for v in rows.values())


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=["request", "measure", "freeze"])
    cli.add_argument("--run", required=True, type=Path)
    cli.add_argument("--label", choices=["control", *ARMS, "frozen", "budget", "cuts"], default="first")
    cli.add_argument("--split", choices=["dev","holdout"], default="dev")
    cli.add_argument("--model", default="gpt-6.1-sol")
    cli.add_argument("--compiler", type=Path, default=COMPILER)
    cli.add_argument("--jobs", type=int, default=6)
    a = cli.parse_args()
    run = a.run.resolve()
    run.mkdir(parents=True, exist_ok=True)
    if a.action == "request":
        if a.label not in ARMS:
            cli.error("only first and feedback are model calls")
        return request(run, a.label, a.model)
    if a.action == "freeze":
        candidates = {k:read_json(run/(k+"-dev.json")) for k in ["control",*ARMS]}
        # In a tie prefer the unchanged compiler policy.
        winner = min(candidates, key=lambda k: score(candidates[k]["cases"]))
        novel = min(ARMS, key=lambda k: score(candidates[k]["cases"]))
        for k in ARMS:
            if candidates[k]["compiler_sha256"] != candidates["control"]["compiler_sha256"]:
                raise ValueError("candidate and control compiler hashes differ")
        # Report the best new hypothesis on holdout even when the deployment stays native.
        write_json(run/"frozen-policy.json", {"winner":winner, "novel":novel,
            "policy":candidates[novel]["policy"],
            "dev_geomeans":{k:score(v["cases"]) if math.isfinite(score(v["cases"])) else None
                            for k,v in candidates.items()},
            "dev_hashes":{k:hashfile(run/(k+"-dev.json")) for k in candidates}})
        return
    if a.split == "holdout" and a.label in ARMS:
        cli.error("compare model candidates only on development data")
    protocol = read_json(SINGLE/"protocol.json")
    if any(hashfile(BOARD_PATH/key) != h for key,h in protocol["board_sha256"].items()):
        raise ValueError("frozen board or timing library changed")
    if a.label == "control":
        policy = NATIVE
    elif a.label in ("budget", "cuts"):
        percent, selective, fanout = read_json(run/"frozen-policy.json")["policy"]
        policy = [percent, False, 0] if a.label == "budget" else [70, selective, fanout]
    else:
        policy = read_json(run/(a.label+"-policy.json"))["policy"]
    arrays = read_json(HERE/"paper_final_arrays_20261125.json")["cases"]
    deployed = read_json(JOINT/"results.json")["cases"]
    names = protocol[a.split]
    with ThreadPoolExecutor(max_workers=a.jobs) as pool:
        pairs = pool.map(lambda n:evaluate(run, a.label, a.split, policy, n, a.compiler.resolve(),
                                           protocol, deployed, arrays), names)
        rows = dict(pairs)
    write_json(run/(a.label+"-"+a.split+".json"), {"policy":policy,"cases":rows,
               "compiler_sha256":hashfile(a.compiler), "protocol_sha256":hashfile(SINGLE/"protocol.json")})
    print(a.label, a.split, score(rows), flush=True)


if __name__ == "__main__":
    main()

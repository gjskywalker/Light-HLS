"""Unbudgeted single-loop probes and non-nested loop-set validation."""
import argparse
import itertools
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.dont_write_bytecode = True
from compute_l4_chain_oracles import (
    BOARD_PATH,
    COMPILER,
    GROUPS,
    OUTPUT,
    PROTO,
    ROOT,
    RTL,
    RUN,
    STATIC,
    compile_ir,
    context,
    disk,
    frontend_hash,
    hashfile,
    read,
    require,
    save,
    setup,
    verify_rtl,
)
from paper_loop_flow import find_loops
from paper_order_flow import BOARD, launch


def nest_map(src, features):
    ast = json.loads(
        subprocess.check_output(["clang++", "-w", "-Xclang", "-ast-dump=json", "-fsyntax-only", src])
    )
    parents = {}

    def visit(node, ancestors):
        if node.get("kind") == "LabelStmt" and node.get("name") in features:
            label = node["name"]
            parents[label] = ancestors
            ancestors = ancestors + (label,)
        for child in node.get("inner", []):
            visit(child, ancestors)

    visit(ast, ())
    require(set(parents) == set(features), "AST enumeration differs")
    return parents


def candidate_sets(gains, parents):
    names = sorted(gains)

    def legal(ls):
        return all(not (set(parents[k]) & set(ls)) for k in ls)

    choices = [
        c for size in range(1, len(names) + 1) for c in itertools.combinations(names, size) if legal(c)
    ]
    if len(names) <= 5:
        return choices, len(choices)
    rank = lambda c: (-sum(gains[l] for l in c), len(c), c)
    selected = {(n,) for n in names}
    if legal(names):
        selected.add(tuple(names))
    prefix = ()
    for n in sorted(names, key=lambda l: (-gains[l], l)):
        if legal(prefix + (n,)):
            prefix = tuple(sorted(prefix + (n,)))
            selected.add(prefix)
    selected.update(sorted((c for c in choices if c not in selected), key=rank)[:32])
    return sorted(selected, key=lambda c: (len(c), c)), len(choices)


def evidence(work):
    sch = read(work / "hls/reports/scheduling/schedule.json")
    return sch["pipelines"]


def details(pipe):
    keys = (
        "trip_count",
        "achieved_ii",
        "limiting_factor",
        "recurrence_mii",
        "memory_mii",
        "memory_dependence_mii",
        "resource_mii",
        "pipeline_latency",
        "flattened_loop_count",
        "requested_ii",
    )
    d = {k: pipe[k] for k in keys}
    d["ii_min_bound"] = max(
        1, *(d[k] for k in ("recurrence_mii", "memory_mii", "memory_dependence_mii", "resource_mii"))
    )
    return d


def review(n, work, labels, probes, ir):
    pipes = evidence(work)
    summary = {p["loop"]: details(p) for p in pipes}
    row = dict(labels=labels, pipelines=summary, ir_sha256=ir, rtl_sha256=hashfile(work / RTL))
    if sorted(p["loop"] for p in pipes) != sorted(labels) or any(
        p["requested_ii"] != 1
        or p["trip_count"] != probes[p["loop"]]["trip_count"]
        or not 1 <= p["achieved_ii"] <= probes[p["loop"]]["achieved_ii"]
        for p in pipes
    ):
        return dict(row, status="directive_trip_ii_mismatch")
    sim = verify_rtl(n, work / RTL)
    return dict(row, **{k: v for k, v in sim.items() if k not in ("reference", "rtl_sha256")})


def same_config_ir(n, work, cfg, archive):
    ir = frontend_hash(work / "hls/reports")
    if archive and (archive / RTL).is_file():
        target = frontend_hash(archive / "hls/reports")
        if target == ir:
            return dict(status="compiled", ir_sha256=ir, rejected_ir=[])
        shutil.rmtree(work / "hls")
        check = compile_ir(n, work, cfg, {}, target)
        check["rejected_ir"].insert(0, ir)
        return check
    # Pipeline directives can change if-conversion. Freeze the first IR before examining QoR,
    # then compile again in a clean output tree with identical inputs and working directory.
    shutil.rmtree(work / "hls")
    return compile_ir(n, work, cfg, {}, ir)


def program(n):
    dest = RUN / "l3" / n
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / "result.json"
    prior = {}
    cached = {}
    c = context(n)
    if out.exists():
        cached = read(out)
        require(
            cached["source_sha256"] == c["adapter"]
            and all(
                cached["baselines"][arm]["rtl_sha256"] == hashfile(directory / RTL)
                and cached["baselines"][arm]["output_sha256"] == c["arrays"]
                and cached["baselines"][arm]["ir_sha256"] == frontend_hash(directory / "hls/reports")
                for arm, directory in [
                    ("native", c["native"]),
                    ("manual_joint", c["manual"]),
                    ("agent_joint", c["frozen"]),
                ]
            ),
            "stale loop-oracle checkpoint: " + n,
        )
        prior = {k: p for k, p in cached["probes"].items() if p["status"] == "ir_mismatch"}
        needs_exit = any(v["status"] == "rejected" for v in cached["probes"].values())
        if not needs_exit and (not prior or cached.get("prior_ir_mismatch")):
            return cached
    root = c["native"].parents[1]
    labeled = c["native"] / "hls/reports/.lighthls/tmp_loopLabeled.cc"
    features = find_loops(labeled)
    parents = nest_map(labeled, features)
    states = read(c["native"] / "result.json")
    baselines = {}
    for arm, folder in [("native", c["native"]), ("manual_joint", c["manual"]), ("agent_joint", c["frozen"])]:
        sim = verify_rtl(n, folder / RTL)
        require(
            sim["status"] == "valid" and sim["cycles"] == c["baseline"][arm],
            "invalid incumbent " + n + "/" + arm,
        )
        baselines[arm] = dict(
            cycles=sim["cycles"],
            rtl_sha256=sim["rtl_sha256"],
            output_sha256=sim["output_sha256"],
            ir_sha256=frontend_hash(folder / "hls/reports"),
            pipelines={p["loop"]: details(p) for p in evidence(folder)},
        )
    probes = {}
    candidates = []
    for label in sorted(features, key=lambda k: features[k]["offset"]):
        disk()
        previous = cached.get("probes", {}).get(label)
        if previous and previous["status"] not in ("rejected", "ir_mismatch"):
            probes[label] = previous
            candidates.extend(r for r in cached["candidates"] if r["labels"] == [label])
            continue
        with tempfile.TemporaryDirectory(dir=dest) as temp:
            work = Path(temp)
            cfg = work / "pipeline.cfg"
            cfg.write_text(f"loop_pipeline label={label} II=1\n")
            row = dict(
                features=features[label],
                ancestors=parents[label],
                gain_estimate=0,
                trip_count=None,
                achieved_ii=None,
                limiting_factor=None,
                ii_min_bound=None,
            )
            probes[label] = row
            timeout = 180
            code = launch(
                [
                    COMPILER,
                    c["source"],
                    "benchmark_main",
                    cfg,
                    "--board",
                    BOARD,
                    "--freq",
                    "100MHz",
                    "--synthesis",
                    "disable",
                    "--output",
                    work / "hls",
                ],
                work,
                "compile.log",
                env=dict(os.environ, HI_HLS_LIB_PATH=str(BOARD_PATH)),
                timeout=timeout,
            )
            row["compiler_exit"] = code
            if code:
                log = (work / "compile.log").read_text(errors="replace")
                errors = [
                    s
                    for s in log.splitlines()
                    if any(
                        key in s
                        for key in ("backend error", "Assertion ", "LLVM ERROR", "munmap_chunk", "bad_alloc")
                    )
                ]
                row["diagnostic"] = re.sub(
                    r"\x1b\[[0-9;]*m", "", (errors[-1] if errors else log[-420:])[-640:]
                )
                row.update(
                    status="compiler_timeout"
                    if code == 124
                    else "compiler_failed"
                    if code < 0
                    else "compiler_rejected",
                    timeout_seconds=timeout,
                )
                logs = dest / "diagnostics"
                logs.mkdir(exist_ok=True)
                shutil.copyfile(work / "compile.log", logs / (label + ".log"))
                row["log_sha256"] = hashfile(logs / (label + ".log"))
                continue
            check = same_config_ir(n, work, work / "pipeline.cfg", root / "probes" / n / label)
            row.update(ir_sha256=check.get("ir_sha256"), rejected_ir=check.get("rejected_ir", []))
            if check["status"] != "compiled":
                row.update(status=check["status"], gain_estimate=0)
                continue
            pipes = evidence(work)
            if len(pipes) == 1 and pipes[0]["loop"] == label:
                row.update(details(pipes[0]))
                # Recompute the frozen predictor on the accepted IR (after any identity retry).
                p = pipes[0]
                block = re.sub(r"[^a-zA-Z0-9_]", "_", p["ir_loop"].split("-", 1)[-1])
                if block in states["states"] and p["flattened_loop_count"] == 1:
                    gain = states["states"][block] * p["trip_count"] - (
                        (p["trip_count"] - 1) * p["achieved_ii"] + p["pipeline_latency"] + 2
                    )
                    row.update(status="compiled", gain_estimate=gain, block=block)
                else:
                    row.update(status="unmatched_loop_boundary", gain_estimate=0)
            else:
                row.update(status="directive_not_realized", gain_estimate=0)
            if row["gain_estimate"] > 0:
                candidates.append(review(n, work, [label], probes, row["ir_sha256"]))
    gains = {k: p["gain_estimate"] for k, p in probes.items() if p["gain_estimate"] > 0}
    combos, total = candidate_sets(gains, parents)
    for labels in combos:
        if len(labels) == 1:
            continue
        disk()
        with tempfile.TemporaryDirectory(dir=dest) as temp:
            work = Path(temp)
            cfg = work / "joint.cfg"
            cfg.write_text("".join(f"loop_pipeline label={l} II=1\n" for l in labels))
            replay = next(
                (
                    b
                    for b in (c["manual"], c["frozen"])
                    if sorted(p["loop"] for p in evidence(b)) == list(labels)
                ),
                None,
            )
            # First compile new combinations without an IR prior. Independently replay the same configuration.
            code = launch(
                [
                    COMPILER,
                    c["source"],
                    "benchmark_main",
                    cfg,
                    "--board",
                    BOARD,
                    "--freq",
                    "100MHz",
                    "--synthesis",
                    "disable",
                    "--output",
                    work / "hls",
                ],
                work,
                "compile.log",
                env=dict(os.environ, HI_HLS_LIB_PATH=str(BOARD_PATH)),
            )
            if code:
                candidates.append(
                    dict(
                        labels=labels,
                        status="compiler_rejected",
                        exit=code,
                        diagnostic=(work / "compile.log").read_text(errors="replace")[-500:],
                    )
                )
                continue
            check = same_config_ir(n, work, cfg, replay)
            if check["status"] == "compiled":
                row = review(n, work, labels, probes, check["ir_sha256"])
                row["rejected_ir"] = check["rejected_ir"]
                candidates.append(row)
            else:
                candidates.append(dict(check, labels=labels))
    require(len(combos) == len(candidates), "joint enumeration incomplete")
    verified = [r for r in candidates if r["status"] == "valid"]

    def baseline(arm):
        b = baselines[arm]
        return dict(b, labels=sorted(b["pipelines"]), source=arm)

    best_loop = min(
        [baseline("native"), *(dict(r, source="loop_search") for r in verified)], key=lambda r: r["cycles"]
    )
    best = min([best_loop, baseline("manual_joint"), baseline("agent_joint")], key=lambda r: r["cycles"])
    row = dict(
        **{k + "_cycles": b["cycles"] for k, b in baselines.items()},
        baselines=baselines,
        probes=probes,
        candidates=candidates,
        k_positive=len(gains),
        legal_nonempty_sets=total,
        searched_sets=len(combos),
        all_legal_sets_tested=total == len(combos),
        loop_only_cycles=best_loop["cycles"],
        exhaustive_loop_oracle_cycles=best_loop["cycles"],
        joint_incumbent_oracle_cycles=best["cycles"],
        joint_incumbent_source=best["source"],
        selected_source=best_loop["source"],
        selected_labels=best_loop["labels"],
        selected_ii={k: v["achieved_ii"] for k, v in best_loop["pipelines"].items()},
        source_sha256=c["adapter"],
        probe_status_counts=dict(Counter(p["status"] for p in probes.values())),
    )
    history = cached.get("prior_ir_mismatch", prior)
    if history:
        row["prior_ir_mismatch"] = history
    save(out, row)
    print(n, len(probes), len(combos), best_loop["cycles"], flush=True)
    return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=6)
    args = parser.parse_args()
    setup()
    names = sum(GROUPS.values(), [])
    with ThreadPoolExecutor(args.jobs) as pool:
        rows = dict(zip(names, pool.map(program, names)))
    groups = {}
    for group, ns in GROUPS.items():
        d = math.fsum(
            math.log(rows[n]["native_cycles"] / rows[n]["exhaustive_loop_oracle_cycles"]) for n in ns
        )
        joint = math.fsum(
            math.log(rows[n]["native_cycles"] / rows[n]["joint_incumbent_oracle_cycles"]) for n in ns
        )
        metrics = {}
        for arm in ("manual_joint", "agent_joint"):
            gain = math.fsum(math.log(rows[n]["native_cycles"] / rows[n][arm + "_cycles"]) for n in ns)
            metrics[arm] = dict(
                log_gain=gain,
                hcr_percent=100 * gain / d if d else None,
                joint_incumbent_hcr_percent=100 * gain / joint if joint else None,
            )
        groups[group] = dict(
            programs=len(ns), program_ids=ns, log_headroom=d, joint_incumbent_log_headroom=joint, **metrics
        )
    save(
        OUTPUT / "l3_loop_oracles_20261203.json",
        dict(
            cases=rows,
            splits=groups,
            compiler_sha256=STATIC["compiler_sha256"],
            library_sha256=PROTO["board_sha256"],
            oracle="min of validated native and all tested positive loop combinations; separate envelope includes frozen joint incumbents",
            ii_min_bound="max(1, recurrence_mii, memory_mii, memory_dependence_mii, resource_mii); scheduler model lower bound",
        ),
    )


if __name__ == "__main__":
    main()

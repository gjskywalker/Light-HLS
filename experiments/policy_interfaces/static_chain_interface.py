"""Light-weight HLS Backend L4 chaining interface and full-array acceptance."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import sys
import tempfile
import time
from functools import lru_cache
from subprocess import TimeoutExpired

sys.dont_write_bytecode = True
if __package__:
    from .policy_sandbox import HERE, RUN, digest_text, graph_arguments, graph_only, infer, setup, space
else:
    from policy_sandbox import HERE, RUN, digest_text, graph_arguments, graph_only, infer, setup, space

sys.path.insert(0, str(HERE.parent / "oracles_and_physical"))
import compute_l4_chain_oracles as oracle

GRID = oracle.read(HERE.parent / "oracles_and_physical/l4_chain_oracles_20261203.json")
CASES = list(GRID["cases"])
GREEDY = '''def greedy_chains(graph, percent, selective, fanout, mac=False):
    budget = graph["clock_period_ns"] * (percent / 100.0)
    path = {}
    selected = set()
    for n in graph["nodes"]:
        limit = budget
        if (mac and n["opcode"] == "add" and n["bit_width"] <= 16 and
            any(graph["nodes"][p]["opcode"] == "mul" for p in n["operands"])):
            limit = 9.0
        delay = n["delay_ns"] if n["known_delay"] else limit
        inputs = n["operands"]
        longest = max((path.get(p, 0) for p in inputs), default=0)
        if longest + delay > limit:
            longest = 0
            for p in inputs:
                if selective and path.get(p, 0) + delay <= limit:
                    longest = max(longest, path.get(p, 0))
                else:
                    selected.discard(p)
                    path[p] = 0
        cut_fanout = fanout and n["is_arithmetic"] and n["num_uses"] > fanout
        if not cut_fanout and n["admissible"] and longest + delay <= limit:
            selected.add(n["id"])
            path[n["id"]] = longest + delay
    return {"combinational_ids": sorted(selected), "exit_budget_ns": budget}
'''


def greedy(percent, selective, fanout=0):
    return GREEDY + f"\ndef select_chaining(graph):\n    return greedy_chains(graph, {percent}, {selective}, {fanout})\n"


DEFAULT = greedy(70, False)
FROZEN = greedy(85, True)
NULL = 'def select_chaining(graph):\n    return {"combinational_ids": []}\n'
WIDTH_RULE = GREEDY + '''
def select_chaining(graph):
    native = greedy_chains(graph, 70, False, 0)
    fused = greedy_chains(graph, 70, False, 0, mac=True)
    # A local fusion may push the next operation across its budget. Keep the
    # original boundaries if accommodating the MAC registers another operator.
    if set(native["combinational_ids"]) <= set(fused["combinational_ids"]):
        return fused
    return native
'''
RULES = dict(default=DEFAULT, frozen=FROZEN, null=NULL, width=WIDTH_RULE)


def initialize():
    setup()
    compiler_hash()
    oracle.RUN = RUN / "static"
    oracle.disk = space
    for name in list(os.environ):
        if name.startswith("HI_EXPERIMENT_"):
            del os.environ[name]
    if any(oracle.hashfile(oracle.BOARD_PATH / k) != h for k, h in GRID["board_hashes"].items()):
        raise ValueError("board model differs from WP-1C")


@lru_cache(maxsize=1)
def compiler_hash():
    return oracle.hashfile(oracle.COMPILER)


def compile_case(n, work, graphfile, decision=None, expected_graph=None):
    c = oracle.context(n)
    settings = dict(c["settings"], HI_EXPERIMENT_CHAIN_GRAPH=str(graphfile))
    if decision is not None:
        settings["HI_EXPERIMENT_CHAIN_DECISIONS"] = str(decision)
    # Even a rejection can belong to a different frontend block order.
    # Decide retries exclusively on the pre-scheduling hash.
    missed, other_graphs, pregraph_crashes = [], [], []
    for attempt in range(32):
        # The historical allocator-sensitive frontend can repeat the same IR
        # for one output path. Isolate attempts and vary the path length.
        trial = work / ("ir" + "x" * attempt)
        trial.mkdir()
        graphfile.unlink(missing_ok=True)
        row = oracle.compile_ir(n, trial, c["cfg"], settings, c["ir"], attempts=1)
        if row.get("exit", 0) < 0:
            # The graph is flushed before the backend reads the decision.
            # Keep the signal and complete log even for a successful retry.
            logdir = RUN / "diagnostics"
            logdir.mkdir(exist_ok=True)
            log = Path(tempfile.mkdtemp(prefix="compiler-signal-", dir=logdir)) / "compile.log"
            shutil.copyfile(trial / "compile.log", log)
            crash = dict(signal=-row["exit"], log=str(log.relative_to(oracle.ROOT)))
            if not graphfile.exists() and len(pregraph_crashes) < 2:
                pregraph_crashes.append(crash)
                continue
            row.update(status="compiler_crash", crash=crash, pregraph_crashes=pregraph_crashes)
            return row, trial
        if expected_graph is not None and graphfile.exists() and oracle.read(graphfile) != expected_graph:
            other_graphs.append(oracle.hashfile(graphfile))
            continue
        if row["status"] == "compiler_rejected":
            reports = trial / "hls/reports"
            if not (reports / ".lighthls/top_output.ll").is_file():
                row.update(rejected_ir=missed, rejected_graphs=other_graphs, pregraph_crashes=pregraph_crashes)
                return row, trial
            actual = oracle.frontend_hash(reports)
            if actual != c["ir"]:
                missed.append(actual)
                continue
        if row["status"] != "ir_mismatch":
            row["rejected_ir"] = missed + row.get("rejected_ir", [])
            row["rejected_graphs"] = other_graphs
            row["pregraph_crashes"] = pregraph_crashes
            return row, trial
        missed.extend(row["rejected_ir"])
    return dict(status="ir_mismatch", expected_ir_sha256=c["ir"], rejected_ir=missed,
                rejected_graphs=other_graphs, pregraph_crashes=pregraph_crashes), trial


def export_graph(n, dest):
    with tempfile.TemporaryDirectory(dir=dest) as tmp:
        file = Path(tmp) / "chain_graph.json"
        row, trial = compile_case(n, Path(tmp), file)
        if row["status"] != "compiled" or oracle.hashfile(trial / oracle.RTL) != oracle.context(n)["rtl"]:
            raise ValueError(f"graph export altered frozen input or RTL: {row}")
        graph = oracle.read(file)
        os.replace(file, dest / "chain_graph.json")
        oracle.save(dest / "export.json", row)
        return graph


def evaluate(n, graph, source, dest):
    space()
    dest.mkdir(parents=True, exist_ok=True)
    start = time.monotonic()
    row = dict(policy_sha256=digest_text(source), status="policy_rejected")
    c = oracle.context(n)
    stage = "policy_rejected"
    try:
        decisions = infer(source, "select_chaining", graph)
        stage = "evaluation_failed"
        file = dest / "decisions.json"
        oracle.save(file, decisions)
        row.update(decisions_sha256=oracle.hashfile(file), inference_s=round(time.monotonic()-start, 4))
        with tempfile.TemporaryDirectory(dir=dest) as tmp:
            work = Path(tmp)
            emitted = work / "chain_graph.json"
            compiled, trial = compile_case(n, work, emitted, file, graph)
            row.update(compiled)
            if row["status"] == "compiled":
                if oracle.read(emitted) != graph:
                    raise ValueError("input and import-time chain graph differ")
                rtl = trial / oracle.RTL
                sha = oracle.hashfile(rtl)
                counts, storage = oracle.resources(oracle.read(rtl.parents[1] / "binding/binding.json"))
                ref, refmem = oracle.binding(n)
                excess = counts - ref
                row.update(rtl_sha256=sha, storage_equal=storage == refmem,
                           operator_counts=[dict(opcode=k[0], operand_widths=k[1], bit_width=k[2],
                                                 used=counts[k], cap=ref[k]) for k in sorted(counts.keys() | ref.keys())],
                           extra_units=[dict(opcode=k[0], operand_widths=k[1], bit_width=k[2], excess=v)
                                        for k, v in sorted(excess.items())],
                           outside_grid=all(sha != p.get("rtl_sha256") for p in GRID["cases"][n]["points"]))
                sim = oracle.verify_rtl(n, rtl)
                row.update(simulation=sim, status=sim["status"])
                if sim["status"] == "valid":
                    row["cycles"] = sim["cycles"]
                    row["status"] = "valid" if storage == refmem and not excess else "cap_fallback"
            row["deployed_cycles"] = row["cycles"] if row["status"] == "valid" else c["baseline"]["agent_joint"]
    except (ValueError, OSError, RuntimeError, TypeError, KeyError, TimeoutError, TimeoutExpired) as exc:
        row.update(status=stage, error=str(exc))
    for field in ("diagnostic", "error"):
        if field in row:
            message = row[field].replace(str(oracle.ROOT) + "/", "")
            row[field] = re.sub(r"^.*?backend error (?=\[)", "Light-weight HLS Backend ", message)
    row["elapsed_s"] = round(time.monotonic()-start, 3)
    oracle.save(dest / "result.json", row)
    return row


def negative_tests(n, graph, dest):
    nodes = graph["nodes"]
    cases = {"out_of_range": ({"combinational_ids": [len(nodes)]}, "outside ordinary"),
             "non_integer": ({"combinational_ids": [0.5]}, "outside ordinary"),
             "bad_budget": ({"combinational_ids": [], "exit_budget_ns": 9.6}, "exit_budget_ns")}
    inadmissible = next((x["id"] for x in nodes if not x["admissible"]), None)
    if inadmissible is not None:
        cases["inadmissible"] = ({"combinational_ids": [inadmissible]}, "inadmissible")
    allowed = [x["id"] for x in nodes if x["admissible"]]
    @lru_cache(None)
    def delay(i):
        x = nodes[i]
        return 0 if not x["admissible"] else x["delay_ns"] + max((delay(p) for p in x["operands"]), default=0)
    if any(delay(i) > 9.5 for i in allowed):
        cases["overlong_path"] = ({"combinational_ids": allowed}, "exceeds 9.5")
    rows = {}
    for label, (decision, expected) in cases.items():
        row = evaluate(n, graph, "def select_chaining(graph):\n    return " + repr(decision), dest / label)
        diagnostic = row.get("diagnostic", "")
        rows[label] = dict(diagnostic=diagnostic, status=row["status"],
                           rejected=row["status"] == "compiler_rejected" and "EXPERIMENT_CHAIN_DECISIONS" in diagnostic
                           and expected in diagnostic)
    return rows


def grid_case(n, dest):
    """Compile each different effective decision once. Only the exit recheck
    observes exit_budget_ns, and it skips unselected exit expressions."""
    graph = export_graph(n, dest)
    points = GRID["grid"]
    batch = GREEDY + "\ndef select_chaining(graph):\n    return [greedy_chains(graph, *p) for p in " + repr(points) + "]"
    outputs = infer(batch, "select_chaining", graph)
    exits = {v["id"] for v in graph["nodes"] if v["exit_expression"]}
    refs = {tuple(v["params"]): v for v in GRID["cases"][n]["points"]}
    signatures, groups, checks = {}, [], []
    for p, decision in zip(points, outputs):
        ids = tuple(decision["combinational_ids"])
        key = (ids, decision["exit_budget_ns"] if exits.intersection(ids) else None)
        if key not in signatures:
            index = len(groups)
            signatures[key] = index
            folder = dest / f"group-{index}"
            result = evaluate(n, graph, greedy(*p), folder)
            if oracle.read(folder / "decisions.json") != decision:
                raise ValueError("batched and standalone decisions differ")
            groups.append(dict(representative=p, status=result["status"], rtl_sha256=result.get("rtl_sha256"),
                               cycles=result.get("cycles"), decisions_sha256=result["decisions_sha256"]))
        index = signatures[key]
        ref, group = refs[tuple(p)], groups[index]
        matches = (group["rtl_sha256"] == ref["rtl_sha256"] and group["cycles"] == ref["cycles"]
                   and group["status"] == ref["status"])
        checks.append(dict(params=p, group=index, matches=matches))
    receipt = dict(compiler_sha256=compiler_hash(), groups=groups, points=checks, matches=sum(p["matches"] for p in checks))
    oracle.save(dest / "case.json", receipt)
    print(n, receipt["matches"], "/", len(points), flush=True)
    return receipt


def case(n, policies, dest, negatives):
    reference = GRID["cases"][n]
    c = oracle.context(n)
    if (c["ir"] != reference["frozen_ir_sha256"] or c["settings"] != reference["settings"]
            or c["arrays"] != reference["golden_sha256"] or c["adapter"] != reference["source_sha256"]
            or (oracle.hashfile(c["cfg"]) if c["cfg"] else None) != reference["config_sha256"]):
        raise ValueError("frozen WP-1C context changed")
    graph = export_graph(n, dest)
    row = dict(compiler_sha256=compiler_hash(), nodes=len(graph["nodes"]), graph_sha256=oracle.hashfile(dest / "chain_graph.json"),
               ir_sha256=reference["frozen_ir_sha256"], baseline_cycles=reference["agent_joint_cycles"],
               checked_words=sum(map(len, c["words"].values())), golden_sha256=c["arrays"],
               policies={})
    for label, source in policies.items():
        res = evaluate(n, graph, source, dest / label)
        if label in ("default", "frozen"):
            params = [70, False, 0] if label == "default" else [85, True, 0]
            old = next(p for p in reference["points"] if p["params"] == params)
            res.update(reference_rtl_sha256=old["rtl_sha256"], byte_identical=res.get("rtl_sha256")==old["rtl_sha256"],
                       reference_gate=old["status"], reference_cycles=old["cycles"])
        row["policies"][label] = res
    if negatives:
        row["negative"] = negative_tests(n, graph, dest / "negative")
    oracle.save(dest / "case.json", row)
    print(n, [(k, v["status"]) for k, v in row["policies"].items()], flush=True)
    return row


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--program", nargs="+", choices=CASES, default=CASES)
    p.add_argument("--policy", type=Path, help="Python source defining select_chaining(graph)")
    p.add_argument("--jobs", type=int, default=8)
    p.add_argument("--grid", action="store_true", help="verify the full frozen 130-point grid")
    graph_arguments(p)
    args = p.parse_args()
    if graph_only(p, args, "select_chaining"):
        return 0
    initialize()
    if args.grid and args.policy:
        p.error("--grid and --policy are mutually exclusive")
    rules = {"custom": args.policy.read_text()} if args.policy else RULES
    out = RUN / "static" / ("custom-"+digest_text(rules["custom"]) if args.policy else "acceptance")
    if args.grid:
        out = RUN / "static/grid"
    def run(n):
        dest = out / n
        dest.mkdir(parents=True, exist_ok=True)
        with (dest / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            return grid_case(n, dest) if args.grid else case(n, rules, dest, not args.policy)
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        rows = list(pool.map(run, args.program))
    oracle.save(out / "results.json", dict(zip(args.program, rows)))
    if args.grid:
        return int(any(r["matches"] != len(GRID["grid"]) for r in rows))
    return int(any(v["status"] not in ("valid", "cap_fallback") or v.get("byte_identical") is False
                   for row in rows for v in row["policies"].values()) or
               any(not t["rejected"] for row in rows for t in row.get("negative", {}).values())
               or (not args.policy and any(r["policies"]["width"]["status"] != "valid" or
                        r["policies"]["null"]["deployed_cycles"] < r["baseline_cycles"] for r in rows))
               or (args.policy is not None and any(r["policies"]["custom"]["status"] != "valid" for r in rows)))


if __name__ == "__main__":
    sys.exit(main())

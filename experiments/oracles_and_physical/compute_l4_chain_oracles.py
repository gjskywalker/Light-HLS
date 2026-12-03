"""WP1C fixed-frontend chain grid and shared experiment inputs."""
import argparse
import fcntl
import itertools
import json
import math
import os
import re
import resource
import shutil
import statistics
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OPS = HERE.parent / "operator_scheduling"
sys.path.insert(0, str(OPS))
sys.dont_write_bytecode = True
from chain_search import BOARD, BOARD_PATH, COMPILER, JOINT, SINGLE, frontend_hash, resources
from paper_final_arrays import digest
from paper_order_flow import hashfile, launch
from paper_physical_final_route import final_rtl

RUN_ROOT = ROOT / "runs/wp1c_physical_oracles_20261203"
replay = os.environ.get("WP1C_REPLAY", "")
if replay and not re.fullmatch(r"replay-[a-zA-Z0-9_-]+", replay):
    raise ValueError("WP1C_REPLAY must be a single replay-* directory name")
RUN = RUN_ROOT / replay
OUTPUT = RUN / "exports" if replay else HERE
CHAIN = ROOT / "runs/chain_search_20261128"
RTL = Path("hls/reports/rtl/top.v")
DEFAULT = (70, False, 0)


def read(path):
    return json.loads(path.read_text())


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as stream:
        json.dump(data, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        stream.write("\n")
    os.chmod(stream.name, 0o644)
    os.replace(stream.name, path)


def disk():
    free = shutil.disk_usage("/").free
    if free < 18 * 2**30:
        raise RuntimeError(f"root reserve reached {free} bytes")
    return free


STATIC = read(HERE.parent / "static_holdout/static_holdout_20261203.json")
SRUN = ROOT / STATIC["run"]
PROTO = read(SINGLE / "protocol.json")
VBASE = read(SINGLE / "results.json")["cases"]
VJOINT = read(JOINT / "results.json")["cases"]
ARRAYS = read(OPS / "paper_final_arrays_20261125.json")["cases"]
GROUPS = {"dev": PROTO["dev"], "vericert_eval": PROTO["holdout"], "static_true_holdout": STATIC["selected"]}


def setup():
    disk()
    (RUN / "tmp").mkdir(parents=True, exist_ok=True)
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.environ["TMPDIR"] = str(RUN / "tmp")
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    for key in list(os.environ):
        if key.startswith("HI_EXPERIMENT_") or key in (
            "LM_LICENSE_FILE",
            "XILINXD_LICENSE_FILE",
            "GRB_LICENSE_FILE",
        ):
            os.environ.pop(key)
    if hashfile(COMPILER) != STATIC["compiler_sha256"] or any(
        hashfile(BOARD_PATH / k) != h for k, h in PROTO["board_sha256"].items()
    ):
        raise ValueError("accepted compiler/library hash mismatch")


def require(ok, msg):
    if not ok:
        raise ValueError(msg)


@lru_cache(maxsize=None)
def context(n):
    static = n in STATIC["selected"]
    base = SRUN if static else SINGLE
    source = base / "input" / n / "kernel.cpp"
    native = base / "native" / n
    if static:
        row = STATIC["candidates"][n]
        light = row["light"]
        agent = light["agent_joint"]
        folder = base / agent["folder"]
        choice = agent["selection"]["choice"]
        manifest = read(HERE.parent / "static_holdout/kernels/manifest.json")
        shapes = manifest["kernels"][n]["output_shapes"]
        stream = iter((source.parent / "O0.words").read_text().splitlines())
        words = {k: list(itertools.islice(stream, math.prod(s))) for k, s in shapes.items()}
        require(list(stream) == [row["checksum"]], "unexpected trailing C words")
        expected = {k: v["sha256"] for k, v in row["oracle"].items()}
        adapter = row["adapter_sha256"]
        checksum = row["checksum"]
        baseline = {k: light[k]["cycles"] for k in ("native", "manual_joint", "agent_joint")}
        manual = base / light["manual_joint"]["folder"]
        settings = {}
        if choice in ("mixed", "policy"):
            settings["HI_EXPERIMENT_ORDER_WEIGHTS"] = json.dumps(PROTO["order"])
            if choice == "mixed":
                settings["HI_EXPERIMENT_ORDER_BLOCKS"] = json.dumps(
                    agent["selection"]["ordinary"]["selected_blocks"]
                )
        rhash = agent["rtl_sha256"]
    else:
        row = ARRAYS[n]
        agent = row["agent"]
        rtl, choice = final_rtl(SINGLE, JOINT, n, "agent", VJOINT[n])
        folder = rtl.parents[3]
        manual = final_rtl(SINGLE, JOINT, n, "manual", VJOINT[n])[0].parents[3]
        adapter = PROTO["source_hashes"][n]["adapter"]
        checksum = row["checksum"]
        shapes = {k: v["dims"] for k, v in agent["arrays"].items()}
        expected = {k: v["native_sha256"] for k, v in agent["arrays"].items()}
        words = {}
        golden = ROOT / "runs/paper_final_arrays_20261125" / n
        for key in shapes:
            buf = (golden / (key + ".bin")).read_bytes()
            words[key] = [f"{int.from_bytes(buf[i:i+4], sys.byteorder):08x}" for i in range(0, len(buf), 4)]
        baseline = {
            "native": VBASE[n]["native"]["cycles"],
            "manual_joint": row["manual"]["cycles"],
            "agent_joint": agent["cycles"],
        }
        settings = {"HI_EXPERIMENT_ORDER_WEIGHTS": json.dumps(PROTO["order"])} if choice == "policy" else {}
        rhash = agent["rtl_sha256"]
    require(
        hashfile(source) == adapter and hashfile(folder / RTL) == rhash, f"{n} frozen source/RTL mismatch"
    )
    require(
        all(len(words[k]) == math.prod(s) and digest(words[k]) == expected[k] for k, s in shapes.items()),
        f"{n} golden array mismatch",
    )
    cfgs = list(folder.glob("*.cfg"))
    if static and choice == "joint":
        cfgs = [folder.with_suffix(".cfg")]
    require(len(cfgs) <= 1, f"ambiguous configuration {folder}")
    return dict(
        source=source,
        native=native,
        manual=manual,
        frozen=folder,
        cfg=next(iter(cfgs), None),
        settings=settings,
        ir=frontend_hash(folder / "hls/reports"),
        rtl=rhash,
        baseline=baseline,
        checksum=checksum,
        words=words,
        arrays=expected,
        adapter=adapter,
    )


def verify_rtl(n, rtl):
    """Run one four-state transaction per program/hash across both oracle drivers."""
    c = context(n)
    sha = hashfile(rtl)
    dest = RUN / "verified" / n / sha
    dest.mkdir(parents=True, exist_ok=True)
    result = dest / "result.json"
    identity = dict(rtl_sha256=sha, reference=c["arrays"], checksum=c["checksum"])
    with (dest / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if result.exists():
            rec = read(result)
            require(all(rec[k] == v for k, v in identity.items()), "stale simulation record")
            return rec
        disk()
        try:
            net = rtl.read_text()
            body = []
            for key, words in c["words"].items():
                symbol = "table_v" if key == "table" else key
                depth = len(words)
                require(
                    re.search(
                        r"reg \[31:0\] " + re.escape(symbol) + r"_storage \[0:" + str(depth - 1) + r"\];", net
                    ),
                    f"missing expected RAM {key}[{depth}]",
                )
                body += [
                    f'fd=$fopen("{key}.hex","w");',
                    f'for (i=0;i<{depth};i=i+1) $fdisplay(fd,"%08h",dut.{symbol}_storage[i]);',
                    "$fclose(fd);",
                ]
            tb = (c["source"].parent / "tb.v").read_text()
            require(
                tb.count("$finish;") == 1 and "ap_return!==" in tb.replace(" ", ""), "unexpected frozen TB"
            )
            tb = tb.replace("integer cycles=0;", "integer i,fd; integer cycles=0;")
            (dest / "tb.v").write_text(tb.replace("$finish;", "\n".join(body) + "\n$finish;"))
            for cmd, log in [
                (["iverilog", "-g2012", "-s", "tb", "-o", "sim", rtl, "tb.v"], "iverilog.log"),
                (["vvp", "sim"], "simulation.log"),
            ]:
                code = launch(cmd, dest, log, timeout=1200)
                require(
                    code == 0, f"{cmd[0]} exit {code}: " + (dest / log).read_text(errors="replace")[-300:]
                )
            hit = re.search(
                r"PASS cycles=(\d+) checksum=([0-9a-f]{8})", (dest / "simulation.log").read_text()
            )
            require(hit and hit[2] == c["checksum"], "four-state return mismatch")
            hashes = {}
            for key, expected in c["words"].items():
                actual = (dest / (key + ".hex")).read_text().splitlines()
                require(
                    actual == expected,
                    f"{key}: length {len(actual)}/{len(expected)}, differing words "
                    + str(sum(x != y for x, y in zip(actual, expected))),
                )
                hashes[key] = digest(actual)
            rec = dict(identity, status="valid", cycles=int(hit[1]), output_sha256=hashes)
            if sha == c["rtl"]:
                require(rec["cycles"] == c["baseline"]["agent_joint"], "frozen cycle mismatch")
        except Exception as exc:
            rec = dict(identity, status="validation_failed", error=str(exc))
        (dest / "sim").unlink(missing_ok=True)
        save(result, rec)
        return rec


def compile_ir(n, folder, cfg, settings, expected_ir, attempts=16):
    """Retry exclusively on IR identity, before reading binding, RTL or cycles."""
    c = context(n)
    env = dict(os.environ, HI_HLS_LIB_PATH=str(BOARD_PATH), **settings)
    rejected = []
    cmd = [
        COMPILER,
        c["source"],
        "benchmark_main",
        *([cfg] if cfg else []),
        "--board",
        BOARD,
        "--freq",
        "100MHz",
        "--synthesis",
        "disable",
        "--output",
        folder / "hls",
    ]
    for i in range(attempts):
        disk()
        code = launch(cmd, folder, "compile.log", env=env, timeout=240)
        if code:
            log = (folder / "compile.log").read_text(errors="replace")
            errors = [
                s for s in log.splitlines() if "backend error" in s or "Assertion " in s or "LLVM ERROR" in s
            ]
            return dict(
                status="compiler_rejected",
                exit=code,
                diagnostic=(errors[-1] if errors else log[-450:])[-650:],
                rejected_ir=rejected,
            )
        ir = frontend_hash(folder / "hls/reports")
        if ir == expected_ir:
            return dict(status="compiled", ir_sha256=ir, rejected_ir=rejected)
        rejected.append(ir)
        shutil.rmtree(folder / "hls")
    return dict(status="ir_mismatch", expected_ir_sha256=expected_ir, rejected_ir=rejected)


def grid():
    coarse = itertools.product(range(55, 96, 5), (False, True), (0, 1, 2, 4, 8))
    line = itertools.product(range(70, 96), (False, True), (0,))
    return sorted(set(coarse) | set(line), key=simplicity)


def simplicity(p):
    return (p != DEFAULT, int(p[1]) + int(p[2] != 0), p[1], p[2], abs(p[0] - 70), p[0])


@lru_cache(maxsize=None)
def binding(n):
    return resources(read(context(n)["frozen"] / "hls/reports/binding/binding.json"))


def point(task):
    n, p = task
    c = context(n)
    name = f"{p[0]}-{int(p[1])}-{p[2]}"
    dest = RUN / "l4" / n
    dest.mkdir(parents=True, exist_ok=True)
    out = dest / (name + ".json")
    if out.exists():
        old = read(out)
        require(tuple(old["params"]) == p and old.get("ir_sha256", c["ir"]) == c["ir"], "stale grid result")
        if old["status"] in ("valid", "cap_fallback"):
            proof = read(RUN / "verified" / n / old["rtl_sha256"] / "result.json")
            require(
                proof["reference"] == c["arrays"]
                and proof["cycles"] == old["cycles"]
                and proof["status"] == "valid"
                and old["storage_equal"],
                "grid verification receipt mismatch",
            )
        return n, old
    row = dict(params=p)
    try:
        with tempfile.TemporaryDirectory(prefix=name + "-", dir=dest) as tmp:
            work = Path(tmp)
            settings = dict(c["settings"], HI_EXPERIMENT_CHAIN_POLICY=json.dumps(p))
            row.update(compile_ir(n, work, c["cfg"], settings, c["ir"]))
            if row["status"] == "compiled":
                rtl = work / RTL
                row["rtl_sha256"] = hashfile(rtl)
                counts, mem = resources(read(rtl.parents[1] / "binding/binding.json"))
                ref, refmem = binding(n)
                excess = counts - ref
                row.update(
                    storage_equal=mem == refmem,
                    excess_units=sum(excess.values()),
                    extra_units={str(k): v for k, v in sorted(excess.items())},
                )
                require(mem == refmem, "storage binding differs")
                if p == DEFAULT:
                    require(row["rtl_sha256"] == c["rtl"], "default netlist differs from frozen agent")
                sim = verify_rtl(n, rtl)
                require(sim["status"] == "valid", sim.get("error", "simulation failure"))
                row.update(
                    status="cap_fallback" if excess else "valid",
                    cycles=sim["cycles"],
                    deployed_cycles=c["baseline"]["agent_joint"] if excess else sim["cycles"],
                )
    except Exception as exc:
        row.update(status="invalid", error=str(exc))
    save(out, row)
    return n, row


def aggregate(rows, points):
    data = {}
    records = {}
    for n, items in rows.items():
        c = context(n)
        valid = {
            tuple(x["params"]): x["deployed_cycles"]
            for x in items
            if x["status"] in ("valid", "cap_fallback")
        }
        records[n] = valid
        shas = {r["rtl_sha256"] for r in items if "rtl_sha256" in r}
        witnesses = {}
        for h in sorted(shas):
            f = RUN / "verified" / n / h / "result.json"
            if f.exists():
                sim = read(f)
                witnesses[h] = {k: v for k, v in sim.items() if k not in ("rtl_sha256", "reference")}
        data[n] = dict(
            agent_joint_cycles=c["baseline"]["agent_joint"],
            frozen_rtl_sha256=c["rtl"],
            frozen_ir_sha256=c["ir"],
            source_sha256=c["adapter"],
            golden_sha256=c["arrays"],
            config_sha256=hashfile(c["cfg"]) if c["cfg"] else None,
            settings=c["settings"],
            grid_points=len(items),
            distinct_rtl=len(shas),
            distinct_deployed_cycles=len(set(valid.values())),
            legal_candidate_cycle_values=sorted({r["cycles"] for r in items if r["status"] == "valid"}),
            cap_fallbacks=sum(r["status"] == "cap_fallback" for r in items),
            invalid=len(items) - len(valid),
            verified_rtl=witnesses,
            points=items,
        )

    def ratio(n, p):
        return records[n][p] / data[n]["agent_joint_cycles"]

    def global_best(ns, ps):
        scored = [
            (math.prod(records[n][p] for n in ns), simplicity(p), p)
            for p in ps
            if all(p in records[n] for n in ns)
        ]
        if scored:
            # The denominator and the nth root are common across policies. Use exact integer ties.
            product, _, p = min(scored)
            return dict(
                params=p,
                geomean_ratio=statistics.geometric_mean(ratio(n, p) for n in ns),
                scorable_triples=len(scored),
                tied_best=sum(x[0] == product for x in scored),
            )

    def per_program(ns, ps):
        selected = {}
        for n in ns:
            legal = [p for p in ps if p in records[n]]
            if not legal:
                return None
            p = min(legal, key=lambda p: (records[n][p], simplicity(p)))
            selected[n] = dict(params=p, cycles=records[n][p])
        return dict(
            geomean_ratio=statistics.geometric_mean(ratio(n, tuple(selected[n]["params"])) for n in ns),
            selected=selected,
        )

    best = global_best(GROUPS["dev"], points)
    p = tuple(best["params"]) if best else None
    groups = {}
    for split, ns in GROUPS.items():
        budget = [q for q in points if not q[1] and q[2] == 0]
        groups[split] = dict(
            programs=len(ns),
            global_param_oracle_on_split=global_best(ns, points),
            per_program_param_oracle=per_program(ns, points),
            dev_selected_grid_best=dict(
                params=p, geomean_ratio=statistics.geometric_mean(ratio(n, p) for n in ns)
            )
            if p and all(p in records[n] for n in ns)
            else None,
            budget_only_oracle=dict(
                global_on_split=global_best(ns, budget), per_program=per_program(ns, budget)
            ),
            incomplete_points=sum(data[n]["invalid"] for n in ns),
        )
        rs = [data[n] for n in ns]
        total = sum(v["grid_points"] for v in rs)
        unique = sum(v["distinct_rtl"] for v in rs)
        groups[split]["many_to_one"] = dict(
            parameter_points=total,
            program_rtl_pairs=unique,
            redundant_fraction=1 - unique / total,
            program_deployed_cycle_pairs=sum(v["distinct_deployed_cycles"] for v in rs),
            cap_fallbacks=sum(v["cap_fallbacks"] for v in rs),
        )
        g = groups[split]
        g["extra_space_over_budget_only"] = {
            kind: 1 - g[k]["geomean_ratio"] / g["budget_only_oracle"][kind]["geomean_ratio"]
            if g[k] and g["budget_only_oracle"][kind]
            else None
            for k, kind in [
                ("global_param_oracle_on_split", "global_on_split"),
                ("per_program_param_oracle", "per_program"),
            ]
        }
    return dict(
        cases=data,
        splits=groups,
        grid=points,
        grid_size=len(points),
        dev_only_freeze=dict(development_programs=GROUPS["dev"], selection=best),
        compiler_sha256=STATIC["compiler_sha256"],
        board_hashes=PROTO["board_sha256"],
        protocol_sha256=hashfile(SINGLE / "protocol.json"),
        compile_calls=sum(1 + len(v.get("rejected_ir", [])) for items in rows.values() for v in items),
        distinct_program_rtl_pairs=sum(d["distinct_rtl"] for d in data.values()),
        grid_note="90 coarse + 52 integer-budget - 12 overlapping = 130 unique",
        tie_break="default, number of active selective/fanout controls, selective, fanout, |percent-70|, percent",
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, default=12)
    args = parser.parse_args()
    setup()
    points = grid()
    names = sum(GROUPS.values(), [])
    rows = {n: [] for n in names}
    with ThreadPoolExecutor(args.jobs) as pool:
        for i, (n, r) in enumerate(pool.map(point, ((n, p) for p in points for n in names)), 1):
            rows[n].append(r)
            if i % 100 == 0:
                print(i, "/", len(names) * len(points), "free GiB", round(disk() / 2**30, 2), flush=True)
    doc = aggregate(rows, points)
    save(OUTPUT / "l4_chain_oracles_20261203.json", doc)
    if any(v["invalid"] for v in doc["cases"].values()):
        raise SystemExit(1)


if __name__ == "__main__":
    main()

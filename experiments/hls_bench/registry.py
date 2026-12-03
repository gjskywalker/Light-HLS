"""Private data registry for the anonymous benchmark."""
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
from functools import lru_cache
from pathlib import Path

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RUN = ROOT / "runs/wp2b_unified_harness_20261203"
FILES = {
    "l1": "operator_scheduling/graph_benchmark_heurigym_20261125.json",
    "l2": "l2_replay_benchmark/l2_suite_20261203.json",
    "l3": "oracles_and_physical/l3_loop_oracles_20261203.json",
    "l4": "oracles_and_physical/l4_chain_oracles_20261203.json",
    "physical": "oracles_and_physical/physical_closure_20261203.json",
    "dynamic": "dynamatic_benchmark/dynamatic_baselines_20261202.json",
    "wp2a": "policy_interfaces/wp2a_verification_20261203.json",
    "holdout": "static_holdout/static_holdout_20261203.json",
    "bambu": "operator_scheduling/bambu_ablations_20261125.json",
}


def disk():
    RUN.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage("/").free < 18 * 2**30:
        raise RuntimeError("disk reserve reached")


def read(path):
    return json.loads(Path(path).read_text())


def save(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
        json.dump(obj, stream, allow_nan=False, ensure_ascii=False, indent=2)
        stream.write("\n")
    if path.parent.resolve()==HERE:
        os.chmod(stream.name,0o644)
    os.replace(stream.name, path)


@lru_cache(None)
def load(key):
    return read(ROOT / "experiments" / FILES[key])


@lru_cache(None)
def identifiers():
    mapping = {}
    def add(prefix, names):
        for i, name in enumerate(names, 1):
            mapping[f"{prefix}_{i:02d}"] = name
    hold = {"dag_500", "dag_1000", "dag_1500", "fir1", "fir2", "jpeg_fdct", "jpeg_idct"}
    graphs = load("l1")["graphs"]
    for split in ("demo", "dev", "eval"):
        add("l1_"+split, [n for n,r in graphs.items() if
                         ("demo" if r["subset"] == "demo" else "eval" if n in hold else "dev") == split])
    mapping.update({i:r["family"] for i,r in load("l2")["cases"].items()})
    for split, label in (("dev","dev"), ("vericert_eval","eval"), ("static_true_holdout","holdout")):
        add("static_"+label, load("l3")["splits"][split]["program_ids"])
    for split, names in load("dynamic")["split"].items():
        add("dyn_"+("dev" if split == "dev" else "eval"), names)
    return mapping


@lru_cache(None)
def _forbidden():
    names = {n.lower() for i,n in identifiers().items() if not i.startswith("l1_")}
    names.update(n.removeprefix("vericert24_") for n in list(names))
    names.update(("vericert24", "light" + "-hls"))
    return names


@lru_cache(None)
def forbidden_pattern():
    patterns = [re.escape(n) if len(n) > 2 else r"(?<![a-z])" + re.escape(n) + r"(?![a-z])"
                for n in sorted(_forbidden())]
    return re.compile("|".join(patterns), re.I)


@lru_cache(maxsize=8192)
def clean_string(value):
    if forbidden_pattern().search(value) or re.search(r"(?:^|[^a-zA-Z0-9_.-])(?:/[^/\s]|[A-Za-z]:[\\/])", value):
        raise ValueError("private identifier or filesystem path in public payload")


def assert_clean(value):
    def check(v):
        if isinstance(v, dict):
            for k, x in v.items():
                check(k)
                check(x)
        elif isinstance(v, (list, tuple)):
            for x in v:
                check(x)
        elif isinstance(v, str):
            clean_string(v)
    check(value)
    return value


TRACKS = {"L1": "l1", "L2": "l2", "L3": "static", "L4-static": "static", "L4-dynamic": "dyn"}
ENTRIES = {"L1":"schedule", "L2":"schedule", "L3":"select_loops",
           "L4-static":"select_chaining", "L4-dynamic":"place_buffers"}


def resolve(track, name):
    return next(i for i,n in identifiers().items() if n == name and i.startswith(TRACKS[track]+"_"))


def cases(track, split):
    if track in ("L2","L4-dynamic","L1") and split == "holdout":
        split = "eval"
    ids = [i for i in identifiers() if i.startswith(f"{TRACKS[track]}_{split}_")]
    if not ids:
        raise ValueError("unsupported track and split")
    return ids


@lru_cache(None)
def packed_graphs():
    import gzip
    with gzip.open(HERE / "structural_graphs.json.gz","rt") as stream:
        return json.load(stream)


@lru_cache(None)
def graph(track, ident):
    name = identifiers()[ident]
    if track=="L1":
        ref = load("l1")["graphs"][name]
        path = ROOT / "benchmarks/hls_scheduling_2024_2026/sources/heurigym_dataset/operator_scheduling" / ref["subset"] / (name+".json")
        if hashlib.sha256(path.read_bytes()).hexdigest() != ref["input_sha256"]:
            raise ValueError("DAG hash mismatch")
        g = read(path)
        ids = {n:i for i,(n,_) in enumerate(g["nodes"])}
        result = dict(nodes=[[i,k] for i,(_,k) in enumerate(g["nodes"])], delay=g["delay"], resource=g["resource"],
                      edges=[[ids[a],ids[b]] for a,b,*_ in g["edges"]])
    elif track=="L2":
        result = load("l2")["cases"][ident]["graph"]
    elif track=="L3":
        probes = load("l3")["cases"][name]["probes"]
        result = {"loops":[{"id":i,"features":r["features"]["features"]} for i,r in
                           enumerate(sorted(probes.values(),key=lambda p:p["features"]["offset"]))]}
    else:
        result = packed_graphs()[ident]
    return assert_clean(result)


def provenance():
    archives={key:ROOT/"experiments"/name for key,name in FILES.items()}
    archives.update(native_inputs=HERE/"native_inputs.json.gz",structural_graphs=HERE/"structural_graphs.json.gz",
                    attribution_schema=HERE/"attribution_schema_v1.json")
    return {key:hashlib.sha256(path.read_bytes()).hexdigest() for key,path in archives.items()}

FILES.update(arrays="operator_scheduling/paper_final_arrays_20261125.json",
             stress="operator_scheduling/paper_final_arrays_stress_20261125.json",
             bambu_interactions="operator_scheduling/bambu_factorial_arms_20261125.json",
             bambu_ports="operator_scheduling/bambu_priority_memory_20261125.json")

"""重建 WP-1B 的独立整数适配与冻结双工具实验。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import math
import os
from pathlib import Path
import re
import shutil
import statistics
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
OPS = HERE.parent / "operator_scheduling"
sys.path.insert(0, str(OPS))
from flow_pilot import COMPILER, read_json, write_json
from paper_order_flow import BOARD, BOARD_PATH, TB, hashfile, launch, variant
from paper_loop_flow import MANUAL, find_loops, policy
from paper_final_arrays import digest, simulate as read_arrays
from chain_search import frontend_hash, resources
from bambu_ablations import ARMS, REVISION

BASE = ROOT / "runs/wp1b_static_l2_20261203"
UP = ROOT / "runs/dynamatic_setup_20261202/src/dynamatic/integration-test"
APP = ROOT / "runs/bambu_causal_20261125/tools/march/AppRun"
DAY = "20261203"
# Candidate order is fixed. Family admission also applies after all eight arms.
# (declarations, initialization, invocation, output shapes)
CASES = {
    "insertion_sort": (
        "int arr[30];",
        "for (int i=0; i<30; ++i) arr[i]=1+(37*i+19)%53;",
        "kernel_insertion_sort(arr,30);",
        {"arr": [30]},
    ),
    "binary_search": (
        "int keys[101], result[16];",
        "for (int i=0; i<101; ++i) keys[i]=5+3*i;",
        "for (int i=0; i<16; ++i) result[i]=kernel_binary_search(8+3*i,keys);",
        {"result": [16]},
    ),
    "threshold": (
        "int red[1000], green[1000], blue[1000];",
        "for (int i=0; i<1000; ++i) {red[i]=1+(i&31); green[i]=2+(i&15); blue[i]=3+(i&7);}",
        "kernel_threshold(22,red,green,blue);",
        {"red": [1000], "green": [1000], "blue": [1000]},
    ),
    "image_resize": (
        "int pixels[30][30];",
        "for (int i=0; i<30; ++i) for (int j=0; j<30; ++j) pixels[i][j]=1+((i*7+j*5)&63);",
        "kernel_image_resize(pixels,91);",
        {"pixels": [30, 30]},
    ),
    "polyn_mult": (
        "unsigned a[100], b[100], out[100];",
        "for (int i=0; i<100; ++i) {a[i]=1+(i&15); b[i]=2+((i*7)&31);}",
        "kernel_polyn_mult(a,b,out);",
        {"out": [100]},
    ),
    "gcd": (
        "int result[24];",
        "",
        "for (int i=0; i<24; ++i) result[i]=kernel_gcd(54+6*i,96+12*i);",
        {"result": [24]},
    ),
    "iterative_sqrt": (
        "int result[32];",
        "",
        "for (int i=0; i<32; ++i) result[i]=kernel_iterative_sqrt(50+13*i);",
        {"result": [32]},
    ),
    "video_filter": (
        "int red[30][30], green[30][30], blue[30][30];",
        "for (int i=0; i<30; ++i) for (int j=0; j<30; ++j) {red[i][j]=8+i+j; green[i][j]=12+3*j; blue[i][j]=17+2*i;}",
        "kernel_video_filter(3,19,red,green,blue);",
        {"red": [30, 30], "green": [30, 30], "blue": [30, 30]},
    ),
    "newton_raphson": (
        "int result[24];",
        "",
        "for (int i=0; i<24; ++i) result[i]=kernel_newton_raphson(22+i,3,94,3);",
        {"result": [24]},
    ),
    "vector_rescale": (
        "int arr[1000];",
        "for (int i=0; i<1000; ++i) arr[i]=1+((i*9)&127);",
        "kernel_vector_rescale(arr,7);",
        {"arr": [1000]},
    ),
    "complexdiv": (
        "int ai[1000], ar[1000], bi[1000], br[1000], ci[1000], cr[1000];",
        "for (int i=0; i<1000; ++i) {ai[i]=37+(i&15); ar[i]=53+(i&31); bi[i]=2+(i&3); br[i]=3+((i>>2)&3);}",
        "kernel_complexdiv(ai,ar,bi,br,ci,cr);",
        {"ci": [1000], "cr": [1000]},
    ),
    "kmp": (
        "char pattern[4], input[1000]; int prefix[4], matches[1];",
        "pattern[0]='a'; pattern[1]='b'; pattern[2]='a'; pattern[3]='b'; for (int i=0; i<1000; ++i) input[i]=(i&1)?'b':'a'; for (int i=0; i<4; ++i) prefix[i]=0;",
        "matches[0]=kernel_kmp(pattern,input,prefix);",
        {"prefix": [4], "matches": [1]},
    ),
    "iterative_division": (
        "int result[32];",
        "",
        "for (int i=0; i<32; ++i) result[i]=kernel_iterative_division(127+9*i,3+(i&7));",
        {"result": [32]},
    ),
    "factorial": (
        "int result[32];",
        "",
        "for (int i=0; i<32; ++i) result[i]=kernel_factorial(3+(i&7));",
        {"result": [32]},
    ),
}
EXCLUDED = {
    "fir": "旧 Light-HLS 策略记录含 FIR",
    "iir": "旧 Light-HLS 策略记录含 IIR",
    "spmv": "旧静态来源存在 sparse_matvec_family",
    "stencil_2d": "保守排除，与旧模板家族重叠",
}
ORDER = ["native", "manual_joint", "agent_joint", "chain_frozen", "chain_budget_only"]
BAMBU = ["default", "fixed_priority", "no_chaining"]


def adapt(name):
    src = UP / name / (name + ".c")
    raw = src.read_text().split("int main(")[0]
    header = UP / name / (name + ".h")
    pre = []
    if header.exists():
        pre = re.findall(r"^#define (?:N|M|PATTERN_SIZE|STRING_SIZE) \d+", header.read_text(), re.M)
    raw = re.sub(r"^\s*#include[^\n]*|^\s*#pragma DYN[^\n]*", "", raw, flags=re.M)
    raw = re.sub(r"\b(?:in|inout|out)_int_t\b", "unsigned" if name == "polyn_mult" else "int", raw)
    raw = re.sub(r"\bin_char_t\b", "char", raw)
    raw = re.sub(r"\bbool\b", "int", raw)
    raw = re.sub(r"\babs\((br|bi)\)", r"(\1 < 0 ? -\1 : \1)", raw)
    raw = re.sub(r"\b" + name + r"\s*\(", "kernel_" + name + "(", raw, count=1)
    decl, init, call, shapes = CASES[name]
    lines = [
        '#pragma clang attribute push(__attribute__((no_builtin("memcpy","memset"))), apply_to=function)',
        *["#define " + v.split(" ", 1)[1] for v in pre],
        raw.strip(),
        "",
        "int benchmark_main(void) {",
        "    " + decl,
        "    " + init,
        "    " + call,
        "    unsigned checksum = 2166136261u;",
    ]
    for var, shape in shapes.items():
        index = var
        for dim, size in enumerate(shape):
            idx = ["i", "j"][dim]
            lines.append("    " * (dim + 1) + f"for (int {idx}=0; {idx}<{size}; ++{idx})")
            index += "[" + idx + "]"
        lines.append("    " * (len(shape) + 1) + f"checksum = (checksum ^ (unsigned){index}) * 16777619u;")
    lines += ["    return (int)checksum;", "}", "#pragma clang attribute pop", ""]
    text = "\n".join(lines)
    text = re.sub(r"\n[ \t]*// clang-format off\s*// clang-format on", "", text)
    formatted = subprocess.run(
        ["clang-format", "--style=LLVM"], input=text, text=True, capture_output=True, check=True
    ).stdout
    return formatted


def disk():
    if shutil.disk_usage("/").free < 17 * 2**30:
        raise RuntimeError("根分区已达到预留空间阈值")


def reference(name, source, folder):
    shapes = CASES[name][3]
    # Character-wise memcpy avoids aliasing/pointer arithmetic across a 2-D subarray.
    dumps = "\n".join(f"    dump({v}, sizeof({v}));" for v in shapes)
    observe = '#include <stdio.h>\n#include <string.h>\nstatic void dump(const void *p,unsigned n){ for(unsigned i=0;i<n;i+=4){unsigned w; memcpy(&w,(const char*)p+i,4); printf("%08x\\n",w);} }\n'
    observe += source.replace("return (int)checksum;", dumps + "\n    return (int)checksum;")
    (folder / "oracle.c").write_text(
        observe + '\nint main(void){unsigned h=benchmark_main();printf("%08x\\n",h);return 0;}\n'
    )
    (folder / "main.c").write_text(
        '#include <stdio.h>\nint benchmark_main(void);\nint main(void){printf("%08x\\n",(unsigned)benchmark_main());return 0;}\n'
    )
    results = []
    for tag, cc, flags in [
        ("O0", "clang", ["-O0"]),
        ("O1", "clang", ["-O1"]),
        ("san", "clang", ["-O1", "-no-pie", "-fsanitize=address,undefined", "-fno-sanitize-recover=all"]),
    ]:
        if launch([cc, "-std=c99", *flags, "oracle.c", "-o", "oracle-" + tag], folder, tag + ".log"):
            raise ValueError(tag + " oracle compile failed")
        if launch(["./oracle-" + tag], folder, tag + ".words"):
            raise ValueError(tag + " oracle run failed")
        results.append((folder / (tag + ".words")).read_text().splitlines())
        if launch(
            [cc, "-std=c99", *flags, name + ".c", "main.c", "-o", "program-" + tag],
            folder,
            tag + "-program.log",
        ):
            raise ValueError(tag + " standalone compile failed")
        if (
            launch(["./program-" + tag], folder, tag + "-return.log")
            or (folder / (tag + "-return.log")).read_text().strip() != results[-1][-1]
        ):
            raise ValueError(tag + " standalone return mismatch")
    if not results[0] == results[1] == results[2]:
        raise ValueError("O0/O1/ASan+UBSan differ")
    words = results[0]
    if len(words) != 1 + sum(map(math.prod, shapes.values())) or any(
        not re.fullmatch("[0-9a-f]{8}", w) for w in words
    ):
        raise ValueError("oracle word count or diagnostic")
    arrays = {}
    pos = 0
    for var, shape in shapes.items():
        arrays[var] = words[pos : pos + math.prod(shape)]
        pos += math.prod(shape)
    if any(all(w == "00000000" for w in a) for a in arrays.values()):
        raise ValueError("all-zero output array")
    return words[-1], arrays


def bambu(name, arm, src, folder, expected):
    folder.mkdir(parents=True)
    disk()
    env = dict(
        os.environ,
        APPDIR=str(APP.parent),
        ARGV0="bambu",
        OWD=str(folder),
        C_INCLUDE_PATH="/usr/include/x86_64-linux-gnu",
    )
    cmd = [
        str(APP),
        "--std=c99",
        "--device-name=xc7z020,-1,clg484,VVD",
        "--clock-period=10",
        "--top-fname=benchmark_main",
        *ARMS[arm],
        str(src),
    ]
    code = launch(cmd, folder, "compile.log", env=env, timeout=240)
    if code:
        return {
            "status": "compile_failed",
            "exit": code,
            "diagnostic": (folder / "compile.log").read_text(errors="replace")[-600:],
        }
    tb = TB.replace("EXPECTED", expected).replace(
        "benchmark_main dut(.*);",
        "benchmark_main dut(.clock(ap_clk), .reset(~ap_rst), .start_port(ap_start), .done_port(ap_done), .return_port(ap_return));",
    )
    (folder / "tb.v").write_text(tb)
    for command, log in [
        (["iverilog", "-g2012", "-s", "tb", "-o", "sim", "benchmark_main.v", "tb.v"], "iverilog.log"),
        (["vvp", "sim"], "rtl.log"),
    ]:
        code = launch(command, folder, log, timeout=180)
        if code:
            return {
                "status": "simulation_failed",
                "stage": command[0],
                "exit": code,
                "diagnostic": (folder / log).read_text()[-500:] or f"{command[0]} exited {code}",
            }
    hit = re.search(r"PASS cycles=(\d+) checksum=([0-9a-f]{8})", (folder / "rtl.log").read_text())
    if not hit:
        return {"status": "missing_result"}
    return {
        "status": "valid",
        "cycles": int(hit[1]),
        "checksum": hit[2],
        "rtl_sha256": hashfile(folder / "benchmark_main.v"),
        "memory_init_sha256": {p.name: hashfile(p) for p in sorted(folder.glob("*.mem"))},
    }


def inputs(run, name):
    disk()
    folder = run / "input" / name
    folder.mkdir(parents=True)
    source = adapt(name)
    c = folder / (name + ".c")
    c.write_text(source)
    # The frozen loop-probe runner requires this basename. Both compilers read identical bytes.
    (folder / "kernel.cpp").symlink_to(c.name)
    archived = HERE / "kernels" / c.name
    if archived.exists() and archived.read_bytes() != c.read_bytes():
        raise ValueError(f"adapted source differs from archived kernel: {name}")
    expected, arrays = reference(name, source, folder)
    (folder / "tb.v").write_text(TB.replace("EXPECTED", expected))
    return c, expected, arrays


def verify(run, name, label, folder, expected, arrays):
    rtl = folder / "hls/reports/rtl/top.v"
    out = run / "arrays" / name / label
    out.parent.mkdir(parents=True, exist_ok=True)
    # Measure each deployed arm, including duplicate netlists and structural fallbacks.
    from paper_order_flow import simulate

    basic = simulate(run / "input" / name, folder, {"status": "compiled"})
    if basic["status"] != "valid":
        return basic
    got = read_arrays(out, rtl, CASES[name][3], expected, basic["cycles"])
    diffs = {
        v: [(i, w, t) for i, (w, t) in enumerate(zip(got[v], words)) if w != t]
        for v, words in arrays.items()
    }
    return dict(
        basic,
        status="array_mismatch" if any(diffs.values()) else "valid",
        mismatches={v: len(d) for v, d in diffs.items()},
        examples={v: d[:3] for v, d in diffs.items() if d},
        output_sha256={v: digest(w) for v, w in got.items()},
        rtl_sha256=hashfile(rtl),
        folder=str(folder.relative_to(run)),
        ir_sha256=frontend_hash(folder / "hls/reports"),
    )


def prepare(run, name):
    folder = run / "input" / name
    row = {"source_sha256": hashfile(UP / name / (name + ".c")), "light": {}, "bambu": {}}
    try:
        c, expected, arrays = inputs(run, name)
        row.update(
            adapter_sha256=hashfile(c),
            checksum=expected,
            oracle={
                v: {"words": len(ws), "nonzero": sum(w != "00000000" for w in ws), "sha256": digest(ws)}
                for v, ws in arrays.items()
            },
        )
        row["sanitizer"] = "clang -O1 -fsanitize=address,undefined -fno-sanitize-recover=all"
        native = variant({"id": name}, "native", None, run, COMPILER, BOARD_PATH)
        row["light"]["native"] = native
        if native["status"] == "valid":
            try:
                row["light"]["native"] = verify(
                    run, name, "native", run / "native" / name, expected, arrays
                )
            except (ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                row["light"]["native"] = {"status": "output_check_failed", "diagnostic": str(exc)}
        row["bambu"]["default"] = bambu(name, "default", c, run / "bambu" / name / "default", expected)
    except Exception as exc:
        row["error"] = repr(exc)
    write_json(folder / "preflight.json", row)
    print(
        name,
        row.get("error", ""),
        row["light"].get("native", {}).get("status"),
        row["bambu"].get("default", {}).get("status"),
        flush=True,
    )
    return row


def hls_compile(source, folder, cfg=None, settings=None):
    disk()
    folder.mkdir(parents=True)
    env = dict(os.environ, HI_HLS_LIB_PATH=str(BOARD_PATH), **(settings or {}))
    args = [str(COMPILER), str(source), "benchmark_main"]
    if cfg:
        args.append(str(cfg))
    return launch(
        [
            *args,
            "--board",
            BOARD,
            "--freq",
            "100MHz",
            "--synthesis",
            "disable",
            "--output",
            str(folder / "hls"),
        ],
        folder,
        "compile.log",
        env=env,
    )


def choose(run, name, native, features, role, weights, loop_weights, joint_cache):
    # Same order, three probes, trip/II checks and joint override as the two frozen drivers.
    allocation = variant({"id": name}, role + "_order", weights, run, COMPILER, BOARD_PATH)
    pipe = policy(
        run, run, [name], {name: native}, {name: features}, loop_weights, BOARD_PATH, COMPILER, 1
    )[name]
    row = {"ordinary": allocation, "pipeline": pipe}
    attempts = pipe["attempts"]
    positive = tuple(sorted(l for l, a in attempts.items() if a["gain_estimate"] > 0))
    label = pipe.get("choice")
    folder = run / "native" / name
    settings = {}
    cfg = None
    pick = pipe
    if label == "native":
        pick = allocation
        label = allocation.get("choice")
        if label in ("policy", "mixed"):
            folder = run / (role + "_order") / name
            settings["HI_EXPERIMENT_ORDER_WEIGHTS"] = json.dumps(weights)
            if label == "mixed":
                folder = folder / "mixed"
                settings["HI_EXPERIMENT_ORDER_BLOCKS"] = json.dumps(allocation["selected_blocks"])
    else:
        folder = run / "probes" / name / label
        cfg = folder / "pipeline.cfg"
    row["positive"] = positive
    if len(positive) >= 2:
        if positive not in joint_cache:
            trial = run / "joint" / name / role
            trial.parent.mkdir(parents=True, exist_ok=True)
            jointcfg = trial.parent / (role + ".cfg")
            jointcfg.write_text("".join(f"loop_pipeline label={l} II=1\n" for l in positive))
            code = hls_compile(run / "input" / name / "kernel.cpp", trial, jointcfg)
            pipes = [] if code else read_json(trial / "hls/reports/scheduling/schedule.json")["pipelines"]
            ok = sorted(p["loop"] for p in pipes) == list(positive) and all(
                p["trip_count"] == attempts[p["loop"]]["trip"]
                and p["achieved_ii"] <= attempts[p["loop"]]["ii"]
                for p in pipes
            )
            joint_cache[positive] = (trial, jointcfg, ok, code)
        trial, jointcfg, ok, code = joint_cache[positive]
        row["joint"] = {"folder": str(trial.relative_to(run)), "exit": code, "directive_accepted": ok}
        if ok:
            folder, cfg, settings, label, pick = trial, jointcfg, {}, "joint", {}
    row["choice"] = label
    return folder, cfg, settings, row, pick.get("status", "valid")


def chained(run, name, label, base, cfg, settings, triple, expected, arrays):
    control = base / "hls/reports"
    frozen = frontend_hash(control)
    units, memory = resources(read_json(control / "binding/binding.json"))
    rejected = []
    for i in range(6):
        folder = run / label / name / str(i)
        if hls_compile(
            run / "input" / name / "kernel.cpp",
            folder,
            cfg,
            dict(settings, HI_EXPERIMENT_CHAIN_POLICY=json.dumps(triple)),
        ):
            return {
                "status": "compile_failed",
                "folder": str(folder.relative_to(run)),
                "rejected_frontend_ir": rejected,
            }
        reports = folder / "hls/reports"
        ir = frontend_hash(reports)
        if ir == frozen:
            break
        rejected.append(ir)
    else:
        return {"status": "ir_mismatch", "agent_ir_sha256": frozen, "rejected_frontend_ir": rejected}
    now, storage = resources(read_json(reports / "binding/binding.json"))
    extra = {str(k): v for k, v in sorted((now - units).items())}
    meta = {
        "agent_ir_sha256": frozen,
        "candidate_ir_sha256": ir,
        "rejected_frontend_ir": rejected,
        "extra_units": extra,
        "fallback": bool(extra),
        "storage_equal": storage == memory,
        "agent_units": {str(k): v for k, v in sorted(units.items())},
        "candidate_units": {str(k): v for k, v in sorted(now.items())},
    }
    if storage != memory:
        return dict(meta, status="storage_changed")
    candidate = verify(run, name, label + "_candidate", folder, expected, arrays)
    if candidate["status"] != "valid":
        return dict(meta, **candidate)
    deployed = verify(run, name, label + "_fallback", base, expected, arrays) if extra else candidate
    return dict(deployed, **meta, candidate=candidate)


def complete_case(run, name, protocol):
    folder = run / "input" / name
    row = read_json(folder / "preflight.json")
    if any(
        row[k].get(arm, {}).get("status") != "valid"
        for k, arm in [("light", "native"), ("bambu", "default")]
    ):
        row["disposition"] = "preflight_failed"
    else:
        words = (folder / "O0.words").read_text().splitlines()
        arrays = {}
        pos = 0
        for var, shape in CASES[name][3].items():
            arrays[var] = words[pos : pos + math.prod(shape)]
            pos += math.prod(shape)
        expected = row["checksum"]
        for arm in BAMBU[1:]:
            row["bambu"][arm] = bambu(
                name, arm, folder / (name + ".c"), run / "bambu" / name / arm, expected
            )
        native = read_json(run / "native" / name / "result.json")
        features = find_loops(run / "native" / name / "hls/reports/.lighthls/tmp_loopLabeled.cc")
        row["loop_features"] = features
        cache = {}
        for role in ("manual", "agent"):
            label = role + "_joint"
            keys = ("manual_order", "manual_loops") if role == "manual" else ("order", "loops")
            base, cfg, settings, selection, status = choose(
                run, name, native, features, role, protocol[keys[0]], protocol[keys[1]], cache
            )
            res = (
                verify(run, name, label, base, expected, arrays)
                if status == "valid"
                else {"status": status}
            )
            row["light"][label] = dict(res, selection=selection)
            if role == "agent" and res["status"] == "valid":
                for chain, triple in zip(ORDER[3:], ([85, True, 0], [85, False, 0])):
                    row["light"][chain] = chained(
                        run, name, chain, base, cfg, settings, triple, expected, arrays
                    )
        row["disposition"] = (
            "qualified"
            if all(
                row[k].get(a, {}).get("status") == "valid"
                for k, arms in [("light", ORDER), ("bambu", BAMBU)]
                for a in arms
            )
            else "matrix_failed"
        )
    write_json(folder / "measurement.json", row)
    print(name, row["disposition"], [(k, v["status"]) for k, v in row["light"].items()], flush=True)
    return row


def provenance():
    """Check the pre-WP-1A collection, the development split and the WP-1A source inventory."""
    previous = "d24f732"
    collection_path = "benchmarks/hls_scheduling_2024_2026/cases.json"
    frozen = subprocess.check_output(["git", "show", previous + ":" + collection_path], cwd=ROOT)
    catalog = json.loads(frozen)
    dynamic = read_json(HERE.parent / "dynamatic_benchmark/dynamatic_baselines_20261202.json")
    inventory = {r["source"]: r for r in dynamic["r1"]["inventory"]}
    lookup = {"fir": "fir_filter", "iir": "iir_filter", "spmv": "sparse_matvec_family"}
    overlapping_families = {dynamic["kernels"][k]["operator_family"] for k in lookup}
    old_protocol = ROOT / "runs/collection_repaired_20261125/protocol.json"
    protocol = read_json(old_protocol)
    freeze = [
        ROOT / "runs/collection_order_final_20261125/frozen.json",
        ROOT / "runs/collection_loop_20261125/frozen.json",
        ROOT / "runs/chain_search_20261128/frozen-policy.json",
    ]
    if not (
        read_json(freeze[0])["agent"][1] == protocol["order"] == [4, 8, 1, -2]
        and read_json(freeze[1])["agent"][1] == protocol["loops"] == [4, -5, 2, 0, -1]
        and protocol["manual_loops"] == MANUAL == [1, 0, 0, 0, 0]
        and protocol["manual_order"] == [1, 0, 0, 0]
        and read_json(freeze[2])["policy"] == [85, True, 0]
    ):
        raise ValueError("frozen weights changed")
    for filename, expected in protocol["board_sha256"].items():
        if hashfile(BOARD_PATH / filename) != expected:
            raise ValueError("changed board library: " + filename)
    board = read_json(BOARD_PATH / "boards/vericert_z020/board.json")
    assert board["part"] == "xc7z020clg484-1" and 10 in map(float, board["clock_periods_ns"])
    prior_sources = {f.get("sha256") for c in catalog for f in c.get("file_records", [])} | {
        c.get("sha256") for c in catalog
    }
    revisions = subprocess.check_output(["git", "rev-list", previous], cwd=ROOT, text=True).splitlines()
    all_blobs = {
        s.split()[0]
        for s in subprocess.check_output(
            ["git", "rev-list", "--objects", previous], cwd=ROOT, text=True
        ).splitlines()
    }
    names = "|".join(CASES)
    expr = r"(^|[^a-zA-Z0-9_])(" + names + r")[[:space:]]*\("
    lookup_symbols = subprocess.run(
        [
            "git",
            "grep",
            "-I",
            "-i",
            "-n",
            "-E",
            expr,
            *revisions,
            "--",
            "*.c",
            "*.cc",
            "*.cpp",
            "*.h",
            "*.py",
        ],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    if lookup_symbols.returncode not in (0, 1):
        raise RuntimeError(lookup_symbols.stderr)
    symbol_hits = {name: set() for name in CASES}
    for hit in lookup_symbols.stdout.splitlines():
        for name in re.findall(r"\b(" + names + r")\s*\(", hit.split(":", 3)[-1], re.I):
            symbol_hits[name.lower()].add(hit.split(":", 3)[1])
    cases = {}
    for name in CASES:
        path = UP / name / (name + ".c")
        item = inventory[str(path.relative_to(ROOT))]
        hashes = {n: hashfile(path.parent / n) for n in item["sha256"]}
        if item["floating_point_evidence"] or hashes != item["sha256"]:
            raise ValueError("WP-1A source inventory mismatch: " + name)
        ids = [
            c["id"]
            for c in catalog
            if name in {c.get("name"), c.get("entrypoint"), c.get("family_group")}
            or name in Path(c.get("source_path", "")).parts
        ]
        family = dynamic["kernels"][name]["operator_family"]
        same = hashes[path.name] in prior_sources
        blob = subprocess.check_output(["git", "hash-object", str(path)], cwd=ROOT, text=True).strip()
        historical = blob in all_blobs
        cases[name] = {
            "family": family,
            "upstream": str(path.relative_to(ROOT)),
            "file_sha256": hashes,
            "old_source_sha_match": same,
            "old_name_matches": ids,
            "source_blob_in_old_history": historical,
            "old_source_symbol_hits": sorted(symbol_hits[name]),
            "old_family_overlap": family in overlapping_families,
            "eligible_family": not (
                ids or same or historical or symbol_hits[name] or family in overlapping_families
            ),
        }
    receipts = [
        old_protocol,
        *freeze,
        OPS / "source_repaired_agent_20261125.json",
        OPS / "source_agent_results_20261125.json",
        OPS / "chain_search_20261128.json",
        HERE.parent / "dynamatic_benchmark/dynamatic_baselines_20261202.json",
    ]
    import hashlib

    audit = {
        "previous_static_revision": subprocess.check_output(
            ["git", "rev-parse", previous], cwd=ROOT, text=True
        ).strip(),
        "old_catalog_sha256": hashlib.sha256(frozen).hexdigest(),
        "old_catalog_cases": len(catalog),
        "source_history_revisions": revisions,
        "old_family_groups": sorted({c["family_group"] for c in catalog}),
        "old_development": protocol["dev"],
        "old_holdout": protocol["holdout"],
        "old_known_overlaps": {
            k: [c["id"] for c in catalog if c["family_group"] == v] for k, v in lookup.items()
        },
        "upstream_revision": subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=UP, text=True
        ).strip(),
        "frozen_inputs_sha256": {str(p.relative_to(ROOT)): hashfile(p) for p in receipts},
        "board": board,
        "board_file_hashes": protocol["board_sha256"],
        "candidates": cases,
    }
    return protocol, audit


def summary(rows, names, group, arms):
    ref = arms[0]
    result = {}
    for arm in arms:
        pairs = [(rows[n][group][arm]["cycles"], rows[n][group][ref]["cycles"]) for n in names]
        result[arm] = {
            "geomean_cycles_ratio": statistics.geometric_mean(a / b for a, b in pairs),
            "wins": sum(a < b for a, b in pairs),
            "ties": sum(a == b for a, b in pairs),
            "losses": sum(a > b for a, b in pairs),
        }
    return result


def history():
    return {
        "static1": "适配初稿的 14 次 clang-11 sanitizer 启动均在 SetAlternateSignalStack 处失败，保留全部 san.words。正式运行用本机 clang 18 的配套运行库。",
        "static2": "第一次 Bambu 调用未显式指定 C99，实际调用的候选因 C90 循环声明编译失败；KMP 先在输出 RAM 探测处中断。",
        "static3": "对全部 14 个初稿指定 --std=c99，10 个通过八配置，4 个未过预检。complexdiv 的 Bambu 仿真在此轮失败且未输出诊断，当时驱动未保存退出码；完整重跑获得独立实测记录。polyn_mult 随后因 WP-1A 与旧 FIR 同家族被排除。正式版统一排版并从头复跑。",
        "scope": "上述初次运行均在 runs/wp1b_static_l2_20261203 下。正式筛选不以周期涨跌为条件。",
    }


def diagnostics(run, name, row):
    logs = []
    for folder in [run / "native" / name, *sorted((run / "probes" / name).glob("*"))]:
        log = folder / "compile.log"
        if not log.exists():
            continue
        text = log.read_text(errors="replace")
        errors = [
            re.sub(r"\x1b\[[0-9;]*m", "", s.strip())
            for s in text.splitlines()
            if "backend error [" in s or "Assertion " in s or "LLVM ERROR" in s or " error:" in s
        ]
        probe = folder / "compile.json"
        rejected = probe.exists() and read_json(probe)["status"] != "compiled"
        if (
            errors
            or rejected
            or (folder == run / "native" / name and row["light"].get("native", {}).get("status") != "valid")
        ):
            logs.append(
                {
                    "log": str(log.relative_to(run)),
                    "sha256": hashfile(log),
                    "diagnostics": errors[:5],
                    "probe": read_json(probe) if probe.exists() else None,
                }
            )
    return logs


def render(data):
    names = data["selected"]
    rows = data["candidates"]
    lines = [
        "# 静态非 PolyBench 真盲测",
        "",
        f"正式集含 {len(names)} 个完整整数程序。每个程序的 clang C99 -O0、-O1 和 ASan/UBSan 运行返回值及输出逐字一致，"
        "每个正式输出数组都含非零字。Light-HLS 五个部署设计逐一核对返回值和完整输出，Bambu 三个配置核对同源 C 返回值。",
        "",
        "器件为 xc7z020clg484-1，时钟 100 MHz。所有数字均为四态 Icarus 的事务周期。非零率按原生输出字统计，含多个数组时取合计。",
        "",
        "| 程序 | 非零字 / 输出字 | native | manual_joint | agent_joint | chain_frozen | chain_budget_only | default | fixed_priority | no_chaining |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for n in names:
        r = rows[n]
        values = [r[k][a]["cycles"] for k, arms in [("light", ORDER), ("bambu", BAMBU)] for a in arms]
        arrays = r["oracle"].values()
        lines.append(
            "| "
            + " | ".join(
                [
                    n,
                    f"{sum(v['nonzero'] for v in arrays)} / {sum(v['words'] for v in arrays)}",
                    *map(str, values),
                ]
            )
            + " |"
        )
    lines += ["", "| 配置 | 周期几何平均比 | 胜 / 平 / 负 |", "|---|---:|---:|"]
    for group in ("light", "bambu"):
        for arm, v in data["ratios"][group].items():
            lines.append(
                f"| {arm} | {v['geomean_cycles_ratio']:.4f} | {v['wins']} / {v['ties']} / {v['losses']} |"
            )
    lines += [
        "",
        "比值为配置周期除以本工具 native 或 default 的周期，小于 1 表示更快。" "两端分别使用各自的 RAM 和握手实现，表中跨工具的绝对周期不作为策略增益。",
        "",
        "## 冻结策略与正确性",
        "",
        "手写 / Agent 的循环权重分别为 [1,0,0,0,0] / [4,-5,2,0,-1]，普通块权重为 [1,0,0,0] / [4,8,1,-2]。"
        "直接复用旧脚本的 AST 特征提取、三次探测、正预测收益判定、静态块数门控。两个以上正收益标签才允许一次联合编译，并核对标签、trip count 及 II。"
        "手写与 Agent 可共享同标签探测。全程模型调用为零，选取设计只读取原有结构规则。",
        "",
        "切链从实际部署的 agent_joint 配置出发，只归一化 IR 调试目录再比较 SHA-256。检查存储绑定完全一致，"
        "逐个 (opcode, operand_widths, bit_width) 与基准算子数比较，任一类超额即部署原 agent_joint。"
        f"两个切链配置在正式集分别回退 {sum(rows[n]['light']['chain_frozen']['fallback'] for n in names)}、"
        f"{sum(rows[n]['light']['chain_budget_only']['fallback'] for n in names)} 次。各候选与回退设计的周期、RTL、IR 及原生/RTL 数组摘要见 JSON。",
        "",
        "C 使用有界确定性整数输入，输出按行主序参与无符号 32 位 FNV 式校验累积。观测版在函数返回前取完整对象字节，另编未插桩源码核对返回值。"
        "Light-HLS 在 done 后逐地址读取每个输出 RAM，每一字与 C 比较，包括未写区域及零字。"
        "Bambu 的三项只改变指定开关，共用一套握手与返回值 testbench，并从每次新生成的内存初始化文件启动仿真。",
        "",
        "## 来源与盲测隔离",
        "",
        f"以上游 Dynamatic 提交 `{data['audit']['upstream_revision'][:12]}` 为源，逐文件与 WP-1A 的整数清单校验原始 C 和头文件 SHA-256。"
        f"以 WP-1A 之前的静态提交 `{data['audit']['previous_static_revision'][:12]}` 为截点，核对其 {data['audit']['old_catalog_cases']} 项原始集合的程序名、源路径、文件摘要及结构家族，"
        "并核对旧静态策略的全部 27 个 Vericert 开发 / 留出 ID。正式源与这些记录零匹配。另遍历该截点可达的所有 Git 历史，按源文件 Git blob 及 C/C++/Python 中的函数名调用或定义检索，正式项均为零命中。",
        "",
        "沿 WP-1A 的实现级家族归并，排除旧静态已出现的 FIR / IIR、稀疏矩阵向量乘及关联有限卷积；另排除模板计算。"
        "正式结构为奇偶双扫描、逐像素条件阈值与仿射变换、逐元素整数缩放、二分整数根、混合求根、重复减法整数除法和分组三连乘阶乘。"
        "旧 vecNormTrans 是浮点数据相关归约归一化，旧 fast_rsqrt 是浮点倒平方根。两者与逐元素整数缩放、二分整数平方根的依赖结构不同。"
        "Dynamatic 侧的 WP-1A 已使用过部分程序。盲测范围是有记录的 Light-HLS 策略开发与调试，仓库之外的私有使用史无法核验。",
        "",
        "## 候选去向",
        "",
    ]
    for n, reason in EXCLUDED.items():
        lines.append(f"- `{n}` 在来源审查阶段排除。{reason}。")
    for n, r in rows.items():
        if n in names:
            continue
        desc = r["disposition"]
        if desc == "family_overlap":
            desc = "八项配置均通过，有限卷积与旧 FIR 同家族，排除于正式统计。"
        else:
            desc = "；".join(
                f"{tool}/{arm} {v['status']} {v.get('diagnostic','')}"
                for tool in ("light", "bambu")
                for arm, v in r[tool].items()
                if v["status"] != "valid"
            )
        lines.append(f"- `{n}`　{desc}")
    lines += [
        "",
        "预检失败者停止后续策略矩阵；每项实际尝试、门控、探测和已知故障均可在 JSON 与运行日志中复核。早期 clang-11 消毒器启动失败以及 Bambu 的 C90 编译失败保存在首次运行目录。",
        "",
        "## 复现",
        "",
        "从仓库根目录执行。默认在隔离目录创建新运行，生成本轮 JSON、报告及源清单。",
        "",
        "```bash",
        "python3 experiments/static_holdout/run_static_holdout.py",
        "```",
        "",
        f"本次证据位于 `{data['run']}`。Bambu 的原始 RTL 头部含时间和路径，JSON 中的原始 SHA-256 标识本次产物。"
        "[机器可读结果](static_holdout_20261203.json) · [逐程序来源与输出清单](kernels/manifest.json)",
    ]
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--jobs", type=int, choices=range(1, 9), default=5)
    parser.add_argument("--publish", action="store_true", help="同时将合格源码、清单、结果与报告写入交付目录")
    args = parser.parse_args()
    BASE.mkdir(parents=True, exist_ok=True)
    run = Path(tempfile.mkdtemp(prefix="static-", dir=BASE))
    (run / "tmp").mkdir()
    os.environ["TMPDIR"] = str(run / "tmp")
    for key in list(os.environ):
        if key.startswith("HI_EXPERIMENT_"):
            os.environ.pop(key)
    protocol, audit = provenance()
    compiler = hashfile(COMPILER)
    if compiler != read_json(OPS / "chain_search_20261128.json")["compiler_sha256"]:
        raise ValueError("compiler differs from accepted chaining binary")
    env = dict(os.environ, APPDIR=str(APP.parent), ARGV0="bambu", OWD=str(run))
    version = subprocess.check_output(
        [APP, "--version"], env=env, cwd=run, text=True, stderr=subprocess.STDOUT
    )
    if REVISION not in version:
        raise ValueError("Bambu revision changed")

    def task(n):
        pre = prepare(run, n)
        try:
            r = complete_case(run, n, protocol)
        except Exception as exc:
            import traceback

            (run / "input" / n / "error.log").write_text(traceback.format_exc())
            r = dict(pre, disposition="runner_error", error=repr(exc))
        if r["disposition"] == "qualified" and not audit["candidates"][n]["eligible_family"]:
            r["disposition"] = "family_overlap"
        r["compile_diagnostics"] = diagnostics(run, n, r)
        return r

    with ThreadPoolExecutor(args.jobs) as pool:
        rows = dict(zip(CASES, pool.map(task, CASES)))
    selected = [n for n, r in rows.items() if r["disposition"] == "qualified"][:10]
    for n, r in rows.items():
        if r["disposition"] == "qualified":
            r["disposition"] = "selected" if n in selected else "qualified_reserve"
    manifest = {
        "source_revision": audit["upstream_revision"],
        "source_license": "Apache-2.0 WITH LLVM-exception",
        "selection": "按固定顺序取前十个家族独立且八配置通过者；不比较加速比。",
        "adaptation": "保留原始核心及数组尺寸，去除 Dynamatic 测试驱动和专属提示、展开整数别名、以内联后可辨识的 kernel_ 名称标注计算循环。顶层确定性初始化及完整输出校验。标量核以多次不同实参调用填满结果数组。",
        "kernels": {},
    }
    for n in selected:
        r = rows[n]
        manifest["kernels"][n] = {
            **audit["candidates"][n],
            "adapted_file": n + ".c",
            "adapter_sha256": r["adapter_sha256"],
            "output_shapes": CASES[n][3],
            "initialization": CASES[n][1],
            "invocation": CASES[n][2],
            "adaptation_note": "专用布尔谓词等价展开为整数，移除 DYN speculation 提示。"
            if n == "newton_raphson"
            else "原算法循环与输入数据类型保留。",
        }
    data = {
        "passed": 8 <= len(selected) <= 10
        and all(r["disposition"] != "runner_error" for r in rows.values()),
        "run": str(run.relative_to(ROOT)),
        "selected": selected,
        "audit": audit,
        "candidate_order": list(CASES),
        "screened_out": EXCLUDED,
        "setup_history": history(),
        "candidates": rows,
        "ratios": {k: summary(rows, selected, k, arms) for k, arms in [("light", ORDER), ("bambu", BAMBU)]}
        if selected
        else {},
        "compiler_sha256": compiler,
        "bambu_launcher_sha256": hashfile(APP),
        "bambu_binary_sha256": hashfile(APP.parent / "usr/bin/bambu"),
        "bambu_revision": REVISION,
        "target": {"part": "xc7z020clg484-1", "period_ns": 10, "light_board": BOARD},
        "policy": {k: protocol[k] for k in ("manual_order", "manual_loops", "order", "loops")},
        "chain": {"frozen": [85, True, 0], "budget": [85, False, 0]},
        "bambu_flags": {a: ARMS[a] for a in BAMBU},
        "frontend_tools": {
            tool: subprocess.check_output([tool, "--version"], text=True).splitlines()[0]
            for tool in ("clang", "clang++", "clang-format")
        },
        "harness_sha256": {
            str(p.relative_to(ROOT)): hashfile(p)
            for p in [
                Path(__file__),
                *(
                    OPS / n
                    for n in (
                        "paper_loop_flow.py",
                        "paper_order_flow.py",
                        "paper_joint_pipelines.py",
                        "chain_search.py",
                        "paper_final_arrays.py",
                    )
                ),
            ]
        },
    }
    write_json(run / "static_holdout_20261203.json", data)
    if not data["passed"]:
        raise SystemExit(f"正式门槛未通过，完整记录位于 {run}")
    dest = run / "kernels"
    dest.mkdir()
    write_json(dest / "manifest.json", manifest)
    for n in selected:
        shutil.copyfile(run / "input" / n / (n + ".c"), dest / (n + ".c"))
    (run / "static_holdout_20261203.md").write_text(render(data))
    if args.publish:
        extra = {p.stem for p in (HERE / "kernels").glob("*.c")} - set(selected)
        if extra:
            raise ValueError(f"交付目录已有其他源文件 {extra}")
        shutil.copytree(dest, HERE / "kernels", dirs_exist_ok=True)
        for ext in ("json", "md"):
            shutil.copyfile(
                run / ("static_holdout_20261203." + ext), HERE / ("static_holdout_20261203." + ext)
            )
    print(run, selected, flush=True)


if __name__ == "__main__":
    main()

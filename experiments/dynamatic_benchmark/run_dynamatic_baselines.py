#!/usr/bin/env python3
"""Screen the pinned sources, compile the four Dynamatic baselines and verify one native transaction."""
import argparse
from collections import Counter
from itertools import combinations
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import hashlib
import fcntl
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import subprocess
import tempfile
import time

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
RUN = ROOT / "runs/dynamatic_benchmark_20261202"
SETUP = ROOT / "runs/dynamatic_setup_20261202"
DYN = SETUP / "src/dynamatic"
OUTLSQ = ROOT / "benchmarks/hls_scheduling_2024_2026/sources/dynamic_outlsq26/integration-test"
ARCHIVE = HERE / "dynamatic_baselines_20261202.json"
GROUPS = {
    "A": "atax bicg covariance gemm gemver jacobi_1d_imper kernel_2mm matvec",
    "B": "fir iir dct cordic",
    "C": "histogram gsum gsumif if_loop_add insertion_sort binary_search",
}
FAMILY = {k: g for g, names in GROUPS.items() for k in names.split()}
FAMILY.update(if_loop_1="C", loop_array="C", matrix_power="C", gaussian="B", threshold="C", spmv="C")
CONFIGS = {"on_merges_auto": "on-merges", "fpga20_auto": "fpga20",
           "fpl22_auto": "fpl22", "on_merges_mc": "on-merges"}
# Formal array outputs, including writes hidden behind misleading typedefs (e.g. iir.y).
OUTPUTS = {"atax": "y tmp", "bicg": "s q", "covariance": "data symmat mean", "gemver": "a w x",
           "jacobi_1d_imper": "A B", "kernel_2mm": "tmp D", "matvec": "out", "fir": "",
           "iir": "y", "insertion_sort": "A", "binary_search": "", "if_loop_1": "",
           "loop_array": "c", "matrix_power": "mat", "gaussian": "a", "threshold": "red green blue", "spmv": "out"}
# Objects uninitialized in the native main, fully assigned before use by the kernel.
ZERO_BEFORE = {"covariance": ("symmat", "mean"), "kernel_2mm": ("tmp",), "matvec": ("out",)}
# New candidates use the pinned upstream tree exclusively.
SUPPLEMENT = {
    "A": "matrix kernel_3mm trisolv pivot triangular ii_nested_int",
    "B": "cnn complexdiv factorial gcd iterative_division iterative_sqrt newton_raphson image_resize "
         "polyn_mult sobel stencil_2d video_filter vector_rescale sumi3_mem mul_example",
    "C": "if_loop_2 if_loop_3 loop_path if_convert kmp while_loop_1 while_loop_2 while_loop_3 path_profiling simple_example_1 "
         "divergent_paths nested_conditionals_1 nested_conditionals_2 nested_loop single_loop wrap_if",
}
NEW_KERNELS = {k: group for group, names in SUPPLEMENT.items() for k in names.split()}
FAMILY.update(NEW_KERNELS)
OUTPUTS.update(matrix="outC", kernel_3mm="E F G", trisolv="x", pivot="x", triangular="a", ii_nested_int="sums",
               cnn="C output", complexdiv="c_i c_r", image_resize="a", polyn_mult="out", sobel="out",
               stencil_2d="sol", video_filter="pixelR pixelG pixelB", vector_rescale="a", mul_example="a",
               loop_path="c", divergent_paths="a b", nested_conditionals_1="a", nested_conditionals_2="a",
               nested_loop="c", single_loop="c", wrap_if="a b", path_profiling="a b", simple_example_1="a", if_convert="b", kmp="kmpNext", while_loop_1="a", while_loop_2="a", while_loop_3="a")
for name in "factorial gcd iterative_division iterative_sqrt newton_raphson sumi3_mem if_loop_2 if_loop_3".split():
    OUTPUTS[name] = ""
ZERO_BEFORE.update(matrix=("outC",), trisolv=("x",), ii_nested_int=("sums",), cnn=("output",),
                   complexdiv=("c_i","c_r"), loop_path=("c",), stencil_2d=("sol",))
PHYSICAL_SELECTION = ["fir", "bicg", "atax", "matvec", "binary_search", "if_loop_1", "iir", "insertion_sort", "loop_path"]
PHYSICAL_CONFIGS = list(CONFIGS)
RESERVE = 19 * 2**30


def rel(path):
    return str(path.relative_to(ROOT))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def put(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False) as f:
        json.dump(obj, f, ensure_ascii=False, indent=2, allow_nan=False)
        f.write("\n")
    if path.parent == HERE:
        os.chmod(f.name, 0o644)
    os.replace(f.name, path)


def read(path):
    return json.loads(path.read_text())


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def space():
    free = shutil.disk_usage("/").free
    with (RUN / "space.tsv").open("a") as f:
        f.write(f"{now()}\t{free}\n")
    if free < RESERVE:
        raise RuntimeError(f"disk_guard: {free} bytes free")
    return free


def command(argv, cwd, logfile, seconds, *, env=None, stdout=None):
    """Bound the entire process group, including solver children. Sample root free bytes."""
    space()
    argv = list(map(str, argv))
    with logfile.open("w") as log:
        log.write(f"{now()} cwd={cwd}\n$ {shlex.join(argv)}\n")
        log.flush()
        begin = time.monotonic()
        p = subprocess.Popen(argv, cwd=cwd, env=env, stdout=log if stdout is None else stdout,
                             stderr=log, start_new_session=True)
        try:
            while True:
                left = seconds - (time.monotonic() - begin)
                if left <= 0:
                    raise TimeoutError(f"wall_timeout after {seconds} s")
                try:
                    rc = p.wait(timeout=min(1.5, left))
                    break
                except subprocess.TimeoutExpired:
                    space()
        except BaseException as e:
            os.killpg(p.pid, signal.SIGKILL)
            p.wait()
            log.write(f"\n{now()} {e}\n")
            raise
        log.write(f"\n{now()} exit={rc} seconds={time.monotonic()-begin:.3f}\n")
    if rc:
        raise RuntimeError(f"exit={rc}: {rel(logfile)}")


def launcher():
    """Relocate only writable mounts in the validated Ubuntu/GHDL launcher."""
    (RUN / "tmp").mkdir(parents=True, exist_ok=True)
    (RUN / "home").mkdir(exist_ok=True)
    original = (SETUP / "scripts/in-env").read_text()
    changes = [('root=$(cd "$(dirname "$0")/.." && pwd)', 'root=' + shlex.quote(str(SETUP))),
               ('--bind "$root/build/noble" /', '--ro-bind "$root/build/noble" /'),
               ('--bind "$root" "$root"', f'--bind "{RUN}" "{RUN}"'),
               ('"$root/tmp"', f'"{RUN}/tmp"'), ('$root/build/home', str(RUN / "home"))]
    for old, new in changes:
        if old not in original:
            raise ValueError("Unexpected setup launcher: " + old)
        original = original.replace(old, new)
    # assert(__FILE__) can retain the frontend path as a global byte array in CF.
    # Give each private namespace the same path, backed by its own real attempt.
    (RUN / "compiler-work").mkdir(exist_ok=True)
    original = original.replace("exec bwrap", 'case_mount=()\nif [[ -n "${DYN_BENCH_CASE:-}" ]]; then\n'
                                f'  case_mount=(--bind "$DYN_BENCH_CASE" "{RUN}/compiler-work")\n'
                                'fi\nexec bwrap')
    original = original.replace(f'--bind "{RUN}" "{RUN}"', f'--bind "{RUN}" "{RUN}" "${{case_mount[@]}}"')
    # Only the native C++ profiling executable needs deterministic initial contents
    # for output-only arrays in three original mains. HLS passes use the upstream flags.
    original = original.replace('fi\nexec bwrap', 'fi\nif [[ -n "${DYN_BENCH_PROFILE_SCRIPT:-}" ]]; then\n'
                                f'  case_mount+=(--ro-bind "$DYN_BENCH_PROFILE_SCRIPT" "{DYN}/tools/dynamatic/scripts/compile.sh")\n'
                                'fi\nexec bwrap')
    wrapper = RUN / "in-env"
    with tempfile.NamedTemporaryFile("w", dir=RUN, delete=False) as f:
        f.write(original)
        os.fchmod(f.fileno(), 0o755)
    os.replace(f.name, wrapper)
    return wrapper


def floating_point_evidence(files):
    """Inspect uses of types and floating literals; shared headers can declare unused aliases."""
    code = {p: re.sub(r"/\*.*?\*/|//[^\n]*", lambda m: "\n" * m[0].count("\n"),
                      p.read_text(), flags=re.S) for p in files}
    typedef = re.compile(r"\btypedef\s+(\w+)\s+(\w+)\s*;")
    aliases = {a: t for src in code.values() for t,a in typedef.findall(src)}
    floating = {"float", "double"}
    while any(t in floating and a not in floating for a,t in aliases.items()):
        floating.update(a for a,t in aliases.items() if t in floating)
    pattern = re.compile(r"\b(?:" + "|".join(sorted(floating)) + r")\b|\b\d+\.\d+\b|\b\d+[eE][+-]?\d+\b")
    evidence = []
    for p,src in code.items():
        without_aliases = typedef.sub(lambda m: "\n" * m[0].count("\n"), src)
        for i,line in enumerate(without_aliases.splitlines(), 1):
            if pattern.search(line):
                evidence.append(f"{p.name}:{i}: {line.strip()}")
                break
    return evidence


def screen(k):
    versions = []
    for base in ([DYN / "integration-test"] if k in NEW_KERNELS else [OUTLSQ, DYN / "integration-test"]):
        c = base / k / (k + ".c")
        if not c.is_file():
            continue
        files = [c, *sorted(c.parent.glob("*.h"))]
        evidence = floating_point_evidence(files)
        versions.append({"source": rel(c), "sha256": {p.name: digest(p) for p in files},
                         "floating_point_evidence": evidence})
    chosen = next((v for v in versions if not v["floating_point_evidence"]), None)
    info = {"family": FAMILY[k], "original_candidate": any(k in x.split() for x in GROUPS.values()),
            "versions": versions, "source": chosen["source"] if chosen else None,
            "sha256": chosen["sha256"] if chosen else None}
    put(RUN / k / "screen.json", info)
    return info


def rtl_files(hdl):
    return sorted(p for p in hdl.iterdir() if p.suffix in {".v", ".sv", ".vhd", ".vhdl"})


def manifest(files):
    return "".join(f"{digest(p)}  {p.name}\n" for p in sorted(files))


def compile_case(k, cfg, info, limit):
    parent = RUN / k
    job = Path(tempfile.mkdtemp(prefix=cfg + "-", dir=parent))
    result = {"status": "screened_noninteger", "log": rel(parent / "screen.json"),
              "job": rel(job), "handshake_transformed_sha256": None,
              "cf_consumed_pragmarkers_sha256": None, "rtl_sha256": None, "buffers": None,
              "lsq": None, "no_timing_model": None, "ghdl_converted": None, "cycles": None}
    if not info["source"]:
        result["reason"] = "两个来源中无纯整数实现，见源码筛查证据"
        return result
    src = ROOT / info["source"]
    for name in info["sha256"]:
        shutil.copyfile(src.with_name(name), job / name)
    extra = " --disable-lsq" if cfg == "on_merges_mc" else ""
    script = job / "run.dyn"
    script.write_text(f"set-dynamatic-path {DYN}\nset-src {RUN}/compiler-work/{src.name}\nset-output-dir build\n"
                      f"set-clock-period 10\ncompile --buffer-algorithm {CONFIGS[cfg]} --milp-solver cbc{extra}\n"
                      "write-hdl --hdl verilog\nexit\n")
    env = {**os.environ, "DYN_BENCH_CASE": str(job)}
    if k in ZERO_BEFORE and cfg in ("fpga20_auto", "fpl22_auto"):
        upstream = (DYN / "tools/dynamatic/scripts/compile.sh").read_text()
        marker = '"$CLANGXX_BIN" "$SRC_DIR/$KERNEL_NAME.c" -D PRINT_PROFILING_INFO'
        if upstream.count(marker) != 1:
            raise ValueError("upstream native profiler command changed")
        adapted = job / "profile-zero-init.sh"
        adapted.write_text(upstream.replace(marker, marker + " -ftrivial-auto-var-init=zero"))
        adapted.chmod(0o755)
        env["DYN_BENCH_PROFILE_SCRIPT"] = str(adapted)
        result["profiler_zero_init_script_sha256"] = digest(adapted)
    log = job / "compile.log"
    result["log"] = rel(log)
    try:
        command([RUN / "in-env", DYN / "bin/dynamatic", "--exit-on-failure", "--run=" + str(script)],
                job, log, limit, env=env)
        hdl = job / "build/hdl"
        if not (hdl / f"{k}.v").stat().st_size:
            raise ValueError("empty top")
        files = rtl_files(hdl)
        (job / "rtl.sha256").write_text(manifest(files))
        result.update(status="compiled", rtl_sha256=digest(job / "rtl.sha256"),
                      lsq=any(p.stem.startswith("handshake_lsq_") for p in files),
                      vhdl=[p.name for p in files if p.suffix in (".vhd", ".vhdl")],
                      ghdl_converted=False)
    except (RuntimeError, TimeoutError, ValueError, OSError) as e:
        result.update(status="compile_timeout" if isinstance(e, TimeoutError) else "compile_failure",
                      reason=str(e))
    comp = job / "build/comp"
    for stage in ("cf_consumed_pragmarkers", "handshake_transformed", "handshake_buffered"):
        p = comp / (stage + ".mlir")
        if p.is_file() and p.stat().st_size:
            result[stage + "_sha256"] = digest(p)
            if stage == "handshake_buffered":
                result["buffers"] = len(re.findall(r'=\s*"?(?:handshake\.)?buffer\b', p.read_text()))
    msg = log.read_text(errors="replace") if log.exists() else ""
    result["no_timing_model"] = len(re.findall(r"warning:[^\n]*no timing model", msg, re.I))
    if result["status"].startswith("compile_"):
        causes = [s.strip() for s in msg.splitlines() if re.search(
            r"error:|\[FATAL\]|Assertion .*failed|terminate called|what\(\)|not supported|wall_timeout", s, re.I)]
        result["diagnostics"] = [s[:550] for s in causes[:7]]
        if result["status"] == "compile_timeout" and "Running smart buffer placement" in msg and not result.get("handshake_buffered_sha256"):
            result["status"] = "buffer_placement_timeout"
    return result


def driver():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel", nargs="+", choices=FAMILY, default=list(FAMILY))
    parser.add_argument("--config", nargs="+", choices=CONFIGS, default=list(CONFIGS))
    parser.add_argument("--jobs", type=int, default=6)
    parser.add_argument("--compile-timeout", type=int, default=300)
    parser.add_argument("--sim-timeout", type=int, default=240)
    parser.add_argument("--cycle-limit", type=int, default=500000)
    parser.add_argument("--backend", choices=["xsim", "iverilog"], default="xsim")
    parser.add_argument("--phase", choices=["all", "compile", "simulate", "cross", "lowered", "startup", "collect"], default="all")
    parser.add_argument("--refresh-backend", action="store_true", help="replay compiled RTL lacking a result from the selected backend")
    parser.add_argument("--pending", action="store_true",
                        help="simulate available compiled records only (for resuming a split run)")
    args = parser.parse_args()
    if (args.pending or args.refresh_backend) and args.phase != "simulate":
        parser.error("--pending/--refresh-backend require --phase simulate")
    if min(args.jobs, args.compile_timeout, args.sim_timeout, args.cycle_limit) < 1:
        parser.error("positive jobs and limits required")
    launcher()
    if args.phase == "collect":
        collect()
        return
    if args.phase == "startup":
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            list(pool.map(lambda p: startup_control(*p, args.sim_timeout),
                          (p for p in STARTUP_CASES if p[0] in args.kernel and p[1] in args.config)))
        return
    if args.phase == "lowered":
        pairs = [(k,c) for k in args.kernel for c in args.config
                 if (RUN / k / ("cross_" + c + ".json")).is_file()
                 and read(RUN / k / ("cross_" + c + ".json"))["native_vhdl"]]
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            list(pool.map(lambda pair: converted_control(*pair, args.sim_timeout), pairs))
        return
    if args.phase == "cross":
        pairs = [(k,c) for k in args.kernel for c in CROSS_CASES.get(k, []) if c in args.config]
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            list(pool.map(lambda pair: cross_simulate(*pair, args.sim_timeout), pairs))
        return
    screens = {k: screen(k) for k in args.kernel}
    native_errors = {}
    if args.phase in ("all", "simulate"):
        for k in args.kernel:
            golden_file = RUN / k / "golden.json"
            if screens[k]["source"] and not (golden_file.exists() and
                                               read(golden_file)["source_sha256"] == screens[k]["sha256"]):
                try:
                    prepare_golden(k, screens[k])
                except (ValueError, RuntimeError, TimeoutError, OSError) as e:
                    native_errors[k] = str(e)
                    put(RUN / k / "native_error.json", {"reason": str(e)})
    def work(pair):
        k, cfg = pair
        record = RUN / k / (cfg + ".json")
        if args.phase != "simulate":
            result = compile_case(k, cfg, screens[k], args.compile_timeout)
            result["compile_limit_s"] = args.compile_timeout
            put(ROOT / result["job"] / "compile_result.json", result)
            put(record, result)
        else:
            if args.refresh_backend and record.exists():
                prev = read(record)
                if prev.get("backend") == args.backend or prev["status"] == "native_failure":
                    return
            if args.pending and (not record.exists() or read(record)["status"] != "compiled"):
                return
            result = read(ROOT / read(record)["job"] / "compile_result.json")
        if args.phase != "compile" and result["status"] == "compiled":
            if k in native_errors:
                result.update(status="native_failure", reason=native_errors[k], native_log=rel(RUN / k / "native_error.json"))
            else:
                simulate(k, result, args.sim_timeout, args.cycle_limit, args.backend)
            put(record, result)
        print(k, cfg, result["status"], result.get("cycles"), flush=True)
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        list(pool.map(work, ((k, cfg) for k in args.kernel for cfg in args.config)))
    if args.phase != "compile":
        collect()


def signature_of(k, src):
    signature = re.search(r"^\s*(int|void|unsigned)\s+" + k + r"\s*\(([^)]*)\)\s*\{", src.read_text(), re.M)
    ret, arguments = signature.groups()
    arrays, scalars, names = [], [], []
    for decl in arguments.split(","):
        name = re.search(r"(\w+)\s*(?:\[[^]]*\]\s*)*$", decl.strip())[1]
        names.append(name)
        (arrays if "[" in decl else scalars).append(name)
    return ret, names, arrays, scalars


def prepare_golden(k, info):
    src = ROOT / info["source"]
    ret, names, arrays, scalars = signature_of(k, src)
    # Preserve native main, including srand/rand and argument order. sizeof is evaluated
    # at its original call site, before array-to-pointer decay.
    g = Path(tempfile.mkdtemp(prefix="native-", dir=RUN / k))
    inc = g / "include/dynamatic"
    inc.mkdir(parents=True)
    validated = (SETUP / "scripts/native/dynamatic/Integration.h").read_text()
    probe = validated[:validated.index("#define DUMP")]
    ops = [f"memset(arg_{a}, 0, sizeof(arg_{a}));" for a in ZERO_BEFORE.get(k, ())]
    def dump(kind, name, arg):
        if k == "kmp" and name in ("pattern", "input"):
            return (f'do {{ uint32_t expanded[sizeof({arg})]; '
                    f'for (size_t i = 0; i < sizeof({arg}); ++i) expanded[i] = (unsigned char){arg}[i]; '
                    f'dump_words("{kind}_{name}.hex", expanded, sizeof(expanded)); }} while (0);')
        return f'dump_words("{kind}_{name}.hex", &({arg}), sizeof({arg}));'
    for a in names:
        ops.append(dump("input", a, "arg_" + a))
    params = ", ".join("arg_" + a for a in names)
    call = f"kernel({params});"
    ops.append(call if ret == "void" else "uint32_t returned = " + call)
    if ret != "void":
        ops.append(dump("expected", "result", "returned"))
    for a in arrays:
        ops.append(dump("expected", a, "arg_" + a))
    (inc / "Integration.h").write_text(probe + f"#define CALL_KERNEL(kernel, {params}) do {{ " +
                                      " ".join(ops) + " } while (0)\n")
    bounds_flags = ["-fsanitize=bounds", "-fno-sanitize-recover=bounds"] if k in NEW_KERNELS else []
    command(["/usr/bin/gcc", "-std=c11", "-O2", "-fwrapv", *bounds_flags, "-I", g / "include", src, "-o", g / "native"],
            g, g / "gcc.log", 30, env={**os.environ, "TMPDIR": str(g)})
    command([g / "native"], g, g / "native.log", 30)
    outputs = OUTPUTS[k].split() + ([] if ret == "void" else ["result"])
    words = [w for n in outputs for w in (g / f"expected_{n}.hex").read_text().splitlines()]
    for prefix in ("input", "expected"):
        (g / (prefix + ".sha256")).write_text(manifest(g.glob(prefix + "_*.hex")))
    golden = {"dir": rel(g), "arrays": arrays, "scalars": scalars, "outputs": outputs,
              "zero_initialized": list(ZERO_BEFORE.get(k, ())), "reference_output_words": len(words),
              "non_zero_output_words": sum(int(w, 16) != 0 for w in words),
              "input_sha256": digest(g / "input.sha256"), "expected_sha256": digest(g / "expected.sha256"),
              "native_probe_sha256": digest(inc / "Integration.h"), "source_sha256": info["sha256"]}
    put(RUN / k / "golden.json", golden)


def testbench(k, top, golden, limit):
    g = ROOT / golden["dir"]
    header = top.read_text().split(f"module {k}(", 1)[1].split(");", 1)[0]
    ports = {}
    for field in header.split(","):
        d, width, name = re.fullmatch(r"\s*(input|output)\s+(?:wire\s+)?(\[[^]]+\])?\s*(\w+)\s*", field).groups()
        ports[name] = (d, width or "")
    starts = [n[:-6] for n, (d, _) in ports.items() if n.endswith("_valid") and d == "input"]
    ends = [n[:-6] for n, (d, _) in ports.items() if n.endswith("_valid") and d == "output"]
    mems = sorted(n[:-9] for n in ports if n.endswith("_loadData"))
    scalars = golden["scalars"]
    returns = "result" in golden["outputs"]
    if (set(mems) != set(golden["arrays"]) or
        set(starts) != {"start", *scalars, *(m + "_start" for m in mems)} or
        set(ends) != {"end", *(m + "_end" for m in mems)} | ({"out0"} if returns else set())):
        raise ValueError(f"unexpected handshake interface {starts} {ends} {mems}")
    sv = ["`timescale 1ns/1ps", "module tb;"]
    for n, (d, width) in ports.items():
        if d == "output":
            sv.append(f"wire {width} {n};")
        elif n in scalars:
            value = (g / f"input_{n}.hex").read_text().strip()
            sv.append(f"reg {width} {n} = 32'h{value};")
        elif n in ("clk", "rst") or n.endswith(("_valid", "_ready", "_loadData")):
            sv.append(f"reg {width} {n} = {int(n == 'rst' or n.endswith('_ready'))};")
        else:
            raise ValueError("unexpected top input " + n)
    sv += [f"{k} dut(.*);", "always #5 clk = ~clk;", "integer tick = 0, start_tick = -1, fd, i;",
           "reg [31:0] result;"]
    sv += ["integer last_external_edge = 0;"]
    for m in mems:
        path = g / f"input_{m}.hex"
        count = len(path.read_text().splitlines())
        sv.append(f"""
integer reads_{m} = 0, writes_{m} = 0;
reg [31:0] mem_{m}[0:{count-1}];
initial $readmemh("{path}", mem_{m});
always @(posedge clk) if (!rst) begin
  if ({m}_loadEn) begin
    reads_{m} <= reads_{m} + 1;
    if ((^{m}_loadAddr === 1'bx) || {m}_loadAddr >= {count}) $fatal(1,"Bad load {m}");
    if ({m}_storeEn && {m}_storeAddr == {m}_loadAddr)
      {m}_loadData <= {m}_storeData;
    else {m}_loadData <= mem_{m}[{m}_loadAddr];
  end
  if ({m}_storeEn) begin
    writes_{m} <= writes_{m} + 1;
    if ((^{m}_storeAddr === 1'bx) || {m}_storeAddr >= {count} ||
        (^{m}_storeData === 1'bx)) $fatal(1,"Bad store {m}");
    mem_{m}[{m}_storeAddr] <= {m}_storeData;
  end
end""")
    sv += [f"reg got_{e} = 0;" for e in ends]
    sv += ["initial begin", "  repeat (4) @(negedge clk);", "  rst = 0;"]
    sv += [f"  {s}_valid = 1;" for s in starts]
    sv += ["end", "always @(posedge clk) if (!rst) begin", "  tick = tick + 1;"]
    activity = [f"({s}_valid && {s}_ready)" for s in starts + ends]
    activity += [f"({m}_loadEn || {m}_storeEn)" for m in mems]
    sv.append("  if (" + " || ".join(activity) + ") last_external_edge = tick;")
    for s in starts:
        sv += [f"  if ({s}_valid && {s}_ready) begin", f"    {s}_valid <= 0;"]
        if s == "start":
            sv.append("    start_tick = tick;")
        sv.append("  end")
    for e in ends:
        sv += [f"  if ({e}_valid && {e}_ready) begin",
               f'    if (got_{e}) $fatal(1,"Duplicate {e}");', f"    got_{e} = 1;"]
        if e == "out0":
            sv.append("    result = out0;")
        sv.append("  end")
    sv += ["  if (" + " && ".join("got_" + e for e in ends) + ") begin", "    #1;",
           "    if (start_tick < 0 || " + " || ".join(s + "_valid" for s in starts) +
           ') $fatal(1,"Missing input acceptance");']
    if returns:
        sv += ['    fd = $fopen("actual_result.hex","w"); $fdisplay(fd,"%08x",result); $fclose(fd);']
    for m in mems:
        sv += [f'    fd = $fopen("actual_{m}.hex","w");',
               f'    for (i=0; i<$size(mem_{m}); i=i+1) $fdisplay(fd,"%08x",mem_{m}[i]);',
               '    $fclose(fd);']
    sv += ['    $display("COMPLETE start=%0d last=%0d elapsed=%0d",start_tick,tick,tick-start_tick);',
           "    $finish;", f"  end else if (tick >= {limit}) begin",
           '    $display("LAST_EXTERNAL_EDGE %0d",last_external_edge);']
    sv += [f'    $display("CHANNEL {e} received=%0d",got_{e});' for e in ends]
    sv += [f'    $display("MEM {m} reads=%0d writes=%0d",reads_{m},writes_{m});' for m in mems]
    sv += ['    $fatal(1,"CYCLE_LIMIT tick=%0d", tick);', "  end", "end", "endmodule"]
    return "\n".join(sv) + "\n"


def replay_setup_wrapper(k, hdl, golden, sim, timeout, r):
    """Run the unchanged acceptance simulator on its supported array-only, returning ABI."""
    wrapper = SETUP / "scripts/simulate.py"
    workspace = sim / "setup-wrapper"
    case = workspace / "case"
    case.mkdir(parents=True)
    (case / "hdl").symlink_to(hdl)
    ref = workspace / "golden"
    ref.mkdir()
    for p in golden.glob("*.hex"):
        (ref / p.name).symlink_to(p)
    (ref / "inputs.sha256").symlink_to(golden / "input.sha256")
    # Its GHDL command finds in-env next to __file__. Redirect only that mount launcher.
    (workspace / "in-env").symlink_to(RUN / "in-env")
    shutil.copyfile(wrapper, workspace / "simulate.py")
    log = workspace / "replay.log"
    command(["/usr/bin/python3", workspace / "simulate.py", k, case], workspace, log, timeout)
    replay = read(case / "sim/result.json")
    if (replay["cycles"] != r["cycles"] or replay["rtl_sha256"] != r["rtl_sha256"] or
        {n:v["actual_sha256"] for n,v in replay["checked_arrays_and_return"].items()} !=
        {n:v["actual_sha256"] for n,v in r["checks"].items()}):
        raise ValueError("setup simulator replay disagrees with extended transaction monitor")
    return {"script_sha256": digest(wrapper), "cycles": replay["cycles"], "log": rel(log),
            "result": rel(case / "sim/result.json")}


def simulate(k, r, timeout, limit, backend="xsim"):
    job = ROOT / r["job"]
    sim = Path(tempfile.mkdtemp(prefix="sim-", dir=job))
    hdl = job / "build/hdl"
    golden = read(RUN / k / "golden.json")
    g = ROOT / golden["dir"]
    r.update(sim_dir=rel(sim), golden_dir=rel(g), input_sha256=golden["input_sha256"],
             expected_sha256=golden["expected_sha256"], cycle_limit=limit, sim_wall_limit_s=timeout,
             checked_words=None, matched_words=None, non_zero_output_words=None,
             output_words=golden["reference_output_words"], timed_out=False, ghdl_logs=[])
    stage = "testbench"
    try:
        for prefix in ("input", "expected"):
            actual_manifest = manifest(g.glob(prefix + "_*.hex"))
            if hashlib.sha256(actual_manifest.encode()).hexdigest() != golden[prefix + "_sha256"]:
                raise ValueError("native vector manifest mismatch: " + prefix)
        if any(digest(job / name) != h for name, h in golden["source_sha256"].items()):
            raise ValueError("native/RTL source mismatch")
        (sim / "tb.sv").write_text(testbench(k, hdl / (k + ".v"), golden, limit))
        r["backend"] = backend
        r["tb_sha256"] = digest(sim / "tb.sv")
        if hashlib.sha256(manifest(rtl_files(hdl)).encode()).hexdigest() != r["rtl_sha256"]:
            raise ValueError("RTL manifest mismatch")
        if backend == "xsim":
            stage = "xsim"
            log = run_xsim(k, hdl, rtl_files(hdl), sim, timeout, r, trace=False)
            stage = "simulation"
            if re.search(r"^Fatal:", log.read_text(), re.M | re.I):
                raise ValueError("XSim testbench fatal")
        else:
            stage = "ghdl"
            vhdl = {p for p in rtl_files(hdl) if p.suffix in (".vhd", ".vhdl")}
            files = [p for p in rtl_files(hdl) if p not in vhdl]
            covered = set()
            for p in sorted(vhdl):
                if p.stem.endswith("_core"):
                    continue
                core = p.with_name(p.stem + "_core.vhd")
                target = sim / (p.stem + ".v")
                log = sim / (p.stem + ".ghdl.log")
                r["ghdl_logs"].append(rel(log))
                with target.open("w") as f:
                    command([RUN / "in-env", "ghdl-mcode", "synth", "--std=08", "--out=verilog",
                             core, p, "-e", p.stem], sim, log, timeout, stdout=f)
                covered.update((core, p))
                files.append(target)
            if covered != vhdl:
                raise ValueError("incomplete VHDL coverage")
            r["ghdl_converted"] = bool(covered)
            stage = "iverilog"
            command(["/usr/bin/iverilog", "-g2012", "-s", "tb", "-o", "rtl.vvp", "tb.sv", *files],
                    sim, sim / "iverilog.log", timeout, env={**os.environ, "TMPDIR": str(sim)})
            stage = "simulation"
            log = sim / "vvp.log"
            command(["/usr/bin/vvp", "rtl.vvp"], sim, log, timeout)
        match = re.search(r"^COMPLETE start=(\d+) last=(\d+) elapsed=(\d+)$", log.read_text(), re.M)
        if not match:
            raise ValueError("completion marker absent")
        r.update(start_edge=int(match[1]), last_edge=int(match[2]), cycles=int(match[3]))
        checks = {}
        nonzero = 0
        for expected in sorted(g.glob("expected_*.hex")):
            name = expected.stem.removeprefix("expected_")
            actual = sim / f"actual_{name}.hex"
            a, b = actual.read_text().splitlines(), expected.read_text().splitlines()
            matches = sum(x == y for x, y in zip(a, b))
            check = {"expected": len(b), "actual": len(a), "matched": matches, "actual_sha256": digest(actual)}
            if name in golden["outputs"]:
                nonzero += sum(bool(re.fullmatch("[0-9a-fA-F]{8}", x)) and int(x, 16) != 0 for x in a)
            if a != b:
                i = next((i for i, (x, y) in enumerate(zip(a,b)) if x != y), min(len(a),len(b)))
                check["first_difference"] = {"index": i, "actual": a[i:i+1], "expected": b[i:i+1]}
            checks[name] = check
        r.update(checks=checks, checked_words=sum(v["expected"] for v in checks.values()),
                 matched_words=sum(v["matched"] for v in checks.values()), non_zero_output_words=nonzero,
                 non_zero_output_fraction=nonzero / r["output_words"],
                 matched_output_words=sum(checks[n]["matched"] for n in golden["outputs"]))
        if any("first_difference" in v for v in checks.values()):
            r.update(status="output_mismatch", reason="最终数组或返回值逐字不一致，见 checks.first_difference")
        elif nonzero == 0:
            r.update(status="degenerate_output", reason="所有实际输出字均为零")
        else:
            if backend == "iverilog" and not golden["scalars"] and "result" in golden["outputs"] and r["last_edge"] <= 250000:
                stage = "setup_wrapper"
                r["setup_wrapper_check"] = replay_setup_wrapper(k, hdl, g, sim, timeout, r)
            r["status"] = "passed"
    except (OSError, RuntimeError, TimeoutError, ValueError, AttributeError) as e:
        r.update(status=stage + "_failure", reason=str(e))
        if isinstance(e, TimeoutError):
            r.update(status=stage + "_wall_timeout", timed_out=True)
        if stage == "simulation" and log.exists():
            diag = [s for s in log.read_text(errors="replace").splitlines() if s.lower().startswith("fatal:")]
            r["diagnostics"] = diag
            if any("CYCLE_LIMIT" in s for s in diag):
                r.update(status="simulation_cycle_limit", timed_out=True)
    put(sim / "comparison.json", r)


XSIM_BIN = Path("/vitis/2025.2/Vivado/bin")
CROSS_CASES = {
    "jacobi_1d_imper": ["on_merges_auto", "on_merges_mc"],
    "insertion_sort": ["on_merges_auto", "on_merges_mc"],
    "covariance": ["on_merges_auto", "on_merges_mc"],
    "if_loop_1": ["fpga20_auto", "on_merges_auto", "fpl22_auto"],
    "atax": ["on_merges_auto"], "bicg": ["on_merges_auto", "fpga20_auto"],
    "gemver": ["on_merges_auto"], "kernel_2mm": ["on_merges_auto"], "threshold": ["on_merges_auto"],
}


def run_xsim(k, hdl, files, sim, timeout, result, trace):
    vhdl = sorted((p for p in files if p.suffix in {".vhd", ".vhdl"}),
                  key=lambda p: (not p.stem.endswith("_core"), p.name))
    if trace:
        top = (hdl / (k + ".v")).read_text()
        # Observe the actual LSQ port bindings, including control-end and group allocations.
        signals = set(re.findall(r"^  (?:input|output) +(?:\[[^]]+\] )? *(\w+)", top, re.M))
        signals = {n for n in signals if n.endswith(("_valid", "_ready", "En"))}
        for block in re.findall(r"handshake_lsq_\w+\s+\w+\((.*?)\);", top, re.S):
            signals.update(re.findall(r"\.io_\w+\s*\(\s*(\w+)\s*\)", block))
        signals.update(re.findall(r"wire +(\w+_(?:ready|valid));", top) if k == "if_loop_1" else ())
        objects = " ".join("/tb/dut/" + n for n in sorted(signals))
        (sim / "run.tcl").write_text("open_vcd handshake.vcd\nlog_vcd [get_objects {" + objects
                                    + " /tb/clk /tb/rst}]\nrun all\nclose_vcd\nquit\n")
    else:
        (sim / "run.tcl").write_text("run all\nquit\n")
    stages = ([("xvhdl", ["--2008", *vhdl])] if vhdl else []) + [
        ("xvlog", [p for p in files if p not in vhdl]), ("xvlog", ["--sv", "tb.sv"]),
        ("xelab", [*(["--debug", "typical"] if trace else []), "--timescale", "1ns/1ps", "--mt", "off", "work.tb", "-s", "native_tb"]),
        ("xsim", ["native_tb", "-tclbatch", "run.tcl"])]
    logs = result["logs"] = []
    for i, (stage, args) in enumerate(stages):
        log = sim / f"{i}-{stage}.log"
        logs.append(rel(log))
        command([XSIM_BIN / stage, *args], sim, log, timeout)
    return log


def rising_samples(path):
    """Yield the settled values just before each active rising edge (10 ns clock, VCD in ps)."""
    names, values = {}, {}
    with path.open() as stream:
        for line in stream:
            if line.startswith("$var "):
                fields = line.split()
                names[fields[3]] = fields[4]
            if "$enddefinitions" in line:
                break
        for line in stream:
            line = line.strip()
            if line.startswith("#"):
                t = int(line[1:])
                if t >= 45000 and (t - 45000) % 10000 == 0:
                    yield (t - 45000) // 10000 + 1, values
            elif line and line[0] in "01xXzZ":
                values[names[line[1:]]] = line[0].lower()
            elif line.startswith("b"):
                bits, code = line[1:].split()
                values[names[code]] = bits


def handshake_evidence(k, hdl, sim):
    path = sim / "handshake.vcd"
    top = (hdl / (k + ".v")).read_text()
    interface = top.split(f"module {k}(", 1)[1].split(");", 1)[0]
    names = re.findall(r"(?:input|output)\s+(?:\[[^]]+\]\s+)?(\w+)", interface)
    channels = {n[:-6]: (n, n[:-6] + "_ready") for n in names if n.endswith("_valid")}
    enables = {n: n for n in names if n.endswith(("loadEn", "storeEn"))}
    source = {}
    for module, inst, block in re.findall(r"(handshake_lsq_\w+)\s+(\w+)\((.*?)\);", top, re.S):
        ports = dict(re.findall(r"\.io_(\w+)\s*\(\s*(\w+)\s*\)", block))
        for port in ("memStart", "ctrlEnd", "memEnd"):
            if port + "_valid" in ports and port + "_ready" in ports:
                channels[inst + "." + port] = (ports[port + "_valid"], ports[port + "_ready"])
        core = hdl / (module + "_core.vhd")
        src = core.read_text().splitlines()
        source[inst] = {"core": rel(core), "sha256": digest(core), "memEndValid": [
            {"line": i, "assignment": s.strip()} for i,s in enumerate(src, 1) if "memEndValid <=" in s]}
    events = {n: {"count": 0, "first_two_ticks": [], "last_tick": None} for n in [*channels, *enables]}
    for tick, values in rising_samples(path):
        active = [n for n,(valid,ready) in channels.items() if values[valid] == values[ready] == "1"]
        active.extend(n for n, sig in enables.items() if values[sig] == "1")
        for n in active:
            entry = events[n]
            entry["count"] += 1
            if entry["count"] <= 2:
                entry["first_two_ticks"].append(tick)
            entry["last_tick"] = tick
    return {"vcd": rel(path), "sha256": digest(path), "events": events, "core_drivers": source}


def cross_simulate(k, cfg, timeout):
    d = RUN / k
    previous = d / ("cross_" + cfg + ".json")
    if previous.exists():
        base = read(ROOT / read(previous)["reference"] / "comparison.json")
    else:
        base = read(d / (cfg + ".json"))
        if base.get("backend") == "xsim":
            base = read(ROOT / base["job"] / "compile_result.json")
            simulate(k, base, timeout, 500000, "iverilog")
    hdl = ROOT / base["job"] / "build/hdl"
    ref = ROOT / base["sim_dir"]
    golden = ROOT / base["golden_dir"]
    sim = Path(tempfile.mkdtemp(prefix="xsim-", dir=hdl.parents[1]))
    files = rtl_files(hdl)
    vhdl = sorted((p for p in files if p.suffix in {".vhd", ".vhdl"}),
                  key=lambda p: (not p.stem.endswith("_core"), p.name))
    shutil.copyfile(ref / "tb.sv", sim / "tb.sv")
    result = dict(config=cfg, dir=rel(sim), reference=rel(ref), tb_sha256=digest(sim / "tb.sv"),
                  input_sha256=base["input_sha256"], expected_sha256=base["expected_sha256"],
                  rtl_sha256=base["rtl_sha256"], native_vhdl=[p.name for p in vhdl], cycle_limit=base["cycle_limit"])
    result.update(reference_status=base["status"], reference_cycles=base["cycles"],
                  reference_log=rel(ref / "vvp.log"), reference_diagnostics=base.get("diagnostics", []))
    stage = "preflight"
    try:
        for expected, content in [(base["rtl_sha256"], manifest(files)),
                                  (base["input_sha256"], manifest(golden.glob("input_*.hex"))),
                                  (base["expected_sha256"], manifest(golden.glob("expected_*.hex")))]:
            if hashlib.sha256(content.encode()).hexdigest() != expected:
                raise ValueError("source/vector manifest mismatch")
        stage = "xsim"
        log = run_xsim(k, hdl, files, sim, timeout, result, trace=True)
        msg = log.read_text(errors="replace")
        match = re.search(r"COMPLETE start=(\d+) last=(\d+) elapsed=(\d+)", msg)
        fatal = re.search(r"^Fatal: (.+)$", msg, re.M | re.I)
        if fatal:
            result.update(status="simulation_cycle_limit" if "CYCLE_LIMIT" in fatal[1] else "simulation_failure",
                          diagnostic=fatal[1])
            last = re.search(r"LAST_EXTERNAL_EDGE (\d+)", msg)
            if last:
                result["last_external_edge"] = int(last[1])
            result["memory"] = {n: [int(a), int(b)] for n,a,b in
                                re.findall(r"^MEM (\w+) reads=(\d+) writes=(\d+)", msg, re.M)}
        elif match:
            checks = {}
            for exp in golden.glob("expected_*.hex"):
                name = exp.stem.removeprefix("expected_")
                actual = sim / ("actual_" + name + ".hex")
                checks[name] = dict(words=len(exp.read_text().splitlines()), actual_sha256=digest(actual),
                                    equal=actual.read_bytes() == exp.read_bytes())
            result.update(status="passed" if checks and all(v["equal"] for v in checks.values()) else "output_mismatch",
                          cycles=int(match[3]), checks=checks)
        else:
            raise ValueError("missing completion or fatal marker")
    except (OSError, ValueError, RuntimeError, TimeoutError) as e:
        result.update(status=stage + "_failure", reason=str(e))
    if (sim / "handshake.vcd").exists():
        result["waveform"] = handshake_evidence(k, hdl, sim)
    same = result["status"] == base["status"] and result.get("cycles") == base.get("cycles")
    if same and result["status"] == "passed":
        same = all(v["actual_sha256"] == base["checks"][n]["actual_sha256"] for n,v in result["checks"].items())
    if same and result["status"] == "simulation_failure":
        same = any(line.endswith(result["diagnostic"]) for line in base.get("diagnostics", []))
    result["matches_reference"] = same
    put(sim / "result.json", result)
    put(d / ("cross_" + cfg + ".json"), result)
    print(k, cfg, result["status"], result.get("diagnostic", result.get("cycles")), flush=True)


def converted_control(k, cfg, timeout):
    """Change only the simulator for the exact GHDL-lowered Verilog from the archived Icarus run."""
    d = RUN / k
    cross = read(d / ("cross_" + cfg + ".json"))
    ref = ROOT / cross["reference"]
    base = read(ref / "comparison.json")
    hdl = ROOT / base["job"] / "build/hdl"
    converted = sorted(ref.glob("handshake_lsq_*.v"))
    if not converted:
        raise ValueError("missing converted LSQ")
    sim = Path(tempfile.mkdtemp(prefix="xsim-lowered-", dir=hdl.parents[1]))
    shutil.copyfile(ref / "tb.sv", sim / "tb.sv")
    result = dict(dir=rel(sim), reference=rel(ref), tb_sha256=digest(sim / "tb.sv"),
                  input_sha256=cross["input_sha256"], expected_sha256=cross["expected_sha256"],
                  lowered_sha256={p.name: digest(p) for p in converted})
    try:
        files = [p for p in rtl_files(hdl) if p.suffix in {".v", ".sv"}] + converted
        log = run_xsim(k, hdl, files, sim, timeout, result, trace=False)
        msg = log.read_text()
        fatal = re.search(r"^Fatal: (.*)", msg, re.M)
        match = re.search(r"^COMPLETE .*elapsed=(\d+)", msg, re.M)
        if fatal:
            result.update(status="simulation_cycle_limit" if "CYCLE_LIMIT" in fatal[1] else "simulation_failure",
                          diagnostic=fatal[1])
        elif match:
            g = ROOT / base["golden_dir"]
            checks = {p.stem: digest(p) == digest(sim / p.name.replace("expected_", "actual_", 1))
                      for p in g.glob("expected_*.hex")}
            result.update(status="passed" if checks and all(checks.values()) else "output_mismatch",
                          cycles=int(match[1]), checks=checks)
        else:
            raise ValueError("missing terminal marker")
    except (OSError, RuntimeError, TimeoutError, ValueError) as e:
        result.update(status="xsim_failure", reason=str(e))
    put(sim / "result.json", result)
    put(d / ("lowered_" + cfg + ".json"), result)
    print(k, cfg, result["status"], result.get("cycles", result.get("diagnostic")), flush=True)


STARTUP_CASES = {
    ("if_loop_1", "fpga20_auto"): [(1, "control_merge1_outs_valid"), (101, "out0_valid")],
    ("insertion_sort", "on_merges_auto"): [(4, "A_loadEn"), (4, "A_storeEn")],
    ("jacobi_1d_imper", "on_merges_auto"): [(2, "lazy_fork1_outs_0_valid"), (5, "A_loadEn")],
}


def save_trace_comparison(k, cfg, cross, sim):
    path = sim / "handshake.vcd"
    other = ROOT / cross["waveform"]["vcd"]
    samples = []
    targets = STARTUP_CASES[k,cfg]
    for (tick,a),(t,b) in zip(rising_samples(path), rising_samples(other)):
        if tick != t:
            raise ValueError("waveform edge mismatch")
        for want,sig in targets:
            if want == tick:
                samples.append({"tick": tick, "signal": sig, "icarus": a[sig], "xsim": b[sig]})
        if len(samples) == len(targets):
            break
    if len(samples) != len(targets):
        raise ValueError("incomplete trace")
    put(RUN / k / ("icarus_trace_" + cfg + ".json"),
        {"vcd": rel(path), "sha256": digest(path), "xsim_vcd": rel(other), "samples": samples,
         "observer": rel(sim / "observer.sv"), "tb_sha256": digest(sim / "tb.sv"),
         "log": rel(sim / "vvp.log")})


def startup_control(k, cfg, timeout):
    """Perform one passive trace replay and one diagnostic-only combinational process substitution."""
    d = RUN / k
    cross = read(d / ("cross_" + cfg + ".json"))
    ref = ROOT / cross["reference"]
    hdl = ref.parent / "build/hdl"
    g = ROOT / read(ref / "comparison.json")["golden_dir"]
    for mode in ("wave", "startup"):
        sim = Path(tempfile.mkdtemp(prefix="icarus-" + mode + "-", dir=ref.parent))
        shutil.copyfile(ref / "tb.sv", sim / "tb.sv")
        files = [p for p in rtl_files(hdl) if p.suffix in {".v", ".sv"}] + sorted(ref.glob("handshake_lsq_*.v"))
        roots = ["-s", "tb"]
        if mode == "wave":
            observer = sim / "observer.sv"
            observer.write_text('`timescale 1ns/1ps\nmodule observe; initial begin '
                                '$dumpfile("handshake.vcd"); $dumpvars(1,tb.dut); #1600; $dumpoff; end endmodule\n')
            files.append(observer)
            roots.extend(["-s", "observe"])
        else:
            original = hdl / "merge_notehb_dataless.v"
            copy = sim / original.name
            code = original.read_text()
            if code.count("always @(*) begin") != 1:
                raise ValueError("merge primitive changed")
            copy.write_text(code.replace("always @(*) begin", "always_comb begin"))
            files[files.index(original)] = copy
        command(["iverilog", "-g2012", *roots, "-o", "rtl.vvp", "tb.sv", *files], sim, sim / "iverilog.log", timeout)
        log = sim / "vvp.log"
        try:
            command(["vvp", "rtl.vvp"], sim, log, timeout)
        except RuntimeError:
            if "FATAL:" not in log.read_text():
                raise
        if mode == "wave":
            save_trace_comparison(k, cfg, cross, sim)
        else:
            msg = log.read_text()
            marker = re.search(r"^(COMPLETE .*elapsed=(\d+)|FATAL:.*)$", msg, re.M)
            if not marker:
                raise ValueError("missing diagnostic terminal marker")
            checks = {p.stem: digest(p) == digest(sim / p.name.replace("expected_", "actual_", 1))
                      for p in g.glob("expected_*.hex")} if marker[2] else {}
            put(d / ("startup_" + cfg + ".json"),
                {"dir": rel(sim), "patch": "merge_notehb_dataless.v: always @(*) -> always_comb",
                 "original_sha256": digest(original), "diagnostic_sha256": digest(copy), "tb_sha256": digest(sim / "tb.sv"),
                 "log": rel(log), "terminal": marker[1], "cycles": int(marker[2]) if marker[2] else None, "checks": checks})


def toolchain():
    d = RUN / "toolchain"
    d.mkdir(exist_ok=True)
    probes = {
        "dynamatic_commit": (["git", "-C", DYN, "rev-parse", "HEAD"], r"^([0-9a-f]{40})$"),
        "xsim": ([XSIM_BIN / "xelab", "--version"], r"Vivado Simulator[^\n]*?([0-9]{4}\.[0-9]+)"),
        "cbc": ([RUN / "in-env", "cbc", "-stop"], r"^Version:\s*(\S+)"),
        "gcc": (["/usr/bin/gcc", "-dumpfullversion"], r"^(\d+[.\d]+)$"),
        "iverilog": (["/usr/bin/iverilog", "-V"], r"^Icarus Verilog version ([^\n]+)"),
        "ghdl": ([RUN / "in-env", "ghdl-mcode", "--version"], r"^(GHDL [^\n]+)"),
    }
    versions = {}
    for name, (argv, pattern) in probes.items():
        log = d / (name + ".log")
        command(argv, d, log, 20)
        versions[name] = re.search(pattern, log.read_text(), re.M)[1].strip()
    if versions["dynamatic_commit"] != "3206ef128e2a4727e7a67d7d0be0d4821ea8083d" or versions["cbc"] != "2.10.12":
        raise ValueError("unexpected Dynamatic or CBC version")
    return dict(versions, log_dir=rel(d), integration_h_sha256=digest(DYN / "include/dynamatic/Integration.h"),
                dynamatic_binary_sha256=digest(DYN / "bin/dynamatic"),
                setup_launcher_sha256=digest(SETUP / "scripts/in-env"),
                native_dump_source_sha256=digest(SETUP / "scripts/native/dynamatic/Integration.h"))


def equal_hash(a, b, field):
    if a.get(field) and b.get(field):
        return a[field] == b[field]
    return None


def comparisons(runs):
    base = runs.get("on_merges_auto", {})
    result = {}
    for cfg, r in runs.items():
        if cfg == "on_merges_auto":
            continue
        valid = r["status"] == "passed" and base.get("status") == "passed"
        same = equal_hash(base, r, "rtl_sha256")
        result[cfg] = {"cf_equal": equal_hash(base, r, "cf_consumed_pragmarkers_sha256"),
                       "handshake_equal": equal_hash(base, r, "handshake_transformed_sha256"),
                       "rtl_changed": None if same is None else not same, "valid_cycle_pair": valid,
                       "candidate_functionally_correct": r.get("functionally_correct"),
                       "cycle_ratio_to_base": r["cycles"] / base["cycles"] if valid else None,
                       "cycle_delta": r["cycles"] - base["cycles"] if valid else None}
    return result


def inspect_record(r, golden):
    """Augment the compact result with log-backed diagnostics, including failed placements."""
    job = ROOT / r["job"]
    comp = job / "build/comp"
    cf = comp / "cf_consumed_pragmarkers.mlir"
    if cf.is_file():
        r["cf_floating_types"] = sorted(set(re.findall(
            r"(?:\b|(?<=x))(bf16|f16|f32|f64|f80|f128)\b", cf.read_text())))
    hs = comp / "handshake_transformed.mlir"
    if hs.is_file():
        r["lsq_ir_instances"] = len(re.findall(r'=\s*(?:handshake\.)?lsq\[', hs.read_text()))
    solver = sorted(comp.glob("cbc_output_*.log"), key=lambda p: int(p.stem.split("_")[-1]))
    if solver:
        r["cbc_subproblems_started"] = len(solver)
        last = solver[-1]
        r["cbc_last_log"] = rel(last)
        if r["status"] == "buffer_placement_timeout":
            # The upstream solver timeout and our outer wall budget have different semantics.
            lines = last.read_text(errors="replace").splitlines()
            r["cbc_last_progress"] = next((s.strip()[:320] for s in reversed(lines)
                                           if s.startswith(("Cbc", "Result", "Continuous objective"))), None)
    prof = comp / "profiler-inputs.txt"
    if prof.is_file() and golden:
        r["profiler_inputs_sha256"] = digest(prof)
        g = ROOT / golden["dir"]
        k = job.parent.name
        names = signature_of(k, job / (k + ".c"))[1]
        lines = prof.read_text().splitlines()
        counts = []
        for n, line in zip(names, lines):
            ref = [int(w,16) for w in (g / f"input_{n}.hex").read_text().splitlines()]
            values = [int(w) & 0xffffffff for w in line.split(",")]
            counts.append((sum(x == y for x,y in zip(ref, values)), len(ref), len(values)))
        r["profiler_matches_native"] = len(lines) == len(names) and all(m == a == b for m,a,b in counts)
        r["profiler_matched_input_words"] = sum(m for m,a,b in counts)
    if "sim_dir" in r:
        log = ROOT / r["logs"][-1] if r.get("backend") == "xsim" and r.get("logs") else ROOT / r["sim_dir"] / "vvp.log"
        r["simulation_log"] = rel(log) if log.exists() else None
        if log.exists():
            text = log.read_text(errors="replace")
            stall = re.search(r"^LAST_EXTERNAL_EDGE (\d+)$", text, re.M)
            if stall:
                r["stall_observation"] = {
                    "last_external_edge": int(stall[1]),
                    "completion_received": {n: v == "1" for n,v in re.findall(r"^CHANNEL (\w+) received=([01])$", text, re.M)},
                    "memory": {n: {"reads": int(a), "writes": int(b)} for n,a,b in
                               re.findall(r"^MEM (\w+) reads=(\d+) writes=(\d+)$", text, re.M)}}
    r["functionally_correct"] = (r["status"] in {"passed", "degenerate_output"} if r.get("checks")
                                 else False if r["status"] == "simulation_failure" else None)
    r["completed_transaction"] = r.get("cycles") is not None
    r["timed_out"] = r.get("timed_out", False) or "timeout" in r["status"]
    r["deadlock_proven"] = False if r["completed_transaction"] else None
    for field in ("matched_words", "checked_words", "matched_output_words", "non_zero_output_words", "non_zero_output_fraction"):
        r.setdefault(field, None)
    r["reference_output_words"] = golden.get("reference_output_words")
    if golden:
        r["expected_checked_words"] = sum(len(p.read_text().splitlines()) for p in
                                          (ROOT / golden["dir"]).glob("expected_*.hex"))
    if r["status"] == "screened_noninteger":
        r["reason"] = "可用来源均含浮点类型或运算，见 versions.floating_point_evidence"
    return r


def ranking(physical):
    routed = {cfg: r for cfg, r in physical.items() if r["status"] == "routed"}
    rows = []
    for (ca,a), (cb,b) in combinations(routed.items(), 2):
        cycles = a["cycles"] - b["cycles"]
        time_diff = a["estimated_free_fmax_time_ns"] - b["estimated_free_fmax_time_ns"]
        faster = a if cycles < 0 else b
        slower = b if cycles < 0 else a
        rows.append({"pair": [ca, cb], "free_fmax_rank_reversal": cycles * time_diff < 0,
                     "fewer_cycles_loses_100mhz_closure": bool(cycles and slower["closed_100mhz"] and not faster["closed_100mhz"]),
                     "fewer_cycles_worse_wns": bool(cycles and faster["wns_ns"] < slower["wns_ns"]),
                     "fewer_cycles_more_luts": bool(cycles and faster["lut"] > slower["lut"])})
    return rows


# The frozen panel is independent of achieved timing, area and speedup.
# Related kernels and their unselected variants belong to the same operator family.
OPERATOR_FAMILIES = {
    "稠密矩阵向量乘与秩更新": ("dev", "atax bicg matvec gemver"),
    "稀疏矩阵向量乘": ("dev", "spmv"),
    "中心化协方差": ("dev", "covariance"),
    "有限卷积与系数点积": ("dev", "fir polyn_mult"),
    "二进制最大公约数": ("dev", "gcd"),
    "迭代整数运算": ("dev", "iterative_division iterative_sqrt factorial while_loop_3"),
    "枢轴消元与三角递推": ("dev", "pivot trisolv triangular gaussian"),
    "邻点模板": ("holdout", "jacobi_1d_imper stencil_2d sobel"),
    "矩阵乘与链式矩阵乘": ("holdout", "kernel_2mm kernel_3mm matrix matrix_power"),
    "反馈滤波": ("holdout", "iir"),
    "原地比较排序": ("holdout", "insertion_sort"),
    "序列查找与匹配": ("holdout", "binary_search kmp while_loop_2"),
    "条件归约与提前退出": ("holdout", "if_loop_1 if_loop_2 if_loop_3 loop_path while_loop_1 single_loop nested_loop"),
    "逐像素变换": ("holdout", "threshold image_resize video_filter"),
    "行归约": (None, "ii_nested_int"),
    "复数整数除法": (None, "complexdiv"),
    "混合求根迭代": (None, "newton_raphson"),
    "逐元素缩放": (None, "vector_rescale"),
    "立方映射与归约": (None, "sumi3_mem mul_example"),
    "数据相关步长": (None, "if_convert"),
    "分支映射与预测": (None, "divergent_paths nested_conditionals_1 nested_conditionals_2 wrap_if path_profiling"),
    "固定次数计数": (None, "simple_example_1"),
    "多通道卷积": (None, "cnn"),
}
OPERATOR = {k: (family, split) for family,(split,names) in OPERATOR_FAMILIES.items() for k in names.split()}
PANEL = set(("atax bicg covariance gemver jacobi_1d_imper kernel_2mm matvec fir iir insertion_sort "
             "binary_search if_loop_1 threshold spmv gcd iterative_division pivot polyn_mult kmp "
             "loop_path image_resize kernel_3mm").split())


def integration_inventory():
    root = DYN / "integration-test"
    rows = []
    for c in sorted(root.rglob("*.c")):
        k = c.parent.name
        files = [c, *sorted(c.parent.glob("*.h"))]
        evidence = floating_point_evidence(files)
        if c.stem != k:
            disposition = "同目录的原始变体，入口采用同名 C"
        elif c.parent.parent != root or k.startswith("test_") or k in ("external_integration", "ii_edge_cases", "unused_arg"):
            disposition = "工具接口、数据类型、内存分区、共享或 II 专项测试"
        elif k in FAMILY:
            disposition = "四配置筛查" if not evidence else "浮点源码筛除"
        elif evidence:
            disposition = "浮点源码筛除"
        else:
            raise ValueError(f"unclassified upstream integer source {c}")
        rows.append({"source": rel(c), "sha256": {p.name: digest(p) for p in files},
                     "disposition": disposition, "floating_point_evidence": evidence})
    return rows


def r1_summary(data):
    ks = data["kernels"]
    previous = RUN / "r1" / ARCHIVE.name
    # Preserve the complete reviewed release in the delivered JSON as well as its raw artifacts.
    if previous.is_file():
        old = read(previous)
    elif ARCHIVE.is_file():
        existing = read(ARCHIVE)
        old = existing if existing.get("schema_version") == 1 else existing.get("reviewed_release")
    else:
        old = None
    if old and old.get("split", {}).get("holdout") != ["fir", "iir"]:
        old = None
    data["reviewed_release"] = old
    formal = {k for k,v in ks.items() if v["formal"]}
    routed = {(k,c) for k,v in ks.items() for c,r in v["physical"].items() if r["status"] == "routed"}
    oldks = old["kernels"] if old else {}
    old_formal = {k for k,v in oldks.items() if v["formal"]}
    old_routed = {(k,c) for k,v in oldks.items() for c,r in v["physical"].items() if r["status"] == "routed"}
    data["r1"] = {
        "formal_count": len(formal), "qualified_count": sum(v["qualified"] for v in ks.values()),
        "new_formal": sorted(formal - old_formal) if old else None,
        "routed_count": len(routed), "new_routes": sorted(routed - old_routed) if old else None,
        "observed_pairs": sum(len(v["physical_comparisons"]) for v in ks.values()),
        "reviewed_pairs": sum(len(v["physical_comparisons"]) for v in oldks.values()) if old else None,
        "six_kernel_status_counts": dict(Counter(r["status"]
            for k in ("covariance", "gemver", "jacobi_1d_imper", "kernel_2mm", "insertion_sort", "threshold")
            for r in ks.get(k, {}).get("configurations", {}).values())),
        "reviewed_archive_sha256": digest(previous) if previous.exists() else None,
        "split_discriminating": {
            s: sorted(k for k in names if len({(ks[k]["configurations"][c]["cycles"],
                                                ks[k]["configurations"][c]["rtl_sha256"])
                                               for c in ks[k]["valid_configs"]}) > 1)
            for s,names in data["split"].items()},
        "complete_four_pass": sorted(k for k in formal if len(ks[k]["valid_configs"]) == 4),
        "recompiled_kernels": ["covariance","gemver","jacobi_1d_imper","kernel_2mm","insertion_sort","threshold"],
        "inventory": integration_inventory(),
    }


def collect():
    with (RUN / ".collect.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return collect_locked()


def collect_locked():
    versions = toolchain()
    kernels = {}
    for k in FAMILY:
        d = RUN / k
        if not (d / "screen.json").is_file():
            continue
        info = read(d / "screen.json")
        g = read(d / "golden.json") if (d / "golden.json").is_file() else {}
        records, physical, earlier = {}, {}, []
        for cfg in CONFIGS:
            if not (d / (cfg + ".json")).is_file():
                continue
            r = inspect_record(read(d / (cfg + ".json")), g)
            if "input_sha256" in r and (g["input_sha256"], g["expected_sha256"]) != (r["input_sha256"], r["expected_sha256"]):
                raise ValueError(f"{k}/{cfg}: different native vectors in same matrix")
            if info["source"] and any(digest(ROOT / r["job"] / n) != h for n,h in info["sha256"].items()):
                raise ValueError(f"{k}/{cfg}: source changed; rerun this kernel")
            records[cfg] = r
            if (d / ("physical_" + cfg + ".json")).is_file():
                pr = read(d / ("physical_" + cfg + ".json"))
                if (pr["rtl_sha256"], pr["cycles"], pr["l3_status"]) == (r["rtl_sha256"], r["cycles"], r["status"]):
                    physical[cfg] = pr
            for path in sorted(d.glob(cfg + "-ooc-*/result.json")):
                prev = read(path)
                if prev["dir"] != physical.get(cfg, {}).get("dir"):
                    log = (ROOT / prev["log"]).read_text(errors="replace")
                    diag = [s[:220] for s in log.splitlines() if s.startswith(("ERROR:", "unmatched open brace"))]
                    earlier.append({"config": cfg, "stage": "vivado", "status": prev["status"],
                                    "reason": diag[:1] or prev.get("reason"), "log": prev["log"]})
            for path in sorted(d.glob(cfg + "-*/compile_result.json")):
                prev = read(path)
                if prev["job"] != r["job"]:
                    earlier.append({key: prev.get(key) for key in ("status", "log", "job",
                                    "cf_consumed_pragmarkers_sha256", "handshake_transformed_sha256", "rtl_sha256")} |
                                   {"stage": "compile", "config": cfg})
            for path in sorted(d.glob(cfg + "-*/sim-*/comparison.json")):
                prev = read(path)
                if prev["sim_dir"] != r.get("sim_dir"):
                    earlier.append({"stage": "simulation", "config": cfg, "status": prev["status"],
                                    "cycles": prev["cycles"], "log": rel(path)})
        passed = [cfg for cfg, r in records.items() if r["status"] == "passed"]
        auto = [records[c] for c in CONFIGS if c.endswith("_auto") and c in records]
        def invariant(rows, field, required):
            values = [r.get(field) for r in rows]
            return len(set(values)) == 1 if len(values) == required and all(values) else None
        invariants = {
            "all_cf_integer": len(records) == 4 and all(r.get("cf_floating_types") == [] for r in records.values()),
            "pre_buffer_auto_equal": invariant(auto, "handshake_transformed_sha256", 3),
            "pre_memory_all_equal": invariant(records.values(), "cf_consumed_pragmarkers_sha256", 4),
            "input_manifest_sha256": g.get("input_sha256"),
        }
        qualified = bool(passed and invariants["all_cf_integer"] and invariants["pre_buffer_auto_equal"] and invariants["pre_memory_all_equal"]
                         and len(records) == 4 and all(r["status"] != "compiled" for r in records.values())
                         and all(records[c].get("profiler_matches_native") is True for c in ("fpga20_auto", "fpl22_auto")))
        formal = qualified and k in PANEL
        operator, side = OPERATOR.get(k, (None, None))
        cross = {}
        for c in CONFIGS:
            path = d / ("cross_" + c + ".json")
            if path.exists():
                item = read(path)
                for prefix in ("lowered", "startup", "icarus_trace"):
                    extra = d / (prefix + "_" + c + ".json")
                    if extra.exists():
                        item[prefix] = read(extra)
                lowered = item.get("lowered")
                if lowered:
                    item["lowered_matches_native"] = all(lowered.get(key) == item.get(key)
                                                         for key in ("status", "cycles", "diagnostic"))
                if item.get("diagnostic", "").startswith("Duplicate ") and "waveform" in item:
                    port = item["diagnostic"].split()[1]
                    item["interpretation"] = {
                        "mechanism": "原生 RTL 的结束通道重复握手",
                        "port": port, "ticks": item["waveform"]["events"][port]["first_two_ticks"]}
                elif item["status"] == "passed" and item.get("reference_status") == "simulation_cycle_limit":
                    item["interpretation"] = {"mechanism": "原生 XSim 逐字通过，旧路径的超时未复现",
                                              "cycles": item["cycles"]}
                cross[c] = item
        kernels[k] = dict(info, qualified=qualified, operator_family=operator,
                          cross_simulation=cross, invariants=invariants, golden=g or None, non_zero_output_words=g.get("non_zero_output_words"),
                          non_zero_output_fraction=(g["non_zero_output_words"]/g["reference_output_words"] if g else None),
                          formal=formal, split_suggestion=side if formal else None, valid_configs=passed,
                          configurations=records, comparisons=comparisons(records), physical=physical,
                          physical_comparisons=ranking(physical), prior_attempts=earlier)
    free = space()
    samples = (RUN / "space.tsv").read_text().splitlines()
    disk = {"free_start_bytes": int(samples[0].split()[1]), "free_min_bytes": min(int(x.split()[1]) for x in samples),
            "free_at_collection_bytes": free, "guard_bytes": RESERVE, "samples": len(samples), "log": rel(RUN / "space.tsv"),
            "run_allocated_bytes": int(subprocess.check_output(["du", "-s", "-B1", RUN]).split()[0])}
    counts = Counter(r["status"] for item in kernels.values() for r in item["configurations"].values())
    data = {"schema_version": 2, "collected_utc": now(), "toolchain": versions, "clock_ns": 10,
            "rtl_hash_definition": "SHA-256 of sorted '<original HDL file SHA-256>  <basename>\\n' manifest; includes VHDL, excludes simulation conversions.",
            "formal_criterion": "四配置均尝试，前置 CF 四路和自动 Handshake 三路哈希一致，智能缓冲的两份 profiler 向量均一致，四份 CF 均无浮点类型。至少一项事务握手通过、全部数组与返回值逐字匹配，真实输出非零。合格候选按固定名单选入 22 项面板，余者保留为补充测量。",
            "configuration_flags": {c: f"--buffer-algorithm {a} --milp-solver cbc" +
                                     (" --disable-lsq" if c.endswith("_mc") else "") for c,a in CONFIGS.items()},
            "split_families": {s: [f for f,(side,_) in OPERATOR_FAMILIES.items() if side == s] for s in ("dev","holdout")}, "family_labels": {
                "A": "与静态 PolyBench 对照", "B": "信号处理与数值计算", "C": "动态控制与间接访存"},
            "split": {s: [k for k,v in kernels.items() if v["split_suggestion"] == s] for s in ("dev","holdout")},
            "counts": dict(counts), "disk": disk, "kernels": kernels}
    data["simulation_protocol"] = {
        "default_backend": "XSim", "tool_directory": str(XSIM_BIN), "vhdl": "VHDL-2008",
        "ram": "single-cycle synchronous read, forward concurrent same-address write",
        "clock_ns": 10, "default_cycle_limit": 500000,
        "acceptance": "One input token per start/scalar/memory channel; collect each required completion once through the last handshake; compare every expected array and return word; require nonzero true output.",
    }
    data["physical_protocol"] = {
        "selected_kernels": PHYSICAL_SELECTION, "configs": PHYSICAL_CONFIGS, "part": "xc7z020clg484-1",
        "target_clock_ns": 10, "clock_port": "clk", "vivado": "/vitis/2025.2/Vivado/bin/vivado",
        "tcl": "experiments/operator_scheduling/paper_physical.tcl",
        "eligibility": "要求非退化逐字通过，同程序、完整原始 RTL 哈希、基准与实际 OOC Tcl 一致时复用已有布线，并以当前实测周期换算执行时间，独立布线数去重。",
        "fixed_100mhz_ns": "cycles * 10 only when fully routed, WNS >= 0 and WHS >= 0",
        "estimated_free_fmax_time_ns": "cycles * (10 - post-route WNS in ns)",
    }
    r1_summary(data)
    put(ARCHIVE, data)
    complete = len(kernels) == len(FAMILY) and all(
        set(v["configurations"]) == set(CONFIGS) and all(r["status"] != "compiled" for r in v["configurations"].values())
        for v in kernels.values())
    complete = complete and all(set(PHYSICAL_CONFIGS) <= kernels[k]["physical"].keys() for k in PHYSICAL_SELECTION)
    complete = complete and all(
        "waveform" in kernels[k]["cross_simulation"].get(c, {})
        for k, configs in CROSS_CASES.items() for c in configs)
    complete = complete and all(
        "lowered" in kernels[k]["cross_simulation"]["on_merges_auto"] for k in data["r1"]["recompiled_kernels"])
    complete = complete and all(all(x in kernels[k]["cross_simulation"][c] for x in ("startup","icarus_trace"))
                                for k,c in STARTUP_CASES)
    if complete:
        write_report(data)
    else:
        ARCHIVE.with_suffix(".md").write_text("# Dynamatic 分阶段测量进度\n\n"
            f"当前已收集 {len(kernels)} 个候选的记录，正式矩阵尚未全部归档。"
            "[当前实测数据](dynamatic_baselines_20261202.json)\n")
    return data


LABEL = {"native_failure": "原生输入越界或参考执行失败", "compile_timeout": "编译超时", "passed": "通过", "buffer_placement_timeout": "CBC 超时", "simulation_cycle_limit": "拍数上限",
         "simulation_failure": "仿真失败", "screened_noninteger": "浮点筛除", "degenerate_output": "全零",
         "output_mismatch": "逐字不符", "simulation_wall_timeout": "墙钟超时", "compile_failure": "编译失败"}
SHORT = dict(zip(CONFIGS, ("M", "P", "L", "C")))


def link(label, repo_path):
    return f"[{label}]({os.path.relpath(ROOT / repo_path, HERE)})"


def write_report(data):
    ks, review = data["kernels"], data["r1"]
    formal = {k:v for k,v in ks.items() if v["formal"]}
    qualified = {k:v for k,v in ks.items() if v["qualified"]}
    simulations = [r for v in ks.values() for r in v["configurations"].values()]
    physical = [(k,c,r) for k,v in ks.items() for c,r in v["physical"].items() if r["status"] == "routed"]
    closed = sum(r["closed_100mhz"] for _,_,r in physical)
    def names(items):
        return "、".join(f"`{n}`" for n in items) or "—"
    def cell(r):
        if r.get("status") == "passed":
            return str(r["cycles"])
        if r.get("status") == "degenerate_output":
            return f"全零 {r['cycles']}"
        return LABEL.get(r.get("status"), r.get("status", "待采集"))
    def cross(k,c="on_merges_auto"):
        return ks[k]["cross_simulation"][c]
    six = review["six_kernel_status_counts"]
    dev, holdout = (data["split"][s] for s in ("dev","holdout"))
    old_pairs = review["reviewed_pairs"]
    matched_lowered = sum(cross(k).get("lowered_matches_native") is True
                          for k in review["recompiled_kernels"])
    additions = review["new_formal"] or []
    new_routes = review["new_routes"] or []
    lines = ["# Dynamatic 整数基准与 Vivado OOC 物理对照", "", "## R1 审核改进清单落实摘要", "",
             f"- **LSQ 与缓冲复核**。同一驱动、输入和原始 RTL 下，XSim 的 `insertion_sort/M`、`threshold/M`、"
             f"`if_loop_1/P` 分别在 {cross('insertion_sort')['cycles']:,}、{cross('threshold')['cycles']:,}、"
             f"{cross('if_loop_1','fpga20_auto')['cycles']} 拍完成并逐字通过。"
             "`covariance/M` 复现重复结束握手，`jacobi_1d_imper/M`、`gemver/M`、`kernel_2mm/M` 在原生仿真中也出现重复握手。"
             f"六个受影响程序重跑 24 项，{six.get('passed',0)} 项逐字通过，{six.get('simulation_failure',0)} 项触发协议检查，"
             f"{six.get('buffer_placement_timeout',0)} 项在缓冲放置阶段达到时限。",
             f"- **整数面板**。递归审阅 {len(review['inventory'])} 个上游 C 文件。{len(NEW_KERNELS)} 个新增候选各尝试四套配置，"
             f"{sum(k in NEW_KERNELS for k in qualified)} 个新增候选通过资格门槛，其中 {len(additions)} 个纳入正式集。"
             f"正式集共 **{len(formal)} 个，dev / holdout 为 {len(dev)} / {len(holdout)}**。两侧分别有 "
             f"{len(review['split_discriminating']['dev'])}、{len(review['split_discriminating']['holdout'])} 个程序在通过的策略间出现周期或 RTL 差异。冒烟程序 `fir` 和 `bicg` 均归 dev。",
             f"- **物理对照**。新增 **{len(new_routes)} 次独立布线**，共 {len(physical)} 次，其中 {closed} 次通过 100 MHz。"
             f"同程序独立布线配对由 {old_pairs} 增至 {review['observed_pairs']} 对。四配置覆盖新增了 `if_loop_1`、`fir`、`iir`、`binary_search` 的对照，以及含 LSQ 的 `insertion_sort` 和提前退出循环 `loop_path`。", "",
             "M、P、L、C 依次代表 `on_merges_auto`、`fpga20_auto`、`fpl22_auto`、`on_merges_mc`。"
             "所有周期从函数 start 接收到最后一个必需输出握手计数。下文以每个 kernel 自带 main 的一笔事务为测量单位。"
             " [完整测量与历史记录](dynamatic_baselines_20261202.json)", "",
             "## 原生混合语言仲裁", "",
             "直接从已审核记录复制 testbench，复用它引用的原生十六进制文件。核验输入、期望输出与原始 HDL 清单的 SHA-256。"
             "以 xvhdl --2008 先读 LSQ core 和 wrapper，xvlog 读原始 Verilog 及 SystemVerilog 驱动，再由 xelab、xsim 运行。"
             "时钟 10 ns，复位释放后所有输入各握手一次，输出持续 ready，外部 RAM 为单周期同步读、同址写转发。"
             "完成需同时满足端口协议、只读数组保持性和全量逐字比较。任何重复握手均在采集最终快照前终止。", "",
             "| 程序 / 配置 | 原 Icarus 路径 | 原生 XSim | 完整核对字数 | start 拍 | 最早两次重复握手拍 | 证据 |",
             "|---|---|---|---:|---:|---|---|"]
    for k in CROSS_CASES:
        for c,r in ks[k]["cross_simulation"].items():
            old = read(ROOT / r["reference"] / "comparison.json")
            events = r["waveform"]["events"]
            dup = (r.get("diagnostic") or "").removeprefix("Duplicate ")
            dup_text = "、".join(map(str, events[dup]["first_two_ticks"])) if dup in events else "—"
            checked = sum(v["words"] for v in r.get("checks", {}).values())
            links = " · ".join((link("原日志",r["reference_log"]),link("XSim",r["logs"][-1]),link("VCD",r["waveform"]["vcd"])))
            orig = cell(old)
            if old.get("diagnostics") and "Duplicate" in old["diagnostics"][0]:
                orig = old["diagnostics"][0].split("Duplicate ")[-1] + " 重复"
            lines.append(f"| {k} / {SHORT[c]} | {orig} | {r.get('diagnostic') or cell(r)} | {checked or '—'} | "
                         f"{events['start']['first_two_ticks'][0]} | {dup_text} | {links} |")
    lines += ["", "### 早期停滞与重复 memEnd 的区分", "",
              "对六个 M 设计增加第三条路径，把原 Icarus 使用的同一批 GHDL 转换产物送入 XSim。其中 "
              f"{matched_lowered}/6 项的终止行为与原生 VHDL 路径一致。"
              "各项日志保存在 JSON 的 cross_simulation.lowered。"
              "进一步在 Icarus 作单因素诊断，保留原 testbench、输入和转换结果，只在诊断副本中把 "
              "`merge_notehb_dataless.v` 的组合进程由 `always @(*)` 改为启动时也求值的 `always_comb`。"
              "这项改动只用于定位仿真初始化差异。正式仿真和 OOC 都读取原始 HDL。", "",
              "| 程序 / 配置 | 原 Icarus 的沿前信号 | 同拍原生 XSim | 组合进程改动后的 Icarus | 证据 |",
              "|---|---|---|---|---|"]
    for k,c in (("if_loop_1","fpga20_auto"),("insertion_sort","on_merges_auto"),("jacobi_1d_imper","on_merges_auto")):
        r = cross(k,c)
        trace = r["icarus_trace"]
        witness = trace["samples"][0]
        startup = r["startup"]
        verdict = f"{startup['cycles']} 拍，逐字通过" if startup.get("cycles") and all(startup["checks"].values()) else startup["terminal"].split(": ")[-1]
        lines.append(f"| {k} / {SHORT[c]} | 第 {witness['tick']} 拍 {witness['signal']}={witness['icarus']} | "
                     f"{witness['xsim']} | {verdict} | "
                     + link("Icarus VCD",trace["vcd"]) + " · " + link("单因素回放",startup["log"]) + " |")
    lines += ["", "原 `if_loop_1/P` 共读 100 次，第 100 拍后端口停止活动。其控制合并器在第一拍已输出未知的 valid，"
              "第 101 拍 Icarus 的 out0_valid 为 0，原生 XSim 为 1。单因素回放同时恢复了返回值和所有数组。"
              "因此本输入上的 500,000 拍超时不能归因为激进缓冲产生了硬件死锁。", "",
              "原生 LSQ 的另一项故障有直接 RTL 证据。队列清空、收到 ctrlEnd 且当拍没有新组分配时，"
              "`TEMP_GEN_MEM` 触发 `memEndValid <= TEMP_GEN_MEM or memEndValid`。在这些 core 中只有复位清除此位。"
              "当某个内存先结束、其他必需通道仍未完成时，持续为高的 ready 会在相邻上升沿接受两个结束 token。"
              "下表按 VCD 上升沿之前的稳定值统计有效握手，读写次数截至 testbench 报错。", "",
              "| M 配置 | 重复端口与拍号 | 对应 LSQ 启动拍 / 结束拍 | 各内存 loadEn / storeEn 次数 | 出错时未完成的端口 | 原始驱动 |",
              "|---|---|---|---|---|---|"]
    for k in ("jacobi_1d_imper","covariance","gemver","kernel_2mm"):
        r = cross(k)
        e = r["waveform"]["events"]
        channel = r["diagnostic"].split()[-1]
        ticks = e[channel]["first_two_ticks"]
        inst = next(n.split(".")[0] for n in e if n.endswith(".memEnd") and e[n]["first_two_ticks"] == ticks)
        starts = e[inst+".memStart"]["first_two_ticks"]
        mem = "，".join(f"{n[:-7]} {v['count']} / {e[n[:-7]+'_storeEn']['count']}" for n,v in e.items() if n.endswith("_loadEn"))
        missing = "、".join(n for n,v in e.items() if (n.endswith("_end") or n in ("end","out0")) and not v["count"])
        core = r["waveform"]["core_drivers"][inst]
        lines.append(f"| {k} | {channel}，{ticks[0]}、{ticks[1]} | {inst}，{starts[0]} / {ticks[0]}、{ticks[1]} | "
                     f"{mem} | {missing} | " + link("core",core["core"])+f" 第 {core['memEndValid'][-1]['line']} 行 |")
    lines += ["", "上述结果限定于单次原生事务。某些 LSQ 在最后一个待收端口上置位时，监视器会在首次握手后结束，"
              "这类通过项验证了本次事务的输出和周期，多事务连续启动能力仍待单独测试。", "",
              "## 整数筛查与家族隔离", "",
              f"上游递归清单包含 {len(review['inventory'])} 个 C 文件，逐条记录路径、源与头文件哈希、浮点证据及去向。"
              "例如 `matching` 的返回类型是 float，`if_loop_mul` 使用浮点数组，`divergent_paths` 虽随头文件声明浮点别名，其实际参数与运算均为整数。"
              "`admm`、`backtrack`、`fixed`、`interpolate`、`lu` 也有源码级浮点证据。"
              "沿 typedef 找到实际使用浮点类型的代码，六个仅共享浮点声明的整数程序均执行四配置。原始变体和工具专项测试另列于清单，新增测量统一使用指定上游树。", "",
              "保留原 C 和 main 的随机种子、调用次序与标量参数。GCC 使用 -O2 -fwrapv，新增候选同时检查 C 数组下标。"
              "调用前将原 main 未初始化的输出存储置零，并对相应 profiling 宿主采用相同初值。逐个对象见 golden.zero_initialized。"
              "KMP 的 char 按单元素零扩展再与字地址 RAM 核对。非零率只计返回值和实际输出数组，输入保持性另行逐字核对。", "",
              "四列均须有终止记录，四份内存选择前 CF IR 及三份自动缓冲前 Handshake IR 分别一致，两份智能缓冲 profiler 向量须与原生输入一致。"
              "至少一个配置通过严格事务与非零校验即可取得程序资格。仅将两端通过的策略用于配对比较。"
              f"正式集有 {len(review['complete_four_pass'])} 个程序四策全过。", "",
              "在原 14 项上固定增加八个代表，覆盖二进制 GCD、迭代除法、枢轴消元、系数卷积、序列匹配、提前退出、逐像素变换和链式矩阵乘。"
              "其余合格项列作候补，不参与任一侧的训练或评估。细家族由源码的操作和依赖定义，A/B/C 仅作原主题标记。"
              "同家族的变体不可跨侧，冒烟过的两个程序留在 dev。本轮先测量基线再冻结家族划分。这里的 holdout 用于后续策略评估，基线成绩已经公开。", "",
              "| 集合 | 细粒度算子家族 | 正式程序 |", "|---|---|---|"]
    for family,(side,_) in OPERATOR_FAMILIES.items():
        if side is None:
            continue
        members = [k for k in data["split"][side] if ks[k]["operator_family"] == family]
        if members:
            lines.append(f"| {side} | {family} | {names(members)} |")
    for side in ("dev","holdout"):
        lines += ["",f"**{side}** 的通过配置间有周期或结构差异的程序为 {names(review['split_discriminating'][side])}。"]
    lines += ["", "### 四配置功能矩阵", "", "| 程序 | 主题 | M | P | L | C | GCC 非零/输出 | 核对字数 | 归属 |",
              "|---|---|---:|---:|---:|---:|---:|---:|---|"]
    for k,v in ks.items():
        rs,g = v["configurations"],v["golden"]
        nonzero = f"{g['non_zero_output_words']}/{g['reference_output_words']}" if g else "—"
        checked = next((r["expected_checked_words"] for r in rs.values() if r.get("expected_checked_words")), "—")
        subset = v["split_suggestion"] or ("合格候补" if v["qualified"] else "筛除")
        lines.append("| " + " | ".join([k,v["family"],*(cell(rs[c]) for c in CONFIGS),nonzero,str(checked),subset])+" |")
    integer = [v for v in ks.values() if v["source"]]
    prof = [r for r in simulations if "profiler_matches_native" in r]
    lines += ["",f"{sum(v['invariants']['pre_memory_all_equal'] is True for v in integer)}/{len(integer)} 个整数候选的四路 CF 相同，"
              f"{sum(v['invariants']['pre_buffer_auto_equal'] is True for v in integer)}/{len(integer)} 个的三路自动 Handshake 相同。"
              f"{sum(v['invariants']['all_cf_integer'] for v in integer)}/{len(integer)} 个候选的四份 CF 均无浮点类型。"
              f"{sum(r['profiler_matches_native'] for r in prof)}/{len(prof)} 份可与 GCC 对照的 profiling 文件逐参数一致。"
              "JSON 的 configurations 记录缓冲数，comparisons 记录 RTL 变化及有效周期比与差值。", "",
              "CBC 超时表示配置在 300 秒内未取得可用 RTL。原生 `triangular` 的 n=N 导致第二维索引越界，GCC 下标检测终止了参考执行。"
              "`factorial` 的原生输入产生 32 位回绕后的全零返回值。两者均保留四列筛查结果。", "",
              "## Vivado 2025.2 OOC 物理对照", "",
              "器件 xc7z020clg484-1，目标时钟 10 ns。沿用 paper_physical.tcl 的综合、布局、布线与时序命令。"
              "实现直接读取完整原始 HDL，检查未解析黑盒和完全布线。资源仅覆盖 kernel 顶层。"
              "100 MHz 执行时间要求零布线错误、WNS 与 WHS 同时非负，计算为周期 × 10 ns。"
              "自由 Fmax 估时为周期 × (10 − WNS) ns，是单次布线的外推。", "",
              "| 程序 | 配置 | 周期 | WNS / WHS (ns) | LUT / FF | DSP / BRAM Tile | 100 MHz 时间 (ns) | 自由 Fmax 估时 (ns) | 路由报告 |",
              "|---|---|---:|---:|---:|---:|---:|---:|---|"]
    for k,c,r in physical:
        fixed = r["time_100mhz_ns"] if r["closed_100mhz"] else "未闭合"
        lines.append(f"| {k} | {SHORT[c]} | {r['cycles']} | {r['wns_ns']:+.3f} / {r['whs_ns']:+.3f} | {r['lut']} / {r['ff']} | "
                     f"{r['dsp']} / {r['bram_tile']:g} | {fixed} | {r['estimated_free_fmax_time_ns']:.3f} | "
                     + link("时序",r["dir"]+"/post_route_timing.rpt")+" · "+link("资源",r["dir"]+"/post_route_util.rpt")+" |")
    lines += ["", "相同原始 HDL 清单的配置复用既有布线，JSON 记录源配置和报告目录。以下配对数只计不同原始 RTL。", "",
              "| 程序 | 哈希相同的复用关系 | 功能门槛未通过或未生成 RTL |", "|---|---|---|"]
    for k in PHYSICAL_SELECTION:
        phys = ks[k]["physical"]
        aliases = [f"{SHORT[c]} → {SHORT[r['reused_config']]}" for c,r in phys.items() if r["status"] == "identical_rtl"]
        excluded = [SHORT[c] for c,r in phys.items() if r["status"] == "ineligible"]
        lines.append(f"| {k} | {', '.join(aliases) or '—'} | {', '.join(excluded) or '—'} |")
    pairs = [p for v in ks.values() for p in v["physical_comparisons"]]
    lines += ["",f"在 {len(pairs)} 对独立实现中，{sum(p['fewer_cycles_loses_100mhz_closure'] for p in pairs)} 对的低周期配置丢失 100 MHz 签核，"
              f"{sum(p['free_fmax_rank_reversal'] for p in pairs)} 对按自由 Fmax 估时出现严格名次反转。", ""]
    for k,ca,cb in (("atax","on_merges_auto","on_merges_mc"),("bicg","fpga20_auto","on_merges_mc"),
                    ("if_loop_1","fpl22_auto","fpga20_auto"),("iir","fpga20_auto","fpl22_auto"),
                    ("insertion_sort","on_merges_auto","on_merges_mc"),("loop_path","fpga20_auto","on_merges_auto")):
        a,b = (ks[k]["physical"][c] for c in (ca,cb))
        lines.append(f"- `{k}` 的 {SHORT[ca]} / {SHORT[cb]} 分别为 {a['cycles']:,} / {b['cycles']:,} 拍，"
                     f"WNS {a['wns_ns']:+.3f} / {b['wns_ns']:+.3f} ns，LUT {a['lut']:,} / {b['lut']:,}（{a['lut']/b['lut']:.2f} 倍）。")
    disk = data["disk"]
    lines += ["","## 运行记录与复现","",
              f"沿用 Dynamatic `{data['toolchain']['dynamatic_commit']}`、CBC {data['toolchain']['cbc']} 和本机 Vivado 2025.2。"
              f"根分区采样最低 {disk['free_min_bytes']/2**30:.2f} GiB，归档时 {disk['free_at_collection_bytes']/2**30:.2f} GiB，保护线 19 GiB。"
              "首次审核的完整 JSON 嵌入 reviewed_release，含先前的成功记录、失败记录与原始划分。各次尝试保留独立日志。"
              +link("空间采样",disk["log"]),"",
              "从仓库根目录运行。命令依次复核原始 HDL、组合进程初始化与 GHDL 转换产物，重跑六个 kernel，再补足 OOC 配置并生成归档。","",
              "```bash","b=experiments/dynamatic_benchmark/run_dynamatic_baselines.py",
              "python3 \"$b\" --phase cross --jobs 5 --sim-timeout 360",
              "python3 \"$b\" --phase startup --jobs 3",
              "python3 \"$b\" --phase lowered --kernel covariance gemver jacobi_1d_imper kernel_2mm insertion_sort threshold --config on_merges_auto --sim-timeout 900",
              "python3 \"$b\" --kernel covariance gemver jacobi_1d_imper kernel_2mm insertion_sort threshold --jobs 8",
              "python3 experiments/dynamatic_benchmark/run_dynamatic_physical.py --jobs 4",
              "python3 \"$b\" --phase collect","```","",
              "不带 --kernel 时基线脚本运行完整候选矩阵。默认仿真后端为原生 XSim，--backend iverilog 可单独复现旧路径。"
              "每份配置记录附编译阶段哈希、实际命令、终止原因与数组逐字统计。"]
    ARCHIVE.with_suffix(".md").write_text("\n".join(lines)+"\n")


if __name__ == "__main__":
    driver()

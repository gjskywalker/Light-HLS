"""Structured buffer search. The trusted runner alone sees the native design."""
import fcntl
import hashlib
import os
import json
import shutil
import sys
import tempfile
import time
import threading
from functools import lru_cache
from pathlib import Path

from registry import ROOT, RUN, PHASE3, resolve, load, read, save, disk
sys.path.insert(0, str(ROOT / "experiments/policy_interfaces"))
import dynamatic_buffer_interface as interface

# XSim can hang or abort in optimized elaboration. Only the affected
# thread retries the same HDL and testbench with elaborator optimization off.
_OPTIONS = threading.local()
_run_command = interface.base.command


def simulator_command(argv, *args, **kwargs):
    if getattr(_OPTIONS, "unoptimized",False) and Path(argv[0]).name=="xelab":
        argv=[argv[0],"--O0",*argv[1:]]
    return _run_command(argv,*args,**kwargs)


interface.base.command = simulator_command


_original_stage=interface.run


def recorded_stage(job, log, cmd, output=None):
    try:
        return _original_stage(job,log,cmd,output)
    finally:
        if RUN==PHASE3 and (job/log).exists():
            dest=RUN/"backend_logs"/"dynamic"/(interface.base.digest(job/log)+".log")
            dest.parent.mkdir(parents=True,exist_ok=True)
            shutil.copyfile(job/log,dest)


interface.run=recorded_stage


# Merge output transparency, cycle fork depth, branch depth, data FIFO depth,
# control inclusion, cycle-only placement, minimum word width, memory adjacency.
DOMAINS = ((0, 1), (0, 2, 4, 8), (0, 1, 2, 4), (0, 2), (0, 1), (0, 1), (1, 16, 32), (0, 1))


def source_for(params):
    return '''def place_buffers(graph):
    trans, fork, branch, data, control, cyclic, width, memory = %r
    out = []
    for c in graph["channels"]:
        cid = c["channel_id"]
        merge = c["src_is_merge_like"] and c["src_port"] == 0
        opaque = c["min_opaque"] or (merge and c["max_opaque"] != 0)
        if opaque:
            out.append({"channel_id": cid, "slots": 1, "type": "oehb"})
        transparent = c["min_transparent"] or (merge and trans and c["max_transparent"] != 0)
        if transparent:
            out.append({"channel_id": cid, "slots": 1, "type": "tehb"})
        if (c["is_control"] and not control) or (c["is_memory_edge"] and not memory):
            continue
        if (cyclic and not c["in_cycle"]) or (not c["is_control"] and c["bit_width"] < width):
            continue
        slots = 0
        if c["src_op"] == "fork" and c["in_cycle"]:
            slots = fork
        elif c["src_is_branch_like"]:
            slots = branch
        elif not c["is_control"] and not c["is_memory_edge"]:
            slots = data
        limit = c["max_transparent"]
        if limit is not None:
            slots = min(slots, limit - int(bool(transparent)))
        if slots > 0:
            out.append({"channel_id": cid, "slots": slots, "type": "tehb" if slots == 1 else "fifo"})
    return out
''' % (tuple(params),)


@lru_cache(None)
def frontend(name):
    row = load("wp2a")["dynamic"][name]
    from native_inputs import bundle
    generic=bundle()["cases"][row["program_id"]]["generic"]
    graph,loc=interface.parse_graph(generic,row["program_id"])
    payload=(json.dumps(graph,indent=2,ensure_ascii=False)+"\n").encode()
    if hashlib.sha256(payload).hexdigest()!=row["graph_sha256"]:
        raise ValueError("frozen generic graph mismatch")
    return generic, graph, loc


@lru_cache(None)
def configure_native():
    # The post-buffer pipeline consumes generic MLIR and needs no legacy compiler-work mount.
    dyn=Path(os.environ.get("DYNAMATIC_ROOT",interface.DYN)).resolve()
    sysroot=Path(os.environ.get("DYNAMATIC_SYSROOT",interface.base.SETUP/"build/noble")).resolve()
    opt=dyn/"bin/dynamatic-opt"
    if not opt.is_file():
        raise RuntimeError("请设置 DYNAMATIC_ROOT 指向含 bin/dynamatic-opt 的已构建工具链")
    interface.DYN,interface.OPT=dyn,opt
    if interface.base.digest(dyn/"bin/dynamatic")!=load("dynamic")["toolchain"]["dynamatic_binary_sha256"]:
        raise RuntimeError("Dynamatic toolchain hash differs from the validated build")
    def environment(job):
        path=str(dyn/"bin")+":/usr/local/bin:/usr/bin:/bin"
        if not sysroot.is_dir():
            return ["env","LANG=C.UTF-8","PATH="+path,"TMPDIR="+str(RUN/"tmp")]
        return ["bwrap","--unshare-user","--unshare-net","--uid","0","--gid","0","--die-with-parent",
                "--ro-bind",sysroot,"/","--proc","/proc","--dev","/dev","--ro-bind",ROOT,ROOT,
                "--ro-bind",dyn,dyn,"--bind",RUN,RUN,"--bind",RUN/"tmp","/tmp","--chdir",job,
                "--clearenv","--setenv","LANG","C.UTF-8","--setenv","PATH",path,
                "--setenv","HOME",job,"--setenv","TMPDIR","/tmp"]
    interface.environment=environment


def public(row):
    keys = ("status", "cycles", "rtl_sha256", "handshake_buffered_sha256", "checked_words",
            "matched_words", "non_zero_output_words", "timed_out", "expected_sha256", "tb_sha256")
    return {key: row.get(key) for key in keys}


def evaluate(name, decisions):
    base = interface.base
    base.RUN = RUN / "dynamic"
    interface.RUN = RUN
    (RUN / "tmp").mkdir(exist_ok=True, parents=True)
    directory = base.RUN / name
    directory.mkdir(parents=True, exist_ok=True)
    gold = interface.ARCHIVE["kernels"][name]["golden"]
    generic, graph, loc = frontend(name)
    candidate = interface.inject(generic, graph, loc, decisions)
    key = hashlib.sha256(candidate.encode()).hexdigest()
    start = time.monotonic()
    with (directory / "cache.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        cachefile = directory / "cache.json"
        cache = read(cachefile) if cachefile.exists() else {"mlir": {}, "rtl": {}}
        for archived in load("wp2a")["dynamic"][name]["policies"].values():
            if archived.get("backend") == "xsim" and archived.get("expected_sha256") == gold["expected_sha256"]:
                cache["rtl"].setdefault(archived["rtl_sha256"], public(archived))
        compile_calls = sim_calls = 0
        cached=cache["mlir"].get(key,{})
        retry_elab=False
        if RUN!=PHASE3 and cached.get("status") in ("xsim_wall_timeout","xsim_kernel_abort"):
            rtl=cached["rtl_sha256"]
            path=directory/rtl/"comparison.json"
            if path.exists():
                original=read(path)
                retry_elab=(not original.get("unoptimized_retry") and not original.get("elaboration_retry") and
                            (original["logs"][-1].endswith("-xelab.log") or cached["status"]=="xsim_kernel_abort"))
        if retry_elab:
            shutil.copyfile(path,directory/(rtl+"-initial.json"))
            del cache["mlir"][key]
            del cache["rtl"][rtl]
        if key not in cache["mlir"]:
            disk()
            from native_inputs import dynamic_gold, dynamic_sources
            configure_native()
            save(directory / "golden.json",dynamic_gold(name))
            with tempfile.TemporaryDirectory(dir=directory) as tmp:
                job = Path(tmp)
                comp = job / "build/comp"
                comp.mkdir(parents=True)
                src = comp / "candidate.mlir"
                src.write_text(candidate)
                buffered = comp / "handshake_buffered.mlir"
                export = comp / "handshake_export.mlir"
                compile_calls = 1
                try:
                    interface.run(job, "verify.log", [interface.OPT, src], buffered)
                    interface.run(job, "materialize.log", [interface.OPT, buffered, "--handshake-spec-post-buffer",
                                  "--handshake-materialize", "--handshake-canonicalize", "--handshake-hoist-ext-instances"], export)
                    interface.run(job, "lower.log", [interface.OPT, export, "--lower-handshake-to-hw=instrument-ii=0"], comp / "hw.mlir")
                    interface.run(job, "hdl.log", ["bash", interface.DYN / "tools/dynamatic/scripts/write-hdl.sh",
                                                  interface.DYN, job / "build", name, "verilog"])
                except (RuntimeError,TimeoutError,OSError) as exc:
                    disk()
                    if RUN==PHASE3:
                        failure_logs=RUN/"backend_logs"/resolve("L4-dynamic",name)/key
                        failure_logs.mkdir(exist_ok=True,parents=True)
                        for log in job.glob("*.log"):
                            shutil.copyfile(log,failure_logs/log.name)
                    return dict(status="compiler_timeout" if isinstance(exc,TimeoutError) else "compiler_failed",
                                error=str(exc),candidate_sha256=key,compile_calls=1,sim_calls=0,
                                logs={f.name:base.digest(f) for f in job.glob("*.log")},
                                wall_seconds=time.monotonic()-start)
                manifest = base.manifest(base.rtl_files(job / "build/hdl"))
                rtl = hashlib.sha256(manifest.encode()).hexdigest()
                if RUN==PHASE3:
                    dest=RUN/"netlists"/resolve("L4-dynamic",name)/rtl
                    if not dest.is_dir():
                        shutil.copytree(job/"build/hdl",dest)
                if rtl not in cache["rtl"]:
                    dynamic_sources(name,job)
                    row = dict(job=base.rel(job), rtl_sha256=rtl, handshake_buffered_sha256=base.digest(buffered))
                    _OPTIONS.unoptimized=retry_elab
                    try:
                        interface.simulate(name,row,500000)
                    finally:
                        _OPTIONS.unoptimized=False
                    row["unoptimized_retry"]=retry_elab
                    sim_calls = 1 + int("elaboration_retry" in row)
                    last=ROOT/row["logs"][-1] if row.get("logs") else None
                    kernel_abort=(row["status"]=="simulation_failure" and last and
                                  "FATAL_ERROR: Vivado Simulator kernel" in last.read_text(errors="replace"))
                    elab_timeout=row["status"]=="xsim_wall_timeout" and last and last.name.endswith("-xelab.log")
                    if not retry_elab and not row.get("elaboration_retry") and (kernel_abort or elab_timeout):
                        save(directory/(rtl+"-initial.json"),row)
                        shutil.copyfile(last,directory/(rtl+"-initial.log"))
                        prior_tb=row["tb_sha256"]
                        row=dict(job=base.rel(job),rtl_sha256=rtl,handshake_buffered_sha256=base.digest(buffered))
                        _OPTIONS.unoptimized=True
                        try:
                            base.simulate(name,row,240,500000,"xsim")
                        finally:
                            _OPTIONS.unoptimized=False
                        if row["tb_sha256"]!=prior_tb:
                            raise ValueError("XSim retry testbench changed")
                        row["unoptimized_retry"]=True
                        sim_calls+=1+int("elaboration_retry" in row)
                    if row["status"]=="simulation_failure" and row.get("logs") and "FATAL_ERROR: Vivado Simulator kernel" in (
                            ROOT/row["logs"][-1]).read_text(errors="replace"):
                        row["status"]="xsim_kernel_abort"
                    if row["status"]=="xsim_wall_timeout" and not row["logs"][-1].endswith("-xsim.log"):
                        row["status"]="xsim_elaboration_timeout"
                    receipt = directory / rtl
                    receipt.mkdir(exist_ok=True)
                    for i, path in enumerate(row.get("logs", [])):
                        shutil.copyfile(ROOT / path, receipt / f"stage-{i}.log")
                    if RUN==PHASE3:
                        for comparison in job.glob("sim-*/comparison.json"):
                            folder=receipt/comparison.parent.name
                            folder.mkdir(exist_ok=True)
                            for src in (comparison,*comparison.parent.glob("*.log")):
                                shutil.copyfile(src,folder/src.name)
                        for log in job.glob("*.log"):
                            shutil.copyfile(log,receipt/log.name)
                    save(receipt / "comparison.json", row)
                    if row["status"] not in ("passed", "output_mismatch", "degenerate_output", "simulation_cycle_limit", "xsim_wall_timeout", "xsim_kernel_abort", "xsim_elaboration_timeout"):
                        if RUN!=PHASE3:
                            raise RuntimeError("XSim infrastructure failure, see private comparison receipt")
                    if row["status"] == "passed" and not (row["checked_words"] == row["matched_words"] and row["non_zero_output_words"] > 0):
                        raise ValueError("inconsistent XSim comparison")
                    cache["rtl"][rtl] = public(row)
                if retry_elab:
                    for previous in cache["mlir"].values():
                        if previous["rtl_sha256"]==rtl:
                            previous.update(cache["rtl"][rtl])
                cache["mlir"][key] = dict(cache["rtl"][rtl], handshake_buffered_sha256=base.digest(buffered))
                save(cachefile, cache)
        return dict(cache["mlir"][key], candidate_sha256=key, compile_calls=compile_calls,
                    sim_calls=sim_calls, wall_seconds=time.monotonic()-start)

#!/usr/bin/env python3
"""Implement functionally verified Dynamatic configurations with the paper's 10 ns OOC flow."""
import argparse
import fcntl
import hashlib
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import re
import sys
import tempfile

sys.dont_write_bytecode = True
from run_dynamatic_baselines import (ROOT, RUN, PHYSICAL_CONFIGS, PHYSICAL_SELECTION, FAMILY, collect, command, digest,
                                     manifest, put, read, rel, rtl_files)

TCL = ROOT / "experiments/operator_scheduling/paper_physical.tcl"
VIVADO = Path("/vitis/2025.2/Vivado/bin/vivado")


def metrics(d, cycles):
    t = dict(x.split("\t", 1) for x in (d / "timing.tsv").read_text().splitlines())
    wns, whs = float(t["wns_ns"]), float(t["whs_ns"])
    route = (d / "post_route_status.rpt").read_text()
    util = (d / "post_route_util.rpt").read_text()
    def nets(kind):
        return int(re.search(r"# of " + kind + r"[. ]+:\s*(\d+)", route)[1])
    def count(label):
        return float(re.search(r"^\|\s*" + label + r"\s*\|\s*([\d,.]+)", util, re.M)[1].replace(",", ""))
    errors, full, total = nets("nets with routing errors"), nets("fully routed nets"), nets("routable nets")
    ok = errors == 0 and full == total and full > 0
    closed = ok and wns >= 0 and whs >= 0
    return {"status": "routed" if ok else "incomplete_routing", "vivado": t["vivado"], "part": t["part"],
            "routing_errors": errors, "routed_nets": full, "routable_nets": total, "wns_ns": wns, "whs_ns": whs,
            "lut": int(count(r"Slice LUTs\*?")), "ff": int(count("Slice Registers")), "dsp": int(count("DSPs")),
            "bram_tile": count("Block RAM Tile"), "closed_100mhz": closed,
            "time_100mhz_ns": cycles * 10 if closed else None,
            "estimated_free_fmax_time_ns": round(cycles * (10 - wns), 3) if ok else None}


def ooc_flow(vhdl):
    # All commands from synth through route and reporting come directly from the shared Tcl.
    flow = TCL.read_text()
    hook = "read_verilog -sv $rtl"
    if flow.count(hook) != 1:
        raise ValueError("paper_physical.tcl HDL reader changed")
    readers = ['read_vhdl -vhdl2008 [file join $rtl {' + p.name + '}]' for p in vhdl]
    readers += ['set rtl [lsort [glob -nocomplain -directory $rtl *.v *.sv]]', hook]
    flow = flow.replace(hook, "\n".join(readers))
    flow = flow.replace("create_clock -name clk", 'if {[llength [get_cells -quiet -hier -filter {IS_BLACKBOX == 1}]]} {error "Unresolved black box"}\ncreate_clock -name clk')
    return flow


def implement(k, cfg, timeout):
    d = RUN / k
    record = read(d / (cfg + ".json"))
    reference = None
    if record["status"] == "passed":
        hdl = ROOT / record["job"] / "build/hdl"
        files = rtl_files(hdl)
        vhdl = sorted((f for f in files if f.suffix in {".vhd", ".vhdl"}),
                      key=lambda p: (not p.stem.endswith("_core"), p.name))
        flow = ooc_flow(vhdl)
        flow_hash = hashlib.sha256(flow.encode()).hexdigest()
        source_list = manifest(files)
        if hashlib.sha256(source_list.encode()).hexdigest() != record["rtl_sha256"]:
            raise ValueError(f"{k}/{cfg}: current RTL disagrees with functional verification")
    for path in sorted(d.glob("*-ooc-*/result.json")) if record["status"] == "passed" else ():
        prior = read(path)
        if (prior["status"] == "routed" and prior["rtl_sha256"] == record["rtl_sha256"]
                and prior["reference_tcl_sha256"] == digest(TCL) and prior["flow_sha256"] == flow_hash
                and all((path.parent / name).is_file() for name in
                        ("rtl.sha256", "timing.tsv", "post_route_status.rpt", "post_route_timing.rpt", "post_route_util.rpt"))
                and digest(path.parent / "rtl.sha256") == prior["rtl_sha256"]):
            reference = prior
            if Path(prior["dir"]).name.startswith(cfg + "-ooc-"):
                break
    r = {"status": "ineligible", "l3_status": record["status"], "cycles": record["cycles"],
         "rtl_sha256": record["rtl_sha256"], "reference_tcl_sha256": digest(TCL)}
    if record["status"] != "passed":
        r["reason"] = "功能或非退化门槛未通过"
    elif reference:
        r = dict(reference, cycles=record["cycles"])
        r.update(metrics(ROOT / reference["dir"], record["cycles"]))
        source_cfg = Path(r["dir"]).name.split("-ooc-")[0]
        if source_cfg != cfg:
            r.update(status="identical_rtl", reused_config=source_cfg,
                     reason="同程序、相同原始 HDL 清单与 OOC 流程，复用已布线报告")
    else:
        folder = Path(tempfile.mkdtemp(prefix=cfg + "-ooc-", dir=d))
        r.update(dir=rel(folder), log=rel(folder / "console.log"))
        try:
            (folder / "rtl.sha256").write_text(source_list)
            script = folder / "ooc.tcl"
            script.write_text(flow)
            r.update(verilog_files=len(files) - len(vhdl), vhdl_files=[f.name for f in vhdl], flow_sha256=digest(script))
            env = os.environ.copy()
            for name in ("LM_LICENSE_FILE", "XILINXD_LICENSE_FILE", "GRB_LICENSE_FILE"):
                env.pop(name, None)
            # Vivado creates flow subdirectories below the working directory and TMPDIR.
            env.update(TMPDIR=str(folder))
            command([VIVADO, "-mode", "batch", "-log", "vivado.log", "-journal", "vivado.jou",
                     "-source", script, "-tclargs", hdl, k, "clk"],
                    folder, folder / "console.log", timeout, env=env)
            r.update(metrics(folder, record["cycles"]))
        except (ValueError, RuntimeError, TimeoutError, OSError, TypeError, KeyError) as e:
            log = folder / "console.log"
            lines = log.read_text(errors="replace").splitlines() if log.exists() else []
            r.update(status="vivado_timeout" if isinstance(e, TimeoutError) else "vivado_failure",
                     reason=str(e), diagnostics=[s[:400] for s in lines if s.startswith("ERROR:")][:6])
        put(folder / "result.json", r)
    put(d / ("physical_" + cfg + ".json"), r)
    print(k, cfg, r["status"], r.get("wns_ns"), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--kernel", nargs="+", choices=FAMILY, default=PHYSICAL_SELECTION)
    p.add_argument("--config", nargs="+", choices=PHYSICAL_CONFIGS, default=PHYSICAL_CONFIGS)
    p.add_argument("--jobs", type=int, default=4)
    p.add_argument("--timeout", type=int, default=1800)
    args = p.parse_args()
    if min(args.jobs, args.timeout) < 1:
        p.error("positive jobs and timeout required")
    def by_kernel(k):
        with (RUN / k / ".physical.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for cfg in args.config:
                implement(k, cfg, args.timeout)
    with ThreadPoolExecutor(max_workers=args.jobs) as pool:
        list(pool.map(by_kernel, args.kernel))
    collect()


if __name__ == "__main__":
    main()

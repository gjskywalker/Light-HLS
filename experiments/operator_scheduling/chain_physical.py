"""Route the frozen chain policy on the same seven programs as the earlier physical comparison."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path

from flow_pilot import HERE, read_json, write_json
from paper_order_flow import hashfile
from paper_physical import command, implementation


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--run", type=Path, required=True)
    cli.add_argument("--split", required=True, choices=["dev","holdout"])
    args = cli.parse_args()
    run = args.run.resolve()
    previous = read_json(HERE/"paper_physical_final_20261125.json")["cases"]
    freeze = read_json(run/"frozen-policy.json")
    label = freeze["novel"] if args.split == "dev" else "frozen"
    simulation = read_json(run/(label+"-"+args.split+".json"))["cases"]
    cpus = sorted(os.sched_getaffinity(0))[:2]
    affinity = ",".join(map(str, cpus))

    def route(name):
        baseline = previous[name]["agent"]
        case = "vericert24_"+name
        record = simulation[case]
        if record["status"] != "valid":
            raise ValueError("only functionally verified RTL can be routed")
        rtl = run/(label+"-"+args.split)/case/"hls/reports/rtl/top.v"
        if hashfile(rtl) != record["rtl_sha256"] or baseline["cycles"] != record["base"]:
            raise ValueError(f"{name}: RTL or reference differs")
        if record["rtl_sha256"] == baseline["rtl_sha256"]:
            raw = baseline
            observed = "identical frozen RTL"
        else:
            folder = run/"route"/name
            folder.mkdir(parents=True, exist_ok=True)
            fingerprint = folder/"input.sha256"
            if fingerprint.exists() and fingerprint.read_text().strip() != record["rtl_sha256"]:
                raise ValueError(f"{name}: route cache mismatch")
            fingerprint.write_text(record["rtl_sha256"]+"\n")
            if not (folder/"timing.tsv").is_file():
                command(["taskset","-c",affinity,"vivado","-mode","batch","-notrace","-source",
                         str(HERE/"paper_physical.tcl"),"-tclargs",str(rtl),"benchmark_main","ap_clk"],
                        folder,"capture.log")
            raw = implementation(folder)
            observed = "new OOC route"
        if raw["vivado"] != baseline["vivado"] or raw["part"] != baseline["part"]:
            raise ValueError(f"{name}: physical tool or device differs")
        keys = ["lut","ff","dsp","bram18_equiv","wns_ns","whs_ns","delay_ns"]
        measured = {key:raw[key] for key in keys}
        measured.update(cycles=record["cycles"], meets_100mhz=raw["wns_ns"]>=0 and raw["whs_ns"]>=0,
                        estimated_us=round(record["cycles"]*raw["delay_ns"]/1000,4))
        old = {key:baseline[key] for key in keys}
        old.update(cycles=baseline["cycles"], meets_100mhz=baseline["meets_100mhz"],
                   estimated_us=baseline["execution_us_at_design_delay"])
        deployed = freeze["winner"] != "control" and record["eligible"]
        return name, {"baseline":old,"candidate":measured,"candidate_source":observed,
                      "candidate_deployed":deployed, "rtl_sha256":record["rtl_sha256"],
                      "bambu_us":previous[name]["bambu"]["execution_us_at_design_delay"]}

    names = [n for n in previous if "vericert24_"+n in simulation]
    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = dict(pool.map(route, names))
    write_json(run/("physical-"+args.split+".json"),rows)


if __name__ == "__main__":
    main()

"""Bundle verified chaining measurements and repeat the signed-input tests for deployed RTL."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from statistics import geometric_mean
from chain_search import HERE, SINGLE, read_json, write_json
from paper_final_arrays_stress import CASES, check_rtl
from paper_order_flow import hashfile


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=["stress","collect"])
    cli.add_argument("--run", type=Path, required=True)
    cli.add_argument("--output", type=Path)
    args = cli.parse_args()
    run = args.run.resolve()
    freeze = read_json(run/"frozen-policy.json")
    reference = read_json(run/"control-dev.json")
    for name, digest in freeze["dev_hashes"].items():
        if hashfile(run/(name+"-dev.json")) != digest:
            raise ValueError(f"development measurements changed after freeze: {name}")
    arms = {}
    for split in ("dev","holdout"):
        labels = {"control":"control", "candidate":freeze["novel"] if split=="dev" else "frozen",
                  "budget":"budget", "cuts":"cuts"}
        arms[split] = {}
        for role,label in labels.items():
            record = read_json(run/(label+"-"+split+".json"))
            if any(record[key] != reference[key] for key in ("compiler_sha256","protocol_sha256")):
                raise ValueError(f"{label}/{split}: compiler or input protocol mismatch")
            if role=="candidate" and record["policy"] != freeze["policy"]:
                raise ValueError("measurement uses a different policy from the frozen selection")
            arms[split][role] = record["cases"]
    if args.action == "stress":
        official = read_json(HERE/"paper_final_arrays_20261125.json")["cases"]
        output = run/"stress"
        output.mkdir()
        def one(name):
            key = "vericert24_"+name
            split = "dev" if key in arms["dev"]["control"] else "holdout"
            rows = arms[split]
            use = freeze["winner"] != "control" and rows["candidate"][key]["eligible"]
            row = rows["candidate" if use else "control"][key]
            label = (freeze["novel"] if split=="dev" else "frozen") if use else "control"
            rtl = run/(label+"-"+split)/key/"hls/reports/rtl/top.v"
            auth = dict(official[key]["agent"], rtl_sha256=row["rtl_sha256"], cycles=row["cycles"])
            # SYR2K has zero A/B on the published input. Preserve C's nonzero initialization.
            site = ("for_cond1_preheader_i10", ["A","B"]) if name == "syr2k" else None
            result = check_rtl(name, SINGLE, rtl, label, official[key]["checksum"], auth, output, site)[1]
            if any(v["mismatches"] or v["rtl_checksum"] != v["native_checksum"] for v in result["vectors"]):
                raise ValueError(f"signed operand regression: {name}")
            return name,result
        with ThreadPoolExecutor(max_workers=4) as pool:
            write_json(run/"stress.json", dict(pool.map(one,[*CASES,"syr2k"])))
        return
    if args.output is None:
        cli.error("collect requires --output")
    audit = read_json(HERE/"bambu_archive_audit.json")["cases"]
    out = {"baseline_commit":"37dd8b4687deb4f6cfb5d7d4fc4586fcf9beaeb0",
           "selection":freeze, "model_calls":{k:read_json(run/(k+"-policy.json")) for k in ("first","feedback")},
           "feedback_dev":read_json(run/"feedback-dev.json")["cases"], "measurements":arms,
           "physical":{k:v for split in arms for k,v in read_json(run/("physical-"+split+".json")).items()},
           "stress":read_json(run/"stress.json"), "summary":{},
           "compiler_sha256":read_json(run/"control-dev.json")["compiler_sha256"],
           "reference_protocol_sha256":hashfile(SINGLE/"protocol.json"),
           "source_hashes":{p.name:hashfile(p) for p in [HERE/"chain_search.py",HERE/"chain_physical.py",
               HERE/"chain_results.py",HERE/"paper_physical.tcl",
               HERE.parents[1]/"Light_HLS/Implementations/HI_OperationScheduling/HI_OperationScheduling.cc"]}}
    for split,rows in arms.items():
        names = rows["control"]
        for variant,group in rows.items():
            if set(group) != set(names) or any(names[n]["ir_sha256"] != v["ir_sha256"] or
                    not names[n]["same_rtl"] or names[n]["config_sha256"] != v["config_sha256"]
                    for n,v in group.items()):
                raise ValueError("unpaired experiment")
            ratios, wins = [],0
            for n,v in group.items():
                good = v["eligible"] and v["status"]=="valid"
                count = v["cycles"] if good else v["base"]
                ratios.append(count/v["base"])
                wins += count < audit[n[11:].replace("_","-")]["opt"]["cycles"]
            out["summary"].setdefault(split,{})[variant] = {
                "geomean":geometric_mean(ratios), "faster":sum(x<1 for x in ratios),
                "tied":ratios.count(1), "slower":sum(x>1 for x in ratios),
                "resource_rejected":sum(bool(v["excess_units"]) for v in group.values()),
                "bambu_wins_by_light":wins}
    write_json(args.output,out)


if __name__ == "__main__":
    main()

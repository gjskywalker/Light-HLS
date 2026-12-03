"""Reconstruct v1 comparison reports, budget curves, and paired rank tests."""
from collections import Counter, defaultdict
from functools import lru_cache
import hashlib
import json
import math
import statistics

from attribution import gm, measured_cycles, ranking, report, stats
from measurements import effective_cycles, grid_point, loops, normalize, physical_index
from registry import HERE, RUN, cases, identifiers, load, read, save

SPACES={"loops":"L3","triples":"L4-static","scalar":"L4-static","dynamic":"L4-dynamic"}


@lru_cache(None)
def archived(track, split):
    ids=cases(track,split)
    arms=defaultdict(list)
    for i in ids:
        n=identifiers()[i]
        if track=="L1":
            c=load("l1")["graphs"][n]
            choices={k:c[k] for k in ("critical_path","independent","feedback")}
            choices["null"]={"status":"policy_rejected"}
            choices["author_reference"]={"cycles":c["expert_cycles"]}
        elif track=="L2":
            c=load("l2")["cases"][i]
            choices={k:c[k] for k in ("native","critical_path","null","replay_exact")}
            choices["graph_exact"]=c["graph_exact"]["replay"]
        elif track=="L3":
            c=load("l3")["cases"][n]
            choices=dict(c["baselines"],null=c["baselines"]["native"])
            choices["loop_oracle"]=min([c["baselines"]["native"],*c["candidates"]],key=lambda r:r["cycles"])
            choices["one_probe"]=loops(i,{"loop_ids":[0] if c["probes"] else []})
        elif track=="L4-static":
            c=load("l4")["cases"][n]
            choices=dict(load("wp2a")["static"][n]["policies"])
            choices.update(single_percent=grid_point(i,[85,False,0]),dev_grid=grid_point(i,load("l4")["dev_only_freeze"]["selection"]["params"]),
                           per_program_grid=min(c["points"],key=lambda r:r["deployed_cycles"]))
        else:
            c=load("wp2a")["dynamic"][n]
            b=load("dynamic")["kernels"][n]["configurations"]
            choices=dict(c["policies"],on_merges=b["on_merges_"+c["memory"]],fpga20_cbc=b["fpga20_auto"],
                         fpl22_cbc=b["fpl22_auto"],on_merges_mc=b["on_merges_mc"])
            choices["observed_oracle"]=min([r for r in [*b.values(),c["policies"]["A"],c["policies"]["B"]]
                                           if r["status"]=="passed"],key=lambda r:effective_cycles(r["cycles"]))
        for label,r in choices.items():
            arms[label].append(normalize(track,i,r))
    return dict(arms)


def controls(track,split):
    labels={"L1":("critical_path",None),"L2":("critical_path",None),"L3":("manual_joint","one_probe"),
            "L4-static":("width","single_percent"),"L4-dynamic":("A","B")}
    return {k:gm(r["deploy"]/r["base"] for r in archived(track,split)[p]) if p else None
            for k,p in zip(("manual_heuristic","single_knob_control"),labels[track])}


def bambu(split):
    arms=defaultdict(list)
    for i in cases("L3",split):
        name=identifiers()[i]
        if split=="holdout":
            choices=load("holdout")["candidates"][name]["bambu"]
        else:
            choices={}
            for source in ("bambu","bambu_interactions","bambu_ports"):
                choices.update(load(source)["cases"][name.removeprefix("vericert24_")])
        default=choices["default"]
        bound=min(r["cycles"] for r in choices.values() if r["status"]=="valid")
        for label,r in choices.items():
            valid=r["status"]=="valid"
            physical=physical_index().get(r.get("rtl_sha256"))
            row=dict(id=i,status=r["status"],base=default["cycles"],raw=r.get("cycles"),
                     deploy=r["cycles"] if valid else default["cycles"],oracle=bound,rtl_sha256=r.get("rtl_sha256"),
                     ref_rtl=default["rtl_sha256"],gates=[True,valid,None,None,None,
                     physical["closed_100mhz"] if physical else None],physical=physical,
                     ref_physical=physical_index().get(default["rtl_sha256"]))
            arms[label].append(row)
    return [report("L3-Bambu",split,label,rows,{"single_knob_control":1.0} if
            all(v["deploy"]==v["base"] for v in arms["fixed_priority"]) else
            {"single_knob_control":gm(v["deploy"]/v["base"] for v in arms["fixed_priority"])}) for label,rows in arms.items()]


def compact_reference(rows, observations):
    refs=[]
    for r in rows:
        # Store actual charged costs on the occurrence, separate from the measurement identity.
        costs={k:r[k] for k in ("compile_calls","sim_calls","wall_seconds") if r.get(k)}
        value={k:v for k,v in r.items() if k not in ("compile_calls","sim_calls","wall_seconds")}
        key=hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":")).encode()).hexdigest()
        observations.setdefault(key,value)
        refs.append({"measurement":key,**costs} if costs else key)
    return refs


def expanded(refs, observations):
    return [dict(observations[ref["measurement"]],**{k:v for k,v in ref.items() if k!="measurement"})
            if isinstance(ref,dict) else observations[ref] for ref in refs]


def summarize_search(searches):
    observations, trajectories, scaling, seed_reports = {}, {}, [], []
    for space,traces in searches.items():
        track=SPACES[space]
        trajectories[space]=[]
        groups=defaultdict(list)
        for trace in traces:
            seen=set()
            candidate_rows=[]
            frozen={}
            prefix={}
            for b,c in enumerate(trace["candidates"],1):
                rows=c["rows"]
                seen.update((r["id"],r["rtl_sha256"]) for r in rows if r.get("rtl_sha256"))
                candidate_rows.append(dict(params=c["params"],dev_ratio=c["dev_ratio"],
                                           valid_count=c["valid_count"],wall_seconds=c["wall_seconds"],
                                           rows=compact_reference(rows,observations)))
                prefix["wall_seconds"]=prefix.get("wall_seconds",0)+c["wall_seconds"]
                for row in rows:
                    for k in ("compile_calls","sim_calls"):
                        prefix[k]=prefix.get(k,0)+(row.get(k) or 0)
                w=trace["winners"].get(str(b),trace["winners"].get(b))
                if w is None:
                    continue
                ordinal=next(j for j,c0 in enumerate(candidate_rows) if c0["params"]==w["params"])
                frozen[b]={"candidate_index":ordinal,"dev_ratio":w["dev_ratio"],"valid_count":w["valid_count"],
                           "dev_optimal":w["dev_optimal"]}
                repeats=1-len(seen)/(b*len(rows))
                for split in ("dev","eval","holdout"):
                    if split=="dev":
                        data=expanded(candidate_rows[ordinal]["rows"],observations)
                    elif split not in w:
                        continue
                    else:
                        data=w[split]
                        frozen[b][split]=compact_reference(data,observations)
                        frozen[b][split+"_wall_seconds"]=w[split+"_wall_seconds"]
                    costs={k:prefix[k]+(sum((r.get(k) or 0) for r in data) if split!="dev" else 0)
                           for k in prefix}
                    costs["wall_seconds"]=prefix["wall_seconds"]+w.get(split+"_wall_seconds",0)
                    result=report(track,split,trace["method"],data,controls(track,split),cost=costs)
                    result.update(space=space,budget=b,seed=trace["seed"],dev_optimal=w["dev_optimal"],
                                  dev_rtl_repeat_rate=repeats,timeout_rate=sum(bool(r.get("timed_out")) for r in data)/len(data))
                    if space=="dynamic":
                        result["cycle_limit_rate"]=sum(r["status"]=="simulation_cycle_limit" for r in data)/len(data)
                        result["wall_timeout_rate"]=sum(r["status"]=="xsim_wall_timeout" for r in data)/len(data)
                        result["elaboration_timeout_rate"]=sum(r["status"]=="xsim_elaboration_timeout" for r in data)/len(data)
                    seed_reports.append(result)
                    groups[trace["method"],b,split].append(result)
            trajectories[space].append(dict(seed=trace["seed"],method=trace["method"],candidates=candidate_rows,winners=frozen))
        for (method,b,split),records in groups.items():
            scaling.append(dict(space=space,method=method,budget=b,split=split,seed_count=len(records),
                         **{k:stats([r[k] for r in records]) for k in ("valid_count","raw_geomean_ratio","deployed_geomean_ratio",
                            "feasibility_gated_hcr","dev_optimal","dev_rtl_repeat_rate","timeout_rate","rtl_changed_rate")},
                         **({k:stats([r[k] for r in records]) for k in ("cycle_limit_rate","wall_timeout_rate",
                              "elaboration_timeout_rate")} if space=="dynamic" else {})))
    means=defaultdict(list)
    for r in seed_reports:
        means[r["space"],r["budget"],r["split"]].append(r["deployed_geomean_ratio"])
    averages={k:statistics.mean(v) for k,v in means.items()}
    for r in seed_reports:
        mean=averages[r["space"],r["budget"],r["split"]]
        r["attributed_net_gain_vs_counterfactuals"]["classical_search_mean"]=1-r["deployed_geomean_ratio"]/mean
        r["counterfactual_ratios"]["classical_search_mean"]=mean
    return dict(measurements=observations,trajectories=trajectories,budget_scaling=scaling,
                search_attribution=seed_reports),averages


def panorama(averages):
    reports=[]
    for track in ("L1","L2","L3","L4-static","L4-dynamic"):
        splits=(("demo","dev","eval") if track=="L1" else ("dev","eval","holdout") if track in ("L3","L4-static") else ("dev","eval"))
        for split in splits:
            refs=controls(track,split)
            space={"L3":"loops","L4-static":"triples","L4-dynamic":"dynamic"}.get(track)
            refs["classical_search_mean"]=averages.get((space,8 if space=="dynamic" else 16,split))
            reports.extend(report(track,split,arm,rows,refs) for arm,rows in archived(track,split).items())
    for split in ("dev","eval","holdout"):
        reports.extend(bambu(split))
    return reports


def cross_layer():
    result={"L1_to_L2":ranking([]),"L2_to_L3":ranking([])}
    for split in ("dev","eval","holdout"):
        before=archived("L3",split)["agent_joint"]
        after=archived("L4-static",split)["frozen"]
        assert [r["id"] for r in before]==[r["id"] for r in after]
        result["L3_to_L4_static_"+split]=ranking([(a["deploy"]/a["base"],b["deploy"]/a["base"]) for a,b in zip(before,after)])
    for track in ("L4-static","L4-dynamic"):
        rows=[r for s in (("dev","eval","holdout") if track=="L4-static" else ("dev","eval"))
              for r in archived(track,s)["frozen" if track=="L4-static" else "B"] if r["physical"] and r["ref_physical"]]
        result[track+"_to_physical"]=ranking([(measured_cycles(r)/r["base"],r["physical"]["estimated_free_fmax_time_ns"]/
                    r["ref_physical"]["estimated_free_fmax_time_ns"]) for r in rows])
        result[track+"_to_physical"].update(signoff_losses_100mhz=sum(r["ref_physical"]["closed_100mhz"] and not
            r["physical"]["closed_100mhz"] for r in rows),free_fmax_inversions=sum((measured_cycles(r)-r["base"])*(
            r["physical"]["estimated_free_fmax_time_ns"]-r["ref_physical"]["estimated_free_fmax_time_ns"])<0 for r in rows))
    return result


def physical_report(nominal):
    """100 MHz deployment on the matched cohort with a signable fallback."""
    from measurements import physical_index
    coverage=Counter()
    rows=[]
    for r in nominal["rows"]:
        baseline=r["ref_physical"]
        candidate=r["physical"]
        if not baseline:
            coverage["reference_unmeasured"]+=1
            continue
        if not baseline["closed_100mhz"]:
            coverage["reference_unclosed"]+=1
            continue
        if not candidate and r["deploy"]!=r["base"]:
            coverage["candidate_unmeasured"]+=1
            continue
        if not candidate and r["status"] in ("valid","passed"):
            coverage["candidate_unmeasured"]+=1
            continue
        ok=r["status"] in ("valid","passed") and candidate and candidate["closed_100mhz"]
        row=dict(r,deploy=r["deploy"] if ok else r["base"])
        # The oracle for the signed subset uses matching, measured feasible netlists.
        name=identifiers()[r["id"]]
        if nominal["track"]=="L4-static":
            arms=load("l4")["cases"][name]["points"]
        else:
            arms=[*load("dynamic")["kernels"][name]["configurations"].values(),
                  *load("wp2a")["dynamic"][name]["policies"].values()]
        signed=[a["cycles"] for a in arms if a["status"] in ("valid","passed") and a.get("cycles") is not None
                and (physical_index().get(a.get("rtl_sha256")) or {}).get("closed_100mhz")]
        if nominal["track"]=="L4-dynamic":
            signed=[effective_cycles(span) for span in signed]
        row["oracle"]=min([r["base"],*signed])
        rows.append(row)
    coverage["scored"]=len(rows)
    extension=report(nominal["track"]+"-100MHz",nominal["split"],nominal["policy"],rows) if rows else None
    return dict(coverage=dict(coverage),attribution=extension)

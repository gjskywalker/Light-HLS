"""打包逐种子证据并从实测记录生成可复算的统计和图表。"""
import argparse
import ast
import base64
import gzip
import hashlib
import json
import math
import re
import os
import tempfile
import statistics
import shutil
import subprocess
from collections import Counter, defaultdict
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from run_phase3_matrix import MODELS, SEEDS, cells, checkpoint, smoke_gate, utc
from attribution import FUNNEL, gm, stats, report
from model_adapters import QUERIES, TOKEN_KEYS, safe_event
from phase3_physical import signoff, sha
from phase3_r1_audit import BASELINE, HISTORICAL, effort_by_model, effort_stats, first_release, l2_behavior, reuse_evidence, truncation_by_track
from registry import HERE, PHASE3, TRACKS, cases, graph, identifiers, load, provenance, read, save
from summary import controls

DATE="20261203"
DETAIL=HERE/f"phase3_model_matrix_details_{DATE}.json.gz"
MAIN=HERE/f"phase3_model_matrix_{DATE}.json"
REPORT=HERE/f"phase3_report_{DATE}.md"
QUALITY=("valid_count","raw_geomean_ratio","deployed_geomean_ratio","feasibility_gated_hcr","rtl_changed_rate","unique_rtl_count")
MODES=("outcome_only","fixed_diagnostics","active_query")
SPACES={"L3":"loops","L4-static":"triples","L4-dynamic":"dynamic"}
BRAND=re.compile(r"light(?:-)?hls",re.I)


def encode(data):
    return json.dumps(data,ensure_ascii=False,separators=(",",":"),allow_nan=False).encode()


def portable(value):
    if isinstance(value,str):
        return BRAND.sub("Light-weight HLS Backend",value)
    if isinstance(value,list):
        return [portable(v) for v in value]
    if isinstance(value,dict):
        return {portable(k):portable(v) for k,v in value.items()}
    return value


def exact_file(path):
    raw=path.read_bytes()
    try:
        s=raw.decode()
        if not BRAND.search(s):
            return dict(sha256=hashlib.sha256(raw).hexdigest(),text=s)
    except UnicodeDecodeError:
        pass
    return dict(sha256=hashlib.sha256(raw).hexdigest(),base64=base64.b64encode(raw).decode("ascii"))


@lru_cache(None)
def published():
    release=read(HERE/"wp2b_baselines_20261203.json")
    link=release["detail_archive"]
    assert sha(HERE/link["path"])==link["sha256"]
    with gzip.open(HERE/link["path"],"rt") as f:
        return json.load(f)["search_attribution"]


@lru_cache(None)
def baselines(track,split):
    space=SPACES.get(track)
    result=dict(native=1.0,manual=controls(track,split)["manual_heuristic"],classical_by_seed={})
    from phase3_classical import FOLDER
    local=FOLDER/(track+"-reports.json")
    supplementary=track in ("L1","L2")
    result["classical_source"]="phase3_scheduling_control" if supplementary else "wp2b_search_attribution"
    if supplementary:
        space=track+"_priority"
        source=read(local) if local.exists() else []
    else:
        source=published()
    from measurements import reference
    result["oracle"]=gm(reference(track,i)[1]/reference(track,i)[0] for i in cases(track,split))
    for b,label in ((4,"B4"),(8 if track=="L4-dynamic" else 16,"max")):
        matched=[r for r in source if r["split"]==split and r["budget"]==b and r["seed"] in SEEDS]
        rows=[r for r in matched if r["space"]==space]
        result["classical_search_"+label]=statistics.mean([r["deployed_geomean_ratio"] for r in rows]) if rows else None
        by_seed=defaultdict(list)
        for r in rows:
            by_seed[str(r["seed"])].append(r["deployed_geomean_ratio"])
        result["classical_by_seed"]["classical_search_"+label]={k:statistics.mean(v) for k,v in by_seed.items()}
        for method in ("random","evolutionary"):
            selected=[r for r in rows if r["policy"]==method]
            result[method+"_"+label]={k:stats([r[k] for r in selected]) for k in QUALITY}
            if track=="L4-static":
                scalar=[r for r in matched if r["policy"]==method and r["space"]=="scalar"]
                result["scalar_"+method+"_"+label]={k:stats([r[k] for r in scalar]) for k in QUALITY}
    return result


def policy_kind(track,source):
    if not source:
        return "no_policy"
    try:
        tree=ast.parse(source)
    except SyntaxError:
        return "syntax_rejected"
    entry=next((n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in (
        "schedule","priority","select_loops","select_chaining","place_buffers")),None)
    if not entry or not entry.args.args:
        return "invalid_entry"
    keys={n.value for n in ast.walk(entry) if isinstance(n,ast.Constant) and isinstance(n.value,str)}
    uses_input=any(isinstance(n,ast.Name) and n.id==entry.args.args[0].arg for n in ast.walk(entry))
    if "params" in keys:
        return "adaptive_grid_wrapper" if uses_input else "constant_grid_wrapper"
    if "weights" in keys and not uses_input:
        return "constant_weights"
    return "structural_code" if uses_input else "constant_rule"


@lru_cache(None)
def loop_replay(source,ident):
    from policy_sandbox import infer
    from policies import decision_digest
    import time
    start=time.monotonic()
    try:
        value=infer(source,"select_loops",graph("L3",ident))
        return dict(status="returned",decision=value,sha256=decision_digest(value),
                    analysis_seconds=time.monotonic()-start)
    except (ValueError,TimeoutError,subprocess.SubprocessError,TypeError) as exc:
        return dict(status="policy_rejected",error=str(exc),analysis_seconds=time.monotonic()-start)


def observe_winner(run):
    track=run["cell"][1]
    digest=run["dev_trajectory"][-1]["prefix_winner"]
    winner=next((t for t in run["dev_trajectory"] if t["accepted"] and t["policy_sha256"]==digest),None)
    if not winner:
        return dict(form="no_policy",ast_form="no_policy")
    source=winner["policy"]
    from native_inputs import materialize
    materialize(PHASE3/"model_policies"/digest/"policy.py",source)
    ast_form=policy_kind(track,source)
    if track not in ("L3","L4-static","L4-dynamic"):
        return dict(form=ast_form,ast_form=ast_form)
    records={}
    shapes=set()
    seen=set()
    for rep in [winner["report"],*run["reports"]]:
        for row in rep["rows"]:
            ident=row["id"]
            if track=="L3":
                obs=loop_replay(source,ident)
            elif row.get("decision_sha256"):
                key=row["decision_sha256"]
                data=read(PHASE3/"eval_cache"/track/ident/(key+".json"))
                obs=dict(status="returned",decision=data["decision"],sha256=key)
            else:
                obs=dict(status="no_decision")
            records[ident]=obs
            if obs["status"]=="returned":
                val=obs["decision"]
                seen.add(obs["sha256"])
                shapes.add(next(iter(val)) if isinstance(val,dict) and len(val)==1 else
                           "combinational_ids" if isinstance(val,dict) and "combinational_ids" in val else
                           "buffer_list" if isinstance(val,list) else "other")
    shape=next(iter(shapes)) if len(shapes)==1 else "mixed"
    form=({"params":("constant_grid_wrapper","adaptive_grid_wrapper"),
           "weights":("constant_weights","adaptive_weights"),
           "loop_ids":("constant_loop_ids","graph_selected_loops"),
           "buffer_list":("constant_buffer_list","varying_buffer_list"),
           "combinational_ids":("constant_node_ids","varying_node_ids")}.get(shape,("mixed_or_unobserved","mixed_or_unobserved"))
           [int(len(seen)>1)])
    return dict(form=form,ast_form=ast_form,distinct_decisions=len(seen),by_program=records)


def frozen_dev(run):
    from measurements import normalize
    model,track,mode,seed,budget=run["cell"]
    digest=run["dev_trajectory"][-1]["prefix_winner"]
    winner=next((t for t in run["dev_trajectory"] if t["accepted"] and t["policy_sha256"]==digest),None)
    rows=winner["report"]["rows"] if winner else [normalize(track,i,{"status":"policy_rejected"}) for i in cases(track,"dev")]
    cost={k:sum(t["report"]["cost"][k] for t in run["dev_trajectory"]) for k in ("compile_calls","sim_calls","vivado_calls")}
    cost.update({k:run["search_tokens"][k] for k in ("input_tokens","output_tokens","reasoning_tokens")},wall_seconds=run["search_seconds"])
    base=baselines(track,"dev")
    r=report(track,"dev","frozen_dev",rows,dict(manual_heuristic=base["manual"],
             classical_search_mean=base["classical_search_B4"]),cost)
    return dict(r,model=model,track=track,feedback=mode,seed=seed,budget=budget,selected_policy_sha256=digest)


def proposal_outcome(t):
    if t["usage"]["status"]!="ok":
        return t["usage"]["status"]
    if not t["prompt_clean"]:
        return "anonymization_rejected"
    if not any(row["gates"][0] for row in t["report"]["rows"]):
        return "policy_rejected"
    if not t["report"]["valid_count"]:
        return "no_legal_dev_program"
    return "incumbent_updated" if t["accepted"] else "feasible_without_update"


def aggregate(group):
    runs=[x[0] for x in group]
    reports=[x[1] for x in group]
    first=reports[0]
    track,split=first["track"],first["split"]
    base=baselines(track,split)
    out=dict(model=first["model"],track=track,split=split,feedback=first["feedback"],seeds=[r["seed"] for r in reports])
    out["seed_metrics"]={str(r["seed"]):{k:r[k] for k in QUALITY} for r in reports}
    for k in QUALITY:
        out[k]=stats([r[k] for r in reports])
    observations=[dict(row,id=f's{r["seed"]}_{row["id"]}') for r in reports for row in r["rows"]]
    # Each row is a single program measured under one frozen seed winner.
    combined=report(track,split,"pooled",observations)
    out["pooled"]={k:combined[k] for k in (*QUALITY,"programs","raw_coverage","legality_funnel","applicable_counts")}
    out["counterfactual_net_gain"]={}
    for k in ("native","manual","classical_search_B4","classical_search_max"):
        gains=[]
        for r in reports:
            reference=(base["classical_by_seed"][k].get(str(r["seed"]))
                       if k in base["classical_by_seed"] else base[k])
            gains.append(1-r["deployed_geomean_ratio"]/reference if reference else None)
        out["counterfactual_net_gain"][k]=stats(gains)
    out["funnel"]={k:stats([r["legality_funnel"][k]/r["applicable_counts"][k] if r["applicable_counts"][k] else None
                             for r in reports]) for k in FUNNEL[:5]}
    out["funnel_counts"]={k:[sum((r["legality_funnel"][k] or 0) for r in reports),sum(r["applicable_counts"][k] for r in reports)] for k in FUNNEL[:5]}
    out["row_status"]=dict(Counter(row["status"] for r in reports for row in r["rows"]))
    out["wall_seconds"]=stats([r["cost"]["wall_seconds"] for r in reports])
    attempts=[a for run in runs for t in run["dev_trajectory"] for a in t["usage"]["attempts"]]
    out["tokens"]={}
    for k in TOKEN_KEYS:
        measured=[a[k] for a in attempts if a.get(k) is not None]
        out["tokens"][k]=dict(known_sum=sum(measured),missing_attempts=len(attempts)-len(measured),
                              total=sum(measured) if len(measured)==len(attempts) else None,
                              mean_per_measured_attempt=statistics.mean(measured) if measured else None,
                              per_seed=stats([r["search_tokens"][k] for r in runs]))
    out["query_use"]=dict(Counter(t["query"] for run in runs for t in run["dev_trajectory"] if t["query"] in QUERIES))
    out["proposal_outcomes"]=dict(Counter(proposal_outcome(t) for run in runs for t in run["dev_trajectory"]))
    out["no_winner_seeds"]=sum(r["selected_policy_sha256"] is None for r in reports)
    out["attempt_status"]=dict(Counter(a["status"] for a in attempts))
    out["tool_turns"]=sum(a.get("tool_turn_detected",False) for a in attempts)
    out["retries"]=sum(t["usage"]["retries"] for run in runs for t in run["dev_trajectory"])
    out["convergence"]=[dict(budget=i+1,valid_count=stats([r["dev_trajectory"][i]["prefix_score"]["valid_count"] for r in runs]),
                             ratio=stats([r["dev_trajectory"][i]["prefix_score"]["score"] for r in runs])) for i in range(first["budget"])]
    ledger={k:0 for k in ("logical_compile_calls","logical_sim_calls","new_compile_calls","new_sim_calls")}
    for run,deployment_report in group:
        deployment_rows=deployment_report["rows"] if split!="dev" else []
        for row in [*deployment_rows,*(row for t in run["dev_trajectory"] for row in t["report"]["rows"])]:
            for k in ledger:
                ledger[k]+=row.get(k) or 0
    out["hardware_cost"]=ledger
    out["winner_forms"]=dict(Counter(run["winner_behavior"]["form"] for run in runs))
    out["winner_ast_forms"]=dict(Counter(run["winner_behavior"]["ast_form"] for run in runs))
    if track=="L4-static":
        pairs={(row["id"],row["rtl_sha256"]) for r in reports for row in r["rows"] if row["status"]=="valid"}
        out["outside_grid_legal_pairs"]=sum(h not in {p.get("rtl_sha256") for p in load("l4")["cases"][identifiers()[i]]["points"]}
                                             for i,h in pairs)
        out["legal_pairs"]=len(pairs)
    if track=="L2":
        out["l2_schedule_behavior"]=l2_behavior(group)
    out["collapse"]=deployment_patterns(group)
    return out


def deployment_patterns(group):
    decisions=defaultdict(set)
    rtls=defaultdict(set)
    by_rtl=defaultdict(set)
    outside={}
    status=Counter()
    dev_status=Counter()
    missing=0
    for run,r in group:
        for proposal in run["dev_trajectory"]:
            dev_status.update(row["status"] for row in proposal["report"]["rows"])
        for row in r["rows"]:
            status[row["status"]]+=1
            if row["status"] not in ("valid","passed") or not row.get("rtl_sha256"):
                continue
            i,h=row["id"],row["rtl_sha256"]
            rtls[i].add(h)
            by_rtl[i,h].add(r["selected_policy_sha256"])
            if row.get("decision_sha256"):
                decisions[i].add(row["decision_sha256"])
            else:
                missing+=1
            if r["track"]=="L4-static" and h not in {p.get("rtl_sha256") for p in load("l4")["cases"][identifiers()[i]]["points"]}:
                outside[i,h]=dict(id=i,rtl_sha256=h,policy_sha256=r["selected_policy_sha256"],
                                  cycles=row["deploy"],grid_oracle=row["oracle"],beat_grid=row["deploy"]<row["oracle"])
    return dict(dev_status=dict(dev_status),deployment_status=dict(status),
                distinct_measured_decisions=sum(map(len,decisions.values())),decision_digest_missing=missing,
                unique_legal_program_rtl_pairs=sum(map(len,rtls.values())),
                multiple_policy_hashes_same_rtl=sum(len(v)>1 for v in by_rtl.values()),
                outside_static_grid=[outside[k] for k in sorted(outside)])


def signed_reports(runs,physical):
    from phase3_physical import archived_pairs
    if not runs or not physical["pairs"]:
        return []
    evidence=archived_pairs()
    evidence.update({(p["id"],p["rtl_sha256"]):p for p in [*physical.get("first_round_receipts",[]),*physical["new_receipts"]] if p["status"]=="routed"})
    signed=defaultdict(list)
    for (ident,_),p in evidence.items():
        if p["closed_100mhz"] and p.get("cycles") is not None:
            signed[ident].append(max(1,p["cycles"]))
    result=[]
    for run in runs:
        for nominal in run["reports"]:
            if nominal["track"] not in ("L4-static","L4-dynamic"):
                continue
            rows=[]
            reasons=Counter()
            for orig in nominal["rows"]:
                ident=orig["id"]
                base=evidence.get((ident,orig["ref_rtl"]))
                cand=evidence.get((ident,orig["rtl_sha256"]))
                legal=orig["status"] in ("valid","passed")
                if not base or not base["closed_100mhz"] or (legal and not cand):
                    reasons["missing_reference" if not base else "reference_unclosed" if not base["closed_100mhz"] else "missing_candidate"]+=1
                    continue
                ok=bool(legal and cand and cand["closed_100mhz"])
                row=dict(orig,physical=cand if legal else None,ref_physical=base,deploy=orig["deploy"] if ok else orig["base"],
                         gates=[*orig["gates"][:5],ok],oracle=min([orig["base"],*signed[ident]]))
                rows.append(row)
            tag={k:nominal[k] for k in ("model","feedback","seed","split","track","selected_policy_sha256")}
            measured=report(nominal["track"]+"-100MHz",nominal["split"],"frozen_signed",rows) if rows else None
            if measured:
                measured["proxy_deployed_geomean_ratio"]=gm(orig["deploy"]/orig["base"] for orig in nominal["rows"]
                                  if any(orig["id"]==row["id"] for row in rows))
            result.append(dict(**tag,unscored=dict(reasons),attribution=measured))
    return result


def compare(groups):
    matches=[]
    models=list(MODELS)
    for i,j in ((0,3),(1,4),(2,5),(0,1),(3,4),(4,5),(1,2)):
        a,b=models[i],models[j]
        for g in groups:
            if g["model"]!=a:
                continue
            other=next((h for h in groups if h["model"]==b and all(g[k]==h[k] for k in ("track","split","feedback"))),None)
            if other:
                matches.append(dict(models=[a,b],track=g["track"],split=g["split"],feedback=g["feedback"],
                    delta_ratio=g["deployed_geomean_ratio"]["mean"]-other["deployed_geomean_ratio"]["mean"],
                    delta_valid=g["valid_count"]["mean"]-other["valid_count"]["mean"],
                    paired_seed_deltas={k:stats([v[k]-other["seed_metrics"][seed][k] for seed,v in g["seed_metrics"].items()
                        if seed in other["seed_metrics"] and v[k] is not None and other["seed_metrics"][seed][k] is not None])
                        for k in ("deployed_geomean_ratio","feasibility_gated_hcr","valid_count")}))
    return matches


def hardware_ledger(runs=()):
    ledger={}
    for track in ("L2","L4-static","L4-dynamic"):
        rows=[read(f)["receipt"] for f in (PHASE3/"eval_cache"/track).glob("*/*.json")]
        fresh=[r for r in rows if r.get("compile_calls",0)>0]
        ledger[track]=dict(decisions=len(rows),fresh_compile_calls=sum(r.get("compile_calls",0) for r in rows),
                           fresh_sim_calls=sum(r.get("sim_calls",0) for r in rows),
                           statuses=dict(Counter(r.get("status","valid") for r in rows)),
                           repeated_compile_attempts=sum(r["compile_calls"]-1 for r in fresh),
                           recorded_ir_misses=sum(len(r.get("rejected_ir",[])) for r in fresh),
                           recorded_graph_misses=sum(len(r.get("rejected_graphs",[])) for r in fresh),
                           compiler_signal_retries=sum(len(r.get("pregraph_crashes",[]))+int(bool(r.get("compiler_crash")))
                                                       for r in fresh))
    paths=list((PHASE3/"dynamic").glob("*/*/comparison.json"))
    simulations=[read(p) for p in paths]
    ledger["xsim"]=dict(fresh_netlists=len(simulations),statuses=dict(Counter(r["status"] for r in simulations)),
                        clean_signal_retries=sum(bool(r.get("elaboration_retry")) for r in simulations),
                        unoptimized_retries=sum(bool(r.get("unoptimized_retry")) for r in simulations))
    observations=defaultdict(set)
    for run in runs:
        if run["cell"][1]=="L4-dynamic":
            for rep in [*run["reports"],*(t["report"] for t in run["dev_trajectory"])]:
                for row in rep["rows"]:
                    if row.get("rtl_sha256"):
                        observations[row["id"],row["rtl_sha256"]].add((run["cell"][0],rep["split"]))
    aliases={name:i for i,name in identifiers().items() if i.startswith("dyn_")}
    failures=[]
    for path,row in zip(paths,simulations):
        if row["status"] in ("passed","simulation_cycle_limit"):
            continue
        ident=aliases[path.parent.parent.name]
        log=path.parent/f'stage-{len(row.get("logs",()))-1}.log'
        diagnostic=log.read_text(errors="replace").lower() if log.exists() else ""
        if "at most one group allocation request at all times" in diagnostic:
            cause="simultaneous_group_allocation_assertion"
        elif "possible zero delay oscillation" in diagnostic:
            cause="delta_iteration_limit"
        else:
            cause=row["status"]
        failures.append(dict(id=ident,rtl_sha256=path.parent.name,diagnostic=cause,status=row["status"],
                             last_log_sha256=sha(log) if log.exists() else None,
                             model_splits=sorted(observations[ident,path.parent.name])))
    ledger["xsim"]["failed_receipts"]=sorted(failures,key=lambda v:(v["id"],v["rtl_sha256"]))
    classic=PHASE3/"classical_scheduling"
    supplemental=Counter()
    for path in classic.glob("L2-*-dev.json"):
        for step in read(path)["proposals"]:
            for row in step["rows"]:
                supplemental.update({k:row.get(k,0) for k in ("new_compile_calls","new_sim_calls")})
    evaluation=classic/"L2-reports.json"
    if evaluation.exists():
        for r in read(evaluation):
            if r["split"]=="eval":
                for row in r["rows"]:
                    supplemental.update({k:row.get(k,0) for k in ("new_compile_calls","new_sim_calls")})
    ledger["classical_L2_subset"]=dict(supplemental)
    return ledger


def provider_diagnostics():
    """Count observed CLI diagnostics separately from adapter backoff attempts."""
    ledgers={}
    for path in (PHASE3/"provider_attempts").glob("*.json"):
        event=read(path)
        flags=event["flags"]
        model=flags[flags.index("--model")+1] if "--model" in flags else "unspecified"
        row=ledgers.setdefault(model,Counter())
        receipt=event["receipt"]
        row["attempts"]+=1
        if receipt["status"]=="provider_error" and "invalid model selection" in event["stderr"].lower():
            row["model_selection_errors"]+=1
        row["multiple_turns"]+=int((receipt.get("num_turns") or 0)>1)
        row["tool_turn_flags"]+=int(receipt.get("tool_turn_detected",False))
        if flags[0]=="exec" and receipt.get("tool_turn_detected") and receipt.get("num_turns")==1:
            frames=[safe_event(line) for line in event["stdout"].splitlines()]
            kinds={f.get("item",{}).get("type") for f in frames if isinstance(f,dict)}
            if frames and all(isinstance(f,dict) for f in frames) and kinds<={None,"reasoning","agent_message","error"}:
                row["single_turn_diagnostic_flags"]+=1
        row["cli_error_events"]+=len(receipt.get("cli_events",[]))
        for event in receipt.get("cli_events",[]):
            message=str(event.get("item",{}).get("message",event.get("message",""))).lower()
            if "under-development features enabled" in message:
                row["experimental_feature_warnings"]+=1
            elif "code mode is unavailable" in message:
                row["code_mode_unavailable_warnings"]+=1
            else:
                row["other_cli_error_events"]+=1
        log=PHASE3/"provider_logs"/(receipt["attempt_id"]+".log")
        if log.exists():
            lines=log.read_text(errors="replace").lower().splitlines()
            row["cli_log_files"]+=1
            row["cli_retry_lines"]+=sum(bool(re.search(r"\bretry(?:ing)?\b",s)) for s in lines)
            row["config_service_fallback_lines"]+=sum("falling back to ccpa" in s for s in lines)
            row["profile_directory_fallback_lines"]+=sum("falling back to default" in s and "geminidir" in s for s in lines)
    # The same receipt can be reused across corrected trajectories and held-out splits.
    seen=set()
    sources=[*(PHASE3/"checkpoints").glob("*.steps/*-response.json"),
             *(PHASE3/"protocol_recovery"/"original").glob("*.steps/*-response.json"),
             *(PHASE3/"r1_quota_interruption").glob("*.steps/*-response.json")]
    receipts=(read(path)["receipt"] for path in sources)
    for receipt in receipts:
        for attempt in receipt.get("attempts",[]):
            ident=attempt.get("attempt_id")
            if ident and ident not in seen and attempt.get("backoff_seconds",0)>0:
                seen.add(ident)
                row=ledgers[receipt["requested_model"]]
                row["adapter_retries"]+=1
                row["adapter_backoff_seconds"]+=attempt["backoff_seconds"]
    return {model:dict(row) for model,row in sorted(ledgers.items())}


def archives(runs,smokes,physical,history,old_evidence,output):
    from jsonschema import Draft202012Validator
    schema=read(HERE/"attribution_schema_v1.json")
    Draft202012Validator.check_schema(schema)
    validator=Draft202012Validator(schema)
    n=0
    for run in [*runs,*smokes,*history["trajectories"],*history["smoke"]]:
        extra=[run["dev_frozen_report"]] if "dev_frozen_report" in run else []
        for r in [*run.get("reports",[]),*extra,*(t["report"] for t in run.get("dev_trajectory",[]))]:
            validator.validate(r)
            n+=1
    for entry in [*physical.get("by_seed",[]),*history["physical"]["by_seed"]]:
        if entry["attribution"]:
            validator.validate(entry["attribution"])
            n+=1
    for path in (PHASE3/"classical_scheduling").glob("*-reports.json"):
        for r in read(path):
            validator.validate(r)
            n+=1
    for path in [*(PHASE3/"protocol_recovery"/"original").glob("*.json"),*(PHASE3/"r1_quota_interruption").glob("*.json")]:
        old=read(path)
        for r in [*old.get("reports",[]),*(t["report"] for t in old.get("dev_trajectory",[]))]:
            validator.validate(r)
            n+=1
    evidence={}
    for folder,patterns in (("provider_attempts",("*.json",)),("provider_logs",("*.log",)),("native_diagnostics",("*.log",)),("backend_logs",("*.log",)),
                            ("dynamic",("comparison.json","*-initial.json","*.log")),
                            ("static/verified",("*.log","result.json")),("diagnostics",("*.log",)),
                            ("ooc",("*.log","*.jou","*.rpt","*.tsv","*.tcl","*.sha256","result.json","launched.json","rtl_inputs.json")),
                            ("ooc_sources",("*.rtl",)),
                            ("ooc_prepare",("*.json",)),("eval_cache",("*.json",)),("classical_scheduling",("*.json",)),
                            ("protocol_recovery",("*.json","*.log")),("r1_quota_interruption",("*.json",)),("runner_failures",("*.json",))):
        for pattern in patterns:
            for path in sorted((PHASE3/folder).rglob(pattern)):
                evidence[str(path.relative_to(PHASE3))]=exact_file(path)
    for file in ("provider_probe.json","agy_compatibility.json","initial-audit.log","matrix.log","smoke.log","minimal-and-matrix.log","matrix-after-audit.log","smoke_gate.json","ooc_plan.json","vivado-version.log","wp2b-regression.log","wp2b-regression-second.log","wp2b-regression-native.log","progress.tsv","space.tsv","ooc-space.tsv","final-audit.log","render-check.log"):
        if (PHASE3/file).is_file():
            evidence[file]=exact_file(PHASE3/file)
    for name in ("r1_smoke_gate.json","r1_ooc_plan.json","r1_baseline/reuse_sha256.json","r1_legacy_xsim.json","r1_agy_quota.json","r1-audit.log","r1-space.tsv"):
        if (PHASE3/name).is_file():
            evidence[name]=exact_file(PHASE3/name)
    history["first_round_evidence_sha256"]={name:item["sha256"] for name,item in old_evidence.items()}
    history["first_round_evidence_overrides"]={name:item for name,item in old_evidence.items()
                                              if evidence.get(name,{}).get("sha256")!=item["sha256"]}
    payload=portable(dict(trajectories=runs,smoke=smokes,physical=physical,
                          effort_mismatch_audit=history,evidence=evidence))
    raw=encode(payload)
    gz=gzip.compress(raw,compresslevel=6,mtime=0)
    assert gzip.decompress(gz)==raw
    output.write_bytes(gz)
    return dict(path=output.name,sha256=sha(output),report_count_validated=n,evidence_files=len(evidence))


def assemble(allow_partial=False):
    os.environ.setdefault("MPLCONFIGDIR",str(PHASE3/"plot-cache"))
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot
    raw=[read(checkpoint(c)) for c in cells() if checkpoint(c).exists()]
    complete=len(raw)==len(list(cells())) and all(r["status"]=="measured" for r in raw)
    if not complete and not allow_partial:
        raise SystemExit("正式矩阵未完成")
    reused=reuse_evidence()
    original,old_detail=first_release()
    old_runs={tuple(r["cell"]):r for r in old_detail["trajectories"]}
    historical_runs=[r for r in old_runs.values() if r["cell"][0] in HISTORICAL]
    historical_smoke=[r for r in old_detail["smoke"] if r["cell"][0] in HISTORICAL]
    history=dict(trajectories=historical_runs,smoke=historical_smoke,physical=old_detail["physical"],
                 first_round_manifest=original,first_round_cells=[r["cell"] for r in old_detail["trajectories"]],
                 first_round_smoke_order=[r["started"] for r in old_detail["smoke"]])
    with (BASELINE/original["detail_archive"]["path"]).open("rb") as source:
        history["first_round_gzip_os"]=source.read(10)[9]
    for tr in ("L1","L2"):
        if not (PHASE3/"classical_scheduling"/(tr+"-reports.json")).is_file():
            raise ValueError("缺少首轮经典对照归档")
    runs=[old_runs[tuple(r["cell"])] if MODELS[r["cell"][0]]=="codex" else r
          for r in raw if r["status"]=="measured"]
    smokes=[read(p) for p in sorted((PHASE3/"checkpoints").glob("*-1*.json")) if read(p)["cell"][4]==1 and read(p)["cell"][0] in MODELS]
    groups=defaultdict(list)
    for run in runs:
        for r in run["reports"]:
            if not r["selected_policy_sha256"]:
                r["frozen_fallback_causes"]=dict(Counter(proposal_outcome(t) for t in run["dev_trajectory"]))
        if MODELS[run["cell"][0]]=="agy":
            run["winner_behavior"]=observe_winner(run)
            run["dev_frozen_report"]=frozen_dev(run)
        for r in [*run["reports"],run["dev_frozen_report"]]:
            groups[(r["model"],r["track"],r["feedback"],r["split"])].append((run,r))
    physical=signoff(runs) if complete else dict(summary=dict(status="awaiting_matrix",route_attempts=0),pairs=[],new_receipts=[])
    physical["by_seed"]=signed_reports(runs,physical)
    from phase3_figures import document, figures, table_key
    compact=sorted((aggregate(g) for g in groups.values()),
                   key=lambda g:table_key([g[k] for k in ("track","split","model","feedback")]))
    attempts=[read(f)["receipt"] for f in sorted((PHASE3/"provider_attempts").glob("*.json"))]
    admitted_ids={a["attempt_id"] for r in runs for t in r["dev_trajectory"] for a in t["usage"]["attempts"]}
    quota_ids=[a["attempt_id"] for a in attempts if a["status"]=="rate_limited" and a["attempt_id"] not in admitted_ids]
    quota=dict(pre_admission_rejections=quota_ids,interrupted_checkpoints=len(list((PHASE3/"r1_quota_interruption").glob("*.json"))),
               declared_resume_utc=datetime.fromtimestamp(read(PHASE3/"r1_agy_quota.json")["resume_epoch"],
                   tz=timezone.utc).isoformat() if (PHASE3/"r1_agy_quota.json").exists() else None)
    waits=[]
    for run in runs:
        if MODELS[run["cell"][0]]!="agy":
            continue
        for step in run["dev_trajectory"]:
            u=step["usage"]
            residual=u["wall_seconds"]-sum(a["wall_seconds"]+a.get("backoff_seconds",0) for a in u["attempts"])
            if residual>60:
                waits.append(dict(cell=run["cell"],step=step["step"],admission_and_orchestration_seconds=residual))
    quota["long_waits"]=waits
    sessions=Counter(a["conversation_id"] for a in attempts if a.get("conversation_id"))
    totals={k:dict(known_sum=sum(a[k] for a in attempts if a.get(k) is not None),
                   missing_attempts=sum(a.get(k) is None for a in attempts)) for k in TOKEN_KEYS}
    audit=read(PHASE3/"audit.json")
    old_all={}
    for filename,item in old_detail["evidence"].items():
        if filename.startswith("provider_attempts/"):
            ev=json.loads(item["text"] if "text" in item else base64.b64decode(item["base64"]))
            old_all.setdefault(ev["flags"][-1],[]).append(ev["receipt"])
    frozen_attempts=read(PHASE3/"r1_baseline"/"reuse_sha256.json")
    calibration=[]
    for name in sorted(frozen_attempts):
        if name.startswith("provider_attempts/") and name not in old_detail["evidence"]:
            record=read(PHASE3/name)
            receipt=record["receipt"]
            calibration.append(dict(model=record["flags"][-1],**{k:receipt.get(k) for k in
                            ("attempt_id","status","reasoning_tokens","output_tokens","wall_seconds","num_turns")}))
    audit_summary=dict(pre_r1_calibration=calibration,models=list(HISTORICAL),measured_cells=len(historical_runs),
                       first_round_archive_sha256=original["detail_archive"]["sha256"],
                       first_round_all_attempts={m:effort_stats(rows) for m,rows in old_all.items()},
                       client_diagnostics={m:original["attempts"]["client_diagnostics"][m] for m in HISTORICAL},
                       formal=effort_by_model(historical_runs),by_track=truncation_by_track(historical_runs),
                       smoke_attempts=[r for r in original["smoke_attempts"] if r["model"] in HISTORICAL],
                       groups=[g for g in original["groups"] if g["model"] in HISTORICAL],
                       ablations=[g for g in original["feedback_ablation"] if g["model"] in HISTORICAL],
                       detail_field="effort_mismatch_audit")
    data=dict(protocol="Phase 3 R1",backend="Light-weight HLS Backend",complete=complete,
              reuse=reused,quota_interruption=quota,effort_alignment=effort_by_model(runs),truncation_by_track=truncation_by_track(runs),effort_mismatch_audit=audit_summary,
              models=MODELS,model_protocols={m:dict(provider=MODELS[m],reasoning_effort="low" if MODELS[m]=="agy" else "medium",
                  tier=tier) for m,tier in zip(MODELS,("flagship","balanced","previous_generation","flagship","fast_reasoning","nonthinking"))},
              provider_preflight=read(PHASE3/"provider_probe.json"),
              agy_compatibility=read(PHASE3/"agy_compatibility.json") if (PHASE3/"agy_compatibility.json").exists() else None,
              settings=dict(seeds=SEEDS,budget=4,reasoning_effort={"codex":"medium","agy":"low"},timeout_s=180,gemini_smoke_timeout_s=180,smoke_recovery_timeout_s=360,minimal_gate_timeout_s=360,
                            split_sizes={tr:{s:len(cases(tr,s)) for s in (("dev","eval","holdout") if tr in ("L3","L4-static") else ("dev","eval"))} for tr in TRACKS},
                            selection="maximum dev valid count, then minimum deployed cycle ratio, earliest tie",
                            timestamps=dict(first=min((r["started"] for r in raw+smokes),default=None),release=utc())),
              toolchain=dict(static_compiler_sha256=load("l4")["compiler_sha256"],l2_compiler_sha256=load("l2")["compiler_sha256"],
                  dynamic=load("dynamic")["toolchain"],board="xc7z020clg484-1",period_ns=10,
                  ooc_directive="Explore",xsim_stage_timeout_seconds=240,icarus_static_stage_timeout_seconds=1200),
              native_fixture=read(PHASE3/"protocol_recovery"/"public_fixture"/"identity.json") if
                    (PHASE3/"protocol_recovery"/"public_fixture"/"identity.json").exists() else None,
              input_sha256=provenance(),code_sha256={p.name:sha(p) for p in HERE.glob("*.py")},
              smoke=smoke_gate(),smoke_attempts=[dict(model=r["cell"][0],started=r["started"],usage=r["dev_trajectory"][0]["usage"]["status"],
                         reasoning_tokens=r["dev_trajectory"][0]["usage"]["reasoning_tokens"],wall_seconds=r["dev_trajectory"][0]["usage"]["wall_seconds"],
                         dev_valid=r["dev_trajectory"][0]["report"]["valid_count"],eval_valid=r["reports"][0]["valid_count"])
                         for r in smokes if r["status"]=="measured"],
              audit={**{k:v for k,v in audit.items() if k!="null"}, "session_ids":dict(
                     distinct_known=len(sessions),repeated_ids=sum(v>1 for v in sessions.values()),
                     unknown_attempts=len(attempts)-sum(sessions.values()))},
              planned_cells=len(list(cells())),measured_cells=len(runs),
              missing_cells=[c for c in cells() if not any(list(c)==r["cell"] for r in runs)],
              attempts=dict(total=len(attempts),statuses=dict(Counter(a["status"] for a in attempts)),tokens=totals,
                            client_diagnostics=provider_diagnostics(),
                            num_turns_gt_one=sum((a.get("num_turns") or 0)>1 for a in attempts),
                            wall_seconds=sum(a["wall_seconds"] for a in attempts)),
              protocol_recovery=[read(f) for f in sorted((PHASE3/"protocol_recovery"/"original").glob("*-cause.json"))],
              hardware=hardware_ledger(runs),groups=compact,feedback_ablation=[{k:g[k] for k in ("model","track","split","feedback","deployed_geomean_ratio",
                        "feasibility_gated_hcr","valid_count","query_use")} for g in compact if g["track"] in ("L2","L4-dynamic") and g["split"]=="eval"],
              baselines={tr:{s:baselines(tr,s) for s in (("eval","holdout") if tr in ("L3","L4-static") else ("eval",))} for tr in TRACKS},
              comparisons=compare(compact),physical=dict(summary=physical["summary"],pairs=physical["pairs"],
                  reversal_details=[p for p in physical["pairs"] if p.get("free_fmax_reversal") or p.get("closed_to_unclosed")],
                  by_seed=[{**{k:v for k,v in e.items() if k!="attribution"},
                            "metrics":{k:e["attribution"][k] for k in ("programs","valid_count","proxy_deployed_geomean_ratio","deployed_geomean_ratio")}
                            if e["attribution"] else None} for e in physical["by_seed"]]),
              )
    from PIL import Image
    destination=HERE if complete else PHASE3/"r1_preview"
    destination.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=PHASE3) as staging:
        staging=Path(staging)
        data["detail_archive"]=archives(runs,smokes,physical,history,old_detail["evidence"],staging/DETAIL.name)
        figures(data,staging)
        (staging/REPORT.name).write_text(document(data))
        data["report_sha256"]=sha(staging/REPORT.name)
        data["figures"]={}
        pictures=("phase3_cross_layer.png","phase3_feedback_and_pareto.png")
        for name in pictures:
            with Image.open(staging/name) as im:
                if any(abs(v-300)>.02 for v in im.info["dpi"]):
                    raise ValueError("unexpected figure resolution")
                data["figures"][name]=dict(sha256=sha(staging/name),pixels=list(im.size),dpi=300)
        packed=encode(portable(data))+b"\n"
        if len(packed)>3*2**20:
            raise ValueError("release exceeds 3 MiB")
        (staging/MAIN.name).write_bytes(packed)
        if complete:
            verify_release(staging)
        for name in (DETAIL.name,*pictures,REPORT.name,MAIN.name):
            os.replace(staging/name,destination/name)
    return data


def verify_release(directory=HERE):
    from jsonschema import Draft202012Validator
    from registry import assert_clean
    from policies import decision_digest
    manifest_path=directory/MAIN.name
    archive=directory/DETAIL.name
    d=read(manifest_path)
    link=d["detail_archive"]
    if not d["complete"] or manifest_path.stat().st_size>3*2**20 or link["path"]!=DETAIL.name or sha(archive)!=link["sha256"]:
        raise ValueError("release manifest check failed")
    with gzip.open(archive,"rt") as f:
        detail=json.load(f)
    validator=Draft202012Validator(read(HERE/"attribution_schema_v1.json"))
    def verify_reports(obj):
        if isinstance(obj,list):
            return sum(verify_reports(v) for v in obj)
        if isinstance(obj,dict):
            if obj.get("schema_version")=="v1" and "rows" in obj and "policy" in obj:
                validator.validate(obj)
                rows=obj["rows"]
                valid=sum(row["status"] in ("valid","passed") and row["raw"] is not None and not row.get("timed_out")
                          and (not obj["track"].endswith("-100MHz") or row["gates"][-1] is True) for row in rows)
                if (len(rows)!=obj["programs"] or valid!=obj["valid_count"] or
                    not math.isclose(gm(row["deploy"]/row["base"] for row in rows),obj["deployed_geomean_ratio"],rel_tol=1e-12)):
                    raise ValueError("inconsistent program accounting")
                return 1
            return sum(verify_reports(v) for v in obj.values())
        return 0
    historical=detail["effort_mismatch_audit"]
    n=sum(verify_reports(section[k]) for section in (detail,historical) for k in ("trajectories","smoke","physical"))
    first_evidence={}
    for name,digest in historical["first_round_evidence_sha256"].items():
        item=historical["first_round_evidence_overrides"].get(name,detail["evidence"].get(name))
        raw=item["text"].encode() if "text" in item else base64.b64decode(item["base64"],validate=True)
        if hashlib.sha256(raw).hexdigest()!=digest:
            raise ValueError("首轮证据内容不一致")
        first_evidence[name]=item
    traces={tuple(r["cell"]):r for r in [*detail["trajectories"],*historical["trajectories"]]}
    smoke_rows={r["started"]:r for r in [*detail["smoke"],*historical["smoke"]]}
    reconstructed=dict(trajectories=[traces[tuple(c)] for c in historical["first_round_cells"]],
                       smoke=[smoke_rows[t] for t in historical["first_round_smoke_order"]],physical=historical["physical"],evidence=first_evidence)
    # CPython 3.10 and 3.11 emit different gzip OS bytes for mtime=0.
    recovered_gzip=bytearray(gzip.compress(encode(reconstructed),compresslevel=6,mtime=0))
    recovered_gzip[9]=historical["first_round_gzip_os"]
    first_sha=hashlib.sha256(recovered_gzip).hexdigest()
    if first_sha!=d["effort_mismatch_audit"]["first_round_archive_sha256"]:
        raise ValueError("无法逐字节重组首轮明细归档")
    prompts=0
    attempts={}
    for filename,item in detail["evidence"].items():
        raw=item["text"].encode() if "text" in item else base64.b64decode(item["base64"],validate=True)
        if hashlib.sha256(raw).hexdigest()!=item["sha256"]:
            raise ValueError("evidence checksum mismatch")
        if filename.startswith("provider_attempts/"):
            event=json.loads(raw)
            assert_clean(event["prompt"])
            prompts+=1
            info=event["receipt"]
            key=info["attempt_id"]
            if key in attempts or hashlib.sha256(json.dumps(event["prompt"],ensure_ascii=False).encode()).hexdigest()!=info["prompt_sha256"]:
                raise ValueError("request digest mismatch")
            attempts[key]=event
        elif filename.startswith("eval_cache/") and filename.endswith(".json"):
            cached=json.loads(raw)
            if cached["decision_sha256"]!=decision_digest(cached["decision"]):
                raise ValueError("decision digest mismatch")
        elif (((filename.startswith("protocol_recovery/original/") or filename.startswith("r1_quota_interruption/") and filename.count("/")==1) and filename.endswith(".json")) or
              (filename.startswith("classical_scheduling/") and filename.endswith("-reports.json"))):
            n+=verify_reports(json.loads(raw))
    if n!=link["report_count_validated"]:
        raise ValueError(f"report count mismatch {n} vs {link['report_count_validated']}")
    sessions=Counter(v["receipt"]["conversation_id"] for v in attempts.values() if v["receipt"].get("conversation_id"))
    identity=dict(distinct_known=len(sessions),repeated_ids=sum(n>1 for n in sessions.values()),
                  unknown_attempts=len(attempts)-sum(sessions.values()))
    if identity!=d["audit"]["session_ids"] or identity["repeated_ids"]:
        raise ValueError("CLI session identity audit failed")
    matrix=detail["trajectories"]
    if len(matrix)!=162 or {tuple(run["cell"]) for run in matrix}!=set(cells()):
        raise ValueError("matrix coverage mismatch")
    if (not d["smoke"]["passed"] or list(d["models"])!=list(MODELS) or d["reuse"]["new_gpt_calls"] or
        d["reuse"]["gpt_formal_checkpoints"]!=81 or not d["audit"]["passed"] or d["audit"]["leaks"]):
        raise ValueError("R1 复用基准、门禁或匿名审计不一致")
    formal_attempt_ids=set()
    positions=0
    historical_cells={(m,*c[1:]) for m in HISTORICAL for c in cells() if c[0]==next(iter(MODELS))}
    if len(historical["trajectories"])!=54 or {tuple(r["cell"]) for r in historical["trajectories"]}!=historical_cells:
        raise ValueError("首轮 medium 明细不完整")
    for run in [*matrix,*historical["trajectories"]]:
        model,track,mode,seed,budget=run["cell"]
        expected={"eval","holdout"} if track in ("L3","L4-static") else {"eval"}
        history=run["dev_trajectory"]
        if [t["step"] for t in history]!=list(range(1,budget+1)) or {a["split"] for a in run["reports"]}!=expected:
            raise ValueError("trajectory length or split mismatch")
        for t in history:
            positions+=int(model in MODELS)
            source=t["policy"]
            # A blocked output can contain a private identifier. Its original bytes
            # are retained in the raw CLI evidence and never enter subsequent requests.
            if t["prompt_clean"] and (hashlib.sha256(source.encode()).hexdigest() if source else None)!=t["policy_sha256"]:
                raise ValueError("policy digest mismatch")
            expected_effort="low" if model.endswith("-low") else "medium"
            if t["usage"]["reasoning_effort"]!=expected_effort:
                raise ValueError("模型推理档与正式协议不一致")
            for a in t["usage"]["attempts"]:
                if a["timeout_seconds"]!=180:
                    raise ValueError("正式提案时限不一致")
                key=a["attempt_id"]
                if key not in attempts or key in formal_attempt_ids:
                    raise ValueError("attempt missing or billed twice")
                formal_attempt_ids.add(key)
                event=attempts[key]
                if any(a.get(k)!=v for k,v in event["receipt"].items()):
                    raise ValueError("轨迹用量与原始 CLI 回执不一致")
                if (event["flags"][-1]!=model or (a.get("num_turns") or 0)>1 and not a["tool_turn_detected"]):
                    raise ValueError("model identity or turn accounting mismatch")
                prompt=event["prompt"]
                if len(prompt["dev_history"])!=t["step"]-1:
                    raise ValueError("dev history length mismatch")
                for old,view in zip(history,prompt["dev_history"]):
                    if view!={k:old[k] for k in ("step","policy_sha256","accepted","dev")}:
                        raise ValueError("model-visible history mismatch")
                if (mode=="active_query")!=("query_options" in prompt):
                    raise ValueError("feedback mode mismatch")
        for r in run["reports"]:
            if r["selected_policy_sha256"]!=history[-1]["prefix_winner"] or set(cases(track,r["split"]))!={v["id"] for v in r["rows"]}:
                raise ValueError("frozen deployment identity mismatch")
    rejected_ids={i for i,event in attempts.items() if i not in formal_attempt_ids and
                  event["receipt"]["status"]=="rate_limited" and event["flags"][-1] in MODELS}
    if set(d["quota_interruption"]["pre_admission_rejections"])!=rejected_ids:
        raise ValueError("生成前的配额拒绝与全量 CLI 账本不匹配")
    if (d["effort_alignment"]!=effort_by_model(matrix) or
        d["effort_mismatch_audit"]["formal"]!=effort_by_model(historical["trajectories"]) or d["reuse"]!=reuse_evidence()):
        raise ValueError("推理预算或复用审计重算失败")
    if d["attempts"]["total"]!=len(attempts):
        raise ValueError("主矩阵或总尝试分母有误")
    expected_groups={(m,t,mode,split) for m,t,mode,_,_ in cells() for split in
                     (("dev","eval","holdout") if t in ("L3","L4-static") else ("dev","eval"))}
    if len(d["groups"])!=len(expected_groups) or {(g["model"],g["track"],g["feedback"],g["split"]) for g in d["groups"]}!=expected_groups:
        raise ValueError("主矩阵分组不完整")
    for path in {*HERE.rglob("*"),*directory.glob("*")}:
        if path.is_file() and "__pycache__" not in path.parts:
            payload=gzip.decompress(path.read_bytes()) if path.suffix==".gz" else path.read_bytes()
            if BRAND.search(payload.decode("utf-8",errors="ignore")):
                raise ValueError("backend naming check failed in "+path.name)
    from phase3_figures import ordered_tables
    from PIL import Image
    if sha(directory/REPORT.name)!=d["report_sha256"]:
        raise ValueError("报告摘要不匹配")
    if set(d["figures"])!={"phase3_cross_layer.png","phase3_feedback_and_pareto.png"}:
        raise ValueError("插图清单不完整")
    for name,info in d["figures"].items():
        with Image.open(directory/name) as im:
            if (im.format!="PNG" or sha(directory/name)!=info["sha256"] or list(im.size)!=info["pixels"] or
                any(abs(v-300)>.02 for v in im.info["dpi"])):
                raise ValueError("插图摘要或分辨率不匹配")
    report_text=(directory/REPORT.name).read_text()
    if ordered_tables(report_text.splitlines())!=report_text.splitlines():
        raise ValueError("Markdown 表格排序不一致")
    temp=[p for p in (PHASE3/"ooc").rglob("*") if p.suffix in (".dcp",".sim")]
    prior={tuple(k) for k in json.loads(detail["evidence"]["ooc_plan.json"]["text"])["selected"]}
    routed={tuple(k) for k in json.loads(detail["evidence"]["r1_ooc_plan.json"]["text"])["selected"]}
    measured_keys={(p["id"],p["rtl_sha256"]):p for p in detail["physical"]["pairs"]}
    if (len(prior)!=30 or len(routed)>20 or prior&routed or any(
            not any(m in MODELS and MODELS[m]=="agy" for m in measured_keys[k]["models"]) for k in routed)):
        raise ValueError("物理签核复用或 R1 预算不一致")
    if temp or {(p.parent.parent.name,p.parent.name) for p in (PHASE3/"ooc").rglob("launched.json")}!=prior|routed:
        raise ValueError("OOC cleanup or budget check failed")
    evidence_checks=0
    for r in [*detail["physical"]["new_receipts"],*detail["physical"]["first_round_receipts"]]:
        if "files_sha256" not in r:
            continue
        folder=PHASE3/"ooc"/r["id"]/r["rtl_sha256"]
        prefix=str(folder.relative_to(PHASE3))+"/"
        for f in ("console.log","ooc.tcl","rtl.sha256","rtl_inputs.json","timing.tsv","post_route_status.rpt","post_route_util.rpt"):
            if f in r["files_sha256"]:
                if (detail["evidence"][prefix+f]["sha256"]!=r["files_sha256"][f] or
                    (folder/f).exists() and sha(folder/f)!=r["files_sha256"][f]):
                    raise ValueError("physical evidence hash mismatch")
                evidence_checks+=1
        def artifact(name):
            blob=detail["evidence"][prefix+name]
            return blob["text"] if "text" in blob else base64.b64decode(blob["base64"]).decode()
        inputs=json.loads(artifact("rtl_inputs.json"))
        files=inputs["files"]
        for name,h in files.items():
            if name!=Path(name).name or detail["evidence"]["ooc_sources/"+h+".rtl"]["sha256"]!=h:
                raise ValueError("OOC source blob mismatch")
        manifest="".join(f"{h}  {name}\n" for name,h in sorted(files.items()))
        digest=hashlib.sha256(manifest.encode()).hexdigest() if inputs["input_is_directory"] else next(iter(files.values()))
        if manifest!=artifact("rtl.sha256") or digest!=r["rtl_sha256"]:
            raise ValueError("OOC reconstructed source digest mismatch")
    result=dict(schema_reports=n,prompts_audited=prompts,logical_proposals=positions,formal_attempts=sum(attempts[i]["flags"][-1] in MODELS for i in formal_attempt_ids),
                historical_cells=len(historical["trajectories"]),
                matrix_cells=len(matrix),public_name_leaks=0,main_bytes=manifest_path.stat().st_size,
                archive_sha256=link["sha256"],reconstructed_first_round_sha256=first_sha,physical_evidence_checks=evidence_checks,
                remaining_bytes=shutil.disk_usage(PHASE3).free,
                git_status=subprocess.check_output(["git","status","--short","-uall"],cwd=HERE.parents[1],text=True).splitlines())
    free=[]
    for name in ("progress.tsv","space.tsv","ooc-space.tsv","r1-space.tsv"):
        if name in detail["evidence"]:
            lines=detail["evidence"][name]["text"].splitlines()
            free.extend(int(line.split("\t")[1]) for line in lines if line.strip() and not line.startswith("utc\t"))
    if free:
        result.update(free_samples=len(free),minimum_observed_free_bytes=min(free))
        if min(free)<15*2**30:
            raise ValueError("observed disk reserve violation")
    if result["remaining_bytes"]<15*2**30:
        raise ValueError("磁盘预留不足")
    save(PHASE3/"selfcheck.json",result)
    return result


if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--partial",action="store_true")
    parser.add_argument("--verify-only",action="store_true")
    args=parser.parse_args()
    if not args.verify_only:
        result=assemble(args.partial)
        print(result["measured_cells"],result["detail_archive"],result["physical"]["summary"])
    if not args.partial:
        print(json.dumps(verify_release(),ensure_ascii=False,indent=2))

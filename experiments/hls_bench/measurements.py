"""Normalize verified measurements without exposing private archive records."""
from functools import lru_cache
from registry import PHASE3, RUN, identifiers, load

PASS = {"valid","passed","cap_fallback"}


def effective_cycles(raw_edge_span):
    if raw_edge_span is None:
        return None
    if type(raw_edge_span) is not int or raw_edge_span < 0:
        raise ValueError("invalid transaction edge span")
    return max(1, raw_edge_span)


@lru_cache(None)
def physical_index():
    rows = list(load("physical")["rows"])
    for pair in load("physical")["fresh_bambu_comparisons"].values():
        rows.extend(v for v in pair.values() if isinstance(v,dict))
    for name in load("dynamic")["split"]["dev"]+load("dynamic")["split"]["holdout"]:
        rows.extend(load("dynamic")["kernels"][name]["physical"].values())
        rows.append(load("wp2a")["dynamic"][name].get("ooc",{}))
    return {r["rtl_sha256"]:{k:r[k] for k in ("closed_100mhz","estimated_free_fmax_time_ns")}
            for r in reversed(rows) if r.get("status")=="routed" and r.get("estimated_free_fmax_time_ns")
            and r.get("rtl_sha256") and r.get("directive","Explore")=="Explore"}


@lru_cache(None)
def reference(track, ident):
    name = identifiers()[ident]
    if track=="L1":
        r=load("l1")["graphs"][name]
        return r["critical_path"]["makespan"],r["expert_cycles"],None,None
    if track=="L2":
        r=load("l2")["cases"][ident]
        return r["native_rtl_cycles"],r["replay_exact_cycles"],r["native"]["rtl_sha256"],None
    if track=="L3":
        r=load("l3")["cases"][name]
        b=r["baselines"]["native"]
        return b["cycles"],r["exhaustive_loop_oracle_cycles"],b["rtl_sha256"],b["ir_sha256"]
    if track=="L4-static":
        r=load("l4")["cases"][name]
        return r["agent_joint_cycles"],min(p["deployed_cycles"] for p in r["points"]),r["frozen_rtl_sha256"],r["frozen_ir_sha256"]
    case=load("wp2a")["dynamic"][name]
    configs=load("dynamic")["kernels"][name]["configurations"]
    b=configs["on_merges_"+case["memory"]]
    arms=[*configs.values(),*(case["policies"][k] for k in ("A","B"))]
    return (effective_cycles(b["cycles"]), min(effective_cycles(r["cycles"]) for r in arms if r["status"]=="passed"),
            b["rtl_sha256"],case["reference_sha256"])


def normalize(track, ident, r):
    base,oracle,ref_rtl,ref_ir=reference(track,ident)
    status=r.get("status","valid")
    valid=status in PASS and not r.get("timed_out")
    raw=r.get("rtl_cycles",r.get("cycles",r.get("makespan")))
    rtl=r.get("rtl_sha256")
    physical=physical_index().get(rtl) if rtl else None
    schema=status!="policy_rejected"
    graph_ok=schema and status not in {"graph_rejected","mlir_rejected","compiler_rejected","compiler_crash","ir_mismatch"}
    replay=valid or status in {"rtl_mismatch","degenerate_output","output_mismatch"}
    if track.startswith("L4") and track.endswith("dynamic"):
        replay = valid or status in {"degenerate_output","output_mismatch"}
    if track=="L4-dynamic" and status not in PASS:
        graph_ok=bool(r.get("handshake_buffered_sha256")) if status!="policy_rejected" else False
    gates=[schema,graph_ok,replay if track in ("L2","L4-dynamic") else None,
           valid if track!="L1" else None, status=="valid" if track=="L4-static" else None,
           (valid and status!="cap_fallback" and physical["closed_100mhz"]) if physical else None]
    if valid and track in ("L3","L4-static"):
        name=identifiers()[ident]
        if name in load("arrays")["cases"]:
            arrays=load("arrays")["cases"][name]["agent"]["arrays"]
            nonzero=any(a["native_nonzero"]>0 for a in arrays.values())
            stress=load("stress").get(name.removeprefix("vericert24_"),{})
            matched_stress=(rtl==stress.get("rtl_sha256") and bool(stress.get("vectors")) and
                            all(v["native_nonzero"]>0 and v["mismatches"]==0 for v in stress["vectors"]))
            gates[3]=True if nonzero or matched_stress else None
        else:
            gates[3]=any(a["nonzero"] for a in load("holdout")["candidates"][name]["oracle"].values())
    row=dict(id=ident, status=status, base=base, oracle=oracle, raw=raw,
             deploy=raw if valid and status!="cap_fallback" and raw is not None else base,
             rtl_sha256=rtl, ref_rtl=ref_rtl, ir_sha256=r.get("ir_sha256"), ref_ir=ref_ir,
             proxy=r.get("graph_cycles"), gates=gates, physical=physical, ref_physical=physical_index().get(ref_rtl))
    if track=="L4-dynamic":
        cycles=effective_cycles(raw)
        if status=="passed" and cycles is None:
            raise ValueError("passed transaction has no edge span")
        row.update(raw_edge_span=raw, effective_cycles=cycles,
                   deploy=cycles if status=="passed" and valid else base)
        if r.get("handshake_buffered_sha256"):
            row["ir_sha256"]=r.get("handshake_transformed_sha256",ref_ir)
    if status=="xsim_wall_timeout":
        row["timeout_stage"]=r.get("timeout_stage","unknown")
    phase3_fields=("error","diagnostic","decision_sha256","cache_hit","new_compile_calls","new_sim_calls",
                   "logical_compile_calls","logical_sim_calls","outside_grid") if RUN==PHASE3 else ()
    for k in (*phase3_fields,"probe_count","compile_calls","sim_calls","wall_seconds","matched_words","checked_words","non_zero_output_words",
              "timed_out","candidate_sha256","handshake_buffered_sha256","tb_sha256","expected_sha256"):
        if k in r:
            row[k]=r[k]
    return row


def loops(ident, decision):
    r=load("l3")["cases"][identifiers()[ident]]
    probes=r["probes"]
    labels=sorted(probes,key=lambda l:probes[l]["features"]["offset"])
    if type(decision) is not dict:
        raise ValueError("invalid loop decision")
    if set(decision)=={"weights"}:
        w=decision["weights"]
        if not isinstance(w,(tuple,list)) or len(w)!=5 or any(type(x)!=int or abs(x)>64 for x in w):
            raise ValueError("invalid loop weights")
        labels=sorted(labels,key=lambda l:-sum(x*y for x,y in zip(w,probes[l]["features"]["features"])))[:3]
    elif set(decision)=={"loop_ids"}:
        ids=decision["loop_ids"]
        if type(ids)!=list or len(ids)>3 or any(type(i)!=int or not 0<=i<len(labels) for i in ids) or len(set(ids))!=len(ids):
            raise ValueError("invalid loop indices")
        labels=[labels[i] for i in ids]
    else:
        raise ValueError("unknown loop decision")
    # Select by predictor alone. No validated candidate cycles enter this decision.
    selected=[]
    for l in sorted(labels,key=lambda l:-probes[l]["gain_estimate"]):
        if probes[l]["gain_estimate"]>0 and not any(
            p in probes[l]["ancestors"] or l in probes[p]["ancestors"] for p in selected):
            selected.append(l)
    row=next((v for v in r["candidates"] if sorted(v["labels"])==sorted(selected)),None)
    if selected and row is None:
        raise RuntimeError("missing joint compilation certificate")
    return dict(row or r["baselines"]["native"], probe_count=len(labels))


def grid_point(ident,params):
    if type(params) not in (tuple,list) or len(params)!=3 or tuple(map(type,params))!=(int,bool,int):
        raise ValueError("invalid grid coordinates")
    matches=[p for p in load("l4")["cases"][identifiers()[ident]]["points"] if p["params"]==list(params)]
    if not matches:
        raise ValueError("outside the registered grid")
    return matches[0]

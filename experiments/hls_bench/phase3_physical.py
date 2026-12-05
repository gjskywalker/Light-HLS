"""按程序和 RTL 内容匹配物理回执，对冻结部署结果进行有界 OOC 验证。"""
import fcntl
import hashlib
import os
import shutil
import sys
import time
from datetime import datetime, timezone
import tempfile
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from attribution import gm
from registry import PHASE3, ROOT, disk, graph, identifiers, load, read, save


def sha(path):
    h=hashlib.sha256()
    with path.open("rb") as src:
        for chunk in iter(lambda:src.read(1024*1024),b""):
            h.update(chunk)
    return h.hexdigest()


def archived_pairs():
    refs={}
    stat=load("physical")
    dynamic_archive=load("dynamic")
    protocol=dynamic_archive["physical_protocol"]
    reference_flow=sha(ROOT/"experiments/operator_scheduling/paper_physical.tcl")
    if (stat["part"]!="xc7z020clg484-1" or stat["period_ns"]!=10 or
        protocol["part"]!=stat["part"] or protocol["target_clock_ns"]!=stat["period_ns"]):
        raise ValueError("historical OOC part or target period does not match")
    def add(ident,row,archive):
        if row.get("reference_tcl_sha256") and row["reference_tcl_sha256"]!=reference_flow:
            raise ValueError("historical OOC reference Tcl differs")
        if row.get("status")=="routed" and row.get("evidence") and not row.get("vivado"):
            folder=ROOT/row["evidence"]
            sig=folder/"rtl.sha256"
            if sig.exists() and sig.read_text().strip()==row.get("rtl_sha256"):
                measured=load_backend().metrics(folder,row["cycles"])
                if measured["closed_100mhz"]!=row["closed_100mhz"] or abs(
                        measured["estimated_free_fmax_time_ns"]-row["estimated_free_fmax_time_ns"])>0.002:
                    raise ValueError("archived timing disagrees with the matched report")
                row=dict(row,**measured)
        if (row.get("rtl_sha256") and row.get("status") in ("routed","identical_rtl") and
            row.get("vivado")=="2025.2" and row.get("part")=="xc7z020clg484-1" and
            row.get("directive","Explore")=="Explore" and row.get("routing_errors")==0):
            refs.setdefault((ident,row["rtl_sha256"]),dict(row,archive=archive))
    for ident,name in identifiers().items():
        if ident.startswith("static_"):
            n=name.removeprefix("vericert24_")
            for row in [*stat["rows"],*stat["fresh_bambu_comparisons"].get(n,{}).values()]:
                if isinstance(row,dict) and row.get("program",n)==n:
                    add(ident,row,"physical_closure_20261203")
        elif ident.startswith("dyn_"):
            for row in dynamic_archive["kernels"][name]["physical"].values():
                add(ident,row,"dynamatic_baselines_20261202")
            add(ident,load("wp2a")["dynamic"][name].get("ooc",{}),"wp2a_verification_20261203")
    return refs


def load_backend():
    sys.path.insert(0,str(ROOT/"experiments/dynamatic_benchmark"))
    import run_dynamatic_physical as flow
    return flow


def netlist(key,row):
    ident,digest=key
    name=identifiers()[ident]
    dest=PHASE3/"netlists"/ident/digest
    if ident.startswith("dyn_"):
        flow=load_backend()
        def matches(path):
            return path.is_dir() and hashlib.sha256(flow.manifest(flow.rtl_files(path)).encode()).hexdigest()==digest
        if matches(dest):
            return dest
        arms=[*load("dynamic")["kernels"][name]["configurations"].values(),*load("wp2a")["dynamic"][name]["policies"].values()]
        for arm in arms:
            if arm.get("rtl_sha256")==digest and arm.get("job"):
                path=ROOT/arm["job"]/"build/hdl"
                if matches(path):
                    return path
        import dynamic
        measured=read(PHASE3/"eval_cache"/"L4-dynamic"/ident/(row["decision_sha256"]+".json"))
        rec=dynamic.evaluate(name,measured["decision"])
        save(PHASE3/"ooc_prepare"/ident/(digest+".json"),rec)
        if matches(dest):
            return dest
    else:
        path=dest/"top.v"
        if path.exists() and sha(path)==digest:
            return path
        from native_inputs import native_static
        static=native_static()
        decision=read(PHASE3/"eval_cache"/"L4-static"/ident/(row["decision_sha256"]+".json"))["decision"]
        src=static.greedy(*decision["params"]) if "params" in decision else "def select_chaining(graph):\n    return "+repr(decision)
        with tempfile.TemporaryDirectory(dir=PHASE3) as tmp:
            rec=static.evaluate(name,graph("L4-static",ident),src,Path(tmp))
            save(PHASE3/"ooc_prepare"/ident/(digest+".json"),rec)
        if path.exists() and sha(path)==digest:
            return path
    raise ValueError("functional RTL digest could not be reproduced")


def ooc_space():
    free=shutil.disk_usage(PHASE3).free
    with (PHASE3/"ooc-space.tsv").open("a") as out:
        out.write(f"{datetime.now(timezone.utc).isoformat()}\t{free}\n")
    disk()


def route(task):
    ident,digest,source,cycles=task
    root=PHASE3/"ooc"/ident/digest
    path=root/"result.json"
    if path.exists():
        return read(path)
    root.mkdir(parents=True,exist_ok=True)
    flow=load_backend()
    from run_dynamatic_baselines import command
    base=vars(sys.modules["run_dynamatic_baselines"])
    base["space"]=ooc_space
    dynamic=source.is_dir()
    files=flow.rtl_files(source) if dynamic else [source]
    vhdl=sorted((p for p in files if p.suffix in (".vhd",".vhdl")),key=lambda p:(not p.stem.endswith("_core"),p.name))
    script=root/"ooc.tcl"
    script.write_text(flow.ooc_flow(vhdl) if dynamic else flow.TCL.read_text())
    manifest=flow.manifest(files)
    (root/"rtl.sha256").write_text(manifest)
    if (hashlib.sha256(manifest.encode()).hexdigest() if dynamic else sha(source))!=digest:
        raise ValueError("OOC input digest mismatch")
    blobs=PHASE3/"ooc_sources"
    blobs.mkdir(exist_ok=True)
    inputs={}
    for file in files:
        content_sha=sha(file)
        blob=blobs/(content_sha+".rtl")
        if not blob.exists():
            with tempfile.NamedTemporaryFile(dir=blobs,delete=False) as tmp, file.open("rb") as src:
                shutil.copyfileobj(src,tmp)
            os.replace(tmp.name,blob)
        if sha(blob)!=content_sha:
            raise ValueError("archived RTL source digest mismatch")
        inputs[file.name]=content_sha
    top=identifiers()[ident] if dynamic else "benchmark_main"
    clk="clk" if dynamic else "ap_clk"
    save(root/"rtl_inputs.json",dict(files=inputs,top=top,clock_port=clk,input_is_directory=dynamic))
    env={k:v for k,v in os.environ.items() if k not in ("LM_LICENSE_FILE","XILINXD_LICENSE_FILE","GRB_LICENSE_FILE")}
    env["TMPDIR"]=str(root)
    row=dict(id=ident,rtl_sha256=digest,cycles=cycles,flow_sha256=sha(script),reference_tcl_sha256=sha(flow.TCL),
             clock_ns=10,license_env_cleared=True,timeout_seconds=2400)
    launched=root/"launched.json"
    this_launch=not launched.exists()
    started=time.monotonic()
    try:
        if launched.exists():
            if not (root/"timing.tsv").exists():
                raise RuntimeError("interrupted after recorded OOC launch; no route evidence yet")
        else:
            save(launched,dict(id=ident,rtl_sha256=digest,started=datetime.now(timezone.utc).isoformat(),
                               flow_sha256=row["flow_sha256"]))
            command([flow.VIVADO,"-mode","batch","-log","vivado.log","-journal","vivado.jou","-source",script,
                 "-tclargs",source,top,clk],
                root,root/"console.log",2400,env=env)
        row.update(flow.metrics(root,cycles))
        if row["vivado"]!="2025.2" or row["part"]!="xc7z020clg484-1":
            raise ValueError("unexpected part or tool version")
    except (ValueError,RuntimeError,TimeoutError,OSError,KeyError,TypeError) as exc:
        row.update(status="vivado_timeout" if isinstance(exc,TimeoutError) else "vivado_failure",error=str(exc))
    row["started_utc"]=read(launched)["started"] if launched.exists() else None
    row["finished_utc"]=datetime.now(timezone.utc).isoformat()
    row["wall_seconds"]=round(time.monotonic()-started,4) if this_launch else None
    row["files_sha256"]={str(p.relative_to(root)):sha(p) for p in root.rglob("*") if p.is_file() and p!=path}
    save(path,row)
    for p in root.rglob("*"):
        if p.is_file() and p.suffix in (".dcp",".wdb"):
            p.unlink()
        elif p.is_dir() and p.suffix==".sim":
            shutil.rmtree(p)
    return row


def signoff(runs,limit=20,jobs=2):
    if not 0<=limit<=20:
        raise ValueError("invalid physical routing budget")
    with (PHASE3/"physical_release.lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        return locked_signoff(runs,limit,jobs)


def locked_signoff(runs,limit,jobs):
    refs=archived_pairs()
    first_plan=read(PHASE3/"ooc_plan.json")
    first_keys={tuple(key) for key in first_plan["selected"]}
    if len(first_keys)!=30:
        raise ValueError("首轮物理回执集合不完整")
    first_receipts=[]
    for ident,digest in sorted(first_keys):
        rec=read(PHASE3/"ooc"/ident/digest/"result.json")
        if (rec["id"],rec["rtl_sha256"],rec["status"],rec["vivado"])!=(ident,digest,"routed","2025.2"):
            raise ValueError("首轮物理回执标识不匹配")
        first_receipts.append(rec)
        refs[ident,digest]=dict(rec,archive="phase3_first_round_ooc")
    candidates={}
    owners=defaultdict(set)
    origins=defaultdict(set)
    best=defaultdict(list)
    for run in runs:
        model,track,mode,seed,b=run["cell"]
        if not track.startswith("L4"):
            continue
        prefix=run["dev_trajectory"][-1]["prefix_score"]
        best[track,model,mode].append((-prefix["valid_count"],prefix["score"]))
        for report in run["reports"]:
            for row in report["rows"]:
                if row["status"] in ("valid","passed") and row.get("rtl_sha256"):
                    key=(row["id"],row["rtl_sha256"])
                    if key in candidates and any(row[f]!=candidates[key][f] for f in ("deploy","base","ref_rtl")):
                        raise ValueError("identical deployed RTL has inconsistent functional evidence")
                    candidates[key]=row
                    owners[key].add((model,track))
                    origins[key].add((model,mode,seed,report["selected_policy_sha256"]))
    priority=set()
    for track in ("L4-static","L4-dynamic"):
        for vendor in ("gpt","gemini"):
            options=[(sum(x[0] for x in v)/len(v),sum(x[1] for x in v)/len(v),mode!="fixed_diagnostics",m,mode)
                     for (t,m,mode),v in best.items() if t==track and m.startswith(vendor)]
            if options:
                model,mode=min(options)[-2:]
                priority.add((model,track,mode))
    def featured(k,vendor=""):
        track="L4-dynamic" if k[0].startswith("dyn_") else "L4-static"
        return any(m.startswith(vendor) and (m in ("gpt-6.2-astra","gemini-4-neon-low") or
                   (m,track,mode) in priority) for m,mode,_,_ in origins[k])
    def rank(k):
        return (not featured(k,"gemini"),candidates[k]["deploy"]/candidates[k]["base"],k)
    def has_vendor(k,vendor):
        return any(m.startswith(vendor) for m,_ in owners[k])
    pending=sorted((k for k in candidates.keys()-refs.keys() if has_vendor(k,"gemini")),key=rank)
    covered=candidates.keys()&refs.keys()
    before={v:sum(has_vendor(k,v) for k in covered) for v in ("gpt","gemini")}
    first_coverage={v:sum(has_vendor(k,v) for k in covered&first_keys) for v in before}
    coverage_order={}
    counts=Counter()
    for k in pending:
        tier,_,_=rank(k)
        coverage_order[k]=counts[tier,k[0]]
        counts[tier,k[0]]+=1
    pending.sort(key=lambda k:(rank(k)[0],coverage_order[k],rank(k)))
    chosen=[]
    new=[]
    # Every Gemini-only route shifts both sample-count differences by one.
    # Minimize the larger imbalance, preferring total signed coverage on ties.
    gaps=(before["gpt"]-before["gemini"],first_coverage["gpt"]-first_coverage["gemini"])
    target=min(range(limit+1),key=lambda n:(max(abs(g-n) for g in gaps),abs(gaps[0]-n),n))
    gap=target
    def strata(k):
        split=k[0].split("_")[1]
        return {(m,t,split) for m,t in owners[k] if m.startswith("gemini")}
    uncovered={s for k in pending for s in strata(k)}
    available_exclusive=sum(not has_vendor(k,"gpt") for k in pending)
    for k in pending:
        if len(chosen)>=limit:
            break
        # A shared RTL increases both counts. Stop widening the gap after parity.
        shared=has_vendor(k,"gpt")
        if not shared:
            available_exclusive-=1
        elif limit-len(chosen)<=min(gap,available_exclusive):
            # Reserve enough slots for Gemini-only pairs to close the coverage gap.
            continue
        if chosen and gap<=0 and not shared and not (strata(k)&uncovered):
            continue
        try:
            result_path=PHASE3/"ooc"/k[0]/k[1]/"result.json"
            path=result_path if result_path.is_file() else netlist(k,candidates[k])
        except (KeyError,ValueError,OSError,RuntimeError) as exc:
            new.append(dict(id=k[0],rtl_sha256=k[1],status="preparation_failed",error=str(exc)))
            continue
        chosen.append((*k,path,candidates[k]["deploy"]))
        gap-=int(not shared)
        uncovered.difference_update(strata(k))
    selected={(i,h) for i,h,_,_ in chosen}
    launched={(p.parent.parent.name,p.parent.name) for p in (PHASE3/"ooc").glob("*/*/launched.json")}
    if not first_keys<=launched or launched-first_keys-selected or selected&first_keys:
        raise RuntimeError("已登记的 OOC 启动记录与 R1 计划不一致")
    plan=dict(limit=limit,exclusive_balance_target=target,uncovered_strata=sorted(uncovered),dev_best=sorted(priority),coverage_before=before,first_round_coverage_before=first_coverage,ranked=[list(k) for k in pending],
              selected=[[i,h] for i,h,_,_ in chosen],preparation_failures=new[:],
              ranking_details=[dict(rank=i,id=k[0],rtl_sha256=k[1],selected=k in selected,
                  models=sorted(m for m,t in owners[k]),featured=not rank(k)[0],
                  program_variant_index=coverage_order[k],deployed_ratio=rank(k)[1]) for i,k in enumerate(pending,1)])
    plan_file=PHASE3/"r1_ooc_plan.json"
    if plan_file.exists() and read(plan_file)["selected"]!=plan["selected"]:
        raise ValueError("R1 路由计划与已冻结清单不符")
    save(plan_file,plan)
    with ThreadPoolExecutor(jobs) as pool:
        new.extend(pool.map(route,chosen))
    all_refs={**refs,**{(r["id"],r["rtl_sha256"]):r for r in new if r["status"]=="routed"}}
    pairs=[]
    for k,row in sorted(candidates.items()):
        can=all_refs.get(k)
        ref=all_refs.get((k[0],row["ref_rtl"]))
        pair=dict(id=k[0],rtl_sha256=k[1],reference_sha256=row["ref_rtl"],models=sorted(m for m,t in owners[k]),
                  base=row["base"],cycles=row["deploy"],measured=bool(can),reference_measured=bool(ref))
        pair["deployments"]=[dict(model=m,feedback=mode,seed=seed,policy_sha256=h) for m,mode,seed,h in sorted(origins[k])]
        if can:
            pair.update(receipt_source=can.get("archive","phase3_ooc"),closed=can["closed_100mhz"],period_ns=10-can["wns_ns"],
                        resources={f:can[f] for f in ("lut","ff","dsp","bram_tile")})
        if ref:
            pair.update(reference_source=ref.get("archive","phase3_ooc"),reference_closed=ref["closed_100mhz"],reference_period_ns=10-ref["wns_ns"],
                        reference_resources={f:ref[f] for f in ("lut","ff","dsp","bram_tile")})
        if can and ref:
            pair.update(closed_to_unclosed=pair["reference_closed"] and not pair["closed"],
                        free_fmax_reversal=row["deploy"]<row["base"] and pair["period_ns"]>pair["reference_period_ns"],
                        latency_reversal=row["deploy"]<row["base"] and row["deploy"]*pair["period_ns"]>row["base"]*pair["reference_period_ns"])
        pairs.append(pair)
    measured=[p for p in pairs if p["measured"]]
    cohort=[p for p in measured if p.get("reference_closed")]
    summary=dict(eligible_pairs=len(pairs),archived_pairs=len(candidates.keys()&refs.keys()),novel_pairs=len(candidates.keys()-refs.keys()),
                 r1_eligible_new_gemini=len(pending),exclusive_balance_target=target,
                 r1_measured_strata=sorted({s for r in new if r["status"]=="routed" for s in strata((r["id"],r["rtl_sha256"]))}),first_round_routes_available=len(first_keys),
                 first_round_routes_matched=len(candidates.keys()&first_keys),vendor_coverage_before=before,first_round_coverage_before=first_coverage,
                 route_attempts=len(chosen),new_routed=sum(r["status"]=="routed" for r in new),measured_pairs=len(measured),
                 matched_reference_pairs=sum(p["reference_measured"] for p in measured),
                 closed_pairs=sum(p["closed"] for p in measured),
                 closure_rate=sum(p["closed"] for p in measured)/len(measured) if measured else None,
                 closed_to_unclosed=sum(bool(p.get("closed_to_unclosed")) for p in pairs),
                 free_fmax_reversals=sum(bool(p.get("free_fmax_reversal")) for p in pairs),
                 free_fmax_latency_reversals=sum(bool(p.get("latency_reversal")) for p in pairs),
                 gain_cohort_n=len(cohort),before_gate_ratio=gm(p["cycles"]/p["base"] for p in cohort),
                 after_gate_ratio=gm(p["cycles"]/p["base"] if p["closed"] else 1 for p in cohort))
    gate_all=[p for p in pairs if p.get("reference_closed")]
    summary.update(route_status=dict(Counter(r["status"] for r in new)),
                   dev_selected_conditions=[dict(model=m,track=t,feedback=mode) for m,t,mode in sorted(priority)],
                   recorded_total_launches=len(list((PHASE3/"ooc").glob("*/*/launched.json"))),
                   known_route_wall_seconds=sum(r.get("wall_seconds") or 0 for r in new),
                   signable_reference_pairs=len(gate_all),
                   unmeasured_candidate_fallbacks=sum(not p["measured"] for p in gate_all),
                   conservative_before_ratio=gm(p["cycles"]/p["base"] for p in gate_all),
                   conservative_after_ratio=gm(p["cycles"]/p["base"] if p.get("closed") else 1 for p in gate_all))
    attempted=len(measured)+sum(r["status"] not in ("routed","preparation_failed") for r in new)
    summary["closure_rate_including_route_failures"]=summary["closed_pairs"]/attempted if attempted else None
    summary["vendor_coverage"]={}
    for vendor in ("gpt","gemini"):
        subset=[p for p in pairs if any(m.startswith(vendor) for m in p["models"])]
        summary["vendor_coverage"][vendor]=dict(eligible_pairs=len(subset),measured_pairs=sum(p["measured"] for p in subset),
            new_routed=sum(p.get("receipt_source")=="phase3_ooc" for p in subset),
            phase3_routed=sum(p.get("receipt_source") in ("phase3_ooc","phase3_first_round_ooc") for p in subset),
            exclusive_measured=sum(p["measured"] and all(m.startswith(vendor) for m in p["models"]) for p in subset),
            shared_measured=sum(p["measured"] and any(not m.startswith(vendor) for m in p["models"]) for p in subset),
            closed_pairs=sum(p.get("closed",False) for p in subset))
    summary["coverage_rate"]=len(measured)/len(pairs) if pairs else None
    matched=[p for p in measured if p["reference_measured"]]
    summary["paired_resources"]={field:dict(reference_mean=sum(p["reference_resources"][field] for p in matched)/len(matched),
                    candidate_mean=sum(p["resources"][field] for p in matched)/len(matched)) for field in
                    ("lut","ff","dsp","bram_tile")} if matched else {}
    historical_keys=set(candidates)|{(k[0],r["ref_rtl"]) for k,r in candidates.items()}
    historical=[dict(refs[i,h],id=i) for i,h in sorted(historical_keys) if (i,h) in refs and (i,h) not in first_keys]
    return dict(summary=summary,pairs=pairs,new_receipts=new,first_round_receipts=first_receipts,historical_receipts=historical)

"""Release assembly and license-free deterministic replay of measured decisions."""
from collections import Counter
from functools import lru_cache
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import tempfile

from attribution import deployment_score, selection_key
from classical_baselines import search, static_search, dynamic_search
from measurements import normalize
from registry import HERE, ROOT, RUN, cases, graph, identifiers, load, assert_clean, provenance, read
from summary import expanded, cross_layer, panorama, physical_report, summarize_search
from tests_anonymization import audit, require

FILENAME="wp2b_baselines_20261203.json"
DETAILS_FILENAME="wp2b_search_attribution_20261203.json.gz"
DETAIL_KEYS=("search_attribution","trajectories","pre_r1")


def compact_json(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",",":"))+"\n").encode()


def read_release(path):
    directory=os.open(path.parent,os.O_RDONLY)
    try:
        fcntl.flock(directory,fcntl.LOCK_SH)
        data=read(path)
        manifest=data.pop("detail_archive")
        require(manifest["path"]==DETAILS_FILENAME,"unexpected detail archive path")
        payload=(path.parent/DETAILS_FILENAME).read_bytes()
    finally:
        os.close(directory)
    require(hashlib.sha256(payload).hexdigest()==manifest["sha256"],"detail archive SHA-256 mismatch")
    details=json.loads(gzip.decompress(payload))
    require(set(DETAIL_KEYS[:2])<=set(details)<=set(DETAIL_KEYS) and set(details)==set(manifest["sections"])
            and not (details.keys() & data.keys()),"detail archive sections differ")
    data.update(details)
    return data


def write_release(out, data):
    out.mkdir(parents=True,exist_ok=True)
    details={k:data[k] for k in DETAIL_KEYS if k in data}
    archive=gzip.compress(compact_json(details),mtime=0)
    main={k:v for k,v in data.items() if k not in details}
    main["detail_archive"]=dict(path=DETAILS_FILENAME,sha256=hashlib.sha256(archive).hexdigest(),sections=list(details))
    manifest=compact_json(main)
    require(len(manifest)<=3_000_000,"main release exceeds 3 MB")
    # Stage both files before publishing the manifest. Serialize writers to the same directory.
    with tempfile.TemporaryDirectory(dir=out) as tmp:
        stage=Path(tmp)
        (stage/DETAILS_FILENAME).write_bytes(archive)
        (stage/FILENAME).write_bytes(manifest)
        directory=os.open(out,os.O_RDONLY)
        try:
            fcntl.flock(directory,fcntl.LOCK_EX)
            (stage/DETAILS_FILENAME).replace(out/DETAILS_FILENAME)
            (stage/FILENAME).replace(out/FILENAME)
        finally:
            os.close(directory)


def decision_hash(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(",",":")).encode()).hexdigest()


@lru_cache(None)
def placement(params, ident):
    import dynamic
    from policy_sandbox import infer
    require(len(params)==len(dynamic.DOMAINS) and all(type(p)==int and p in d for p,d in zip(params,dynamic.DOMAINS)),
            "invalid structured buffer policy")
    return infer(dynamic.source_for(params),"place_buffers",graph("L4-dynamic",ident))


def dynamic_index(traces, released_proofs=None):
    import dynamic
    index={}
    proofs={}
    @lru_cache(None)
    def checked(params,ident):
        decision=placement(params,ident)
        name=identifiers()[ident]
        text,g,loc=dynamic.frontend(name)
        emitted=dynamic.interface.inject(text,g,loc,decision)
        return decision_hash(decision),hashlib.sha256(emitted.encode()).hexdigest()
    def register(params,rows):
        for r in rows:
            ident=r["id"]
            h,mlir=checked(tuple(params),ident)
            require(mlir==r["candidate_sha256"],"reconstructed candidate MLIR differs")
            index.setdefault(ident,{})[h]=mlir
            rtl=r["rtl_sha256"]
            if rtl in proofs.setdefault(ident,{}):
                continue
            name=identifiers()[ident]
            directory=RUN/"dynamic"/name/rtl
            proof=directory/"comparison.json"
            if proof.exists():
                src=read(proof)
                logs=sorted(directory.glob("stage-*.log"))
            else:
                src=next(v for v in load("wp2a")["dynamic"][name]["policies"].values() if v.get("rtl_sha256")==rtl)
                logs=[ROOT/p for p in src["logs"]]
            require(src["backend"]=="xsim" and src["rtl_sha256"]==rtl and src["status"]==r["status"] and
                    src.get("cycles")==r["raw_edge_span"], "XSim receipt mismatch")
            require(src["expected_sha256"]==load("dynamic")["kernels"][name]["golden"]["expected_sha256"],"golden mismatch")
            if src["status"]=="passed":
                require(src["checked_words"]==src["matched_words"] and src["non_zero_output_words"]>0 and
                        all(x["actual"]==x["expected"]==x["matched"] and "first_difference" not in x
                            for x in src["checks"].values()),"word comparison failed")
            if not all(p.is_file() for p in logs):
                prior=(released_proofs or {}).get(ident,{}).get(rtl)
                require(not proof.exists() and prior and all(prior[k]==src.get(k) for k in
                        ("status","cycles","tb_sha256","expected_sha256","matched_words","non_zero_output_words")),
                        "missing XSim comparison evidence")
                proofs[ident][rtl]=prior
                continue
            record={k:src.get(k) for k in ("status","cycles","start_edge","last_edge","tb_sha256","expected_sha256",
                    "input_sha256","cycle_limit","checked_words","matched_words","non_zero_output_words","timed_out")}
            record["last_tool"]=Path(src["logs"][-1]).stem.split("-")[-1]
            record["log_sha256"]=[hashlib.sha256(p.read_bytes()).hexdigest() for p in logs]
            record["word_comparisons"]=[{k:x[k] for k in ("actual","expected","matched","actual_sha256")}
                                        for x in src.get("checks",{}).values()]
            proofs[ident][rtl]=record
    for t in traces:
        for c in t["candidates"]:
            register(c["params"],c["rows"])
        for w in t["winners"].values():
            register(w["params"],w["eval"])
    return index,proofs


def portable_dynamic(previous):
    import dynamic
    lookups=previous["dynamic_decisions"]
    measurements=previous["measurements"]
    def execute(params,split):
        rows=[]
        for i in cases("L4-dynamic",split):
            h=decision_hash(placement(params,i))
            r=measurements[lookups[i][h]]
            rows.append(normalize("L4-dynamic",i,dict(r,cycles=r["raw"],compile_calls=0,sim_calls=0,wall_seconds=0)))
        return rows
    return search("dynamic",execute,domains=dynamic.DOMAINS)


def validate(data):
    from classical_baselines import BUDGETS, SEEDS
    for space,traces in data["trajectories"].items():
        dynamic=space=="dynamic"
        budgets=BUDGETS[:-1] if dynamic else BUDGETS
        seeds=SEEDS[:3] if dynamic else SEEDS
        require({(t["seed"],t["method"]) for t in traces}=={(s,m) for s in seeds for m in ("random","evolutionary")},"seed matrix")
        for t in traces:
            points=t["candidates"]
            require(len(points)==max(budgets) and len({tuple(c["params"]) for c in points})==len(points),"budget mismatch")
            keys=[]
            for c in points:
                rows=expanded(c["rows"],data["measurements"])
                require({r["id"] for r in rows}==set(cases("L4-dynamic" if dynamic else "L3","dev")),"invalid dev cohort")
                score=deployment_score(rows)
                require((c["valid_count"],c["dev_ratio"])==(score["valid_count"],score["deployed_geomean_ratio"]),
                        "candidate score mismatch")
                keys.append(selection_key(score))
            for b in budgets:
                w=t["winners"].get(b,t["winners"].get(str(b)))
                idx=w["candidate_index"]
                require(idx==min(range(b),key=keys.__getitem__) and
                        (-w["valid_count"],w["dev_ratio"])==keys[idx],"freeze mismatch")
                for split in (("eval",) if dynamic else ("eval","holdout")):
                    rows=expanded(w[split],data["measurements"])
                    require(set(r["id"] for r in rows)==set(cases("L4-dynamic" if dynamic else "L3",split)),
                            "missing frozen evaluation")
    proofs=data["dynamic_xsim_receipts"]
    require(sum(map(len,proofs.values()))==data["dynamic_measurement_accounting"]["unique_measured_program_rtl"],
            "incomplete XSim receipts")
    for ident, decisions in data["dynamic_decisions"].items():
        for measurement in decisions.values():
            r=data["measurements"][measurement]
            proof=proofs[ident][r["rtl_sha256"]]
            require(r["id"]==ident and proof["cycles"]==r["raw_edge_span"] and proof["status"]==r["status"] and
                    proof["expected_sha256"]==r["expected_sha256"] and proof["tb_sha256"]==r["tb_sha256"],
                    "cached XSim evidence mismatch")
    require(data["audit"]["passed"] and data["audit"]["leaks"]==0,"anonymous audit failed")
    require(len(data["budget_scaling"])==106,"incomplete budget matrix")
    require(sum(r["inference_calls"] for r in data["provider_probe"].values())<=1,"probe limit")
    assert_clean(data,wp2b_archive=True)
    require(("light"+"-hls") not in json.dumps(data).lower(),"public branding mismatch")


def campaign(proofs):
    from datetime import datetime
    root=RUN/"dynamic"
    records=list(root.glob("*/*/comparison.json"))+list(root.glob("*/*-initial.json"))+list(root.glob("*/*-retry.json"))
    sessions=set()
    for path in records:
        r=read(path)
        if r.get("sim_dir"):
            sessions.add(r["sim_dir"])
        if r.get("elaboration_retry"):
            sessions.add(str(Path(r["elaboration_retry"]["comparison"]).parent))
    samples=[line.split() for line in (root/"space.tsv").read_text().splitlines()]
    timestamps=[datetime.fromisoformat(d) for d,_ in samples]
    generated=sum((root/identifiers()[i]/rtl/"comparison.json").is_file() for i,m in proofs.items() for rtl in m)
    return dict(unique_measured_program_rtl=sum(len(m) for m in proofs.values()),
                new_program_rtl_xsim_receipts=generated, retained_xsim_attempts_lower_bound=len(sessions),
                unique_compiled_program_mlir=sum(len(read(p)["mlir"]) for p in root.glob("*/cache.json")),
                measurement_window_seconds=(max(timestamps)-min(timestamps)).total_seconds(),
                minimum_sampled_free_bytes=min(int(v) for _,v in samples),vivado_calls=0)


def assemble(searches, out, previous=None, *, live=False):
    data,means=summarize_search(searches)
    if previous is None or live:
        decision_mlir,proofs=dynamic_index(searches["dynamic"],previous["dynamic_xsim_receipts"] if previous else None)
        probe=previous["provider_probe"] if previous else read(RUN/"provider_probe.json")
    else:
        proofs=previous["dynamic_xsim_receipts"]
        decision_mlir={i:{h:previous["measurements"][k]["candidate_sha256"] for h,k in m.items()}
                       for i,m in previous["dynamic_decisions"].items()}
        probe=previous["provider_probe"]
    by_mlir={(r["id"],r["candidate_sha256"]):k for k,r in data["measurements"].items() if r.get("candidate_sha256")}
    index={i:{h:by_mlir[i,mlir] for h,mlir in m.items()} for i,m in decision_mlir.items()}
    summaries=panorama(means)
    # Keep the public calibration arms anonymous as well as the policy graphs.
    # The original archives use the name of this factor as a file stem only.
    cert={}
    for i in cases("L1","demo")+cases("L1","dev")+cases("L1","eval"):
        name=identifiers()[i]
        l1=load("l1")
        row=l1["graphs"][name]
        cert[i]=dict(author_cycles=row["expert_cycles"],graph_sha256=row["input_sha256"],independent=row["optimality"])
        if name in l1["interval_cp"]["results"]:
            cert[i].update(interval_cp=l1["interval_cp"]["results"][name],extra_cp=l1["extra_invert_check"])
    bounds={i:{k:r[k] for k in ("graph_exact_cycles","replay_exact_cycles","independent_bounds")}
            for i,r in load("l2")["cases"].items()}
    data.update(schema_version="v1",backend="Light-weight HLS Backend",audit=audit(phase3=False),provider_probe=probe,
                source_sha256=provenance(),l1_certificates=cert,l2_bounds=bounds,attribution_summary=summaries,
                dynamic_decisions=index,dynamic_xsim_receipts=proofs,cross_layer=cross_layer(),
                reference_counts={"l3_probes":sum(len(x["probes"]) for x in load("l3")["cases"].values()),
                    "l3_validated_sets":sum(len(x["candidates"]) for x in load("l3")["cases"].values()),
                    "l4_grid_points":sum(len(x["points"]) for x in load("l4")["cases"].values()),
                    "l4_program_rtl_pairs":load("l4")["distinct_program_rtl_pairs"],
                    "bambu_original_cases":sum(len(v) for k in ("bambu","bambu_interactions","bambu_ports") for v in load(k)["cases"].values()),
                    "bambu_external_programs":len(load("holdout")["selected"])})
    if previous is None:
        smoke={}
        for track,label in (("L4-static","static"),("L4-dynamic","dynamic")):
            r=read(RUN/"native-portable-check"/("new-"+label+".json"))
            require(all(v["raw"] is not None and v["status"] in ("passed","valid","cap_fallback")
                        for v in r["rows"]),"native portability test did not validate every candidate")
            smoke[track]=dict(programs=r["programs"],policy_sha256=r["policy_sha256"],cost=r["cost"],
                              statuses=dict(Counter(x["status"] for x in r["rows"])))
        data["isolated_native_smoke"]=smoke
    else:
        data["isolated_native_smoke"]=previous["isolated_native_smoke"]
    data["physical_extension"]=[dict(track=r["track"],split=r["split"],policy=r["policy"],**physical_report(r))
                                for r in summaries if r["track"] in ("L4-static","L4-dynamic")]
    overview=[]
    for r in summaries:
        overview.append({k:r[k] for k in ("track","split","policy","programs","valid_count","raw_geomean_ratio",
                                          "deployed_geomean_ratio","feasibility_gated_hcr")})
    data["dynamic_measurement_accounting"]=campaign(proofs) if previous is None or live else previous["dynamic_measurement_accounting"]
    from summary import SPACES
    for r in data["budget_scaling"]:
        if r["budget"]!=(8 if r["space"]=="dynamic" else 16):
            continue
        overview.append(dict(track=SPACES[r["space"]],split=r["split"],
            policy=r["method"]+"_"+r["space"]+"_B"+str(r["budget"]),programs=len(cases(SPACES[r["space"]],r["split"])),
            **{k:r[k]["mean"] for k in ("valid_count","raw_geomean_ratio","deployed_geomean_ratio","feasibility_gated_hcr")}))
    data["panorama"]=overview
    validate(data)
    if previous and "pre_r1" in previous:
        data["pre_r1"]=previous["pre_r1"]
    write_release(out,data)
    from report_document import document,plot
    plot(data,out)
    (out/"wp2b_report_20261203.md").write_text(document(data))
    return data


def reproduce(out,live):
    published=read_release(HERE/FILENAME)
    validate(published)
    sources=provenance()
    if published["source_sha256"]["native_inputs"]!=sources["native_inputs"]:
        from native_inputs import legacy_bundle_sha256
        sources["native_inputs"]=legacy_bundle_sha256()
    require(published["source_sha256"]==sources,"frozen archive hashes differ")
    searches={s:static_search(s) for s in ("loops","triples","scalar")}
    searches["dynamic"]=dynamic_search() if live else portable_dynamic(published)
    replay=assemble(searches,out,published,live=live)
    if not live:
        for section in ("budget_scaling","panorama","audit","cross_layer","measurements","dynamic_decisions",
                        "dynamic_xsim_receipts","dynamic_measurement_accounting"):
            require(replay[section]==published[section],f"offline replay differs in {section}")
    print("完成 4 个搜索空间、106 行预算统计和全层归因表。")

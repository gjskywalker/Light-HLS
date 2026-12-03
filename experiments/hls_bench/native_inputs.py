"""Compact, evaluator-only native fixtures. Policies receive structural_graphs only."""
import gzip
import hashlib
import json
import os
import sys
from functools import lru_cache
from pathlib import Path
from collections import Counter

from registry import HERE, ROOT, RUN, identifiers, load, read, resolve, save
BUNDLE=HERE/"native_inputs.json.gz"


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def pack():
    sys.path.insert(0,str(ROOT/"experiments/policy_interfaces"))
    import static_chain_interface as sta
    import dynamatic_buffer_interface as dyn
    o=sta.oracle
    data={"board":{k:(o.BOARD_PATH/k).read_text() for k in sta.GRID["board_hashes"]},"cases":{}}
    for i,n in identifiers().items():
        if i.startswith("static_"):
            c=o.context(n)
            units,mem=o.binding(n)
            data["cases"][i]=dict(source=c["source"].read_text(),tb=(c["source"].parent/"tb.v").read_text(),
                cfg=c["cfg"].read_text() if c["cfg"] else None,checksum=c["checksum"],words=c["words"],
                units=[[op,list(widths),width,count] for (op,widths,width),count in sorted(units.items())],memory=mem)
        elif i.startswith("dyn_"):
            case=load("dynamic")["kernels"][n]
            ref=load("wp2a")["dynamic"][n]
            comp=ROOT/ref["frontend"]/"build/comp"
            golden=ROOT/case["golden"]["dir"]
            data["cases"][i]=dict(generic=(comp/"handshake_generic.mlir").read_text(),
                source={f:(ROOT/case["source"]).with_name(f).read_bytes().decode() for f in case["sha256"]},
                vectors={f.name:f.read_text() for f in sorted(golden.glob("*.hex"))})
    text=json.dumps(data,ensure_ascii=False,separators=(",",":"))
    if str(ROOT) in text or ("light"+"-hls") in text.lower():
        raise ValueError("host metadata in native fixture")
    BUNDLE.write_bytes(gzip.compress(text.encode(),mtime=0))


@lru_cache(None)
def bundle():
    with gzip.open(BUNDLE,"rt") as f:
        return json.load(f)


def materialize(path,text):
    if path.exists() and path.read_bytes()==text.encode():
        return
    import tempfile
    path.parent.mkdir(parents=True,exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w",dir=path.parent,delete=False) as f:
        f.write(text)
    os.replace(f.name,path)


@lru_cache(None)
def static_interface():
    """Supply frozen context to the original WP-2A compiler and RTL checker."""
    import chain_search as chain
    # WP-1C's module initialization reads these manifests on import. Project
    # the three fields consumed by this execution path from the released records.
    root=RUN/"native-fixtures"
    old_single,old_joint=chain.SINGLE,chain.JOINT
    chain.SINGLE,chain.JOINT=root/"single",root/"joint"
    groups=load("l3")["splits"]
    save(chain.SINGLE/"protocol.json",{"dev":groups["dev"]["program_ids"],"holdout":groups["vericert_eval"]["program_ids"]})
    baselines={n:{"native":{"cycles":r["native_cycles"]}} for n,r in load("l3")["cases"].items()}
    save(chain.SINGLE/"results.json",{"cases":baselines})
    save(chain.JOINT/"results.json",{"cases":{n:{k:{"cycles":r[k+"_joint_cycles"]} for k in ("agent","manual")}
                                            for n,r in load("l3")["cases"].items()}})
    try:
        import static_chain_interface as sta
    finally:
        chain.SINGLE,chain.JOINT=old_single,old_joint
    import policy_sandbox
    policy_sandbox.RUN=sta.RUN=RUN
    o=sta.oracle
    o.BOARD_PATH=root/"libraries"
    for k,text in bundle()["board"].items():
        materialize(o.BOARD_PATH/k,text)
    def context(name):
        i=resolve("L3",name)
        f=bundle()["cases"][i]
        d=root/i
        r=load("l4")["cases"][name]
        if sha(f["source"])!=r["source_sha256"] or (sha(f["cfg"]) if f["cfg"] is not None else None)!=r["config_sha256"]:
            raise ValueError("native static input hash mismatch")
        if {k:o.digest(v) for k,v in f["words"].items()}!=r["golden_sha256"]:
            raise ValueError("native array fixture mismatch")
        materialize(d/"kernel.cpp",f["source"])
        materialize(d/"tb.v",f["tb"])
        cfg=d/"pipeline.cfg" if f["cfg"] is not None else None
        if cfg:
            materialize(cfg,f["cfg"])
        return dict(source=d/"kernel.cpp",cfg=cfg,settings=r["settings"],ir=r["frozen_ir_sha256"],
                    rtl=r["frozen_rtl_sha256"],baseline={"agent_joint":r["agent_joint_cycles"]},
                    words=f["words"],arrays=r["golden_sha256"],checksum=f["checksum"])
    def binding(name):
        f=bundle()["cases"][resolve("L3",name)]
        return Counter({(op,tuple(ws),w):v for op,ws,w,v in f["units"]}),sorted(map(tuple,f["memory"]))
    o.context=lru_cache(None)(context)
    o.binding=binding
    original_verify=o.verify_rtl
    def verify(name,rtl):
        digest=o.hashfile(rtl)
        cached=load("l4")["cases"][name]["verified_rtl"].get(digest)
        if cached is None:
            cached=next((r.get("simulation") for r in load("wp2a")["static"][name]["policies"].values()
                         if r.get("rtl_sha256")==digest and r.get("simulation")),None)
        if cached and cached.get("status")=="valid":
            if cached["output_sha256"]!=o.context(name)["arrays"]:
                raise RuntimeError("archived RTL and golden mismatch")
            return dict(cached,rtl_sha256=digest,sim_calls=0)
        exists=(o.RUN/"verified"/name/digest/"result.json").is_file()
        result=original_verify(name,rtl)
        return dict(result,sim_calls=int(not exists))
    o.verify_rtl=verify
    sta.initialize()
    if sta.compiler_hash()!=next(iter(load("wp2a")["static"].values()))["compiler_sha256"]:
        raise RuntimeError("native compiler hash differs from the validated interface")
    return sta


def native_static():
    sys.path.insert(0,str(ROOT/"experiments/operator_scheduling"))
    return static_interface()


def dynamic_gold(name):
    g=load("dynamic")["kernels"][name]["golden"]
    i=resolve("L4-dynamic",name)
    directory=RUN/"native-fixtures"/i/"golden"
    for filename,text in bundle()["cases"][i]["vectors"].items():
        materialize(directory/filename,text)
    return dict(g,dir=str(directory.relative_to(ROOT)))


def dynamic_sources(name,job):
    i=resolve("L4-dynamic",name)
    for filename,text in bundle()["cases"][i]["source"].items():
        if sha(text)!=load("dynamic")["kernels"][name]["sha256"][filename]:
            raise ValueError("native dynamic source hash mismatch")
        materialize(job/filename,text)


if __name__=="__main__":
    pack()

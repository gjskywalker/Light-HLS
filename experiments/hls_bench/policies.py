"""Sandbox dispatch and measured backends for submitted policies."""
import ast
import hashlib
import json
import sys
import subprocess
from functools import lru_cache
import tempfile
import time
from collections import Counter, defaultdict
from pathlib import Path

from registry import ROOT, RUN, ENTRIES, assert_clean, cases, disk, graph, identifiers, load
from measurements import grid_point, loops, normalize
sys.path.insert(0,str(ROOT/"experiments/policy_interfaces"))
from policy_sandbox import infer, validate


def check_policy(source, entry):
    validate(source, entry)
    for node in ast.walk(ast.parse(source)):
        if isinstance(node,ast.Name):
            assert_clean(node.id)
        if isinstance(node,ast.FunctionDef):
            assert_clean(node.name)
        if isinstance(node,ast.Constant) and isinstance(node.value,str):
            assert_clean(node.value)


def dag(g, starts):
    if type(starts)!=list or len(starts)!=len(g["nodes"]) or any(type(t)!=int or not 0<=t<=10**9 for t in starts):
        raise ValueError("expected one nonnegative integer per node")
    end=[starts[i]+g["delay"][kind] for i,kind in g["nodes"]]
    if any(end[i]>starts[j] for i,j in g["edges"]):
        return {"status":"graph_rejected"}
    events=defaultdict(Counter)
    for i,kind in g["nodes"]:
        events[kind][starts[i]]+=1
        events[kind][end[i]]-=1
    for kind,changes in events.items():
        busy=0
        for t in sorted(changes):
            busy+=changes[t]
            if busy>g["resource"][kind]:
                return {"status":"graph_rejected"}
    return {"status":"valid","cycles":max(end)}


def replay(ident, g, starts):
    sys.path.insert(0,str(ROOT/"experiments/l2_replay_benchmark"))
    import build_l2_suite as suite
    if type(starts)!=list or len(starts)!=len(g["nodes"]) or any(type(t)!=int for t in starts):
        raise ValueError("invalid start vector")
    try:
        suite.check(g,starts)
    except ValueError:
        return {"status":"graph_rejected"}
    case=load("l2")["cases"][ident]
    known=next((r for r in case["attempts"] if r["starts"]==starts),None)
    if known:
        return known
    disk()
    with tempfile.TemporaryDirectory(dir=RUN) as tmp:
        path=Path(tmp)
        frozen=ROOT/load("l2")["run"]/"vectors"
        if frozen.is_dir():
            (path/"vectors").symlink_to(frozen)
        else:
            suite.vectors(path)
        actual=[suite.sha(path/"vectors"/(ident+s+".hex")) for s in ("","-independent")]
        if actual!=case["vector_sha256"]:
            raise RuntimeError("independent replay vectors differ")
        row=suite.replay(ident,path/"candidate",path,starts,g)
        return dict(row,compile_calls=1+int("compiler_crash" in row),
                    sim_calls=len(list(path.rglob("rtl*.log"))))


def chain(ident,g,decision):
    if type(decision)!=dict:
        raise ValueError("expected a chaining object")
    if set(decision)=={"params"}:
        return grid_point(ident,decision["params"])
    name=identifiers()[ident]
    cache=load("wp2a")["static"][name]
    if set(decision)-{"combinational_ids","exit_budget_ns"} or "combinational_ids" not in decision:
        return {"status":"policy_rejected"}
    ids=decision["combinational_ids"]
    budget=decision.get("exit_budget_ns",g["default_budget_ns"])
    if (type(ids)!=list or any(type(i)!=int for i in ids) or type(budget) not in (int,float)):
        return {"status":"policy_rejected"}
    if (not 5.0<=budget<=g["max_safe_budget_ns"] or len(set(ids))!=len(ids) or
            any(i<0 or i>=len(g["nodes"]) or not g["nodes"][i]["admissible"] for i in ids)):
        return {"status":"graph_rejected"}
    if not ids:
        return cache["policies"]["null"]
    decision={"combinational_ids":sorted(ids),**({"exit_budget_ns":float(budget)} if "exit_budget_ns" in decision else {})}
    digest=hashlib.sha256((json.dumps(decision,ensure_ascii=False,separators=(",",":"))+"\n").encode()).hexdigest()
    for r in cache["policies"].values():
        if r.get("decisions_sha256")==digest:
            return r
    for group in cache["grid"]["groups"]:
        if group["decisions_sha256"]==digest:
            return grid_point(ident,group["representative"])
    from native_inputs import native_static
    disk()
    static=native_static()
    # The frozen interface expects a policy. The submitted code already ran once
    # in isolation. Replay only its literal JSON-compatible decision.
    with tempfile.TemporaryDirectory(dir=RUN) as tmp:
        dest=Path(tmp)
        source="def select_chaining(graph):\n    return "+repr(decision)
        result=static.evaluate(name,g,source,dest)
        return dict(result, compile_calls=1+len(result.get("rejected_ir",[]))+len(result.get("pregraph_crashes",[])),
                    sim_calls=result.get("simulation",{}).get("sim_calls",0))


@lru_cache(None)
def release_decisions():
    from registry import HERE, read
    path=HERE/"wp2b_baselines_20261203.json"
    if not path.exists():
        return {}
    data=read(path)
    return {i:{h:data["measurements"][key] for h,key in table.items()}
            for i,table in data["dynamic_decisions"].items()}


def buffers(ident, decision):
    name=identifiers()[ident]
    archived=load("wp2a")["dynamic"][name]["policies"]
    # Match the upstream pretty-printed decision-file format, including its newline.
    digest=hashlib.sha256((json.dumps(decision,ensure_ascii=False,indent=2)+"\n").encode()).hexdigest()
    for r in archived.values():
        if r.get("decisions_sha256")==digest:
            return r
    canonical=hashlib.sha256(json.dumps(decision,sort_keys=True,separators=(",",":")).encode()).hexdigest()
    known=release_decisions().get(ident,{}).get(canonical)
    if known:
        return dict(known,cycles=known["raw"])
    import dynamic
    try:
        return dynamic.evaluate(name,decision)
    except ValueError as exc:
        if str(exc) in ("expected buffer list","expected channel_id, slots, type","unknown channel_id",
                        "unsupported type or slots outside [1,64]","one-slot buffer requires slots=1",
                        "channel slot bound exceeded"):
            return {"status":"mlir_rejected"}
        raise


def evaluate(track, split, source):
    disk()
    entry=ENTRIES[track]
    if track=="L2" and "def priority(" in source and "def schedule(" not in source:
        entry="priority"
    try:
        check_policy(source,entry)
    except (SyntaxError,ValueError):
        return [normalize(track,i,{"status":"policy_rejected"}) for i in cases(track,split)]
    rows=[]
    for ident in cases(track,split):
        g=graph(track,ident)
        start=time.monotonic()
        try:
            if entry=="priority":
                sys.path.insert(0,str(ROOT/"experiments/operator_scheduling"))
                from flow_schedule import list_schedule
                decision=list_schedule(g,lambda op:infer(source,entry,assert_clean(op)))
            else:
                decision=infer(source,entry,g)
        except (ValueError, TypeError, TimeoutError, subprocess.TimeoutExpired):
            result={"status":"policy_rejected"}
        else:
            if track=="L4-dynamic":
                result=buffers(ident,decision)
            else:
                try:
                    if track=="L1":
                        result=dag(g,decision)
                    elif track=="L2":
                        result=replay(ident,g,decision)
                    elif track=="L3":
                        result=loops(ident,decision)
                    else:
                        result=chain(ident,g,decision)
                except ValueError:
                    result={"status":"policy_rejected"}
        rows.append(normalize(track,ident,dict(result,wall_seconds=time.monotonic()-start)))
    return rows

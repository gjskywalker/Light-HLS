#!/usr/bin/env python3
"""匿名跨程序策略评测台 · Light-weight HLS Backend"""
import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.dont_write_bytecode=True
if "--provider" in sys.argv:
    os.environ.setdefault("HLS_BENCH_PHASE","3")
from attribution import COST, report, selection_key, table
from model_adapters import MODES, QUERIES, TOKEN_KEYS, call, feedback
from policies import evaluate
from registry import ENTRIES, HERE, RUN, PHASE3, TRACKS, assert_clean, cases, disk, graph, read, save
from summary import controls
from tests_anonymization import audit

PUBLISHED=HERE/"wp2b_baselines_20261203.json"
CONTRACT={
    "L1": "schedule(graph) returns one nonnegative integer start per node in index order. Each node is [index, kind]. Each edge [u,v] requires start[v] >= start[u] + delay[kind_u]. During the entire half-open execution interval, occupied units of each kind must stay within resource[kind]. The objective is the maximum finish time. Graphs may be large. Use a scalable topological scheduler.",
    "L2": "schedule(graph) returns one nonnegative integer start per node, or priority(op) returns a finite score (larger wins). Nodes have native_start, latency, opcode, resources. Edges enforce predecessor completion and ports limit starts per resource per cycle. Graph legality precedes hidden microarchitecture replay and two independent RTL checks. A changed legal graph schedule can fail replay. For priority, op exposes opcode, latency, tail, fanout, downstream_requests, uses_port, cycle, competing_requests.",
    "L3": "select_loops(graph) returns {'loop_ids':[at most 3 distinct integer indices into loops]} or {'weights':[5 integers in -64..64]}. Each loop has id and a five-integer feature vector. Selected probes are filtered for positive predicted benefit and nonoverlap before joint deployment.",
    "L4-static": "select_chaining(graph) returns {'combinational_ids':[distinct node ids with admissible True], optionally 'exit_budget_ns':b with 5.0 <= b <= max_safe_budget_ns}. Respect cumulative path delay. Alternatively return {'params':[percent,bool,fanout]}. Grid percent is 55 to 95 in steps of 5; fanout is 0,1,2,4,8. With fanout 0, all integer percents from 70 through 95 are also registered. Per-class hardware unit caps and identical storage are mandatory for every rule. Excess resources revert to native cycles even if simulation passes.",
    "L4-dynamic": "place_buffers(graph) returns a list of {'channel_id':int,'type':'oehb' or 'tehb' or 'fifo','slots':int}. Both oehb and tehb require slots == 1. For fifo, 1 <= slots <= max_slots (64). Total opaque and transparent slots per channel must each respect its corresponding max_opaque or max_transparent when supplied, and 64. Account for minimums, cycles and handshakes. Deployment requires completion and exact nonzero output.",
}


def make_prompt(track,shape,history,incumbent,previous,mode):
    prompt=dict(contract=CONTRACT[track],example_fields=shape,
                instruction="Return exactly one JSON object with policy as a string containing only Python function definitions. Do not use tools, files, imports, instance names or identifiers beginning with underscores. Allowed builtins: abs all any bool dict enumerate float int len list max min range reversed round set sorted sum tuple zip. Allowed methods: add append clear copy count discard extend get index items keys pop remove reverse setdefault sort update values. Avoid annotations, exceptions and formatted string literals. Three CPU seconds per graph.",
                objective="Maximize valid_count, then minimize deployed cycle ratio. Exact ties keep the first winner.",
                dev_history=history,incumbent=incumbent,previous_policy=previous)
    if mode=="active_query":
        prompt.update(query_options=list(QUERIES),query_instruction="Also return query as one of these names. Only its diagnostic will be shown.")
    return assert_clean(prompt)

def refs(track,split,budget=None):
    result=controls(track,split)
    if PUBLISHED.exists():
        data=read(PUBLISHED)
        space={"L3":"loops","L4-static":"triples","L4-dynamic":"dynamic"}.get(track)
        key=("eval" if split=="holdout" and track=="L4-dynamic" else split)
        matches=[r["deployed_geomean_ratio"]["mean"] for r in data["budget_scaling"]
                 if r["space"]==space and r["split"]==key and r["budget"]==(budget or (8 if space=="dynamic" else 16))]
        result["classical_search_mean"]=sum(matches)/len(matches) if matches else None
    return result


def model_eval(args,seed):
    import random
    rng=random.Random(seed)
    ids=cases(args.track,"dev")[:]
    rng.shuffle(ids)
    # Structural examples are identical across providers at the same scaffold seed.
    sample=graph(args.track,ids[0])
    shape={k:(v[:2] if isinstance(v,list) else v) for k,v in sample.items()}
    history=[]
    views=[]
    incumbent=previous=best_key=None
    started=time.monotonic()
    steps=getattr(args,"checkpoint_dir",None)
    restored_seconds=0.0
    for step in range(1,args.budget+1):
        prompt=make_prompt(args.track,shape,views,incumbent,previous,args.feedback)
        if getattr(args,"smoke_minimal",False):
            prompt["objective"]="Interface check only. Return a short feasible schedule. It is sufficient to run one ready node at a time in topological order. Keep the policy simple."
            assert_clean(prompt)
        response_file=steps/f"{step}-response.json" if steps else None
        if response_file and not response_file.exists():
            archived=PHASE3/"protocol_recovery"/"original"/steps.name/response_file.name
            if archived.is_file():
                original=read(archived)
                if original["prompt"]==prompt:
                    save(response_file,original)
        if response_file and response_file.is_file():
            prior=read(response_file)
            if prior["prompt"]!=prompt:
                raise RuntimeError("resume prompt mismatch")
            reply,receipt=prior["reply"],prior["receipt"]
            restored_seconds+=receipt["wall_seconds"]
        else:
            reply,receipt=call(args.provider,args.model,prompt,timeout=args.timeout,effort=args.reasoning_effort)
            if response_file:
                save(response_file,dict(prompt=prompt,reply=reply,receipt=receipt))
        src=(reply or {}).get("policy","")
        query=(reply or {}).get("query")
        try:
            assert_clean(src)
            clean=True
        except ValueError:
            clean=False
        dev_file=steps/f"{step}-dev.json" if steps else None
        if dev_file and dev_file.is_file():
            rows=read(dev_file)
            restored_seconds+=sum(row.get("wall_seconds",0) for row in rows)
        else:
            rows=evaluate(args.track,"dev",src if clean else "")
            if dev_file:
                save(dev_file,rows)
        r=report(args.track,"dev","proposal",rows)
        view=feedback(r,args.feedback,query if query in QUERIES else None)
        digest=hashlib.sha256(src.encode()).hexdigest() if src else None
        eligible=clean and r["valid_count"]>0
        accepted=eligible and (best_key is None or selection_key(r)<best_key)
        if accepted:
            best_key=selection_key(r)
            incumbent=dict(policy=src,policy_sha256=digest,dev=view)
        previous=src if clean and src and not accepted else None
        entry=dict(step=step,policy_sha256=digest,accepted=accepted,dev=view)
        views.append(entry)
        history.append(dict(entry,usage=receipt,policy=src,prompt_clean=clean,query=query,report=r,
                            prefix_winner=incumbent["policy_sha256"] if incumbent else None,
                            prefix_score=incumbent["dev"] if incumbent else dict(valid_count=0,score=1.0)))
    if incumbent:
        from native_inputs import materialize
        materialize(RUN/"model_policies"/incumbent["policy_sha256"]/"policy.py",incumbent["policy"])
    reports=[]
    splits=[args.split]
    if args.track in ("L3","L4-static") and args.split in ("eval","holdout"):
        splits=["eval","holdout"]
    search_cost={k:sum(e["usage"][k] for e in history) if all(e["usage"][k] is not None for e in history)
                 else None for k in TOKEN_KEYS}
    search_seconds=time.monotonic()-started+restored_seconds
    for split in splits:
        begin=time.monotonic()
        rows=evaluate(args.track,split,incumbent["policy"] if incumbent else "")
        cost={k:sum(e["report"]["cost"][k] for e in history)+sum(r.get(k,0) or 0 for r in rows)
              for k in ("compile_calls","sim_calls","vivado_calls")}
        cost.update({k:search_cost[k] for k in COST if k in search_cost},wall_seconds=search_seconds+time.monotonic()-begin)
        r=report(args.track,split,"model_policy",rows,refs(args.track,split,args.budget),cost)
        r.update(seed=seed,feedback=args.feedback,budget=args.budget,provider=args.provider,model=args.model,
                 reasoning_effort=args.reasoning_effort,selected_policy_sha256=incumbent["policy_sha256"] if incumbent else None)
        reports.append(r)
    return dict(reports=reports,dev_trajectory=history,search_tokens=search_cost,search_seconds=search_seconds,
                wall_seconds=time.monotonic()-started,restored_seconds=restored_seconds)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest="command",required=True)
    sub.add_parser("list-tracks",help="列出轨道、策略接口与运行条件")
    sub.add_parser("audit-anonymization",help="执行全量匿名与 Null-Agent 断言")
    e=sub.add_parser("eval-policy",help="沙箱评测跨程序策略，输出 v1 JSON 与 Markdown")
    e.add_argument("--track",choices=list(TRACKS),required=True)
    src=e.add_mutually_exclusive_group(required=True)
    src.add_argument("--policy",type=Path)
    src.add_argument("--provider",choices=("agy","codex","claude"))
    e.add_argument("--physical",action="store_true",help="追加同网表 100 MHz 布线回执的部署归因")
    e.add_argument("--model")
    e.add_argument("--reasoning-effort",choices=("low","medium","high"),default="medium")
    e.add_argument("--timeout",type=int,default=180)
    e.add_argument("--feedback",choices=MODES,default="fixed_diagnostics")
    e.add_argument("--budget",type=int,default=1)
    e.add_argument("--seeds",type=int,nargs="+",default=[11])
    e.add_argument("--split",choices=("demo","dev","eval","holdout"),required=True)
    e.add_argument("--output",type=Path,default=Path("attribution_report.json"))
    b=sub.add_parser("run-baselines",help="按固定预算复现基线并生成归因汇总")
    b.add_argument("--live-dynamic",action="store_true",help="用原生 MLIR/XSim 后端与本地哈希缓存重新搜索动态轨")
    b.add_argument("--output-dir",type=Path,default=RUN/"release")
    args=parser.parse_args()
    if args.command=="list-tracks":
        print("Light-weight HLS Backend\n开源免 License：L1–L3、L4-static 编译、资源门控和 Icarus 四态验证。")
        print("L4-dynamic 公布的 XSim 逐字回执可免 License 重放；新 RTL 实测需要 XSim。Vivado OOC 物理扩展使用同 RTL 的 100 MHz 签核。")
        for k in TRACKS:
            print(k,CONTRACT[k])
        return
    disk()
    if args.command=="audit-anonymization":
        result=audit()
        save(RUN/"audit.json",result)
        print(json.dumps(result,ensure_ascii=False))
    elif args.command=="run-baselines":
        from release import reproduce
        reproduce(args.output_dir,args.live_dynamic)
    else:
        cases(args.track,args.split)
        if args.budget<1 or len(set(args.seeds))!=len(args.seeds):
            parser.error("预算必须为正，种子不可重复")
        if args.policy:
            if args.policy.stat().st_size>65536:
                parser.error("策略超过 64 KiB")
            source=args.policy.read_text()
            start=time.monotonic()
            rows=evaluate(args.track,args.split,source)
            result=report(args.track,args.split,"custom",rows,refs(args.track,args.split),
                          cost={"wall_seconds":time.monotonic()-start})
            result["policy_sha256"]=hashlib.sha256(source.encode()).hexdigest()
            reports=[result]
        else:
            reports=[]
            for seed in args.seeds:
                run=model_eval(args,seed)
                for r in run["reports"]:
                    reports.append(dict(r,dev_trajectory=run["dev_trajectory"],search_tokens=run["search_tokens"]))
            result=reports[0] if len(reports)==1 else {"schema_version":"v1","reports":reports}
        if args.physical:
            if args.track not in ("L4-static","L4-dynamic"):
                parser.error("物理扩展适用于 L4-static 和 L4-dynamic")
            from summary import physical_report
            for r in reports:
                r["physical_extension"]=physical_report(r)
        save(args.output,result)
        summary=table(reports)
        args.output.with_suffix(".md").write_text(summary+"\n")
        print(summary)


if __name__=="__main__":
    try:
        main()
    except (ValueError,RuntimeError,FileNotFoundError) as exc:
        # Private backend paths and native diagnostics stay in the run directory.
        from registry import assert_clean
        try:
            message=assert_clean(str(exc))
        except ValueError:
            message="后端输入不可用或验证失败，请检查冻结资产与本地工具链。"
        sys.exit(message)

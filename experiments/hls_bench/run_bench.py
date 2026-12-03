#!/usr/bin/env python3
"""匿名跨程序策略评测台 · Light-weight HLS Backend"""
import argparse
import hashlib
import json
import sys
import time
from pathlib import Path

sys.dont_write_bytecode=True
from attribution import COST, report, selection_key, table
from model_adapters import MODES, QUERIES, call, feedback
from policies import evaluate
from registry import ENTRIES, HERE, RUN, TRACKS, assert_clean, cases, disk, graph, read, save
from summary import controls
from tests_anonymization import audit

PUBLISHED=HERE/"wp2b_baselines_20261203.json"
CONTRACT={
    "L1":"schedule(graph) -> list of integer starts in node order. nodes=[index,kind], edges=[u,v], delay and resource map kinds.",
    "L2":"schedule(graph) -> list of integer starts, or priority(op) -> finite score. Nodes have latency, opcode, resources and native_start.",
    "L3":"select_loops(graph) -> {'loop_ids':[up to 3 distinct indices]} or {'weights':[5 integers in -64..64]}. loops have id and features in source order.",
    "L4-static":"select_chaining(graph) -> {'combinational_ids':[node ids], optional 'exit_budget_ns':number} or {'params':[percent,bool,fanout]}.",
    "L4-dynamic":"place_buffers(graph) -> list of {'channel_id':index,'type':'oehb'|'tehb'|'fifo','slots':integer}.",
}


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
    best_code=None
    best_score=None
    best_feedback=None
    costs=dict.fromkeys(COST,0)
    started=time.monotonic()
    usage_missing=set()
    for step in range(args.budget):
        prompt=dict(contract=CONTRACT[args.track],example_fields=shape,
                    instruction="Return JSON with a policy string of Python functions. No imports, files, instance identifiers or external tools.",
                    objective="Maximize valid_count, then minimize score (deployed cycle ratio). Exact ties keep the incumbent.",
                    incumbent=best_code,dev_feedback=best_feedback)
        if args.feedback=="active_query":
            prompt["query_options"]=list(QUERIES)
            prompt["query_instruction"]="Include one query name with your proposal for its diagnostic."
        # Source is untrusted output. Only reusable policy code enters future prompts.
        reply,receipt=call(args.provider,args.model,assert_clean(prompt))
        src=reply.get("policy","") if isinstance(reply,dict) else ""
        rows=evaluate(args.track,"dev",src if isinstance(src,str) else "")
        r=report(args.track,"dev","proposal",rows)
        query=reply.get("query") if isinstance(reply,dict) else None
        view=feedback(r,args.feedback,query if query in QUERIES else None)
        step_info={"candidate":step+1,"usage":receipt,"dev":view}
        ok=any(row["gates"][0] for row in rows)
        if ok:
            from policies import check_policy
            entry="priority" if args.track=="L2" and "def schedule(" not in src else ENTRIES[args.track]
            check_policy(src,entry)
            step_info["policy_sha256"]=hashlib.sha256(src.encode()).hexdigest()
            key=selection_key(r)
            if best_score is None or key<best_score:
                best_score,best_code=key,src
        # The next request gets the last candidate's feedback and its identity,
        # as well as the incumbent, even when a proposal was rejected.
        best_feedback=dict(previous_candidate=step_info.get("policy_sha256"),result=view)
        history.append(step_info)
        for k in ("input_tokens","output_tokens","reasoning_tokens"):
            if receipt[k] is None:
                usage_missing.add(k)
            else:
                costs[k]+=receipt[k]
        for k in ("compile_calls","sim_calls","vivado_calls"):
            costs[k]+=r["cost"][k]
    for k in usage_missing:
        costs[k]=None
    rows=evaluate(args.track,args.split,best_code or "")
    for k in ("compile_calls","sim_calls","vivado_calls"):
        costs[k]+=sum(r.get(k,0) or 0 for r in rows)
    costs["wall_seconds"]=time.monotonic()-started
    if best_code:
        policy_hash=hashlib.sha256(best_code.encode()).hexdigest()
        folder=RUN/"model_policies"/policy_hash
        folder.mkdir(parents=True,exist_ok=True)
        (folder/"policy.py").write_text(best_code)
    r=report(args.track,args.split,"model_policy",rows,refs(args.track,args.split,args.budget),costs)
    r.update(seed=seed,feedback=args.feedback,budget=args.budget,provider=args.provider,model=args.model,
             dev_trajectory=history,selected_policy_sha256=hashlib.sha256(best_code.encode()).hexdigest() if best_code else None)
    return r


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    sub=parser.add_subparsers(dest="command",required=True)
    sub.add_parser("list-tracks",help="列出轨道、策略接口与运行条件")
    sub.add_parser("audit-anonymization",help="执行全量匿名与 Null-Agent 断言")
    e=sub.add_parser("eval-policy",help="沙箱评测跨程序策略，输出 v1 JSON 与 Markdown")
    e.add_argument("--track",choices=list(TRACKS),required=True)
    src=e.add_mutually_exclusive_group(required=True)
    src.add_argument("--policy",type=Path)
    src.add_argument("--provider",choices=("claude","codex"))
    e.add_argument("--physical",action="store_true",help="追加同网表 100 MHz 布线回执的部署归因")
    e.add_argument("--model")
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
            reports=[model_eval(args,seed) for seed in args.seeds]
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

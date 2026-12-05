#!/usr/bin/env python3
"""运行六模型评测的 Gemini R1 增量，冒烟与正式矩阵使用独立检查点。"""
import argparse
import fcntl
import itertools
import os
import traceback
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from types import SimpleNamespace

os.environ["HLS_BENCH_PHASE"]="3"
from registry import PHASE3, TRACKS, disk, read, save
from model_adapters import TOKEN_KEYS
from run_bench import model_eval
from tests_anonymization import audit

MODELS={"gpt-6.2-astra":"codex","gpt-6.2-sol":"codex","gpt-5.6-sol":"codex",
        "gemini-4-neon-low":"agy","gemini-4-hydrogen-low":"agy","gemini-4-carbon-low":"agy"}
SEEDS=(11,22,33)


def utc():
    return datetime.now(timezone.utc).isoformat()


def cells(smoke=False):
    if smoke:
        for model in MODELS:
            yield model,"L1","fixed_diagnostics",11,1
        return
    tracks=list(TRACKS)
    for seed in SEEDS:
        for turn in range(len(tracks)):
            for index,model in enumerate(MODELS):
                yield model,tracks[(turn+index)%len(tracks)],"fixed_diagnostics",seed,4
    for seed,track,mode,model in itertools.product(SEEDS,("L2","L4-dynamic"),("outcome_only","active_query"),MODELS):
        yield model,track,mode,seed,4


def checkpoint(cell):
    return PHASE3/"checkpoints"/("-".join(map(str,cell))+".json")


def archive_unadmitted_steps(path):
    """保留旧版调度器将账户配额拒绝写为提案的原始回执，并从第一份被拒请求恢复。"""
    steps=path.with_suffix(".steps")
    responses=sorted(steps.glob("*-response.json"))
    rejected=[]
    for f in responses:
        usage=read(f)["receipt"]
        if usage["status"]=="rate_limited":
            from model_adapters import quota_reset_time
            for attempt in usage["attempts"]:
                event=read(PHASE3/"provider_attempts"/(attempt["attempt_id"]+".json"))
                if attempt["status"]!="rate_limited" or not quota_reset_time(event["stderr"]+" "+event["stdout"],0):
                    break
            else:
                rejected.append(f)
    if not rejected:
        return
    first=int(rejected[0].name.split("-")[0])
    if any(f not in rejected for f in responses if int(f.name.split("-")[0])>=first):
        raise ValueError("配额拒绝后含已生成提案，需核对 Prompt 依赖")
    archive=PHASE3/"r1_quota_interruption"
    dest=archive/steps.name
    dest.mkdir(parents=True,exist_ok=True)
    if path.exists():
        os.replace(path,archive/path.name)
    for f in sorted(steps.glob("*.json"),reverse=True):
        if int(f.name.split("-")[0])>=first:
            os.replace(f,dest/f.name)


def run_cell(cell):
    model,track,mode,seed,budget=cell
    path=checkpoint(cell)
    if MODELS[model]!="agy":
        raise RuntimeError("R1 仅允许新增 Gemini 请求")
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        archive_unadmitted_steps(path)
        if path.exists():
            old=read(path)
            if old["status"]!="runner_error":
                return old["status"]
            failures=PHASE3/"runner_failures"
            failures.mkdir(exist_ok=True)
            save(failures/(path.stem+"-"+old["started"].replace(":","")+".json"),old)
        disk()
        args=SimpleNamespace(track=track,split="eval",feedback=mode,budget=budget,provider=MODELS[model],
                             model=model,smoke_minimal=False,timeout=180,reasoning_effort="low",checkpoint_dir=path.with_suffix(".steps"))
        started=utc()
        try:
            result=model_eval(args,seed)
            status="measured"
        except Exception:
            status="runner_error"
            result={"traceback":traceback.format_exc()}
        save(path,dict(cell=cell,started=started,finished=utc(),status=status,**result))
        return status


def smoke_gate():
    rows=[]
    for cell in cells(True):
        path=checkpoint(cell)
        reasons=[]
        if MODELS[cell[0]]=="codex":
            path=path.with_name(path.stem+"-minimal.json")
        if not path.exists() or read(path)["status"]!="measured":
            reasons.append("missing_smoke_report")
        else:
            data=read(path)
            first=data["dev_trajectory"][0]
            receipt=first["usage"]
            if receipt["status"]!="ok":
                reasons.append(receipt["status"])
            if MODELS[cell[0]]=="agy" and (receipt["num_turns"]!=1 or receipt["tool_turn_detected"] or
                    any(a["status"]=="timeout" or a.get("exit_code")==-9 or a["timeout_seconds"]!=180 for a in receipt["attempts"])):
                reasons.append("invalid_smoke_turn_or_deadline")
            if any(receipt.get(k) is None for k in TOKEN_KEYS):
                reasons.append("incomplete_usage")
            if not first["accepted"] or not data["reports"][0]["valid_count"]:
                reasons.append("no_valid_policy")
        rows.append(dict(model=cell[0],passed=not reasons,reasons=reasons))
    return dict(models=rows,passed=all(r["passed"] for r in rows))


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stage",choices=("smoke","matrix","all"),default="all")
    parser.add_argument("--jobs",type=int,choices=range(1,5),default=4)
    args=parser.parse_args()
    from phase3_r1_audit import freeze_first_release, index_legacy_xsim
    freeze_first_release()
    disk()
    (PHASE3/"checkpoints").mkdir(exist_ok=True)
    for cell in cells():
        if MODELS[cell[0]]=="codex" and (not checkpoint(cell).is_file() or read(checkpoint(cell))["status"]!="measured"):
            raise SystemExit(f"缺少需复用的 GPT 检查点 {cell}")
    result=audit()
    save(PHASE3/"audit.json",result)
    if not result["passed"] or result["leaks"]:
        raise SystemExit("匿名审计未通过")
    for smoke in (True,False):
        if (smoke and args.stage=="matrix") or (not smoke and args.stage=="smoke"):
            continue
        if not smoke:
            if not smoke_gate()["passed"]:
                raise SystemExit("R1 冒烟门禁未通过")
            index_legacy_xsim()
        with ProcessPoolExecutor(args.jobs) as pool:
            futures={pool.submit(run_cell,cell):cell for cell in cells(smoke) if MODELS[cell[0]]=="agy"}
            for future in as_completed(futures):
                print(utc(),*futures[future],future.result(),flush=True)
        if not smoke:
            failures=[c for c in cells() if read(checkpoint(c))["status"]!="measured"]
            if failures:
                raise SystemExit(f"{len(failures)} 条轨迹含编排错误，详见原子检查点")
        if smoke:
            gate=smoke_gate()
            save(PHASE3/"r1_smoke_gate.json",gate)
            if not gate["passed"]:
                raise SystemExit("R1 冒烟门禁未通过")


if __name__=="__main__":
    main()

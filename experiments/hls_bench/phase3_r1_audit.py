"""R1 只读对照、推理成本分母与 L2 实际排程分类。"""
import fcntl
import gzip
import hashlib
import json
import re
import shutil
from collections import Counter
from functools import lru_cache
from statistics import median

from registry import HERE, LEGACY_RUN, PHASE3, graph, read, save

HISTORICAL=("gemini-4-neon-medium","gemini-4-carbon-medium")
BASELINE=PHASE3/"r1_baseline"
MATRIX="phase3_model_matrix_20261203.json"


def freeze_first_release():
    """在任何 R1 推理或路由启动前锁定原始发布和缓存内容。"""
    if (BASELINE/"reuse_sha256.json").is_file():
        return
    published=read(HERE/MATRIX)
    if published["measured_cells"]!=135 or not set(HISTORICAL)<=published["models"].keys():
        raise ValueError("需要首轮实测发布作为 R1 的复用基准")
    archive=HERE/published["detail_archive"]["path"]
    if hashlib.sha256(archive.read_bytes()).hexdigest()!=published["detail_archive"]["sha256"]:
        raise ValueError("首轮归档摘要不匹配")
    BASELINE.mkdir(exist_ok=True)
    for path in (HERE/MATRIX,archive,PHASE3/"ooc_plan.json",PHASE3/"smoke_gate.json"):
        shutil.copy2(path,BASELINE/path.name)
    patterns=("checkpoints/*.json","provider_attempts/*.json","ooc/*/*/result.json",
              "eval_cache/*/*/*.json","dynamic/*/*/comparison.json")
    save(BASELINE/"reuse_sha256.json",{str(p.relative_to(PHASE3)):hashlib.sha256(p.read_bytes()).hexdigest()
                                     for pattern in patterns for p in PHASE3.glob(pattern)})


def index_legacy_xsim():
    """跨决策命中相同 RTL 时，复用同一测试台和向量的已通过回执。"""
    from dynamic import public
    signatures={}
    for old in sorted((LEGACY_RUN/"dynamic").glob("*/cache.json")):
        directory=PHASE3/"dynamic"/old.parent.name
        if not (directory/"cache.json").is_file():
            continue
        with (directory/"cache.lock").open("a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            cache=read(directory/"cache.json")
            known={(v.get("tb_sha256"),v.get("expected_sha256")) for v in cache["rtl"].values()}
            added=False
            for path in sorted(old.parent.glob("*/comparison.json")):
                v=read(path)
                if ((v.get("tb_sha256"),v.get("expected_sha256")) not in known or
                    (v["backend"],v["cycle_limit"],v["sim_wall_limit_s"],v["status"])!=("xsim",500000,240,"passed") or
                    v["rtl_sha256"]!=path.parent.name or v["checked_words"]!=v["matched_words"] or v["non_zero_output_words"]<=0):
                    continue
                signatures[str(path.relative_to(LEGACY_RUN))]=hashlib.sha256(path.read_bytes()).hexdigest()
                if v["rtl_sha256"] not in cache["rtl"]:
                    cache["rtl"][v["rtl_sha256"]]=public(v)
                    added=True
            if added:
                save(directory/"cache.json",cache)
    save(PHASE3/"r1_legacy_xsim.json",signatures)


def reuse_evidence():
    manifest=read(BASELINE/"reuse_sha256.json")
    counts=Counter()
    for name,expected in manifest.items():
        path=PHASE3/name
        if hashlib.sha256(path.read_bytes()).hexdigest()!=expected:
            raise ValueError("复用内容发生变化 "+name)
        prefix=name.split("/")[0]
        counts[prefix]+=1
        if prefix=="checkpoints" and path.name.startswith("gpt-") and path.name.endswith("-4.json"):
            counts["gpt_formal_checkpoints"]+=1
        if name.startswith("eval_cache/L2/"):
            counts["L2_cache"]+=1
    added=set(p.name for p in (PHASE3/"provider_attempts").glob("*.json")
              if "provider_attempts/"+p.name not in manifest)
    for name in added:
        flags=read(PHASE3/"provider_attempts"/name)["flags"]
        if not re.fullmatch(r"gemini-4-(neon|hydrogen|carbon)-low",flags[flags.index("--model")+1]):
            raise ValueError("R1 出现未授权的模型请求")
    legacy_file=PHASE3/"r1_legacy_xsim.json"
    legacy=read(legacy_file) if legacy_file.is_file() else {}
    for name,digest in legacy.items():
        if hashlib.sha256((LEGACY_RUN/name).read_bytes()).hexdigest()!=digest:
            raise ValueError("WP-2B XSim 回执变化")
    current={"dynamic/"+str(f.relative_to(PHASE3/"dynamic")) for f in (PHASE3/"dynamic").glob("*/*/comparison.json")}
    fresh=current-manifest.keys()
    if fresh&legacy.keys():
        raise ValueError("重复运行历史已测 XSim 网表")
    return dict(counts,r1_provider_attempts=len(added),new_gpt_calls=0,
                wp2b_xsim_indexed=len(legacy),new_xsim_receipts=len(fresh))


def first_release():
    main=read(BASELINE/MATRIX)
    link=main["detail_archive"]
    path=BASELINE/link["path"]
    if hashlib.sha256(path.read_bytes()).hexdigest()!=link["sha256"]:
        raise ValueError("首轮明细校验失败")
    with gzip.open(path,"rt") as f:
        return main,json.load(f)


def effort_stats(receipts,logs=True):
    ok=[r for r in receipts if r["status"]=="ok"]
    killed=[r for r in receipts if r["status"]=="timeout" and r.get("exit_code")==-9]
    def middle(rows,key):
        values=[r[key] for r in rows if r.get(key) is not None]
        return median(values) if values else None
    result=dict(attempts=len(receipts),ok=len(ok),status=dict(Counter(r["status"] for r in receipts)),
                killed=len(killed),timeout=sum(r["status"]=="timeout" for r in receipts),
                known_reasoning_ok=sum(r.get("reasoning_tokens") is not None for r in ok),
                median_ok_reasoning_tokens=middle(ok,"reasoning_tokens"),median_ok_wall_s=middle(ok,"wall_seconds"),
                median_all_wall_s=middle(receipts,"wall_seconds"))
    if logs:
        sse=0
        for r in killed:
            p=PHASE3/"provider_logs"/(r["attempt_id"]+".log")
            if p.is_file():
                last=p.read_text(errors="replace").rstrip().splitlines()[-1].lower()
                sse+=int("sse" in last and "stream" in last)
        result["killed_last_log_sse_stream"]=sse
    return result


def effort_by_model(runs):
    by_model={}
    for run in runs:
        bucket=by_model.setdefault(run["cell"][0],[])
        bucket.extend(a for t in run["dev_trajectory"] for a in t["usage"]["attempts"])
    return {m:effort_stats(rows) for m,rows in by_model.items()}


def truncation_by_track(runs):
    result={}
    for run in runs:
        model,track=run["cell"][:2]
        row=result.setdefault((model,track),Counter())
        row["trajectories"]+=1
        row["no_winner"]+=int(run["dev_trajectory"][-1]["prefix_winner"] is None)
        for t in run["dev_trajectory"]:
            row["proposals"]+=1
            row["timeout"]+=int(t["usage"]["status"]=="timeout")
    return [dict(model=m,track=t,**counts) for (m,t),counts in result.items()]


@lru_cache(None)
def native_schedule_hash(ident):
    from policies import decision_digest
    return decision_digest([node["native_start"] for node in graph("L2",ident)["nodes"]])


def schedule_kind(rows):
    observed=[r for r in rows if r.get("decision_sha256")]
    if any(r["decision_sha256"]!=native_schedule_hash(r["id"]) for r in observed):
        return "changed"
    if len(observed)==len(rows) and observed:
        return "native"
    return "incomplete"


def l2_behavior(group):
    proposals=Counter()
    winners=Counter()
    for run,rep in group:
        winners[schedule_kind(rep["rows"])]+=1
        proposals.update(schedule_kind(t["report"]["rows"]) for t in run["dev_trajectory"])
    return dict(dev_proposals=dict(proposals),frozen_seeds=dict(winners))

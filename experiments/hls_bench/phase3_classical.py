"""补测 WP-2B 未发布的排程轨道经典搜索，所有参数在 dev 上冻结。"""
import fcntl
import hashlib
import heapq
import itertools
import os
import random
import sys
import time
from collections import Counter, deque
from pathlib import Path

os.environ["HLS_BENCH_PHASE"]="3"
from attribution import deployment_score, report, selection_key
from classical_baselines import propose
from measurements import normalize
from policies import decision_digest, measure
from registry import PHASE3, ROOT, cases, disk, graph, read, save

FOLDER=PHASE3/"classical_scheduling"
GRID=list(itertools.product(range(-2,3),repeat=4))
FEATURES={"L1":["tail","fanout","latency","fanin"],
          "L2":["tail","fanout","latency","downstream_requests"]}


def schedule_dag(g,weights):
    kinds=dict(g["nodes"])
    successors=[[] for _ in kinds]
    degree=[0 for _ in kinds]
    for i,j in g["edges"]:
        successors[i].append(j)
        degree[j]+=1
    remaining=degree.copy()
    queue=deque(i for i in kinds if degree[i]==0)
    order=[]
    while queue:
        i=queue.popleft()
        order.append(i)
        for j in successors[i]:
            remaining[j]-=1
            if remaining[j]==0:
                queue.append(j)
    if len(order)!=len(kinds):
        raise ValueError("cyclic scheduling graph")
    tail=[0 for _ in kinds]
    priority=[0 for _ in kinds]
    for i in reversed(order):
        latency=g["delay"][kinds[i]]
        tail[i]=latency+max((tail[j] for j in successors[i]),default=0)
        features=(tail[i],len(successors[i]),latency,degree[i])
        priority[i]=-sum(w*x for w,x in zip(weights,features))
    ready={k:[] for k in g["resource"]}
    for i in kinds:
        if degree[i]==0:
            heapq.heappush(ready[kinds[i]],(priority[i],i))
    busy=[]
    occupied=Counter()
    starts=[None for _ in kinds]
    cycle=0
    while True:
        while busy and busy[0][0]==cycle:
            _,i=heapq.heappop(busy)
            occupied[kinds[i]]-=1
            for j in successors[i]:
                degree[j]-=1
                if degree[j]==0:
                    heapq.heappush(ready[kinds[j]],(priority[j],j))
        for kind,queue in ready.items():
            while queue and occupied[kind]<g["resource"][kind]:
                _,i=heapq.heappop(queue)
                starts[i]=cycle
                occupied[kind]+=1
                heapq.heappush(busy,(cycle+g["delay"][kind],i))
        if not busy:
            return starts
        cycle=busy[0][0]


def evaluate(track,split,weights):
    if track=="L2":
        module_dir=str(ROOT/"experiments/operator_scheduling")
        if module_dir not in sys.path:
            sys.path.insert(0,module_dir)
        from flow_schedule import list_schedule
    rows=[]
    for ident in cases(track,split):
        started=time.monotonic()
        g=graph(track,ident)
        if track=="L1":
            decision=schedule_dag(g,weights)
        else:
            decision=list_schedule(g,lambda op:sum(w*op[k] for w,k in zip(weights,FEATURES[track])))
        measured=measure(track,ident,g,decision)
        rows.append(normalize(track,ident,dict(measured,decision_sha256=decision_digest(decision),
                                               wall_seconds=time.monotonic()-started)))
    return rows


def run_search(track):
    """Save all dev winners before the first evaluation on held-out programs."""
    if track not in FEATURES:
        raise ValueError("unknown classical scheduling track")
    FOLDER.mkdir(exist_ok=True,parents=True)
    source_sha=hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    registers=dict(track=track,features=FEATURES[track],weight_values=list(range(-2,3)),
                   budgets=[4,16],seeds=[11,22,33],source_sha256=source_sha)
    registers["sampler_sha256"]=hashlib.sha256(Path(__file__).with_name("classical_baselines.py").read_bytes()).hexdigest()
    if track=="L2":
        registers["scheduler_sha256"]=hashlib.sha256((ROOT/"experiments/operator_scheduling/flow_schedule.py").read_bytes()).hexdigest()
    with (FOLDER/(track+".lock")).open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        protocol=FOLDER/(track+"-protocol.json")
        if protocol.exists() and read(protocol)!=registers:
            raise ValueError("scheduling control protocol changed during measured search")
        save(protocol,registers)
        disk()
        for seed,method in itertools.product(registers["seeds"],("random","evolutionary")):
            path=FOLDER/f"{track}-{method}-{seed}-dev.json"
            if path.exists():
                continue
            proposals=[]
            winners={}
            rng=random.Random(seed)
            visited=set()
            incumbent=best_key=None
            for step in range(1,17):
                parent=incumbent if method=="evolutionary" else None
                params=propose(rng,None,GRID,parent,visited)
                visited.add(params)
                rows=evaluate(track,"dev",params)
                score=deployment_score(rows)
                proposals.append(dict(step=step,weights=params,rows=rows,**score))
                if best_key is None or selection_key(score)<best_key:
                    best_key=selection_key(score)
                    incumbent=params
                    best_step=step
                if step in registers["budgets"]:
                    winners[str(step)]=best_step
            save(path,dict(seed=seed,method=method,proposals=proposals,winners=winners))
        output=FOLDER/(track+"-reports.json")
        if not output.exists():
            records=[]
            for path in sorted(FOLDER.glob(track+"-*-dev.json")):
                trace=read(path)
                for b,step in trace["winners"].items():
                    win=trace["proposals"][step-1]
                    for split in ("dev","eval"):
                        rows=win["rows"] if split=="dev" else evaluate(track,"eval",win["weights"])
                        rec=report(track,split,trace["method"],rows)
                        rec.update(seed=trace["seed"],space=track+"_priority",budget=int(b),
                                   selected_step=step,weights=win["weights"])
                        records.append(rec)
            save(output,records)
    return read(output)


if __name__=="__main__":
    for track in FEATURES:
        print(track,len(run_search(track)),flush=True)

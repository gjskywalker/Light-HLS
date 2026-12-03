"""Prefix-budget random search and elitist (1+1) evolution."""
import random
import time
from concurrent.futures import ThreadPoolExecutor

from attribution import deployment_score, selection_key
from measurements import normalize
from registry import RUN, load, save

SEEDS = (11, 22, 33, 44, 55)
BUDGETS = (1, 2, 4, 8, 16)


def propose(rng, domains, grid, parent, visited):
    if grid:
        available = [v for v in grid if v not in visited]
        if parent is not None:
            # One coordinate mutation. If the neighborhood is exhausted, restart.
            neighbors = [v for v in available if sum(x != y for x, y in zip(v, parent)) == 1]
            available = neighbors or available
        return rng.choice(available)
    while True:
        if parent is None:
            v = tuple(rng.choice(domain) for domain in domains)
        else:
            i = rng.randrange(len(domains))
            v = tuple(rng.choice(domains[i]) if j == i else x for j, x in enumerate(parent))
        if v not in visited:
            return v


def search(space, run, domains=None, grid=None, optimum=None, checkpoint_dir=RUN):
    dynamic = space == "dynamic"
    budgets = BUDGETS[:-1] if dynamic else BUDGETS
    seeds = SEEDS[:3] if dynamic else SEEDS
    traces = []
    for seed in seeds:
        for method in ("random", "evolutionary"):
            rng = random.Random(seed)
            candidates, winners, visited = [], {}, set()
            best, best_score = None, None
            for step in range(1, max(budgets)+1):
                v = propose(rng, domains, grid, best if method == "evolutionary" else None, visited)
                visited.add(v)
                start=time.monotonic()
                rows = run(v, "dev")
                elapsed=time.monotonic()-start
                score = deployment_score(rows)
                candidates.append(dict(params=v, dev_ratio=score["deployed_geomean_ratio"],
                                       valid_count=score["valid_count"], wall_seconds=elapsed, rows=rows))
                if best_score is None or selection_key(score) < selection_key(best_score):
                    best_score, best = score, v
                if step in budgets:
                    winners[step] = dict(params=best, dev_ratio=best_score["deployed_geomean_ratio"],
                                         valid_count=best_score["valid_count"],
                                         dev_optimal=selection_key(best_score)==optimum if optimum is not None else None)
            traces.append(dict(seed=seed, method=method, candidates=candidates, winners=winners))
    save(checkpoint_dir / (space + "_dev_freeze.json"), traces)
    for trace in traces:
        for winner in trace["winners"].values():
            for split in (("eval",) if dynamic else ("eval", "holdout")):
                start=time.monotonic()
                winner[split] = run(tuple(winner["params"]), split)
                winner[split+"_wall_seconds"]=time.monotonic()-start
    save(checkpoint_dir / (space + "_search.json"), traces)
    return traces


def dynamic_search(checkpoint_dir=RUN):
    import dynamic as dyn
    from registry import assert_clean
    from policy_sandbox import infer
    measurements = {}
    def execute(params, split):
        names = load("dynamic")["split"]["holdout" if split == "eval" else "dev"]
        def one(name):
            case = load("wp2a")["dynamic"][name]
            graph = dyn.frontend(name)[1]
            assert_clean(graph)
            decisions = infer(dyn.source_for(params), "place_buffers", graph)
            row = dyn.evaluate(name, decisions)
            return normalize("L4-dynamic",case["program_id"],row)
        key = params, split
        if key in measurements:
            return [dict(r, compile_calls=0, sim_calls=0, wall_seconds=0) for r in measurements[key]]
        with ThreadPoolExecutor(11) as pool:
            measurements[key] = list(pool.map(one, names))
        print("dynamic", split, params, flush=True)
        return measurements[key]
    return search("dynamic", execute, domains=dyn.DOMAINS,checkpoint_dir=checkpoint_dir)


def static_search(space):
    from registry import cases
    from measurements import grid_point, loops
    track = "L3" if space=="loops" else "L4-static"
    def run(params, split):
        rows=[]
        for i in cases(track,split):
            start=time.monotonic()
            raw=loops(i,{"weights":params}) if track=="L3" else grid_point(i,params)
            row=normalize(track,i,raw)
            rows.append(dict(row,wall_seconds=time.monotonic()-start))
        return rows
    if track=="L3":
        return search(space,run,domains=[range(-64,65)]*5)
    full_grid = [tuple(p) for p in load("l4")["grid"]]
    opt = min(selection_key(deployment_score(run(p,"dev"))) for p in full_grid)
    grid = [p for p in full_grid if space=="triples" or p[1:]==(False,0)]
    return search(space,run,grid=grid,optimum=opt)

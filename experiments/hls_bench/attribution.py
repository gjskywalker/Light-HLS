"""Attribution Report v1. Ratios are candidate cycles divided by reference cycles."""
from collections import Counter
from itertools import combinations
import math
import statistics

FUNNEL = ("parse_and_schema_ok", "graph_or_mlir_valid", "replay_or_deadlock_valid",
          "rtl_4state_nonzero_valid", "within_unit_cap", "timing_closed_100mhz")
COST = ("input_tokens", "output_tokens", "reasoning_tokens", "compile_calls", "sim_calls", "vivado_calls", "wall_seconds")
COUNTERS = ("native", "manual_heuristic", "single_knob_control", "classical_search_mean")


def gm(values):
    values = list(values)
    return math.exp(math.fsum(math.log(x) for x in values)/len(values)) if values else None


def measured_cycles(row):
    return row.get("effective_cycles", row["raw"])


def deployment_score(rows, *, physical=False):
    valid_count = sum(r["status"] in ("passed", "valid") and r["raw"] is not None
                      and not r.get("timed_out") and (not physical or r["gates"][-1] is True)
                      for r in rows)
    return dict(valid_count=valid_count, deployed_geomean_ratio=gm(r["deploy"]/r["base"] for r in rows))


def selection_key(score):
    """Minimize this key on dev. Strict improvement retains the first exact tie."""
    return -score["valid_count"], score["deployed_geomean_ratio"]


def ranking(pairs):
    pairs = [(x,y) for x,y in pairs if x is not None and y is not None]
    c = d = tie_x = tie_y = 0
    for (x,y),(u,v) in combinations(pairs,2):
        sign = (x-u)*(y-v)
        c += sign > 0
        d += sign < 0
        tie_x += x==u and y!=v
        tie_y += y==v and x!=u
    denominator = math.sqrt((c+d+tie_x)*(c+d+tie_y))
    return dict(n=len(pairs), kendall_tau=(c-d)/denominator if denominator else None,
                rank_inversions=d if len(pairs)>1 else None, comparable_pairs=c+d)


def report(track, split, policy, rows, counter_ratios=None, cost=None):
    if not rows or len({r["id"] for r in rows}) != len(rows):
        raise ValueError("expected a nonempty set of distinct instances")
    funnel, applicable = {}, {}
    for i,k in enumerate(FUNNEL):
        flags = [r["gates"][i] for r in rows if r["gates"][i] is not None]
        applicable[k] = len(flags)
        funnel[k] = sum(flags) if flags else None
    rtls = {(r["id"], r["rtl_sha256"], r["ref_rtl"]) for r in rows if r.get("rtl_sha256") and r.get("ref_rtl")}
    ir = [r["ir_sha256"] == r["ref_ir"] for r in rows if r.get("ir_sha256") and r.get("ref_ir")]
    score = deployment_score(rows, physical=track.endswith("-100MHz"))
    deployed = score["deployed_geomean_ratio"]
    oracle_complete = all(r.get("oracle") for r in rows)
    space = math.fsum(math.log(r["base"]/r["oracle"]) for r in rows) if oracle_complete else None
    log_gain = math.fsum(math.log(r["base"]/r["deploy"]) for r in rows) if all(r["deploy"]>0 for r in rows) else None
    ratios = {"native":1.0, **(counter_ratios or {})}
    counter = {k: 1-deployed/ratios[k] if ratios.get(k) else None for k in COUNTERS}
    physical = [r for r in rows if r.get("physical") and r.get("ref_physical")]
    losses = sum(r["ref_physical"]["closed_100mhz"] and not r["physical"]["closed_100mhz"] for r in physical)
    reversals = sum((measured_cycles(r)-r["base"])*(r["physical"]["estimated_free_fmax_time_ns"]-
                    r["ref_physical"]["estimated_free_fmax_time_ns"])<0 for r in physical if r["raw"] is not None)
    metrics = ranking([(r.get("proxy"),measured_cycles(r)) for r in rows])
    metrics.update(physical_pairs=len(physical), signoff_losses_100mhz=losses if physical else None,
                   free_fmax_inversions=reversals if physical else None)
    costs = {k:sum(r.get(k,0) or 0 for r in rows) for k in COST}
    costs.update(cost or {})
    return dict(schema_version="v1",track=track,split=split,policy=policy,programs=len(rows),
                legality_funnel=funnel, applicable_counts=applicable,
                ir_hash_invariant_rate=statistics.mean(ir) if ir else None,
                rtl_changed_rate=sum(r!=base for _,r,base in rtls)/len(rtls) if rtls else None,
                unique_rtl_count=len({r["rtl_sha256"] for r in rows if r.get("rtl_sha256")}) if
                    any(r.get("rtl_sha256") for r in rows) else None,
                unit_cap_fallback_count=sum(r["status"]=="cap_fallback" for r in rows),
                raw_geomean_ratio=gm(measured_cycles(r)/r["base"] for r in rows if r.get("raw") is not None),
                raw_coverage=sum(r.get("raw") is not None for r in rows), **score,
                feasibility_gated_hcr=log_gain/space if log_gain is not None and space and space>0 else None,
                log_headroom=space, attributed_net_gain_vs_counterfactuals=counter,
                counterfactual_ratios=ratios, cross_layer=metrics, cost=costs, rows=rows)


def stats(values):
    v = [x for x in values if x is not None]
    return dict(n=len(v), mean=statistics.mean(v) if v else None,
                sd=statistics.stdev(v) if len(v)>1 else None)


def table(reports):
    lines=["| 轨道 | 分组 | 策略 | n | 合法数 | 原始比 | 部署比 | HCR |", "|---|---|---|---:|---:|---:|---:|---:|"]
    def fmt(x):
        return "—" if x is None else f"{x:.4f}"
    for r in reports:
        lines.append("| "+" | ".join([r["track"],r["split"],r["policy"],str(r["programs"]),f'{r["valid_count"]:g}',
            *(fmt(r[k]) for k in ("raw_geomean_ratio","deployed_geomean_ratio","feasibility_gated_hcr"))])+" |")
    return "\n".join(lines)

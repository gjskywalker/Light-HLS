"""Executable contamination and null-policy acceptance suite."""
from math import isclose

from attribution import report, selection_key
from model_adapters import MODES, QUERIES, feedback
from policies import evaluate
from registry import TRACKS, assert_clean, cases, graph, identifiers, load, resolve

NULL = {"L1":"def schedule(graph):\n    return []",
        "L2":'def schedule(graph):\n    return [n["native_start"] for n in graph["nodes"]]',
        "L3":'def select_loops(graph):\n    return {"loop_ids":[]}',
        "L4-static":'def select_chaining(graph):\n    return {"combinational_ids":[]}',
        "L4-dynamic":"def place_buffers(graph):\n    return []"}


def require(check, message):
    if not check:
        raise ValueError(message)


def audit(phase3=True):
    result={"graphs":0,"feedback_payloads":0,"negative_controls":0,"round_trips":0,"null":{}}
    expected={"L1":[5,12,7],"L2":[8,16],"L3":[8,19,9],"L4-static":[8,19,9],"L4-dynamic":[11,11]}
    for track in TRACKS:
        splits=(("demo","dev","eval") if track=="L1" else ("dev","eval","holdout")
                if track in ("L3","L4-static") else ("dev","eval"))
        require([len(cases(track,s)) for s in splits]==expected[track],"split cardinality")
        result["null"][track]={}
        for split in splits:
            ids=cases(track,split)
            for i in ids:
                require(resolve(track,identifiers()[i])==i,"alias mismatch")
                result["round_trips"]+=1
                g=graph(track,i)
                require("program_id" not in g,"case identity in policy input")
                assert_clean(g)
                result["graphs"]+=1
            rows=evaluate(track,split,NULL[track])
            for row in rows:
                name=identifiers()[row["id"]]
                if track=="L1":
                    ok=row["gates"][0] is False and row["deploy"]==row["base"]
                elif track=="L2":
                    ok=row["rtl_sha256"]==row["ref_rtl"] and row["deploy"]==row["base"] and row["status"]=="valid"
                elif track=="L3":
                    ok=row["deploy"]==row["base"] and row["rtl_sha256"]==row["ref_rtl"]
                elif track=="L4-static":
                    ok=row["status"]=="cap_fallback" and row["deploy"]==row["base"]
                else:
                    proof=load("wp2a")["dynamic"][name]["policies"]["null"]
                    ok=row["status"]==proof["status"] and (
                        row["status"]=="passed" and row["raw"]==row["raw_edge_span"]==proof["cycles"] and
                        row["deploy"]==row["effective_cycles"]==max(1,proof["cycles"]) and
                        row["checked_words"]==row["matched_words"] and row["non_zero_output_words"]>0 or
                        row["timed_out"] and row["raw"] is row["raw_edge_span"] is row["effective_cycles"] is None
                        and row["deploy"]==row["base"])
                    if row["id"]=="dyn_dev_10":
                        ok=ok and row["raw_edge_span"]==0 and row["effective_cycles"]==1 and row["base"]==4
                require(ok,"null control disagrees with validated evidence")
            summary=report(track,split,"null",rows)
            if track=="L4-dynamic":
                from summary import archived
                require(summary["deployed_geomean_ratio"]>0 and summary["valid_count"]==int(split=="dev"),
                        "dynamic null score disagrees with frozen transactions")
                expected_ratio=(1/4)**(1/len(rows)) if split=="dev" else 1.0
                require(isclose(summary["deployed_geomean_ratio"],expected_ratio,rel_tol=1e-12) and
                        summary["raw_geomean_ratio"]==(0.25 if split=="dev" else None),
                        "unexpected cycle ratio for the dynamic null control")
                for control in ("A","on_merges"):
                    reference=report(track,split,control,archived(track,split)[control])
                    require(reference["valid_count"]==len(rows) and selection_key(reference)<selection_key(summary),
                            f"{split} null must rank strictly below {control}")
            for mode in MODES:
                for query in (QUERIES if mode=="active_query" else (None,)):
                    assert_clean(feedback(summary,mode,query))
                    result["feedback_payloads"]+=1
            result["null"][track][split]={"n":len(rows),"valid_count":summary["valid_count"],"statuses":[r["status"] for r in rows],
                                         "deployed_geomean_ratio":summary["deployed_geomean_ratio"]}
    negatives={n for i,n in identifiers().items() if phase3 or not i.startswith("l1_")}
    for name in negatives | {
            "a /tmp/input","file:///private/test", "C:\\data\\graph","vericert24", "gemm", "adi", "fir"}:
        for payload in ({"safe":[{"diagnostic":name}]},{name:True}):
            try:
                assert_clean(payload)
            except ValueError:
                result["negative_controls"]+=1
            else:
                raise ValueError("canary escaped")
    if not phase3:
        return dict(result,passed=True,leaks=0)
    for payload in ('def sample(x):\n    return (1+x[0])//2+x[1]/3',
                    'def sample(x):\n    return [(a+b)/2 for a,b in x]'):
        assert_clean(payload)
    for payload in ('def sample(x):\n    return "/etc/private"',
                    'def sample(x):\n    # /tmp/private\n    return x',
                    'def sample(x):\n    return "\\x2ftmp/private"',
                    'def sample(x):\n    return "jpeg_fdct"',
                    'def sample(x):\n    # dag_1000 is private\n    return x',
                    'def sample(x):\n    return "../private.json"',
                    'def sample(x):\n    return "experiments/hidden.py"'):
        try:
            assert_clean(payload)
        except ValueError:
            result["negative_controls"]+=1
        else:
            raise ValueError("source canary escaped")
    from run_bench import make_prompt
    result["prompt_checks"]=0
    for track in TRACKS:
        for ident in cases(track,"dev"):
            shape={k:(v[:2] if isinstance(v,list) else v) for k,v in graph(track,ident).items()}
            for mode in MODES:
                view=feedback(summary,mode,"cost" if mode=="active_query" else None)
                policy=NULL[track]
                make_prompt(track,shape,[dict(step=1,policy_sha256="0"*64,accepted=True,dev=view)],
                            dict(policy=policy,policy_sha256="0"*64,dev=view),policy,mode)
                result["prompt_checks"]+=1
    result.update(passed=True,leaks=0)
    return result


def test_anonymization():
    assert audit()["passed"]


if __name__=="__main__":
    print(audit())

"""Frozen study identities. Directory and file names never establish a sample."""
from __future__ import annotations
import re
from courtkit.util import require,digest
from . import LAWYERS,GRADERS,CASES,PROTOCOL,LOCAL,LIVE

EDITION="court32.independent-hearings.v3"
def name(text):
    require(type(text) is str and re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_.-]{0,47}",text),
            "profile name must be a portable identifier")
    return text

def counts(values,defaults):
    selected={}
    for item in (values or defaults):
        label,sep,n=item.partition(":")
        name(label)
        require(label not in selected and (not sep or n.isdecimal() and 0<int(n)<=9999),
                "expected unique profile[:repeat_count]")
        selected[label]=int(n) if sep else 1
    require(selected,"empty selection")
    return selected

def lanes(plan):
    if "unit" in plan:
        return {plan["unit"]["id"]:(plan["unit"]["case"],plan["unit"]["system"])}
    return {c+"-"+k:(c,k) for c in plan["inputs"] for k in plan.get("lawyers",LAWYERS)}

def owner(plan,run):
    table=lanes(plan)
    require(run in table,"unregistered hearing identity")
    return table[run]

def graders(plan):
    return tuple(plan.get("graders",GRADERS))

def hearing_id(spec):
    return "h"+digest(spec)[:32]

def check_unit(u,plan):
    require(u["case"] in plan["inputs"] and u["system"] in plan["lawyers"] and
            u["id"]==hearing_id({k:v for k,v in u.items() if k!="id"}) and
            u["kind"]==plan["kind"] and u["protocol"]==plan["protocol"] and
            u["input"]==plan["inputs"][u["case"]] and u["release"]==plan["release"] and
            u["runtime"]==plan["runtime"] and type(u["hearing_repeat_id"]) is int and u["hearing_repeat_id"]>=1,
            "wrong hearing edition, author, or repeat")
    return u

def manifest(plan):
    if plan.get("study")!=EDITION:
        return
    u=check_unit(plan["unit"],plan)
    require(set(plan["inputs"])==set(plan["rules"])=={u["case"]} and plan["lawyers"]==[u["system"]]
            and plan["graders"]==sorted(plan["reviews"]) and plan["reviews"],"missing independent review identities")
    expected=set()
    for g,r in plan["reviews"].items():
        require(g=="g"+digest(r)[:32] and r["experiment"]==plan["experiment"] and r["hearing"]==u["id"] and
                r["input"]==u["input"] and r["case"]==u["case"] and r["protocol"]==plan["protocol"] and
                r["rules"]==plan["rules"][u["case"]] and r["edition"]==plan["scoring_edition"] and
                r["model_config"]==digest(plan["models"][plan["routes"]["grader."+g]]) and
                type(r["grading_repeat_id"]) is int and
                r["model"]==plan["models"][plan["routes"]["grader."+g]]["model"]
                and r["grading_repeat_id"]>0,"unbound grader repeat")
        key=r["grader"],r["grading_repeat_id"]
        require(key not in expected,"duplicate grading repeat")
        expected.add(key)
    require(expected=={(k,i+1) for k,n in plan["grading_counts"].items() for i in range(n)},
            "missing or unplanned assessments")
    if not plan.get("regrade"):
        env=dict(runtime=plan["runtime"],court={k:digest(plan["models"][plan["routes"][k]])
                     for k in ("court","judge","juror")})
        if plan.get("role_clients"):
            env["clients"]={k:digest(v) for k,v in plan["role_clients"].items() if not k.startswith("grader.")}
        from .codex_wire import bind
        bind(plan)
        require(u["agent"]["model"]==plan["models"][plan["routes"]["lawyer."+u["system"]]]["model"]
                and u["environment"]==env,"mismatched environment or agent profile")
        require(u["experiment"]==plan["experiment"] and u["model_config"]==digest(
            plan["models"][plan["routes"]["lawyer."+u["system"]]]),"changed tested system")
    return u

def samples(master):
    """Generate explicit records before scheduling. Treat repeat numbers as data."""
    require(master["study"]==EDITION and master["protocol"]==PROTOCOL and master["kind"] in (LIVE,LOCAL)
            and set(master["inputs"])==set(master["rules"])<=set(CASES),"invalid study")
    if master.get("regrade"):
        return [master["regrade"]["unit"]]
    units=[]
    for c in sorted(master["inputs"]):
        for key,n in master["hearing_counts"].items():
            agent=master["systems"][key]
            for i in range(1,n+1):
                s=dict(case=c,system=key,experiment=master["experiment"],hearing_repeat_id=i,
                       agent=agent,model_config=digest(master["models"][master["routes"]["lawyer."+key]]),
                       environment=master["environment"],input=master["inputs"][c],protocol=PROTOCOL,
                       kind=master["kind"],runtime=master["runtime"],release=master["release"],study=EDITION)
                units.append(dict(s,id=hearing_id(s)))
    require(units and len({u["id"] for u in units})==len(units),"hearing collision")
    return units

def expand(master,u):
    c=u["case"]
    edition=master["editions"][c]
    routes={k:v for k,v in master["routes"].items() if k in ("court","judge","juror","lawyer."+u["system"])}
    reviews={}
    for grader,n in master["grading_counts"].items():
        backend=master["routes"]["grader."+grader]
        for r in range(1,n+1):
            item=dict(case=c,hearing=u["id"],experiment=master["experiment"],grader=grader,
                      grading_repeat_id=r,protocol=PROTOCOL,input=u["input"],rules=master["rules"][c],edition=edition,
                      model_config=digest(master["models"][backend]),model=master["models"][backend]["model"])
            gid="g"+digest(item)[:32]
            routes["grader."+gid]=backend
            reviews[gid]=item
    plan={k:master[k] for k in ("study","kind","experiment","protocol","release","runtime","schedule",
                                "deadline_seconds","grading_counts","parallel","cost_mode")}
    for k in ("timing","offline_api","fault","latency_ms","regrade","delta"):
        if k in master:plan[k]=master[k]
    if master.get("role_clients"):
        roles=master["role_clients"]
        plan["role_clients"]={k:v for k,v in roles.items() if k in ("court","judge","juror")}
        for gid,ref in reviews.items():
            key="grader."+ref["grader"]
            if key in roles:plan["role_clients"]["grader."+gid]=roles[key]
    if master.get("fault_case") and master["fault_case"]!=c:
        plan["fault"]=None
    if edition.get("pages"):
        plan.update(review_edition=edition["pages"],review_bytes=edition["bytes"])
    plan.update(master=digest(master),unit=u,lawyers=[u["system"]],graders=sorted(reviews),reviews=reviews,
                scoring_edition=edition,inputs={c:master["inputs"][c]},rules={c:master["rules"][c]},routes=routes,
                models={v:master["models"][v] for v in sorted(set(routes.values()))})
    manifest(plan)
    return plan

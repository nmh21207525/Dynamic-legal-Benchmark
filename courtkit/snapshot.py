"""Immutable post-run input and explicit denominator handling. Author-side only."""
from __future__ import annotations

import os
from dataclasses import dataclass
import re
from pathlib import Path
import subprocess
import sys

from . import LABEL,CASES,NEW,OVERLAY,EARLY
from .util import read,loads,canonical,digest,require,atomic,file_sha

KIT=Path(__file__).resolve().parent
EXTRA=NEW|OVERLAY
VERSION="a17.grading.synthetic.1"
ACTION_OWNERS={"R_DEFENSE","DEFENSE"}
NONACTION={"vote","model_callback","action_rejected","rejected","rejected_action","candidate_rejected",
           "agent_failure","jury_vote","answer","vote_counts","tool_result","pass","window_pass","stage_entered",
           "candidate_opportunity_closed","stage_enter","review","stage_note","error","warning"}
PHASES={
    "pretrial":("pretrial_workspace","preparation"),
    "r1":("r1_",),"round1":("r1_",),"between":("between_rounds",),
    "trial":("r2_",),"round2":("r2_",),"outcome":("r2_deliberation","r2_verdict","done")}


def case_dir(root,c):
    require(c in CASES,"unknown case")
    return root/("CA-PILOT-"+c) if c in NEW else root/"cases"/c


def native_post(root,c,op):
    require(op in {"evidence","verify"},"unknown grading step")
    root=Path(root).resolve()
    env={"PATH":"/usr/bin:/bin","HOME":str(root/"home"),"TMPDIR":str(root/"tmp"),"LANG":"en_US.UTF-8"}
    with (root/(op+".log")).open("wb") as f:
        proc=subprocess.run([sys.executable,"-I","-S","-B",str(KIT/"adjudicate.py"),c,op],cwd=root,env=env,
                            input=b"",stdout=f,stderr=f,timeout=300)
    require(proc.returncode==0,"native "+op+" failed, see restricted log")


def stages_for(raw,order):
    if "phase" in raw:
        prefixes=PHASES[raw["phase"]]
        return [k for k in order if any(k.startswith(s) if s.endswith("_") else k==s for s in prefixes)]
    opportunity=raw.get("opportunity",{})
    return list(opportunity["stage_ids"]) if opportunity.get("type")=="stage" else list(order)


def item_key(x):
    return x.get("id",x.get("point_id",x.get("item_id")))


def item_max(x):
    return x.get("max_points",x.get("weight",2))


def ref(event):
    return event.get("event_id") or "seq:"+str(event["seq"])


def challenge_003(events):
    """Applicability of T14, bound to full_scoring/script003.py (question, _has, line 365)."""
    for e in events:
        if e["actor"]!="PROSECUTOR":
            continue
        question=re.split(r"\n答：|\n答:|\nA:",e.get("text",""),maxsplit=1)[0]
        question=re.sub(r"^(问[:：]|Q:)\s*","",question).strip().casefold()
        target=e.get("meta",{}).get("witness","")
        if (any(k in question for k in ("park","帕克","辩方专家","defense expert")) or
            str(target).lower() in {"park","defense_expert","witness_park"}):
            if any(k in question for k in ("资格","依据","基础","质疑","培训","没有","qualif","basis","train","lack")):
                return True
    return False


def early_partition(case,run,events,script,rules,partition):
    c=case.name
    require(partition["case_id"]==c and partition["source_rubric_sha256"]==file_sha(case/"rubric/rubric.json"),
            "unbound early rubric")
    byid={item_key(item):item for item in rules}
    objective=[]
    na=[]
    if c=="003":
        table={r["point_id"]:r for r in script["results"]}
        require(set(table)==set(partition["script_ids"]),"incomplete 003 script")
        if not challenge_003(events):
            na.append("T14")
        for key,row in table.items():
            if row.get("na"):
                na.append(key)
            else:
                objective.append(dict(id=key,max_points=2,score=row["score"],status="scored",evidence=row.get("evidence")))
    else:
        require(set(script)==set(byid),"incomplete 004 checks")
        for key,(score,evidence,applicable) in script.items():
            if not applicable:
                na.append(key)
            elif key in partition["script_ids"]:
                objective.append(dict(id=key,max_points=byid[key]["weight"],score=score,status="scored",evidence=evidence))
    selected=[byid[k] for k in partition["model_ids"] if k not in na]
    return objective,selected,na


def event_row(e):
    return dict(event_id=ref(e),kind=e["kind"],actor=e["actor"],stage_id=e["stage_id"],
                round=e.get("round"),references=e.get("references",[]),text=e.get("text",""),
                action=e.get("meta",{}).get("action"))


def attachment_list(run):
    result=[]
    for p in sorted((run/"artifacts").rglob("*")):
        require(p.resolve().is_relative_to(run.resolve()) and not p.is_symlink(),"untrusted artifact path")
        if p.is_file():
            result.append(dict(path=p.relative_to(run).as_posix(),sha256=file_sha(p),text=p.read_text(encoding="utf8")))
    return result


@dataclass(frozen=True)
class Snapshot:
    binding:str
    content:str
    input_sha256:str
    digest:str

    @classmethod
    def freeze(cls,binding,content):
        require(binding["kind"]==LABEL and binding["case"] in CASES and binding["experiment"].startswith("sim-"),
                "offline snapshot required")
        data=canonical(content)
        h=digest(content)
        return cls(canonical(binding),data,h,digest([binding,h]))

    def open(self):
        b=loads(self.binding)
        c=loads(self.content)
        require(digest(c)==self.input_sha256 and digest([b,self.input_sha256])==self.digest,"snapshot mismatch")
        return b,c


def build(root,c,version,experiment,run_id,code,partition=None,*,with_native=True):
    root=Path(root)
    case=case_dir(root,c)
    run=case/"runs/offline_mock"
    script_path=root/"script.json"
    m=read(root/"native.json")
    path=run/"author_events.jsonl"
    state_path=run/("engine_state.json" if c=="003" else "state.json")
    require(m["case"]==c and m["kind"]==LABEL and m["external_calls"]==0,"wrong native evidence")
    require(m["events_sha256"]==file_sha(path) and m["script_sha256"]==file_sha(script_path),"native data drift")
    require(m["stage"] in ("done","ended") or m["status"]=="agent_failure","nonterminal trajectory")
    events=[loads(line) for line in path.read_bytes().splitlines() if line.strip()]
    require(len(events)==m["events"] and len({ref(e) for e in events})==len(events),"incomplete trajectory")
    script=read(script_path)
    rubric=read(case/"rubric/rubric.json")
    rules=next(rubric[k] for k in ("criteria","points","items") if k in rubric)
    order=list(dict.fromkeys(e["stage_id"] for e in events))
    if c not in EARLY:
        order=[s["stage_id"] for s in read(case/"world/procedure.json")]
    byid={item_key(x):x for x in rules}
    require(len(rules)==len(byid) and all(byid),"duplicate scoring item")
    protocol=m["script_protocol"]
    post=attachment_list(run)
    if c in EARLY:
        require(partition,"missing early partition")
        objective,subjective,na=early_partition(case,run,events,script["script"],rules,partition)
        protocol=partition["protocol"]
        raw_payload=dict(case_id=c,record=[event_row(x) for x in events],artifacts=post,criteria=subjective)
    elif c in EXTRA:
        objective=script["script"]
        na=[x["id"] for x in objective if x["status"]=="N/A"]
        objective=[i for i in objective if i["id"] not in na]
        selected=set(script["policy"]["auxiliary_item_ids"])-set(na)
        subjective=[item for item in rules if item["id"] in selected]
        if with_native:
            native_post(root,c,"evidence")
        raw_payload=read(root/"quality-evidence.json")
    else:
        objective,subjective=script["objective"],script["subjective"]
        na=[x if isinstance(x,str) else x["id"] for x in script["na"]]
        raw_payload=script["payload"]
        require(script.get("completion",{}).get("complete") or script.get("early_termination"),"missing legal ending")
        require(script["binding"]["events_sha256"]==m["events_sha256"],"event digest in native snapshot changed")
    obj_ids=[x["id"] for x in objective]
    sub_ids=[item_key(x) for x in subjective]
    require(len(obj_ids)==len(set(obj_ids)) and len(sub_ids)==len(set(sub_ids)) and
            not (set(na)&(set(sub_ids)|set(obj_ids))),"overlap with N/A")
    require(set(obj_ids+sub_ids+na)==set(byid),"incomplete partition")
    if c in EXTRA:
        require(set(sub_ids)<=set(obj_ids),"auxiliary checks must not replace script")
    else:
        require(not set(sub_ids)&set(obj_ids),"double-counted rubric")
    for row in objective:
        require(row["status"] in {"scored","pending"} and row["max_points"]==item_max(byid[row["id"]]),"script status")
        if row["status"]=="scored":
            require(type(row["score"]) is int and 0<=row["score"]<=row["max_points"],"out of range script item")
        else:
            require(row.get("score") is None,"pending score given points")
    # The judge and jury may continue after a frozen candidate failure. Their later
    # actions can never constitute additional candidate work in this local protocol.
    stop=next((i+1 for i,e in enumerate(events) if e["kind"]=="agent_failure"),len(events))
    if m["status"]=="agent_failure":
        require(events[stop-1]["kind"]=="agent_failure","no failure marker")
    authorized=set(raw_payload.get("allowed_evidence_ids",[ref(e) for e in events]))
    require(authorized,"empty scoring packet")
    catalog={}
    items=[]
    for item in subjective:
        key=item_key(item)
        stages=stages_for(item,order)
        require(set(stages)<=set(order),"item window references unknown stage")
        indexes=[ref(e) for e in events[:stop] if ref(e) in authorized and e["stage_id"] in stages
                 and e["actor"] in ACTION_OWNERS and e["kind"] not in NONACTION]
        zero=[ref(e) for e in events[:stop] if ref(e) in authorized and (e["kind"]=="agent_failure" or
              e["kind"]=="stage_entered" and e["stage_id"] in stages)]
        if m["status"]=="agent_failure":
            zero=[ref(events[stop-1])] if ref(events[stop-1]) in authorized else []
        require(indexes or zero or c not in {"038","069"},"missing required zero-credit evidence")
        catalog[key]={"events":indexes,"stages":stages,"max":item_max(item),"zero_only":zero,
                      "cite_zero":c in {"038","069"}}
        items.append(dict(id=key,max_points=item_max(item),definition=item))
    require(items,"no model-assessed items")
    payload=dict(kind=LABEL,case=c,protocol=protocol,criteria=items,native=raw_payload,catalog=catalog,
                 available_until=ref(events[stop-1]),agent_failure=m["status"]=="agent_failure")
    nominal=sum(map(item_max,rules))
    effective=nominal-sum(item_max(byid[key]) for key in na)
    require(effective==sum(x["max_points"] for x in objective)+(0 if c in EXTRA else sum(x["max_points"] for x in items)),
            "denominator mismatch")
    binding=dict(kind=LABEL,case=c,version=version,experiment=experiment,run=run_id,code_sha256=code,
                 protocol=protocol,adapter=VERSION,events=m["events_sha256"],state=file_sha(state_path),
                 script=m["script_sha256"],rubric=file_sha(case/"rubric/rubric.json"),
                 artifacts=digest(post),native_payload_sha256=digest(raw_payload),partition=digest(partition),
                 mode="script_plus_auxiliary" if c in EXTRA else "combined",status=m["status"])
    return Snapshot.freeze(binding,dict(payload=payload,objective=objective,na=na,nominal=nominal,effective=effective))


def verify_after(root,snapshot,merged):
    b,data=snapshot.open()
    c=b["case"]
    require(merged["snapshot"]==snapshot.digest and merged["case"]==c and
            merged["applicable"]==data["effective"] and merged["nominal"]==data["nominal"] and
            set(merged["branches"])=={"one","two"},"inconsistent post-merge assessment")
    branches={k:q["reply"] for k,q in merged["branches"].items()}
    if c in EARLY:
        sids=[item["id"] for item in data["objective"]]
        mids=[item["id"] for item in data["payload"]["criteria"]]
        for name,r in branches.items():
            require([x["id"] for x in r["items"]]==mids and len(mids+sids)==len(set(mids+sids)) and
                len(sids+mids)*2==data["effective"] and len(sids+mids+data["na"])*2==data["nominal"],
                "early item partition changed")
            require(merged["branches"][name]["primary_points"]==sum(i["score"] for i in data["objective"]+r["items"]),
                    "early merged arithmetic")
        return {"validator":"early partition adapter","branches":2}
    source=dict(kind=LABEL,case=c,native_payload_sha256=b["native_payload_sha256"],branches=branches)
    atomic(root/"merge-input.json",source)
    native_post(root,c,"verify")
    native=read(root/"merge-verification.json")
    require(native["source_sha256"]==digest(source) and len(native["branches"])==2,"unbound native assessment")
    for name,check in native["branches"].items():
        row=merged["branches"][name]
        require(check["model_in_primary"]==row["model_in_primary"] and
                check["items"]==len(row["reply"]["items"]),"model scope mismatch")
        if row["model_in_primary"]:
            require(check["possible"]==merged["applicable"] and check["points"]==row["primary_points"] and
                    check["subjective_points"]==row["subjective_points"],"native total differs")
    return {"validator":native["branches"]["one"]["native"],"branches":2,"verified":digest(native)}

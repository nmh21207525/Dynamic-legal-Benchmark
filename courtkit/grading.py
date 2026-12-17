"""Two isolated synthetic graders and one merger. Never emits a formal score."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass,asdict
from typing import Protocol

from . import LABEL,EARLY
from .book import Action,Blocked
from .schedule import Task
from .util import canonical,digest,require,loads
from .snapshot import Snapshot,VERSION

BRANCHES=("one","two")


@dataclass(frozen=True)
class Judge:
    name:str
    service:str
    model:str
    parameters:str
    protocol:str=VERSION

    def __post_init__(self):
        require(self.name in BRANCHES and self.model.startswith("mock-") and self.service.startswith("mock-"),
                "unknown local grader")
        require(isinstance(loads(self.parameters),dict),"invalid judge parameters")


DEFAULTS=(Judge("one","mock-a","mock-review-a",canonical({"seed":11})),
          Judge("two","mock-b","mock-review-b",canonical({"seed":23})))


class Citations(Protocol):
    version:str
    def check(self,key:str,row:dict,catalog:dict)->str|None: ...


class LocalCitations:
    """Engineering scope test only. Semantic support still requires independent reviewers."""
    version="a17.citation.scope.local.1"

    def check(self,key,row,catalog):
        if key not in catalog or not isinstance(row,dict) or row.get("id")!=key:
            return "unknown_item"
        score=row.get("score")
        if type(score) is not int or not 0<=score<=catalog[key]["max"] or score not in (0,1,2):
            return "invalid_anchor"
        refs=row.get("evidence")
        if not isinstance(refs,list) or any(type(e) is not str for e in refs) or len(refs)!=len(set(refs)):
            return "invalid_reference_type"
        allowed=set(catalog[key]["events"])
        if score==0:
            allowed.update(catalog[key].get("zero_only",[]))
            if catalog[key].get("cite_zero") and not refs:
                return "missing_zero_credit_reference"
        if any(e not in allowed for e in refs):
            return "reference_out_of_scope"
        if score>0 and not refs:
            return "missing_positive_evidence"
        if not isinstance(row.get("reason"),str) or not row["reason"].strip():
            return "empty_reason"
        if set(row)-{"id","score","reason","evidence"}:
            return "unknown_fields"
        return None


def assessment_fixture(envelope):
    """Generate the deterministic response only inside the synthetic service.
    No branch sees the partner, historical answer, script values or a prefabricated reply.
    """
    req=envelope["request"]
    require(req["kind"]=="assess" and digest(req["packet"])==req["packet_sha256"],"wrong grading input")
    catalog=req["packet"]["catalog"]
    # Fixture sampling only. Some native timelines wrap pass and advance in
    # an action row. Keep the actual catalog and the judge contract unchanged.
    native=req["packet"].get("native")
    history=native.get("record") if isinstance(native,dict) else None
    skipped=set()
    for event in history if isinstance(history,list) else ():
        if not isinstance(event,dict) or event.get("kind")!="action" or event.get("actor")!="R_DEFENSE":
            continue
        meta=event.get("meta")
        action=event.get("action") or (meta.get("action") if isinstance(meta,dict) else None)
        if action in ("pass","advance") and isinstance(event.get("event_id"),str):
            skipped.add(event["event_id"])
    items=[]
    for key in req["selected"]:
        entry=catalog[key]
        pool=[event for event in entry["events"] if event not in skipped]
        seed=int(digest([key,envelope["identity"]["model"],req["packet_sha256"]])[:8],16)
        can_score=bool(pool)
        score=1+(seed%entry["max"]) if can_score else 0
        refs=[pool[seed%len(pool)]] if can_score else entry.get("zero_only",[])[:1]
        why=("SIMULATED scope check at "+refs[0] if can_score else
             "SIMULATED fixture does not sample skipped turns as positive examples." if entry["events"] else
             "SIMULATED fixture has no eligible accepted action in this window.")
        items.append(dict(id=key,score=score,evidence=refs,reason=why))
    return {"assessment":{"items":items,"severe_errors":[]}}


def assess(reply,selected,catalog,validator):
    valid={}
    issues=[]
    if not isinstance(reply,dict) or not isinstance(reply.get("items"),list):
        return valid,[(key,"malformed_structure") for key in selected]
    rows=reply["items"]
    for key in selected:
        choices=[r for r in rows if isinstance(r,dict) and r.get("id")==key]
        problem="missing_or_duplicate_item" if len(choices)!=1 else validator.check(key,choices[0],catalog)
        if problem:
            issues.append((key,problem))
        else:
            valid[key]=choices[0]
    if any(not isinstance(r,dict) or r.get("id") not in selected for r in rows):
        issues.append((None,"unexpected_item"))
    # Offline fixture never alleges serious errors. Such a diagnosis cannot be
    # auto-imputed or turned into a penalty by this local substitute.
    if reply.get("severe_errors")!=[] or set(reply)!={"items","severe_errors"}:
        issues.append((None,"invalid_diagnostics"))
    return valid,issues


def neutral(response):
    require(set(response)=={"assessment"},"missing assessment envelope")


class Dual:
    def __init__(self,scheduler,judges=DEFAULTS,validator=None):
        require(len(judges)==2 and {j.name for j in judges}==set(BRANCHES) and len({j.model for j in judges})==2,
                "distinct graders required")
        self.s=scheduler
        self.book=scheduler.book
        self.judges=tuple(judges)
        self.validator=validator or LocalCitations()
        self.reused=[]
        self.script_publications=0

    def unit(self,snap,judge):
        return digest({"snapshot":snap.digest,"judge":asdict(judge),"citation_protocol":self.validator.version})

    async def branch(self,snap,judge):
        b,content=snap.open()
        packet=content["payload"]
        packet_hash=digest(packet)
        key=self.unit(snap,judge)
        existing=self.book.result("validated-grade",key)
        catalog=packet["catalog"]
        expected=[i["id"] for i in packet["criteria"]]
        if existing is not None:
            good,issues=assess(existing["reply"],expected,catalog,self.validator)
            require(not issues and len(good)==len(expected) and existing["binding"]==key and
                    existing["packet_sha256"]==packet_hash,"invalid recovered grade")
            self.check_proofs(existing,snap,judge)
            self.reused.append(judge.name)
            return existing
        history=[]
        valid={}
        previous=None
        seen=set()
        while True:
            number=len(history)
            selected=[k for k in expected if k not in valid]
            request=dict(kind="assess",packet=packet,packet_sha256=packet_hash,selected=selected,
                         repair=previous,citation_protocol=self.validator.version,snapshot=snap.digest)
            logical="quality/"+judge.name+"/"+str(number)
            a=Action(b["experiment"],b["case"],b["version"],b["run"],"after_court","grader_"+judge.name,
                     logical,judge.service,"grader-"+judge.name,judge.model,digest(loads(judge.parameters)),judge.protocol,
                     b["code_sha256"],packet_hash,digest(request))
            response=await self.s.call(Task(a,request,"grading" if number==0 else "grading_repair",neutral))
            value=response["assessment"]
            good,issues=assess(value,selected,catalog,self.validator)
            require(not (valid.keys()&good.keys()),"attempt to replace a validated grading unit")
            valid.update(good)
            proof=self.book.row("SELECT n,proof FROM accepted WHERE id=?",a.id)
            require(proof,"missing transport evidence")
            history.append(dict(request=a.id,attempt=proof["n"],proof=proof["proof"],selected=selected,
                                response_sha256=digest(value),validated=list(good),issues=[list(i) for i in issues]))
            self.book.publish("validation-log",digest([key,number]),history[-1])
            if not issues and len(valid)==len(expected):
                result=dict(binding=key,name=judge.name,packet_sha256=packet_hash,kind=LABEL,history=history,
                            reply={"items":[valid[k] for k in expected],"severe_errors":[]})
                self.check_proofs(result,snap,judge)
                self.book.publish("validated-grade",key,result)
                return result
            # Older auxiliary grading has no item-repair right. Retain the evidence
            # for review instead of silently changing that protocol.
            if b["mode"]=="script_plus_auxiliary":
                raise Blocked("auxiliary_validation_pending",a.id)
            if b["case"] in EARLY and number>=2:
                raise Blocked("repair_budget_exhausted",a.id)
            signature=digest([[i for i in expected if i not in valid],sorted({canonical(x) for x in issues})])
            if signature in seen or (not selected and not good):
                raise Blocked("repair_stalled",a.id)
            seen.add(signature)
            previous=dict(previous_assessment=value,validation_issues=issues,
                         immutable_validated_items=list(valid.values()),
                         instruction="Repair only missing units or invalid diagnostics. Never replace a validated item.")

    def check_proofs(self,result,snap,judge):
        b,body=snap.open()
        expected=[i["id"] for i in body["payload"]["criteria"]]
        valid={}
        require(result["kind"]==LABEL and result["name"]==judge.name and result["history"],"empty branch proof")
        issues=[]
        for number,step in enumerate(result["history"]):
            rec=self.book.row("""SELECT t.reply,t.proof,a.spec,a.request FROM accepted v
                    JOIN attempts t ON v.id=t.id AND v.n=t.n JOIN actions a ON a.id=t.id
                    WHERE v.id=? AND v.n=? AND t.status='verified'""",step["request"],step["attempt"])
            require(rec and rec["proof"]==step["proof"],"unbound grade receipt")
            act=Action(**loads(rec["spec"]))
            req=loads(rec["request"])
            raw=loads(rec["reply"])
            require(act.id==step["request"] and act.request_sha256==digest(req) and req["snapshot"]==snap.digest and
                    req["packet"]==body["payload"] and act.model==judge.model and act.protocol==judge.protocol and
                    act.service==judge.service and act.role=="grader_"+judge.name and act.code_sha256==b["code_sha256"] and
                    act.params_sha256==digest(loads(judge.parameters)) and act.run==b["run"] and act.experiment==b["experiment"] and
                    act.case==b["case"] and act.version==b["version"] and act.logical=="quality/"+judge.name+"/"+str(number) and
                    req["selected"]==step["selected"]==[k for k in expected if k not in valid] and
                    digest([act.id,step["attempt"],raw])==step["proof"],"grade request drift")
            value=raw["output"]["assessment"]
            good,issues=assess(value,step["selected"],body["payload"]["catalog"],self.validator)
            require(digest(value)==step["response_sha256"] and list(good)==step["validated"] and
                    [list(i) for i in issues]==step["issues"],"assessment proof drift")
            valid.update(good)
        require(not issues and set(valid)==set(expected) and result["reply"]=={"items":[valid[k] for k in expected],
                 "severe_errors":[]},"unverified assessment merge")

    async def run(self,snap:Snapshot):
        b,content=snap.open()
        require(b["kind"]==LABEL and content["payload"]["criteria"],"incomplete scoring snapshot")
        objective=dict(script=b["script"],objective=content["objective"],na=content["na"],nominal=content["nominal"],
                       effective=content["effective"])
        if self.book.publish("script",snap.digest,objective):
            self.script_publications+=1
        branches=await asyncio.gather(*(self.branch(snap,j) for j in self.judges),return_exceptions=True)
        problems=[x for x in branches if isinstance(x,BaseException)]
        if problems:
            raise problems[0]
        require(len({x["packet_sha256"] for x in branches})==1 and len({x["binding"] for x in branches})==2,
                "shared packet or grade identity invalid")
        result=self.merge(snap,branches)
        key=digest([snap.digest,sorted(x["binding"] for x in branches)])
        self.book.publish("merged",key,result)
        return result

    @staticmethod
    def merge(snap,branches):
        b,content=snap.open()
        data=content["objective"]
        pending=[i["id"] for i in data if i["status"]!="scored"]
        scripted=sum(i["score"] for i in data if i["status"]=="scored")
        rows={}
        for branch in branches:
            scores=branch["reply"]["items"]
            quality=sum(i["score"] for i in scores)
            possible=sum(i["max_points"] for i in content["payload"]["criteria"])
            contributes=b["mode"]=="combined"
            rows[branch["name"]]=dict(binding=branch["binding"],reply=branch["reply"],
                  history=branch["history"],subjective_points=quality,subjective_possible=possible,
                  substantive_score_measured=False,model_in_primary=contributes,
                  primary_points=None if pending else scripted+(quality if contributes else 0))
        return dict(kind=LABEL,case=b["case"],run=b["run"],snapshot=snap.digest,mode=b["mode"],status="simulated_dual_checked",
                    eligible_for_formal_results=False,objective_pending=pending,na=content["na"],script_points_known=scripted,
                    nominal=content["nominal"],applicable=content["effective"],branches=rows)

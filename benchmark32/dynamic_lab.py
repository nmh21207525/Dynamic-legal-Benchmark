"""Opt-in isolated upstream scenarios. No import from the native court, no effect on a live dispatch."""
from __future__ import annotations
from .contracts import SOURCE_TAGS
from .selection004 import WITNESS
from .interactions004 import OPPOSE,ADJUDICATE

def wrapped(p,r):
    return dict(role=p["role"],operation=p["operation"],schema=p["schema"],response=r)

def incomplete(p,r):
    # Exercise only the uncertainty channels the actual case already supplied.
    tag=p["operation"]
    if tag==WITNESS:
        value=dict(selections=[dict(question_id="Q0",kind="unconfirmed",fact_ids=[])])
    elif tag=="select_testimony":
        value=dict(r,kind="not_remembered",fact_ids=[])
    elif "excerpt_ids" in r:
        value=dict(r,excerpt_ids=[])
    else:
        value=dict(r,fact_ids=[])
        if "text" in value:
            value["text"]="The authorized source supplies no answer on this point."
    return wrapped(p,value)

def invalid_source(p,r):
    if "selections" in r:
        return dict(selections=[dict(kind="facts",question_id="Q0",fact_ids=["NOT_OFFERED"])])
    if "excerpt_ids" in r:
        return dict(r,excerpt_ids=["NOT_OFFERED"])
    if "kind" in r:
        return dict(r,kind="facts",fact_ids=["NOT_OFFERED"])
    return dict(r,fact_ids=["NOT_OFFERED"])

def vary(seen,p):
    role,tag,v=p["role"],p["operation"],p["input"]
    def first(k):
        if seen[k]:
            return False
        seen[k]+=1
        return True
    if role=="R_DEFENSE":
        if first("native_throttle"):
            return 429
        if first("illegal_decision"):
            return lambda p,r:{"action":"unregistered_action"}
        if tag=="pretrial_workspace" and "hire_investigator" in v.get("allowed_actions",[]) and first("open_inquiry"):
            return lambda p,r:dict(r,action="hire_investigator",target=None,text="请查查约定的时间。",query=None)
        if tag=="pretrial_workspace" and "read_document" in v.get("allowed_actions",[]) and first("switch_inquiry"):
            def read(p,r):
                offered=p["input"]["legal_targets"]["read_document"]
                return wrapped(p,dict(r,action="read_document",target=offered[-1]))
            return read
        if first("wrapped_counsel") and not set(p["schema"].get("properties",{}))&{"role","operation","schema","response"}:
            return wrapped
        return
    if role=="SCORER":
        if not v.get("selected"):
            return
        if p["model"]=="isolate-review-b" and first("bad_reference"):
            def bad(p,r):
                if r["items"]:
                    r["items"][0]["evidence"]=["NONEXISTENT_EVENT"]
                return r
            return bad
        if p["model"]!="isolate-review-b" and first("wrapped_score"):
            return wrapped
        return
    if tag in (*SOURCE_TAGS,WITNESS):
        options=v.get("scheduled_excerpt_options",[])
        if options:
            if first("incomplete_presentation"):
                return incomplete
            if len(options[0])==len(v["knowledge"]):
                return wrapped
            if first("limited_answer"):
                seen["limited_"+role+"_"+tag]+=1
                return lambda p,r: wrapped(p,dict(r,fact_ids=options[0]))
            return
        if first("limited_answer"):
            seen["limited_"+role+"_"+tag]+=1
            return incomplete
        if first("unavailable_source"):
            return invalid_source
    if first("upstream_interrupted"):
        return "cut_response"
    if first("reconciled_attempt"):
        # A successful idempotent receipt takes precedence over this callback.
        return
    if first("truncation"):
        return "truncated"
    if tag==OPPOSE and v["grounds"] and first("adversarial_objection"):
        return lambda p,r:dict(r,ground=sorted(v["grounds"])[-1],reason="对提出的内容持异议。")
    if tag==ADJUDICATE and first("judicial_decision"):
        return lambda p,r:dict(r,decision="overruled",scope=[],reason="本项异议不成立。")
    if tag=="moore_miranda_ruling":
        return lambda p,r:dict(granted=False,order="本庭已审阅本次记录。依据当前证言与提交理由，申请不予准许。")
    if tag=="round_prosecution" and "text" in p["schema"].get("properties",{}) and first("brief_opposition"):
        return lambda p,r:dict(r,text="I rely on the record.")
    if not set(p["schema"].get("properties",{}))&{"role","operation","schema","response"} and first("echo_"+tag):
        return wrapped

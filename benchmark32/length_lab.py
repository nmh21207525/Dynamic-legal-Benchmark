"""Isolated synthetic length probes. No network client, native engine or authority to adopt an action."""
from __future__ import annotations

from courtkit.util import require

MODES=("length-roles","length-three","length-four","length-persistent","length-cut",
       "length-fields","length-rule","length-score-stop")
LONG=32768


def filler(label):
    return " ["+label+" "+("春"*LONG)+" END-"+label+"]"


def fault(mode,seen,p):
    role,tag,model=p["role"],p["operation"],p["model"]
    lawyer=role=="R_DEFENSE"
    target=lawyer and model=="isolate-counsel-a"
    if mode=="length-roles":
        # One independent physical fault per lane and hearing, including the grader pair.
        if not seen[model]:
            seen[model]+=1
            return "truncated"
    if mode in ("length-three","length-four","length-persistent") and target:
        limit={"length-three":3,"length-four":4,"length-persistent":None}[mode]
        if limit is None or seen[mode]<limit:
            seen[mode]+=1
            return "length_valid" if seen[mode]%2==0 else "truncated"
    if mode=="length-cut" and target and not seen[mode]:
        seen[mode]+=1
        return "cut_response"
    if mode=="length-score-stop" and role=="SCORER" and model=="isolate-review-b":
        seen[mode]+=1
        return "truncated"
    if mode in ("length-fields","length-rule"):
        if tag=="preparation" and lawyer and "write_artifact" in p["input"].get("allowed_actions",[]):
            if not seen["document"]:
                seen["document"]+=1
                cite=p["input"]["citable_documents"][0]
                require(cite.startswith("D01_"),"use only the disclosed 004 fixture")
                def paper(p,r):
                    text=("D01"+filler("work")) if mode=="length-fields" else ("D01"+"校"*296)
                    return dict(r,action="write_artifact",target="length.md",text=text,references=[cite])
                return paper
        if mode=="length-fields":
            labels={"moore_miranda_ruling":"order","moore_witness_answer":"text","moore_juror_vote":"reasoning"}
            if tag in labels and not seen[tag]:
                seen[tag]+=1
                key=labels[tag]
                return lambda packet,value:dict(value,**{key:value[key]+filler(key)})
            if role=="SCORER" and not seen[model]:
                seen[model]+=1
                def extend(packet,value):
                    first,*rest=value["items"]
                    return dict(value,items=[dict(first,reason=first["reason"]+filler("grade")),*rest])
                return extend
    return None

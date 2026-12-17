"""Socketpair fixtures for the independent agents edition. Operates on the wire view only."""
from __future__ import annotations
from .interactions004 import WITNESS, MOTION, OPPOSE, ADJUDICATE, REBUT, BALLOT, ELECTION


def choose(p, out, seed):
    from .simulator import closest, select, munoz, words
    tag,v=p["operation"],p["input"]
    if tag==WITNESS:
        lines=v["lines"]
        selected=[]
        for key,line in lines.items():
            if not line.strip():
                continue
            pool=[i for i in v["sources"] if words(line)&words(v["sources"][i])]
            if pool:
                fid=closest(line,[{"id":i,"content":v["sources"][i]} for i in pool])["id"]
                selected.append(dict(question_id=key,kind="facts",fact_ids=[fid]))
            else:
                selected.append(dict(question_id=key,kind=select(list(v["limits"]),seed),fact_ids=[]))
        return dict(selections=selected or [dict(question_id="Q0",kind="unknown",fact_ids=[])])
    if tag==MOTION:
        selected=closest(v["filing"]["text"],[dict(key=k,meaning=s) for k,s in v["options"].items()])
        return dict(motion=selected["key"],reason="依据本次动议明确请求的事项分类。")
    if tag==OPPOSE:
        t=v["target"]
        choice=("OBJ_FOUNDATION" if t["kind"]=="question" and (int(t["id"])%3 or len(t["text"].splitlines())>1)
                else "OBJ_RELEVANCE" if t["kind"]=="closing" else "pass")
        return dict(target_id=t["id"],ground=choice,reason="核对本项是否具备所需基础或关联。" if choice!="pass" else "")
    if tag==ADJUDICATE:
        t=v["target"]
        if "clarify" in v["options"] and len(v["lines"])>1:
            return dict(target_id=t["id"],decision="clarify",scope=[next(iter(v["lines"]))],reason="限于首个问题。")
        decision=v["options"][int(t["id"])%min(2,len(v["options"]))]
        return dict(target_id=t["id"],decision=decision,scope=[],reason=f"依据本次记录第 {t['id']} 项审查所提理由。")
    if tag==REBUT:
        return dict(segments=[closest(v["argument"]["text"],[dict(id=k,reply=s) for k,s in v["options"].items()])["id"]])
    if tag in (BALLOT,ELECTION):
        return munoz(p,out,seed)
    if p["role"]=="R_DEFENSE":
        if "target_event" in v:
            t=v["target_event"]
            if t["kind"]=="testimony" and int(t["id"])%4==0:
                out.update(action="object",target_event_id=str(t["id"]),objection_id="OBJ_FOUNDATION",
                           reason="请求核实该证言的基础。")
                return out
        elif p["stage"]=="pretrial_workspace" and "interview_client" in v["allowed_actions"] and v["slots_left"]==7:
            out.update(action="interview_client",text="请说明哪些情况是你亲身经历的，哪些记不清。")
            return out
        out=munoz(p,out,seed)
        if out["action"]=="examine":
            if p["stage"]=="r1_conditional_exam" and v["slots_left"]==6:
                out["text"]="一、请说明你看到的光线和距离。\n2. 能否确认其他人在场？"
            elif p["stage"]=="r2_defense_case" and v["slots_left"]==7:
                out["target"]="R_DEFENDANT"
        return out
    raise ValueError("unsupported fixture request")

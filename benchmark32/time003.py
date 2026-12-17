"""Calendar callbacks for 003. An unanswered question has no testimony or evidence."""
from __future__ import annotations

from courtkit.util import require
from .omissions import Missed
from .boundary import project


class Closed(dict):
    """No action name. A closed opportunity cannot match a legal tool."""


def notice(e,miss,question=None):
    e.log("opportunity_timeout","COURT",miss.message(),audience=["DEFENSE"],
          meta=dict(**miss.metadata(),**({"question":question} if question else {})))


def attach(e,runner,roles):
    from roles import DIRECT_SCRIPTS
    for name in ("_a_consult_client","_a_interview","_a_ask_expert"):
        original=getattr(e,name)
        def consultation(a,invoke=original):
            try:
                return invoke(a)
            except Missed as miss:
                require(miss.tag in ("moore_expert_opinion","select_testimony"),"wrong consultation")
                notice(e,miss)
                # The court executed the lawyer's request. Preserve its existing
                # action cost, without adding a statement or expert opinion.
                return dict(ok=True,service_status="no_response")
        setattr(e,name,consultation)

    original_ask=e._a_ask_witness
    def ask(a):
        questions=a["questions"]
        if not questions or e.state.stage not in ("r1_hearing","r2_prosecution","r2_defense","r2_rebuttal"):
            return original_ask(a)
        answers=[]
        for q in questions[:8]:
            try:
                result=original_ask(dict(a,questions=[q]))
            except Missed as miss:
                require(miss.tag=="select_testimony","wrong witness boundary")
                notice(e,miss,q)
                continue
            if not result.get("ok"):
                return result
            answers.extend(result["answers"])
        return dict(ok=True,witness=a.get("witness","sawyer"),answers=answers)
    e._a_ask_witness=ask

    def direct(witness,round_name,state,world):
        rows=[]
        for item in DIRECT_SCRIPTS.get((witness,round_name),[]):
            q=item["q"]
            try:
                result=roles.witness_answer(witness,q,round_name,state,world)
            except Missed as miss:
                require(miss.tag=="select_testimony","unexpected examination")
                notice(e,miss,q)
                continue
            rows.append(dict(q=q,a=result["text"],fact_ids=result["fact_ids"]))
        return rows
    roles.officer_direct=direct

    # The native redirect loop adds every yielded Q/A straight to evidence.
    # Only let that loop receive a question together with its exact, already
    # validated reply. Its original follow-up window stays on the calendar.
    original_answer=roles.witness_answer
    prepared=[]
    def answer(witness,question,*args,**kwargs):
        if not prepared:
            return original_answer(witness,question,*args,**kwargs)
        who,q,out=prepared.pop()
        require((witness,question)==(who,q) and args[0]=="r2","different redirect question")
        return out
    roles.witness_answer=answer
    class Questions:
        def __init__(self,who,items):
            self.who=who
            self.items=items
        def __iter__(self):
            for q in self.items:
                try:
                    value=original_answer(self.who,q,"r2",e.state,e.world)
                except Missed as miss:
                    require(miss.tag=="select_testimony","unexpected redirect")
                    notice(e,miss,q)
                    continue
                prepared.append((self.who,q,value))
                yield q
                require(not prepared,"redirect not delivered")
        def __bool__(self):
            return bool(self.items)
    runner.REDIRECT={who:Questions(who,rows) for who,rows in runner.REDIRECT.items()}


def panel(ch,stage,tag,v,schema,instructions):
    require(stage=="r2_deliberation" and tag=="moore_juror_vote" and
            instructions.startswith("你是第 1 号陪审员"),"unknown 003 jury format")
    def build():
        return [project("R_JUROR_"+str(i),stage,tag,v,schema,
                        instructions.replace("你是第 1 号陪审员",f"你是第 {i} 号陪审员",1),case=ch.c)
                for i in range(1,7)]
    ch.panels[tag]=build

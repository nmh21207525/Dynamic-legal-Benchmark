"""Timeout handling in source-service courts. A closure can bind zero facts only."""
from __future__ import annotations
from importlib import import_module
from courtkit.util import require,digest
from .omissions import Missed,MissingPrerequisite,closure_failure

SERVICE=("029","034","036","038","050","051","054","056","057","058","059","069","070")
INDEXED=("054","056","057","058","069","070")


def receipt_support(case,court,proofs):
    """Index an independently authenticated missed question under the native
    no-answer key. No record is added to model replies. A closure never supplies
    evidence for a positive finding, an offer, or a ruling."""
    if case not in INDEXED:
        return
    mod=import_module("engine.case"+case+".evidence_receipts")
    original=mod.callback_indices
    def indices(requests):
        readers,judges=original(requests)
        used=set()
        state=court()
        for key,row in state.get("unanswered_windows",{}).items():
            exam=state["exams"][key]
            packet=exam["callback_input"]
            rid=row["timeout_receipt"]
            require(not exam["fact_ids"] and rid not in used
                    and row["participant"]==packet["role_id"]==exam["witness"]
                    and row["stage"]==packet["stage"]==exam["stage"]
                    and row["operation"]=="source_reader"
                    and row["exam_id"]==key and row["packet"]==digest(packet)
                    and (rid,digest(None)) in proofs()
                    and sum(e["kind"]=="opportunity_timeout" and e["actor"]=="SYSTEM" and e["data"]==row
                            for e in state["events"])==1,"unbound unanswered source")
            used.add(rid)
            if case in ("056","058","069","070"):
                groups=row["groups"]
                packet=mod.reader_packet(packet,groups)
            readers[mod.reader_key(packet,[])]+=1
        return readers,judges
    mod.callback_indices=indices


def attach(ch,e):
    t,c=e.trial,e.court
    candidate=t.candidate_turn
    def take(tag="candidate_turn"):
        try:
            return candidate(tag)
        except Missed as miss:
            require(miss.role=="R_DEFENSE" and miss.tag==tag and miss.stage==c.stage["stage_id"],
                    "wrong service opportunity")
            c.emit("opportunity_timeout","SYSTEM",miss.metadata(),{"R_DEFENSE"})
            t.history.append(dict(status="timeout",opportunity=miss.tag))
    t.candidate_turn=take

    # Preserve all source checks, hour/slot debits and native no-answer rules.
    # Distinguish an absent reply from a witness voluntarily selecting no IDs.
    original=c.reader_provider
    act=c.act
    pending=[]
    def reader(packet):
        try:
            return original(packet)
        except Missed as miss:
            require(not pending and miss.tag=="source_reader" and
                    packet["role_id"]==miss.role and packet["stage"]==miss.stage
                    and ch.records[-1][1:]==[miss.receipt,digest(None)],"foreign source timeout")
            pending.append((miss,packet))
            return dict(fact_ids=[],disposition="unanswered",timeout_receipt=miss.receipt)
    def conduct(session,action,*args,**kw):
        require(not pending,"unconsumed reader closure")
        try:
            result=act(session,action,*args,**kw)
        except Exception as exc:
            if (ch.c in ("029","034","036","038","069") and c.access.actor(session)=="R_JUDGE"
                    and action["action"] in ("close_evidence","advance","rule_motion")
                    and c.s.get("unanswered_windows")):
                from engine.case032.access import AccessRejected
                if isinstance(exc,AccessRejected):
                    row=list(c.s["unanswered_windows"].values())[-1]
                    closure_failure(row)
            raise
        if pending:
            miss,packet=pending.pop()
            key=result["exam_id"]
            exam=c.s["exams"][key]
            require(action["action"]=="examine" and not exam["fact_ids"] and
                    not result["facts"] and result["no_answer"] and exam["callback_input"]==packet,
                    "timeout generated evidence")
            row=dict(exam_id=key,stage=miss.stage,packet=digest(packet),**miss.metadata())
            if ch.c in ("056","058","069","070"):
                name={"056":"continuation_groups","058":"continuation_groups",
                      "069":"joined_passages","070":"continuation_groups"}[ch.c]
                row["groups"]=[g for g in c.rules[name]
                               if {r["fact_id"] for r in packet["knowledge"]}.intersection(g)]
            c.s.setdefault("unanswered_windows",{})[key]=row
            c.emit("opportunity_timeout","SYSTEM",row,{"R_DEFENSE"})
            result["status"]="no_response"
        return result
    c.reader_provider=reader
    c.act=conduct
    receipt_support(ch.c,lambda:c.s,lambda:{(r[1],r[2]) for r in ch.records})

    # Explicit defense elections are counsel decisions in 029/051. A bypass
    # or substitute election would change both the record and role authority.
    if ch.c in ("029","051"):
        ask=t.ask
        def required(role,tag,*a,**kw):
            try:
                return ask(role,tag,*a,**kw)
            except Missed as miss:
                if role!="R_DEFENSE" or tag not in ("testimony_election","voluntary_election"):
                    raise
                c.emit("opportunity_timeout","SYSTEM",miss.metadata(),{"R_DEFENSE"})
                raise MissingPrerequisite("mandatory_election_unresolved",role,tag,miss.stage,miss.receipt) from miss
        t.ask=required

    # The native 056 corrective call has an immutable per-seat prior. Never
    # send that prior or a correction to any other juror, or rerun their votes.
    if ch.c=="056":
        ask=t.ask
        extensions={}
        def reply(role,tag,*a,**kw):
            if tag!="private_count_ballot" or not kw.get("feedback"):
                return ask(role,tag,*a,**kw)
            require(not getattr(ch,"correcting_ballot",False),"nested ballot correction")
            extensions[role]=extensions.get(role,0)+1
            require(extensions[role]<=3,"native correction limit reached")
            ch.correcting_ballot=True
            try:
                return ask(role,tag,*a,**kw)
            finally:
                ch.correcting_ballot=False
        t.ask=reply

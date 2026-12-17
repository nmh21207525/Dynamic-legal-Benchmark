"""Bind administrative omissions to validated exchange IDs and the native journal.

Only a missed deadline can support a missed response. A declined opportunity,
an empty but valid reply, a replaced request and a failed API call are distinct.
"""
from __future__ import annotations
from courtkit.util import digest, require
from .timeservice import SERVICE
from .decisions import INTERACTIVE, ROUNDS


def observe(index, slot, row):
    if not slot.startswith("turn/"):
        return
    d=row["descriptor"]
    op=d["operation"]
    closed="closure" in row
    if not closed and op!="review_jury_return" and not op.startswith("fixed3_post_"):
        return
    proof=row["proof"]
    rid=proof["id"]
    require(rid not in index,"duplicate opportunity identity")
    index[rid]=(int(slot.split("/")[1]),d["role"],op,d["stage"],closed)


def verify(c,state,events,index):
    """Called after request, deadline, role, clock and chain verification."""
    expected={k for k,v in index.items() if v[-1]}
    by_number={v[0]:k for k,v in index.items() if v[-1]}
    used=set()
    def bind(rid,role,op,stage,closed=True):
        require(rid in index and rid not in used and index[rid][1:]==(role,op,stage,closed),
                "missing, reused or foreign closure")
        used.add(rid)
    native=state.get("case_extension",{}).get("court_state",{})
    source={}
    journal=[]
    for e in events:
        tag=e["kind"]
        if tag not in {"window_expired","opportunity_timeout","return_review_closed","post_disposition_work"}:
            continue
        row=e["meta"]
        stage=e["stage_id"]
        if tag=="window_expired":
            n=row["opportunity"]
            require(c=="004" and e["actor"]=="trusted_orchestrator" and type(n) is int and n in by_number,
                    "unattributed expiration")
            bind(by_number[n],row["role"],row["operation"],stage)
        elif tag=="return_review_closed":
            require(c=="046" and e["actor"]=="SERVICE" and e["audience"]==["R_DEFENSE"]
                    and row["reason"]==e["text"] and row["reason"] in ("timeout","invalid_response")
                    and row["operation"]=="review_jury_return","unknown review closure")
            bind(row["receipt"],"R_DEFENSE",row["operation"],stage,row["reason"]=="timeout")
        elif tag=="post_disposition_work":
            work=row["record"]
            if work["submission"] is None:
                require(c in ("021","023") and work["origin"] in ("timeout","invalid_response")
                        and work["stage_id"]==stage and work["assessment"]["native_rubric_points"] is None,
                        "unexpected post-disposition omission")
                bind(work["receipt"],"R_DEFENSE","fixed3_post_"+stage,stage,work["origin"]=="timeout")
        else:
            require(c!="004" and e["audience"]==(["DEFENSE"] if c=="003" else ["R_DEFENSE"]),
                    "timeout crossed a role boundary")
            if c in SERVICE+INTERACTIVE:
                require(row["source_kind"]==tag and e["actor"]=="SYSTEM","wrong service event")
                row=row["result"]
                journal.append((stage,row))
            else:
                actor="COURT" if c=="003" else "trusted_orchestrator" if c in ROUNDS else "SERVICE"
                require(e["actor"]==actor,"wrong clock authority")
            rid=row["timeout_receipt"]
            bind(rid,row["participant"],row["operation"],stage)
            if c in SERVICE and row["operation"]=="source_reader":
                key=row["exam_id"]
                exam=native["exams"][key]
                packet=exam["callback_input"]
                require(key not in source and exam["exam_id"]==key and exam["fact_ids"]==[]
                        and exam["witness"]==packet["role_id"]==row["participant"]
                        and row["stage"]==packet["stage"]==exam["stage"]==stage
                        and row["packet"]==digest(packet),"unanswered source contains facts or has a different packet")
                source[key]=row
    if c in SERVICE+INTERACTIVE:
        raw=[e for e in native.get("events",[]) if e["kind"]=="opportunity_timeout"]
        require([(e["stage"],e["data"]) for e in raw]==journal and
                all(e["actor"]=="SYSTEM" and e["audience"]==["R_DEFENSE"] for e in raw)
                and native.get("unanswered_windows",{})==source,"unbound court timeout index")
    require(expected<=used,"a closed opportunity is missing from the court journal")

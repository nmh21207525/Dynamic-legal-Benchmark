"""Bounded calendars, source readings and independent ballots in the panel courts."""
from __future__ import annotations

from courtkit.util import require, digest
from .omissions import Missed
from .decisions import InvalidDecision


class Unsubmitted:
    """Private sentinel for the two action-name lookups in 047, never sent to an agent."""
    def __init__(self,miss):
        self.miss=miss

    def __getitem__(self,key):
        require(key=="action","missing opportunity cannot provide arguments")
        return None


def attach(ch,e):
    special=ch.c=="047"
    def note(miss):
        require(miss.stage==e.d["stage"],"wrong panel stage")
        emit=e.log if special else e.append
        emit("opportunity_timeout","SERVICE",miss.message(),meta=miss.metadata(),audience=["R_DEFENSE"])

    original=e.defense_action
    method="effect" if special else "apply"
    apply=getattr(e,method)
    def candidate():
        try:
            return original()
        except Missed as miss:
            require(miss.role=="R_DEFENSE" and miss.tag=="candidate_action","wrong panel window")
            return Unsubmitted(miss)
    def act(value,*args,**kw):
        if isinstance(value,Unsubmitted):
            note(value.miss)
            return
        try:
            return apply(value,*args,**kw)
        except Missed as miss:
            require(not special and miss.tag=="source_reader" and miss.role!="R_DEFENSE",
                    "unexpected panel examination")
            note(miss)
    e.defense_action=candidate
    setattr(e,method,act)

    if special:
        window,admit=e.window_policy,e.admit
        def opportunity(target):
            try:
                return window(target)
            except Missed as miss:
                require(miss.tag=="candidate_window" and miss.role=="R_DEFENSE","wrong tender window")
                note(miss)
                return Unsubmitted(miss)
        def record(actor,role,*a,**kw):
            try:
                return admit(actor,role,*a,**kw)
            except Missed as miss:
                require(miss.role==role and miss.tag=="source_reader","unrelated specialist")
                note(miss)
        e.window_policy=opportunity
        e.admit=record
        return

    process=e.process_window
    def settle():
        before=e.c["windows"][0]
        try:
            return process()
        except Missed as miss:
            defense=before["actor"]=="R_PROSECUTOR"
            require(before is e.c["windows"][0] and (miss.tag,miss.role)==(
                ("candidate_window","R_DEFENSE") if defense else ("opposing_window","R_PROSECUTOR")),
                "unrelated submission window")
            if defense:
                e.d["actions"]+=1
                e.d["window_actions"]=e.d.get("window_actions",0)+1
            e.c["windows"].pop(0)
            note(miss)
    e.process_window=settle
    present=e.prosecution_step
    def examine():
        cursor=e.panel["prosecution_cursor"]
        try:
            return present()
        except Missed as miss:
            require(miss.tag=="source_reader" and cursor==e.panel["prosecution_cursor"]
                    and miss.role==e.prosecution_plan()[cursor]["role_id"],"wrong presentation slot")
            e.panel["prosecution_cursor"]+=1
            e.panel["defense_turn_due"]=True
            note(miss)
            return True
    e.prosecution_step=examine

    if ch.c=="033":
        argue=e.opponent_submission
        def statement():
            try:
                return argue()
            except Missed as miss:
                key=e.d["stage"]+":crown_submission"
                require(miss.tag in ("crown_opening","crown_closing") and miss.role=="R_PROSECUTOR"
                        and key not in e.c["policy_marks"],"wrong Crown presentation")
                e.c["policy_marks"].append(key)
                note(miss)
                return True
        e.opponent_submission=statement

    if ch.c=="046":
        review=e.record_return_note
        def close():
            try:
                return review()
            except (Missed,InvalidDecision) as absent:
                record=e.panel["public_return"]
                require(absent.tag=="review_jury_return" and record and ch.records[-1][1]==absent.receipt
                        and not e.panel.get("return_note_event"),"unbound return review")
                reason="timeout" if isinstance(absent,Missed) else "invalid_response"
                meta=dict(public_return_event_id=record["event_id"],public_return_sha256=digest(record),
                          operation=absent.tag,receipt=absent.receipt,reason=reason)
                event=e.append("return_review_closed","SERVICE",reason,list(record["submitted"]),meta,["R_DEFENSE"])
                e.panel["return_note_event"]=event["event_id"]
        e.record_return_note=close


def register(ch,e,tag,packet,schema,instructions):
    """Rebuild separate packets from the native record before any juror is heard."""
    from .boundary import project
    from .panel_delivery import seats
    stage=e.d["stage"]
    roster=seats(ch.c)
    def make(seat):
        if tag=="poll_confirmation":
            require(ch.c=="046" and set(packet)=={"panel_id","own_return","submitted_matter_ids","notice"}
                    and set(e.panel["votes"])==set(roster),"incomplete ballot closure")
            item=dict(packet,own_return=e.panel["votes"][seat]["decisions"])
        elif ch.c=="047":
            item=dict(juror=seat,panel_id=packet["panel_id"],**e.record(),notice=packet["notice"])
        else:
            require(set(packet)=={"view","decision_notice" if ch.c=="033" else "notice"},
                    "unexpected ballot view fields")
            item=dict(packet,view=e.juror_view(seat))
        return project(seat,stage,tag,item,schema,instructions,case=ch.c)
    ch.panels[tag]=lambda:[make(seat) for seat in roster]

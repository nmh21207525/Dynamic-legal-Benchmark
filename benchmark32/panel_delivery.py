"""Fan out an already admitted delivery. Never fan out ballots, polls or retrieval choices."""
from __future__ import annotations
from courtkit.util import require
from .boundary import clean

PANELS=("033","043","045","046","047","048","049")


def seats(c):
    return ["R_JUROR"+str(i) for i in range(1,13 if c in ("047","049") else 7)]


def validate(c,jobs):
    tag=jobs[0]["tag"]
    require(c in PANELS and (tag=="receive" or c=="043" and tag=="receive_source"),
            "unregistered delivery")
    roster=seats(c)
    recipients=[x["role"] for x in jobs]
    require(recipients==[s for s in roster if s in recipients] and (tag=="receive_source" or recipients==roster),
            "unexpected delivery order")
    targets=set()
    for job in jobs:
        packet=job["context"]
        view=packet if c=="047" else packet["view"]
        require(job["role"]==view["juror"] and view["panel_id"] and packet["target_id"] and
                view.get("stage_id",job["stage"])==job["stage"],"wrong panel, recipient or stage")
        targets.add((packet["delivery_kind"],packet["target_id"],view["panel_id"]))
        if tag=="receive_source":
            require(set(view)=={"juror","panel_id","stage_id","live_matters","evidence","arguments",
                    "instructions","corrections","record_notice"} and
                    len(view["evidence"])==1 and view["evidence"][0]["offer_id"]==packet["target_id"]
                    and not view["arguments"],"unbound source or private context in delivery")
    require(len(targets)==1,"mixed delivery targets")


def group(engine,c,tag,packet):
    roster=seats(c)
    if c=="047":
        require(tag=="receive" and set(packet)=={"juror","panel_id","delivery_kind","target_id","material"},
                "unexpected material envelope")
        for recipient in roster:
            yield recipient,dict(packet,juror=recipient)
        return
    if tag=="receive":
        require(set(packet)=={"delivery_kind","target_id","view"} and engine.live(),"inactive delivery")
        for recipient in roster:
            view=engine.juror_view(recipient)
            yield recipient,dict(packet,view=clean(view,set()) if c=="043" else view)
        return
    # 043 asks for distinct notes from the same newly admitted source. No
    # existing note or callback from any seat enters this view.
    target=packet["target_id"]
    offer=engine.c["offers"][target]
    require(c=="043" and tag=="receive_source" and set(packet)=={"delivery_kind","target_id","view",
            "private_note_instruction"} and offer["decision"]=="admitted" and not offer["withdrawn"],
            "unregistered or unavailable evidence")
    source=next(x for x in engine.evidence() if x["offer_id"]==target)
    for recipient in roster:
        if target in engine.panel["private_notes"][recipient]:
            continue
        view=dict(juror=recipient,panel_id=engine.panel["panel_id"],stage_id=engine.d["stage"],
                  live_matters=engine.live(),evidence=[source],arguments=[],
                  instructions=[x for x in engine.panel["instructions"] if x["active"]],
                  corrections=engine.panel["corrections"],record_notice=packet["view"]["record_notice"])
        yield recipient,dict(packet,view=clean(view,set()))


def deliver(channel,engine,role,stage,tag,data,schema,instructions):
    from .seats import ordered
    return ordered(channel,role,stage,tag,data,schema,instructions,
                   lambda: group(engine,channel.c,tag,data))

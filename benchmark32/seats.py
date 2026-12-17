"""One target at a time. Build only simultaneous, role-checked views, then consume in native order."""
from __future__ import annotations
from courtkit.util import digest,require
from .boundary import project
from . import JURY

CONTEXT=("023","025","027","028")
PACKET=("031","063")
ARGUMENT=JURY+CONTEXT+PACKET+("029","034","036","038","059","069","070")
INSTRUCTION=("031","059","063")


def eligible(c,tag):
    return tag=="argument_receipt" and c in ARGUMENT or tag=="instruction_receipt" and c in INSTRUCTION


def safety(c,jobs):
    stage=jobs[0]["stage"]
    tag=jobs[0]["tag"]
    roles=[x["role"] for x in jobs]
    require(len(roles)==len(set(roles)) and all(r.startswith("R_JUROR") for r in roles) and
            all(j["stage"]==stage and j["tag"]==tag and
                (j["schema"]==jobs[0]["schema"] or c in ("021","023") and tag=="verdict_findings") and
                (j["instructions"]==jobs[0]["instructions"] or c=="003" and tag=="moore_juror_vote") and not j["feedback"] for j in jobs),
            "mixed or repeated seats")
    if tag in ("jury_vote","independent_vote","verdict_selection","verdict_findings","jury_ballot","private_count_ballot","private_prior_ballot"):
        from .timeinteractive import safety as ballot_safety
        return ballot_safety(c,jobs)
    if c=="003" and tag=="moore_juror_vote":
        require(roles==[f"R_JUROR_{n}" for n in range(1,7)] and stage=="r2_deliberation" and
                all(j["stage"]==stage and j["tag"]==tag and j["context"]==jobs[0]["context"] and
                    j["schema"]==jobs[0]["schema"] and not j["feedback"] and
                    j["instructions"].startswith(f"你是第 {n} 号陪审员") and
                    j["instructions"][6:]==jobs[0]["instructions"][6:] for n,j in enumerate(jobs,1)),
                "mismatched 003 jury")
        return
    if c in ("005","006","015","016") and tag==("jury" if c in ("005","006") else "round_jury"):
        require(roles==[f"R_JUROR_{n}" for n in range(1,7)],"missing round jurors")
        for n,job in enumerate(jobs,1):
            ctx=job["context"]
            require(ctx["juror"]==n and not ctx.get("repair"),"wrong seat or repeated ballot")
            require(all(ctx[k]==jobs[0]["context"][k] for k in ("evidence","charges","arguments","instructions")),
                    "different open jury records")
        return
    if c in ("041","042") and tag=="independent_juror":
        require(roles==[f"R_JUROR_{n:02}" for n in range(1,13)] and
                all(j["context"]["juror_view"]["role_id"]==j["role"] for j in jobs),
                "unexpected template jury")
        return
    if c in ("033","045","046","047","048","049") and tag in ("vote","poll_confirmation"):
        from .panel_delivery import seats
        require(roles==seats(c),"incomplete panel")
        views=[j["context"].get("view",j["context"]) for j in jobs]
        require(len({v["panel_id"] for v in views})==1 and views[0]["panel_id"],"mixed panels")
        if tag=="vote":
            require(all(v["juror"]==role for role,v in zip(roles,views,strict=True)),"wrong ballot recipient")
        else:
            require(c=="046" and all(set(v["own_return"])==set(v["submitted_matter_ids"]) for v in views),
                    "wrong poll targets")
        return
    if c=="004" and tag=="jury":
        from .interactions004 import check_actor
        require(roles==[f"R_JUROR_{n}" for n in range(1,7)],"wrong or missing jury seat")
        for job in jobs:
            check_actor(job)
            require({k:v for k,v in job["context"].items() if k!="juror"}==
                    {k:v for k,v in jobs[0]["context"].items() if k!="juror"},
                    "inconsistent jury delivery")
        return
    if tag in ("receive","receive_source"):
        from .panel_delivery import validate
        return validate(c,jobs)
    require(roles==sorted(roles) and eligible(c,tag),"unregistered juror batch")
    target="argument_id" if tag=="argument_receipt" else "revision"
    keys=set()
    for j in jobs:
        data=j["context"]
        require(target in data and data[target] is not None and str(data[target]),"receipt without target")
        keys.add(data[target])
        recipient=data.get("view",data)
        require(recipient.get("role",recipient.get("role_id"))==j["role"] and
                recipient.get("stage",stage)==stage,"wrong recipient or delivery stage")
    require(len(keys)==1,"mixed versions or targets")


def incoming(ch,court,stage,tag,data):
    """Use the case's own eligibility check and its own per-seat builder."""
    from .common import original_hash
    c=ch.c
    roster=sorted(court.jurors)
    if tag=="instruction_receipt":
        for seat in roster:
            item=court.instruction_packet(seat)
            if c=="031" and court.s["instruction_receipts"].get(seat,{}).get("input_sha256")==original_hash(item):
                continue
            yield seat,item
        return
    key=data["argument_id"]
    arguments={r["argument_id"]:r for r in court.jury_arguments()}
    require(key in arguments,"undelivered argument")
    if c in ("023","025"):
        # These engines iterate seats before arguments. Stop at an intervening
        # distinct argument instead of prefetching from a later turn.
        for seat in roster:
            for row in court.view(court.session(seat))["arguments"]:
                if court.received(seat,row):
                    continue
                if row["argument_id"]!=key:
                    return
                yield seat,court.argument_context(seat,key)
        return
    if c in ("027","028"):
        for seat in (court.jurors if c=="028" else roster):
            if c=="027" and "acknowledge_argument" not in court.allowed(seat):
                continue
            if not court.received(seat,arguments[key]):
                yield seat,court.argument_context(seat,key)
        return
    for seat in roster:
        if c in PACKET:
            item=court.argument_packet(seat,key)
        else:
            item=dict(argument_id=key,view=court.view(court.session(seat)))
        if c in ("029","031","034","059","063") or c in ("050","051") and stage!="r1_opening":
            prev=court.s["receipts"].get(key,{}).get(seat)
            if prev and prev["input_sha256"]==original_hash(item):
                continue
        yield seat,item


def ordered(ch,role,stage,tag,data,schema,instructions,build):
    current=project(role,stage,tag,data,schema,instructions,case=ch.c)
    if not ch.pending:
        packets=list(build())
        if len(packets)<2 or packets[0]!=(role,data):
            return ch.send([current])[0]
        jobs=[current,*[project(r,stage,tag,d,schema,instructions,case=ch.c) for r,d in packets[1:]]]
        safety(ch.c,jobs)
        # Retain the pre-public-ID digest for the exact callback that the native
        # engine will request. Decisions, writes and validation are never reordered.
        pins=[digest(j) for j in jobs]
        values=ch.send(jobs)
        ch.pending=list(zip(pins,values,strict=True))
    stamp,answer=ch.pending.pop(0)
    require(digest(current)==stamp,"the next native view changed after admission")
    if tag=="argument_receipt":
        require(answer==dict(argument_id=data["argument_id"]),"different receipt target")
    return answer

class Captured(BaseException):
    """Stop the native view builder before any API call or ballot adoption."""
    def __init__(self,job):
        self.job=job


def collect_native(ch,builder):
    require(not ch.capturing,"nested jury request")
    ch.capturing=True
    try:
        builder()
    except Captured as captured:
        return captured.job
    finally:
        ch.capturing=False
    raise ValueError("missing juror packet")


def ordered_panel(ch,job):
    """Run the original juror-specific constructors, then verify every callback."""
    if not ch.planned:
        jobs=ch.panels[job["tag"]]()
        require(jobs and jobs[0]==job,"changed initial juror input")
        safety(ch.c,jobs)
        pins=list(map(digest,jobs))
        answers=ch.send(jobs)
        ch.planned=list(zip(pins,answers,(row[1] for row in ch.records[-len(jobs):]),strict=True))
    pin,answer,receipt=ch.planned.pop(0)
    require(pin==digest(job),"changed native juror view")
    ch.active_seat_receipt=receipt
    return answer

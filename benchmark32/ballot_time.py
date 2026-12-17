"""Native corrective ballots share the original clock and technical ceiling."""
from __future__ import annotations
from courtkit.util import require,loads
from .models import Stop


def related(d):
    return (d.get("case"),d.get("operation")) in {
        ("015","round_jury"),("016","round_jury"),("056","private_count_ballot")}


def carry(db,d,clock):
    if not related(d):
        return
    # Only the judge-independent private finding for this exact seat and stage.
    # The verdict of any other juror must not affect the request or timer.
    seen=db.all("""SELECT c.slot,a.metrics,a.n FROM calls c JOIN accepted b USING(id)
                JOIN attempts a ON a.id=b.id AND a.n=b.n
                WHERE c.run=? AND json_extract(c.descriptor,'$.role')=?
                AND json_extract(c.descriptor,'$.operation')=? AND json_extract(c.descriptor,'$.stage')=?
                AND CAST(substr(c.slot,instr(c.slot,'/')+1) AS INTEGER)<?
                ORDER BY CAST(substr(c.slot,instr(c.slot,'/')+1) AS INTEGER)""",
                d["run"],d["role"],d["operation"],d["stage"],int(d["slot"].split("/")[1]))
    if not seen:
        return
    backup=any(slot.startswith("reserve/") for slot,_,_ in seen)
    if d["slot"].startswith("reserve/"):
        if backup:
            raise Stop("required_role_timeout",clock.key)
        return
    clock.prior_attempts=sum(n for _,_,n in seen)
    old=loads(seen[-1][1])["timing"]
    clock.prior=old["charged_ns"]
    clock.prior_tech=old["prior_tech_ns"]+old["pre_delivery_ns"]+old["technical_ns"]
    if clock.prior>=clock.ns or clock._limit("technical")<=0:
        raise Stop("corrective_ballot_exhausted",clock.key)


def observe(groups,n,row):
    d=row["descriptor"]
    if not related(d):
        return
    kind=(d["case"],d["stage"],d["role"],d["operation"])
    def facts(call):
        return (call["attempts"][-1]["metrics"]["timing"],len(call["attempts"]))
    sequence=groups.setdefault(kind,{})
    sequence[n]=([facts(row["standby_after"])] if "standby_after" in row else [])+[facts(row)]


def verify(groups):
    for records in groups.values():
        spent=technical=attempts=0
        reserve=False
        for _,chain in sorted(records.items()):
            for part,(timer,n) in enumerate(chain):
                if part:
                    require(not reserve,"more than one substitute for a seat")
                    reserve=True
                    spent=technical=attempts=0
                require(timer["prior_ns"]==spent and timer["prior_tech_ns"]==technical,
                        "a corrective vote restarted the clock")
                attempts+=n
                require(attempts<=4,"too many attempts on a single ballot")
                spent=timer["charged_ns"]
                technical+=timer["technical_ns"]+timer["pre_delivery_ns"]

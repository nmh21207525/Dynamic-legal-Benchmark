"""Prove the current final disposition from the actual scoped responses, without assigning points."""
from __future__ import annotations

from collections import Counter
import re

from courtkit.util import require, digest
from . import FIXED

VOTING = frozenset(("moore_juror_vote","jury","round_jury","verdict_selection","verdict_findings",
                    "jury_vote","independent_vote","private_count_ballot","private_prior_ballot","vote","independent_juror","jury_ballot"))
EXPORTS = FIXED+("015","016","041","042")
PANELS = ("033","043","045","046","047","048","049")


def ballot(role,tag,view,reply,proof):
    if tag not in VOTING or not role.startswith("R_JUROR"):
        return None
    if tag=="vote" and (reply.get("action","vote")!="vote" or reply.get("fact_ids")):
        return None
    correction = {}
    if tag=="round_jury" and "repair" in view:
        require(view["repair"] and role=="R_JUROR_"+str(view["juror"]),"unbound repair seat")
        correction["replaces_view"] = digest({k:v for k,v in view.items() if k!="repair"})
    return dict(**correction,seat=role,tag=tag,panel=view.get("view",view).get("panel_id"),charge=view.get("charge_id"),
                prior=view.get("own_selection"),value=reply,receipt=proof["id"],view=digest(view))


def deferred054(state,requests):
    """The deferred issue has its own private ballots, never a second merits vote."""
    from .boundary import clean
    import json,hashlib
    court=state["case_extension"]["court_state"]
    votes=court.get("prior_votes",{})
    raw=court.get("prior_requests",{})
    trial=[r for r in requests if r["tag"]!="private_prior_ballot"]
    follow=requests[len(trial):]
    require(trial==requests[:len(trial)] and all(r["tag"]=="private_prior_ballot" for r in follow),
            "deferred issue before merits")
    if (court.get("merits_verdict") or {}).get("C01")!="guilty":
        require(not votes and not raw and not follow,"premature deferred vote")
        return trial,{}
    seats={r["seat"] for r in trial}
    require(len(follow)==len(seats)==12 and set(votes)==set(raw)==seats=={r["seat"] for r in follow},
            "missing or duplicate deferred vote")
    for r in follow:
        role=r["seat"]
        packet=votes[role]["input"]
        actual=raw[role]
        require((packet["role"],packet["stage"],packet["allegation_id"],packet["parent_charge"])
                ==(role,"r5_deferred_record","A01","C01")
                and r["view"]==digest(clean(packet,set()))
                and votes[role]["input_sha256"]==hashlib.sha256(json.dumps(
                    packet,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
                and actual["role"]==role and actual["tag"]==r["tag"] and actual["context"]==packet
                and votes[role]["ballot"]==actual["accepted_response"]==r["value"],
                "deferred ballot, party, phase or packet changed")
    return trial,dict(deferred_receipts=len(follow),deferred_proof=digest(follow))


def alternatives056(requests):
    """Check the native record of one seat, not whether its decision was favorable."""
    immutable={}
    seen=set()
    pairs=(("C01","C02"),("C03","C04"))
    first=requests[0]
    require(1<=len(requests)<=4,"unbounded alternative corrections")
    for n,r in enumerate(requests):
        raw=r["value"]
        require(r["tag"]=="private_count_ballot" and r["seat"]==first["seat"]
                and r["view"]==first["view"] and r["panel"]==first["panel"]
                and set(raw)=={"C01","C02","C03","C04"} and digest(raw) not in seen,
                "changed seat, packet or duplicate corrective ballot")
        seen.add(digest(raw))
        valid=[pair for pair in pairs if not all(raw[i]["decision"]=="guilty" for i in pair)]
        final=len(valid)==2 and all(raw[k]==v for k,v in immutable.items())
        require(final==(n==len(requests)-1),"invalid ending or second vote on a completed ballot")
        if not immutable:
            immutable={k:raw[k] for pair in valid for k in pair}
    return requests[-1]["value"]


def combined(c,requests):
    """Reconstruct compound ballots in native order. Do not count a receipt as a vote."""
    if c=="056":
        seats={}
        for item in requests:
            seats.setdefault((item["panel"],item["seat"]),[]).append(item)
        return {key:alternatives056(rows) for key,rows in seats.items()}
    cast,first = {},{}
    for n,r in enumerate(requests):
        seat,tag,raw = r["seat"],r["tag"],r["value"]
        key = r["panel"],seat
        if c in ("021","023"):
            charge = r["charge"]
            require(charge and not r["panel"],"split ballot missing count")
            k = seat,charge
            if tag=="verdict_selection":
                require(k not in first and charge not in cast.get(key,{}),"repeated juror choice")
                first[k] = raw
            else:
                require(tag=="verdict_findings" and k in first and r["prior"]==first[k],
                        "wrong juror or charge for findings")
                cast.setdefault(key,{})[charge] = dict(raw,**first.pop(k))
            continue
        if "replaces_view" in r:
            # Native 015/016 permit exactly one consistency correction. Keep both
            # wire receipts but only the final answer may be bound to this seat.
            # The first responses may now arrive as one independent panel.
            old = next((x for x in reversed(requests[:n]) if
                        (x["panel"],x["seat"])==key),{})
            require(c in ("015","016") and key in cast and tag=="round_jury"
                    and old.get("tag")==tag and old["seat"]==seat and old["panel"]==r["panel"]
                    and "replaces_view" not in old and old["view"]==r["replaces_view"]
                    and old["value"]!=raw and old["receipt"]!=r["receipt"],"unsolicited jury correction")
        else:
            require(key not in cast,"duplicate vote for panel and seat")
        if c in ("025","027","028"):
            vote = {}
            for count,v in raw["votes"].items():
                v = dict(v)
                if c!="028":
                    field = "element" if c=="025" else "name"
                    found = {x[field]:dict(fact_ids=x["fact_ids"],reason=x["reason"]) for x in v["findings"]}
                    require(len(found)==len(v["findings"]),"duplicate finding")
                    v["findings"] = found
                vote[count] = v
        elif c in ("041","042"):
            vote = {}
            for count,v in raw.items():
                v = dict(v)
                v["findings"] = dict(zip(v.pop("finding_keys"),v.pop("finding_values"),strict=True))
                vote[count] = v
        elif c in PANELS:
            vote = raw if c=="047" else raw["decisions"]
        elif c=="003":
            vote = dict(count1=raw["count1_11550a"],count2=raw["count2_602o"],reasoning=raw["reasoning"])
        else:
            vote = raw
        cast[key] = vote
    require(not first,"incomplete split ballot")
    return cast


def allegations(c,requests,state):
    """The counts and the separate findings in the same response both need a binding."""
    extra = {}
    for request in requests:
        raw = request["value"]["allegations"]
        if c=="025":
            normalized = {row["allegation_id"]:{k:row[k] for k in ("decision","fact_ids","reason")}
                          for row in raw}
            require(len(normalized)==len(raw),"repeated allegation")
        else:
            normalized = {}
            for key,row in raw.items():
                answers = {x["name"]:dict(fact_ids=x["fact_ids"],reason=x["reason"]) for x in row["findings"]}
                require(len(answers)==len(row["findings"]),"repeated allegation finding")
                normalized[key] = dict(row,findings=answers)
        extra[request["seat"]] = normalized
    require(extra==state["case_extension"]["court_state"]["allegation_votes"],
            "allegation ballots diverge from the independent replies")


def compare(c,state,events,ballots,cast):
    require(len(ballots)==len(cast),"ballot count differs from receipts")
    raw = state.get("case_extension",{}).get("court_state",{}).get("votes",{})
    if c not in EXPORTS+("003","004"):
        logged = [(e["meta"].get("panel_id"),e["actor"]) for e in events if e["kind"]=="jury_vote"]
        require(Counter(logged)==Counter(cast.keys()),"vote events/receipts do not agree")
    for (panel,seat),vote in cast.items():
        n = int(re.search(r"(\d+)$",seat)[1])
        if c in ("041","042"):
            require(ballots[seat]==vote,"independent vote differs from response")
        elif c=="004":
            require(ballots[n-1]==vote,"004 vote differs from ordered jury decision")
        elif c in PANELS:
            row, = [x for x in ballots if x["juror"]==seat and x["panel_id"]==panel]
            expected = dict(C01=vote["decision"],award_dollars=vote["award_dollars"]) if c=="047" else vote
            require(row==dict(expected,juror=seat,panel_id=panel),"panel decision differs from received vote")
        elif c=="003":
            # live_roles.jury_vote persists exactly a 300-character display preview.
            # Compare both complete votes and every displayed character, in seat order.
            # binding() signs the complete original reasoning and the native record.
            expected=dict(vote,juror=n,reasoning=vote["reasoning"][:300])
            require(ballots[n-1]==expected,"003 count ballot or preview mismatch")
        elif c in EXPORTS:
            require(dict(vote,juror=n) in ballots,"count ballot mismatch")
        else:
            native = raw[seat]
            require(native.get("ballot",native)==vote,"native ballot differs from returned vote")
            row, = [x for x in ballots if x["juror"]==n]
            require(all(row.get(k)==r["decision"] for k,r in vote.items()),"count projection diverged")


def binding(c,state,events,terminal,requests):
    if terminal["status"]=="agent_failure":
        require(not requests and terminal["failure"]["terminal_event_ids"],"invalid failure prefix")
        return dict(path="verified_attorney_failure",seats=0,receipts=0,
                    terminal_event_ids=terminal["failure"]["terminal_event_ids"],
                    proof=digest(terminal["failure"]))
    require(terminal["status"]=="completed","no outcome from an infrastructure incident")
    verdicts = [e for e in events if e["kind"]=="verdict"]
    annotations={}
    if c=="003":
        source = state["state"]["verdict"]
        require(len(verdicts)==1 and verdicts[0]["meta"]==source,"003 missing jury record")
        require(len(requests)==6 and source.get("juror_receipts")==[r["receipt"] for r in requests],
                "003 vote references are not the six ordered jury receipts")
        require(all(r["seat"]=="R_JUROR_"+str(i) and r["tag"]=="moore_juror_vote"
                     and r["panel"] is None for i,r in enumerate(requests,1)),"003 wrong ordered jury seats")
        previews=[dict(seat=r["seat"],receipt=r["receipt"],native_field="reasoning",display_characters=300,
                  characters=len(r["value"]["reasoning"]),full_sha256=digest(r["value"]["reasoning"]))
                  for r in requests if len(r["value"]["reasoning"])>300]
        if previews:
            annotations["native_previews"]=previews
        outcome = [source["count1_verdict"],source["count2_verdict"]]
        ballots = source["votes"]
        order = None
    else:
        flags = state["flags"]
        outcome = flags.get("verdict")
        ballots = flags.get("jury_votes") or []
        order = flags.get("court_termination") or flags.get("acquitted_by_1118") or flags.get("termination_reason")
        require(outcome or order,"no terminal disposition")
        if verdicts and c not in EXPORTS+("004",):
            meta = verdicts[-1]["meta"]
            actual = meta.get("dispositions",meta.get("result",meta.get("civil_verdict")))
            typed = flags.get("verdict_dispositions") or flags.get("civil_verdict")
            require(bool(actual) and actual in (outcome,typed),"verdict not bound to recorded result")
        if c in ("041","042") and ballots:
            require(verdicts[-1]["meta"]["counts"]==outcome,"jury result/count mismatch")
    merits=requests
    if c=="054":
        merits,details=deferred054(state,requests)
        annotations.update(details)
    else:
        require(not any(r["tag"]=="private_prior_ballot" for r in requests),"deferred ballot outside 054")
    cast = combined(c,merits)
    if terminal.get("jury_receipts"):
        require(terminal["jury_receipts"]=={r["seat"]:r["receipt"] for r in requests},
                "final delivery is not the last accepted ballot")
    require(len({r["receipt"] for r in requests})==len(requests),"reused ballot receipt")
    if ballots:
        require(cast and verdicts,"no terminal jury evidence")
        compare(c,state,events,ballots,cast)
        if c in ("025","027"):
            allegations(c,requests,state)
    else:
        require(not requests and order and (terminal.get("completion",{}).get("complete") or c=="004"),
                "no verified court order in lieu of jury")
    if not verdicts:
        verdicts = [e for e in events if e["kind"] in ("court_termination","terminal_order","judgment_of_acquittal")
                    or e.get("actor") in ("R_JUDGE","JUDGE") and "acquit" in str(e.get("meta",{}))]
    require(verdicts,"no recorded disposition event")
    ids = [e["event_id"] if "event_id" in e else "seq:"+str(e["seq"]) for e in verdicts]
    return dict(**annotations,path="jury" if cast else "court_order",seats=len(cast),receipts=len(requests),
                terminal_event_ids=ids,proof=digest(dict(case=c,requests=requests,ballots=ballots,
                    order=order,outcome=outcome,events=verdicts)))

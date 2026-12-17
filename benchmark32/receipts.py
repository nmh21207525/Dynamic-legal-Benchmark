"""Auditable model exchanges. Exports message bodies only, with no transport headers or keys."""
from __future__ import annotations
from .identity import owner,graders,lanes

import re
import zlib

from courtkit.util import digest,canonical,require,loads,sha,read
from . import LOCAL,LIVE,GRADERS,COST_MODE
from .boundary import check_job,BOUNDARY
from .models import Routes,Route
from .interactions004 import MAX_CORRECTIONS
from .contracts import wire_contract,unpack_reply,feedback
from .network import corrected,encode,check_json,assistant,WireIssue
from .protocols import pair,accounting,validate_usage,CHAT,RESPONSES
from .capacity import usage_issue
from .costs import sample,verify_observations

SUFFIX = "\nReturn only a JSON object conforming to this contract."


def routing(plan):
    if "unit" in plan:
        from .identity import manifest
        manifest(plan)
        if plan["kind"]==LOCAL:
            return Routes.isolated_unit(plan)
    if plan["kind"]==LOCAL:
        routes = Routes.offline(plan.get("offline_api","chat"))
        require(plan["models"]==loads(canonical({k:r.public() for k,r in routes.routes.items()}))
                and plan["cost_mode"]==COST_MODE,"changed local service profile")
    else:
        require(plan["kind"]==LIVE,"unknown run type")
        # Do not ask for any provider credential or a still-live authorization to check a past result.
        routes = Routes(LIVE,plan["routes"],Routes.validate_routes(plan))
        for route in routes.routes.values():
            route.check_client()
    require(routes.mapping==plan["routes"] and set(routes.routes)==set(plan["models"]),"model routing changed")
    return routes


def transcript(db,run,*,defer=False):
    """Stream one independent reply per slot, excluding provider metadata and raw failed messages."""
    calls = db.all("""SELECT c.slot,c.id,c.descriptor,a.proof FROM calls c LEFT JOIN accepted a ON c.id=a.id
        WHERE c.run=? AND c.slot NOT LIKE 'reserve/%' ORDER BY c.slot""",run)
    for item in calls:
        if defer:
            from .packs import PendingExchange
            def encode(item=item):
                return (canonical(exchange(db,item))+"\n").encode()
            yield item["slot"],PendingExchange(encode)
        else:
            yield item["slot"],exchange(db,item)


def exchange(db,item):
    desc = loads(item["descriptor"])
    if not item["proof"]:
        from .realtime import closure_row
        first=closure_row(db,item)
        if first["proof"]["disposition"]=="standby":
            slot="reserve/"+desc["slot"].split("/")[1]
            extra=db.one("""SELECT c.slot,c.id,c.descriptor,a.proof FROM calls c JOIN accepted a ON c.id=a.id
                          WHERE c.run=? AND c.slot=?""",desc["run"],slot)
            require(extra is not None,"missing required standby response")
            return dict(exchange(db,extra),standby_after=first)
        return first
    require(item["id"]==digest(desc),"unsettled exchange")
    proof = loads(item["proof"])
    if desc.get("transport")=="native-mcp":
        from .native_receipts import exchange as process
        return process(db,item)
    base = db.one("SELECT request FROM calls WHERE id=?",item["id"])[0]
    request = loads(zlib.decompress(base))
    attempts = []
    response = None
    for row in db.all("SELECT * FROM attempts WHERE id=? ORDER BY n",item["id"]):
        observation = loads(row["metrics"])
        if observation["correction"]:
            retry=db.one("SELECT payload FROM retry_bodies WHERE id=? AND n=?",item["id"],row["n"])
            require(retry and sha(zlib.decompress(retry[0]))==observation["sent_sha256"] and
                    zlib.decompress(retry[0])==corrected(zlib.decompress(base),observation["correction"],feedback(desc["case"],observation["correction_reason"])),
                    "modified retry request")
        if row["status"]!="received" and row["body"] is not None:
            cached=zlib.decompress(row["body"])
            require(sha(cached)==observation["wire_sha256"] and len(cached)==observation["captured_bytes"],
                    "failed response cache drift")
        attempts.append(dict(n=row["n"],token=row["token"],status=row["status"],metrics=observation,amount=row["amount"]))
        if proof["attempt"]==row["n"]:
            raw = zlib.decompress(row["body"])
            require(sha(raw)==proof["envelope"]==observation["wire_sha256"],"response cache drift")
            envelope = loads(raw)
            require(envelope["model"]==proof["model"] and sha(envelope["id"].encode())==proof["response_id"],
                    "backend identity changed")
            protocol=CHAT if "messages" in request else RESPONSES
            try:
                require(proof["protocol"]==protocol and not envelope.get("error"),"invalid accepted reply")
                spec=loads(pair(request)[0].rsplit("\n",1)[1])
                content=assistant(protocol,envelope,raw)
                audit={}
                response=unpack_reply(content,desc["role"],desc["operation"],spec["schema"],audit)
                require(audit["normalization"]==observation["normalization"],"changed normalization record")
                require(digest(response)==proof["reply"] and all(proof[k]==v for k,v in
                        accounting(envelope,protocol).items()),"raw response or usage changed")
            except WireIssue as exc:
                raise ValueError("incomplete accepted response") from exc
    return dict(descriptor=desc,request=request,assistant_content=content,response=response,proof=proof,attempts=attempts)


def settlement(client,item,kind=LOCAL):
    """Check metering against the receipt. Missing prices never prevent verification."""
    m,status=item["metrics"],item["status"]
    cap=m["capacity"]
    require(cap["reserved_input"]==cap["input_tokens"]+cap["framing_tokens"] and
            cap["reserved_output"]==client.reply and cap["context"]==client.context,
            "model capacity changed")
    expected=None
    if status=="received":
        usage=m["usage"]
        expected=[sample(usage)]
    elif "partial_usage" in m:
        u=m["partial_usage"]
        usage=dict(input=u.get("prompt_tokens"),output=u.get("completion_tokens"),
                   cached=u.get("cached_tokens"),reasoning=u.get("reasoning_tokens"))
        expected=[sample(usage,"failure")]
    else:
        usage=None
    if usage is not None:
        validate_usage(usage)
        require(not usage_issue(client,kind,usage["input"],usage["output"],usage=usage),"reported usage beyond limits")
        if "input_forecast_delta" in m:
            require(usage["input"] is not None and m["input_forecast_delta"]==usage["input"]-cap["reserved_input"],
                    "inconsistent input forecast delta")
    verify_observations(client,item,expected)


def validate(row,run,slot,plan,routes,context=None,*,incident=False):
    from .realtime import verify_time,validate_closure
    d,proof,body = row["descriptor"],row["proof"],row["request"]
    closed="closure" in row
    if "standby_after" in row:
        first=row["standby_after"]
        require(slot.startswith("turn/") and first["proof"]["disposition"]=="standby"
                and not closed and dict(d,slot=slot)==first["descriptor"] and body==first["request"],
                "backup changed the role, model, packet or authority")
        validate_closure(first,run,slot,plan,routes,context,failure=True)
        slot="reserve/"+slot.split("/")[1]
        require(first["closure"]["timing"]["start_wall_ns"]<=row["attempts"][-1]["metrics"]["timing"]["start_wall_ns"],
                "premature reserve decision")
    elif slot.startswith("reserve/"):
        require(incident,"standby without a prior timeout")
    if not closed and "timing" in plan:
        verify_time(d,row["attempts"][-1]["metrics"]["timing"],plan["kind"],"submitted")
    if d.get("transport")=="native-mcp":
        if closed:
            return validate_closure(row,run,slot,plan,routes,context,failure=incident)
        from .native_receipts import validate as verify_agent
        return verify_agent(row,run,slot,plan,routes,context)
    if plan.get("unit",{}).get("agent",{}).get("transport")=="native-mcp":
        require(d["role"]!="R_DEFENSE","HTTP cannot impersonate a native Agent")
    c,lawyer = owner(plan,run)
    track = slot.split("/")
    grade = track[0]=="grade"
    grader = track[1] if grade else None
    require((grade and len(track)==3 and grader in graders(plan) and (
            re.fullmatch("[0-3]",track[-1]) or plan.get("review_bytes") and
            re.fullmatch("read-[0-9]{4}-[0-3]",track[-1])))
        or (not grade and len(track)==2 and track[0] in ("turn","reserve") and int(track[1])>=0),"unknown slot")
    lane,client = routes.resolve(lawyer,d["role"],grader)
    ident = digest(d)
    original = canonical(body).encode()
    request_hash = sha(original)
    require(d["plan"]==digest(plan) and d["experiment"]==plan["experiment"] and d["case"]==c and
        d["version"]==plan["inputs"][c] and d["run"]==run and d["slot"]==slot and
        d["kind"]==plan["kind"] and d["route"]==lane and d["backend"]==client.name and
        d["model"]==body["model"]==client.model and d["settings"]==digest(client.public()) and
        d["request"]==request_hash and proof["id"]==ident and (closed or proof["model"] in client.accepts) and
        proof["reply"]==digest(row["response"]),"unbound model response")
    system,user = pair(body)
    prefix,spec = system.rsplit("\n",1)
    require(prefix.endswith(SUFFIX),"missing role contract")
    spec,values = loads(spec),loads(user)
    require(d["role"]==spec["role"] and d["operation"]==spec["operation"] and d["stage"]==values["stage"]
            and d["view"]==digest(values["input"]) and d["schema"]==digest(spec["schema"]),"wrong role or input")
    job = dict(stage=d["stage"],instructions=prefix.removesuffix(SUFFIX),context=values["input"],
               tag=d["operation"],role=d["role"],schema=spec["schema"],feedback=values.get("feedback",{} if grade else None))
    if not grade:
        job["projection"] = p = d["projection"]
        require(p["version"]==BOUNDARY and p["after"]==d["view"],"invalid role projection")
        check_job(job,c)
        if not closed:
            check_json(wire_contract(c,job),row["response"])
    require(d["job"]==digest(job) and encode(client,job)==original,"altered model packet")
    if closed:
        return validate_closure(row,run,slot,plan,routes,context,failure=incident)
    attempts = row["attempts"]
    require(attempts and len(attempts)==proof["attempt"]<=4 and
            [x["status"]=="received" for x in attempts]==[False]*(len(attempts)-1)+[True],"multiple adoptions")
    revision,hint = 0,None
    for i,item in enumerate(attempts,1):
        m = item["metrics"]
        require(m["protocol"]==client.protocol,"attempt protocol mismatch")
        actor=plan.get("role_clients",{}).get(d["route"])
        require(("codex" in m)==bool(actor),"client evidence missing or unsolicited")
        if actor:
            evidence=m["codex"]
            require(evidence["profile"]==digest(actor) and evidence["actor"]==d["role"],"actor binding drift")
            if item["status"]=="received":
                require(evidence.get("delivered") and evidence["tools"]==0 and
                        evidence["client_input"]==digest(pair(loads(corrected(original,revision,feedback(c,hint)))))
                        and evidence["model"]==client.model and evidence["effort"]==client.params["reasoning_effort"]
                        and evidence["content"]==sha(row["assistant_content"].encode()),
                        "native actor input or delivery mismatch")
        settlement(client,item,plan["kind"])
        require(item["n"]==i and m["correction"]==revision and item["token"]==digest([ident,revision]) and
                m["correction_reason"]==hint and revision<=(MAX_CORRECTIONS if c=="004" else 3) and
                m["sent_sha256"]==(sha(corrected(original,revision,feedback(c,hint))) if revision else request_hash),"attempt replay or correction mismatch")
        if item["status"] in ("malformed_completion","truncated_completion"):
            require(d["role"]!="R_DEFENSE" or item["status"]=="truncated_completion",
                    "counsel cannot retry a completed invalid decision")
            revision += 1
            hint=m["invalid_reason"]
            require((item["status"]=="truncated_completion")==(hint=="limit"),"false truncation reason")
        if i<len(attempts):
            require((item["status"]=="inflight" or m.get("uncertain")) and client.idem or
                    not m.get("uncertain") and m.get("retry"),"repeated ambiguous execution")
    last = attempts[-1]["metrics"]
    audit={}
    normalized=unpack_reply(row["assistant_content"],d["role"],d["operation"],spec["schema"],audit)
    require(digest(normalized)==proof["reply"] and last["normalization"]==audit["normalization"],
            "unbound assistant content or normalization")
    validate_usage(proof)
    require(proof["protocol"]==client.protocol and
            proof["effort_reported"] in (None,client.params.get("reasoning_effort")) and
            last["wire_sha256"]==proof["envelope"] and all(last["usage"][k]==proof[k]
            for k in ("input","output","cached","reasoning","response_id","model","protocol","effort_reported")),
            "receipt usage mismatch")
    return [d["job"],ident,proof["reply"]]


def verify_chain(records,terminal,plan,seen=None,charges=None,context=None,*,deadlines=None):
    routes = routing(plan)
    from .outcomes import ballot
    from . import ballot_time
    seat_clocks={}
    turns,grades,counts,votes = {},{},{},{}
    fingerprints = []
    seen=set() if seen is None else seen
    defense = {}
    for slot,row in records:
        triplet = validate(row,terminal["run"],slot,plan,routes,context)
        if deadlines is not None:
            from .timeout_proof import observe
            observe(deadlines,slot,row)
        if "closure" not in row:
            provider_id=row["proof"]["response_id"]
            require(type(provider_id) is str and re.fullmatch("[a-f0-9]{64}",provider_id) and
                    provider_id not in seen,"duplicate or invalid response id")
            seen.add(provider_id)
        calls=row.get("native",{}).get("upstream",[]) or row.get("closure",{}).get("native",{}).get("delivered",[])
        for call in calls:
            rid=sha(call["response"]["id"].encode())
            if "reused_compaction" in call:
                require(rid in seen,"missing original summary receipt")
                continue
            require(rid not in seen,"duplicate client model receipt")
            seen.add(rid)
        if charges is not None:
            if "standby_after" in row:
                first=row["standby_after"]
                charges.extend(dict(a,descriptor=first["descriptor"]) for a in first["attempts"])
            charges.extend(dict(a,descriptor=row["descriptor"]) for a in row["attempts"])
        d = row["descriptor"]
        counts[d["route"]] = counts.get(d["route"],0)+1
        if slot.startswith("turn/"):
            n = int(slot.split("/")[1])
            require(n not in turns,"duplicate turn")
            turns[n] = triplet
            if "timing" in plan:
                ballot_time.observe(seat_clocks,n,row)
            if d["role"]=="R_DEFENSE":
                defense[triplet[1]] = (n,d["stage"],triplet[2])
            if d["route"]=="juror" and "closure" not in row:
                packet = loads(pair(row["request"])[1])["input"]
                vote = ballot(d["role"],d["operation"],packet,row["response"],row["proof"])
                if vote is not None:
                    votes[n] = vote
            fingerprints.append((n,d["role"],d["stage"],d["operation"],d["view"],triplet[-1]))
        else:
            require(slot not in grades,"duplicate grade")
            grades[slot] = row
    ballot_time.verify(seat_clocks)
    count = terminal["calls"]["actions"]
    require(set(turns)==set(range(count)) and
            digest([turns[n] for n in range(count)])==terminal["calls"]["chain"],"hearing chain mismatch")
    if terminal["terminal"]["status"]=="agent_failure":
        failure = terminal["terminal"]["failure"]
        sequence = []
        for decision in failure["decisions"]:
            index,stage,value = defense[decision["receipt"]]
            require(stage==failure["terminal_stage"]==decision["stage"] and
                    value==decision.get("reply",decision.get("answer")),"unbound rejection evidence")
            sequence.append(index)
        consecutive = terminal["case"] in ("041","042")
        require(sequence==sorted(set(sequence)) and len(sequence)==(4 if consecutive else 3) and
                sequence[-1]==count-1 and (not consecutive or sequence==list(range(count-4,count))),
                "unverified lawyer failure sequence")
    return grades,[votes[k] for k in sorted(votes)],dict(role_requests=counts,decisions=count,behavior=digest(sorted(fingerprints)))

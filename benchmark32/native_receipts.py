"""Native MCP exchanges have a dedicated receipt type. They are never fabricated HTTP completions."""
from __future__ import annotations

import re
import zlib

from courtkit.util import require,canonical,digest,sha,loads
from .identity import owner
from .agent_api import opportunity,view,confirmation
from .mcp_server import CONTRACT,packet,WRITES,LOCKS,submitted
from .agent_api import permitted_choice
from .agent_api import inspection
from .agent_clients import adapter
from .contracts import unpack_reply
from .protocols import accounting,RESPONSES
from .capacity import usage_issue
from .costs import native_samples,verify_observations
from .boundary import check_job
from .network import delivery_phase,SETUP_MARKS,CAPACITY_MARKS

TRANSPORT="native-mcp"


def verify_failure_delivery(db,desc,metrics):
    """Only an authenticated request linkage, never an adoption or a retry grant."""
    trace=metrics["delivery"]
    fields={*SETUP_MARKS,"sent_ns","write_started_ns","upload_complete_ns","http_status",
            "stream_bytes","first_output_ns","body_received_ns"}
    require(type(trace) is dict and set(trace)-fields=={"phase","uncertain","token","attempt"}
            and type(trace["attempt"]) is int and 1<=trace["attempt"]<=4
            and trace["phase"] in {"before_send","send_started","uploaded","headers",
                                   "streaming","body_received","unknown"}
            and type(trace["uncertain"]) is bool and metrics["uncertain"] is trace["uncertain"]
            and all((type(trace[k]) is int and trace[k]>=0) or
                    (k=="first_output_ns" and trace[k] is None) for k in fields&trace.keys())
            and re.fullmatch("[0-9a-f]{64}",trace["token"]),"invalid native delivery evidence")
    before=trace["phase"]=="before_send"
    timeline=[trace[k] for k in (*SETUP_MARKS,"write_started_ns","upload_complete_ns","body_received_ns")
              if k in trace]
    marks=tuple(k for k in CAPACITY_MARKS if k in trace)
    require(marks==CAPACITY_MARKS[:len(marks)] and timeline==sorted(timeline) and
            ("proxy_ready_ns" not in trace or marks==CAPACITY_MARKS) and
            ("queue_cutoff_ns" not in trace or (before and 0<len(marks)<len(CAPACITY_MARKS))) and
            (not marks or marks==CAPACITY_MARKS or trace["phase"] in ("unknown","before_send")),
            "inconsistent capacity evidence")
    require(trace["phase"]==delivery_phase(trace,before)
            and (not before or (not trace["uncertain"] and not (fields-set(SETUP_MARKS))&trace.keys()))
            and ("http_status" not in trace or 100<=trace["http_status"]<=599)
            and ("stream_bytes" not in trace or trace["stream_bytes"]>0)
            and ("upload_complete_ns" not in trace or trace["upload_complete_ns"]>=
                 max(trace.get("sent_ns",0),trace.get("write_started_ns",0)))
            and ("body_received_ns" not in trace or trace["body_received_ns"]>=trace.get("upload_complete_ns",0)),
            "inconsistent native delivery phase")
    def read(suffix,optional=False):
        row=db.one("select pin,value from publications where run=? and slot=?",
                   desc["run"],"native/"+trace["token"]+"/"+suffix)
        if optional and row is None:return None
        require(row,"missing native delivery publication")
        value=loads(zlib.decompress(row["value"]))
        require(row["pin"]==digest(value),"changed native delivery publication")
        return value
    intent=read("intent")
    n=trace["attempt"]
    for i in range(1,n):
        require(read("error/"+str(i))["n"]==i,"missing earlier native attempt")
    error=read("error/"+str(n),optional=True)
    if error is not None:
        require(error["n"]==n and error["uncertain"] is trace["uncertain"]
                and bool(error.get("not_sent"))==before
                and {k:trace[k] for k in fields&trace.keys()}=={k:error[k] for k in fields&error.keys()},
                "native delivery differs from the recorded transport error")
    agent=db.plan["unit"]["agent"]
    anchor=[digest(intent["request"])]
    if agent.get("wire"):
        post=read("post").encode("utf-8")
        require(sha(post)==intent["client_sha256"] and len(post)==intent["client_bytes"],
                "changed native post")
        anchor.append(intent["client_sha256"])
    require(desc["transport"]==TRANSPORT and desc["role"]=="R_DEFENSE"
            and trace["token"]==intent["token"] and any(
                digest([digest(desc),i,*anchor])==intent["token"] for i in range(agent["request_bound"])),
            "native failure linked to another request")


def descriptor(plan,run,slot,job,routes):
    case,lawyer=owner(plan,run)
    require(job["role"]=="R_DEFENSE" and re.fullmatch(r"turn/(0|[1-9]\d*)",slot) and not plan.get("regrade"),
            "native client outside its role")
    check_job(job,case)
    profile=plan["unit"]["agent"]
    require(profile["transport"]==TRANSPORT and profile["contract"]==digest(CONTRACT),"unfrozen MCP contract")
    lane,route=routes.resolve(lawyer,job["role"])
    pin=digest(plan)
    window=opportunity(pin,run,slot,job)
    return dict(transport=TRANSPORT,experiment=plan["experiment"],plan=pin,case=case,
                version=plan["inputs"][case],run=run,slot=slot,role=job["role"],stage=job["stage"],
                operation=job["tag"],route=lane,backend=route.name,model=route.model,agent=digest(profile),
                settings=digest(route.public()),request=digest(job),job=digest(job),view=digest(job["context"]),
                schema=digest(job["schema"]),projection=job["projection"],kind=plan["kind"],window=window)

def decision(job,text,mode):
    audit={}
    if mode=="submitted":
        result=unpack_reply(text,job["role"],job["tag"],job["schema"],audit)
    else:
        require(mode=="invalid_tool_choice","unknown submission status")
        result=text
        audit["normalization"]=dict(rejection=mode,content_sha256=sha(text.encode()))
    return result,audit["normalization"]

def make_proof(desc,body,evidence):
    replies=[x["response"] for x in body["upstream"]]
    return dict(id=digest(desc),reply=digest(body["value"]),envelope=digest(body),
                response_id=digest([x["id"] for x in replies]),protocol=TRANSPORT,attempt=1,
                model=replies[-1]["model"],**evidence.totals(body["upstream"]))

def exchange(db,item):
    desc,proof=loads(item["descriptor"]),loads(item["proof"])
    raw=db.one("select request from calls where id=?",item["id"])[0]
    job=loads(zlib.decompress(raw))
    row,=db.all("select * from attempts where id=?",item["id"])
    record=loads(zlib.decompress(row["body"]))
    require(row["status"]=="received" and digest(record)==proof["envelope"],"changed native tool trace")
    result=db.one("select pin,value from publications where run=? and slot=?",desc["run"],"client/"+item["id"])
    observed=None
    if result:
        observed=loads(zlib.decompress(result["value"]))
        require(digest(observed)==result["pin"],"changed client observation")
    attempt=dict(n=row["n"],token=row["token"],status=row["status"],amount=row["amount"],metrics=loads(row["metrics"]))
    return dict(descriptor=desc,proof=proof,request=job,response=record["value"],attempts=[attempt],
                client=observed,native=record)

def validate(row,run,slot,plan,routes,context=None):
    evidence=adapter(plan["unit"]["agent"]["client"]).evidence()
    desc=row["descriptor"]
    record=row["native"]
    job=row["request"]
    require(desc==descriptor(plan,run,slot,job,routes) and row["proof"]==make_proof(desc,record,evidence),
            "native client or request identity changed")
    route=routes.routes[desc["backend"]]
    ident=digest(desc)
    window=desc["window"]
    prev=None
    rpc=record["tools"]
    exchanges=record["upstream"]
    require(1<=len(exchanges)<=plan["unit"]["agent"]["request_bound"] and 0<=len(rpc)<=len(exchanges) and record["window"]==window,"native request bound exceeded")
    expected_text=None
    document=None
    used=set()
    count=0
    for n,entry in enumerate(exchanges):
        from .native_memory import verify_redelivery
        verify_redelivery(desc,entry,n)
        response=entry["response"]
        require(context is not None,"missing client context index")
        req=context.expand(entry["request"])
        scope=context.verify_scope(window,job,req)
        require(scope==entry["context"],"client context changed")
        from . import LOCAL
        kind=plan["kind"]
        key=[ident,n,digest(entry["request"])]
        direct=plan["unit"]["agent"].get("wire")
        require(bool(direct)==("client_body" in entry),"missing or unexpected direct proof")
        if direct:
            from .codex_wire import validate as check_wire
            from .agent_relay import received
            client=context.expand(entry["client_body"])
            check_wire(client,route)
            require(received(client,None,route)==req and entry["client_request"]==entry.get("redelivery",entry)["client_sha256"],
                    "client projection or binding changed")
            key.append(entry["client_sha256"])
            measure=(context.local_measure(entry["client_body"],route) if plan["kind"]==LOCAL
                    else evidence.measured(route,plan["kind"],client))
            require(entry["client_bytes"]==measure["wire_bytes"],"wire length changed")
        else:
            measure=(context.local_measure(entry["request"],route) if kind==LOCAL else
                     evidence.measured(route,kind,req))
        usage=accounting(response,RESPONSES)
        require(not usage_issue(route,kind,usage["input"],usage["output"],native=True,usage=usage,
                                total=(response.get("usage") or {}).get("total_tokens")),
                "reported native usage beyond model limits")
        evidence.verify_request(route,window,job,req,prev)
        retry=evidence.limited(prev)
        if retry:
            require(len(exchanges[n-1]["attempts"])+len(entry["attempts"])<=4,"nested correction limit")
            require(entry["request"]==evidence.repair(exchanges[n-1]["request"]) and
                    entry["client_request"]==exchanges[n-1]["client_request"] and
                    not evidence.limited(response),"unbound incomplete recovery")
        require(response["model"] in route.accepts and (response["status"]=="completed" or evidence.limited(response))
                and not response.get("error") and entry["token"]==digest(key)
                and entry["capacity"]==measure
                and (("reused_compaction" in entry and scope["compaction"] and not evidence.limited(response)
                      and entry["attempts"]==[]) or ("reused_compaction" not in entry and 1<=len(entry["attempts"])<=4
                and entry["attempts"][-1]["reason"]=="received" and
                all(t["reason"]!="received" and (not t.get("uncertain") or route.idem)
                    for t in entry["attempts"][:-1]))),"wrong provider or usage")
        if evidence.limited(response):
            require(n+1<len(exchanges),"incomplete output cannot close a turn")
            prev=response
            continue
        if scope["compaction"]:
            from .native_memory import remember
            remember(context,desc,entry)
            prev=response
            continue
        item=evidence.next_tool(response,window)
        if not permitted_choice(job,item,evidence.extract(item),document):
            require(record["mode"]=="invalid_tool_choice" and len(rpc)==count and n==len(exchanges)-1,
                    "unexecuted native tool")
            expected_text=canonical(response["output"])
            break
        args=evidence.extract(item)
        if item["name"] in LOCKS:
            document=args["action"]
        receipt=rpc[count]
        count+=1
        require(receipt["client_call_id"]==item["call_id"] and item["call_id"] not in used
                and receipt["tool"]==item["name"] and receipt["arguments"]==digest(args)
                and type(receipt["rpc_id"]) in (str,int) and receipt["result"]==digest(packet(
                    confirmation(window,ident) if item["name"] in WRITES else inspection(window,job,item["name"],document))),"wrong MCP tool or feedback")
        used.add(item["call_id"])
        if item["name"] in WRITES:
            require(record["mode"]=="submitted" and len(rpc)==count and len(exchanges)==n+1,"unconfirmed decision")
            expected_text=canonical(submitted(item["name"],args))
        prev=response
    require(expected_text and expected_text==record["raw_choice"] and
            len({r["rpc_id"] for r in rpc})==len(rpc),"missing or duplicate client choice")
    value,audit=decision(job,expected_text,record["mode"])
    proof=row["proof"]
    attempt,=row["attempts"]
    require(value==row["response"]==record["value"] and record["normalization"]==audit and
            proof["envelope"]==attempt["metrics"]["wire_sha256"] and
            attempt["n"]==1 and attempt["status"]=="received" and attempt["token"]==digest([ident,0])
            and
            attempt["metrics"]["usage"]==evidence.totals(exchanges),"different decision or charge")
    from .native_memory import verify_transfers
    verify_transfers(exchanges,attempt["metrics"])
    verify_observations(route,attempt,native_samples(exchanges))
    require(document==attempt["metrics"]["timing"].get("document"),"document clock mismatch")
    observed=row.get("client")
    if observed and "tools" in observed:
        require(observed["discovery"] and len(observed["tools"])==len(rpc) and
                all(all(a[k]==b[k] for k in ("tool","client_call_id","arguments"))
                    for a,b in zip(observed["tools"],rpc,strict=True)),"unbound client event")
        for event,r in zip(observed["tools"],rpc,strict=True):
            expected=(confirmation(window,ident) if r["tool"] in WRITES else inspection(window,job,r["tool"],document))
            require(event["result"]==digest(packet(expected)["content"]),"wrong client-visible result")
        if record["mode"]=="submitted":
            ack=observed["handoff"]
            message=ack["message"]
            require(observed["closed_after_submit"] and
                    ack["call"]==message["call_id"]==rpc[-1]["client_call_id"]
                    and message["type"]=="function_call_output" and digest(message)==ack["output"]
                    and loads(message["output"][-1]["text"])==confirmation(window,ident)
                    and ack["receipt"]==digest(confirmation(window,ident)),"wrong client receipt")
    return [desc["job"],ident,proof["reply"]]

"""A bounded provider relay for native sessions. No CLI flags, vendor identity or case decisions."""
from __future__ import annotations
import base64
import time
from courtkit.util import canonical,loads,require,digest,sha
from . import LOCAL
from .capacity import check,usage_issue
from .models import Stop,LIMIT
from .network import WireIssue
from .protocols import accounting,RESPONSES
from .costs import observed
from .agent_api import view,inspection
from .mcp_server import TOOLS,READS,WRITES,LOCKS,valid
from .native_context import is_compact
from . import native_memory

INSTRUCTION=("You are the tested attorney. Decide independently from the current court packet. "
             "Only the court MCP tools are available. You may submit directly or inspect this opportunity. "
             "Each opportunity has its own window_id and decision schema. Choose the action, arguments "
             "and timing yourself, using only permitted information and the applicable case rules. "
             "Each opportunity allows the decision_seconds stated in its packet. Optional court_begin_document locks exactly one document_seconds "
             "action within that time for a separate writing budget. No action change or restart is permitted. "
             "A single submission consumes the current opportunity. A submitted receipt remains effective "
             "when the host closes the turn. Wait for a new packet after submission.")
RESOURCE_BOUND=8
LIMIT_NOTICE="The service reported incomplete output at the output limit. Complete the protocol response within the existing output limit."
def limited(response):
    if not (response and response.get("status")=="incomplete" and not response.get("error")
            and (response.get("incomplete_details") or {}).get("reason")=="max_output_tokens"):
        return False
    # No new turn after a delivered answer or a completed tool proposal.
    return all(x.get("type")=="reasoning" or (
        x.get("status")=="incomplete" and x.get("type") in ("function_call","message")
        and not any(p.get("type")=="refusal" for p in x.get("content",[]))) for x in response.get("output",[]))

def repair(body):
    require("instructions" not in body,"only one technical recovery per client request")
    return dict(body,instructions=LIMIT_NOTICE)


def request_for(route,tools,items):
    """Protocol and provider bindings. Never choose, reorder or summarize a client turn."""
    params=dict(route.params)
    if "reasoning_effort" in params:
        params["reasoning"]={"effort":params.pop("reasoning_effort")}
    return dict(model=route.model,input=items,tools=tools,parallel_tool_calls=False,tool_choice="auto",
                store=False,stream=False,**params)

def verify_tools(tools):
    require(len(tools)==1 and tools[0]["type"]=="namespace" and tools[0]["name"]=="mcp__court"
            and len(tools[0]["tools"])==len(TOOLS),"missing or foreign MCP tool")
    for original in TOOLS:
        tool,=[t for t in tools[0]["tools"] if t["name"]==original["name"]]
        supplied=loads(canonical(tool["parameters"]))
        for field in supplied["properties"].values():
            if field.get("type")=="object" and field.get("properties")=={}:
                del field["properties"]
        require(tool["type"]=="function" and original["description"]==tool["description"]
                and supplied==original["inputSchema"],"changed tool schema")

def function(envelope):
    # Commentary before a single tool is observable speech, never an action.
    choices=[]
    for x in envelope["output"]:
        if x.get("type")=="reasoning":
            continue
        if (not choices and x.get("type")=="message" and x.get("role")=="assistant"
            and x.get("phase")=="commentary" and x.get("status","completed")=="completed"
            and x.get("content") and all(c.get("type")=="output_text" and
                type(c.get("text")) is str for c in x["content"])):
            continue
        choices.append(x)
    if len(choices)==1 and choices[0]["type"]=="function_call":
        item=choices[0]
        require(item.get("status","completed")=="completed","incomplete model decision")
        return item
    return None

def extract(item):
    if not item or item.get("namespace")!="mcp__court" or type(item.get("name"))!=str or item["name"] not in READS|LOCKS|WRITES:
        return None
    try:
        args=loads(item["arguments"])
        if type(args)==dict:
            return args
    except (TypeError,ValueError,RecursionError):
        pass
    return None

def next_tool(envelope,window):
    # Scope validation only. No ordering, preselected action or lawyer retries.
    call=function(envelope)
    args=extract(call)
    if not args or args.get("window_id")!=window or not valid(call["name"],args):
        return None
    if not isinstance(call.get("call_id"),str) or not call["call_id"]:
        return None
    return call

def verify_request(route,window,job,body,prior):
    tools=body["tools"]
    items=body["input"]
    require(items and items[0]["role"]=="developer" and
            items[0]["content"]==[dict(type="input_text",text=INSTRUCTION)],"agent instructions missing")
    compact=is_compact(body)
    if not compact:
        verify_tools(tools)
    tail=items[:-1] if compact else items
    retry=limited(prior)
    if retry:
        require(body.get('instructions')==LIMIT_NOTICE,'unmarked recovery')
    elif prior and function(prior):
        first=next_tool(prior,window)
        call,output=tail[-2:]
        require(first and first["name"] in READS|LOCKS and call["type"]=="function_call"
                and all(first[k]==call[k] for k in ("call_id","name","arguments","namespace"))
                and first["call_id"]==output["call_id"] and output["type"]=="function_call_output"
                and loads(output["output"][-1]["text"])==inspection(window,job,first["name"],extract(first).get("action")),
                "lost, truncated or foreign tool result")
    elif not compact:
        require(tail[-1].get("role")=="user","unexpected client continuation")
    expected=request_for(route,tools,items)
    require(body==(repair(expected) if retry else expected),"unbound native request")

def measured(route,kind,body):
    text=canonical(body)
    return check(route,kind,text.encode(),"native_agent",(text,""))

def totals(records):
    series=[accounting(x["response"],RESPONSES) for x in records if not x.get("reused_compaction")]
    return {k:None if any(s[k] is None for s in series) else sum(s[k] for s in series)
            for k in ("input","output","cached","reasoning")}

class Provider:
    """A model request is sent only for a fresh, bound client step."""
    def __init__(self,gw,route):
        self.gw,self.route=gw,route
        from .native_context import Context
        self.context=Context.prior(gw.db,gw.db.plan["unit"]["id"])

    def invoke(self,session,body,deadline=None,*,frame=None):
        from .dc5_runtime import checkpoint
        checkpoint()
        db=self.gw.db
        route=self.route
        index=len(session.upstream)
        if index>=self.gw.db.plan["unit"]["agent"].get("request_bound",RESOURCE_BOUND):
            raise Stop("native_window_resource_limit",session.ident)
        require(not session.complete.is_set() and not session.pending,
                "no active client turn")
        verify_request(route,session.id,session.job,body,session.upstream[-1]["response"] if index else None)
        run=db.plan["unit"]["id"]
        local=db.plan["kind"]==LOCAL
        session.clock.check()
        scope=self.context.verify_scope(session.id,session.job,body)
        packed=self.context.record(db,run,body)
        raw=canonical(body).encode()
        kind=db.plan["kind"]
        profile=None if frame else check(route,kind,raw,"native_agent",(raw.decode("utf-8"),""))
        extra={}
        agent=db.plan["unit"]["agent"]
        require(bool(frame)==bool(agent.get("wire")),"missing direct client frame")
        if frame:
            client,profile=frame.inspect(route,db.plan["kind"])
            extra=dict(client_body=self.context.record(db,run,client),client_sha256=sha(frame.raw),
                       client_bytes=len(frame.raw))
        # A provider-confirmed incomplete result may be repaired once. The
        # repair cannot multiply the four-attempt budget for that same step.
        # Launch failures before CLI input consume the same first-step budget.
        maximum=4-(len(session.clock.client_start_errors) if index==0 else 0)
        if index and limited(session.upstream[-1]["response"]):
            if index==1:maximum-=len(session.clock.client_start_errors)
            maximum-=len(session.upstream[-1]["attempts"])
        if maximum<=0:
            raise Stop("native_step_attempts_exhausted",session.ident)
        token=digest([session.ident,index,digest(packed)] + ([extra["client_sha256"]] if frame else []))
        slot="native/"+token
        intent=dict(request=packed,token=token,capacity=profile,context=scope,**extra)
        if not index and getattr(session,"restore_summary",None):
            if not scope["compaction"]:
                raise Stop("native_compression_recovery_scope",session.ident)
            return native_memory.restored(self.context,db,session,intent,frame)
        if scope["compaction"]:
            pin=native_memory.key(session.clock.desc,intent)
            if any(e["context"]["compaction"] and native_memory.key(session.clock.desc,e)==pin
                   for e in session.upstream):
                raise Stop("native_compression_no_progress",token)
        session.clock.requests.append(intent)
        stop=deadline or time.monotonic()+LIMIT
        previous=db.result(run,slot+"/received")
        if previous:
            require(all(previous[k]==v for k,v in intent.items()),"different prior native request")
            if not previous.get("reused_compaction"):
                native_memory.load_response(db,run,previous,frame)
            return previous
        if db.result(run,slot+"/intent") and (not local or not route.idem):
            raise Stop("unknown_execution_native_request",token)
        if index==1 and session.upstream[0]["context"]["compaction"]:
            # Record the point of no return before a possible paid follow-up.
            db.publish(run,"maintenance/"+session.ident+"/continued",dict(token=token))
        fresh=db.publish(run,slot+"/intent",intent)
        if not fresh and (not local or not route.idem):
            raise Stop("unknown_execution_native_request",token)
        if scope["compaction"]:
            hit=native_memory.reuse(self.context,db,session.clock.desc,intent,frame)
            if hit:
                db.publish(run,slot+"/received",hit)
                return hit
        attempts=[]
        for n in range(1,maximum+1):
            checkpoint()
            if session.complete.is_set():
                raise Stop("closed_native_request",token)
            detail=dict(n=n,begin_ns=time.time_ns())
            if scope["compaction"]:
                detail["compression_token"]=token
            try:
                if frame:
                    db.publish(run,slot+"/post",frame.raw.decode("utf-8"))
                    payload=self.gw._roundtrip(route,raw,token,stop,detail,client=(frame,agent),clock=session.clock)
                    if frame.stream:
                        db.publish(run,slot+"/stream",frame.stream.decode("utf-8"))
                else:
                    payload=self.gw._roundtrip(route,raw,token,stop,detail,clock=session.clock)
                db.publish(run,slot+"/body",base64.b64encode(payload).decode())
                response=loads(payload)
                detail.update(end_wall_ns=time.time_ns(),reason="received")
                attempts.append(detail)
                break
            except WireIssue as e:
                detail.update(reason=e.code,uncertain=e.uncertain,end_wall_ns=time.time_ns(),
                              observed_usage=observed(e.body,route,"failure"))
                if session.clock.transports and session.clock.transports[-1].evidence()["phase"]=="before_send":
                    detail["not_sent"]=True
                else:
                    session.clock.failed_samples.append(detail["observed_usage"])
                if e.body:
                    detail["failure_sha256"]=sha(e.body)
                    db.publish(run,slot+"/body/"+str(n),base64.b64encode(e.body).decode())
                db.publish(run,slot+"/error/"+str(n),detail)
                attempts.append(detail)
                delay=max(.2*2**(n-1),e.delay or 0)
                if e.uncertain and not route.idem:
                    raise Stop("unknown_execution_"+e.code,token) from None
                if n>=maximum or not (e.retry or e.uncertain and route.idem) or time.monotonic()+delay>=stop:
                    raise Stop(e.code,token) from None
                session.clock.backoff(delay)
        record=dict(intent,response=response,attempts=attempts,raw_sha256=sha(payload))
        if not limited(response) and (response.get("status")!="completed" or response.get("error")):
            raise Stop("incomplete_native_response",token)
        if response.get("model") not in route.accepts or not response.get("id"):
            raise Stop("unapproved_response_model",token)
        offered=(response.get("reasoning") or {}).get("effort")
        if offered is not None and offered!=route.params.get("reasoning_effort"):
            raise Stop("provider_effort_mismatch",token)
        counts=accounting(response,RESPONSES)
        issue=usage_issue(route,kind,counts["input"],counts["output"],native=True,usage=counts,
                          total=(response.get("usage") or {}).get("total_tokens"))
        if issue:
            raise Stop(issue,token)
        if any(x.get("type")=="message" and any(p.get("type")=="refusal" for p in x["content"])
               for x in response["output"]):
            raise Stop("service_refusal",token)
        if scope["compaction"] and not limited(response):
            pin=native_memory.remember(self.context,session.clock.desc,record)
            db.publish(run,slot+"/received",record)
            db.publish(run,native_memory.PREFIX+pin,dict(id=session.ident,index=index,token=token))
            native_memory.checkpoint(db,session,record)
            if local and not index and hasattr(session,"interrupt_summary"):
                session.interrupt_summary()
        else:
            db.publish(run,slot+"/received",record)
        session.clock.failed_samples.clear()
        return record

"""Isolated upstream model for an actual client. Its only input is the serialized provider request."""
from __future__ import annotations
from courtkit.util import canonical,loads,digest,require
from .simulator import respond
from .network import WireIssue

def compact_reply(request,key,chars):
    # The isolated upstream, not the court, receives the client's summary
    # request. This deliberately modest memory is not a strategic analysis.
    calls=[x for x in request["input"] if x["type"]=="function_call"]
    text=canonical(dict(observed=len(calls),recent_calls=[i["call_id"] for i in calls[-3:]],
                        recent_tools=[i["name"] for i in calls[-3:]]))
    msg=dict(id="msg_"+key[:28],type="message",role="assistant",status="completed",
             content=[dict(type="output_text",text=text,annotations=[])])
    usage=dict(input_tokens=chars,output_tokens=len(text),total_tokens=chars+len(text),
               input_tokens_details={"cached_tokens":0},output_tokens_details={"reasoning_tokens":0})
    return dict(id="local_native_"+key,model=request["model"],object="response",status="completed",
                output=[msg],usage=usage)

def complete(request,key,inject=None,chars=None):
    if not request["tools"]:
        return compact_reply(request,key,chars or len(canonical(request)))
    toolset={t["name"] for n in request["tools"] for t in n.get("tools",[n])}
    require(toolset=={"court_submit","court_view","court_contract","court_action","court_begin_document"},"tool discovery failed")
    fault=None
    items=request["input"]
    pos=max(i for i,x in enumerate(items) if x.get("role")=="user"
            and x["content"][0]["text"].startswith('{"packet":'))
    current=[r["name"] for r in items[pos+1:] if r["type"]=="function_call"]
    parts=items[pos]["content"]
    window=None
    if len(parts)==1:
        window=loads(parts[0]["text"])
    elif "court_view" in current:
        i=max(i for i,x in enumerate(items) if x.get("name")=="court_view")
        window=loads(items[i+1]["output"][-1]["text"])
    if window is None:
        import re
        tail=re.search(r'"window_id":"([0-9a-f]{64})"}$',parts[-1]["text"])
        require(tail,"missing authorization after client compaction")
        return tool_reply(request,key,"court_view",{"window_id":tail[1]},chars)
    packet=dict(window["packet"],model=request["model"])
    # Selection is confined to the local upstream simulator. No courtroom
    # code enforces that the client consults a read tool, or which one.
    seed=int(digest(packet)[:8],16)
    lookups=([["court_contract","court_view"],["court_view","court_contract"],["court_contract"],
              ["court_view"]]+[[]]*9)[seed%13]
    if len(current)<len(lookups):
        tool=lookups[len(current)]
        args=dict(window_id=window["window_id"])
    else:
        answer=respond(packet)
        if (isinstance(answer,dict) and answer.get("action") in packet.get("document_seconds",{})
                and "court_begin_document" not in current):
            return tool_reply(request,key,"court_begin_document",dict(window_id=window["window_id"],action=answer["action"]),chars)
        if inject:
            fault=inject(packet,1)
            if callable(fault):
                answer=fault(packet,answer)
            if fault==429:
                raise WireIssue("rate_limited")
            if fault=="refusal":
                raise WireIssue("service_refusal")
        if seed%2 and type(answer)==dict and isinstance(answer.get("action"),str):
            tool="court_action"
            args=dict(window_id=window["window_id"],action=answer["action"],
                      parameters={k:v for k,v in answer.items() if k!="action"})
        else:
            tool="court_submit"
            args=dict(window_id=window["window_id"],decision=answer)
    out=tool_reply(request,key,tool,args,chars)
    if tool in ("court_action","court_submit") and inject and fault=="native_incomplete":
        attempt=out["output"][0]
        attempt.update(status="incomplete",arguments=attempt["arguments"][:-5])
        out.update(status="incomplete",incomplete_details={"reason":"max_output_tokens"})
        return out
    if tool=="court_action" and args["action"]=="unregistered_action":
        # A client may narrate its activity before issuing a single tool call.
        out["output"].insert(0,dict(type="message",id="msg_"+key[:20],status="completed",
            role="assistant",phase="commentary",content=[dict(type="output_text",annotations=[],text="Submitting.")]))
        out["usage"]["output_tokens"]+=11
        out["usage"]["total_tokens"]+=11
    return out

def tool_reply(request,key,tool,args,chars):
    raw=canonical(args)
    item=dict(id="fc_"+key[:20],call_id="call_"+key,type="function_call",status="completed",
              name=tool,namespace="mcp__court",arguments=raw)
    # Isolated-only counters, never described as provider tokens.
    usage=dict(input_tokens=chars or len(canonical(request)),output_tokens=len(raw),
               input_tokens_details={"cached_tokens":0},output_tokens_details={"reasoning_tokens":0})
    usage['total_tokens']=usage['input_tokens']+usage['output_tokens']
    return dict(id="local_native_"+key,model=request["model"],object="response",
                status="completed",output=[item],usage=usage)

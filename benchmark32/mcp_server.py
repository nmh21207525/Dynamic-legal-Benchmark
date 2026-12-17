"""Transport-neutral court tools over standard MCP stdio. No model, case engine, rubric or credentials."""
from __future__ import annotations
import json
import socket
import sys

VERSION="court.mcp.v3.3.realtime-30s"
REVISIONS=("2025-11-25","2025-06-18","2025-03-26","2024-11-05")
MAX_PACKET=64*1024*1024
WINDOW={"type":"string","description":"Opaque opportunity issued to this client for this turn."}
READS=frozenset(("court_view","court_contract"))
LOCKS=frozenset(("court_begin_document",))
WRITES=frozenset(("court_action","court_submit"))

def tool(name,description,**params):
    fields=dict(window_id=WINDOW,**params)
    return dict(name=name,description=description,
                inputSchema=dict(type="object",properties=fields,required=sorted(fields),additionalProperties=False),
                annotations=dict(readOnlyHint=name in READS,destructiveHint=False,
                                 idempotentHint=name in READS,openWorldHint=False))

TOOLS=[
    tool("court_view","Optionally inspect the current authorized packet, including the feedback available to you."),
    tool("court_contract","Optionally inspect the current decision schema and operation."),
    tool("court_begin_document","Irrevocably select one listed document action during the initial 30 seconds. Only that action can then be submitted, without restarting the writing clock.",
         action=dict(type="string",description="Exact eligible document action.")),
    tool("court_action","Select an action in a decision with an action field. This submits your choice and consumes this opportunity.",
         action=dict(type="string",description="Exact action you have chosen under the current schema."),
         parameters=dict(type="object",description="All remaining decision fields for this action, excluding action.")),
    tool("court_submit","Submit your complete decision in the current schema. This consumes the opportunity. No prior lookup is required.",
         decision=dict(type="object",description="Your complete decision, including its parameters."))]
SCHEMAS={t["name"]:t["inputSchema"] for t in TOOLS}
CONTRACT=dict(name="court",version=VERSION,transport="stdio",revisions=list(REVISIONS),tools=TOOLS,
              result=dict(court_begin_document=["window_id","locked_action","writing_seconds"],court_view=["window_id","packet"],court_contract=["window_id","schema","operation"],
                          court_action=["window_id","status","receipt"],court_submit=["window_id","status","receipt"]),
              errors=["unknown_tool","wrong_window","closed_window","invalid_arguments","duplicate_id",
                      "unauthorized","channel_closed","invalid_request"],
              side_effects={t["name"]:("none" if t["name"] in READS else "lock one action" if t["name"] in LOCKS else
                                       "one native attempt, including an invalid decision") for t in TOOLS})

def valid(name,args):
    if type(name)!=str or name not in SCHEMAS or type(args)!=dict:
        return False
    fields=SCHEMAS[name]["properties"]
    return (fields.keys()==args.keys() and all(type(args[k]) is
            (dict if s["type"]=="object" else str) for k,s in fields.items())
            and (name!="court_action" or "action" not in args["parameters"]))

def submitted(name,args):
    if name=="court_action":
        return dict(args["parameters"],action=args["action"])
    if name=="court_submit":
        return args["decision"]
    raise ValueError("not a submission")

def unique(pairs):
    result=dict(pairs)
    if len(result)!=len(pairs):
        raise ValueError("duplicate")
    return result

def invalid(_):
    raise ValueError("non-finite")

def parse(data):
    return json.loads(data,object_pairs_hook=unique,parse_constant=invalid)

def line(value):
    return (json.dumps(value,ensure_ascii=False,allow_nan=False,separators=(",",":"))+"\n").encode("utf-8")

def packet(data,error=False):
    return dict(content=[dict(type="text",text=line(data).decode().rstrip("\n"))],isError=error)

def deny(code):
    return packet(dict(code=code),True)

class Server:
    def __init__(self,handle):
        self.handle=handle
        self.phase="new"
        self.seen=set()

    def respond(self,obj):
        if type(obj)!=dict or obj.get("jsonrpc")!="2.0" or type(obj.get("method"))!=str:
            return dict(jsonrpc="2.0",id=None,error=dict(code=-32600,message="Invalid request"))
        method=obj["method"]
        params=obj.get("params",{})
        if "id" not in obj:
            if method=="notifications/initialized" and self.phase=="negotiated":
                self.phase="ready"
            return None
        rid=obj["id"]
        def error(code,message):
            return dict(jsonrpc="2.0",id=rid,error=dict(code=code,message=message))
        if type(rid) not in (int,str) or type(params)!=dict:
            return error(-32600,"Invalid request")
        if rid in self.seen:
            return error(-32600,"Duplicate request ID")
        self.seen.add(rid)
        if method=="initialize" and self.phase=="new":
            offered=params.get("protocolVersion")
            result=dict(protocolVersion=offered if offered in REVISIONS else REVISIONS[0],
                        capabilities=dict(tools=dict(listChanged=False)),serverInfo=dict(name="court",version=VERSION))
            self.phase="negotiated"
        elif method=="ping":
            result={}
        elif self.phase!="ready":
            return error(-32002,"Not initialized")
        elif method=="tools/list":
            result={"tools":TOOLS}
        elif method=="tools/call":
            name=params.get("name")
            args=params.get("arguments",{})
            if type(name)!=str or name not in SCHEMAS:
                result=deny("unknown_tool")
            elif set(params)-{"name","arguments","_meta"} or not valid(name,args):
                result=deny("invalid_arguments")
            else:
                result=self.handle(rid,name,args)
        else:
            return error(-32601,"Method not found")
        return dict(jsonrpc="2.0",id=rid,result=result)

def stdio(path,key):
    def invoke(rid,name,args):
        try:
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as conn:
                conn.settimeout(600)
                conn.connect(path)
                conn.sendall(line(dict(capability=key,id=rid,name=name,arguments=args)))
                with conn.makefile("rb") as stream:
                    data=stream.readline(MAX_PACKET+1)
                    if not data.endswith(b"\n") or len(data)>MAX_PACKET:
                        return deny("channel_closed")
                    return parse(data)
        except (OSError,ValueError):
            return deny("channel_closed")
    server=Server(invoke)
    while raw:=sys.stdin.buffer.readline(MAX_PACKET+1):
        if len(raw)>MAX_PACKET or not raw.endswith(b"\n"):
            return
        try:
            message=server.respond(parse(raw))
        except (ValueError,RecursionError,OverflowError):
            message=dict(jsonrpc="2.0",id=None,error=dict(code=-32700,message="Parse error"))
        if message is not None:
            sys.stdout.buffer.write(line(message))
            sys.stdout.buffer.flush()

if __name__=="__main__":
    stdio(sys.argv[1],sys.argv[2])

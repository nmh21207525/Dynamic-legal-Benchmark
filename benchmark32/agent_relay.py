"""Loopback-only Responses relay. Client-managed context and court-only capabilities."""
from __future__ import annotations
from http.server import BaseHTTPRequestHandler,ThreadingHTTPServer
import threading
import time
import secrets
from hashlib import sha256
from courtkit.util import require,digest,canonical,loads
from .agent_api import bind
from .agent_provider import INSTRUCTION,request_for,next_tool,extract,verify_tools
from .mcp_server import MAX_PACKET
from .native_context import is_compact
from .models import Stop,LIMIT
from .agent_provider import limited,repair

def events(response,item):
    data=bytearray()
    def send(name,**fields):
        payload=dict(type=name,**fields)
        data.extend(("event: "+name+"\ndata: "+canonical(payload)+"\n\n").encode())
    frame={k:response[k] for k in ("id","model","object","status","usage") if k in response}
    send("response.created",response=dict(frame,status="in_progress",output=[]))
    require(item in response["output"],"unbound client stream")
    for i,piece in enumerate(response["output"]):
        send("response.output_item.added",output_index=i,item=dict(piece,status="in_progress"))
        send("response.output_item.done",output_index=i,item=piece)
    send("response."+response["status"],response=response)
    return bytes(data)

def received(body,window,route):
    require(body["model"]==route.model and body["stream"] and not body.get("store"),"unexpected agent model")
    if route.params.get("reasoning_effort"):
        require(body.get("reasoning",{}).get("effort")==route.params["reasoning_effort"],
                "reasoning effort changed")
    tools=[x for x in body["tools"] if x.get("name")=="mcp__court"]
    if not is_compact(body):
        verify_tools(tools)
    # Preserve the client's own conversation, ordering, feedback, compaction
    # and decisions. Exclude only host bootstrap instructions, path metadata,
    # foreign capabilities, CLI installation IDs and transport headers.
    items=[]
    for x in body["input"]:
        role=x.get("role")
        if role=="developer":
            if x.get("content")==[dict(type="input_text",text=INSTRUCTION)]:
                items.append(x)
            elif any(c.get("text","").startswith(("<skills_instructions>","<permissions instructions>"))
                     for c in x.get("content",[])):
                continue
            else:
                items.append(x)
        elif role=="user" and x.get("content") and x["content"][0].get("text","").startswith(
                ("<environment_context>","<turn_aborted>")):
            # These are Codex's own OS details and the host's scope-close
            # notification. Neither came from the court or the attorney.
            continue
        else:
            items.append(x)
    return request_for(route,tools,items)

class Relay(ThreadingHTTPServer):
    address_family=__import__("socket").AF_INET
    allow_reuse_address=False
    def server_bind(self):
        bind(self.socket,self.server_address)
        self.server_address=self.socket.getsockname()
        self.server_name,self.server_port=self.server_address

    def __init__(self,provider):
        self.provider=provider
        self.active=None
        self.prefix="/"+secrets.token_hex(24)+"/v1"
        self.lock=threading.Lock()
        super().__init__(("127.0.0.1",0),Handler)
        self.worker=threading.Thread(target=self.serve_forever,args=(.05,),daemon=True)
        self.worker.start()

    def close(self):
        self.shutdown()
        self.server_close()
        self.worker.join(2)

    def handle_error(self,request,address):
        if self.active:
            self.active.fail(Stop("agent_relay_connection_lost"))

class Handler(BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"
    def log_message(self,*args):
        pass

    def reject(self,code=409):
        self.close_connection=True
        self.send_response(code)
        self.send_header("Content-Length","0")
        self.send_header("Connection","close")
        self.end_headers()

    def parse_request(self):
        # Capture the client's own header bytes in memory only. The request
        # line contains a local capability and never leaves this boundary.
        self.client_head=bytearray()
        stream=self.rfile
        class Lines:
            def readline(_,n):
                part=stream.readline(n)
                self.client_head.extend(part)
                if len(self.client_head)>65536:raise ValueError("large HTTP header")
                return part
        self.rfile=Lines()
        try:return super().parse_request()
        finally:self.rfile=stream
    def do_POST(self):
        server=self.server
        if self.path!=server.prefix+"/responses":
            return self.reject(404)
        if self.headers.get("Authorization") or self.headers.get("Transfer-Encoding"):
            return self.reject(400)
        current=server.active
        if not current:
            return self.reject()
        try:
            require(len(self.headers.get_all("Content-Length",[]))==1,"client length ambiguity")
            length=int(self.headers.get("Content-Length","0"))
            require(0<length<=MAX_PACKET,"native request too large")
            raw_client=self.rfile.read(length)
            require(len(raw_client)==length,"short client body")
            envelope=loads(raw_client)
            frame=None
            if getattr(server,"profile",{}).get("wire"):
                from .codex_wire import Frame
                frame=Frame(bytes(self.client_head),raw_client)
            with server.lock:
                if current is not server.active:
                    return self.reject()
                if getattr(server,"profile",{}).get("transport")=="codex-role":
                    require(frame and not current.started,"unplanned extra role inference")
                    current.started=True
                    current.clock.program("relay_input")
                    output=current.exchange(frame)
                    return self.stream(output)
                if current.complete.is_set():
                    if current.ack and current.rpc:
                        seq=envelope["input"][:-1] if is_compact(envelope) else envelope["input"]
                        call,out=seq[-2:]
                        require(call.get("type")=="function_call" and out.get("type")=="function_call_output"
                                and call["call_id"]==out["call_id"]==current.rpc[-1]["client_call_id"],
                                "acknowledgment does not match the issued call")
                        from .agent_api import confirmation
                        require(loads(out["output"][-1]["text"])==confirmation(current.id,current.ident),
                                "missing submission receipt")
                        current.handoff=dict(call=call["call_id"],output=digest(out),message=out,
                                             receipt=digest(confirmation(current.id,current.ident)))
                        current.received.set()
                        current.released.wait(5)
                    return self.reject()
                current.clock.program("relay_input")
                wire=received(envelope,current,server.provider.route)
                current.clock.check()
                deadline=time.monotonic()+LIMIT
                for attempt in range(2):
                    record=(server.provider.invoke(current,wire,deadline,frame=frame) if frame else
                            server.provider.invoke(current,wire,deadline))
                    raw=record["response"]
                    current.upstream.append(dict(record,client_request=sha256(raw_client).hexdigest()))
                    if not limited(raw):
                        break
                    if attempt or frame or time.monotonic()>=deadline:
                        raise Stop("native_output_limit",current.ident)
                    wire=repair(wire)
                if record["context"]["compaction"]:
                    # This is the client's own no-tools management request,
                    # never a courtroom choice. Only its upstream can answer.
                    current.clock.program("client_summary_apply")
                    item,=[x for x in raw["output"] if x["type"]=="message"]
                else:
                    from .agent_api import permitted_choice
                    item=next_tool(raw,current.id)
                    if not permitted_choice(current.job,item,extract(item),current.document):
                        current.adopt(canonical(raw["output"]),"invalid_tool_choice")
                        return self.reject(422)
                    current.clock.program("mcp_dispatch")
                    current.offer(item["call_id"],item["name"],extract(item))
                body=frame.stream if frame and frame.stream else events(raw,item)
            self.stream(body)
        except Exception as e:
            current.fail(e)
            self.reject(503)

    def stream(self,body):
        self.send_response(200)
        self.send_header("Content-Type","text/event-stream")
        self.send_header("Content-Length",str(len(body)))
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

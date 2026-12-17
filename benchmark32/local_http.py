"""Private HTTP/1.1 endpoint. Receives serialized messages, has no courtroom handle."""
from __future__ import annotations

from collections import Counter
from http.server import BaseHTTPRequestHandler
from pathlib import Path
import socket
import threading
import time
import re

from courtkit.util import loads, canonical, require, sha, atomic, digest
from .models import TEST_MODELS
from .protocols import pair,CHAT,RESPONSES,PATHS


def unpack(body):
    request = loads(body)
    require(request["model"] in TEST_MODELS.values() and request["stream"] is False,"unexpected local model")
    if "messages" in request:
        core={"model","messages","stream","response_format"}
        require(set(request) in (core,core|{"reasoning_effort","max_completion_tokens"}) and
                request["response_format"]=={"type":"json_object"},"unexpected chat protocol")
    else:
        require(set(request)=={"model","instructions","input","text","stream","store","reasoning","max_output_tokens"}
                and request["store"] is False and request["text"]=={"format":{"type":"json_object"}}
                and set(request["reasoning"])=={"effort"} and
                request["reasoning"]["effort"] in ("medium","high") and request["max_output_tokens"]>0,
                "unexpected Responses protocol")
    system,user=pair(request)
    instruction,contract=system.rsplit("\n",1)
    info=loads(contract)
    supplied=loads(user)
    require(set(supplied)<={"stage","input","feedback"} and set(info)=={"role","operation","schema"},
            "local service received side-channel fields")
    return dict(model=request["model"],instructions=instruction,**info,**supplied),system,user


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self,*args):
        pass

    def do_POST(self):
        n = int(self.headers["Content-Length"])
        require(0<n<64*1024**2 and self.path in {"/v1"+v for v in PATHS.values()} and
                "Authorization" not in self.headers,"unexpected local endpoint")
        body = self.rfile.read(n)
        key = self.headers["X-Local-Reference"]
        require(re.fullmatch("[0-9a-f]{64}",key),"missing local logical identity")
        require((self.path=="/v1/responses")==("input" in loads(body)),"wire endpoint mismatch")
        start=time.monotonic_ns()
        result = self.server.answer(key,body)
        end=time.monotonic_ns()
        elapsed=end-start
        if hasattr(self.server,"span"):
            self.server.span(loads(body)["model"],start,end)
        if result is None:
            self.close_connection = True
            return
        status,data,*cut = result
        self.send_response(status)
        self.send_header("Content-Type","text/event-stream" if data.startswith(b"event: ") else "application/json")
        self.send_header("Content-Length",str(len(data)))
        self.send_header("X-Isolated-Service-Ns",str(elapsed))
        self.end_headers()
        if cut:
            require(cut==["cut"],"unknown fault")
            self.wfile.write(data[:len(data)//2])
            self.close_connection=True
        else:
            self.wfile.write(data)


class Service:
    """Cache physical responses separately to test loss after the server commits."""
    def __init__(self, respond, *, path=None, fault=None, latency=0, compact_delay=0):
        self.respond = respond
        self.path = path
        self.fault = fault
        self.fixture_by_key = {}
        self.latency = latency
        self.compact_delay = compact_delay
        self.lock = threading.RLock()
        self.threads = []
        self.active = self.peak = 0
        self.history = Counter()
        self.meter = Counter()
        self.cached = {}
        self.tokens = {}
        self.locks = [threading.RLock() for _ in range(97)]
        self.problems = []

    def socket(self):
        client,server = socket.socketpair()
        def run():
            try:
                with server:
                    Handler(server,("private",0),self)
            except (ConnectionAbortedError,ConnectionResetError,BrokenPipeError):
                return
            except Exception as e:
                import traceback
                with self.lock:
                    self.problems.append((type(e).__name__,[(Path(x.filename).name,x.lineno)
                                          for x in traceback.extract_tb(e.__traceback__)]))
        thread = threading.Thread(target=run,daemon=True)
        thread.start()
        with self.lock:
            self.threads.append(thread)
        return client

    def _reply(self, key, body, packet, prefix, text, fault):
        stamp = sha(body)
        path = self.path/key[:2]/key if self.path else None
        with self.locks[int(key[:8],16)%len(self.locks)]:
            if path is not None and path.exists():
                data = path.read_bytes()
            else:
                data = self.cached.get(key)
            if data is not None:
                require(data[:64]==stamp.encode(),"idempotency collision")
                with self.lock:
                    self.meter["reconciled"] += 1
                return data[64:]
            model = packet["model"]
            output = self.respond(packet)
            if callable(fault):
                output = fault(packet,output)
            content = canonical(output)
            finish = "stop"
            if fault=="truncated":
                content,finish = content[:-1],"length"
            if fault=="length_valid":
                finish="length"
            if fault=="invalid_json":
                content = '{"broken"'
            if fault=="unexpected_eof":
                content = content[:-1]
            if fault=="bad_schema":
                content = "[]"
            with self.lock:
                # Test tokenizer: one Unicode code point per token. Record exact
                # static prefix hits, without exposing any peer's message text.
                cache_id = digest([model,prefix])
                cached = self.tokens.get(cache_id,0)
                self.tokens[cache_id] = len(prefix)
                self.meter["computed"] += 1
            request=loads(body)
            if "input" in request:
                status="completed" if finish=="stop" else "incomplete"
                part=(dict(type="refusal",refusal="declined") if fault=="refusal"
                      else dict(type="output_text",text=content,annotations=[]))
                response=dict(id="local-"+key,object="response",model=model,status=status,error=None,
                    incomplete_details=None if status=="completed" else {"reason":"max_output_tokens"},
                    reasoning=request["reasoning"],
                    output=[dict(type="reasoning",summary=[]),
                            dict(type="message",role="assistant",status=status,content=[part])],
                    usage=dict(input_tokens=len(text)+len(prefix),output_tokens=len(content),
                               input_tokens_details=dict(cached_tokens=cached),
                               output_tokens_details=dict(reasoning_tokens=0),
                               total_tokens=len(text)+len(prefix)+len(content)))
            else:
                response = dict(id="local-"+key,object="chat.completion",model=model,
                choices=[dict(index=0,message=dict(role="assistant",content=content),finish_reason=finish)],
                usage=dict(prompt_tokens=len(text)+len(prefix),completion_tokens=len(content),
                           prompt_tokens_details=dict(cached_tokens=cached)))
                if "reasoning_effort" in request:
                    response["reasoning_effort"]=request["reasoning_effort"]
                    response["usage"]["completion_tokens_details"]=dict(reasoning_tokens=0)
                if fault=="refusal":
                    response["choices"][0]["message"]["refusal"] = "declined"
            if fault=="wrong_model":
                response["model"] = "unexpected"
            data = canonical(response).encode()
            if path is None:
                self.cached[key] = stamp.encode()+data
            else:
                atomic(path,stamp.encode()+data)
            return data

    def bind_fixture(self,key,callback):
        """The private laboratory can scope a fault using only the existing opaque request key."""
        with self.lock:
            self.fixture_by_key[key]=callback

    def native(self,key,body,request):
        from .native_mock import complete
        from .network import WireIssue
        from .agent_provider import LIMIT_NOTICE
        require(("instructions" not in request or request["instructions"]==LIMIT_NOTICE) and
                request["model"] in TEST_MODELS.values() and request["stream"] is False and
                request["store"] is False and request["parallel_tool_calls"] is False and
                set(request)-{"instructions"}=={"model","input","stream","store","max_output_tokens","tools","tool_choice",
                               "parallel_tool_calls","reasoning"},"unknown isolated agent protocol")
        stamp=sha(body).encode()
        path=self.path/key[:2]/key if self.path else None
        with self.lock:
            self.active+=1
            self.peak=max(self.peak,self.active)
            self.meter["http"]+=1
            self.meter["native_http"]+=1
        try:
            if self.latency:
                time.sleep(self.latency)
            if self.compact_delay and not request["tools"]:
                # A slow, but complete, client summary (lab fault compact-slow).
                time.sleep(self.compact_delay)
            with self.locks[int(key[:8],16)%len(self.locks)]:
                data=path.read_bytes() if path and path.exists() else self.cached.get(key)
                if data is not None:
                    require(data[:64]==stamp,"changed native idempotency key")
                    with self.lock:self.meter["reconciled"]+=1
                    return 200,data[64:]
                try:
                    output=complete(request,key,self.fault,len(body.decode("utf-8")))
                except WireIssue as e:
                    if e.code=="service_refusal":
                        return 403,b'{"error":{"type":"refusal"}}'
                    if e.code=="rate_limited":
                        return 429,b'{"error":{"type":"rate_limited"}}'
                    raise
                payload=canonical(output).encode()
                with self.lock:self.meter["computed"]+=1
                if path is None:self.cached[key]=stamp+payload
                else:atomic(path,stamp+payload)
                return 200,payload
        finally:
            with self.lock:self.active-=1

    def direct(self,key,request):
        # Only the service fixture interprets the CLI's native envelope. The
        # isolated client, permission gate and completion parser stay identical.
        from .agent_relay import events,received
        from .codex_wire import validate
        from .models import Routes
        from .protocols import encode_pair
        model=request["model"]
        name,=[k for k,v in TEST_MODELS.items() if v==model]
        route=Routes.offline("responses").routes[name]
        if name in "AB":
            validate(request,route)
            data=canonical(received(request,None,route)).encode()
        else:
            parts=tuple(item["content"][0]["text"] for item in request["input"])
            validate(request,route,role=parts)
            data=encode_pair(route,parts)
        result=self.answer(key,data)
        if not result or result[0]!=200:return result
        code,answer,*flags=result
        try:
            obj=loads(answer)
            return (code,events(obj,obj["output"][-1]),*flags)
        except (ValueError,KeyError,IndexError):return result

    def answer(self,key,body):
        request=loads(body)
        if request.get("stream") is True:
            return self.direct(key,request)
        if "tools" in request:
            return self.native(key,body,request)
        packet,prefix,text = unpack(body)
        with self.lock:
            self.active += 1
            self.peak = max(self.peak,self.active)
            group = packet["model"],packet["role"],packet["operation"]
            self.history[group] += 1
            number = self.history[group]
            self.meter["http"] += 1
            inject=self.fixture_by_key.pop(key,self.fault)
        try:
            fault = inject(packet,number) if inject else None
            if self.latency:
                time.sleep(self.latency)
            if type(fault) is int:
                return fault,canonical({"error":{"code":"insufficient_quota" if fault==402 else "test"}}).encode()
            if fault=="disconnect":
                return None
            value = self._reply(key,body,packet,prefix,text,fault)
            if fault=="invalid_envelope":
                return 200,value[:-3]
            if fault=="cut_response":
                return 200,value,"cut"
            if fault=="lost_receipt":
                return None
            if type(fault) is float:
                time.sleep(fault)
            return 200,value
        finally:
            with self.lock:
                self.active -= 1

    def close(self):
        for th in self.threads:
            th.join(timeout=1)
        return dict(connections=len(self.threads),peak=self.peak,issues=self.problems,**self.meter)

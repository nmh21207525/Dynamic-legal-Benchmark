"""Anonymous, per-request reply paths to the independent terminal. No network credentials."""
from __future__ import annotations
import os
import socket
import struct
import time
from courtkit.util import canonical,loads,require,sha
from . import LIVE
from . import dc5_runtime as runtime
from .capacity import MAX_CAPTURE, MAX_RESPONSE
from .codex_wire import EDITION,ENDPOINT,from_sse
from .models import Stop
from .network import remaining, WireIssue, classify

def send(s,data):
    s.sendall(struct.pack("!I",len(data))+data)

def take(s,n):
    data=bytearray()
    while len(data)<n:
        part=s.recv(min(n-len(data),65536))
        if not part:raise EOFError
        data.extend(part)
    return bytes(data)

def receive(s,maximum):
    n,=struct.unpack("!I",take(s,4))
    require(n<=maximum,"broker frame too large")
    return take(s,n)

def transfer(pool,route,body,token,deadline,stat,capture,client):
    if not runtime.BRIDGE or not getattr(pool,"dc5",None):
        raise Stop("dc5_independent_entry_required")
    runtime.checkpoint()
    _,case,fd,_,_=runtime.BRIDGE
    require(pool.routing.kind==LIVE and pool.simulator is None and case==pool.dc5.case
            and pool.routing.routes[route.name]==route and not route.idem,"unbound broker")
    if route.name in pool.blocked:raise Stop(pool.blocked[route.name])
    if pool.routing.expires<=time.time():raise Stop("authorization_expired")
    route.check_client()
    if client:
        frame,profile=client
        require(frame.stream is None and profile["wire"]==EDITION and route.url==ENDPOINT
                and route.name in ("candidate","environment","reviewer"),"official client only")
        head,payload=frame.head,frame.raw
    else:
        require(route.name=="seed" and route.url=="https://ark.cn-beijing.volces.com/api/v3/responses",
                "reviewer only")
        head,payload=b"",body
    meta=dict(plan=pool.routing.plan_hash,token=token,route=route.name,deadline=deadline,
              trial=stat.get("n",stat.get("physical_attempt",1)))
    started=False
    with pool.lock:
        pool.created+=1
        stat.update(connection=pool.created,reused=False)
    try:
        s,peer=socket.socketpair()
        with s,peer:
            # The inherited endpoint is never visible to the CLI, MCP or case engine.
            ctrl=socket.socket(fileno=fd)
            try:
                runtime.checkpoint()
                ready=ctrl.sendmsg([b"D"],[(socket.SOL_SOCKET,socket.SCM_RIGHTS,struct.pack("i",peer.fileno()))],
                                   socket.MSG_DONTWAIT)
                require(ready==1,"broker handoff incomplete")
            finally:ctrl.detach()
            peer.close()
            s.settimeout(min(35,remaining(deadline)))
            for item in (canonical(meta).encode(),head,payload):send(s,item)
            if receive(s,8)!=b"READY":raise EOFError
            runtime.checkpoint()
            if pool.routing.expires<=time.time():raise Stop("authorization_expired")
            if client:stat.update(proxy_ready_ns=time.monotonic_ns(),transport=EDITION)
            if hasattr(stat,"begin_send"):stat.begin_send()
            started=True
            send(s,b"GO")
            delivered=False
            while True:
                s.settimeout(remaining(deadline))
                fields=loads(receive(s,4096))
                data=receive(s,MAX_CAPTURE)
                require(set(fields)<={"sent_ns","sent_wall_ns","upload_complete_ns","http_status",
                                      "stream_bytes","first_output_ns","body_received_ns","done","retry"},
                        "unrecognized transport metric")
                stat.update({k:v for k,v in fields.items() if k not in ("done","retry")})
                if "upload_complete_ns" in fields and not delivered:
                    delivered=True
                    if hasattr(stat,"delivered"):stat.delivered()
                if fields.get("done"):break
                require(not data,"unexpected intermediate content")
            require(delivered and stat["sent_ns"]<=stat["upload_complete_ns"]<=stat["body_received_ns"],
                    "invalid timing receipt")
            classify(stat["http_status"],data,fields["retry"])
            if len(data)>(route.max_response_bytes or MAX_RESPONSE):
                raise WireIssue("oversized_completion",body=data)
            if client:
                frame.stream=data
                stat.update(sse_bytes=len(data),sse_sha256=sha(data),tls_connections=1)
                data=from_sse(data)
            capture.append(data)
            return capture.snapshot(stat,True)
    except (OSError,EOFError,ValueError,KeyError,struct.error):
        if runtime.cancelled() and not started:raise Stop("dc5_stopped") from None
        raise WireIssue("official_transport_lost" if started else "official_auth_unavailable",
                        uncertain=started) from None
    finally:
        stat.update(end_ns=time.monotonic_ns(),end_wall_ns=time.time_ns())

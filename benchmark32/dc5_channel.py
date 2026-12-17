"""Anonymous, per-request reply paths to the independent terminal. No network credentials."""
from __future__ import annotations
import os
import socket
import struct
import time
from courtkit.util import canonical,loads,require,sha,digest,read
from .dc5_diagnostics import fields as diagnostics,eligible,STEPS,ALL,PREPARE,TERMINAL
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

def failure(gate,meta,case,stat,record):
    """A negative receipt is usable only before READY, for this exact trial."""
    key=digest([case,meta["token"],meta["trial"]])
    path=gate.root/("setup-"+key+".json")
    if not (set(record)==set(STEPS) and record["attempt_id"]==key and record["route"]==meta["route"]
            and record["attempt"]==meta["trial"] and record["case"]==case
            and record["delivery"]=="before_ready" and record["stage"] in PREPARE and record["reason"] in ALL
            and not {"write_started_ns","proxy_ready_ns","sent_ns","upload_complete_ns"}&stat.keys()
            and not os.path.lexists(gate.root/("wire-"+key+".json"))
            and read(runtime.private(path))==record):
        raise Stop("invalid_setup_receipt")
    stat["setup_failure"]={k:record[k] for k in STEPS if k not in ("attempt_id","case","route")}
    reason=record["reason"]
    if eligible(record["stage"],reason):
        if record["retryable"] is True:runtime.checkpoint()
        raise WireIssue("connect_error",retry=record["retryable"] is True)
    raise WireIssue(TERMINAL.get(reason,"transport_preparation_failed"))

def transfer(pool,route,body,token,deadline,stat,capture,client):
    if not runtime.BRIDGE or not getattr(pool,"dc5",None):
        raise Stop("dc5_independent_entry_required")
    runtime.checkpoint()
    gate,case,fd,_,_=runtime.BRIDGE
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
    setup_end=stat.setup_deadline() if hasattr(stat,"setup_deadline") else deadline
    if time.monotonic()>=setup_end:raise WireIssue("capacity_timeout")
    meta=dict(plan=pool.routing.plan_hash,token=token,route=route.name,deadline=deadline,setup_end=setup_end,
              trial=stat.get("n",stat.get("physical_attempt",1)))
    started=handed=ready_seen=False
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
                handed=True
                require(ready==1,"broker handoff incomplete")
            finally:ctrl.detach()
            peer.close()
            for item in (canonical(meta).encode(),head,payload):
                s.settimeout(min(35,remaining(setup_end)))
                send(s,item)
            s.settimeout(min(35,remaining(setup_end)))
            reply=receive(s,8)
            if reply==b"NOT_SENT":
                failure(gate,meta,case,stat,loads(receive(s,4096)))
            if reply!=b"READY":raise ValueError("unexpected readiness marker")
            ready_seen=True
            runtime.checkpoint()
            if time.monotonic()>=setup_end:raise WireIssue("cancelled_before_send")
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
                                      "stream_bytes","first_output_ns","body_received_ns","done","retry",
                                      "tls_connections","reused","proxy_reused","proxy_instance"},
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
                stat.update(sse_bytes=len(data),sse_sha256=sha(data))
                data=from_sse(data)
            capture.append(data)
            return capture.snapshot(stat,True)
    except (OSError,EOFError,ValueError,KeyError,struct.error) as exc:
        if runtime.cancelled() and not started:raise Stop("dc5_stopped") from None
        stage="client_return" if started else ("wait_go" if ready_seen else ("ipc_receive" if handed else "ipc_handoff"))
        diag=diagnostics(exc)
        stat["channel_error"]=dict(stage=stage,**diag)
        if not started and not ready_seen:
            if not handed and eligible(stage,diag["reason"]):
                raise WireIssue("connect_error",retry=True) from None
            path=gate.root/("setup-"+digest([case,token,meta["trial"]])+".json")
            if os.path.lexists(path):
                failure(gate,meta,case,stat,read(runtime.private(path)))
        raise WireIssue("official_transport_lost" if started else "unconfirmed_channel_setup",
                        uncertain=started) from None
    finally:
        stat.update(end_ns=time.monotonic_ns(),end_wall_ns=time.time_ns())

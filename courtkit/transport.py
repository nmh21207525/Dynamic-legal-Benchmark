"""In-process HTTP/1.1 over private Unix socket pairs. No resolver, bind or connect."""
from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass
import http.client
import os
import socket
import threading
import time
from .chronology import now

from .book import Action
from .util import canonical, digest, loads, require

MAX_BYTES=32*1024*1024
DEADLINE_S=600.0


@dataclass(frozen=True)
class Reply:
    status: int
    payload: dict
    retry_after: float=0
    # A fault script can advance a virtual clock without wall-time delays.
    virtual_s: float=0


def simulate(envelope, delay=0.0):
    """Shared deterministic fixture for one-shot and persistent clients."""
    if delay:
        time.sleep(delay)
    request=envelope["request"]
    identity=envelope["identity"]
    require(identity["request_sha256"]==digest(request),"mock request binding")
    return Reply(200,dict(identity=digest(identity),attempt=envelope["attempt"],
                          request_sha256=digest(request),output=request.get("fixture",{}),
                          usage={"input_bytes":len(canonical(request).encode()),"input_tokens":None,"cached_tokens":None}))


def envelope(a: Action,n,request):
    require(a.request_sha256==digest(request) and type(n) is int and n>0,"invalid request identity")
    return {"identity":asdict(a),"attempt":n,"request":request}


class Channel:
    def __init__(self, pool, key, number):
        self.pool=pool
        self.number=number
        self.key=key
        self.sock,peer=socket.socketpair()
        self.worker=threading.Thread(target=self.serve,args=(peer,),daemon=True,name=f"mock-http-{number}")
        self.worker.start()

    def serve(self, peer):
        with peer, peer.makefile("rb") as stream:
            try:
                while True:
                    first=stream.readline(128)
                    if not first:
                        return
                    require(first==b"POST /offline HTTP/1.1\r\n","wrong local operation")
                    headers=http.client.parse_headers(stream)
                    size=int(headers["content-length"])
                    require(0<=size<=MAX_BYTES,"request size")
                    env=loads(stream.read(size))
                    a=Action(**env["identity"])
                    require(a.request_sha256==digest(env["request"]),"wire digest")
                    require((os.getpid(),a.service,a.permission)==self.key,"wrong service or permission")
                    with self.pool.lock:
                        self.pool.observed.append(dict(connection=self.number,action=a.id,case=a.case,run=a.run,
                            role=a.role,permission=a.permission,service=a.service,attempt=env["attempt"],request=a.request_sha256))
                    try:
                        reply=self.pool.handler(env)
                        body=canonical(asdict(reply)).encode()
                    except Exception:
                        reply=Reply(500,{"error":"mock_environment"})
                        body=canonical(asdict(reply)).encode()
                    head=(f"HTTP/1.1 {reply.status} Local\r\nContent-Type: application/json\r\n"
                          f"Content-Length: {len(body)}\r\nConnection: keep-alive\r\n\r\n").encode("ascii")
                    peer.sendall(head+body)
            except (ConnectionError,OSError,ValueError,http.client.HTTPException):
                return

    def exchange(self, body, deadline, stamp=None):
        def expire():
            try:
                self.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        remaining=deadline-time.monotonic()
        if remaining<=0:
            raise TimeoutError("total deadline")
        self.sock.settimeout(remaining)
        stop=threading.Timer(remaining,expire)
        stop.daemon=True
        stop.start()
        try:
            if stamp is not None:
                stamp.update(start_s=now(),connection=self.number)
            self.sock.sendall((f"POST /offline HTTP/1.1\r\nHost: synthetic.invalid\r\nContent-Type: application/json\r\n"
                               f"Content-Length: {len(body)}\r\n\r\n").encode("ascii")+body)
            with http.client.HTTPResponse(self.sock) as response:
                response.begin()
                require(response.length is not None and response.length<=MAX_BYTES,"invalid local HTTP length")
                raw=response.read()
                if stamp is not None:
                    stamp["end_s"]=now()
                result=Reply(**loads(raw))
                require(result.status==response.status,"invalid status")
            if time.monotonic()>=deadline or result.virtual_s>=DEADLINE_S:
                raise TimeoutError("total deadline")
            return result
        except (OSError,http.client.HTTPException) as exc:
            if time.monotonic()>=deadline:
                raise TimeoutError("total deadline") from exc
            raise
        finally:
            if stamp is not None and "start_s" in stamp and "end_s" not in stamp:
                stamp["end_s"]=now()
            stop.cancel()

    def close(self):
        self.sock.close()
        self.worker.join(1)


class LocalHTTP:
    """Thread-safe stateless pool, separate channels for each privilege boundary."""

    def __init__(self, handler=simulate, *, reuse=True):
        self.handler=handler
        self.reuse=reuse
        self.pid=os.getpid()
        self.lock=threading.Lock()
        self.idle=defaultdict(list)
        self.observed=[]
        self.opened=0
        self.closed=False

    def send(self,a,n,request,timeout=DEADLINE_S,*,stamp=None):
        require(self.pid==os.getpid() and not self.closed,"stale process client")
        require(0<timeout<=DEADLINE_S,"unsafe timeout")
        start=time.monotonic()
        body=canonical(envelope(a,n,request)).encode()
        require(len(body)<=MAX_BYTES,"request too large")
        key=(self.pid,a.service,a.permission)
        with self.lock:
            if self.idle[key]:
                ch=self.idle[key].pop()
            else:
                self.opened+=1
                ch=Channel(self,key,self.opened)
        try:
            result=ch.exchange(body,start+timeout,stamp)
        except BaseException:
            ch.close()
            raise
        with self.lock:
            keep=self.reuse and not self.closed
            if keep:
                self.idle[key].append(ch)
        if not keep:
            ch.close()
        return result

    def close(self):
        with self.lock:
            self.closed=True
            pool=[c for channels in self.idle.values() for c in channels]
            self.idle.clear()
        for ch in pool:
            ch.close()

    def __enter__(self):
        return self

    def __exit__(self,*exc):
        self.close()

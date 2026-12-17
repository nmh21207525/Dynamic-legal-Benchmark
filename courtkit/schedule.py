"""One coordinator, independent fair queues and persisted cooldowns per service."""
from __future__ import annotations

import asyncio
from collections import deque
from contextlib import asynccontextmanager, nullcontext
from dataclasses import dataclass
import http.client
import os
from .chronology import now
from typing import Callable

from .book import Action, Blocked, Book
from .transport import LocalHTTP
from .util import IntegrityError, canonical, digest, loads, require


@dataclass(frozen=True)
class Task:
    action: Action
    request: dict
    tag: str
    check: Callable[[dict],None]


class Gate:
    def __init__(self, book, name, maximum, scale, events):
        require(type(maximum) is int and 1<=maximum<=32,"invalid synthetic capacity")
        self.book=book
        self.name=name
        self.maximum=maximum
        self.limit=maximum
        self.scale=scale
        self.cool=0
        self.pause=False
        self.streak=0
        self.active=0
        self.events=events
        self.waiters=deque()
        self.changed=asyncio.Condition()
        rec=book.row("SELECT * FROM capacities WHERE name=?",name)
        if rec:
            self.limit=min(rec["lim"],maximum)
            self.streak=rec["streak"]
            self.cool=rec["cool"]
            self.pause=bool(rec["pause"])

    def record(self,kind):
        self.book.db.execute("INSERT OR REPLACE INTO capacities VALUES(?,?,?,?,?)",
                             (self.name,self.limit,self.cool,self.streak,int(self.pause)))
        self.events.append(dict(time=now(),service=self.name,event=kind,capacity=self.limit,
                                pause=self.pause,retry_at=self.cool,active=self.active))

    async def resume_simulated_credit(self):
        async with self.changed:
            self.pause=False
            self.record("simulated_credit_restored")
            self.changed.notify_all()

    def throttle(self,retry):
        self.limit=max(1,self.limit//2)
        self.cool=max(self.cool,now()+max(5.0,retry)*self.scale)
        self.streak=0
        self.record("429")

    def success(self):
        if self.limit<self.maximum and now()>=self.cool:
            self.streak+=1
            if self.streak>=4:
                self.limit+=1
                self.streak=0
            self.record("success")

    @asynccontextmanager
    async def acquire(self, identity):
        token=object()
        async with self.changed:
            self.waiters.append(token)
            try:
                while True:
                    if self.pause:
                        raise Blocked("quota",identity)
                    delay=max(0,self.cool-now())
                    if self.waiters[0] is token and not delay and self.active<self.limit:
                        self.active+=1
                        self.waiters.popleft()
                        self.changed.notify_all()
                        break
                    try:
                        await asyncio.wait_for(self.changed.wait(),delay or None)
                    except TimeoutError:
                        pass
            except BaseException:
                self.waiters.remove(token)
                self.changed.notify_all()
                raise
        try:
            yield
        finally:
            async with self.changed:
                self.active-=1
                self.changed.notify_all()


class Scheduler:
    """Thread pool does I/O only. All ledger writes and validation stay on one event loop."""
    def __init__(self, book: Book, client: LocalHTTP, capacities, *, scale=1, throttle_attempts=3, serial_requests=False):
        require(0<scale<=1 and throttle_attempts>=1,"invalid simulator clock")
        self.book=book
        self.client=client
        require(type(serial_requests) is bool,"invalid diagnostic transport flag")
        self.throttle_attempts=throttle_attempts
        # Only the optional baseline measurement intentionally queues all
        # local transports, including simultaneous jurors and both graders.
        self.transport_turn=asyncio.Lock() if serial_requests else nullcontext()
        self.before=book.reconcile()
        self.events=[]
        self.trace=[]
        self.timings=[]
        self.pending={}
        self.hits=0
        self.coalesced=0
        self.book.db.execute("""CREATE TABLE IF NOT EXISTS capacities(
            name TEXT PRIMARY KEY,lim INTEGER,cool REAL,streak INTEGER,pause INTEGER)""")
        self.gates={s:Gate(book,s,k,scale,self.events) for s,k in capacities.items()}

    @staticmethod
    def verify(t,reply,n):
        require(isinstance(reply,dict) and reply.get("identity")==t.action.id and reply.get("attempt")==n and
                reply.get("request_sha256")==t.action.request_sha256,"receipt identity invalid")
        require(type(reply.get("output")) is dict and isinstance(reply.get("usage"),dict),"invalid response format")
        t.check(reply["output"])

    async def call(self,t):
        a=t.action
        require(a.service in self.gates and digest(t.request)==a.request_sha256,"unbound task")
        if a.id not in self.pending:
            job=asyncio.create_task(self._resolve(t))
            self.pending[a.id]=job
            job.add_done_callback(lambda f:self.pending.pop(a.id,None))
        else:
            self.coalesced+=1
            job=self.pending[a.id]
        output=await asyncio.shield(job)
        t.check(output)
        return loads(canonical(output))

    async def _resolve(self,t):
        a=t.action
        gate=self.gates[a.service]
        last=self.book.row("SELECT * FROM attempts WHERE id=? ORDER BY n DESC LIMIT 1",a.id)
        if last and last["status"]=="paused" and not gate.pause and last["error"]=="quota":
            with self.book.tx():
                self.book.db.execute("UPDATE attempts SET status='recoverable' WHERE id=? AND n=?",(a.id,last["n"]))
        if last and last["status"]=="retryable":
            await asyncio.sleep(max(0,last["retry_at"]-now()))
        response=self.book.resolve(a,lambda r:self.verify(t,r,last["n"]))
        if response is not None:
            self.hits+=1
            return response["output"]
        while True:
            queued=now()
            retry=False
            async with gate.acquire(a.id), self.transport_turn:
                # A limit / pause could have arrived while awaiting the optional
                # global turn. Requeue before reservation, never during delivery.
                if gate.pause:
                    raise Blocked("quota",a.id)
                if gate.cool>now():
                    continue
                admitted=now()
                n=self.book.reserve(a,t.request)
                self.book.sent(a,n)
                trace=dict(case_id=a.case,run_id=f"{a.experiment}/{a.version}/{a.run}",provider=a.service,role=a.role,tag=t.tag,logical_id=a.id,
                           attempt=n,input_bytes=len(canonical(t.request).encode()),cli_starts=0,transport="socketpair_http")
                stamp={}
                def log(status):
                    if "end_s" not in stamp:
                        return
                    trace.update(status=status,queue_s=max(0,admitted-queued),start_s=stamp["start_s"],end_s=stamp["end_s"])
                    event=dict(trace=trace,stage=a.stage,stream=a.stream,pid=os.getpid(),connection=stamp["connection"],
                               logical=a.logical,queued=queued,admitted=admitted,settled=now(),
                               preparation_s=max(0,stamp["start_s"]-admitted))
                    self.book.publish("timing",digest([a.id,n]),event)
                    self.timings.append(event)
                    self.trace.append(trace)
                try:
                    reply=await asyncio.to_thread(self.client.send,a,n,t.request,stamp=stamp)
                except (TimeoutError,ConnectionError,OSError,http.client.HTTPException) as exc:
                    reason="timeout_unknown" if isinstance(exc,TimeoutError) else "connection_unknown"
                    self.book.fail(a,n,reason,"unknown")
                    log(reason)
                    raise Blocked(reason,a.id) from exc
                if reply.status!=200:
                    refusal=dict(identity=a.id,attempt=n,request_sha256=a.request_sha256,status=reply.status,
                                 payload=reply.payload,retry_after=reply.retry_after,virtual_s=reply.virtual_s)
                if reply.status==429:
                    gate.throttle(reply.retry_after)
                    retry=n<self.throttle_attempts
                    self.book.fail(a,n,"rate_limited","retryable" if retry else "blocked",gate.cool,response=refusal)
                    log("rate_limited")
                    if not retry:
                        raise Blocked("rate_limited",a.id)
                elif reply.status!=200:
                    reason,state={
                        402:("quota","paused"),403:("refusal","blocked"),415:("unsupported","blocked"),
                        422:("invalid_request","blocked"),500:("environment","recoverable"),
                        504:("timeout_no_result","recoverable"),
                    }.get(reply.status,("service_unknown","unknown"))
                    # 500/504 only recover where this local fixture explicitly attests nonexecution.
                    if state=="recoverable" and reply.payload.get("executed") is not False:
                        state="unknown"
                    if reason=="quota":
                        gate.pause=True
                        gate.record("quota")
                    self.book.fail(a,n,reason,state,response=refusal)
                    log(reason)
                    raise Blocked(reason,a.id)
                else:
                    self.book.arrive(a,n,reply.payload)
                    try:
                        valid=self.book.resolve(a,lambda r:self.verify(t,r,n))
                    except (ValueError,TypeError,KeyError) as exc:
                        self.book.fail(a,n,"response_validation")
                        log("response_validation")
                        raise Blocked("response_validation",a.id) from exc
                    gate.success()
                    log("ok")
                    return valid["output"]
            # Retry goes back through the provider queue; no HTTP slot is held while waiting.
            if retry:
                await asyncio.sleep(max(0,gate.cool-now()))

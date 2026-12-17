"""A persistent official client for one role only. Every turn has exactly one authorized pair."""
from __future__ import annotations
from collections import OrderedDict
from contextlib import contextmanager
import threading
import time
from types import SimpleNamespace

from courtkit.util import require, canonical, digest, sha, loads
from .agent_codex import Codex
from .agent_relay import events
from .models import Stop
from .protocols import pair
from .network import WireIssue,assistant
from . import LOCAL
from .realtime import Expired

class Slot:
    def __init__(self,gw,profile,desc,route,payload,token,deadline,metrics,clock):
        self.gw=gw
        self.profile=profile
        self.desc,self.route=desc,route
        self.payload,self.texts,self.token=payload,pair(loads(payload)),token
        self.deadline,self.metrics,self.clock=deadline,metrics,clock
        self.failure=self.result=self.text=None
        self.started=False

    def fail(self,exc):
        if isinstance(exc,WireIssue):
            self.clock.recover()
        if self.failure is None:
            self.failure=exc

    def exchange(self,frame):
        # Offered by Codex through the private channel, never by a strategy script.
        db=self.gw.db
        request,measure=frame.inspect(self.route,db.plan["kind"],self.texts)
        # Save the actual frame measurement separately from the initial estimate.
        self.metrics["client_capacity"]=measure
        audit=self.metrics["codex"]
        audit.update(client_input=digest(self.texts),post_sha256=sha(frame.raw),
                     client_bytes=len(frame.raw),model=request["model"],
                     effort=request["reasoning"]["effort"],tools=0)
        key="codex/"+self.token+"/"+str(self.metrics["begin_ns"])
        db.publish(self.desc["run"],key+"/post",frame.raw.decode("utf-8"))
        data=self.gw._roundtrip(self.route,self.payload,self.token,self.deadline,self.metrics,
                                client=(frame,self.profile),clock=self.clock)
        self.clock.program("role_verification")
        obj=loads(data)
        self.result=data
        # No role can execute a tool, call another actor or expand its own dossier.
        if frame.stream:
            db.publish(self.desc["run"],key+"/stream",frame.stream.decode("utf-8"))
        if obj.get("model") not in self.route.accepts:
            raise WireIssue("unapproved_response_model",body=data)
        self.text=assistant(self.route.protocol,obj,data)
        out=next(it for it in obj["output"] if it["type"]=="message")
        return frame.stream or events(obj,out)

class Actor(Codex):
    def run(self,slot):
        self.deadline=slot.deadline
        self.history.clear()
        self.calls+=1
        route=slot.route
        require(self.provider.route==route and self.endpoint.active is None and not self.resume,
                "actor context unexpectedly inherited")
        instruction,packet=slot.texts
        th=self.ask("thread/start",dict(cwd=str(self.room),model=route.model,modelProvider="court_relay",
                    approvalPolicy="never",sandbox="read-only",baseInstructions=instruction,
                    developerInstructions="",ephemeral=True,allowProviderModelFallback=False))
        effort=route.params["reasoning_effort"]
        require(th["model"]==route.model and th["modelProvider"]=="court_relay"
                and th["reasoningEffort"]==effort and th["approvalPolicy"]=="never",
                "role route changed")
        tid=th["thread"]["id"]
        audit=slot.metrics["codex"]
        audit.update(thread=digest(tid),client_pid=self.process.pid,ordinal=self.calls,
                     startup_s=self.startup_s if self.calls==1 else 0)
        self.active_slot=self.relay.active=slot
        try:
            prompt=dict(type="text",text=packet,text_elements=[])
            turn=self.ask("turn/start",dict(threadId=tid,input=[prompt],effort=effort))["turn"]["id"]
            seen=[]
            while True:
                if slot.failure:raise slot.failure
                obj=self.history.pop(0) if self.history else self.event()
                p=obj.get("params",{})
                m=obj.get("method")
                if p.get("threadId")!=tid:continue
                if m=="item/completed":
                    it=p["item"]
                    require(it["type"] in ("userMessage","agentMessage","reasoning"),
                            "unexpected role capability")
                    if it["type"]=="agentMessage":
                        require(p["turnId"]==turn,"wrong actor turn")
                        seen.append(it["text"])
                if m=="error" and not p.get("willRetry"):
                    if slot.failure:raise slot.failure
                    raise Stop("actor_delivery_failed")
                if m=="turn/completed" and p["turn"]["id"]==turn:
                    if slot.failure:raise slot.failure
                    require(p["turn"]["status"]=="completed" and slot.result is not None
                            and seen==[slot.text],"unbound CLI role completion")
                    slot.clock.check()
                    slot.arrived=slot.clock.now()
                    audit.update(delivered=True,content=sha(slot.text.encode()))
                    return slot.result
        finally:
            self.active_slot=self.relay.active=None
            # A fresh thread on the same process carries the next frozen pair.
            # No transcript or identity is shared between independent actors.
            if (not slot.failure and slot.clock.status=="open" and self.process and
                    self.process.poll() is None and time.monotonic()<self.deadline):
                self.deadline=min(self.deadline,time.monotonic()+2)
                try:self.ask("thread/unsubscribe",dict(threadId=tid))
                except Exception:self.retire=True

# Actor prompts are complete, ephemeral and tool-free. Keep hot identities
# alive, but retire idle witnesses before opening another large client.
MAX_RESIDENT=16

class Actors:
    def __init__(self,gw):
        self.gw=gw
        self.lock=threading.Lock()
        self.available=threading.Condition(self.lock)
        self.locks={}
        self.clients=OrderedDict()
        self.leased=0
        self.closed=False
        self.started=0

    @contextmanager
    def acquire(self,key,profile,route,deadline):
        with self.available:
            from .dc5_runtime import checkpoint
            limit=min(deadline,time.monotonic()+55)
            while not self.closed and self.leased>=MAX_RESIDENT:
                checkpoint()
                left=limit-time.monotonic()
                if left<=0:raise WireIssue("capacity_timeout")
                self.available.wait(min(.05,left))
            checkpoint()
            require(not self.closed,"actor pool already closed")
            cli=self.clients.pop(key,None)
            cold=None
            if cli is None and self.leased+len(self.clients)>=MAX_RESIDENT:
                _,cold=self.clients.popitem(last=False)
            self.leased+=1
        try:
            if cold is not None:cold.close()
            if cli is None:
                cli=Actor(profile,SimpleNamespace(gw=self.gw,route=route))
                with self.lock:self.started+=1
            yield cli
        finally:
            with self.available:
                retire=cli is not None and (self.closed or getattr(cli,"retire",False))
                if cli is not None and not retire:self.clients[key]=cli
                self.leased-=1
                self.available.notify_all()
            if retire:cli.close()

    def call(self,profile,desc,route,payload,token,deadline,metrics,clock):
        key=(desc["run"],desc["route"],desc["role"])
        with self.lock:
            mutex=self.locks.setdefault(key,threading.Lock())
        slot=Slot(self.gw,profile,desc,route,payload,token,deadline,metrics,clock)
        # A role client has no inherited conversation. Its normal Gateway
        # attempt loop owns retirement, backoff and the four-attempt cap.
        start=clock.now()
        try:return self._run(slot,key,mutex,profile,route,deadline,clock)
        except (Stop,OSError,EOFError) as exc:
            from .dc5_diagnostics import fields,eligible
            if slot.started or slot.failure or slot.result is not None or "sent_ns" in metrics:raise
            if isinstance(exc,Stop) and exc.cause!="agent_client_exit":raise
            info=fields(EOFError() if isinstance(exc,Stop) else exc)
            elapsed=max(0,clock.now()-start)
            metrics["client_error"]=dict(stage="client_channel",elapsed_ns=elapsed,**info)
            if not eligible("client_channel",info["reason"]):raise
            if clock.start is None:clock.before_delivery+=elapsed
            if clock._limit("technical")<clock.excluded["technical"]:
                raise Stop("technical_window_exhausted") from None
            raise WireIssue("connect_error",retry=True) from None

    def _run(self,slot,key,mutex,profile,route,deadline,clock):
        with mutex,self.acquire(key,profile,route,deadline) as cli:
            try:
                result=cli.run(slot)
                clock.arrival=slot.arrived
                return result
            except Expired:
                cli.retire=True
                if slot.result:
                    clock.partial=slot.result
                raise
            except Exception:
                cli.retire=True
                if slot.failure:
                    raise slot.failure
                if slot.result is not None:
                    raise WireIssue("unverified_role_delivery",uncertain=True,body=slot.result) from None
                if "sent_ns" in slot.metrics:
                    raise WireIssue("unconfirmed_role_delivery",uncertain=True) from None
                raise

    def close(self):
        from concurrent.futures import ThreadPoolExecutor
        with self.available:
            self.closed=True
            idle=list(self.clients.values())
            self.clients.clear()
            self.available.notify_all()
        with ThreadPoolExecutor(max_workers=8) as threads:
            list(threads.map(lambda c:c.close(),idle))

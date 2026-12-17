"""One writer per experiment. Durable intents, raw response bodies and atomic adoption."""
from __future__ import annotations
from .identity import owner,graders,lanes

from contextlib import contextmanager
import os
from pathlib import Path
import sqlite3
import threading
import time
import zlib

from courtkit.util import canonical, digest, loads, require, sha
from . import LIVE, LOCAL
from .models import Stop, LIMIT
from .realtime import Expired,new_clock,previous_timeout,timed_out,TECH,TOOLS
from .interactions004 import CORRECTABLE, MAX_CORRECTIONS
from .contracts import wire_contract, feedback
from .conditions import disk_check
from .costs import observe,observed,sample,BEFORE_SEND
from .network import failed_usage,delivery_phase,SETUP_MARKS
from .capacity import check as check_capacity,usage_issue
from .network import messages, envelope, decode, corrected, WireIssue, Capture

DDL = """
CREATE TABLE IF NOT EXISTS meta (id TEXT PRIMARY KEY, data TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS calls (
 id TEXT PRIMARY KEY, run TEXT NOT NULL, slot TEXT NOT NULL, descriptor TEXT NOT NULL,
 request BLOB NOT NULL, UNIQUE(run,slot));
CREATE TABLE IF NOT EXISTS attempts (
 id TEXT NOT NULL, n INTEGER NOT NULL, token TEXT NOT NULL, status TEXT NOT NULL,
 metrics TEXT NOT NULL, amount INTEGER, body BLOB, PRIMARY KEY (id,n),
 FOREIGN KEY (id) REFERENCES calls(id));
CREATE TABLE IF NOT EXISTS retry_bodies (
 id TEXT NOT NULL, n INTEGER NOT NULL, payload BLOB NOT NULL, PRIMARY KEY(id,n),
 FOREIGN KEY (id,n) REFERENCES attempts(id,n));
CREATE TABLE IF NOT EXISTS accepted (
 id TEXT PRIMARY KEY, n INTEGER NOT NULL, proof TEXT NOT NULL,
 FOREIGN KEY (id,n) REFERENCES attempts(id,n));
CREATE TABLE IF NOT EXISTS receipt_owners (
 response_id TEXT PRIMARY KEY, id TEXT UNIQUE NOT NULL REFERENCES calls(id));
CREATE TABLE IF NOT EXISTS publications (
 run TEXT NOT NULL, slot TEXT NOT NULL, pin TEXT NOT NULL, value BLOB NOT NULL, PRIMARY KEY(run,slot));
CREATE INDEX IF NOT EXISTS attempt_tokens ON attempts(token);
"""


def pack(obj):
    return zlib.compress(canonical(obj).encode(),1)


def unpack(blob):
    return loads(zlib.decompress(blob))


class Ledger:
    def __init__(self,path,plan):
        self.path = Path(path)
        self.plan = plan
        self.pin = digest(plan)
        self.lock = threading.RLock()
        self.stripes = [threading.RLock() for _ in range(257)]
        self.db = sqlite3.connect(self.path,check_same_thread=False,timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("PRAGMA journal_mode=WAL; PRAGMA synchronous=FULL; PRAGMA foreign_keys=ON;"+DDL)
        with self.lock,self.db:
            old = self.db.execute("SELECT data FROM meta WHERE id='plan'").fetchone()
            if old:
                require(old[0]==canonical(plan),"experiment already pinned to a different plan")
            else:
                self.db.execute("INSERT INTO meta VALUES('plan',?)",(canonical(plan),))

    def close(self):
        with self.lock:
            self.db.close()

    def one(self,sql,*args):
        with self.lock:
            return self.db.execute(sql,args).fetchone()

    def all(self,sql,*args):
        with self.lock:
            return self.db.execute(sql,args).fetchall()

    def publish(self,run,slot,value):
        blob = pack(value)
        pin = digest(value)
        with self.lock,self.db:
            old = self.result(run,slot)
            if old is not None:
                require(digest(old)==pin,"conflicting publication "+slot)
                return False
            self.db.execute("INSERT INTO publications VALUES(?,?,?,?)",(run,slot,pin,blob))
            return True

    def result(self,run,slot):
        row = self.one("SELECT pin,value FROM publications WHERE run=? AND slot=?",run,slot)
        if row:
            data = unpack(row["value"])
            require(digest(data)==row["pin"],"corrupt published record")
            return data

    def open_attempt(self,ident,n,token,stat,desc,body,payload):
        # Persist the exact delivery intent before HTTP. Cost only exists after observation.
        packed=zlib.compress(body,1) if n==1 else None
        modified=zlib.compress(payload,1) if stat["correction"] else None
        header,measures=canonical(desc),canonical(stat)
        with self.lock:
            with self.db:
                row=self.one("SELECT id,descriptor FROM calls WHERE run=? AND slot=?",desc["run"],desc["slot"])
                if row:
                    require(row["id"]==ident and row["descriptor"]==header,
                            "request replay diverged at "+desc["run"]+" "+desc["slot"])
                else:
                    require(n==1,"lost prior intent")
                    self.db.execute("INSERT INTO calls VALUES(?,?,?,?,?)",
                                    (ident,desc["run"],desc["slot"],header,packed))
                self.db.execute("INSERT INTO attempts VALUES(?,?,?,'inflight',?,NULL,NULL)",
                                (ident,n,token,measures))
                if modified is not None:
                    self.db.execute("INSERT INTO retry_bodies VALUES(?,?,?)",(ident,n,modified))

    def _claim(self,ident,proof):
        # Re-entry of a settled logical action is handled by reuse(). A provider
        # receipt must never become evidence for a second action or another room.
        owner=self.one("SELECT id FROM receipt_owners WHERE response_id=?",proof["response_id"])
        if owner and owner[0]!=ident:
            return False
        if not owner:
            self.db.execute("INSERT INTO receipt_owners VALUES(?,?)",(proof["response_id"],ident))
        return True

    def finish(self,ident,n,code,stat,body=None,*,proof=None):
        packed=zlib.compress(body,1) if body is not None else None
        measures=canonical(stat)
        with self.lock:
            with self.db:
                cur = self.db.execute("""UPDATE attempts SET status=?,metrics=?,body=?,amount=?
                    WHERE id=? AND n=? AND status='inflight'""",
                    (code,measures,packed,stat.get("metered_micro_usd"),ident,n))
                require(cur.rowcount==1,"attempt settled twice")
                if code=="native_failure" and "delivery" in stat:
                    # Commit the bounded progress reference in the same transaction.
                    # This is not a receipt and confers no authority to replay.
                    ref=dict(attempt=n,delivery_sha256=digest(stat["delivery"]))
                    self.db.execute("insert into publications select run,?,?,? from calls where id=?",
                                    ("delivery/"+ident,digest(ref),pack(ref),ident))
                if proof is not None:
                    require(code=="received" and packed and proof["id"]==ident and proof["attempt"]==n
                            and proof["envelope"]==stat["wire_sha256"],"unbound settlement")
                    if not self._claim(ident,proof):
                        raise WireIssue("duplicate_service_receipt",body=body)
                    self.db.execute("INSERT INTO accepted VALUES(?,?,?)",(ident,n,canonical(proof)))

    def adopt(self,ident,n,response,info,body):
        proof = dict(id=ident,attempt=n,reply=digest(response),envelope=sha(body),**info)
        with self.lock,self.db:
            row = self.one("SELECT proof FROM accepted WHERE id=?",ident)
            if row:
                require(loads(row[0])==proof,"duplicate adoption")
                owner=self.one("SELECT id FROM receipt_owners WHERE response_id=?",info["response_id"])
                require(owner and owner[0]==ident,"receipt ownership changed")
            else:
                if not self._claim(ident,proof):
                    raise Stop("duplicate_service_receipt",ident)
                self.db.execute("INSERT INTO accepted VALUES(?,?,?)",(ident,n,canonical(proof)))
        return response,proof

    def reuse(self,ident,route,schema):
        row = self.one("""SELECT a.proof,p.n,p.body,p.status,p.metrics FROM accepted a JOIN attempts p
            ON p.id=a.id AND p.n=a.n WHERE a.id=?""",ident)
        if row:
            require(row["status"]=="received" and row["body"],"bad receipt")
            native = zlib.decompress(row["body"])
            require(sha(native)==loads(row["metrics"])["wire_sha256"],"envelope digest changed")
            audit={}
            result,info = decode(route,native,schema,audit=audit)
            require(audit["normalization"]==loads(row["metrics"])["normalization"],"replayed content changed")
            return self.adopt(ident,row["n"],result,info,native)


class Gateway:
    def __init__(self,ledger,pool,*,timeout=LIMIT,attempts=4,backoff=.2,observer=None):
        require(0<timeout<=LIMIT and 1<=attempts<=8 and ledger.plan["kind"]==pool.routing.kind,
                "request policy mismatch")
        require(pool.routing.kind==LOCAL or (timeout==LIMIT and attempts==4 and backoff>=.2
                and pool.routing.plan_hash==ledger.pin and observer is None), "live policy mismatch")
        self.db,self.pool,self.timeout,self.attempts = ledger,pool,timeout,attempts
        self.backoff,self.observer = backoff,observer
        self.bind_fixture=None
        self.roles=None
        if ledger.plan.get("role_clients"):
            from .codex_roles import Actors
            self.roles=Actors(self)

    def _roundtrip(self,route,body,token,deadline,metrics,*,client=None,clock=None):
        # The detached transport may have read bytes after a logical deadline.
        # Neither those bytes nor thread completion can settle an action.
        from .realtime import Expired,wait_for,audit_late
        ready=threading.Event()
        result=[]
        capture=Capture()
        class Transport(dict):
            # An intent or a serialized POST is not proof of a send. Keep
            # only bounded, non-content progress available to a racing waiter.
            outcome=None
            cutoff=None
            def capacity_mark(self,field):
                # A slot returned after cutoff must be released before proxy setup.
                with guard:
                    if detached.is_set() or (clock and clock.client_closed and clock.client_closed.is_set()):
                        raise WireIssue("cancelled_before_send")
                    self[field]=time.monotonic_ns()

            def check_open(self):
                with guard:
                    if detached.is_set() or (clock and clock.client_closed and clock.client_closed.is_set()):
                        raise WireIssue("cancelled_before_send")
            def begin_send(self):
                self.capacity_mark("write_started_ns")

            def setup_deadline(self):
                # The queue and all preparation attempts share this single clock.
                if clock is None:return min(deadline,time.monotonic()+TECH)
                with clock.lock:
                    if clock.in_api is None or clock.status in ("error","timeout","submitted"):
                        raise WireIssue("cancelled_before_send")
                    left=clock._limit("technical")-clock.excluded["technical"]
                    return min(deadline,(clock.in_api+left)/1e9)

            def evidence(self):
                if self.cutoff is None:
                    end=self.outcome
                    seen=self.copy()
                else:
                    # Later bytes belong only to the late-response audit.
                    end,seen=None,self.cutoff
                    if "queue_cutoff_ns" in seen:
                        end="before_send"
                phase=delivery_phase(seen,end=="before_send")
                return dict(token=token,attempt=seen.get("n",1),phase=phase,uncertain=end in (None,"uncertain"),
                            **{k:seen[k] for k in (*SETUP_MARKS,"sent_ns","write_started_ns","upload_complete_ns","http_status",
                                "stream_bytes","first_output_ns","body_received_ns") if k in seen})

            def delivered(self):
                if clock is not None:
                    clock.deliver()
                    self["delivered_ns"]=time.monotonic_ns()
        active=Transport(metrics)
        detached=threading.Event()
        guard=threading.Lock()
        audited=False
        def discarded():
            nonlocal audited
            if audited:return
            audited=True
            data=result[0]
            value=data if type(data) is bytes else getattr(data,"body",None) or b""
            audit_late(self.db,clock,token,"late_body" if value else "late_transport_error",value)
        def detach():
            with guard:
                detached.set()
                if active.cutoff is None:
                    active.cutoff=active.copy()
                    if "queue_started_ns" in active.cutoff and "capacity_acquired_ns" not in active.cutoff:
                        # Same guard as both capacity barriers and the write gate.
                        active.cutoff["queue_cutoff_ns"]=time.monotonic_ns()
                metrics.update(active.cutoff)
                if clock is not None:
                    clock.partial=capture.snapshot(metrics)
                    if ready.is_set():
                        discarded()
        def visit():
            try:
                if self.pool.routing.kind==LOCAL:
                    if client is None:
                        value=self.pool.send(route,body,token,deadline,active,capture=capture)
                    else:
                        from .codex_wire import from_sse,EDITION
                        frame,profile=client
                        require(profile["wire"]==EDITION,"unexpected isolated client")
                        frame.stream=self.pool.send(route,frame.raw,token,deadline,active,capture=capture)
                        value=from_sse(frame.stream)
                        active.update(transport=EDITION,sse_bytes=len(frame.stream),sse_sha256=sha(frame.stream),
                                      wire_sha256=sha(value),captured_bytes=len(value))
                else:
                    value=self.pool.send(route,body,token,deadline,active,capture=capture,client=client)
                active.outcome="returned"
                result.append(value)
            except Exception as e:
                if (isinstance(e,WireIssue) and not e.uncertain and e.code in BEFORE_SEND
                        and "write_started_ns" not in active and "upload_complete_ns" not in active):
                    active.outcome="before_send"
                else:
                    active.outcome="uncertain" if getattr(e,"uncertain",True) else "failed"
                result.append(e)
            finally:
                with guard:
                    ready.set()
                    if clock and detached.is_set():
                        discarded()
        if clock is not None:
            clock.begin_api(metrics.get("compression_token"))
            clock.transports.append(active)
        threading.Thread(target=visit,daemon=True).start()
        try:
            if not wait_for(ready,deadline,clock):
                # Also cover a response completing between wait_for and detach.
                detach()
                if clock:
                    clock.finish_api(active,"total_timeout")
                if "queue_cutoff_ns" in active.cutoff:
                    raise WireIssue("cancelled_before_send")
                raise WireIssue("total_timeout",uncertain=True,body=capture.snapshot(metrics))
            metrics.update(active)
            if isinstance(result[0],Exception):
                e=result[0]
                if clock:
                    clock.finish_api(active,getattr(e,"code","request_failed") if
                                     getattr(e,"code",None) not in CORRECTABLE else None)
                raise e
            if clock:
                clock.finish_api(active)
            return result[0]
        except Stop:
            detach()
            raise

    def call(self,run,slot,job,*,grader=None,replay=False):
        if job["role"]=="R_DEFENSE" and self.db.plan.get("unit",{}).get("agent",{}).get("transport")=="native-mcp":
            require(not grader and getattr(self,"native",None),"missing native runtime")
            return self.native.call(run,slot,job,replay)
        value,proof=self._prepare(run,slot,job,grader,replay)()
        if proof.get("disposition")=="standby":
            require(not grader and slot.startswith("turn/") and job["role"]!="R_DEFENSE",
                    "no standby opportunity for counsel or review")
            # A different logical key, exact same frozen job. Other seats and
            # the first response are never regenerated or put in this packet.
            value,proof=self._prepare(run,"reserve/"+slot[5:],job,None,replay)()
            require(not proof.get("disposition"),"a required role still has no response")
        return value,proof

    def reviews(self,run,subslot,job,names):
        """Freeze a common visible input. Do not send anything until both routes can fit it."""
        require(job["role"]=="SCORER" and set(names)<=set(graders(self.db.plan)),"non-review batch")
        if not names:
            return {}
        shared=messages(job),digest(job["context"]),digest(job["schema"]),digest(job)
        return {g:self._prepare(run,f"grade/{g}/{subslot}",job,g,False,shared) for g in names}

    def _measure(self,route,body,where,grader,texts=None,*,lane=None):
        limit=self.db.plan.get("review_bytes",0)
        if grader and limit and len(body)>limit:
            raise Stop("review_byte_limit_shortfall_"+str(len(body)-limit),where)
        return check_capacity(route,self.pool.routing.kind,body,where,texts,
                              wire=lane not in self.db.plan.get('role_clients',{}))

    def _prepare(self,run,slot,job,grader,replay,shared=None):
        c,lawyer = owner(self.db.plan,run)
        require(c in self.db.plan["inputs"] and (not grader or grader in graders(self.db.plan)) and
                ((grader and slot.startswith("grade/"+grader+"/")) or (not grader and slot.startswith(("turn/","reserve/")))),
                "unregistered session")
        if self.db.plan["kind"]==LIVE:
            from .clearance import gate
            gate(self.pool.routing,self.db.plan,c)
        lane,route = self.pool.routing.resolve(lawyer,job["role"],grader)
        if shared is None:
            texts=messages(job)
            view,schema,job_pin=digest(job["context"]),digest(job["schema"]),digest(job)
        else:
            texts,view,schema,job_pin=shared
        body=envelope(route,texts)
        validation = wire_contract(c,job)
        desc = dict(experiment=self.db.plan["experiment"],plan=self.db.pin,case=c,
                    version=self.db.plan["inputs"][c],run=run,slot=slot,role=job["role"],
                    stage=job["stage"],operation=job["tag"],route=lane,backend=route.name,
                    model=route.model,settings=digest(route.public()),request=sha(body),view=view,
                    schema=schema,projection=job.get("projection"),kind=self.db.plan["kind"],
                    job=job_pin)
        ident = digest(desc)
        known_measure=self._measure(route,body,lane,grader,texts,lane=lane) if shared is not None else None
        def dispatch():
            return self._dispatch(ident,desc,route,body,validation,grader,replay,known_measure,texts)
        return dispatch

    def _dispatch(self,ident,desc,route,body,validation,grader,replay,known_measure,texts):
        lock = self.db.stripes[int(ident[:8],16)%len(self.db.stripes)]
        with lock:
            previous = self.db.reuse(ident,route,validation) or previous_timeout(self.db,desc)
            if previous:
                return previous
            if replay:
                raise Stop("no_verified_replay",ident)
            measure=known_measure or self._measure(route,body,desc["run"]+"/"+desc["slot"],grader,texts,lane=desc["route"])
            if self.pool.routing.kind==LIVE:
                self.pool.prepare([desc["route"]])
            return self._attempts(ident,route,body,validation,measure,grader,desc)

    def _attempts(self,ident,route,body,schema,initial_measure,grader,desc):
        latest = self.db.one("SELECT * FROM attempts WHERE id=? ORDER BY n DESC LIMIT 1",ident)
        start = time.monotonic()
        allowance=self.timeout+(TECH if grader and self.timeout==LIMIT else 0)
        expires = time.time()+allowance
        clock=new_clock(self.db,desc)
        agents = desc["case"]=="004"
        attempts=self.attempts-clock.prior_attempts
        if attempts<1:
            raise Stop("corrective_ballot_exhausted",ident)
        limit = MAX_CORRECTIONS if agents else attempts-1
        number, correction, hint = 0,0,None
        if latest:
            info = loads(latest["metrics"])
            number,correction = latest["n"],info["correction"]
            status = latest["status"]
            if status=="received":
                raw = zlib.decompress(latest["body"])
                require(sha(raw)==info["wire_sha256"],"saved response digest mismatch")
                audit={}
                value,usage = decode(route,raw,schema,audit=audit)
                require(audit["normalization"]==info["normalization"],"orphan response changed")
                return self.db.adopt(ident,number,value,usage,raw)
            if status=="inflight" or info.get("uncertain"):
                if not route.idem:
                    raise Stop("unknown_execution_"+status,ident)
            elif not info.get("retry"):
                raise Stop(status,ident)
            if number>=attempts:
                unknown=status=="inflight" or info.get("uncertain")
                raise Stop(("unknown_execution_" if unknown else "")+status,ident)
            hint = info.get("correction_reason")
            if status in CORRECTABLE:
                correction += 1
                hint = info["invalid_reason"]
            if correction>limit:
                raise Stop(status,ident)
            expires = min(expires,info["expires"])
            prior=info.get("timing") or self.db.result(desc["run"],"timing/"+ident)
            clock.restore(prior)
        deadline = start+min(allowance,expires-time.time())
        wait = max(0,info.get('retry_at',0)-time.time()) if latest else 0
        while number<attempts:
            if deadline<=time.monotonic()+wait:
                raise Stop("total_timeout",ident)
            if wait:
                clock.backoff(wait)
            number += 1
            token = digest([ident,correction])
            payload = corrected(body,correction,feedback(desc["case"],hint))
            measured=(initial_measure if not correction else
                      self._measure(route,payload,ident,grader,lane=desc["route"]))
            client=self.db.plan.get("role_clients",{}).get(desc["route"])
            kind=self.db.plan["kind"]
            if client:
                from .codex_wire import role_capacity
                approx=self._measure(route,payload,desc["route"],grader,(payload.decode("utf-8"),""),lane=desc["route"])
                measured=role_capacity(route,approx,kind)
            metrics = dict(protocol=route.protocol,begin_ns=time.monotonic_ns(),wall=time.time(),expires=expires,wait_s=wait,
                           sent_sha256=sha(payload),input_bytes=len(payload),capacity=measured,
                           correction=correction,correction_reason=hint,pid=os.getpid(),thread=threading.get_ident())
            metrics["physical_attempt"]=number
            if client:
                metrics["codex"]=dict(profile=digest(client),actor=desc["role"])
            disk_check(self.db.path.parent,len(payload)+measured["max_response_bytes"])
            if clock.start is not None:
                metrics["timing"]=clock.snapshot()
            from .dc5_runtime import checkpoint
            checkpoint()
            self.db.open_attempt(ident,number,token,metrics,desc,body,payload)
            raw=None
            try:
                clock.check()
                if self.bind_fixture and self.pool.routing.kind==LOCAL:
                    self.bind_fixture(token,desc["run"])
                single=min(deadline,time.monotonic()+self.timeout)
                raw=(self.roles.call(client,desc,route,payload,token,single,metrics,clock)
                     if client else self._roundtrip(route,payload,token,single,metrics,clock=clock))
                if clock.start is None:
                    raise Stop("missing_delivery_mark",ident)
                arrived=clock.arrival if client else clock.now()
                value,usage = decode(route,raw,schema,audit=metrics)
                clock.submit(at=arrived)
                metrics.update(usage=usage,timing=clock.snapshot())
                actual_in,actual_out=usage["input"],usage["output"]
                if actual_out is not None and actual_out>route.reply:
                    # The legacy local simulator has no provider output cap. Do not fake a
                    # shorter reply or enlarge a real model. Account against the real total.
                    metrics["over_nominal_reply"]=actual_out-route.reply
                issue=usage_issue(route,kind,actual_in,actual_out,usage=usage)
                if issue:
                    raise WireIssue(issue,body=raw)
                if actual_in is not None:
                    metrics["input_forecast_delta"]=actual_in-measured["reserved_input"]
                observe(metrics,route,[sample(usage)])
                if self.observer:
                    # Keep the fault-injection seam for old receipt-only checkpoint recovery.
                    self.db.finish(ident,number,"received",metrics,raw)
                    self.observer(ident,number)
                    return self.db.adopt(ident,number,value,usage,raw)
                proof=dict(id=ident,attempt=number,reply=digest(value),envelope=sha(raw),**usage)
                self.db.finish(ident,number,"received",metrics,raw,proof=proof)
                return value,proof
            except Expired:
                return timed_out(self.db,desc,number,metrics,clock,route=route,partial=raw)
            except WireIssue as exc:
                clock.recover()
                metrics.update(timing=clock.snapshot())
                if exc.code=="duplicate_service_receipt":
                    metrics.pop("usage",None)
                    metrics.pop("metered_micro_usd",None)
                retry = exc.retry or (exc.uncertain and route.idem)
                if exc.code in CORRECTABLE:
                    metrics["invalid_reason"] = ("limit" if exc.code=="truncated_completion" else exc.detail or "format")
                    retry = (retry and correction<limit and
                             not (desc["role"]=="R_DEFENSE" and exc.code=="malformed_completion"))
                wait = max(exc.delay,self.backoff*2**(number-1))
                if clock.excluded["technical"]+wait*1e9>clock._limit("technical"):
                    retry=False
                    metrics["recovery_limit"]="technical_window_exhausted"
                metrics.update(uncertain=exc.uncertain,retry=retry,retry_at=time.time()+wait)
                if exc.body and exc.code!="duplicate_service_receipt":
                    try:
                        metrics.update(failed_usage(exc.body,route))
                    except (ValueError,TypeError,IndexError,KeyError,AttributeError,RecursionError):
                        pass
                partial=metrics.get("partial_usage",{})
                if exc.code in ("truncated_completion","malformed_completion"):
                    issue=usage_issue(route,kind,partial.get("prompt_tokens"),partial.get("completion_tokens"))
                    if issue:
                        exc.code=issue
                        retry=metrics["retry"]=False
                rows=[]
                if exc.code!="duplicate_service_receipt" and ("sent_ns" in metrics or exc.body):
                    rows.append(observed(exc.body,route,"failure"))
                observe(metrics,route,rows)
                self.db.finish(ident,number,exc.code,metrics,exc.body)
                if exc.code=="billing_blocked":
                    self.pool.blocked[route.name] = exc.code
                if not retry or number>=attempts:
                    cause = "unknown_execution_"+exc.code if exc.uncertain else exc.code
                    raise Stop(cause,ident) from None
                if exc.code in ("malformed_completion","truncated_completion"):
                    # A syntactically invalid, confirmed reply is a different
                    # physical completion, never a second successful admission.
                    correction += 1
                    hint = metrics["invalid_reason"]
            except Stop as e:
                metrics.update(timing=clock.snapshot())
                observe(metrics,route,[observed(raw or getattr(clock,"partial",None),route,"failure")]
                        if raw or "sent_ns" in metrics else [])
                self.db.finish(ident,number,e.cause,metrics)
                raise
        raise Stop("retry_limit",ident)

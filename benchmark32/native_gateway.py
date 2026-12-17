"""Keep native clients outside the court interpreter. Commit before the MCP acknowledgement."""
from __future__ import annotations
from .costs import native_samples,observe,observed

import time

from courtkit.util import digest,require,canonical,sha
from . import LOCAL,native_memory
from .agent_api import Window
from .agent_clients import adapter
from .native_receipts import descriptor,decision,make_proof,exchange,validate,TRANSPORT
from .models import Stop
from .conditions import code_for,disk_check
from .clearance import gate
from .realtime import new_clock,Expired,previous_timeout,timed_out

class Native:
    def __init__(self,gateway,lab):
        self.gw=gateway
        self.db=gateway.db
        self.plan=self.db.plan
        self.port=None
        self.profile=self.plan["unit"]["agent"]
        self.routes=gateway.pool.routing
        self.lab=lab
        self.launched=0
        self.verifier=None

    def close(self):
        if self.port:
            self.port.close()
            self.port=None
            self.verifier=None

    def committed(self,entry,run,slot):
        from .native_context import Context
        from .realtime import verify_time
        row=exchange(self.db,entry)
        owner=self.db.one("select response_id from receipt_owners where id=?",entry["id"])
        require(owner and entry["n"]==row["proof"]["attempt"]==1 and
                entry["id"]==digest(row["descriptor"]) and owner[0]==row["proof"]["response_id"],
                "native receipt ownership mismatch")
        if self.port and hasattr(self.port,"provider"):
            self.verifier=self.port.provider.context
        elif self.verifier is None:
            self.verifier=Context.prior(self.db,run)
        validate(row,run,slot,self.plan,self.routes,self.verifier)
        verify_time(row["descriptor"],row["attempts"][0]["metrics"]["timing"],self.plan["kind"],"submitted")
        return row["response"],row["proof"]

    def call(self,run,slot,job,replay):
        db=self.db
        plan=self.plan
        desc=descriptor(plan,run,slot,job,self.routes)
        ident=digest(desc)
        with db.stripes[int(ident[:8],16)%len(db.stripes)]:
            lookup="select c.id,c.descriptor,a.n,a.proof from calls c left join accepted a using(id) where c.run=? and c.slot=?"
            entry=db.one(lookup,run,slot)
            restore=None
            if entry:
                require(ident==entry["id"],"court view changed on resume")
            if entry and not entry["proof"]:
                prior=previous_timeout(db,desc)
                if prior:
                    return prior
                restore=native_memory.resumable(db,desc)
                if not restore:
                    raise Stop("unknown_execution_native_turn",ident)
            elif entry:
                return self.committed(entry,run,slot)
            require(not replay,"missing client receipt")
            from .dc5_runtime import checkpoint
            checkpoint()
            gate(self.routes,plan,desc["case"])
            route=self.routes.routes[desc["backend"]]
            if self.port is None:
                self.port=adapter(self.profile["client"]).open(self.profile,self.gw,route)
                self.launched+=1
            disk_check(db.path.parent)
            raw=canonical(job).encode()
            start=time.monotonic_ns()
            metrics=dict(protocol=TRANSPORT,correction=0,correction_reason=None,pid=__import__("os").getpid(),
                         wall=time.time(),begin_ns=start,
                         sent_sha256=sha(raw),input_bytes=len(raw))
            clock=new_clock(db,desc)
            metrics["client_start_errors"]=clock.client_start_errors
            if restore:
                require(db.publish(run,"maintenance/"+ident+"/claimed",dict(receipt=restore["receipt"])),
                        "summary already redelivered")
                clock.restore(restore["clock"])
                clock.program("client_initialize_or_resume")
                metrics["summary_redeliveries"]=1
            else:
                db.open_attempt(ident,1,digest([ident,0]),metrics,desc,raw,raw)
            def commit(window,text,mode):
                value,audit=decision(job,text,mode)
                record=dict(window=window.id,tools=window.rpc,upstream=window.upstream,raw_choice=text,
                            value=value,normalization=audit,mode=mode)
                evidence=self.port.evidence()
                proof=make_proof(desc,record,evidence)
                observe(metrics,route,native_samples(window.upstream))
                encoded=canonical(record).encode()
                metrics.update(timing=clock.snapshot(),wire_sha256=sha(encoded),normalization=audit,usage=evidence.totals(window.upstream),
                               end_ns=time.monotonic_ns(),end_wall_ns=time.time_ns(),captured_bytes=len(encoded),
                               native_requests=len(metrics["usage_samples"]),tools=len(window.rpc),
                               reused_compressions=sum("reused_compaction" in x for x in window.upstream))
                db.finish(ident,1,"received",metrics,encoded,proof=proof)
                if self.lab and plan.get("fault")=="client-exit" and not db.result(run,"client-exit"):
                    db.publish(run,"client-exit",dict(slot=slot,ident=ident))
                    self.port.interrupt_for_test()
                return value,proof
            window=Window(ident,desc["window"],job,commit)
            window.clock=clock
            clock.client_closed=window.complete
            window.restore_summary=restore
            if (self.lab and plan["kind"]==LOCAL and plan.get("fault")=="dynamics"
                    and desc["case"]=="004" and not restore):
                def interrupt_summary():
                    if not db.result(run,"isolated/summary_exit"):
                        db.publish(run,"isolated/summary_exit",dict(id=ident,slot=slot))
                        self.port.interrupt_for_test()
                        raise Stop("agent_client_exit",ident)
                window.interrupt_summary=interrupt_summary
            try:
                observation=self.port.turn(window)
                require(window.ack is not None,"missing native choice")
                db.publish(run,"client/"+ident,observation)
            except Expired as exc:
                # Once closed no late MCP RPC, client process or network task
                # is permitted to settle this window. Counters remain observable.
                window.fail(exc)
                self.close()
                require(window.ack is None,"timeout raced a completed submission")
                metrics.update(native_requests=len(clock.requests),tools=len(window.rpc))
                if window.upstream:
                    metrics["usage"]=adapter(self.profile["client"]).evidence().totals(window.upstream)
                history=dict(window=window.id,tools=window.rpc,requests=clock.requests,
                             delivered=window.upstream)
                return timed_out(db,desc,1,metrics,clock,route=route,native=history)
            except Exception as exc:
                # Synchronize with any MCP writer before examining the durable result.
                # A provider reply alone is never a court submission.
                window.fail(exc)
                self.close()
                entry=db.one(lookup,run,slot)
                require(entry and entry["id"]==ident,"missing native attempt")
                if entry["proof"]:
                    # The process may have committed before returning to Window.adopt.
                    # Verify the original evidence even if the in-memory ACK was lost.
                    window.ack=self.committed(entry,run,slot)
                else:
                    require(window.ack is None,"native acknowledgement without commitment")
                    if (not restore and code_for(exc) in native_memory.RECOVERABLE and
                            native_memory.resumable(db,desc)):
                        # The same durable attempt and remaining clock. No new
                        # lawyer sample is permitted on this recovery path.
                        return self.call(run,slot,job,replay)
                    current=db.one("select status from attempts where id=? and n=1",ident)
                    if current and current[0]=="inflight":
                        metrics.update(timing=clock.snapshot(),end_ns=time.monotonic_ns(),end_wall_ns=time.time_ns(),invalid_reason=code_for(exc))
                        rows=native_samples(window.upstream)+clock.failed_samples
                        transfers=[x.evidence() for x in clock.transports]
                        if transfers:
                            metrics["delivery"]=transfers[-1]
                            metrics["uncertain"]=transfers[-1]["uncertain"]
                        prior_count=0
                        if restore:
                            summary=db.result(run,"native/"+restore["token"]+"/received")
                            prior_samples=native_samples([summary])
                            prior_count=len(prior_samples)
                            if not window.upstream:
                                rows=prior_samples+rows
                        if len(rows)<prior_count+sum(x["phase"]!="before_send" for x in transfers):
                            rows.append(observed(getattr(clock,"partial",None),route,"failure"))
                        observe(metrics,route,rows)
                        metrics.update(native_requests=len(rows),tools=len(window.rpc))
                        db.finish(ident,1,"native_failure",metrics)
                    raise
                # The court has already accepted the submission. A missing
                # delivery event is logged separately and is never redrawn.
                if db.result(run,"client/"+ident) is None:
                    db.publish(run,"client/"+ident,dict(unconfirmed_delivery=True,reason=code_for(exc),
                                                        recovery="reuse_committed_without_resend"))
            if self.gw.observer:
                self.gw.observer(ident,1)
            return window.ack

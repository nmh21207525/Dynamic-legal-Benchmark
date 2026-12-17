"""One auditable decision clock per logical opportunity. No model-controlled extensions."""
from __future__ import annotations

from contextlib import contextmanager
import threading
import time

from courtkit.util import digest, require
from .models import Stop
from . import TIMING

# Seconds per opportunity, selected by benchmark32.TIMING. The stress track keeps
# the former realtime limits. Both carry the compaction rule of v3.
PROFILES={"liveness-600s":dict(version="liveness-600s-v3",
                               limits={"interaction":600,"written":600,"closing_document":600,"assessment":600}),
          "stress-30s":dict(version="realtime-30s-effective-v3",
                            limits={"interaction":30,"written":180,"closing_document":300,"assessment":600})}
VERSION=PROFILES[TIMING]["version"]
SECOND=1_000_000_000
LIMITS=PROFILES[TIMING]["limits"]
TECH=60
TOOLS=30
# The client's pinned, no-tools summary is maintenance. It is never charged and
# a completed summary is never rejected: this is only a liveness bound that
# aborts a summary request still in flight. No other model output can acquire
# time by claiming to summarize.
MAINTENANCE_INFLIGHT=600
CLIENT_WALL=LIMITS["interaction"]+LIMITS["closing_document"]+TECH+TOOLS+MAINTENANCE_INFLIGHT+10
# An exception is always bound to a fully identified, document-only *opportunity*.
# No reply can retrospectively turn an investigation or an objection into a brief.
WRITING={}
DOCUMENTS={"file_motion":"written","submit_brief":"written","write_artifact":"written",
           "move_1118":"written","make_1118_motion":"written","closing":"closing_document",
           "make_statement":"closing_document"}
PROGRAM_REASONS=frozenset(("client_initialize_or_resume","checkpoint","relay_input","protocol_output",
                           "client_summary_apply","mcp_dispatch","role_verification","response_framing"))
POLICY=dict(version=VERSION,
            accounting="exclude_measured_client_setup_program_mcp_and_automatic_summary",
            unseparated_inference="charge_with_uncertainty",
            native_maintenance=dict(version="client-compact-v2",cumulative_s=None,inflight_s=MAINTENANCE_INFLIGHT,
                                    reuse="bound_exact_history",repeated_stall="record"),
            limits_s=LIMITS,technical_wait_s=TECH,court_execution_s=TOOLS,
            attempts=4,writing=[[*key,value] for key,value in sorted(WRITING.items())],
            start="complete_offer",end="complete_submission",late="audit_only",
            documents=DOCUMENTS,compulsory="one_independent_timeout_only_then_legal_exit_or_seal",
            deadline_inclusive=True,correction_004=1,status="revision_frozen")


def category(desc):
    if desc["role"]=="SCORER":
        return "assessment"
    return WRITING.get((desc["case"],desc["role"],desc["stage"],desc["operation"]),"interaction")


class Expired(Stop):
    def __init__(self,key):
        super().__init__("window_timeout",key)


class DecisionClock:
    """Synchronized gate shared by the CLI, MCP service, relay and transport.

    Readiness/status/SSE tokens never call submit(). Waiting callers always
    re-evaluate after an excluded interval. Only the transport can annotate a
    concrete service error. Technical delay and court time have hard ceilings.
    """
    def __init__(self,desc,*,now=None,wall=None):
        self.desc=desc
        self.key=digest(desc)
        self.kind=category(desc)
        self.ns=LIMITS[self.kind]*SECOND
        self.now=now or time.monotonic_ns
        self.wall=wall or time.time_ns
        self.lock=threading.RLock()
        self.start=None
        self.epoch=None
        self.stop=None
        self.status="pending"
        self.hold=None
        self.offset=0
        self.pauses=[]
        self.prior=0
        self.prior_tech=0
        self.prior_attempts=0
        self.client_start_errors=[]
        self.excluded={"technical":0,"court":0,"compression":0,"program":0}
        self.client_api=False
        self.compression_token=None
        self.audit=None
        self.checkpoint=None
        self.selection=None
        self.document=None
        self.requests=[]
        self.failed_samples=[]
        # Progress is evidence only. It must not start, pause or extend a clock.
        self.transports=[]
        self.client_closed=None
        self.api_error=None
        self.hook=None  # Set only by a separately verified, trusted transport adapter.
        self.transfers=[]
        self.in_api=None
        self.before_delivery=0
        self.progress=False

    def deliver(self,*,client=False):
        with self.lock:
            self.end_recovery()
            if self.start is None:
                self.start=self.now()
                self.epoch=self.wall()
                self.status="open"
                if client and self.in_api is None:
                    self.hold=("program",self.start,"client_initialize_or_resume")
                self._save()
            self.check()

    def _save(self):
        if self.checkpoint:
            # An on-wire delivery already accounts for this in setup_ns.
            manual=self.hold is None and self.in_api is None
            if manual:
                self.hold=("program",self.now(),"checkpoint")
            try:
                self.checkpoint(self.snapshot())
            finally:
                if manual:
                    self._resume(self.now())

    def program(self,reason):
        """Trusted boundary between CLI and host. Never entered from an API payload."""
        require(reason in PROGRAM_REASONS,"unknown host operation")
        with self.lock:
            if self.status!="open":
                return
            t=self.now()
            self._advance(t)
            require(self.in_api is None,"provider may still be thinking")
            if self.hold:
                kind,_,prior=self.hold
                require(kind=="program" or (kind=="court" and prior.startswith("mcp_return/"))
                        or (kind=="technical" and prior=="retry_setup"),"overlapping host pause")
                self._resume(t)
            self.hold=("program",t,reason)

    def end_program(self):
        with self.lock:
            if self.hold and self.hold[0]=="program":
                self._resume(self.now())

    def tool_return(self,call):
        with self.lock:
            self._advance(self.now())
            require(self.status=="open" and self.hold is None and self.in_api is None,"tool delivery overlap")
            self.hold=("court",self.now(),"mcp_return/"+digest(call))

    def tool_delivered(self,call):
        with self.lock:
            if self.hold and self.hold[2]=="mcp_return/"+digest(call):
                self._resume(self.now())

    def _charged(self,t):
        return self.prior+self.offset+max(0,t-self.start-sum(self.excluded.values())-
                (t-self.hold[1] if self.hold else 0))

    def _limit(self,kind):
        if kind=="program":
            return CLIENT_WALL*SECOND
        if kind=="compression":
            return MAINTENANCE_INFLIGHT*SECOND
        return SECOND*TECH-self.before_delivery-self.prior_tech if kind=="technical" else SECOND*TOOLS

    def _advance(self,t):
        if self.status=="timeout":
            raise Expired(self.key)
        if self.status=="error":
            raise Stop(self.api_error or "technical_window_exhausted",self.key)
        if self.in_api is not None:
            # The provider may still return a verifiable rate limit or transport
            # error. Never decide a forfeit while that request is unresolved.
            if self.api_remaining(t)<0:
                self.status,self.stop="error",t
                self.api_error=("native_compression_timeout" if self.compression_token else
                                "api_unclassified_timeout")
                raise Stop(self.api_error,self.key)
            return
        if self.status!="open":
            return
        if self.hold:
            k,b,_=self.hold
            if self.excluded[k]+t-b>self._limit(k):
                self._resume(t)
                self.status,self.stop="error",t
                raise Stop("technical_window_exhausted",self.key)
        if self._charged(t)>self.ns:
            self.status,self.stop="timeout",t
            raise Expired(self.key)

    def check(self):
        with self.lock:
            self._advance(self.now())

    def wait_s(self,outer):
        """Time to the nearest boundary. A pause can be shorter than its cap."""
        with self.lock:
            t=self.now()
            self._advance(t)
            if self.in_api is not None:
                return max(0,min(outer,(self.api_remaining(t)+1)/SECOND))
            if self.status!="open":
                return max(0,outer)
            if self.hold:
                k,b,_=self.hold
                left=(self._limit(k)-self.excluded[k]-(t-b))/SECOND
                return max(0,min(outer,.05,left))
            return max(0,min(outer,(self.ns-self._charged(t)+1)/SECOND))

    def lock_document(self,action):
        with self.lock:
            t=self.now()
            self._advance(t)
            require(self.status=="open" and self.kind=="interaction" and self.document is None
                    and not self.hold and action in DOCUMENTS,"not a new writing opportunity")
            self.selection=self._charged(t)
            self.document=action
            self.kind=DOCUMENTS[action]
            self.ns=self.selection+LIMITS[self.kind]*SECOND
            self._save()

    def submit(self,at=None):
        with self.lock:
            t=self.now() if at is None else at
            self._advance(t)
            if self.hold and self.hold[0]=="program":
                require(t>=self.hold[1],"nonmonotonic submission")
                self._resume(t)
            require(self.status=="open" and not self.hold and self.in_api is None,"no live decision window")
            self.status,self.stop="submitted",t

    def _resume(self,t):
        kind,b,reason=self.hold
        self.hold=None
        length=max(t-b,0)
        self.pauses.append(dict(kind=kind,reason=reason,offset_ns=b-self.start,ns=length))
        self.excluded[kind]+=length
        # A completed summary is only recorded, never rejected after the fact.
        if kind!="compression" and self.excluded[kind]>self._limit(kind):
            self.status,self.stop="error",t
            raise Stop("technical_window_exhausted",self.key)

    @contextmanager
    def exclude(self,kind,reason):
        with self.lock:
            t=self.now()
            self._advance(t)
            active=self.status=="open"
            if active:
                require(kind in ("technical","court") and not self.hold and self.in_api is None,"overlapping time exclusions")
                self.hold=(kind,t,reason)
        try:
            yield
        finally:
            with self.lock:
                if active and self.hold:
                    self._resume(self.now())

    def api_remaining(self,t):
        if self.compression_token:
            return self._limit("compression")-(t-self.in_api)
        left=self._limit("technical")-self.excluded["technical"]
        return (left-(t-self.in_api) if self.start is None else
                self.ns+left-self._charged(t))

    def begin_api(self,compression_token=None):
        with self.lock:
            self.end_recovery()
            self.client_api=self.client_api or bool(self.hold and self.hold[0]=="program")
            self.end_program()
            t=self.now()
            self._advance(t)
            require(self.status in ("open","pending") and not self.hold and self.in_api is None,
                    "overlapping request on a decision clock")
            if compression_token is not None:
                from .native_memory import authorized
                require(self.status=="open" and self.requests and
                        authorized(self.desc,self.requests[-1],compression_token),"not a native maintenance request")
            self.compression_token=compression_token
            self.in_api=t

    def finish_api(self,stat,reason=None):
        from . import LOCAL
        with self.lock:
            t=self.now()
            b=self.in_api
            compact=self.compression_token
            self.in_api=self.compression_token=None
            if self.status in ("error","timeout"):
                # Another waiter can close the clock before the reader returns.
                # Preserve the original cause and take the discard-only path.
                self._advance(t)
            if b is None:
                return
            total=t-b
            initial=max(b,self.start) if self.start is not None else t
            charged_span=t-initial
            setup=min(charged_span,max(0,max(stat.get("delivered_ns",initial),
                                            stat.get("upload_complete_ns",initial))-initial))
            # Only processing AFTER the complete response is observable. Network
            # waiting and inference between upload and completion can overlap.
            tail=0 if reason else min(charged_span-setup,max(0,t-stat.get("body_received_ns",t)))
            excluded=setup
            generated=known_wait=None
            confidence="provider_queue_and_reasoning_not_separated"
            if reason:
                excluded=charged_span
                confidence="failed_transport"
                if self.start is None:
                    self.before_delivery+=total
            elif self.desc["kind"]==LOCAL and "isolated_service_ns" in stat:
                # Only the locked, in-process socket-pair simulator can supply
                # these durations. They are never used as real model timings.
                known_wait=stat["isolated_wait_ns"]
                generated=min(charged_span-setup-tail,max(0,stat["isolated_service_ns"]-known_wait))
                excluded=charged_span-tail-generated
                confidence="isolated_service_elapsed_proxy"
            elif self.hook:
                # A future authenticated provider adapter can report *verified*
                # queue and execution intervals. Never trust a model JSON field.
                known_wait,generated=self.hook(stat)
                require(type(known_wait) is int and type(generated) is int and
                        0<=known_wait and 0<=generated and known_wait+generated<=charged_span-setup-tail,
                        "inconsistent provider timing")
                excluded=charged_span-tail-generated
                confidence="verified_provider_timing"
            # These are nested measurements, not another time credit. Setup
            # includes connection work and upload as well as any capacity wait.
            queued=None
            q=stat.get("queue_started_ns")
            got=stat.get("capacity_acquired_ns",stat.get("queue_cutoff_ns"))
            if q is not None and got is not None and b<=q<=got<=t:
                queued=got-q
            self.transfers.append(dict(elapsed_ns=total,on_clock_ns=charged_span,setup_ns=setup,
                     local_capacity_ns=queued,route_wait_ns=stat.get("route_wait_ns"),
                     host_wait_ns=stat.get("host_wait_ns"),
                     excluded_ns=excluded,service_queue_ns=known_wait,first_output_ns=stat.get("first_output_ns"),
                     provider_generation_ns=generated if confidence=="verified_provider_timing" else None,
                     basis=confidence,reason=reason,compression_token=compact,program_tail_ns=tail))
            if self.before_delivery+self.prior_tech>TECH*SECOND:
                self.status,self.stop="error",t
                raise Stop("technical_window_exhausted",self.key)
            if excluded:
                self.hold=("technical",initial,"failed_api/"+reason if reason else "verified_api_overhead")
                self._resume(initial+excluded)
            if compact and not reason and charged_span>excluded+tail:
                self.hold=("compression",initial+excluded,"native_compression/"+compact)
                self._resume(t-tail)
            if tail:
                self.hold=("program",t-tail,"response_framing")
                self._resume(t)
            if not compact and not reason and self.status=="open" and self.progress:
                # Only a private isolated-test fixture may advance the logical
                # response time after a genuine full model-service exchange.
                require(self.desc["kind"]==LOCAL,"virtual time on formal route")
                self.offset+=self.progress
                self.progress=False
            if reason:
                self.recover()
            self._advance(t)
            if not reason and self.client_api and self.status=="open":
                self.hold=("program",t,"protocol_output")

    def recover(self):
        with self.lock:
            self.end_program()
            if self.status=="open" and not self.hold:
                self.hold=("technical",self.now(),"retry_setup")

    def end_recovery(self):
        with self.lock:
            if self.hold and self.hold[2]=="retry_setup":
                self._resume(self.now())
                return True
            return False

    def backoff(self,delay):
        require(delay>=0,"negative backoff")
        recovering=self.end_recovery()
        if delay*SECOND+self.excluded["technical"]>self._limit("technical"):
            raise Stop("technical_window_exhausted",self.key)
        pending=self.start is None
        start=self.now()
        with self.exclude("technical","backoff"):
            from .dc5_runtime import pause
            pause(delay)
        if pending:
            self.before_delivery+=self.now()-start
        elif recovering:
            self.recover()

    def snapshot(self):
        with self.lock:
            end=self.stop if self.stop is not None else self.now()
            elapsed=0 if self.start is None else end-self.start
            exclusions=list(self.pauses)
            totals=dict(self.excluded)
            if self.hold:
                category,start,reason=self.hold
                totals[category]+=end-start
                exclusions.append(dict(kind=category,reason=reason,offset_ns=start-self.start,ns=end-start))
            return dict(protocol=VERSION,opportunity=self.key,category=self.kind,limit_ns=self.ns,
                        start_wall_ns=self.epoch,elapsed_ns=elapsed,
                        charged_ns=self._charged(end) if self.start is not None else 0,
                        technical_ns=totals["technical"],court_ns=totals["court"],compression_ns=totals["compression"],
                        program_ns=totals["program"],
                        prior_ns=self.prior,prior_tech_ns=self.prior_tech,simulation_ns=self.offset,pre_delivery_ns=self.before_delivery,
                        transfers=list(self.transfers),
                        selection_ns=self.selection,document=self.document,
                        exclusions=exclusions,state=self.status)

    def restore(self,record):
        """Reuse already consumed time. Never convert an unknown execution to a new turn."""
        if not record or record["start_wall_ns"] is None:
            return
        with self.lock:
            require(record["opportunity"]==self.key and record["state"]=="open","clock replay mismatch")
            # A coordinator outage is technical time, with a separate finite cap.
            downtime=self.wall()-(record["start_wall_ns"]+record["elapsed_ns"])
            if downtime<0 or downtime+record["technical_ns"]>TECH*SECOND:
                raise Stop("technical_window_exhausted",self.key)
            t=self.now()
            self.start=t-record["elapsed_ns"]-downtime
            self.epoch=record["start_wall_ns"]
            self.status="open"
            self.pauses=list(record["exclusions"])
            self.excluded.update(technical=record["technical_ns"],court=record["court_ns"],
                                 compression=record.get("compression_ns",0),program=record.get("program_ns",0))
            self.offset=record["simulation_ns"]
            if record.get("document") is not None:
                doc=record["document"]
                selected=record.get("selection_ns")
                require(self.desc.get("transport")=="native-mcp" and self.desc["role"]=="R_DEFENSE"
                        and doc in DOCUMENTS and type(selected) is int and 0<=selected<=LIMITS["interaction"]*SECOND
                        and selected<=record["charged_ns"],"invalid restored document clock")
                self.document=doc
                self.selection=selected
                self.kind=DOCUMENTS[doc]
                self.ns=selected+LIMITS[self.kind]*SECOND
            require(record["limit_ns"]==self.ns and record["category"]==self.kind
                    and self._charged(t-downtime)==record["charged_ns"],"restored time differs")
            require(self.prior==record["prior_ns"] and self.prior_tech==record["prior_tech_ns"],"grading clock changed")
            self.transfers=list(record["transfers"])
            self.before_delivery=record["pre_delivery_ns"]
            self.hold=("technical",t-downtime,"coordinator_recovery")
            self._resume(t)
            self._advance(t)


def verify_time(desc,record,kind,expected):
    from . import LOCAL
    from .ballot_time import related
    zone=category(desc)
    selected=record.get("document")
    if selected is not None:
        require(zone=="interaction" and desc["role"]=="R_DEFENSE"
                and desc.get("transport")=="native-mcp" and selected in DOCUMENTS
                and type(record["selection_ns"]) is int and 0<=record["selection_ns"]<=LIMITS["interaction"]*SECOND
                and record["selection_ns"]<=record["charged_ns"],"invalid document commitment")
        zone=DOCUMENTS[selected]
    else:
        require(record.get("selection_ns") is None,"missing document lock")
    require(record["protocol"]==VERSION and record["opportunity"]==digest(desc)
            and record["category"]==zone and record["limit_ns"]==LIMITS[zone]*SECOND+(record.get("selection_ns") or 0)
            and record["state"]==expected and type(record["start_wall_ns"]) is int
            and record["start_wall_ns"]>0 and (zone=="assessment" or related(desc) or record["prior_ns"]==record["prior_tech_ns"]==0)
            and 0<=record["prior_ns"]<record["limit_ns"] and 0<=record["prior_tech_ns"]<TECH*SECOND
            and type(record["simulation_ns"]) is int and record["simulation_ns"]>=0 and
            (kind==LOCAL or record["simulation_ns"]==0),"unbound opportunity clock")
    sums={"technical":0,"court":0,"compression":0,"program":0}
    excluded=[]
    ordinary=0
    for step in record["transfers"]:
        active=step["on_clock_ns"]-step["excluded_ns"]-step.get("program_tail_ns",0)
        require(0<=active<=step["on_clock_ns"]<=step["elapsed_ns"] and
                0<=step["excluded_ns"] and 0<=step.get("program_tail_ns",0),"invalid service intervals")
        cap=step.get("local_capacity_ns")
        if cap is not None:
            roles=[step.get(k) for k in ("route_wait_ns","host_wait_ns")]
            require(type(cap) is int and 0<=cap<=step["elapsed_ns"] and
                    all(v is None or type(v) is int and 0<=v<=cap for v in roles) and
                    sum(v or 0 for v in roles)<=cap,"inconsistent capacity timing")
        token=step.get("compression_token")
        if not token:
            ordinary+=active
            continue
        require(desc.get("transport")=="native-mcp" and desc["role"]=="R_DEFENSE"
                and 0<=step["excluded_ns"]<=step["on_clock_ns"]<=step["elapsed_ns"],
                "foreign maintenance interval")
        ns=step["on_clock_ns"]-step["excluded_ns"]-step.get("program_tail_ns",0)
        require(ns>=0,"negative maintenance interval")
        if ns:
            require(not step["reason"],"failed transfer is not maintenance")
            excluded.append(("native_compression/"+token,ns))
    require(excluded==[(part["reason"],part["ns"]) for part in record["exclusions"]
                       if part["kind"]=="compression"],"unbound maintenance interval")
    end=0
    for part in record["exclusions"]:
        require(part["offset_ns"]>=end and part["ns"]>=0 and part["reason"],"overlapping exclusions")
        if part["kind"]=="program":
            require(part["reason"] in PROGRAM_REASONS,"unrecognized program pause")
        end=part["offset_ns"]+part["ns"]
        sums[part["kind"]]+=part["ns"]
    used=record["prior_ns"]+record["elapsed_ns"]+record["simulation_ns"]-sum(sums.values())
    require(end<=record["elapsed_ns"] and used==record["charged_ns"] and
            used>=ordinary+record["prior_ns"]+record["simulation_ns"] and
            sums["technical"]==record["technical_ns"]<=TECH*SECOND-record["pre_delivery_ns"]-record["prior_tech_ns"] and
            sums["court"]==record["court_ns"]<=TOOLS*SECOND and
            sums["compression"]==record.get("compression_ns",0) and
            sums["program"]==record.get("program_ns",0)<=CLIENT_WALL*SECOND and
            (used>record["limit_ns"])==(expected=="timeout"),"invalid decision deadline")


def outcome(desc):
    """Disposition authority. No response, default legal conclusion or implicit vote."""
    tag=desc["operation"]
    if desc["role"]=="R_DEFENSE":
        return "forfeit"
    if desc["role"]=="R_JUDGE" or desc["route"]=="judge" or tag in {
            "election","round_election","voluntary_election","jury","round_jury","independent_juror",
            "jury_vote","jury_ballot","moore_juror_vote","private_count_ballot","private_prior_ballot","vote","independent_vote",
            "verdict_findings","verdict_selection","poll_confirmation"}:
        return "required" if desc["slot"].startswith("reserve/") else "standby"
    if tag=="source_reader":
        return "unanswered"
    if desc["case"] in ("021","023","025","027","028"):
        if tag in ("source_reader","source_reader_qualification_repair_v1"):
            return "unanswered"
        if tag in {"codefendant_calendar_choice","codefendant_submission","joinder_motion_choice",
                   "opposing_submission","direct_question","prosecution_argument"}:
            return "waive"
    if desc["case"] in ("033","045","046","047","048","049"):
        if tag in ("opposing_window","crown_opening","crown_closing"):
            return "waive"
    if tag=="source_bound_examination" and desc["case"] in ("041","042"):
        return "unanswered"
    if tag=="prosecution_argument" and desc["case"] in ("041","042"):
        return "waive"
    if tag in {"choose_sources","select_testimony","round_witness","moore_expert_opinion"}:
        return "unanswered"
    if tag in {"consider_objection","select_rebuttal","opening","closing","closing_rebuttal","round_prosecution"}:
        return "waive"
    return "required"


def new_clock(db,desc):
    clock=DecisionClock(desc)
    from . import LOCAL
    if "timing" in db.plan:
        from .ballot_time import carry
        carry(db,desc,clock)
    if "timing" in db.plan and desc["role"]=="SCORER":
        from courtkit.util import loads
        # A partial item correction is still part of the same frozen grading
        # unit. Different pages, graders and grading repeats remain independent.
        earlier=previous_grade_slot(desc["slot"])
        if earlier:
            prior=db.one("""SELECT a.metrics FROM calls c JOIN accepted b USING(id)
                           JOIN attempts a ON c.id=a.id AND a.n=b.n
                           WHERE c.run=? AND c.slot=?""",desc["run"],earlier)
            require(prior,"missing preceding scoring unit receipt")
            old=loads(prior[0])["timing"]
            clock.prior=old["charged_ns"]
            clock.prior_tech=old["prior_tech_ns"]+old["pre_delivery_ns"]+old["technical_ns"]
            if clock.prior>=clock.ns or clock.prior_tech>=TECH*SECOND:
                raise Stop("grading_unit_exhausted",clock.key)
    if db.plan["kind"]==LOCAL and isolated_delay(db,desc):
        clock.progress=clock.ns+1
    def checkpoint(snapshot):
        # Persist delivery independently of a later provider result or tool write.
        db.publish(desc["run"],("writing/" if snapshot["document"] else "timing/")+clock.key,snapshot)
    if "timing" in db.plan:
        clock.checkpoint=checkpoint
    return clock


def audit_late(db,clock,token,detail,body):
    """A detached transport may only append audit evidence, never settle a call."""
    from courtkit.util import sha,atomic
    import os
    root=db.path.parent/"unadopted"
    root.mkdir(mode=0o700,exist_ok=True)
    require(not root.is_symlink() and root.resolve().parent==db.path.parent.resolve(),
            "unsafe late receipt directory")
    record=dict(opportunity=clock.key,attempt_token=token,at_ns=time.time_ns(),
                disposition="discarded",adopted=False,bytes=len(body),sha256=sha(body),
                state=detail,plan=db.pin)
    atomic(root/(digest(record)+".json"),record)


def wait_for(ready,deadline,clock):
    while not ready.is_set():
        left=deadline-time.monotonic()
        if left<=0:
            return False
        if clock is not None:
            # Delivery can occur while a transport waiter has gone to sleep.
            left=clock.wait_s(min(.05,left))
        ready.wait(left)
    return True


def timed_out(db,desc,n,metrics,clock,*,route,native=None,partial=None):
    from courtkit.util import canonical,sha
    import base64
    timing=clock.snapshot()
    verify_time(desc,timing,desc["kind"],"timeout")
    if desc["role"]=="SCORER":
        code="assessment_timeout"
    else:
        code="window_timeout"
    record=dict(opportunity=clock.key,disposition=outcome(desc),timing=timing)
    if native is not None:
        record["native"]=native
    data=partial if partial is not None else getattr(clock,"partial",None)
    if data:
        record["excluded_wire"]=base64.b64encode(data).decode("ascii")
        record["excluded_sha256"]=sha(data)
    from .costs import observe,observed,native_samples
    rows=native_samples(native["delivered"])+clock.failed_samples if native else []
    unsent=sum(x.evidence()["phase"]=="before_send" for x in clock.transports)
    if data or (native and len(clock.transfers)-unsent>len(rows)) or (not native and "sent_ns" in metrics):
        rows.append(observed(data,route,"late"))
    observe(metrics,route,rows)
    if native:
        metrics["native_requests"]=len(rows)
        metrics["reused_compressions"]=sum("reused_compaction" in e for e in native["delivered"])
    raw=canonical(record).encode()
    metrics.update(timing=timing,end_ns=time.monotonic_ns(),end_wall_ns=time.time_ns(),
                   retry=False,wire_sha256=sha(raw),captured_bytes=len(raw),adopted=False)
    db.finish(clock.key,n,code,metrics,raw)
    return disposition(desc,n,record)


def proof_for(desc,n,record):
    return dict(id=digest(desc),attempt=n,reply=digest(None),disposition=outcome(desc),
                closure=digest(record),protocol=VERSION)


def disposition(desc,n,record):
    require(record["opportunity"]==digest(desc) and record["disposition"]==outcome(desc),
            "wrong timeout disposition")
    verify_time(desc,record["timing"],desc["kind"],"timeout")
    if outcome(desc)=="required":
        reason="assessment_timeout" if desc["role"]=="SCORER" else "required_role_timeout"
        raise Stop(reason,digest(desc))
    return None,proof_for(desc,n,record)


def previous_timeout(db,desc):
    import zlib
    from courtkit.util import loads,sha
    row=db.one("SELECT * FROM attempts WHERE id=? ORDER BY n DESC LIMIT 1",digest(desc))
    if not row or row["status"] not in ("window_timeout","assessment_timeout"):
        return None
    raw=zlib.decompress(row["body"])
    require(sha(raw)==loads(row["metrics"])["wire_sha256"],"damaged timeout record")
    return disposition(desc,row["n"],loads(raw))


def closure_row(db,item):
    import zlib
    from courtkit.util import loads,sha
    desc=loads(item["descriptor"])
    require(item["id"]==digest(desc) and not item["proof"],"unexpected timeout adoption")
    data=db.one("SELECT request FROM calls WHERE id=?",item["id"])
    request=loads(zlib.decompress(data[0]))
    attempts=[]
    for row in db.all("SELECT * FROM attempts WHERE id=? ORDER BY n",item["id"]):
        m=loads(row["metrics"])
        if row["body"] is not None:
            raw=zlib.decompress(row["body"])
            require(sha(raw)==m["wire_sha256"],"changed timeout bytes")
        attempts.append(dict(n=row["n"],token=row["token"],status=row["status"],amount=row["amount"],metrics=m))
    require(attempts and row["status"] in ("window_timeout","assessment_timeout")
            and row["body"] is not None,"unsettled exchange")
    record=loads(raw)
    return dict(descriptor=desc,proof=proof_for(desc,row["n"],record),request=request,response=None,
                attempts=attempts,closure=record)


def validate_closure(row,run,slot,plan,routes,context=None,*,failure=False):
    from courtkit.util import canonical,sha
    import base64
    desc=row["descriptor"]
    record=row["closure"]
    request=row["request"]
    attempts=row["attempts"]
    key=digest(desc)
    require(desc["plan"]==digest(plan) and desc["run"]==run and desc["slot"]==slot
            and desc["kind"]==plan["kind"] and row["response"] is None and not row.get("native")
            and (failure or outcome(desc) not in {"required","standby"})
            and 1<=len(attempts)<=4,"invalid timeout link")
    code="assessment_timeout" if desc["role"]=="SCORER" else "window_timeout"
    for i,a in enumerate(attempts,1):
        m=a["metrics"]
        require(i==a["n"] and a["token"]==digest([key,m["correction"]]) and
                (a["status"]==code if i==len(attempts) else a["status"]!="received" and m.get("retry")),
                "invalid timeout attempt")
    require(m["timing"]==record["timing"] and record["opportunity"]==key and not m["adopted"]
            and record["disposition"]==outcome(desc) and digest(record)==m["wire_sha256"]
            and row["proof"]==proof_for(desc,len(attempts),record),"invalid timeout evidence")
    verify_time(desc,record["timing"],plan["kind"],"timeout")
    if "excluded_wire" in record:
        require(sha(base64.b64decode(record["excluded_wire"],validate=True))==record["excluded_sha256"],
                "changed unadopted response")
    from .costs import verify_observations,observed,native_samples
    client=routes.routes[desc["backend"]]
    for entry in attempts:
        verify_observations(client,entry)
    if "excluded_wire" in record:
        sample=observed(base64.b64decode(record["excluded_wire"]),client,"late")
        require(m["usage_samples"] and m["usage_samples"][-1]==sample,"incorrect late usage")
    if desc.get("transport")=="native-mcp":
        from .native_receipts import descriptor
        require(desc==descriptor(plan,run,slot,request,routes) and context is not None,"native scope mismatch")
        native=record["native"]
        require(native["window"]==desc["window"] and len(native["requests"])<=plan["unit"]["agent"]["request_bound"],
                "invalid closed client window")
        from .agent_api import WRITES
        require(all(tool["tool"] not in WRITES for tool in native["tools"]),"timeout after submission")
        observed_rows=native_samples(native["delivered"])
        require(m["usage_samples"][:len(observed_rows)]==observed_rows,"unbound prior usage")
        from .native_memory import remember,verify_transfers,verify_redelivery
        from .agent_provider import verify_request,limited
        from .agent_relay import received
        from .capacity import usage_issue
        from .protocols import accounting,RESPONSES
        from .codex_wire import validate as verify_packet
        done=native["delivered"]
        require(len(done)<=len(native["requests"])<=len(done)+1,"unbound expired client request")
        verify_transfers(done,m)
        prev=None
        for pos,sent in enumerate(native["requests"]):
            expanded=context.expand(sent["request"])
            require(context.verify_scope(desc["window"],request,expanded)==sent["context"],
                    "invalid closed client scope")
            verify_request(client,desc["window"],request,expanded,prev)
            anchor=[key,pos,digest(sent["request"])]
            require(bool(plan["unit"]["agent"].get("wire"))==("client_body" in sent),"closed wire mismatch")
            if "client_body" in sent:
                frame=context.expand(sent["client_body"])
                verify_packet(frame,client)
                require(received(frame,None,client)==expanded,"foreign timed-out packet")
                anchor.append(sent["client_sha256"])
            require(sent["token"]==digest(anchor),"changed timed-out token")
            if pos<len(done):
                item=done[pos]
                verify_redelivery(desc,item,pos)
                require(all(item.get(k)==v for k,v in sent.items()),"changed delivered packet")
                prev=item["response"]
                usage=accounting(prev,RESPONSES)
                require(prev.get("model") in client.accepts and prev.get("id") and not prev.get("error")
                        and (prev.get("status")=="completed" or limited(prev))
                        and not usage_issue(client,plan["kind"],usage["input"],usage["output"],native=True,usage=usage,
                                            total=(prev.get("usage") or {}).get("total_tokens")),
                        "invalid delivered response")
                if sent["context"]["compaction"] and not limited(prev):
                    remember(context,desc,item)
    else:
        require(desc["request"]==sha(canonical(request).encode()) and "native" not in record,
                "changed timed-out request")
    return [desc["job"],key,digest(None)]


def document_options(job):
    if job["role"]!="R_DEFENSE" or job["tag"].startswith("window_"):
        return {}
    properties=job.get("schema",{}).get("properties",{})
    choices=properties.get("action",{}).get("enum",())
    return {key:LIMITS[DOCUMENTS[key]] for key in choices if key in DOCUMENTS and
            (key!="make_statement" or job["stage"]=="r2_closing" and job["tag"]=="moore_lawyer_action")}


def isolated_delay(db,desc):
    """Advance only the isolated provider's logical response clock, never the court state."""
    from . import LOCAL
    require(db.plan["kind"]==desc["kind"]==LOCAL,"not a lab")
    mode=db.plan.get("fault")
    tag,role,slot=desc["operation"],desc["role"],desc["slot"]
    if mode=="rt-missing-vote":
        return role=="R_JUROR_3" and tag=="jury"
    if mode=="rt-missing-judge":
        return role=="R_JUDGE"
    if mode=="rt-missing-election":
        return tag=="election"
    if mode=="rt-calendar" and tag in ("source_reader","source_tender"):
        return False
    if mode not in ("rt-advance","rt-calendar") or not slot.startswith("turn/"):
        return False
    if role=="R_DEFENSE":
        if desc["case"]!="004":
            return (tag in {"review_jury_return","round_window","moore_objection_window","candidate_window","objection_window"}
                    or tag.startswith("window_")) and prior(db,desc)==0 or prior_role(db,desc)<2
        return slot in ("turn/0","turn/1") or (tag.startswith("window_") and prior(db,desc)==0)
    if desc["case"]!="004":
        if tag in {"jury","round_jury","independent_juror","jury_vote","vote","independent_vote","private_count_ballot","private_prior_ballot",
                   "jury_ballot","moore_juror_vote","verdict_selection","poll_confirmation"}:
            return role in ("R_JUROR_3","R_JUROR_03","R_JUROR3")
        if outcome(desc)=="standby":
            return prior(db,desc)==0
        return outcome(desc) in {"waive","unanswered"} and prior(db,desc)<2
    if tag in {"election","jury","decide_objection","identify_motion"}:
        return role=="R_JUROR_3" if tag=="jury" else prior(db,desc)==0
    if tag in {"consider_objection","choose_sources","select_rebuttal"}:
        return prior(db,desc)<2
    return False


def prior_role(db,desc):
    return db.one("""SELECT count(*) FROM calls WHERE run=? AND slot LIKE 'turn/%'
                 AND json_extract(descriptor,'$.role')=? AND slot!=?""",
                  desc["run"],desc["role"],desc["slot"])[0]


def prior(db,desc):
    return db.one("""SELECT count(*) FROM calls WHERE run=? AND slot LIKE 'turn/%'
                 AND json_extract(descriptor,'$.operation')=? AND slot!=?""",
                  desc["run"],desc["operation"],desc["slot"])[0]


def previous_grade_slot(slot):
    head,index=slot[:-1],int(slot[-1])
    return head+str(index-1) if index else None


def verify_grade_group(grades):
    for slot,row in grades.items():
        timing=row["attempts"][-1]["metrics"]["timing"]
        previous=previous_grade_slot(slot)
        used=external=0
        if previous:
            prev=grades[previous]["attempts"][-1]["metrics"]["timing"]
            used=prev["charged_ns"]
            external=prev["prior_tech_ns"]+prev["technical_ns"]+prev["pre_delivery_ns"]
        require(timing["prior_ns"]==used and timing["prior_tech_ns"]==external,
                "rating correction reset its frozen time budget")

"""Per-hearing process supervision. A different unit's traffic cannot reset this clock."""
from __future__ import annotations

import contextlib
import fcntl
import os
import signal
import sqlite3
import subprocess
import threading
import time
from courtkit.util import atomic,read,require,digest,file_sha,exclusive
from . import LOCAL,LIVE,dc5_runtime
from .identity import samples,expand

OWN_SESSION=False
_LOST=threading.Event()
_OWNER=None


class Handoff(BaseException):
    """Leave a committed prefix. Never turn a supervisor handoff into a court outcome."""


def safe_boundary():
    # Called before issuing a new group, never inside an unresolved transport.
    if dc5_runtime.cancelled() or (OWN_SESSION and (_LOST.is_set() or (_OWNER and os.getppid()!=_OWNER))):
        raise Handoff()


def wait_for_writer(folder,limits):
    # A replaced coordinator may have left its child finishing a single batch.
    # The live exclusive writer, never a PID read from disk, owns that batch.
    until=time.monotonic()+limits["idle_s"]+10
    while True:
        dc5_runtime.checkpoint()
        try:
            with exclusive(folder/"unit.lock"):
                return
        except BlockingIOError:
            if time.monotonic()>=until:
                raise
            time.sleep(.1)

CAUSES=("unit_inactivity_timeout","unit_elapsed_timeout","unit_process_exit")

def policy(kind,fault=None):
    if kind==LOCAL:
        # The two short clocks are isolated-only, explicit watchdog drills.
        return dict(idle_s=4 if fault=="unit-stall" else 120,
                    elapsed_s=6 if fault=="unit-overrun" else 1800)
    # A provider call may legitimately use all 600 s. Never impose an
    # unapproved total hearing budget on a live participant.
    return dict(idle_s=1260,elapsed_s=None)

class Gate:
    """Slots shared between trusted unit processes. Crashes release their files."""
    def __init__(self,root,key,n):
        self.path=root/digest(key)
        self.path.mkdir(mode=0o700,exist_ok=True,parents=True)
        self.n=n
        self.holder=threading.local()

    def acquire(self,timeout):
        end=time.monotonic()+timeout
        require(not hasattr(self.holder,"file"),"duplicate capacity lease")
        while True:
            dc5_runtime.checkpoint()
            for i in range(self.n):
                fd=(self.path/str(i)).open("a+b")
                try:
                    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                except BlockingIOError:
                    fd.close()
                else:
                    self.holder.file=fd
                    return True
            remaining=end-time.monotonic()
            if remaining<=0:
                return False
            time.sleep(min(remaining,.03))

    def release(self):
        self.holder.file.close()
        del self.holder.file

def observe(path):
    """Only committed state counts. Log writes, WAL churn and heartbeats do not."""
    values={}
    try:
        if (path/"ledger.db").is_file():
            with contextlib.closing(sqlite3.connect((path/"ledger.db").as_uri()+"?mode=ro",
                                                   uri=True,timeout=.075)) as db:
                db.execute("pragma trusted_schema=off")
                for name in ("accepted","attempts","publications"):
                    values[name]=db.execute(f"select coalesce(max(rowid),0) from {name}").fetchone()[0]
    except sqlite3.Error:
        pass
    return values

class Clock:
    def __init__(self,limits,now):
        self.limits=limits
        self.start=self.last=now
        self.high={}
    def check(self,marker,now):
        for k,n in marker.items():
            if n>self.high.get(k,0):
                self.high[k]=n
                self.last=now
        if self.limits["elapsed_s"] and now-self.start>=self.limits["elapsed_s"]:
            return CAUSES[1]
        if now-self.last>=self.limits["idle_s"]:
            return CAUSES[0]

def terminate(job):
    if job.poll() is not None:
        return
    # PID is our unreaped session leader, never take a PID from a file.
    require(os.getpgid(job.pid)==job.pid and job.pid!=os.getpgrp(),"unexpected unit process group")
    try:
        os.killpg(job.pid,signal.SIGTERM)
        job.wait(timeout=3)
    except ProcessLookupError:
        job.wait(timeout=3)
    except subprocess.TimeoutExpired:
        try:os.killpg(job.pid,signal.SIGKILL)
        except ProcessLookupError:pass
        job.wait(timeout=3)

def child(home,master,opts,inputs,lock):
    global OWN_SESSION,_OWNER
    from .study_plan import Limits,edition
    from .study_run import execute_unit
    from .config import identification
    require(os.getpgrp()==os.getpid() and os.getppid()==opts.owner and not os.isatty(0),
            "unit must be owned by the coordinator")
    OWN_SESSION=True
    _OWNER=opts.owner
    unit,=[u for u in samples(master) if u["id"]==opts.child_run]
    plan=expand(master,unit)
    folder=home/"units"/unit["id"]
    def parent():
        # A coordinator crash must not kill another hearing's in-flight call.
        # Stop new court frames, let the current one settle and close cleanly.
        os.read(0,1)
        _LOST.set()
        time.sleep(min(40,policy(master["kind"])["idle_s"]))
        # Only this child's session can be stopped. Unresolved calls remain
        # fenced in its ledger, including after an actual provider outage.
        os.killpg(os.getpgrp(),signal.SIGKILL)
    threading.Thread(target=parent,daemon=True).start()
    c=unit["case"]
    require(plan["runtime"]==lock["runtime"] and plan["release"]==lock["release"]
            and identification(inputs/c,c)==lock["cases"][c]==dict(version=unit["input"],rules=plan["rules"][c])
            and plan["scoring_edition"]==edition(c,plan["rules"][c]),"invalid unit binding")
    if master["kind"]==LIVE:
        from .clearance import check_installed
        check_installed(inputs,plan["inputs"])
    limits=Limits(master,opts)
    if limits.base and not dc5_runtime.BRIDGE:
        from urllib.parse import urlsplit
        root=home/"capacity"
        for key,route in limits.base.routes.items():
            limits.limits[key]=Gate(root,["route",key],route.limit)
            if route.service_limit:
                host=urlsplit(route.url).hostname.lower().rstrip(".")
                limits.groups[host]=Gate(root,["service",host],route.service_limit)
    try:
        execute_unit(home,plan,limits,inputs,lock,halt=opts.halt)
    except Handoff:
        atomic(folder/"handoffs"/(str(os.getpid())+".json"),
               dict(plan=digest(plan),pid=os.getpid(),owner=opts.owner,at=time.time(),
                    status="drained",high_water=observe(folder)))
    return 0

def watch(home,plan,limits,inputs):
    from .supervise import command
    from .session import unique_marker
    unit=plan["unit"]
    run=unit["id"]
    folder=home/"units"/run
    folder.mkdir(parents=True,exist_ok=True,mode=0o700)
    cmd=command("_unit",home,inputs,limits.master,limits.options)
    cmd+=["--child-run",run,"--owner",str(os.getpid())]
    drill=plan.get("fault") if not (folder/"injected-stall").exists() else None
    guard=policy(plan["kind"],drill)
    events=[]
    history=folder/"watch"/(str(time.time_ns())+".json")
    cause=None
    # A stepped-down coordinator can hold the lock briefly while its process
    # tree closes. Never revoke an active lock or start a second writer.
    wait_for_writer(folder,guard)
    def update():
        data=dict(run=run,plan=digest(plan),limits=guard,updated=time.time(),events=events)
        atomic(history,data)
        atomic(folder/"watch.json",data)
    for mode in ("run","archive"):
        dc5_runtime.checkpoint()
        params=cmd+(["--halt",cause] if cause else [])
        with (folder/"unit.log").open("ab") as log:
            job=subprocess.Popen(params,stdin=subprocess.PIPE,stdout=log,stderr=log,
                                 start_new_session=True,close_fds=True,**dc5_runtime.child_options())
            try:
                clock=Clock(guard if not cause else {"idle_s":120,"elapsed_s":180},time.monotonic())
                draining=None
                event=dict(mode=mode,pid=job.pid,started=time.time())
                events.append(event)
                update()
                while True:
                    try:
                        code=job.wait(timeout=1)
                        break
                    except subprocess.TimeoutExpired:
                        marker=observe(folder)
                        now=time.monotonic()
                        if dc5_runtime.cancelled():
                            draining=draining or now
                            if now-draining>=32:
                                terminate(job)
                                from .models import Stop
                                raise Stop("dc5_stopped")
                        expired=clock.check(marker,now)
                        event.update(high_water=clock.high,idle_s=now-clock.last,elapsed_s=now-clock.start)
                        update()
                        if expired and job.poll() is None:
                            event["timeout"]=expired
                            update()
                            terminate(job)
                            code=job.returncode
                            break
                event.update(exit=code,finished=time.time())
                update()
            finally:
                if job.poll() is None:terminate(job)
                job.stdin.close()
        if code==0:
            marker=read(folder/"TERMINAL.json")
            report=read(folder/"summary.json")
            require(marker["summary_sha256"]==file_sha(folder/"summary.json") and
                    marker["plan"]==report["plan"]==digest(plan) and report["unit_pid"]==job.pid and
                    marker["status"]==report["result"]["status"],"stale unit result")
            return report
        if code==86 and plan.get("fault") in ("coordinator-exit","grade-restart") and plan["kind"]==LOCAL:
            if unique_marker(folder/"injected-coordinator-process"):
                os._exit(86)
        if cause:
            from .models import Stop
            raise Stop(cause,run)
        cause=event.get("timeout",CAUSES[2])
    raise RuntimeError("unit monitor ended unexpectedly")

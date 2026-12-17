"""An OS process outside the worker pool monitors a single immutable experiment."""
from __future__ import annotations

from pathlib import Path
import os
import subprocess
import sys
import time

from courtkit.util import atomic,read,canonical,digest,require,exclusive
from .config import ROOT
from . import LIVE,dc5_runtime


def command(action,home,inputs,plan,opts):
    if "study" in plan:action="_study"+action
    args = [sys.executable,"-I","-S","-B",str(ROOT/"bench.py"),action,
            "--output",str(home.parent.parent),"--experiment",plan["experiment"],
            "--inputs",str(inputs),"--pin",digest(plan)]
    if plan["kind"]==LIVE:
        args.extend(["--formal","--approval",str(opts.approval.resolve()),"--confirm",opts.confirm])
    return args


def launch(home,inputs,plan,opts):
    dc5_runtime.validate_master(home,plan)
    dc5_runtime.checkpoint()
    home.mkdir(mode=0o700,parents=True,exist_ok=True)
    require(not home.is_symlink(),"invalid work directory")
    with exclusive(home/"supervisor.lock") as fd:
        with exclusive(home/"coordinator.lock"):
            path = home/"plan.json"
            if path.exists():
                require(read(path)==plan,"experiment already bound to different inputs or parameters")
            else:
                atomic(path,plan)
        if opts.background:
            # Transfer the held lock to the detached supervisor in the same open-file description.
            cmd = command("_supervisor",home,inputs,plan,opts)+["--inherited",str(fd.fileno())]
            with (home/"supervisor.log").open("ab") as log:
                job = subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=log,stderr=log,
                                        start_new_session=True,pass_fds=(fd.fileno(),))
            print(canonical(dict(status="detached",supervisor=job.pid,path=str(home),plan=digest(plan))))
            return 0
        return monitor(home,inputs,plan,opts,fd.fileno())


def monitor(home,inputs,plan,opts,fd):
    import fcntl
    require(fd is not None and os.path.samestat(os.fstat(fd),os.stat(home/"supervisor.lock")),"unowned supervisor")
    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    start = time.monotonic()
    key = str(time.time_ns())
    path = home/"history"/(key+".json")
    events = []
    def update(**extra):
        report = dict(experiment=plan["experiment"],plan=digest(plan),supervisor=os.getpid(),
                      heartbeat=time.time(),elapsed_s=time.monotonic()-start,history=events,**extra)
        atomic(path,report)
        atomic(home/"supervisor.json",report)
    cmd = command("_coordinator",home,inputs,plan,opts)
    for attempt in range(3):
        if dc5_runtime.cancelled():
            update(state="stopped")
            return 5
        with (home/"coordinator.log").open("ab") as log:
            child = subprocess.Popen(cmd,stdin=subprocess.DEVNULL,stdout=log,stderr=log,
                                     **dc5_runtime.child_options())
            events.append(dict(coordinator=child.pid,started=time.time(),attempt=attempt+1))
            last,changed = time.monotonic(),None
            draining=None
            try:
                while True:
                    update(state="running",coordinator=child.pid)
                    try:
                        code = child.wait(timeout=2)
                        break
                    except subprocess.TimeoutExpired:
                        if dc5_runtime.cancelled():
                            draining=draining or time.monotonic()
                            if time.monotonic()-draining>40:
                                child.terminate()
                                try:child.wait(timeout=4)
                                except subprocess.TimeoutExpired:child.kill();child.wait(timeout=3)
                                update(state="stopped")
                                return 5
                        paths = [*(home/"status").glob("*.json"),home/"ledger.db-wal",home/"ledger.db"]
                        if "study" in plan:
                            paths.extend((home/"units").glob("*/ledger.db*"))
                            paths.extend((home/"units").glob("*/status/*.json"))
                            paths.extend((home/"units").glob("*/watch.json"))
                        current=0
                        for p in paths:
                            try:current=max(current,p.stat().st_mtime_ns)
                            except FileNotFoundError:pass
                        if changed!=current:
                            changed,last = current,time.monotonic()
                        if time.monotonic()-last>(1550 if "study" in plan else 1200):
                            events[-1]["inactivity"] = True
                            child.kill()
                            code = child.wait()
                            break
            except BaseException:
                if child.poll() is None:
                    child.terminate()
                    child.wait(timeout=30)
                update(state="interrupted")
                raise
        events[-1].update(exit=code,finished=time.time())
        if code in (0,4):
            report = read(home/"summary.json")
            require(report["plan"]==digest(plan) and report["coordinator"]["pid"]==child.pid,
                    "inconsistent coordinator outcome")
            status = report["status"]
            update(state=status)
            summary = {k:report[k] for k in ("status","verified_cases","verified_hearings","verified_grades",
                                               "eligible_formal_grades","kind","experiment")}
            print(canonical(dict(summary,output=str(home),new_attempts=report["coordinator"]["new_attempts"],
                                 new_adoptions=report["coordinator"]["new_adoptions"],restarts=attempt)))
            return code
        if dc5_runtime.cancelled():
            update(state="stopped")
            return 5
        if code>0 and code!=86:
            break
        update(state="recovering")
        dc5_runtime.pause(.15*2**attempt)
    update(state="coordinator_failed")
    print(canonical(dict(status="coordinator_failed",log=str(home/"coordinator.log"))))
    return 5

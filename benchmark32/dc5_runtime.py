"""DC5 admission and stop boundaries.

Only the independent, pinned A process owns the authenticated writer. A native case
has an inherited message socket, its own ledger and a shared, absolute stop directory.
Offline studies have a separate, credential-free controller and real socket-pair writes.
"""
from __future__ import annotations
import contextlib
import fcntl
import hashlib
import os
from pathlib import Path
import re
import socket
import stat
import sys
import time
from courtkit.util import read, require, digest, atomic
from . import LOCAL,LIVE
from .models import Stop

from . import dc5_gate004 as authority
BATCH=authority.ID
CASES=authority.CASES
ROOT=Path("<PROJECT_ROOT>")
LIVE_ROOT=ROOT/"state"
BRIDGE=None
_OWNER=None
_RUNNING=None

def private(path,folder=False):
    st=path.lstat()
    require(path.is_absolute() and path.resolve()==path and st.st_uid==os.getuid()
            and not st.st_mode&0o077 and (stat.S_ISDIR(st.st_mode) if folder else
            stat.S_ISREG(st.st_mode) and st.st_nlink==1),"private controller directory required")
    return path

def lockfile(path):
    fd=os.open(path,os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
    try:
        st=os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and st.st_nlink==1 and st.st_uid==os.getuid()
                and not st.st_mode&0o077,"invalid slot")
        return fd
    except BaseException:
        os.close(fd)
        raise

def occupied(path):
    with private(path).open("rb") as f:
        try:fcntl.flock(f,fcntl.LOCK_SH|fcntl.LOCK_NB)
        except BlockingIOError:return True
    return False

def require_launcher(here):
    global BRIDGE,_OWNER
    require(here==ROOT/"frozen/app/bench.py" and os.environ.get("DC5_BATCH")==BATCH
            and sys.argv[1] in ("study","_study_coordinator","_study_unit")
            and not any(x in sys.argv for x in ("--background","--source","--fault","--regrade"))
            and os.environ.get("DC5_STATE")==str(LIVE_ROOT) and not os.isatty(0),
            "independent terminal ownership required")
    case=os.environ["DC5_CASE"]
    require(case in CASES and os.environ["HOME"]==str(LIVE_ROOT/("private-"+case))
            and not any("API_KEY" in k or "TOKEN" in k for k in os.environ),"private native unit required")
    fd=int(os.environ["DC5_FD"])
    require(fd>2 and stat.S_ISSOCK(os.fstat(fd).st_mode),"missing anonymous broker")
    with socket.socket(fileno=os.dup(fd)) as s:
        require(s.family==socket.AF_UNIX and s.getsockopt(socket.SOL_SOCKET,socket.SO_TYPE)==socket.SOCK_DGRAM,
                "not the local capability")
        s.getpeername()
    os.set_inheritable(fd,False)
    parent=int(os.environ.get("DC5_PARENT",os.environ["DC5_OWNER"]))
    require(os.getppid()==parent>1,"detached supervisor")
    gate=authority.Gate(private(LIVE_ROOT,True))
    owner=int(os.environ["DC5_OWNER"])
    require(owner>1 and occupied(LIVE_ROOT/"native-owner.lock") and occupied(LIVE_ROOT/"supervisor.lock")
            and occupied(LIVE_ROOT/("native-"+case+".lock")) and
            hashlib.sha256(private(ROOT/"frozen/manifest.json").read_bytes()).hexdigest()==gate.binding["manifest"],
            "unowned terminal")
    proof=os.environ["DC5_BINDING"]
    require(gate.binding["proof"]==proof and re.fullmatch("[0-9a-f]{64}",proof),
            "unbound native claim")
    BRIDGE=(gate,case,fd,owner,parent)
    _OWNER=parent
    checkpoint()
    def local_only(event,args):
        if event in ("socket.connect","socket.bind"):
            addr=args[1]
            if (isinstance(addr,tuple) and addr[0]=="127.0.0.1") or (
                isinstance(addr,(str,bytes)) and Path(os.fsdecode(addr)).is_relative_to(Path(os.environ["HOME"]))):
                return
            raise PermissionError("native worker has no external route")
        if event in ("socket.getaddrinfo","socket.gethostbyname","socket.gethostbyaddr","socket.sendto"):
            raise PermissionError("broker required")
        if event=="socket.sendmsg" and args[0].fileno()!=fd:
            raise PermissionError("foreign broker descriptor")
    sys.addaudithook(local_only)

def validate_master(home,master):
    if master["kind"]!=LIVE:return
    if BRIDGE is None:raise Stop("dc5_independent_entry_required")
    gate,c,_,_,_=BRIDGE
    expected=ROOT/"frozen/evidence"/c/"plan.json"
    require(master==read(private(expected)) and digest(master)==gate.binding["plan"] and master["experiment"]==BATCH+"_"+c and
            home==gate.root/"runs/formal"/master["experiment"] and master["inputs"].keys()=={c}
            and master["hearing_counts"]=={"GPT":1} and master["grading_counts"]=={"GPT":1,"Seed":1}
            and master["release"]==read(gate.ledger)["edition"] and not master.get("regrade"),
            "frozen plan required")
    checkpoint()

def child_options():
    checkpoint()
    if BRIDGE:
        return dict(pass_fds=(BRIDGE[2],),env=dict(os.environ,DC5_PARENT=str(os.getpid())))
    return {}

def checkpoint():
    if _OWNER and os.getppid()!=_OWNER:
        raise Stop("dc5_owner_lost")
    if BRIDGE:
        gate,c,_,owner,_=BRIDGE
        try:
            os.kill(owner,0)
            h=read(private(gate.root/"heartbeat.json"))
            if (h["batch"]!=BATCH or h["owner"]!=owner or h["stopping"] or
                not -1<=time.time()-h["at"]<=12 or not occupied(gate.root/"native-owner.lock")):
                raise Stop("dc5_owner_lost")
            gate.before_send(c)
        except (KeyError,ValueError,OSError):
            raise Stop("dc5_stopped" if gate.stopped() else "dc5_owner_lost") from None
    elif _RUNNING:
        _RUNNING.check()

def cancelled():
    try:checkpoint()
    except Stop:return True
    return False

def pause(delay):
    end=time.monotonic()+delay
    while True:
        checkpoint()
        left=end-time.monotonic()
        if left<=0:return
        time.sleep(min(.1,left))

class LocalStop:
    """STOP.request closes admission. The exclusive barrier drains bounded writes only."""
    def __init__(self,root,deadline=None):
        self.root=private(Path(root),True)
        self.deadline=deadline
    def check(self):
        if (self.deadline is not None and time.time()>=self.deadline or
            any(os.path.lexists(self.root/k) for k in ("STOP.request","STOP"))):
            raise Stop("dc5_stopped")
    @contextlib.contextmanager
    def lock(self,how):
        fd=lockfile(self.root/"writer.lock")
        try:
            fcntl.flock(fd,how)
            yield
        finally:os.close(fd)
    @contextlib.contextmanager
    def sending(self):
        with self.lock(fcntl.LOCK_SH):
            self.check()
            yield
    def stop(self):
        try:
            fd=os.open(self.root/"STOP.request",os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        except FileExistsError:pass
        else:os.close(fd)
        with self.lock(fcntl.LOCK_EX):
            if not os.path.lexists(self.root/"STOP"):
                atomic(self.root/"STOP",dict(stopped_ns=time.time_ns()))

def init_offline():
    global _RUNNING,_OWNER
    if sys.argv[1:2] in (["_study_coordinator"],["_study_unit"],["_coordinator"]):
        _OWNER=os.getppid()
    tmp=os.environ.get("DC5_LOCAL_TMP")
    if tmp and os.environ.get("COURTROOM_TEST_SANDBOX")=="1":
        p=Path(tmp)/"dc5-isolated.json"
        if p.exists():
            cfg=read(private(p))
            require(cfg.get("kind")==LOCAL and cfg.keys()=={"kind","limits","deadline"} and
                    type(cfg["deadline"]) in (float,int),"isolated configuration only")
            _RUNNING=LocalStop(p.parent,cfg["deadline"])
            _RUNNING.config=cfg
            checkpoint()

def attach(pool,plan):
    from .dc5_slots import Slots
    if plan["kind"]==LIVE:
        if not BRIDGE:raise Stop("dc5_independent_entry_required")
        gate,c,*_=BRIDGE
        require(plan==read(private(ROOT/"frozen/evidence"/c/"unit.json"))
                and pool.routing.plan_hash==digest(plan)==gate.binding["unit"],"foreign unit")
        pool.dc5=Slots.live(gate.root,plan)
    elif _RUNNING:
        c=plan["unit"]["case"]
        require(c in CASES and plan["kind"]==LOCAL,"foreign local study")
        pool.dc5=Slots.local(_RUNNING,c,_RUNNING.config["limits"])
        pool.simulator.span=pool.dc5.observe
    else:
        return
    pool.dc5.case=plan["unit"]["case"]

def writing(pool):
    if pool.routing.kind!=LOCAL:raise Stop("unbrokered_write")
    slots=getattr(pool,"dc5",None)
    if slots:
        return slots.controller.sending()
    return contextlib.nullcontext()

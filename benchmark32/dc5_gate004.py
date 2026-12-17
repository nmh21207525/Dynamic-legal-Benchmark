"""Fresh 004-only scope, bound to a separate one-shot owner decision and explicit cutoff."""
from pathlib import Path
from contextlib import contextmanager
import os,time,fcntl,re,stat,json,tempfile,hashlib
ID="dc5_004_transport_r1"
CASES=("004",)
def check(value):
    if not value:raise ValueError("004 authorization binding")
def regular(p):
    s=p.lstat()
    check(p.is_absolute() and p.resolve()==p and s.st_uid==os.getuid() and
          stat.S_ISREG(s.st_mode) and not s.st_mode&0o077 and s.st_nlink==1 and s.st_size<65536)
    return p
def get(p):
    return json.loads(regular(p).read_bytes())
def create(p,obj):
    fd,stage=tempfile.mkstemp(dir=p.parent,prefix=".pending-")
    try:
        with os.fdopen(fd,"wb") as f:
            f.write(json.dumps(obj,sort_keys=True,separators=(",",":")).encode())
            f.flush()
            os.fsync(f.fileno())
        os.link(stage,p)
        os.unlink(stage)
        d=os.open(p.parent,os.O_DIRECTORY|os.O_RDONLY)
        try:os.fsync(d)
        finally:os.close(d)
    finally:
        if os.path.exists(stage):os.unlink(stage)

class Gate:
    def __init__(self,root,now=time.time):
        self.root=Path(root)
        s=self.root.lstat()
        check(self.root.is_absolute() and self.root.resolve()==self.root and stat.S_ISDIR(s.st_mode)
              and s.st_uid==os.getuid() and not s.st_mode&0o077)
        self.now=now
        self.ledger=self.root/"scope.json"
        self.binding=get(self.ledger)
        b=self.binding
        check(set(b)=={"batch","edition","case","deadline","proof","plan","unit","manifest"} and b["batch"]==ID
              and b["case"]=="004" and re.fullmatch("DC32-[0-9a-f]{16}",b["edition"])
              and all(re.fullmatch("[0-9a-f]{64}",b[k]) for k in ("proof","plan","unit","manifest"))
              and type(b["deadline"]) is int)
        self.deadline=b["deadline"]
    @contextmanager
    def lock(self,name="writer",shared=False,once=False):
        check(name in ("writer","supervisor","native-owner","native-004","arm"))
        fd=os.open(self.root/(name+".lock"),os.O_RDWR|os.O_CREAT|os.O_NOFOLLOW,0o600)
        try:
            s=os.fstat(fd)
            check(s.st_uid==os.getuid() and stat.S_ISREG(s.st_mode) and not s.st_mode&0o077 and s.st_nlink==1)
            fcntl.flock(fd,(fcntl.LOCK_SH if shared else fcntl.LOCK_EX)|(fcntl.LOCK_NB if once else 0))
            yield
        finally:os.close(fd)
    def stopped(self):
        return self.now()>=self.deadline or any(os.path.lexists(self.root/k) for k in ("STOP","STOP.request"))
    def _open(self):
        check(not self.stopped() and get(self.ledger)==self.binding)
    def stop(self):
        try:
            f=os.open(self.root/"STOP.request",os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
            os.close(f)
        except FileExistsError:pass
        with self.lock():
            if not os.path.lexists(self.root/"STOP"):
                create(self.root/"STOP",dict(batch=ID,at=int(self.now())))
    def claim(self):
        with self.lock():
            self._open()
            check(not os.path.lexists(self.root/"004.result.json") and not os.path.lexists(self.root/"runs"))
            create(self.root/"004.claim.json",self.binding)
    def _active(self,c):
        check(c=="004" and get(self.root/"004.claim.json")==self.binding and not os.path.lexists(self.root/"004.result.json"))
    @contextmanager
    def sending(self,c):
        with self.lock(shared=True):
            self._active(c)
            self._open()
            yield
    def before_send(self,c):
        with self.sending(c):pass
    def finish(self,status):
        check(status in ("technical_failure","user_stop","shared_block","unknown","completed","pending_score","agent_failure"))
        with self.lock():
            self._active("004")
            create(self.root/"004.result.json",dict(batch=ID,case="004",status=status,ts=int(self.now())))

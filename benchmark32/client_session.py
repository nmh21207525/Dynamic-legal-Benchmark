"""Sealed deltas of client-authored sessions. Never manufacture a message on recovery."""
from __future__ import annotations
import base64
from hashlib import sha256
import os
from pathlib import Path
import re
from courtkit.util import require,digest,loads

PATH=re.compile(r"sessions/\d{4}/\d{2}/\d{2}/rollout-[0-9T:-]+-([0-9a-f-]{36})\.jsonl")

class Journal:
    def __init__(self,db,home):
        self.db,self.home=db,Path(home)
        self.run=db.plan["unit"]["id"]
        self.tid=None
        self.seq=self.size=0
        self.pin=digest([db.pin,self.run,"native-journal-v1"])
        self.hasher=sha256()
        self.path=None
        self.pull=None

    def restore(self):
        entries=self.db.all("SELECT slot FROM publications WHERE run=? AND slot LIKE 'session/v1/%' ORDER BY slot",self.run)
        for row in entries:
            slot=f"session/v1/{self.seq:09d}"
            saved=self.db.result(self.run,slot)
            require(row[0]==slot and saved and saved["prev"]==self.pin and saved["start"]==self.size,
                    "broken native session checkpoint")
            rel=saved["path"]
            m=PATH.fullmatch(rel)
            require(m and m[1]==saved["thread"],"unsafe session identity")
            delta=base64.b64decode(saved["delta"],validate=True)
            if not self.seq:
                self.tid=saved["thread"]
                header=loads(delta.split(b"\n",1)[0])
                require(header["type"]=="session_meta" and header["payload"]["id"]==self.tid,
                        "wrong client thread")
                self.path=self.home/rel
                self.path.parent.mkdir(exist_ok=True,parents=True,mode=0o700)
                require(self.path.parent.resolve().is_relative_to(self.home) and not self.path.exists(),
                        "nonempty session directory")
            require(self.path==self.home/rel and self.tid==saved["thread"],"different client")
            self.hasher.update(delta)
            self.size+=len(delta)
            self.pin=self.hasher.hexdigest()
            require(self.pin==saved["sha256"] and delta.endswith(b"\n"),"damaged session checkpoint")
            with self.path.open("ab") as f:
                f.write(delta)
            self.seq+=1
        prior=self.db.one("""select c.id from calls c join accepted a using(id)
                     where c.run=? and c.slot like 'turn/%' and json_extract(c.descriptor,'$.transport')='native-mcp'
                     order by c.rowid desc limit 1""",self.run)
        if prior:
            require(self.tid and self.seq and saved["marker"] in ("submit/"+prior[0],"delivered/"+prior[0]),
                    "a committed client turn lacks a bound session")
        return self.tid

    def before_commit(self,tid,window):
        import time
        end=time.monotonic()+2
        while not self.save(tid,"submit/"+window.ident,window.id.encode()):
            require(time.monotonic()<end,"native client did not persist the window")
            time.sleep(.02)

    def save(self,tid,marker,required=None):
        if self.pull is not None:self.pull(tid)
        if not self.tid:
            files=list((self.home/"sessions").glob("*/*/*/rollout-*-"+tid+".jsonl"))
            if not files:
                return False
            require(len(files)==1,"ambiguous client session")
            self.tid=tid
            self.path=files[0]
        require(tid==self.tid and not self.path.is_symlink() and self.path.resolve().is_relative_to(self.home)
                and self.path.stat().st_size>=self.size,"native session lost")
        with self.path.open("rb") as f:
            f.seek(self.size)
            delta=f.read()
        delta=delta[:delta.rfind(b"\n")+1]
        if not delta or required and required not in delta:
            return False
        self.hasher.update(delta)
        pin=self.hasher.hexdigest()
        record=dict(prev=self.pin,thread=tid,start=self.size,path=self.path.relative_to(self.home).as_posix(),
                    sha256=pin,marker=marker,delta=base64.b64encode(delta).decode("ascii"))
        self.db.publish(self.run,f"session/v1/{self.seq:09d}",record)
        self.pin=pin
        self.size+=len(delta)
        self.seq+=1
        return True

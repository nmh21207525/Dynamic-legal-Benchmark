"""Nonblocking all-or-release acquisition of per-route and machine-wide service slots."""
from __future__ import annotations
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import threading
import time
from urllib.parse import urlsplit
from courtkit.util import canonical,digest,require,atomic
from .dc5_runtime import checkpoint,lockfile,private
from .network import WireIssue
from .models import TEST_MODELS

def role(key):
    if key in ("A","B"):return "lawyer"
    if key in ("F","G"):return "grading"
    if key in ("C","D","E"):return "environment"
    raise ValueError("unregistered role")

def caps(limits):
    require(set(limits)=={"cases","lawyer","grading","environment","host"}
            and all(type(n) is int and 1<=n<=64 for n in limits.values())
            and limits["cases"] in (1,2,4,8),"unrecognized local capacity")
    return limits

class Slots:
    def __init__(self,root,case,table,ctrl=None):
        self.controller=ctrl
        self.case=case
        self.table=table
        self.root=root/"dc5-capacity"
        self.root.mkdir(mode=0o700,exist_ok=True)
        private(self.root,True)
        # Bind each shared pool to its limit. No worker can silently enlarge it.
        for key,n in set(pair for row in table.values() for pair in row):
            folder=self.root/digest(key)
            folder.mkdir(mode=0o700,exist_ok=True)
            private(folder,True)
            fd=lockfile(folder/"limit")
            try:
                fcntl.flock(fd,fcntl.LOCK_EX)
                size=os.pread(fd,32,0)
                if size:require(size==str(n).encode(),"capacity configuration changed")
                else:
                    os.write(fd,str(n).encode())
                    os.fsync(fd)
            finally:os.close(fd)

    @classmethod
    def live(cls,root,plan):
        t={}
        for k,v in plan["models"].items():
            h=urlsplit(v["url"]).hostname.lower()
            t[k]=((("route",k),v["limit"]),(("host",h),v["service_limit"]))
        return cls(root,plan["unit"]["case"],t)

    @classmethod
    def local(cls,ctrl,case,limits):
        caps(limits)
        table={k:((("role",role(k)),limits[role(k)]),(("host","isolated"),limits["host"]))
               for k in TEST_MODELS}
        return cls(ctrl.root,case,table,ctrl)

    def check(self):
        checkpoint()
        if self.controller:self.controller.check()

    def take(self,key,size):
        directory=self.root/digest(key)
        for i in range(size):
            fd=lockfile(directory/str(i))
            try:
                fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
                return fd
            except BlockingIOError:os.close(fd)
            except BaseException:
                os.close(fd)
                raise
        return None

    @contextmanager
    def reserve(self,name,deadline,progress):
        self.check()
        route,host=self.table[name]
        begin=time.monotonic_ns()
        mark=getattr(progress,"capacity_mark",lambda k:progress.update({k:time.monotonic_ns()}))
        mark("queue_started_ns")
        # No request may monopolize a route while waiting for a host or vice versa.
        end=min(deadline,time.monotonic()+55)
        waiting=[0,0]
        while True:
            self.check()
            if hasattr(progress,"check_open"):progress.check_open()
            if time.monotonic()>=end:raise WireIssue("capacity_timeout")
            start=time.monotonic_ns()
            fd=self.take(*route)
            idx=0
            if fd is not None:
                try:
                    service=self.take(*host)
                    if service is not None:
                        try:
                            self.check()
                            if time.monotonic()>=end:raise WireIssue("capacity_timeout")
                            mark("route_acquired_ns")
                            mark("capacity_acquired_ns")
                            progress.update(queue_s=(time.monotonic_ns()-begin)/1e9,
                                route_wait_ns=waiting[0],host_wait_ns=waiting[1])
                            yield
                            return
                        finally:os.close(service)
                    idx=1
                finally:os.close(fd)
            time.sleep(min(.02,max(0,end-time.monotonic())))
            waiting[idx]+=time.monotonic_ns()-start

    def observe(self,model,start,end):
        # Called inside the isolated upstream, never from an authenticated channel.
        key,=[k for k,v in TEST_MODELS.items() if v==model]
        info=dict(case=self.case,role=role(key),route=key,pid=os.getpid(),start_ns=start,end_ns=end)
        target=self.root/("service-"+str(os.getpid())+".jsonl")
        fd=os.open(target,os.O_WRONLY|os.O_APPEND|os.O_CREAT|os.O_NOFOLLOW,0o600)
        try:
            line=(canonical(info)+"\n").encode()
            require(os.write(fd,line)==len(line),"partial isolated telemetry")
        finally:os.close(fd)

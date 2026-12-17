"""Dedicated credential holder for the official Responses proxy.

Agent networking is always separate from the authenticated proxy. The outer
process only connects encrypted bytes to the declared service. No authenticated
port is ever bound on the shared host.
"""
from __future__ import annotations
from pathlib import Path
import os
import http.client
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
from courtkit.util import require,file_sha,sha
from . import LIVE
from .capacity import MAX_RESPONSE
from .codex_wire import EDITION,AUTH_LINUX,ENDPOINT,from_sse,CREDENTIALS
from .linux_client import Guest,BOOT,send,receive
from .linux_image import Image
from .models import Stop
from .network import remaining,WireIssue,classify

CERT=Path("/etc/ssl/certs/ca-certificates.crt")
HOSTS=b"127.0.0.1 localhost cf.api.fan\n"

class Private(Guest):
    def __init__(self,work,profile,*,test=False):
        super().__init__(work,None,None)
        self.test=test
        self.proc=None
        self.mux={}
        self.closed=False
        self.profile=profile
        self.send_lock=threading.Lock()
        self.created=0
        self.transfers=0

    def image(self,root,exe):
        path=self.work/"authram"
        with path.open("xb") as f:
            with (root/"base.cpio").open("rb") as base:shutil.copyfileobj(base,f)
            m=Image(f)
            m.file("init",BOOT,0o555)
            m.file("auth",exe.read_bytes(),0o555)
            m.file("etc/hosts",HOSTS)
            m.file("etc/ssl/certs/ca-certificates.crt",CERT.read_bytes())
            m.file("timing_wire.py",Path(__file__).with_name("timing_wire.py").read_bytes())
            m.file("control.py",Path(__file__).with_name("linux_auth.py").read_bytes())
            m.file("linux_guest.py",Path(__file__).with_name("linux_guest.py").read_bytes())
            if self.test:m.file("dry",b"1")
            m.end()
        return path

    def native_command(self,exe):
        from .linux_native import binaries
        p=self.profile
        require(file_sha(p["bwrap"])==p["bwrap_sha256"] and file_sha(p["bridge_python"])==p["bridge_python_sha256"],
                "auth isolation changed")
        py,lib,files=binaries(p["bwrap"])
        prefix=Path(__file__).resolve().parent
        hosts=self.work/"hosts"
        hosts.write_bytes(HOSTS)
        files.update({"/auth":str(exe),"/etc/hosts":str(hosts),str(CERT):str(CERT),str(lib):str(lib),
                      "/timing_wire.py":str(prefix/"timing_wire.py"),"/control.py":str(prefix/"linux_auth.py"),"/linux_guest.py":str(prefix/"linux_guest.py")})
        if self.test:files["/dry"]=str(hosts)
        # Separate trusted network namespace for the official proxy. Only this
        # process tree may bind the local TLS relay. The clients have no caps.
        argv=[p["bwrap"],"--die-with-parent","--unshare-all","--unshare-user","--unshare-net",
              "--uid","0","--gid","0","--disable-userns","--cap-drop","ALL","--cap-add","CAP_NET_BIND_SERVICE",
              "--clearenv","--proc","/proc","--dev","/dev","--tmpfs","/tmp"]
        for dst,src in files.items():argv.extend(["--ro-bind",src,dst])
        argv+=["--remount-ro","/","--chdir","/","--",py,"-ISB","/control.py","native",os.readlink("/proc/self/ns/net")]
        return argv

    def native(self,exe):
        argv=self.native_command(exe)
        self.wire,wa=socket.socketpair()
        self.sync,sa=socket.socketpair()
        self.sockets=[self.wire,self.sync]
        with wa,sa:
            return subprocess.Popen(argv,env={"LANG":"C","PATH":"/usr/bin:/bin"},close_fds=True,
                stdin=wa,stdout=sa,stderr=subprocess.DEVNULL,cwd=self.work)

    def boot(self):
        p=self.profile
        exe=Path(p["responses_proxy"])
        require(file_sha(exe)==p["proxy_sha256"]==AUTH_LINUX,"different authentication binary")
        if p["sandbox"]=="linux-no-nic-virtio-v1":
            self.proc=super().start(p,exe,subprocess.DEVNULL,False)
        else:
            require(p["sandbox"]=="linux-userns-bwrap-v1","unverified authenticator isolation")
            self.proc=self.native(exe)
        self.wire.settimeout(90)
        require(receive(self.wire)==(b"test" if self.test else b"private-auth-v1"),"auth separation not proven")

    def arm(self,key):
        require(self.proc is not None and self.proc.poll() is None and not self.closed,"no credential holder")
        if self.test:require(key=="isolated-proxy-test","self-test cannot see a live credential")
        else:
            self.worker=threading.Thread(target=self.tunnel,daemon=True)
            self.worker.start()
        send(self.wire,key.encode("ascii"))
        require(receive(self.wire)==b"ready","auth startup failed")

    def back(self,data):
        with self.send_lock:
            if not self.closed:send(self.sync,data)

    def incoming(self,channel,s):
        try:
            while not self.closed:
                data=s.recv(65536)
                if not data:break
                self.back(b"D"+channel+data)
        except OSError:pass
        finally:
            self.mux.pop(channel,None)
            s.close()
            try:self.back(b"-"+channel)
            except OSError:pass

    def tunnel(self):
        # Fixed destination only. TLS certificate and hostname verification
        # belong to the unmodified official proxy. No TLS interception here.
        try:
            while not self.closed:
                data=receive(self.sync)
                code,key=data[:1],data[1:13]
                require(len(key)==12 and code in (b"+",b"-",b"D"),"malformed TLS frame")
                try:
                    if code==b"+":
                        require(len(data)==13 and key not in self.mux and len(self.mux)<4,"unknown TLS session")
                        s=socket.create_connection(("cf.api.fan",443),timeout=15)
                        s.settimeout(600)
                        self.mux[key]=s
                        self.created+=1
                        threading.Thread(target=self.incoming,args=(key,s),daemon=True).start()
                    elif key in self.mux:
                        s=self.mux[key]
                        if code==b"D":s.sendall(data[13:])
                        else:s.shutdown(socket.SHUT_RDWR)
                except (OSError,KeyError):
                    self.back(b"-"+key)
        except (OSError,ValueError,EOFError):pass

    def post(self,frame,deadline,*,progress=None):
        self.wire.settimeout(remaining(deadline))
        if hasattr(progress,"begin_send"):
            progress.begin_send()
        # Local capability prefix ends here. No client identifiers, payload
        # bytes, settings or claims about the caller are supplied by Python.
        send(self.wire,b"POST /v1/responses HTTP/1.1\r\n"+frame.head+frame.raw)
        self.upload_complete_ns=time.monotonic_ns()
        if progress is not None:
            progress["upload_complete_ns"]=self.upload_complete_ns
        self.wire.settimeout(remaining(deadline))
        raw=receive(self.wire)
        self.transfers+=1
        status,delay=struct.unpack(">Iq",raw[:12])
        self.first_output_ns=delay if delay>=0 else None
        return status,raw[12:]

    def close(self):
        if self.closed:return
        self.closed=True
        for s in tuple(self.mux.values()):
            try:s.shutdown(socket.SHUT_RDWR)
            except OSError:pass
            s.close()
        if self.proc is not None:
            child=self.proc
            if child.poll() is None:
                try:
                    self.wire.settimeout(.25)
                    send(self.wire,b"close")
                    child.wait(timeout=.6)
                except (OSError,subprocess.TimeoutExpired):
                    child.terminate()
                    try:child.wait(timeout=2)
                    except subprocess.TimeoutExpired:child.kill();child.wait(timeout=2)
            for f in (child.stdin,child.stdout):
                if f:f.close()
        super().close()

class Access:
    def __init__(self,pool):
        self.pool=pool
        self.lock=threading.Lock()
        self.free=[]
        self.closed=False
    def close(self):
        with self.lock:
            self.closed=True
            for holder,folder in self.free:
                holder.close()
                folder.cleanup()
            self.free.clear()
    def send(self,route,client,deadline,stat,capture):
        frame,profile=client
        pool=self.pool
        from . import LIVE as ACTUAL_LIVE
        if pool.routing.kind==ACTUAL_LIVE:
            raise Stop("dc5_independent_entry_required")
        require(pool.routing.kind==LIVE and pool.simulator is None and profile["wire"]==EDITION and
                route.url==ENDPOINT and route.env in CREDENTIALS and not route.idem and
                not self.closed and frame.stream is None,"unapproved provider transport")
        route.check_client()
        if route.name in pool.blocked:raise Stop(pool.blocked[route.name])
        if pool.routing.expires<=time.time():raise Stop("authorization_expired")
        if route.name not in pool._keys:raise Stop("missing_or_invalid_credential_"+route.name)
        slot=pool.limits[route.name]
        service=pool.groups.get("cf.api.fan")
        t=time.monotonic()
        if hasattr(stat,"capacity_mark"):stat.capacity_mark("queue_started_ns")
        if not slot.acquire(timeout=remaining(deadline)):raise WireIssue("capacity_timeout")
        acquired=used=False
        holder=folder=None
        try:
            if hasattr(stat,"capacity_mark"):stat.capacity_mark("route_acquired_ns")
            if service:
                acquired=service.acquire(timeout=remaining(deadline))
                if not acquired:raise WireIssue("capacity_timeout")
            if hasattr(stat,"capacity_mark"):stat.capacity_mark("capacity_acquired_ns")
            stat.update(queue_s=time.monotonic()-t,transport=EDITION)
            with self.lock:
                for i,(prior,tmp) in enumerate(self.free):
                    if prior.env==route.env and prior.profile["proxy_sha256"]==profile["proxy_sha256"]:
                        holder,folder=self.free.pop(i)
                        break
            if holder is None:
                folder=tempfile.TemporaryDirectory(prefix="private-auth-",dir="/dev/shm" if Path("/dev/shm").is_dir() else None)
                if profile["sandbox"]=="darwin-seatbelt-v1":
                    from .mac_auth import Dedicated
                    holder=Dedicated(Path(folder.name),profile)
                else:
                    holder=Private(Path(folder.name),profile)
                holder.env=route.env
                holder.boot()
                holder.arm(pool._keys[route.name])
                with pool.lock:
                    pool.created+=1
                    holder.serial=pool.created
            require(not holder.test and holder.profile["proxy_sha256"]==profile["proxy_sha256"]
                    and holder.profile["sandbox"]==profile["sandbox"],"credential domain changed")
            remaining(deadline)
            if self.closed or pool.routing.expires<=time.time():raise Stop("authorization_expired")
            before=holder.created
            stat.update(connection=holder.serial,sent_wall_ns=time.time_ns(),sent_ns=time.monotonic_ns())
            stat["proxy_ready_ns"]=stat["sent_ns"]
            if hasattr(stat,"delivered"):
                stat.delivered()
            try:
                status,stream=holder.post(frame,deadline,progress=stat)
            finally:
                if hasattr(stat,"begin_send") and "write_started_ns" not in stat and "upload_complete_ns" not in stat:
                    stat["proxy_ready_ns"]=stat.pop("sent_ns")
                    stat["proxy_ready_wall_ns"]=stat.pop("sent_wall_ns")
            stat.update(body_received_ns=time.monotonic_ns(),upload_complete_ns=holder.upload_complete_ns)
            stat["first_output_ns"]=holder.first_output_ns
            stat.update(http_status=status,tls_connections=None if before is None else holder.created-before,
                reused=bool(before and holder.created==before),sse_bytes=len(stream),sse_sha256=sha(stream))
            classify(status,stream,None)
            if len(stream)>(route.max_response_bytes or MAX_RESPONSE):
                raise WireIssue("oversized_completion",body=stream)
            frame.stream=stream
            data=from_sse(stream)
            capture.append(data)
            used=True
            return capture.snapshot(stat,True)
        except (OSError,EOFError,struct.error,ValueError,subprocess.SubprocessError,http.client.HTTPException):
            # sent_ns predates the connection to the credential holder. Both
            # official writers call begin_send immediately before their write.
            attempted=("write_started_ns" in stat or "upload_complete_ns" in stat
                       or (not hasattr(stat,"begin_send") and "sent_ns" in stat))
            raise WireIssue("official_transport_lost" if attempted else "official_auth_unavailable",
                            uncertain=attempted) from None
        finally:
            stat.update(end_ns=time.monotonic_ns(),end_wall_ns=time.time_ns())
            with self.lock:
                if used and not self.closed:
                    self.free.append((holder,folder))
                    holder=folder=None
            if holder:holder.close()
            if folder:folder.cleanup()
            if acquired:service.release()
            slot.release()

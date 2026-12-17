"""Linux client boundary. One NIC-less guest, no clipboard, shared filesystem or provider credentials."""
from __future__ import annotations

import io
import os
from pathlib import Path
import shutil
import socket
import struct
import subprocess
import threading
from courtkit.util import canonical, digest, file_sha, read, require
from .agent_api import Request
from .agent_relay import Handler
from .linux_image import Image
from .mcp_server import MAX_PACKET
from .models import Stop

EDITION="linux-no-nic-virtio-v1"
BOOT=b"""#!/bin/busybox sh
set -eu
B=/bin/busybox
$B mount -t devtmpfs devtmpfs /dev
$B mount -t proc proc /proc
$B mount -t sysfs sysfs /sys
$B ip link set lo up
$B mount -t proc -o ro,nodev,nosuid,noexec,hidepid=2,subset=pid proc /guest/proc
$B mknod -m 666 /guest/dev/null c 1 3
$B mknod -m 444 /guest/dev/urandom c 1 9
$B mknod -m 444 /guest/dev/random c 1 8
$B mknod -m 666 /guest/dev/zero c 1 5
/usr/bin/python3.10 -ISB /control.py || echo client-terminated
$B poweroff -f
"""

def freeze(config):
    root=Path(config["linux_bundle"])
    require(root.is_absolute() and root.resolve()==root and root.is_dir()
            and root.stat().st_mode&0o022==0,"unsafe Linux client platform")
    files=read(root/"platform.json")
    require({"vmm","kernel","base.cpio","firmware/bios-256k.bin"}<=set(files)
            and all(Path(name).parts[0] in {"lib","firmware","kernel","vmm","base.cpio"}
                    and ".." not in Path(name).parts for name in files),"invalid Linux platform")
    actual={}
    for p in root.rglob("*"):
        require(not p.is_symlink() and not p.stat().st_mode&0o022,"mutable client platform")
        if p.is_dir() or p==root/"platform.json":continue
        require(p.is_file(),"unexpected client platform entry")
        actual[p.relative_to(root).as_posix()]=file_sha(p)
    require(files==actual and os.access(root/"vmm",os.X_OK),"Linux platform changed")
    return dict(sandbox=EDITION,linux_bundle=str(root),linux_pin=digest(files))

class Stream:
    """Run the unchanged HTTP and tool handlers over a single, length-delimited request."""
    def __init__(self,data):
        self.data=io.BytesIO(data)
        self.output=io.BytesIO()
    def makefile(self,*args,**options):return self.data
    def sendall(self,data):self.output.write(data)
    def settimeout(self,t):pass

def send(sock,data):
    require(0<len(data)<=MAX_PACKET+131072,"guest frame overflow")
    sock.sendall(struct.pack(">I",len(data))+data)
def receive(sock):
    def read_all(n):
        out=bytearray()
        while len(out)<n:
            buf=sock.recv(min(n-len(out),131072))
            if not buf:raise EOFError
            out.extend(buf)
        return bytes(out)
    size,=struct.unpack(">I",read_all(4))
    require(0<size<=MAX_PACKET+131072,"bad guest frame")
    return read_all(size)

class Guest:
    def __init__(self,work,relay,endpoint):
        self.work=work
        self.relay=relay
        self.endpoint=endpoint
        self.sockets=[]
        self.worker=None
        self.mutex=threading.Lock()

    def image(self,root,exe):
        path=self.work/"ramdisk"
        with path.open("xb") as f:
            with (root/"base.cpio").open("rb") as base:shutil.copyfileobj(base,f)
            image=Image(f)
            image.file("init",BOOT,0o555)
            image.file("control.py",Path(__file__).with_name("linux_guest.py").read_bytes())
            image.file("channel.json",canonical(dict(path=self.relay.prefix+"/responses",port=self.relay.server_port)).encode())
            image.mkdir("guest/home",1001,0o700)
            image.mkdir("guest/temp",1001,0o700)
            image.file("guest/codex",exe.read_bytes(),0o555)
            for p in [self.work/"bridge.py",self.work/"catalog.json",self.work/"home/config.toml"]:
                image.file("guest/"+p.relative_to(self.work).as_posix(),p.read_bytes())
            from .client_session import PATH
            home=self.work/"home"
            for p in (home/"sessions").rglob("*.jsonl"):
                rel=p.relative_to(home).as_posix()
                require(PATH.fullmatch(rel) and p.resolve()==p,"unsafe native session")
                image.file("guest/home/"+rel,p.read_bytes(),0o600,1001)
            image.end()
        return path

    def start(self,profile,exe,err,group):
        current=freeze(profile)
        require(all(current[k]==profile[k] for k in current),"Linux platform drift")
        root=Path(profile["linux_bundle"])
        image=self.image(root,exe)
        # The unprivileged VMM starts under a private, inaccessible outer directory.
        # Give it read access to boot assets only. No root-to-user transition is
        # needed after its seccomp filter is installed.
        private=self.work/"machine"
        private.mkdir(mode=0o700)
        options={}
        if os.geteuid()==0:
            import secrets
            uid=1_000_000_000+secrets.randbelow(100_000_000)
            options.update(user=uid,group=uid,extra_groups=[])
        for entry in read(root/"platform.json"):
            if entry=="base.cpio":continue
            dest=private/entry
            dest.parent.mkdir(exist_ok=True,parents=True)
            shutil.copyfile(root/entry,dest)
            dest.chmod(0o555 if entry=="vmm" else 0o444)
        image.rename(private/"boot.cpio")
        (private/"boot.cpio").chmod(0o444)
        log=private/"boot.log"
        log.touch(mode=0o600)
        if options:
            os.chown(log,uid,uid)
            private.chmod(0o711)
            for d in ("lib","firmware"):(private/d).chmod(0o755)
        arg=["./vmm","-L","firmware","-machine","pc","-accel","tcg,thread=multi",
             "-cpu","max","-m","2048","-smp","2","-no-reboot","-no-user-config","-nodefaults",
             "-display","none","-nic","none","-monitor","none","-serial","file:boot.log",
             "-kernel","kernel","-initrd","boot.cpio","-append",
             "root=/dev/ram rdinit=/init console=ttyS0 quiet panic=1 random.trust_cpu=on",
             "-sandbox","on,obsolete=deny,elevateprivileges=deny,spawn=deny,resourcecontrol=deny",
             "-device","virtio-serial-pci","-chardev","stdio,id=app,signal=off",
             "-device","virtserialport,nr=1,chardev=app,name=app"]
        peers=[]
        try:
            for n,name in enumerate(("wire","sync"),2):
                parent,guest=socket.socketpair()
                self.sockets.append(parent)
                peers.append(guest)
                arg+=["-chardev",f"socket,id={name},fd={guest.fileno()},server=off",
                     "-device",f"virtserialport,nr={n},chardev={name},name={name}"]
            self.wire,self.sync=self.sockets
            env=dict(QEMU_MODULE_DIR="./lib",LD_LIBRARY_PATH="./lib",PATH="/usr/bin:/bin",HOME="/",
                     LANG="C",TMPDIR=".")
            return subprocess.Popen(arg,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=err,
                       env=env,cwd=private,**options,pass_fds=tuple(s.fileno() for s in peers),
                       start_new_session=group,close_fds=True)
        finally:
            for s in peers:s.close()

    def ready(self):
        self.sync.settimeout(90)
        require(receive(self.sync)==b"isolated:lo:uid1001:v1","missing Linux isolation attestation")
        self.sync.settimeout(10)
        self.worker=threading.Thread(target=self.serve,daemon=True)
        self.worker.start()

    def serve(self):
        try:
            while True:
                data=receive(self.wire)
                kind,body=data[:1],data[1:]
                require(0<len(body)<=MAX_PACKET+(65536 if kind==b"H" else 0),"guest request too large")
                if kind==b"H":
                    path=self.relay.prefix+"/responses"
                    packet=f"POST {path} HTTP/1.1\r\n".encode()+body
                    stream=Stream(packet)
                    Handler(stream,("127.0.0.1",0),self.relay)
                elif kind==b"M":
                    stream=Stream(body)
                    Request(stream,None,self.endpoint)
                else:
                    raise ValueError("unknown Linux channel")
                send(self.wire,stream.output.getvalue())
        except Exception:
            if self.relay.active:
                self.relay.active.fail(Stop("private_guest_channel_failure"))
            self.wire.close()

    def pull(self,tid):
        from .client_session import PATH
        with self.mutex:
            home=self.work/"home"
            current=list((home/"sessions").glob("*/*/*/rollout-*-"+tid+".jsonl"))
            require(len(current)<=1,"ambiguous journal")
            offset=current[0].stat().st_size if current else 0
            send(self.sync,canonical([tid,offset]).encode())
            raw=receive(self.sync)
            if raw==b"\0":return
            rel,delta=raw.split(b"\0",1)
            name=rel.decode("ascii")
            match=PATH.fullmatch(name)
            path=home/name
            require(match and match[1]==tid and path.resolve()==path and (not current or current==[path]),
                    "invalid native journal path")
            path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
            with path.open("ab") as output:output.write(delta)

    def close(self):
        for s in self.sockets:
            try:s.shutdown(socket.SHUT_RDWR)
            except OSError:pass
            s.close()
        if self.worker:self.worker.join(2)

"""Trusted boot-side transport of one Linux client. The guest has no NIC or host filesystems."""
from __future__ import annotations

import http.server
import json
import os
from pathlib import Path
import re
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time

MAX = 64 * 1024 * 1024
JAIL=Path("/guest")

def check(value):
    if not value:
        raise RuntimeError("guest boundary check failed")

def port(n):
    path="/dev/vport0p"+str(n)
    deadline=time.monotonic()+15
    while not os.path.exists(path) and time.monotonic()<deadline:
        time.sleep(.02)
    return os.open(path,os.O_RDWR|os.O_CLOEXEC)

def receive(fd):
    def exact(n):
        out=bytearray()
        while len(out)<n:
            p=os.read(fd,min(131072,n-len(out)))
            if not p:raise EOFError
            out.extend(p)
        return bytes(out)
    n,=struct.unpack(">I",exact(4))
    check(0<n<=MAX+131072)
    return exact(n)

def send(fd,data):
    check(0<len(data)<=MAX+131072)
    buf=memoryview(struct.pack(">I",len(data))+data)
    while buf:
        n=os.write(fd,buf[:131072])
        check(n>0)
        buf=buf[n:]

def channel(kind,data):
    with wire_lock:
        send(wire,kind+data)
        return receive(wire)

class API(http.server.BaseHTTPRequestHandler):
    protocol_version="HTTP/1.1"
    def log_message(self,*args):pass
    def parse_request(self):
        # Capture the client's own header bytes in memory only. The request
        # line contains a local capability and never leaves this boundary.
        self.client_head=bytearray()
        stream=self.rfile
        class Lines:
            def readline(_,n):
                part=stream.readline(n)
                self.client_head.extend(part)
                if len(self.client_head)>65536:raise ValueError("large HTTP header")
                return part
        self.rfile=Lines()
        try:return super().parse_request()
        finally:self.rfile=stream
    def do_POST(self):
        if ("Authorization" in self.headers or "Transfer-Encoding" in self.headers
                or len(self.headers.get_all("Content-Length",[]))!=1 or self.path!=api_path):
            self.close_connection=True
            return self.send_error(403)
        n=int(self.headers["Content-Length"])
        check(0<n<=MAX)
        body=self.rfile.read(n)
        check(len(body)==n)
        reply=channel(b"H",bytes(self.client_head)+body)
        self.wfile.write(reply)
        self.close_connection=True

class MCP(socketserver.StreamRequestHandler):
    timeout=600
    def handle(self):
        raw=self.rfile.readline(MAX+1)
        check(0<len(raw)<=MAX and raw.endswith(b"\n"))
        self.wfile.write(channel(b"M",raw))

def checkpoint():
    # Only the guest's own session, with a name bound by the host. This
    # channel never accepts a path from the client and never writes a file.
    while True:
        query=json.loads(receive(sync))
        tid,offset=query
        check(re.fullmatch("[0-9a-f-]{36}",tid) and type(offset) is int and offset>=0)
        base=JAIL/"home"
        files=list((base/"sessions").glob("*/*/*/rollout-*-"+tid+".jsonl"))
        if not files:
            send(sync,b"\0")
            continue
        check(len(files)==1)
        file=files[0]
        check(file.resolve()==file and file.is_file() and file.stat().st_size>=offset)
        with file.open("rb") as stream:
            stream.seek(offset)
            delta=stream.read(MAX+1)
        check(len(delta)<=MAX)
        send(sync,file.relative_to(base).as_posix().encode()+b"\0"+delta)

def drop():
    import ctypes
    libc=ctypes.CDLL(None)
    check(libc.prctl(38,1,0,0,0)==0)   # PR_SET_NO_NEW_PRIVS
    os.chroot(JAIL)
    os.chdir("/room")
    os.setgroups([])
    os.setgid(1001)
    os.setuid(1001)
    check(os.getuid()==os.geteuid()==1001 and os.getgroups()==[])
    check(not os.access("/room",os.W_OK) and not os.access("/bridge.py",os.W_OK)
          and os.access("/home",os.W_OK) and os.access("/temp",os.W_OK))
    for name in ("/etc/shadow","/bin/sh","/bin/busybox","/control","/proc/1/root","/dev/vport0p2","/guest","/cases","/studies"):
        check(not os.path.exists(name))
    check({n for _,n in socket.if_nameindex()}=={"lo"})

def launch():
    global wire,sync,wire_lock,api_path
    wire_lock=threading.Lock()
    app,wire,sync=map(port,(1,2,3))
    cfg=json.loads(Path("/channel.json").read_text())
    api_path=cfg['path']
    api=http.server.ThreadingHTTPServer(("127.0.0.1",cfg["port"]),API)
    mcp=socketserver.UnixStreamServer(str(JAIL/"mcp.sock"),MCP)
    os.chown(JAIL/"mcp.sock",1001,1001)
    os.chmod(JAIL/"mcp.sock",0o600)
    for p in [JAIL/"home",JAIL/"temp",*(JAIL/"home").rglob("*")]:
        if p.name!="config.toml":os.chown(p,1001,1001)
    env=dict(HOME="/home",CODEX_HOME="/home",TMPDIR="/temp",PATH="/usr/bin",
             LANG="C.UTF-8",NO_PROXY="127.0.0.1",RUST_LOG="warn")
    # Before creating any threads. Stdio is the only inherited channel.
    child=subprocess.Popen(["/codex","app-server","--listen","stdio://"],
                  env=env,stdin=app,stdout=app,stderr=2,close_fds=True,preexec_fn=drop)
    os.close(app)
    send(sync,b"isolated:lo:uid1001:v1")
    for target in (checkpoint,mcp.serve_forever,api.serve_forever):
        threading.Thread(target=target,daemon=True).start()
    return child.wait()

if __name__=="__main__":
    sys.exit(launch())

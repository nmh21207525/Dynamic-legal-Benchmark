"""Native Linux sandbox. Requires independent user, mount, PID, IPC and network namespaces.
A guest is never selected by failure or by a version check.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
import shutil
import socket
import socketserver
import subprocess
import sys
import threading

MODE="linux-userns-bwrap-v1"
ENV=dict(PATH="/usr/bin:/bin",LANG="C.UTF-8",HOME="/home",CODEX_HOME="/home",
         TMPDIR="/temp",NO_PROXY="127.0.0.1",RUST_LOG="warn")
NS=("net","mnt","pid","user","ipc")
def namespaces():
    return {name:os.readlink("/proc/self/ns/"+name) for name in NS}

def inside(probe):
    """Executed after bwrap. Fail closed before starting a client."""
    def check(value):
        if not value:raise SystemExit(79)
    opts=json.loads(Path("/binding.json").read_text())
    ns=namespaces()
    check(all(ns[k]!=opts["parent"][k] for k in NS))
    status=dict(row.split(":",1) for row in Path("/proc/self/status").read_text().splitlines() if ":" in row)
    check(int(status["CapEff"],16)==0 and int(status["CapPrm"],16)==0)
    check({i for _,i in socket.if_nameindex()}=={"lo"})
    check(not any(name in os.environ for name in ("ARK_API_KEY","OPENAI_API_KEY","PACKY_API_KEY","PACKY_CODEX_004_API_KEY")))
    check(not any(Path(p).exists() for p in ("/cases","/studies","/etc/shadow","/root","/bin/sh","/run","/usr/bin/env")))
    check(not os.access('/room',os.W_OK) and not os.access('/bridge.py',os.W_OK))
    check(os.access("/home",os.W_OK) and os.access("/temp",os.W_OK))
    if probe:
        print("linux-court-namespace-ok",flush=True)
        return
    # A byte transport only. Only one already-bound local socket can be reached
    # outside this network namespace. No arbitrary host/port or proxy setting.
    import select
    class Pipe(socketserver.BaseRequestHandler):
        def handle(self):
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as dest:
                dest.connect("/relay.sock")
                pair={dest:self.request,self.request:dest}
                while pair:
                    ready,_,_=select.select(list(pair),[],[],630)
                    if not ready:return
                    for source in ready:
                        data=source.recv(65536)
                        if not data:
                            pair.pop(source).shutdown(socket.SHUT_WR)
                        else:pair[source].sendall(data)
    with socketserver.ThreadingTCPServer(("127.0.0.1",opts["port"]),Pipe) as tcp:
        tcp.daemon_threads=True
        # The relay child must not hold the CLI's stdio descriptors.
        pid=os.fork()
        if not pid:
            os.close(0);os.close(1)
            tcp.serve_forever(.15)
            os._exit(0)
    os.execve("/codex",["/codex","app-server","--listen","stdio://"],ENV)

def binaries(path):
    """Only trusted distribution Python and its direct runtime. No user prefix or site-packages."""
    import sysconfig
    from courtkit.util import require
    env=dict(PATH="/usr/bin:/bin",LANG="C")
    py=Path("/usr/bin/python3").resolve(strict=True)
    require(py.is_relative_to("/usr/bin") and py.stat().st_uid==0 and not py.stat().st_mode&0o022,
            "system bridge Python required")
    result=subprocess.run([str(py),"-ISB","-c",
        'import sysconfig,sys;assert sys.version_info >= (3,9); print(sysconfig.get_path("stdlib"))'],
        capture_output=True,text=True,env=env,check=True,timeout=6)
    lib=Path(result.stdout.strip()).resolve(strict=True)
    require(re.fullmatch(r"/usr/lib(64)?/python3\.[0-9]+",str(lib)) and lib.stat().st_uid==0,
            "untrusted Python library")
    files={str(py):str(py)}
    targets=[py]
    ext=lib/"lib-dynload"
    for prefix in ("_socket","select","_json","_struct","math","array","_opcode","binascii","fcntl",
                   "zlib","_bz2","_lzma","_posixsubprocess","_random","_typing","_bisect","_heapq"):
        targets.extend(ext.glob(prefix+".*.so"))
    for binary in targets:
        report=subprocess.run(["/usr/bin/ldd",str(binary)],capture_output=True,text=True,env=env,timeout=6)
        require("not found" not in report.stdout,"incomplete bridge dependencies")
        for location in re.findall(r"(?:=>\s+|^\s*)(/[^\s]+)\s+\(",report.stdout,re.M):
            actual=Path(location).resolve(strict=True)
            require(actual.stat().st_uid==0 and not actual.stat().st_mode&0o022 and
                    str(actual).startswith(("/lib/","/lib64/","/usr/lib/","/usr/lib64/")),"unsafe system library")
            files[location]=str(actual)
    return str(py),lib,files

def invocation(binary,wd,exe=None,probe=False):
    py,stdlib,files=binaries(binary)
    args=[str(binary),"--die-with-parent","--unshare-all","--unshare-user","--unshare-net",
          "--disable-userns","--cap-drop","ALL","--clearenv","--proc","/proc","--dev","/dev",
          "--dir","/room","--bind",str(wd/"home"),"/home","--bind",str(wd/"temp"),"/temp",
          "--ro-bind",str(Path(__file__).resolve()),"/isolate.py","--ro-bind",str(wd/"binding.json"),"/binding.json",
          "--ro-bind",str(wd/"bridge.py"),"/bridge.py","--ro-bind",str(stdlib),str(stdlib)]
    for folder in ("site-packages","dist-packages"):
        p=stdlib/folder
        if p.is_dir():args.extend(["--tmpfs",str(p),"--remount-ro",str(p)])
    for dst,src in files.items():args.extend(["--ro-bind",src,dst])
    if not probe:
        for src,dst in ((exe,"/codex"),(wd/"catalog.json","/catalog.json"),
                      (wd/"home/config.toml","/home/config.toml"),(wd/"link.sock","/mcp.sock"),
                      (wd/"relay.sock","/relay.sock")):
            args.extend(["--ro-bind",str(src),dst])
    for k,v in ENV.items():args.extend(["--setenv",k,v])
    return args+["--remount-ro","/","--chdir","/room","--",py,"-ISB","/isolate.py","check" if probe else "start"]

def freeze(config):
    import tempfile
    from courtkit.util import require,file_sha
    from .models import Stop
    selected=config.get("bwrap") or shutil.which("bwrap",path="/usr/bin:/bin")
    if not selected:raise Stop("linux_bwrap_missing")
    binary=Path(selected)
    require(binary.is_absolute() and binary.is_file() and os.access(binary,os.X_OK)
            and not binary.stat().st_mode&0o6022,"expected pinned non-setuid bubblewrap")
    binary=binary.resolve()
    try:
        with tempfile.TemporaryDirectory(prefix="dcprobe-",dir="/dev/shm" if Path("/dev/shm").is_dir() else None) as folder:
            wd=Path(folder)
            for x in ["home","temp"]:(wd/x).mkdir(mode=0o700)
            (wd/"bridge.py").write_bytes(b"")
            (wd/"binding.json").write_text(json.dumps(dict(parent=namespaces())))
            test=subprocess.run(invocation(binary,wd,probe=True),capture_output=True,timeout=15,env=ENV)
            if test.returncode or test.stdout.strip()!=b"linux-court-namespace-ok":
                raise Stop("linux_native_namespace_check_failed")
    except (OSError,subprocess.SubprocessError):
        raise Stop("linux_native_platform_unavailable") from None
    py=Path("/usr/bin/python3").resolve()
    return dict(sandbox=MODE,bwrap=str(binary),bwrap_sha256=file_sha(binary),bridge_python=str(py),
                bridge_python_sha256=file_sha(py))

class Native:
    def __init__(self,work,relay,endpoint):
        self.paths=dict(root=Path("/"),python=str(Path("/usr/bin/python3").resolve()),mcp="/mcp.sock")
        self.work=work
        self.relay=relay
        self.link=self.thread=None

    def start(self,profile,exe,err,group):
        from .agent_api import bind
        from .agent_relay import Handler
        from courtkit.util import require,file_sha
        work,relay=self.work,self.relay
        require(profile["sandbox"]==MODE and file_sha(profile["bwrap"])==profile["bwrap_sha256"] and
                self.paths["python"]==profile["bridge_python"] and
                file_sha(profile["bridge_python"])==profile["bridge_python_sha256"],"changed client platform")
        class Link(socketserver.ThreadingUnixStreamServer):
            daemon_threads=True
            def server_bind(self):bind(self.socket,self.server_address)
            def finish_request(self,request,address):Handler(request,address,relay)
            def handle_error(self,request,address):relay.handle_error(request,address)
        self.link=Link(str(work/"relay.sock"),Handler)
        self.thread=threading.Thread(target=self.link.serve_forever,args=(.1,),daemon=True)
        self.thread.start()
        (work/"binding.json").write_text(json.dumps(dict(port=relay.server_port,parent=namespaces())))
        return subprocess.Popen(invocation(profile["bwrap"],work,exe),stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                               stderr=err,cwd=work,env=ENV,start_new_session=group,close_fds=True)

    def ready(self):pass
    def close(self):
        if self.link:self.link.shutdown();self.link.server_close()
        if self.thread:self.thread.join(2)

if __name__=="__main__":
    inside(sys.argv[1]=="check")

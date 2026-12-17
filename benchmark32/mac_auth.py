"""Official credential helper for an explicitly dedicated macOS workstation.

The child receives one line on a pipe, never through its arguments or an
agent environment. The watchdog terminates the proxy on loss of the parent
pipe. The local proxy has a loopback listener. Never use this mode on a host
shared with untrusted local software or other users.
"""
from __future__ import annotations
from pathlib import Path
import http.client
import json
import os
import socket
import subprocess
import sys
import time

def signature(path,name):
    requirement='anchor apple generic and certificate leaf[subject.OU] = "2DC432GLL2" and identifier "'+name+'"'
    subprocess.run(["/usr/bin/codesign","--verify","--strict","-R="+requirement,str(path)],
                   env={"PATH":"/usr/bin:/bin"},stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
                   check=True,timeout=20)

def watch():
    # This helper is also independently tied to the lifetime of the pipe.
    from hashlib import sha256
    binary,expected,work,mode=sys.argv[1:]
    import re,select
    relay=re.fullmatch(r"loopback-(live|test)-([0-9]{4,5})",mode)
    if sys.platform!="darwin" or not (relay or mode in ("dedicated","dry")):raise ValueError
    signature(binary,"codex-responses-api-proxy")
    if sha256(Path(binary).read_bytes()).hexdigest()!=expected:raise ValueError
    info=Path(work)/"address"
    url="https://cf.api.fan/v1/responses"
    if relay:
        port=int(relay[2])
        if not 1024<=port<=65535:raise ValueError
        url="http://127.0.0.1:"+str(port)+"/v1/responses"
    if mode=="dry":
        import http.server,threading
        class Echo(http.server.BaseHTTPRequestHandler):
            def log_message(self,*args):pass
            def do_POST(self):
                if self.path!="/v1/responses" or self.headers.get("Authorization")!="Bearer isolated-proxy-test":
                    return self.send_error(403)
                data=self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.send_header("Content-Length",str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        s=http.server.ThreadingHTTPServer(("127.0.0.1",0),Echo)
        threading.Thread(target=s.serve_forever,daemon=True).start()
        url="http://127.0.0.1:"+str(s.server_port)+"/v1/responses"
    data=sys.stdin.buffer.readline(8194)
    if not data.endswith(b"\n") or not 12<=len(data)<=8193 or (data==b"isolated-proxy-test\n")!=bool(
            mode=="dry" or relay and relay[1]=="test"):
        raise ValueError
    p=subprocess.Popen([binary,"--server-info",str(info),"--upstream-url",url],
        env=dict(HOME=work,PATH="/usr/bin:/bin",RUST_LOG="off"),cwd=work,
        stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,close_fds=True)
    try:
        p.stdin.write(data)
        p.stdin.close()
        del data
        end=time.monotonic()+(10 if relay else 20)
        while not info.exists() or not info.stat().st_size:
            if p.poll() is not None:
                if relay:print("EXIT",p.returncode,flush=True)
                raise ValueError
            if time.monotonic()>end:raise TimeoutError
            if relay and select.select([sys.stdin.buffer],[],[],0)[0]:return
            time.sleep(.02)
        port=json.loads(info.read_text())["port"]
        if not 1024<=port<=65535:raise ValueError
        print(port,flush=True)
        if relay:
            while not select.select([sys.stdin.buffer],[],[],.1)[0]:
                if p.poll() is not None:
                    print("EXIT",p.returncode,flush=True)
                    return
        else:sys.stdin.buffer.read(1)
    finally:
        if p.poll() is None:p.terminate()
        try:p.wait(3)
        except subprocess.TimeoutExpired:p.kill();p.wait(2)

class Dedicated:
    def __init__(self,work,profile,*,test=False):
        self.work,self.profile,self.test=work,profile,test
        self.created=None
        self.proc=None

    def boot(self):
        from courtkit.util import require,file_sha
        p=self.profile
        require(sys.platform=="darwin" and p["sandbox"]=="darwin-seatbelt-v1" and
                p.get("dedicated_macos") is True and file_sha(p["responses_proxy"])==p["proxy_sha256"],
                "macOS credential host needs a dedicated trusted local session")
        self.proc=subprocess.Popen([sys.executable,"-ISB",str(Path(__file__).resolve()),
                    p["responses_proxy"],p["proxy_sha256"],str(self.work),"dry" if self.test else "dedicated"],
                env=dict(HOME=str(self.work),PATH="/usr/bin:/bin"),cwd=self.work,close_fds=True,
                stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,start_new_session=True)

    def arm(self,key):
        import select
        if self.test and key!="isolated-proxy-test":raise ValueError
        self.proc.stdin.write(key.encode("ascii")+b"\n")
        self.proc.stdin.flush()
        if not select.select([self.proc.stdout],[],[],45)[0]:raise TimeoutError
        self.port=int(self.proc.stdout.readline(10))
        if not 1024<=self.port<=65535:raise ValueError

    def post(self,frame,deadline,*,progress=None):
        from .network import remaining
        from .capacity import MAX_CAPTURE
        from .timing_wire import read_stream
        if self.proc.poll() is not None:raise EOFError
        with socket.create_connection(("127.0.0.1",self.port),timeout=remaining(deadline)) as sock:
            if hasattr(progress,"begin_send"):
                progress.begin_send()
            start=time.monotonic_ns()
            sock.sendall(b"POST /v1/responses HTTP/1.1\r\n"+frame.head+frame.raw)
            self.upload_complete_ns=time.monotonic_ns()
            if progress is not None:
                progress["upload_complete_ns"]=self.upload_complete_ns
            sock.settimeout(remaining(deadline))
            with http.client.HTTPResponse(sock) as reply:
                reply.begin()
                if progress is not None:
                    progress["http_status"]=reply.status
                data,self.first_output_ns=read_stream(reply,MAX_CAPTURE,start,progress=progress)
                return reply.status,data

    def close(self):
        if self.proc:
            self.proc.stdin.close()
            self.proc.stdout.close()
            self.proc.wait(timeout=6)

if __name__=="__main__":
    try:watch()
    except OSError as exc:
        # A fixed numeric status is the only data allowed on this private pipe.
        if len(sys.argv)==5 and sys.argv[-1].startswith("loopback-"):
            import errno
            print("ERR",exc.errno or (errno.ETIMEDOUT if isinstance(exc,TimeoutError) else 0),flush=True)
        sys.exit(72)
    except BaseException:sys.exit(72)

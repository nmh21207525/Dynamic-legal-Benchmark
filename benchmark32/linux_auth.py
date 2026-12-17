"""Trusted side of a private Linux network namespace, separate from every client.

Only the official authenticator owns an HTTP listener. It talks HTTPS to one
fixed origin. TLS ends at the official binary and the provider. No credential
goes in a disk image, a client home, process arguments or an environment.
"""
from __future__ import annotations
import http.client
import http.server
import json
import os
from pathlib import Path
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
if __name__=="__main__":
    sys.path.insert(0,"/")
    from timing_wire import read_stream
    from linux_guest import port,send,receive,check,MAX
else:
    from .timing_wire import read_stream
    from .linux_guest import port,send,receive,check,MAX

HOST="cf.api.fan"
TARGET="https://"+HOST+"/v1/responses"
TEST=b"isolated-proxy-test"
class Tunnel(socketserver.BaseRequestHandler):
    def handle(self):
        # The only route in this namespace is lo. The other end of this
        # channel accepts no host, URL, port, DNS or socket command.
        key=os.urandom(12)
        with lock:
            sessions[key]=self.request
            send(sync,b"+"+key)
        try:
            while True:
                data=self.request.recv(65536)
                if not data:break
                with lock:send(sync,b"D"+key+data)
        finally:
            with lock:
                sessions.pop(key,None)
                send(sync,b"-"+key)

def pump():
    try:
        while True:
            msg=receive(sync)
            sock=sessions.get(msg[1:13])
            if sock:
                try:
                    if msg[:1]==b"-":sock.shutdown(socket.SHUT_RDWR)
                    else:
                        check(msg[:1]==b"D")
                        sock.sendall(msg[13:])
                except OSError:pass
    except Exception:
        os._exit(73)

class Isolated(http.server.BaseHTTPRequestHandler):
    """Loopback self test with a literal noncredential. No connection to an origin."""
    def log_message(self,*a):pass
    def do_POST(self):
        check(self.headers.get("Authorization","").encode()==b"Bearer "+TEST)
        check(self.path=="/v1/responses")
        size=int(self.headers["Content-Length"])
        check(0<size<=MAX)
        data=self.rfile.read(size)
        self.send_response(200)
        self.send_header("Content-Length",str(len(data)))
        self.send_header("Content-Type","application/json")
        self.end_headers()
        self.wfile.write(data)

def run():
    global sessions,lock,sync
    sessions={}
    lock=threading.Lock()
    if len(sys.argv)==1:
        wire,sync=port(2),port(3)
    else:
        check(sys.argv[1]=="native" and os.readlink("/proc/self/ns/net")!=sys.argv[2])
        wire,sync=0,1
    check({x for _,x in socket.if_nameindex()}=={"lo"})
    check(socket.gethostbyname(HOST)=="127.0.0.1")
    check(not any(Path(x).exists() for x in ("/cases","/studies","/codex","/guest/codex","/root/.codex")))
    # A test instance is bound at boot and cannot accept a live credential.
    dry=Path("/dry").exists()
    if dry:
        bridge=http.server.ThreadingHTTPServer(("127.0.0.1",0),Isolated)
        target="http://127.0.0.1:"+str(bridge.server_port)+"/v1/responses"
    else:
        bridge=socketserver.ThreadingTCPServer(("127.0.0.1",443),Tunnel)
        target=TARGET
        threading.Thread(target=pump,daemon=True).start()
    threading.Thread(target=bridge.serve_forever,daemon=True).start()
    send(wire,b"test" if dry else b"private-auth-v1")
    secret=receive(wire)
    check(12<=len(secret)<=8192 and all(32<n<=126 for n in secret) and (secret==TEST)==dry)
    info=Path("/tmp/control")
    proc=subprocess.Popen(["/auth","--server-info",str(info),"--upstream-url",target],
        stdin=subprocess.PIPE,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,
        close_fds=True,env=dict(LANG="C",RUST_LOG="off",HOME="/tmp",SSL_CERT_FILE="/etc/ssl/certs/ca-certificates.crt"))
    try:
        proc.stdin.write(secret+b"\n")
        proc.stdin.close()
        del secret
        limit=time.monotonic()+20
        while not info.exists() or not info.stat().st_size:
            check(proc.poll() is None and time.monotonic()<limit)
            time.sleep(.03)
        number=json.loads(info.read_bytes())["port"]
        check(1024<=number<=65535)
        send(wire,b"ready")
        while True:
            data=receive(wire)
            if data==b"close":return
            check(data.startswith(b"POST /v1/responses HTTP/1.1\r\n") and proc.poll() is None)
            with socket.create_connection(("127.0.0.1",number),timeout=600) as sock:
                start=time.monotonic_ns()
                sock.sendall(data)
                with http.client.HTTPResponse(sock) as response:
                    response.begin()
                    result,first=read_stream(response,MAX,start)
                    send(wire,struct.pack(">Iq",response.status,-1 if first is None else first)+result)
    finally:
        proc.terminate()
        try:proc.wait(timeout=2)
        except subprocess.TimeoutExpired:proc.kill()

if __name__=="__main__":
    try:run()
    except BaseException:os._exit(72)

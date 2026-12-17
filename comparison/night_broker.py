"""Pinned DC5 transport. The candidate receives a per-case anonymous socket, never a credential."""
from night_core import (ROUTES, PROXY, PROXY_PIN, ARK, PACKY, BATCH, need, is_pin, clean, filepin,
                        parse, pin, sha, canonical, put, match, policy_for_terminal, Refused)
from contextlib import contextmanager, closing
import hmac
import http.client
import os
from pathlib import Path
import re
import select
import socket
import sqlite3
import ssl
import struct
import subprocess
import tempfile
import threading
import time
import zlib

LIMIT=64*1024*1024
COMPACT='4c1e178f5be1209f528808f343090bae7ea37f1444b1ad5ffb314608ebecdab1'
SHARED={401,402,403,451}
AMBIGUOUS={408,409,500,502,503,504}

def remaining(deadline, maximum=600):
    t=min(maximum,deadline-time.monotonic())
    need(t>0,'TIMEOUT')
    return t

def exact(s,n):
    buf=bytearray()
    while len(buf)<n:
        part=s.recv(min(65536,n-len(buf)))
        if not part:raise EOFError
        buf.extend(part)
    return bytes(buf)

def send(s,buf):
    s.sendall(struct.pack('!I',len(buf))+buf)

def recv(s,n):
    size,=struct.unpack('!I',exact(s,4))
    need(0<=size<=n,'FRAME')
    return exact(s,size)

def headers(head,sz,auth=False):
    need(0<len(head)<=65536 and head.endswith(b'\r\n\r\n'),'HEADER')
    fields={}
    for row in head[:-4].split(b'\r\n'):
        key,sep,value=row.partition(b':')
        key=key.lower()
        need(sep and key.replace(b'-',b'').isalnum() and key not in fields
             and all(x>=32 and x!=127 for x in value),'HEADER')
        fields[key]=value.strip()
    need({b'content-type',b'originator',b'user-agent',b'host',b'content-length'}<=fields.keys()
         and fields[b'content-length']==str(sz).encode() and
         not {b'transfer-encoding',b'proxy-authorization',b'upgrade',b'cookie',b'expect',b'forwarded'}&fields.keys()
         and (b'authorization' in fields)==auth,'HEADER')
    return fields

def check_frame(route,head,body):
    need(route in ROUTES and 0<len(body)<LIMIT,'ROUTE')
    b=parse(body)
    model,effort,_=ROUTES[route]
    need(b['model']==model and b['reasoning']['effort']==effort and b['store'] is False,'MODEL')
    if route=='seed':
        need(not head and b['stream'] is False and set(b)=={'model','instructions','input','text',
             'stream','store','reasoning','max_output_tokens'} and b['max_output_tokens']==131072
             and len(b['input'])==1 and b['input'][0]['role']=='user'
             and b['text']=={'format':{'type':'json_object'}},'SEED')
        return
    headers(head,len(body))
    need(b['stream'] is True and b['tool_choice']=='auto' and not b.get('instructions') and
         set(b)<={'model','stream','input','tools','tool_choice','parallel_tool_calls','reasoning',
                  'store','include','prompt_cache_key','client_metadata','instructions'},'OFFICIAL')
    if route=='candidate':
        need((not b['tools'] and pin(b['input'][-1])==COMPACT) or
             (len([t for t in b['tools'] if t.get('name')=='mcp__court'])==1 and
              all(t['name'] in ('mcp__court','list_mcp_resources','list_mcp_resource_templates',
                                 'read_mcp_resource') for t in b['tools'])),'TOOLS')
    else:
        need(not b['tools'] and [v['role'] for v in b['input']]==['developer','user'],'ROLE')

def verify_intent(dbpath,unit,meta,head,body):
    """Link a worker request to the native durable intent and the exact frozen lane."""
    need(set(meta)=={'token','route','plan','deadline','trial'} and is_pin(meta['token'])
         and meta['plan']==pin(unit) and type(meta['trial']) is int and 1<=meta['trial']<=4,'INTENT')
    token,route=meta['token'],meta['route']
    run=unit['unit']['id']
    check_frame(route,head,body)
    need(dbpath.is_file() and dbpath.resolve()==dbpath,'LEDGER')
    with closing(sqlite3.connect(dbpath.as_uri()+'?mode=ro',uri=True,timeout=1)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('PRAGMA query_only=ON')
        need(parse(db.execute("select data from meta where id='plan'").fetchone()[0])==unit,'LEDGER')
        def publication(key):
            p,data=db.execute("select pin,value from publications where run=? and slot=?",(run,key)).fetchone()
            value=parse(zlib.decompress(data))
            need(pin(value)==p,'INTENT')
            return value
        if route=='candidate':
            key='native/'+token
            intent=publication(key+'/intent')
            need(intent['token']==token and intent['client_sha256']==sha(body)
                 and publication(key+'/post').encode()==body and not db.execute(
                 'select 1 from publications where run=? and slot=?',(run,key+'/received')).fetchone(),'NATIVE')
            if meta['trial']>1:
                prev=publication(key+'/error/'+str(meta['trial']-1))
                need(not prev['uncertain'] and (prev['reason']=='rate_limited' or prev.get('not_sent')),'RETRY')
            return
        d,m,n=db.execute("""select c.descriptor,a.metrics,a.n from calls c join attempts a on c.id=a.id
                            where a.token=? and c.run=? and a.status='inflight'""",(token,run)).fetchone()
        desc,metrics=parse(d),parse(m)
        need(desc['case']==unit['unit']['case'] and desc['plan']==pin(unit) and n==meta['trial']
             and unit['routes'][desc['route']]==desc['backend']==route and
             desc['model']==ROUTES[route][0],'ROLE')
        if route in ('seed','reviewer'):
            key=desc['route'].removeprefix('grader.')
            need(key in unit['reviews'] and desc['slot'].startswith('grade/'+key+'/') and
                 unit['reviews'][key]['grader']==('Seed' if route=='seed' else 'GPT'),'GRADING')
        if route=='seed':
            need(metrics['sent_sha256']==sha(body),'SEED')
        else:
            key='codex/'+token+'/'+str(metrics['begin_ns'])+'/post'
            need(publication(key).encode()==body,'OFFICIAL')

@contextmanager
def official(base,credential,head,body,deadline):
    """Only the pinned official helper constructs the authenticated Codex POST.
    Its sole upstream is a one-use loopback relay. The relay owns the final TLS write.
    No caller supplies a host, TLS settings or a header identifying a different client.
    """
    original=headers(head,len(body))
    need(filepin(PROXY)==PROXY_PIN,'PROXY_CHANGED')
    with tempfile.TemporaryDirectory(dir=base) as tmp, socket.socket() as listener:
        listener.bind(('127.0.0.1',0))
        listener.listen(1)
        info=Path(tmp)/'address'
        endpoint='http://127.0.0.1:'+str(listener.getsockname()[1])+'/v1/responses'
        proc=subprocess.Popen([str(PROXY),'--server-info',str(info),'--upstream-url',endpoint],
                 cwd=tmp,env=dict(clean(tmp),RUST_LOG='off'),stdin=subprocess.PIPE,close_fds=True,
                 stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        try:
            proc.stdin.write(credential+b'\n')
            proc.stdin.close()
            end=min(deadline,time.monotonic()+15)
            while not info.is_file() or not info.stat().st_size:
                need(proc.poll() is None and time.monotonic()<end,'PROXY_BOOT')
                time.sleep(.02)
            port=parse(info.read_bytes())['port']
            need(type(port) is int and 1024<=port<=65535,'PROXY_PORT')
            with socket.create_connection(('127.0.0.1',port),timeout=remaining(deadline,10)) as local:
                local.sendall(b'POST /v1/responses HTTP/1.1\r\n'+head+body)
                listener.settimeout(remaining(deadline,10))
                peer,_=listener.accept()
                with peer:
                    listener.close()
                    peer.settimeout(remaining(deadline,10))
                    buf=bytearray()
                    while b'\r\n\r\n' not in buf:
                        part=peer.recv(16384)
                        need(part and len(buf)<65536,'PROXY_HEADER')
                        buf.extend(part)
                    header,_,seen=bytes(buf).partition(b'\r\n\r\n')
                    start,_,rest=header.partition(b'\r\n')
                    need(start==b'POST /v1/responses HTTP/1.1' and len(seen)<=len(body),'PROXY_PATH')
                    fields=headers(rest+b'\r\n\r\n',len(body),auth=True)
                    need(hmac.compare_digest(fields[b'authorization'],b'Bearer '+credential) and
                         all(fields[k]==original[k] for k in (b'originator',b'user-agent',b'content-type'))
                         and seen+exact(peer,len(body)-len(seen))==body,'PROXY_BIND')
                    lines=[x for x in rest.split(b'\r\n') if x.partition(b':')[0].lower()!=b'host']
                    wire=start+b'\r\nHost: '+PACKY.encode()+b'\r\n'+b'\r\n'.join(lines)+b'\r\n\r\n'+body
                    def finish(status,data):
                        peer.sendall(('HTTP/1.1 %d Upstream\r\nContent-Type: text/event-stream\r\n'
                                      'Connection: close\r\nContent-Length: %d\r\n\r\n'%(status,len(data))).encode()+data)
                        local.settimeout(remaining(deadline,10))
                        with http.client.HTTPResponse(local) as resp:
                            resp.begin()
                            need(resp.status==status and resp.read(LIMIT+1)==data,'PROXY_RESPONSE')
                    yield wire,finish
        finally:
            if not proc.stdin.closed:proc.stdin.close()
            if proc.poll() is None:
                proc.terminate()
                try:proc.wait(2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(2)

@contextmanager
def prepared(base,values,route,head,body,deadline):
    if route=='seed':
        head=(b'POST /api/v3/responses HTTP/1.1\r\nHost: '+ARK.encode()+
              b'\r\nUser-Agent: Dynamic-Courtroom-Benchmark/1.0\r\nContent-Type: application/json'
              b'\r\nAccept: application/json\r\nConnection: close\r\nAuthorization: Bearer '+values['ARK']+
              b'\r\nContent-Length: '+str(len(body)).encode()+b'\r\n\r\n')
        yield ARK,head+body,None
    else:
        with official(base,values['PACKY'],head,body,deadline) as (wire,finish):
            yield PACKY,wire,finish

@contextmanager
def tls(host,deadline):
    need(host in (PACKY,ARK),'DESTINATION')
    ctx=ssl.create_default_context()
    need(ctx.check_hostname and ctx.verify_mode==ssl.CERT_REQUIRED,'TLS')
    with socket.create_connection((host,443),timeout=remaining(deadline,10)) as s:
        with ctx.wrap_socket(s,server_hostname=host) as sock:
            yield sock

def transmit(sock,wire,gate,case,deadline,check):
    # STOP.request blocks queued writers. STOP is committed only after in-flight
    # writes drop the shared lock. Never hold the gate during a response read.
    sock.settimeout(min(remaining(deadline,5),max(.001,1797465600-gate.now())))
    with gate.sending(case):
        check()
        gate._open()
        start=time.monotonic_ns()
        wall=time.time_ns()
        sock.sendall(wire)
        return {'sent_ns':start,'sent_wall_ns':wall,'upload_complete_ns':time.monotonic_ns()}

@contextmanager
def lease(sem,deadline,check):
    while True:
        check()
        if sem.acquire(timeout=remaining(deadline,.1)):
            break
    try:
        check()
        yield
    finally:
        sem.release()

def response(sock,deadline,timing,notify):
    sock.settimeout(remaining(deadline))
    buf=bytearray()
    tail=b""
    with http.client.HTTPResponse(sock) as reply:
        reply.begin()
        timing['http_status']=reply.status
        notify(dict(http_status=reply.status))
        retry=reply.getheader('Retry-After','')
        while len(buf)<=LIMIT:
            sock.settimeout(remaining(deadline))
            chunk=reply.read1(min(65536,LIMIT+1-len(buf)))
            if not chunk:break
            buf.extend(chunk)
            if 'first_output_ns' not in timing:
                rows=(tail+chunk).split(b'\n')
                tail=rows.pop()[-1048576:]
                for row in rows:
                    if not row.startswith(b'data:'):continue
                    try:
                        obj=parse(row[5:])
                        if obj.get('type') in ('response.output_text.delta','response.function_call_arguments.delta',
                             'response.reasoning_text.delta','response.reasoning_summary_text.delta') and obj.get('delta'):
                            timing['first_output_ns']=time.monotonic_ns()-timing['sent_ns']
                            break
                    except Exception:pass
            notify(dict(timing,stream_bytes=len(buf)))
        need(len(buf)<=LIMIT and reply.length in (0,None),'INCOMPLETE')
        timing['body_received_ns']=time.monotonic_ns()
        return reply.status,bytes(buf),retry if re.fullmatch('[0-9]{1,5}',retry) else ''

def endpoint_pair():
    return socket.socketpair(socket.AF_UNIX,socket.SOCK_DGRAM)

class Broker:
    def __init__(self,gate,values):
        self.gate,self.values=gate,values
        self.limits={k:threading.BoundedSemaphore(v[2]) for k,v in ROUTES.items()}
        self.hosts={k:threading.BoundedSemaphore(2) for k in (PACKY,ARK)}
        self.lock=threading.Lock()
        self.seen=set()
        self.inflight=set()
        self.lost=set()
        self.shared=threading.Event()
        self.closed=set()
        self.first=set()
        self.active={}
        self.counts={}
        self.threads=set()

    def check(self,c):
        need(not self.shared.is_set() and c not in self.closed and c not in self.lost,'CLOSED')
        self.gate._open()

    def refuse_all(self):
        self.shared.set()
        self.gate.stop()

    def listen(self,case,unit,db,channel,closing_event):
        channel.settimeout(.25)
        with channel:
            while not closing_event.is_set() and not self.gate.stopped():
                try:
                    raw,descriptor,flags,_=channel.recvmsg(1,socket.CMSG_SPACE(4))
                except socket.timeout:continue
                except OSError:break
                try:
                    need(raw==b'D' and not flags and len(descriptor)==1,'FD')
                    level,kind,buf=descriptor[0]
                    need(level==socket.SOL_SOCKET and kind==socket.SCM_RIGHTS and len(buf)==4,'FD')
                    fd=struct.unpack('i',buf)[0]
                    os.set_inheritable(fd,False)
                    s=socket.socket(fileno=fd)
                    t=threading.Thread(target=self.serve,args=(s,case,unit,db),daemon=True)
                    with self.lock:self.threads.add(t)
                    t.start()
                except BaseException:
                    self.refuse_all()
                    break

    def serve(self,s,case,unit,db):
        key=None
        started=done=False
        try:
            with s:
                s.settimeout(15)
                meta=parse(recv(s,4096))
                head=recv(s,65536)
                body=recv(s,LIMIT)
                self.check(case)
                self.gate.before_send(case)
                need(unit['unit']['case']==case,'CASE')
                verify_intent(db,unit,meta,head,body)
                route=meta['route']
                deadline=min(meta['deadline'],time.monotonic()+600)
                key=(case,meta['token'],meta['trial'])
                with self.lock:
                    need(key not in self.seen,'DUPLICATE')
                    self.seen.add(key)
                match(self.values,policy_for_terminal(),BATCH)
                with prepared(self.gate.root,self.values,route,head,body,deadline) as (host,wire,finish):
                    with lease(self.limits[route],deadline,lambda:self.check(case)), \
                         lease(self.hosts[host],deadline,lambda:self.check(case)), tls(host,deadline) as conn:
                        self.check(case)
                        s.settimeout(remaining(deadline,5))
                        send(s,b'READY')
                        need(recv(s,8)==b'GO','CANCEL')
                        def allowed():
                            self.check(case)
                            need(not select.select([s],[],[],0)[0] and time.monotonic()<deadline,'CANCEL')
                        mark=self.gate.root/('wire-'+pin(key)+'.json')
                        put(mark,{'case':case,'route':route,'phase':'intent','at':time.time_ns()},once=True)
                        with self.lock:self.inflight.add(key)
                        started=True
                        timing=transmit(conn,wire,self.gate,case,deadline,allowed)
                        delivered=True
                        def notify(fields,part=b''):
                            nonlocal delivered
                            if not delivered:return
                            try:
                                send(s,canonical(fields))
                                send(s,part)
                            except OSError:
                                delivered=False
                        notify(timing)
                        status,data,retry=response(conn,deadline,timing,notify)
                        if status in SHARED:self.refuse_all()
                        if status in AMBIGUOUS:self.lost.add(case)
                        need(not any(v in data or sha(v).encode() in data for v in self.values.values()),'REFLECTION')
                        if finish:finish(status,data)
                        put(mark,dict(timing,case=case,route=route,phase='response'))
                        with self.lock:
                            self.counts[case]=self.counts.get(case,0)+1
                            if status==200 and data and case not in self.first:
                                self.first.add(case)
                                print(case,'HTTP_RECEIPT  已收服务响应，尚待核验采纳。',flush=True)
                        if delivered:
                            notify(dict(timing,done=True,retry=retry),data)
                        done=delivered
        except (OSError,EOFError,http.client.HTTPException,subprocess.SubprocessError):
            if not started and not self.gate.stopped():self.closed.add(case)
        except Refused as e:
            if not self.gate.stopped() and e.args[0] not in ('CANCEL','TIMEOUT','CLOSED'):
                self.refuse_all()
        except BaseException:
            self.refuse_all()
        finally:
            with self.lock:
                if started and not done:self.lost.add(case)
                self.inflight.discard(key)
                self.threads.discard(threading.current_thread())

    def drain(self,c,limit=30):
        self.closed.add(c)
        end=time.monotonic()+limit
        while time.monotonic()<end:
            with self.lock:
                if not any(k[0]==c for k in self.inflight):return
            time.sleep(.1)
        self.lost.add(c)
        self.refuse_all()

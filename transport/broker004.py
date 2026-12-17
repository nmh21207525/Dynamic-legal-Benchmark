"""Pinned 004 transport. The candidate receives a per-case anonymous socket, never a credential."""
from core004 import (ROUTES, PROXY, PROXY_PIN, ARK, PACKY, BATCH, need, is_pin, clean, filepin,
                        parse, pin, sha, canonical, put, Refused)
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
QUEUE_WAIT=33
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
    need(set(meta)=={'token','route','plan','deadline','setup_end','trial'} and is_pin(meta['token'])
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
        need(meta['setup_end']<=meta['deadline'] and meta['setup_end']<=time.monotonic()+61,'BUDGET')
        if route=='candidate':
            key='native/'+token
            intent=publication(key+'/intent')
            need(intent['token']==token and intent['client_sha256']==sha(body)
                 and publication(key+'/post').encode()==body and not db.execute(
                 'select 1 from publications where run=? and slot=?',(run,key+'/received')).fetchone(),'NATIVE')
            if meta['trial']>1:
                prev=publication(key+'/error/'+str(meta['trial']-1))
                need(not prev['uncertain'] and (prev['reason']=='rate_limited' or prev.get('not_sent')),'RETRY')
            return 'lawyer'
        d,m,n=db.execute("""select c.descriptor,a.metrics,a.n from calls c join attempts a on c.id=a.id
                            where a.token=? and c.run=? and a.n=? and a.status='inflight'""",(token,run,meta['trial'])).fetchone()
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

        return 'grading' if route in ('seed','reviewer') else 'environment'

def transmit(sock,wire,gate,case,deadline,check):
    # STOP.request blocks queued writers. STOP is committed only after in-flight
    # writes drop the shared lock. Never hold the gate during a response read.
    sock.settimeout(min(remaining(deadline,5),max(.001,gate.deadline-gate.now())))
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

def response(sock,deadline,timing,notify,at):
    sock.settimeout(remaining(deadline))
    buf=bytearray()
    tail=b""
    with http.client.HTTPResponse(sock) as reply:
        at('http_headers')
        reply.begin()
        at('http_body')
        reusable=not reply.will_close and reply.version==11 and (reply.chunked or reply.length is not None)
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
        return reply.status,bytes(buf),retry if re.fullmatch('[0-9]{1,5}',retry) else ('86400' if retry else ''),reusable

def endpoint_pair():
    return socket.socketpair(socket.AF_UNIX,socket.SOCK_DGRAM)


from benchmark32.dc5_diagnostics import ProxyExit,fields,eligible,PREPARE,AFTER,INTEGRITY
from benchmark32 import mac_auth
from core004 import PYTHON,read,safe
import errno
import queue

def timeout(end,cap=10):
    t=end-time.monotonic()
    if t<=0:raise TimeoutError(errno.ETIMEDOUT,'setup')
    return min(cap,t)

def resolve(host,deadline,guard):
    # A delayed libc resolver may finish after the attempt is cancelled. That
    # thread has no request data, socket or continuation capable of sending.
    result=queue.Queue(maxsize=1)
    def lookup():
        try:result.put(socket.getaddrinfo(host,443,0,socket.SOCK_STREAM))
        except Exception as e:result.put(e)
    threading.Thread(target=lookup,daemon=True).start()
    while True:
        guard()
        try:rows=result.get(timeout=timeout(deadline,.08))
        except queue.Empty:continue
        if isinstance(rows,Exception):raise rows
        if not rows:raise socket.gaierror(socket.EAI_NONAME,'no_address')
        return rows

def new_tls(host,deadline,guard,at):
    need(host in (PACKY,ARK),'DESTINATION')
    at('tls_context')
    ctx=ssl.create_default_context()
    need(ctx.check_hostname and ctx.verify_mode==ssl.CERT_REQUIRED,'TLS')
    at('dns')
    addresses=resolve(host,min(deadline,time.monotonic()+6),guard)
    last=None
    at('tcp')
    for family,kind,proto,_,where in addresses:
        guard()
        need(family in (socket.AF_INET,socket.AF_INET6) and kind==socket.SOCK_STREAM and where[1]==443,'ADDRESS')
        with socket.socket(family,kind,proto) as sock:
            sock.settimeout(timeout(deadline,6))
            try:sock.connect(where)
            except OSError as e:
                last=e
                continue
            guard()
            at('tls_handshake')
            sock.settimeout(timeout(deadline,8))
            tls=ctx.wrap_socket(sock,server_hostname=host)
            return tls
    if last:raise last
    raise socket.gaierror(socket.EAI_NONAME,'no_address')

class Holder:
    """A single leased connection and official helper, scoped to one case and lane."""
    def __init__(self,root,route,serial):
        self.root,self.route,self.serial=root,route,serial
        self.tmp=self.proc=self.listener=self.port=self.tls=None
        self.keep=False
        self.last=0
        self.used=0

    def disconnect(self):
        t,self.tls=self.tls,None
        self.keep=False
        if t is not None:t.close()

    def close(self):
        try:self.disconnect()
        finally:
            if self.listener is not None:self.listener.close()
            if self.proc is not None:
                with self.proc as p:
                    if not p.stdin.closed:
                        try:p.stdin.close()
                        except OSError:pass
                    try:p.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        p.terminate()
                        try:p.wait(timeout=2)
                        except subprocess.TimeoutExpired:p.kill();p.wait(timeout=2)
            if self.tmp:self.tmp.cleanup()
            self.tmp=self.proc=self.listener=None

    def check_proc(self,at):
        if self.proc is None:return
        p=self.proc
        if select.select([p.stdout],[],[],0)[0]:
            at('proxy_exit')
            row=p.stdout.readline(32)
            if re.fullmatch(rb'EXIT -?[0-9]{1,5}\n',row):raise ProxyExit(int(row[5:]))
            if re.fullmatch(rb'ERR [0-9]{1,5}\n',row):raise OSError(int(row[4:]),'proxy')
            raise ProxyExit(p.poll())
        if p.poll() is not None:
            at('proxy_exit')
            raise ProxyExit(p.returncode)

    def boot(self,value,deadline,guard,at):
        at('proxy_spawn')
        need(filepin(PROXY)==PROXY_PIN,'PROXY_CHANGED')
        self.tmp=tempfile.TemporaryDirectory(dir=self.root)
        wd=Path(self.tmp.name)
        self.listener=socket.socket()
        self.listener.bind(('127.0.0.1',0))
        self.listener.listen(1)
        mode='test' if value==b'isolated-proxy-test' else 'live'
        port=self.listener.getsockname()[1]
        guard()
        cmd=[str(PYTHON),'-ISB',str(Path(mac_auth.__file__).resolve()),str(PROXY),PROXY_PIN,str(wd),
             'loopback-'+mode+'-'+str(port)]
        self.proc=p=subprocess.Popen(cmd,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,
                       env=clean(wd),cwd=wd,close_fds=True,bufsize=0)
        at('proxy_boot')
        # Keep the control pipe open as a death notification, as in the Mac path.
        data=memoryview(value+b'\n')
        while data:
            guard()
            if not select.select([],[p.stdin],[],timeout(deadline,.1))[1]:continue
            n=os.write(p.stdin.fileno(),data)
            if n<=0:raise BrokenPipeError(errno.EPIPE,'pipe')
            data=data[n:]
        end=min(deadline,time.monotonic()+13)
        row=bytearray()
        while not row.endswith(b'\n'):
            guard()
            if not select.select([p.stdout],[],[],timeout(end,.08))[0]:continue
            part=os.read(p.stdout.fileno(),32)
            if not part:
                at('proxy_exit')
                raise ProxyExit(p.poll())
            row.extend(part)
            need(len(row)<=32,'PROXY_STATUS')
        if re.fullmatch(rb'EXIT -?[0-9]{1,5}\n',row):
            at('proxy_exit')
            raise ProxyExit(int(row[5:]))
        if re.fullmatch(rb'ERR [0-9]{1,5}\n',row):raise OSError(int(row[4:]),'proxy')
        need(re.fullmatch(rb'[0-9]{4,5}\n',row) and 1024<=int(row)<=65535,'PROXY_STATUS')
        self.port=int(row)
        self.check_proc(at)

    @contextmanager
    def prepare(self,values,head,body,deadline,guard,at):
        if self.route=='seed':
            yield (b'POST /api/v3/responses HTTP/1.1\r\nHost: '+ARK.encode()+
              b'\r\nUser-Agent: Dynamic-Courtroom-Benchmark/1.0\r\nContent-Type: application/json'
              b'\r\nAccept: application/json\r\nConnection: close\r\nAuthorization: Bearer '+values['ARK']+
              b'\r\nContent-Length: '+str(len(body)).encode()+b'\r\n\r\n'+body,None,False)
            return
        original=headers(head,len(body))
        value=values['PACKY']
        if self.proc is None:self.boot(value,deadline,guard,at)
        self.check_proc(at)
        at('proxy_connect')
        guard()
        with socket.create_connection(('127.0.0.1',self.port),timeout=timeout(deadline,3)) as local:
            at('proxy_request')
            local.settimeout(timeout(deadline))
            local.sendall(b'POST /v1/responses HTTP/1.1\r\n'+head+body)
            at('proxy_receive')
            end=min(deadline,time.monotonic()+8)
            while True:
                guard()
                self.check_proc(at)
                ready=select.select([self.listener,local],[],[],timeout(end,.08))[0]
                if self.listener in ready:break
                if local in ready:raise EOFError
            peer,_=self.listener.accept()
            with peer:
                buf=bytearray()
                while b'\r\n\r\n' not in buf:
                    peer.settimeout(timeout(end))
                    part=peer.recv(16384)
                    if not part:raise EOFError
                    need(len(buf)<65536,'PROXY_HEADER')
                    buf.extend(part)
                header,_,seen=bytes(buf).partition(b'\r\n\r\n')
                start,_,rest=header.partition(b'\r\n')
                need(start==b'POST /v1/responses HTTP/1.1' and len(seen)<=len(body),'PROXY_PATH')
                parsed=headers(rest+b'\r\n\r\n',len(body),auth=True)
                peer.settimeout(timeout(end))
                need(hmac.compare_digest(parsed[b'authorization'],b'Bearer '+value) and
                     all(parsed[k]==original[k] for k in (b'originator',b'user-agent',b'content-type')) and
                     seen+exact(peer,len(body)-len(seen))==body,'PROXY_BIND')
                lines=[x for x in rest.split(b'\r\n') if x.partition(b':')[0].lower()!=b'host']
                wire=start+b'\r\nHost: '+PACKY.encode()+b'\r\n'+b'\r\n'.join(lines)+b'\r\n\r\n'+body
                def finish(status,data,end):
                    peer.settimeout(timeout(end))
                    peer.sendall(('HTTP/1.1 %d Upstream\r\nContent-Type: text/event-stream\r\n'
                                  'Connection: close\r\nContent-Length: %d\r\n\r\n'%(status,len(data))).encode()+data)
                    local.settimeout(timeout(end))
                    with http.client.HTTPResponse(local) as resp:
                        resp.begin()
                        need(resp.status==status and resp.read(LIMIT+1)==data,'PROXY_RESPONSE')
                yield wire,finish,b'close' not in parsed.get(b'connection',b'').lower()

    def connect(self,host,deadline,guard,at):
        if self.tls is not None:
            at('tcp')
            # Never send a liveness probe. Retire readable, closed, late or
            # non-persistent connections before READY. No replay after GO.
            if (not self.keep or time.monotonic()-self.last>12 or self.tls.fileno()<0 or
                self.tls.pending() or select.select([self.tls],[],[],0)[0]):
                self.disconnect()
        reuse=self.tls is not None
        if not reuse:self.tls=new_tls(host,deadline,guard,at)
        self.keep=False
        return self.tls,reuse

class Broker:
    """A single authenticated owner. Only broker-written evidence permits a prep retry."""
    def __init__(self,gate,values,authorize):
        self.gate,self.values,self.authorize=gate,values,authorize
        self.limits={k:threading.BoundedSemaphore(v[2]) for k,v in ROUTES.items()}
        self.hosts={k:threading.BoundedSemaphore(2) for k in (PACKY,ARK)}
        self.lock=threading.Lock()
        self.seen=set()
        self.inflight=set()
        self.lost=set()
        self.shared=threading.Event()
        self.closed=set()
        self.first=set()
        self.counts={}
        self.threads=set()
        self.idle={}
        self.serial=0

    def check(self,c):
        need(not self.shared.is_set() and c not in self.closed and c not in self.lost,'CLOSED')
        self.gate._open()

    def refuse_all(self):
        self.shared.set()
        self.gate.stop()

    @contextmanager
    def acquire(self,c,route):
        key=c,route
        with self.lock:
            idle=self.idle.setdefault(key,[])
            if idle:holder=idle.pop()
            else:
                self.serial+=1
                holder=Holder(self.gate.root,route,self.serial)
        try:
            yield holder
            with self.lock:
                if (c not in self.closed and c not in self.lost and not self.shared.is_set()
                    and not self.gate.stopped() and holder.used and len(idle)<ROUTES[route][2]):
                    idle.append(holder)
                    holder=None
        finally:
            if holder is not None:holder.close()

    def listen(self,case,unit,db,channel,closing_event):
        channel.settimeout(.12)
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

    def failure(self,s,case,route,key,stage,exc,t0,ready,go):
        if stage not in PREPARE|AFTER:stage='policy'
        data=fields(exc)
        if isinstance(exc,Refused):
            tag=exc.args[0] if exc.args else ''
            data['exception']='Refused'
            data['reason']=('deadline' if tag=='TIMEOUT' else 'stopped' if tag in ('CANCEL','CLOSED')
                         else 'incomplete_response' if tag=='INCOMPLETE' else 'policy_rejected')
        if isinstance(exc,http.client.RemoteDisconnected):
            data.update(exception='RemoteDisconnected',reason='connection_reset')
        elif isinstance(exc,http.client.HTTPException):
            data.update(exception='HTTPException',reason='protocol_error')
        if self.gate.stopped() and not go:data['reason']='stopped'
        if key is None:
            # No verified identity yet. Never grant a retry from an unbound message.
            put(self.gate.root/('unbound-'+os.urandom(12).hex()+'.json'),
                dict(case=case,stage=stage,**data),once=True)
            # A request refused because its own case is already closed must not
            # stop every other case.
            if data['reason']=='stopped':self.closed.add(case)
            else:self.refuse_all()
            return
        identity=pin(key)
        wire=self.gate.root/('wire-'+identity+'.json')
        before=not ready and not go and stage in PREPARE and not os.path.lexists(wire)
        retry=bool(before and eligible(stage,data['reason']) and key[2]<4 and not self.gate.stopped()
                   and case not in self.closed and case not in self.lost)
        delivery='before_ready' if before else ('after_go' if go else 'after_ready')
        rec=dict(case=case,route=route,stage=stage,attempt=key[2],attempt_id=identity,
                delivery=delivery,retryable=retry,elapsed_ns=time.monotonic_ns()-t0,**data)
        put(self.gate.root/('setup-'+identity+'.json'),rec,once=True)
        print(case,route,stage,data['reason'],data['exception'],data['system_code'],data['system_errno'],
              data['process_exit'],delivery,'trial',key[2],flush=True)
        if before:
            try:
                s.settimeout(.5)
                send(s,b'NOT_SENT')
                send(s,canonical(rec))
            except OSError:pass
        if go:self.lost.add(case)
        # Any other cause, including a SEVERE or unclassified one, closes only
        # this case and only once its retries are exhausted.
        if stage in INTEGRITY:
            self.refuse_all()
        elif not retry:self.closed.add(case)

    def serve(self,s,case,unit,db):
        key=None
        ready=go=done=False
        route='unset'
        t0=time.monotonic_ns()
        stage='ipc_receive'
        def at(x):
            nonlocal stage
            stage=x
        try:
            s.settimeout(15)
            meta=parse(recv(s,4096))
            head=recv(s,65536)
            body=recv(s,LIMIT)
            at('intent_check')
            self.check(case)
            self.gate.before_send(case)
            need(unit['unit']['case']==case=='004' and pin(unit)==self.gate.binding['unit'],'CASE')
            verify_intent(db,unit,meta,head,body)
            route=meta['route']
            deadline=min(meta['deadline'],time.monotonic()+600)
            # Local capacity queueing may use the client's whole READY wait
            # (35 s in dc5_channel); its expiry is a retryable NOT_SENT. The
            # 28 s preparation budget starts once both capacity leases are held.
            setup=min(deadline,meta['setup_end'],time.monotonic()+QUEUE_WAIT)
            host=ARK if route=='seed' else PACKY
            trial=meta['trial']
            current=(case,meta['token'],trial)
            with self.lock:
                need(current not in self.seen,'DUPLICATE')
                self.seen.add(current)
            key=current
            wiremark=self.gate.root/('wire-'+pin(key)+'.json')
            need(not os.path.lexists(wiremark),'DUPLICATE')
            if trial>1:
                previous=pin((case,meta['token'],trial-1))
                oldwire=self.gate.root/('wire-'+previous+'.json')
                oldfail=self.gate.root/('setup-'+previous+'.json')
                if os.path.lexists(oldwire):
                    prior=read(oldwire)
                    need(prior.get('phase')=='response' and prior.get('http_status')==429
                         and prior['route']==route and not os.path.lexists(oldfail),'NO_REPLAY')
                elif os.path.lexists(oldfail):
                    prior=read(oldfail)
                    need(prior['delivery']=='before_ready' and prior['retryable'] and prior['route']==route
                         and prior['attempt_id']==previous and eligible(prior['stage'],prior['reason']),'NO_REPLAY')
                else:
                    # Either a different correction or no prior broker handoff.
                    need((case,meta['token'],trial-1) not in self.seen,'NO_REPLAY')
            def guard():
                self.check(case)
                need(not select.select([s],[],[],0)[0],'CANCEL')
                timeout(setup)
            at('policy')
            self.authorize(case,route)
            at('route_capacity')
            with lease(self.limits[route],setup,guard):
                at('host_capacity')
                with lease(self.hosts[host],setup,guard),self.acquire(case,route) as holder:
                    setup=min(setup,time.monotonic()+28)
                    guard()
                    with holder.prepare(self.values,head,body,setup,guard,at) as (wire,finish,can_keep):
                        conn,reuse=holder.connect(host,setup,guard,at)
                        holder.check_proc(at)
                        at('policy')
                        self.authorize(case,route)
                        guard()
                        at('reply_ready')
                        s.settimeout(timeout(setup,5))
                        ready=True
                        send(s,b'READY')
                        at('wait_go')
                        need(recv(s,8)==b'GO','CANCEL')
                        go=True
                        def allowed():
                            self.check(case)
                            need(not select.select([s],[],[],0)[0] and time.monotonic()<setup,'CANCEL')
                        at('write_intent')
                        allowed()
                        put(wiremark,dict(case=case,route=route,phase='intent',at=time.time_ns()),once=True)
                        with self.lock:self.inflight.add(key)
                        at('tls_write')
                        timing=transmit(conn,wire,self.gate,case,setup,allowed)
                        timing.update(proxy_reused=bool(finish and holder.used),proxy_instance=holder.serial if finish else None,
                                      reused=reuse,tls_connections=0 if reuse else 1)
                        delivered=True
                        def notify(fields,part=b''):
                            nonlocal delivered
                            if not delivered:return
                            try:
                                send(s,canonical(fields))
                                send(s,part)
                            except OSError:delivered=False
                        notify(timing)
                        status,data,retry,keep=response(conn,deadline,timing,notify,at)
                        at('response_end')
                        if status in SHARED:self.refuse_all()
                        if status in AMBIGUOUS:self.lost.add(case)
                        need(not any(v in data or sha(v).encode() in data for v in self.values.values()),'REFLECTION')
                        at('commit_receipt')
                        put(wiremark,dict(timing,case=case,route=route,phase='response'))
                        with self.lock:
                            self.counts[case]=self.counts.get(case,0)+1
                            if status==200 and data and case not in self.first:
                                self.first.add(case)
                                print(case,'HTTP_RECEIPT',route,flush=True)
                        at('proxy_return')
                        if finish:finish(status,data,deadline)
                        at('client_return')
                        if delivered:notify(dict(timing,done=True,retry=retry),data)
                        if not delivered:raise BrokenPipeError(errno.EPIPE,'client')
                        done=True
                        holder.used+=1
                        holder.last=time.monotonic()
                        holder.keep=bool(status==200 and keep and can_keep)
                        if not holder.keep:holder.disconnect()
        except BaseException as exc:
            try:self.failure(s,case,route,key,stage,exc,t0,ready,go)
            except BaseException:self.refuse_all()
        finally:
            s.close()
            with self.lock:
                if go and not done:self.lost.add(case)
                self.inflight.discard(key)
                self.threads.discard(threading.current_thread())

    def drain(self,c,limit=30):
        self.closed.add(c)
        end=time.monotonic()+limit
        with self.lock:
            idle=[x for (case,_),holders in self.idle.items() if case==c for x in holders]
            for k in list(self.idle):
                if k[0]==c:self.idle[k].clear()
        for holder in idle:holder.close()
        while time.monotonic()<end:
            with self.lock:
                if not self.threads and not self.inflight:return
            time.sleep(.05)
        self.lost.add(c)
        self.refuse_all()

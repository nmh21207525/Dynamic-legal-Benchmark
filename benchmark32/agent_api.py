"""A single bound courtroom opportunity. Agents are clients, never court state writers."""
from __future__ import annotations

from contextvars import ContextVar
import hmac
import secrets
import socket
import socketserver
import threading
import time
from contextlib import nullcontext
from .realtime import DOCUMENTS,LIMITS,Expired

from courtkit.util import digest,require,canonical
from .mcp_server import VERSION,CONTRACT,deny,packet,parse,line,MAX_PACKET,READS,WRITES,LOCKS,submitted,valid
from .models import Stop

# Only the two trusted listeners can bind in the isolated coordinator. No
# change to the separate court interpreter's filesystem or socket guard.
_binding=ContextVar("court_listener",default=None)

def bind(listener,address):
    marker=_binding.set((listener,address))
    try:
        listener.bind(address)
    finally:
        _binding.reset(marker)

def permitted(sock,address):
    return (sock,address)==_binding.get()

def writing_options(job):
    from .realtime import document_options
    return document_options(job)


def permitted_choice(job,item,args,locked):
    if item is None:
        return False
    name=item["name"]
    if name in LOCKS:
        return not locked and args["action"] in writing_options(job)
    if locked and name in WRITES:
        return submitted(name,args).get("action")==locked
    return True


def public(job):
    require(job["role"]=="R_DEFENSE","not assigned counsel")
    fields=dict(role=job["role"],stage=job["stage"],operation=job["tag"],instructions=job["instructions"],
                schema=job["schema"],input=job["context"])
    if job.get("feedback"):
        fields["feedback"]=job["feedback"]
    fields["decision_seconds"]=LIMITS["interaction"]
    fields["document_seconds"]=writing_options(job)
    return fields

def opportunity(plan_id,run,slot,job):
    return digest([VERSION,plan_id,run,slot,digest(job)])

def view(window,job):
    return dict(window_id=window,packet=public(job))

def inspection(window,job,name,action=None):
    if name in LOCKS:
        return dict(window_id=window,locked_action=action,writing_seconds=writing_options(job)[action])
    if name=="court_view":
        return view(window,job)
    require(name=="court_contract","unknown lookup")
    return dict(window_id=window,operation=job["tag"],schema=job["schema"])

def confirmation(window,call):
    return dict(window_id=window,status="submitted",receipt=call)

class Window:
    """A new window needs a new client turn, even for byte-identical decisions."""
    def __init__(self,ident,window,job,commit):
        self.ident,self.id,self.job=ident,window,job
        self.commit=commit
        self.lock=threading.RLock()
        self.complete=threading.Event()
        self.failure=None
        self.rpc=[]
        self.upstream=[]
        self.calls=[]
        self.ack=None
        self.pending=None
        self.decided=None
        self.started=time.time_ns()
        self.before_ack=None
        self.received=threading.Event()
        self.released=threading.Event()
        self.handoff=None
        self.clock=None
        self.document=None

    def fail(self,exc):
        with self.lock:
            if not self.complete.is_set():
                self.failure=exc
                self.complete.set()

    def offer(self,cid,tool,arguments):
        with self.lock:
            require(not self.pending and not self.complete.is_set() and cid not in self.calls
                    and type(cid)==str and cid,"duplicate or closed action")
            self.pending=(cid,tool,digest(arguments))
            self.calls.append(cid)

    def request(self,rid,name,args):
        with self.lock:
            if self.complete.is_set():
                return deny("closed_window")
            if type(args)!=dict or args.get("window_id")!=self.id:
                return deny("wrong_window")
            if not self.pending or self.pending[1:]!=(name,digest(args)):
                return deny("unauthorized")
            if any(e["rpc_id"]==rid for e in self.rpc):
                return deny("duplicate_id")
            if not valid(name,args):
                return deny("invalid_arguments")
            if not permitted_choice(self.job,{"name":name},args,self.document):
                return deny("invalid_arguments")
            try:
                if self.clock:
                    self.clock.end_program()
                if name in LOCKS:
                    require(self.clock is not None,"document requires live clock")
                    self.clock.lock_document(args["action"])
                    self.document=args["action"]
                if self.clock is not None and name in WRITES:
                    self.clock.submit()
                pause=(self.clock.exclude("court",name) if self.clock and name not in WRITES else nullcontext())
                with pause:
                    out=(confirmation(self.id,self.ident) if name in WRITES else
                         inspection(self.id,self.job,name,self.document))
                    result=packet(out)
                    self.rpc.append(dict(rpc_id=rid,client_call_id=self.pending[0],tool=name,
                                         arguments=digest(args),result=digest(result),at_ns=time.time_ns()))
                    self.pending=None
                    if name in WRITES:
                        self.adopt(canonical(submitted(name,args)),"submitted")
                if self.clock and self.clock.client_api and name not in WRITES:
                    self.clock.tool_return(self.rpc[-1]["client_call_id"])
                return result
            except Expired as error:
                self.fail(error)
                return deny("closed_window")

    def adopt(self,text,status):
        with self.lock:
            require(not self.complete.is_set(),"window consumed")
            if self.clock and status!="submitted":
                self.clock.submit()
            self.decided=text
            try:
                if self.before_ack:
                    self.before_ack()
                self.ack=self.commit(self,text,status)
            except Exception as error:
                self.failure=error
                raise
            finally:
                self.complete.set()

class Endpoint(socketserver.UnixStreamServer):
    allow_reuse_address=False
    def server_bind(self):
        bind(self.socket,self.server_address)

    def handle_error(self,request,address):
        if self.active:
            self.active.fail(Stop("private_tool_channel_failure"))

    def __init__(self,path):
        self.cap=secrets.token_hex(32)
        self.active=None
        super().__init__(str(path),Request)
        self.worker=threading.Thread(target=self.serve_forever,args=(.05,),daemon=True)
        self.worker.start()

    def close(self):
        self.shutdown()
        self.server_close()
        self.worker.join(3)

class Request(socketserver.StreamRequestHandler):
    timeout=20
    def handle(self):
        raw=self.rfile.readline(MAX_PACKET+1)
        result=deny("unauthorized")
        try:
            obj=parse(raw)
            window=self.server.active
            if (window and len(raw)<=MAX_PACKET and type(obj)==dict and set(obj)=={"capability","id","name","arguments"}
                    and type(obj["capability"])==str and hmac.compare_digest(obj["capability"],self.server.cap)
                    and type(obj["arguments"])==dict and type(obj["id"]) in (int,str)):
                result=window.request(obj["id"],obj["name"],obj["arguments"])
        except (ValueError,RecursionError,TypeError):
            result=deny("invalid_request")
        try:
            self.wfile.write(line(result))
        except (ConnectionError,BrokenPipeError):
            pass

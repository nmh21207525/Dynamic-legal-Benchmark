"""Codex app-server adapter. A persistent client and one native conversation per independent hearing."""
from __future__ import annotations
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from courtkit.util import digest,require,file_sha,canonical,loads
from .agent_clients import Adapter
from .agent_api import Endpoint,view
from .agent_provider import INSTRUCTION,RESOURCE_BOUND
from .agent_relay import Relay
from .models import Stop
from .mcp_server import line,READS,WRITES,LOCKS
from .protocols import RESPONSES
from . import LOCAL

def mac_command(work,exe,python,port,channel,argv):
    # Work contains only an empty client profile, the stdio bridge, and a
    # private capability. The stage does not contain any case or journal.
    known=[str(x) for x in (work,exe,python,channel)]
    require(all(re.fullmatch(r"[/A-Za-z0-9_ .+-]+",x) for x in known),"unsupported sandbox path")
    policy=f"""(version 1)
(deny default)
(allow process-exec (literal "{exe}") (literal "{python}"))
(allow process-fork sysctl-read)
(allow signal (target self))
(allow file-read-metadata)
(allow ipc-posix-shm-read* (ipc-posix-name "apple.shm.notification_center") (ipc-posix-name-prefix "apple.cfprefs."))
(allow mach-lookup (global-name "com.apple.system.opendirectoryd.libinfo") (global-name "com.apple.bsd.dirhelper"))
(allow user-preference-read (preference-domain "com.openai.codex"))
(allow mach-lookup (local-name "com.apple.cfprefsd.agent"))
(allow mach-lookup (global-name "com.apple.cfprefsd.daemon") (global-name "com.apple.cfprefsd.agent") (global-name "com.apple.system.notification_center"))
(allow file-read* (subpath "/Library/Managed Preferences") (subpath "/Library/Application Support/Codex"))
(allow file-read* (literal "{exe}") (literal "{python}") (subpath "{python.parent.parent}/lib")
 (subpath "/System") (subpath "/Library/Apple") (subpath "/usr/lib") (subpath "/usr/share")
 (subpath "/dev") (subpath "/private/etc") (subpath "{work}"))
(allow file-write* (subpath "{work}/temp") (subpath "{work}/home") (literal "/dev/null"))
(allow network-outbound (remote ip "localhost:{port}") (remote unix-socket (path "{channel}")))
"""
    spec=work/"policy.sb"
    spec.write_text(policy)
    return ["/usr/bin/sandbox-exec","-f",str(spec),str(exe),*argv]

def catalog(route,profile):
    # A provider-specific alias must get its own declared metadata. In
    # particular the client's unknown-model fallback is not a capacity proof.
    effort=route.params["reasoning_effort"]
    return dict(models=[dict(slug=route.model,display_name=route.model,description="Configured court route",
        default_reasoning_level=effort,supported_reasoning_levels=[dict(effort=effort,description=effort)],
        shell_type="disabled",visibility="list",supported_in_api=True,priority=1,
        base_instructions=("" if profile.get("transport")=="codex-role" else INSTRUCTION),supports_reasoning_summaries=True,support_verbosity=False,
        truncation_policy=dict(mode="tokens",limit=route.context),supports_parallel_tool_calls=False,
        context_window=route.context,auto_compact_token_limit=profile["auto_compact_tokens"],
        effective_context_window_percent=95,experimental_supported_tools=[],input_modalities=["text"],
        supports_search_tool=False,additional_speed_tiers=[])])

def config(work,profile,route,relay,endpoint,paths=None):
    py=str(Path(sys.executable).resolve())
    visible=paths["root"] if paths else work
    if paths:py=paths["python"]
    args=["-I","-S","-B",str(visible/"bridge.py"),paths["mcp"] if paths else endpoint.server_address,endpoint.cap]
    model=canonical(route.model)
    effort=canonical(route.params["reasoning_effort"])
    metadata=work/"catalog.json"
    metadata.write_text(canonical(catalog(route,profile)))
    text=f"""model_catalog_json = {canonical(str(visible/"catalog.json"))}
model_provider = "court_relay"
model = {model}
model_reasoning_effort = {effort}
model_context_window = {route.context}
model_auto_compact_token_limit = {profile["auto_compact_tokens"]}
tool_output_token_limit = {route.context}
approval_policy = "never"
sandbox_mode = "read-only"
check_for_update_on_startup = false
web_search = "disabled"
[model_providers.court_relay]
name = "Court Relay"
base_url = "http://127.0.0.1:{relay.server_port}{relay.prefix}"
wire_api = "responses"
request_max_retries = 0
stream_max_retries = 0
supports_websockets = false
[analytics]
enabled = false
[feedback]
enabled = false
[features]
shell_tool = false
shell_snapshot = false
apps = false
plugins = false
[agents]
enabled = false
[projects.{canonical(str(visible/"room"))}]
trust_level = "trusted"
[mcp_servers.court]
command = {canonical(py)}
args = {canonical(args)}
enabled = true
required = true
startup_timeout_sec = 15
tool_timeout_sec = 600
"""

    if profile.get("wire")=="codex-direct-v1":
        # Only Codex produces the upstream request. Suppress IDE, filesystem
        # and discovery context at its origin, never by rewriting a live body.
        text=text.replace('approval_policy =',"""include_environment_context = false
include_environment_context_time = false
include_permissions_instructions = false
include_apps_instructions = false
include_collaboration_mode_instructions = false
skills.include_instructions = false
tools.experimental_request_user_input.enabled = false
tools.update_plan.enabled = false
approval_policy =""").replace('[features]','''[features]
goals = false
image_generation = false
view_image = false
sleep_tool = false
default_mode_request_user_input = false
defer_async_user_messaging = false
defer_goal_tools = false
request_permissions_tool = false
send_message_to_user_async = false
skip_host_skill_discovery = true
''')
    if profile.get("transport")=="codex-role":
        text=text.split("[mcp_servers.court]")[0]
    return text

class Codex(Adapter):
    @classmethod
    def freeze(cls,config,backend,kind):
        platform={}
        if sys.platform=="darwin":
            platform["sandbox"]="darwin-seatbelt-v1"
        elif sys.platform=="linux":
            if "linux_bundle" in config:
                from .linux_client import freeze
            else:
                from .linux_native import freeze
            platform=freeze(config)
        else:
            raise Stop("missing_verified_native_process_isolation")
        allowed={"request_bound","wire","responses_proxy","compact_tokens","frontend"}|({"linux_bundle","bwrap"} if sys.platform=="linux" else {"dedicated_macos"})
        require(not ("bwrap" in config and "linux_bundle" in config),"choose only one Linux backend")
        require(set(config)-allowed=={"client","binary","version"} and
                re.fullmatch(r"\d+\.\d+\.\d+[-.a-zA-Z0-9]*",config["version"]),"expected pinned binary and version")
        bound=config.get("request_bound",RESOURCE_BOUND)
        require(type(bound)==int and 1<=bound<=64 and (kind==LOCAL
                or "request_bound" in config),"declare native lifetime bound before live use")
        path=Path(config["binary"])
        require(path.is_absolute() and path.is_file() and os.access(path,os.X_OK),"missing executable")
        require(backend.get("protocol")==RESPONSES and backend["params"].get("reasoning_effort"),
                "Codex host requires an explicit Responses route and reasoning effort")
        if "wire" in config or "responses_proxy" in config:
            from .codex_wire import freeze_wire
            platform.update(freeze_wire(config,backend,kind))
        # The client receives the chosen model and the same budget as the
        # independent wire gate. Never rely on fallback metadata for an alias.
        limit=min(backend.get("max_input_tokens") or backend["context"],backend["context"]-backend["reply"])
        threshold=int(limit*.85)
        # Only Codex may manage the hearing history. Local token forecasts
        # never trim that history or overrule metered service usage.
        compact=config.get("compact_tokens",threshold)
        require(type(compact) is int and 0<compact<=threshold,"invalid client compaction limit")
        threshold=compact
        frontend=config.get("frontend","app-server")
        require(frontend in ("app-server","exec"),"unknown Codex frontend")
        if frontend=="exec":
            from .codex_wire import EDITION
            require(platform.get("wire")==EDITION and sys.platform=="darwin",
                    "exec requires a verified dedicated Mac official route")
        return dict(auto_compact_tokens=threshold,version=config["version"],binary=str(path.resolve()),binary_sha256=file_sha(path),
                    **platform,instruction=digest(INSTRUCTION),runtime="exec.resume" if frontend=="exec" else "app-server.stdio",
                    context="client_thread_per_hearing",request_bound=bound,
                    startup="exec_per_opportunity" if frontend=="exec" else "persistent_per_hearing",
                    tools="court_only",incomplete_recovery="one_within_existing_bound")

    @classmethod
    def open(cls,profile,gateway,route):
        from .agent_provider import Provider
        if profile.get("runtime")=="exec.resume":
            from .codex_exec import Exec
            return Exec(profile,Provider(gateway,route))
        return cls(profile,Provider(gateway,route))

    @classmethod
    def evidence(cls):
        from . import agent_provider
        return agent_provider

    def interrupt_for_test(self):
        self.process.kill()

    def __init__(self,profile,provider):
        self.provider=provider
        self.profile=profile
        self.disposable=None
        self.guest=None
        self.process=self.relay=self.endpoint=self.stderr=None
        self.history=[]
        self.seq=0
        self.calls=0
        self.tid=None
        self.ready=False
        self.pending=queue.Queue()
        try:
            self.start()
        except BaseException:
            self.close()
            raise

    def start(self):
        from .dc5_runtime import checkpoint
        checkpoint()
        start=time.monotonic()
        exe=Path(self.profile["binary"])
        require(file_sha(exe)==self.profile["binary_sha256"] and
                self.profile["instruction"]==("frozen_role_contract" if self.profile["transport"]=="codex-role"
                                              else digest(INSTRUCTION)),"client edition changed")
        mode=self.profile["sandbox"]
        linux=sys.platform=="linux"
        require((linux and mode in ("linux-no-nic-virtio-v1","linux-userns-bwrap-v1")) or
                (sys.platform=="darwin" and mode=="darwin-seatbelt-v1"),"wrong isolation platform")
        self.disposable=tempfile.TemporaryDirectory(prefix="court.",dir=None if not linux else
                         "/dev/shm" if Path("/dev/shm").is_dir() else None)
        work=Path(self.disposable.name)
        home,tmp=work/"home",work/"temp"
        for p in (work/"room",home,tmp):
            p.mkdir(mode=0o700)
        from .client_session import Journal
        self.journal=Journal(self.provider.gw.db,home)
        self.resume=None if self.profile["transport"]=="codex-role" else self.journal.restore()
        channel=work/"link.sock"
        self.endpoint=Endpoint(channel)
        self.relay=Relay(self.provider)
        self.relay.profile=self.profile
        bridge=Path(__file__).with_name("mcp_server.py")
        require(file_sha(bridge)==self.profile["server"],"different MCP bridge")
        shutil.copyfile(bridge,work/"bridge.py")
        paths=None
        if linux:
            if mode=="linux-no-nic-virtio-v1":
                from .linux_client import Guest
                self.guest=Guest(work,self.relay,self.endpoint)
                self.journal.pull=self.guest.pull
                paths=dict(root=Path("/"),python="/usr/bin/python3.10",mcp="/mcp.sock")
            else:
                from .linux_native import Native
                self.guest=Native(work,self.relay,self.endpoint)
                paths=self.guest.paths
        self.room=paths["root"]/"room" if paths else work/"room"
        (home/"config.toml").write_text(config(work,self.profile,self.provider.route,self.relay,self.endpoint,paths))
        self.stderr=(work/"err.log").open("wb")
        from .unit_guard import OWN_SESSION
        self.group_owner=not OWN_SESSION
        if linux:
            self.process=self.guest.start(self.profile,exe,self.stderr,self.group_owner)
            self.guest.ready()
        else:
            env=dict(HOME=str(home),CODEX_HOME=str(home),TMPDIR=str(tmp),PATH="/usr/bin:/bin",
                     LANG="en_US.UTF-8",NO_PROXY="127.0.0.1",RUST_LOG="warn")
            if self.profile.get("runtime")=="exec.resume":
                from .codex_wire import EDITION
                require(self.profile["transport"]=="native-mcp" and self.profile.get("wire")==EDITION,
                        "exec frontend requires official counsel transport")
                self.exec_env=env
                self.exec_argv=mac_command(work,exe,Path(sys.executable).resolve(),self.relay.server_port,channel,[])
                version=subprocess.run(self.exec_argv+["--version"],env=env,cwd=self.room,stdin=subprocess.DEVNULL,
                                       stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=12,check=True)
                require(version.stdout.decode().strip()=="codex-cli "+self.profile["version"],"different exec client")
                self.tid=self.resume
                return
            checkpoint()
            argv=mac_command(work,exe,Path(sys.executable).resolve(),self.relay.server_port,channel,
                             ["app-server","--listen","stdio://"])
            self.process=subprocess.Popen(argv,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=self.stderr,
                                          env=env,cwd=self.room,start_new_session=self.group_owner,close_fds=True)
        self.pump=threading.Thread(target=self.listen,daemon=True)
        self.pump.start()
        self.deadline=time.monotonic()+35
        hello=self.ask("initialize",dict(clientInfo=dict(name="court_benchmark",title="Courtroom",version="3.0.0"),
                                        capabilities=dict(experimentalApi=True)))
        self.send(dict(method="initialized",params={}))
        require(self.profile["version"] in hello["userAgent"] and Path(hello["codexHome"])==(paths["root"]/"home" if paths else home),
                "wrong client version or profile")
        self.startup_s=time.monotonic()-start

    def listen(self):
        try:
            for raw in self.process.stdout:
                self.pending.put(loads(raw))
        finally:
            self.pending.put(None)

    def send(self,message):
        self.process.stdin.write(line(message))
        self.process.stdin.flush()

    def event(self):
        while True:
            left=self.deadline-time.monotonic()
            if left<=0:
                raise Stop("agent_client_timeout")
            active=getattr(self,"active_slot",None)
            if active is not None:
                if active.failure:
                    raise active.failure
                if getattr(active,"clock",None):
                    left=active.clock.wait_s(min(left,.05))
            try:
                obj=self.pending.get(timeout=left)
                break
            except queue.Empty:
                continue
        if obj is None:
            raise Stop("agent_client_exit")
        if "method" in obj and "id" in obj:
            raise Stop("agent_unexpected_capability_request")
        return obj

    def ask(self,name,params):
        self.seq+=1
        number=self.seq
        self.send(dict(method=name,params=params,id=number))
        if name=="turn/start" and getattr(self,"active_slot",None):
            self.active_slot.clock.deliver(client=True)
        while True:
            obj=self.event()
            if obj.get("id")==number:
                if "error" in obj:
                    raise Stop("agent_rpc_"+name.replace("/","_"))
                return obj["result"]
            if "method" in obj:
                self.history.append(obj)

    def turn(self,window):
        self.calls+=1
        self.deadline=time.monotonic()+35
        self.active_slot=None
        self.history.clear()
        route=self.provider.route
        self.relay.active=self.endpoint.active=window
        begin=time.monotonic()
        if self.tid is None:
            params=dict(cwd=str(self.room),model=route.model,modelProvider="court_relay",
                        approvalPolicy="never",sandbox="read-only",baseInstructions=INSTRUCTION,
                        developerInstructions="Use the assigned opportunity only.")
            if self.profile.get("wire"):
                params.update(developerInstructions="",allowProviderModelFallback=False)
            if self.resume:
                thread=self.ask("thread/resume",dict(params,threadId=self.resume,excludeTurns=True))
                require(thread["thread"]["id"]==self.resume,"native session changed on resume")
            else:
                thread=self.ask("thread/start",dict(params,ephemeral=False))
            require(thread["model"]==route.model and thread["modelProvider"]=="court_relay" and
                    thread["approvalPolicy"]=="never" and thread["reasoningEffort"]==route.params["reasoning_effort"],
                    "client changed route or reasoning")
            self.tid=thread["thread"]["id"]
        tid=self.tid
        prompt=dict(type="text",text=canonical(view(window.id,window.job)),text_elements=[])
        window.before_ack=lambda:self.journal.before_commit(tid,window)
        self.active_slot=window
        from .realtime import CLIENT_WALL
        self.deadline=time.monotonic()+CLIENT_WALL
        response=self.ask("turn/start",dict(threadId=tid,input=[prompt],effort=route.params["reasoning_effort"]))
        turn=response["turn"]["id"]
        observed=[]
        ready=self.ready
        interrupted=False
        while True:
            if window.failure:
                raise window.failure
            obj=self.history.pop(0) if self.history else self.event()
            m=obj.get("method")
            p=obj.get("params",{})
            if p.get("threadId")!=tid:
                continue
            if m=="mcpServer/startupStatus/updated" and p.get("status")=="ready" and p.get("name")=="court":
                ready=self.ready=True
            if m=="item/completed" and p["item"]["type"]=="mcpToolCall":
                it=p["item"]
                require(p["turnId"]==turn and it["server"]=="court" and it["status"]=="completed" and
                        it["tool"] in READS|LOCKS|WRITES,"foreign or failed tool result")
                observed.append(dict(client_call_id=it["id"],tool=it["tool"],duration_ms=it["durationMs"],
                                     arguments=digest(it["arguments"]),result=digest(it["result"]["content"])))
                # In the official app-server item/completed event, id is
                # the MCP call ID. Only a matching receipt can end transfer.
                index=len(observed)-1
                require(index<len(window.rpc) and all(observed[index][k]==window.rpc[index][k]
                        for k in ("client_call_id","tool","arguments")),"unbound MCP delivery")
                window.clock.tool_delivered(observed[index]["client_call_id"])
                if it["tool"] in WRITES:
                    require(window.ack is not None,"tool success without a commit")
                    # Completion closes this slot. No follow-up inference or extra action is permitted.
                    require(window.received.wait(4),"client has not recorded the receipt")
                    self.seq+=1
                    self.send(dict(method="turn/interrupt",id=self.seq,params=dict(threadId=tid,turnId=turn)))
                    interrupted=True
                    self.deadline=time.monotonic()+8
            if m=="turn/completed" and p["turn"]["id"]==turn:
                break
            if m=="error" and not p.get("willRetry") and not window.complete.is_set():
                raise Stop("agent_client_delivery_failed")
        self.journal.save(tid,"delivered/"+window.ident)
        window.released.set()
        self.relay.active=self.endpoint.active=None
        self.active_slot=None
        if window.failure:
            raise window.failure
        require(ready and window.ack and len(observed)==len(window.rpc) and
                all(all(a[k]==b[k] for k in ("client_call_id","tool","arguments"))
                    for a,b in zip(observed,window.rpc,strict=True)),"unbound tool chain")
        return dict(client_pid=self.process.pid,resumed=bool(self.resume) and self.calls==1,thread=tid,turn=turn,tools=observed,discovery=ready,
                    startup_s=self.startup_s if self.calls==1 else 0,external_commands=0,
                    elapsed_s=time.monotonic()-begin,closed_after_submit=interrupted,handoff=window.handoff)

    def close(self):
        child=self.process
        if child is not None:
            try:
                if child.stdin:
                    child.stdin.close()
                child.wait(2)
            except (OSError,subprocess.TimeoutExpired):
                if child.poll() is None:
                    if self.group_owner:os.killpg(child.pid,signal.SIGTERM)
                    else:child.terminate()
                    try:child.wait(2)
                    except subprocess.TimeoutExpired:
                        if self.group_owner:os.killpg(child.pid,signal.SIGKILL)
                        else:child.kill()
                        child.wait(timeout=4)
            if child.stdout:child.stdout.close()
            self.process=None
        for x in (self.guest,self.stderr,self.endpoint,self.relay):
            if x:x.close()
        if self.disposable:
            self.disposable.cleanup()
            self.disposable=None

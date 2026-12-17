"""Official exec frontend. The CLI owns its conversation and all MCP choices.

Only one isolated CLI thread may exist per hearing. A subsequent opportunity
uses exec resume with that exact thread. No fallback or paid acknowledgement.
"""
from __future__ import annotations

from pathlib import Path
import queue
import re
import signal
import subprocess
import threading
import time

from courtkit.util import canonical,digest,file_sha,require
from .agent_api import view
from .agent_codex import Codex
from .mcp_server import READS,LOCKS,WRITES
from .models import Stop


def start_client(window, launch):
    """Retry a failed OS spawn only. A child that received input is never relaunched here."""
    from .dc5_runtime import checkpoint
    from .dc5_diagnostics import fields,eligible
    clock=window.clock
    errors=clock.client_start_errors
    while True:
        checkpoint()
        clock.check()
        start=clock.now()
        try:return launch()
        except OSError as exc:
            elapsed=max(0,clock.now()-start)
            info=fields(exc)
            errors.append(dict(stage="client_start",elapsed_ns=elapsed,**info))
            # No prompt was delivered. A redelivery, existing receipt or an
            # already-open window is never a fresh startup opportunity.
            if (not eligible("client_start",info["reason"]) or len(errors)>=4
                    or clock.start is not None or clock.requests or clock.transports
                    or window.rpc or window.upstream or window.ack or window.complete.is_set()):
                raise Stop("client_start_failed") from None
            clock.before_delivery+=elapsed
            clock.backoff(.2*2**(len(errors)-1))


def observed_tool(window,item,index):
    """exec's local item number is distinct from the provider's tool call ID.

    Bind by order and verify the exact RPC, arguments and returned packet.
    The provider call ID is independently committed by Window.offer/request.
    """
    require(index<len(window.rpc) and item["server"]=="court" and item["status"]=="completed"
            and item["tool"] in READS|LOCKS|WRITES and not item.get("error"),"unexpected exec tool")
    rpc=window.rpc[index]
    content=item["result"]["content"]
    require(item["tool"]==rpc["tool"] and digest(item["arguments"])==rpc["arguments"]
            and digest(dict(content=content,isError=False))==rpc["result"],"unbound exec tool event")
    return dict(exec_item_id=item["id"],client_call_id=rpc["client_call_id"],tool=item["tool"],
                arguments=rpc["arguments"],result=digest(content))


class Exec(Codex):
    def turn(self,window):
        require(self.process is None and self.relay.active is None and self.endpoint.active is None,
                "concurrent exec opportunity")
        require(file_sha(Path(self.profile["binary"]))==self.profile["binary_sha256"],
                "changed exec binary")
        self.calls+=1
        previous=self.tid
        argv=self.exec_argv+["exec","--json","--skip-git-repo-check","--sandbox","read-only",
                             "--color","never","--cd",str(self.room),"--model",self.provider.route.model]
        if previous:
            require(re.fullmatch("[0-9a-f-]{36}",previous),"invalid exec thread")
            argv+=["resume",previous]
        # The prompt is never a process argument. All settings are in the private
        # generated profile. A second client cannot inspect this room or its files.
        body=canonical(view(window.id,window.job)).encode()
        self.pending=queue.Queue()
        self.active_slot=self.endpoint.active=self.relay.active=window
        from .realtime import CLIENT_WALL
        self.deadline=time.monotonic()+CLIENT_WALL
        from .dc5_runtime import checkpoint
        checkpoint()
        try:
            self.process=child=start_client(window,lambda:subprocess.Popen(argv+["-"],env=self.exec_env,
                cwd=self.room,close_fds=True,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=self.stderr,
                start_new_session=self.group_owner))
        except BaseException:
            self.active_slot=self.endpoint.active=self.relay.active=None
            raise
        self.pump=threading.Thread(target=self.listen,daemon=True)
        self.pump.start()
        begin=time.monotonic()
        observed=[]
        thread=None
        started=None
        try:
            child.stdin.write(body)
            child.stdin.close()
            window.clock.deliver(client=True)
            while True:
                event=self.event()
                kind=event["type"]
                if kind=="thread.started":
                    tid=event["thread_id"]
                    require(thread is None and re.fullmatch("[0-9a-f-]{36}",tid) and
                            (not previous or tid==previous),"different exec thread")
                    self.tid=thread=tid
                    window.before_ack=lambda:self.journal.before_commit(tid,window)
                elif kind=="turn.started":
                    require(thread and started is None,"unexpected exec start")
                    started=time.monotonic()
                elif kind=="item.completed" and event["item"]["type"]=="mcp_tool_call":
                    require(started is not None,"tool before exec turn")
                    tool=observed_tool(window,event["item"],len(observed))
                    require(all(e["exec_item_id"]!=tool["exec_item_id"] for e in observed),
                            "repeated exec item")
                    observed.append(tool)
                    window.clock.tool_delivered(tool["client_call_id"])
                    if tool["tool"] in WRITES:
                        require(window.ack and window.complete.is_set() and len(observed)==len(window.rpc),
                                "no committed submission")
                        # The local gate sees the CLI's receipt, never forwards
                        # this post-submit follow-up, and waits while exec exits.
                        require(window.received.wait(4) and window.handoff,"missing exec receipt")
                        child.send_signal(signal.SIGINT)
                        code=child.wait(timeout=4)
                        self.journal.save(thread,"delivered/"+window.ident)
                        return dict(client_pid=child.pid,resumed=bool(previous),thread=thread,
                            tools=observed,discovery=True,external_commands=0,
                            startup_s=started-begin,elapsed_s=time.monotonic()-begin,
                            closed_after_submit=True,handoff=window.handoff,
                            frontend="exec",post_submit_interrupt=True,exit_code=code)
                elif kind in ("error","turn.failed","turn.completed"):
                    if window.failure:
                        raise window.failure
                    raise Stop("exec_ended_without_mcp_submission")
        finally:
            window.released.set()
            self.active_slot=self.endpoint.active=self.relay.active=None
            if child.poll() is None:
                child.terminate()
                try:child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait(timeout=3)
            self.pump.join(2)
            if not child.stdin.closed:child.stdin.close()
            child.stdout.close()
            self.process=None

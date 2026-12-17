"""Client-owned summaries, scoped to a pinned run. Only authenticated no-tool traffic is reusable."""
from __future__ import annotations

import base64
import zlib
from courtkit.util import digest,loads,require,sha
from .models import Stop
from .native_context import COMPACT_REQUEST,summary

PREFIX="memory/v1/"


def authorized(desc,packet,token):
    req=packet["request"]
    return (desc.get("transport")=="native-mcp" and desc["role"]=="R_DEFENSE"
            and packet["token"]==token and bool(token) and packet["context"]["compaction"] is True
            and req["tools"]==[] and bool(req["input"]) and req["input"][-1]==COMPACT_REQUEST)


def stable_client(body):
    # Preserve thread, role, window, prompt-cache key, permissions and every
    # content-addressed item. Only these observed ephemeral identifiers vary.
    if body is None:
        return None
    metadata=dict(body.get("client_metadata",{}))
    for k in ("turn_id","root_turn_id","x-codex-installation-id"):
        metadata.pop(k,None)
    name="x-codex-turn-metadata"
    if name in metadata:
        try:
            fields=loads(metadata[name])
        except (TypeError,ValueError,RecursionError):
            fields=None
        if type(fields) is dict:
            metadata[name]={k:v for k,v in fields.items() if k not in
                            {"turn_id","root_turn_id","turn_started_at_unix_ms","installation_id"}}
            # On app-server restart only the initialization label changes.
            # Never collapse an absent/unrecognized label, fork or changed thread.
            thread=metadata.get("thread_id")
            if (thread and thread==fields.get("thread_id")==body.get("prompt_cache_key")
                    and fields.get("history_initialization") in ("new","cold_resume")):
                metadata[name]["history_initialization"]="new"
    return dict(body,client_metadata=metadata)


def key(desc,packet):
    require(authorized(desc,packet,packet["token"]),"non-summary cache request")
    client=packet.get("client_body")
    if client is not None:
        require(client["tools"]==[] and client["input"][-1]==COMPACT_REQUEST,"non-summary wire payload")
    scope={k:desc[k] for k in ("plan","run","case","agent","settings","role","model","route","kind")}
    return digest([PREFIX,scope,packet["request"],stable_client(client)])


def remember(context,desc,entry):
    """Rebuilt in chronological order from the final result ZIP, without a DB."""
    pin=key(desc,entry)
    answer=entry["response"]
    require(answer.get("id") and answer.get("status")=="completed" and not answer.get("error"),
            "unconfirmed compression")
    text=summary(answer)
    turn=int(desc["slot"].split("/")[1])
    source=context.compressions.get(pin)
    stamp=dict(token=entry["token"],turn=turn,body=entry["raw_sha256"],response=digest(answer))
    if "reused_compaction" in entry:
        require(source and entry["attempts"]==[] and source["token"]==entry["reused_compaction"]
                and source["token"]!=entry["token"] and source["turn"]<turn
                and source["body"]==stamp["body"] and source["response"]==stamp["response"],
                "foreign or out-of-order summary reuse")
    else:
        require(entry["attempts"] and (source is None or source==stamp),"repeated compression inference")
        context.compressions[pin]=stamp
    context.memories.add(text)
    return pin


def hydrate(context,db,run):
    """Only prior complete, bound service summaries can seed a restarted client."""
    for slot,pin,packed in db.all("SELECT slot,pin,value FROM publications WHERE run=? AND slot LIKE ?",run,PREFIX+"%"):
        ref=loads(zlib.decompress(packed))
        require(digest(ref)==pin,"changed summary reference")
        owner=db.one("SELECT descriptor FROM calls WHERE run=? AND id=?",run,ref["id"])
        desc=loads(owner[0])
        require(digest(desc)==ref["id"] and desc["run"]==run,"rebound summary owner")
        row=db.one("SELECT pin,value FROM publications WHERE run=? AND slot=?",run,"native/"+ref["token"]+"/received")
        entry=loads(zlib.decompress(row[1]))
        seed=[ref["id"],ref["index"],digest(entry["request"])]
        if "client_body" in entry:
            seed.append(entry["client_sha256"])
        require(row[0]==digest(entry) and "reused_compaction" not in entry
                and entry["token"]==ref["token"]==digest(seed) and slot==PREFIX+remember(context,desc,entry),
                "unverified summary source")


def load_response(db,run,source,frame):
    prefix="native/"+source["token"]
    body=base64.b64decode(db.result(run,prefix+"/body"),validate=True)
    require(sha(body)==source["raw_sha256"] and loads(body)==source["response"],"summary changed")
    if frame:
        from .codex_wire import from_sse
        stream=db.result(run,prefix+"/stream").encode("utf-8")
        final=source["attempts"][-1]
        require(sha(stream)==final["sse_sha256"] and from_sse(stream)==body,"changed original summary stream")
        frame.stream=stream


def reuse(context,db,desc,intent,frame):
    pin=key(desc,intent)
    prior=context.compressions.get(pin)
    if prior is None:
        return None
    if prior["turn"]>=int(desc["slot"].split("/")[1]):
        raise Stop("native_compression_no_progress",intent["token"])
    prefix="native/"+prior["token"]
    run=desc["run"]
    source=db.result(run,prefix+"/received")
    require(source and key(desc,source)==pin and source["token"]==prior["token"]
            and "reused_compaction" not in source,"unbound original summary")
    load_response(db,run,source,frame)
    record=dict(intent,response=source["response"],attempts=[],raw_sha256=source["raw_sha256"],
                reused_compaction=prior["token"])
    remember(context,desc,record)
    return record


def verify_transfers(entries,metrics):
    """No exclusions for an action, a cache hit, or an unverified clock."""
    expected=[]
    for e in entries:
        if "reused_compaction" in e:
            require(e["context"]["compaction"] and e["attempts"]==[],"cached attorney action")
        if e["context"]["compaction"]:
            expected.extend([e["token"]]*len(e["attempts"]))
    measured=[t["compression_token"] for t in metrics["timing"]["transfers"] if t.get("compression_token")]
    require(metrics.get("summary_redeliveries",0)==sum("redelivery" in e for e in entries),
            "unbound summary redelivery")
    require(measured==expected and metrics.get("reused_compressions",0)==
            sum("reused_compaction" in e for e in entries),"unbound maintenance transfers")
# At most one local redelivery if the CLI or its process owner disappears
# after a confirmed leading summary, before any subsequent request or MCP action.
RECOVERABLE={"agent_client_exit","agent_client_delivery_failed","agent_relay_connection_lost",
             "exec_ended_without_mcp_submission","BrokenPipeError","ConnectionResetError"}


def checkpoint(db,session,record):
    if session.upstream or session.rpc or "reused_compaction" in record:
        return
    d=session.clock.desc
    require(session.ident==digest(d),"different maintenance owner")
    db.publish(d["run"],"maintenance/"+session.ident+"/ready",
               dict(key=key(d,record),token=record["token"],receipt=digest(record),
                    clock=session.clock.snapshot()))


def resumable(db,desc):
    prefix="maintenance/"+digest(desc)
    run=desc["run"]
    snap=db.result(run,prefix+"/ready")
    if (not snap or db.result(run,prefix+"/claimed") or db.result(run,prefix+"/continued")
            or snap["clock"]["state"]!="open" or snap["clock"]["opportunity"]!=digest(desc)):
        return None
    state=db.one("select status from attempts where id=? and n=1",digest(desc))
    if not state or state[0]!="inflight":
        return None
    source=db.result(run,"native/"+snap["token"]+"/received")
    require(source and digest(source)==snap["receipt"] and key(desc,source)==snap["key"]
            and "reused_compaction" not in source,"maintenance checkpoint mismatch")
    verify_transfers([source],dict(timing=snap["clock"]))
    return snap


def restored(context,db,session,intent,frame):
    snap=session.restore_summary
    desc=session.clock.desc
    pin=key(desc,intent)
    if pin!=snap["key"]:
        raise Stop("native_compression_recovery_scope",session.ident)
    source=db.result(desc["run"],"native/"+snap["token"]+"/received")
    require(source and source["token"]==snap["token"] and digest(source)==snap["receipt"]
            and context.compressions[pin]["token"]==source["token"],"summary redelivery changed")
    load_response(db,desc["run"],source,frame)
    original=db.result(desc["run"],"native/"+snap["token"]+"/intent")
    require(original and all(source[k]==v for k,v in original.items()),"different maintenance request")
    session.clock.requests.append(original)
    return dict(source,redelivery=intent)


def verify_redelivery(desc,entry,index):
    if "redelivery" not in entry:
        return
    other=entry["redelivery"]
    anchor=[digest(desc),0,digest(other["request"])]
    if "client_body" in other:
        anchor.append(other["client_sha256"])
    require(index==0 and "reused_compaction" not in entry and entry["response"]["status"]=="completed"
            and key(desc,other)==key(desc,entry) and other["token"]==digest(anchor)
            and other["context"]==entry["context"],"mismatched summary redelivery")

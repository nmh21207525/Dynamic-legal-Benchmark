"""Advisory status, never a basis for killing a process or adopting a response."""
from __future__ import annotations

from contextlib import closing
import fcntl
import sqlite3
import time

from courtkit.util import loads


def held(path):
    if path.is_symlink() or not path.is_file():
        return None
    try:
        with path.open("rb") as f:
            try:
                fcntl.flock(f,fcntl.LOCK_SH|fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            fcntl.flock(f,fcntl.LOCK_UN)
            return False
    except OSError:
        return None


def margins(path):
    if path.is_symlink() or not path.is_file():
        return None
    try:
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.15)) as db:
            report={"attempts":0,"adopted":0,"inflight":0,"lanes":{}}
            # No message bodies, headers, private contents, or prices are selected.
            for run,lane,phase,accepted,raw in db.execute("""
                SELECT c.run,json_extract(c.descriptor,'$.route'),a.status,b.id IS NOT NULL,a.metrics
                FROM attempts a JOIN calls c ON c.id=a.id
                LEFT JOIN accepted b ON b.id=a.id AND a.n=b.n ORDER BY a.rowid"""):
                report["attempts"]+=1
                report["adopted"]+=accepted
                report["inflight"]+=int(phase=="inflight")
                metrics=loads(raw)
                if "capacity" not in metrics:
                    continue
                cap=metrics["capacity"]
                selected=report["lanes"].setdefault(run+"/"+lane,{"minima":{}})
                values={k:cap[k] for k in ("remaining_bytes","remaining_tokens","remaining_context")}
                values["remaining_context"]-=metrics.get("over_nominal_reply",0)
                if "captured_bytes" in metrics and "max_response_bytes" in cap:
                    values["remaining_response_bytes"]=cap["max_response_bytes"]-metrics["captured_bytes"]
                used=(metrics.get("usage",{}).get("output") if phase=="received" else
                      metrics.get("partial_usage",{}).get("completion_tokens"))
                if used is not None:
                    values["remaining_output"]=cap["reserved_output"]-used
                    selected["peak_output"]=max(selected.get("peak_output",0),used)
                if phase=="truncated_completion":
                    selected["truncations"]=selected.get("truncations",0)+1
                selected.update(last=values,method=cap["method"],last_attempt=phase)
                for k,v in values.items():
                    selected["minima"][k]=min(selected["minima"].get(k,v),v)
        return report
    except (sqlite3.Error,ValueError,KeyError,TypeError,OSError):
        return {"unavailable":True}


def activity(home,state):
    locks={name:held(home/(name+".lock")) for name in ("supervisor","coordinator")}
    supervisor=state.get("supervisor",{})
    stamp=supervisor.get("heartbeat")
    now=time.time()
    latest=max((row["updated"] for row in state["runs"]),default=None)
    last=supervisor.get("state")
    if any(locks.values()):
        flag="running"
    elif last in ("running","recovering","interrupted") and locks["supervisor"] is False and locks["coordinator"] is False:
        flag="interrupted"
    elif last in ("partial","verified","coordinator_failed"):
        flag=last
    else:
        flag="unknown"
    return dict(observed=now,state=flag,locks=locks,
            supervisor_age_s=max(0,now-stamp) if stamp else None,
            last_status_age_s=max(0,now-latest) if latest else None,
            ledger=margins(home/"ledger.db"))

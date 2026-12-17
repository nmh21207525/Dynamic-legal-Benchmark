"""Re-run the sealed decision stream in a network-denied child, without scoring.

The verifier never imports code from a result ZIP. It rebuilds the role views
from a trusted, locked case and compares all jobs and resulting native records.
"""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT=Path(__file__).resolve().parents[1]
if __name__=="__main__":
    sys.path.insert(0,str(ROOT))

from courtkit.util import read, atomic, digest, file_sha, require, loads, canonical


def verify_actions(room,plan,terminal,inputs=None):
    from benchmark32.hearing import clone
    run=terminal["run"]
    from benchmark32.identity import owner
    require(owner(plan,run)[0]=="004","wrong trial")
    with tempfile.TemporaryDirectory(dir=room.parent) as temp:
        isolated=Path(temp)/"isolated"
        info=clone((inputs or ROOT/"cases")/"004",isolated,"004")
        require(digest(info)==plan["inputs"]["004"] and info["source_set"]==terminal["source"],
                "wrong replay input")
        with (isolated/"exchanges.jsonl").open("xb") as fp:
            for n in range(terminal["calls"]["actions"]):
                record=read(room/"exchanges"/"turn"/(str(n)+".json"))
                desc=record["descriptor"]
                slot="turn/"+str(n)
                if "standby_after" in record:
                    first=record["standby_after"]
                    require(first["descriptor"]==dict(desc,slot=slot) and first["response"] is None
                            and first["proof"]["disposition"]=="standby" and
                            first["request"]==record["request"],"invalid reserve opportunity")
                    slot="reserve/"+str(n)
                require(desc["slot"]==slot and desc["plan"]==digest(plan),"foreign turn")
                item=[desc["job"],record["proof"]["id"],record["proof"]["reply"],record["response"],record["proof"].get("disposition")]
                fp.write(canonical(item).encode()+b"\n")
        args=[sys.executable,"-I","-B","-S",str(Path(__file__).resolve()),
              "batch" if plan["schedule"] in ("parallel","seats") else "single",run]
        # No inherited environment or service handles, even for an ARK archive.
        proc=subprocess.run(args,stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,cwd=isolated,timeout=600,
                            env=dict(HOME=str(isolated/"home"),TMPDIR=str(isolated/"tmp"),
                                     PATH="/usr/bin:/bin",LANG="C.UTF-8"))
        require(proc.returncode==0, "isolated replay diverged from role receipts")
        result=read(isolated/"rechecked.json")
        require(result["events"]==terminal["events"] and result["state"]==terminal["state"] and
                result["terminal"]==terminal["terminal"] and result["chain"]==terminal["calls"]["chain"]
                and result["count"]==terminal["calls"]["actions"],"state diverged on receipt replay")
        return result


class Recorded:
    def __init__(self,fp,batch,run):
        self.run=run
        self.records=[]
        self.fp=fp
        self.batch=batch

    def send(self,jobs):
        values=[]
        for job in jobs:
            row=loads(self.fp.readline())
            require(len(row)==5 and digest(job)==row[0] and digest(row[3])==row[2],
                    "wrong role, prompt, eligible sources, visible history or reply")
            self.records.append(row[:3])
            from benchmark32.boundary import NO_RESPONSE
            values.append(NO_RESPONSE if row[4] else row[3])
        return values


def replay():
    from courtkit.guard import guard
    root=Path.cwd()
    blocked=guard(root,ROOT)
    case=root/read(root/"INPUT.json")["folder"]
    sys.path.insert(0,str(case))
    from pilot004.agents import conduct
    run=sys.argv[2]
    import re
    require(run in ("004-GPT","004-Seed") or re.fullmatch("h[0-9a-f]{32}",run),"invalid replay room")
    scene=case/"runs"/run
    os.environ.update(LEGAL_RUN_DIR=str(scene),COURT_CASE_ID="004",COURT_RUNTIME_STATE=str(root/"runtime_state"))
    with (root/"exchanges.jsonl").open("rb") as f:
        channel=Recorded(f,sys.argv[1]=="batch",run)
        result=conduct(channel,case,scene)
        require(not f.read(1) and not blocked,"unused receipts or disallowed activity")
    state=read(scene/"state.json")
    atomic(root/"rechecked.json",dict(events=file_sha(scene/"author_events.jsonl"),
        state=file_sha(scene/"state.json"),terminal=result,count=len(channel.records),
        chain=digest(channel.records),selections=len(state.get("source_selections",[])),
        prosecutor_windows=len(state.get("prosecution_windows",[])),defense_windows=len(state.get("windows",[])),
        ballots=len(state["flags"].get("jury_votes",[])),model_calls=0,script_recalculations=0))


if __name__=="__main__":
    replay()

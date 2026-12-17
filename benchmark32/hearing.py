"""Native process boundary with ordered adoption and identity-checked replay."""
from __future__ import annotations
from .identity import owner,graders,lanes

from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import subprocess
import sys
import time
import uuid

from courtkit.util import read, loads, canonical, sha, file_sha, digest, require, atomic
from courtkit.bundle import materialize, key
from . import PROTOCOL, JURY
from .boundary import BOUNDARY, check_job
from .framing import read_packet,write_packet
from .models import Stop

KIT = Path(__file__).resolve().parent


def verify_input(directory,c):
    record = read(directory/"INPUT.json")
    require(record["case"]==c and digest(record["files"])==record["source_set"],"source set differs")
    for rel,h in record["files"].items():
        key(rel)
        p = directory/rel
        require(p.resolve().is_relative_to(directory.resolve()) and not p.is_symlink() and file_sha(p)==h,
                "case file drift "+rel)
    return record


def clone(source,folder,c):
    info = verify_input(source,c)
    materialize(folder,{k:(source/k).read_bytes() for k in [*info["files"],"INPUT.json"]})
    for sub in ("home","tmp"):
        (folder/sub).mkdir(mode=0o700)
    return info


def safe_jobs(c,frame,cursor):
    require(set(frame)=={"protocol","seq","jobs"} and frame["protocol"]==PROTOCOL and
            frame["seq"]==cursor and 0<len(frame["jobs"])<=32,"native sequence mismatch")
    jobs = frame["jobs"]
    for job in jobs:
        require(set(job)=={"role","stage","tag","context","schema","instructions","feedback","projection"}
                and job["role"]!="SCORER" and job["projection"]["version"]==BOUNDARY and
                job["projection"]["after"]==digest(job["context"]),"unsafe role payload")
        check_job(job,c)
    if len(jobs)>1:
        from .seats import safety
        safety(c,jobs)
    return jobs


def process(gateway,source,room,run,*,batch=True,replay=False,observe=None):
    c,_ = owner(gateway.db.plan,run)
    info = clone(source,room,c)
    plan = gateway.db.plan
    require(plan["inputs"][c]==digest(info),"case version differs from plan")
    from .clearance import native_scope,gate
    scope=native_scope(c,run,info,plan["kind"])
    if scope:
        gate(gateway.pool.routing,plan,c)
    command = [sys.executable,"-I","-S","-B",str(KIT/"worker.py"),c,run,plan["kind"],"batch" if batch else "single"]
    env = dict(PATH="/usr/bin:/bin",LANG="en_US.UTF-8",HOME=str(room/"home"),TMPDIR=str(room/"tmp"))
    transcript = []
    with (room/"restricted.log").open("xb") as log,ThreadPoolExecutor(16) as group:
        with subprocess.Popen(command,cwd=room,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                              stderr=log) as child:
            atomic(room/"worker.json",dict(run=run,pid=child.pid,started=time.time()))
            try:
                if scope:
                    child.stdin.write((canonical(scope)+"\n").encode())
                    child.stdin.flush()
                while True:
                    line=read_packet(child.stdout)
                    if not line:
                        break
                    frame = loads(line)
                    cursor = len(transcript)
                    jobs = safe_jobs(c,frame,cursor)
                    def call(pair):
                        n,job = pair
                        value,proof = gateway.call(run,"turn/"+str(n),job,replay=replay)
                        return dict(value=value,proof=proof)
                    if not replay:
                        from .unit_guard import safe_boundary
                        safe_boundary()
                    order = list(enumerate(jobs,cursor))
                    replies = list(group.map(call,order)) if len(jobs)>1 else [call(order[0])]
                    for job,r in zip(jobs,replies,strict=True):
                        transcript.append([digest(job),r["proof"]["id"],r["proof"]["reply"]])
                    if observe:
                        observe(child,frame,replies)
                    reply=canonical(dict(seq=cursor,request=sha(memoryview(line)[:-1]),answers=replies))
                    write_packet(child.stdin,(reply+"\n").encode())
            finally:
                child.stdin.close()
                try:
                    child.wait(timeout=60)
                except subprocess.TimeoutExpired:
                    child.terminate()
                    child.wait(timeout=10)
            if child.returncode==34:
                notice=read(room/info["folder"]/"runs"/run/"unresolved-procedure.json")
                require(notice["reason"] in {"native_gate_closed_after_unanswered_question",
                        "mandatory_election_unresolved"} and notice["status"]=="environment_failure"
                        and notice["scored"] is False and notice["case"]==c and notice["run"]==run
                        and notice["records"]==transcript and any(row[1:]==[notice["receipt"],digest(None)]
                        for row in transcript),"unbound procedural stop")
                raise Stop(notice["reason"],notice["receipt"])
            if child.returncode:
                raise Stop("native_worker_exit_"+str(child.returncode),run)
    result = read(room/"terminal.json")
    require(result["case"]==c and result["run"]==run and result["kind"]==plan["kind"] and
            result["calls"]["actions"]==len(transcript) and result["calls"]["chain"]==digest(transcript) and
            result["source"]==info["source_set"],"native call chain mismatch")
    slots = gateway.db.all("SELECT slot FROM calls WHERE run=? AND slot LIKE 'turn/%'",run)
    require(len(slots)==len(transcript),"unconsumed earlier action")
    return result


def native_files(room,terminal):
    trial = room/terminal["folder"]/"runs"/terminal["run"]
    verify = {"author_events.jsonl":terminal["events"],terminal["state_name"]:terminal["state"]}
    for name,h in verify.items():
        require(not (trial/name).is_symlink() and file_sha(trial/name)==h,"native trajectory changed")
    require(digest(read(room/"objective.json"))==terminal["objective"],"script data changed")
    return trial

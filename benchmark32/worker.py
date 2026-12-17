"""One interpreter and private copy per hearing. No service credentials or sockets."""
from __future__ import annotations

from pathlib import Path
import os
import re
import sys
import traceback

KIT = Path(__file__).resolve().parent
sys.path.insert(0,str(KIT.parent))
from courtkit.guard import guard
from courtkit.util import read,require,loads,atomic,digest,file_sha,canonical
from benchmark32 import CASES, LOCAL, LIVE, EARLY, FIXED
from benchmark32.boundary import Channel, Halt
from benchmark32.rubrics import freeze
from benchmark32.omissions import MissingPrerequisite


def run004(channel,case,run):
    sys.path.insert(0,str(case))
    from pilot004.agents import conduct
    return conduct(channel,case,run)


def court(channel,case,run,kind):
    c = channel.c
    if c=="004":
        return run004(channel,case,run)
    if c=="003":
        from benchmark32.moore import run003
        return run003(channel,case,run,kind)
    if c in FIXED:
        from benchmark32.fixed import hearing
    else:
        from benchmark32.shared import hearing
    return hearing(channel,case,run,kind)


def finalize_inputs(channel,run,state,terminal):
    import importlib
    c = channel.c
    path = "engine.output_exports" if c in FIXED else f"engine.case{c}.output_exports"
    export = importlib.import_module(path)
    export.finalize_jury_record(run,state,mock=False)
    record = read(run/"jury_record.json")
    if terminal["status"]=="agent_failure":
        require(not channel.ballots and not record.get("juror_inputs"),"unexpected ballots after failure")
        return
    if state["flags"].get("termination_reason")=="judgment_of_acquittal":
        require(not channel.ballots and not record.get("juror_inputs"),"unexpected ballots after court order")
        return
    expected = state["flags"].get("expected_jury_size",6)
    require(record["status"]=="complete" and len(record["juror_inputs"])==len(channel.ballots)==expected,
            "incomplete jury delivery")
    receipts = {}
    for item in record["juror_inputs"]:
        seat = item["juror"]
        role = seat if isinstance(seat,str) else f"R_JUROR_{seat}"
        view,reply,receipt = channel.ballots[role]
        packet = item["context"]
        if "model_input" in packet:
            packet = packet["model_input"]
            vote = {}
            for count,result in reply.items():
                value = dict(result)
                value["findings"] = dict(zip(value.pop("finding_keys"),value.pop("finding_values"),strict=True))
                vote[count] = value
        else:
            vote = dict(reply,juror=seat)
        require(view==digest(packet) and role not in receipts and vote==item["vote"],"unbound juror response")
        receipts[role] = receipt
    terminal["jury_receipts"] = receipts


def execute(c,run_id,kind,batch):
    root = Path.cwd()
    denied = guard(root,KIT.parent)
    require(c in CASES and (run_id in (c+"-GPT",c+"-Seed") or re.fullmatch("h[0-9a-f]{32}",run_id)) and kind in (LOCAL,LIVE),"unknown worker")
    info = read(root/"INPUT.json")
    from benchmark32.clearance import native_scope,DENIAL
    scope=native_scope(c,run_id,info,kind)
    if scope:
        line=sys.stdin.buffer.readline(1024)
        require(line==(canonical(scope)+"\n").encode(),DENIAL)
    require(info["case"]==c and digest(info["files"])==info["source_set"],"wrong native room")
    case = root/info["folder"]
    run = case/"runs"/run_id
    require(not run.exists(),"fresh native attempt required")
    os.environ.update(LEGAL_RUN_DIR=str(run),COURT_CASE_ID=c,COURT_RUNTIME_STATE=str(root/"runtime_state"))
    channel = Channel(c,case,run_id,batch=batch=="batch")
    terminal = court(channel,case,run,kind)
    require(terminal["status"] in ("completed","agent_failure") and terminal["journal_ok"],
            "unverified native procedure")
    events = run/"author_events.jsonl"
    state = run/("engine_state.json" if c=="003" else "state.json")
    if c in FIXED+("015","016","041","042"):
        finalize_inputs(channel,run,read(state),terminal)
    event_rows = [loads(line) for line in events.read_bytes().splitlines() if line.strip()]
    receipt = channel.summary()
    require(len(event_rows)>0 and receipt["actions"]>0,"empty native hearing")
    contract = freeze(c,root,case)
    from benchmark32.objective import evaluate
    from benchmark32.outcomes import binding
    final = read(state)
    proof = binding(c,final,event_rows,terminal,channel.elections)
    objective = evaluate(c,root,case,run,event_rows,final,terminal,contract,kind)
    objective["outcome_binding"] = proof
    atomic(root/"objective.json",objective)
    require(not denied, "native isolation violation")
    result = dict(case=c,run=run_id,kind=kind,source=info["source_set"],terminal=terminal,
                  event_count=len(event_rows),events=file_sha(events),state=file_sha(state),
                  objective=digest(objective),contract=contract["sha256"],calls=receipt,
                  state_name=state.name,folder=info["folder"],role_isolation=True)
    atomic(root/"terminal.json",result)


if __name__=="__main__":
    try:
        execute(*sys.argv[1:])
    except MissingPrerequisite:
        raise SystemExit(34)
    except BaseException as error:
        traceback.print_exc(file=sys.stderr)
        raise SystemExit(2)

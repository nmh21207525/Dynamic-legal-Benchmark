"""Variable-size preregistered trials. study never appends to an existing experiment."""
from __future__ import annotations

import argparse
import tempfile
from pathlib import Path
from courtkit.util import canonical,digest,read,require,file_sha,atomic
from . import LIVE,LOCAL
from .config import ROOT,verify_lock,experiment
from .identity import EDITION
from .lab import FAULTS
from .study_plan import compile_study,check,Limits
from .study_archive import open_hearing,verify
from .supervise import launch,monitor

COMMANDS=("recalculate","study","study-plan","study-resume","study-status","regrade","replay",
          "_study_coordinator","_study_supervisor","_study_unit")
def parse(args):
    action=args[0]
    p=argparse.ArgumentParser(prog="bench.sh "+action,allow_abbrev=False)
    p.add_argument("--inputs",type=Path,default=ROOT/"cases")
    if action=="replay":
        p.add_argument("archive",type=Path)
        p.add_argument("--sha256")
        p.add_argument("--hearing",action="store_true")
        return p.parse_args(args[1:])
    p.add_argument("--experiment",required=True)
    p.add_argument("--output",type=Path,default=ROOT/"studies")
    if action=="recalculate":
        p.add_argument("--source",type=Path,required=True)
        p.add_argument("--sha256",required=True)
        p.add_argument("--script",action="append",default=[],help="仅重算指定脚本项，可多次指定。不指定时仅重核合分。")
        return p.parse_args(args[1:])
    p.add_argument("--formal",action="store_true")
    p.add_argument("--approval",type=Path)
    p.add_argument("--confirm")
    p.add_argument("--background",action="store_true")
    if action in ("study","study-plan","regrade"):
        p.add_argument("--cases",help="单案、逗号分隔、A、B、all 或 installed")
        p.add_argument("--system",action="append",help="被测系统名，可接冒号和次数，可重复指定")
        p.add_argument("--grader",action="append",help="独立评分器名，可接冒号和次数，可重复指定")
        p.add_argument("--parallel",type=int,default=4)
        p.add_argument("--clients",type=Path)
        p.add_argument("--models",type=Path)
        p.add_argument("--latency-ms",type=int,default=0)
        p.add_argument("--fault",choices=FAULTS+("client-exit",))
        p.add_argument("--fault-case")
        p.add_argument("--offline-api",choices=("chat","responses","mixed"))
        p.add_argument("--source",type=Path,required=action=="regrade")
        p.add_argument("--sha256")
    if action=="_study_unit":
        from .unit_guard import CAUSES
        p.add_argument("--owner",type=int,required=True)
        p.add_argument("--child-run",required=True)
        p.add_argument("--halt",choices=CAUSES)
    if action.startswith("_"):
        p.add_argument("--inherited",type=int)
        p.add_argument("--pin",required=True)
    return p.parse_args(args[1:])

def dispatch(args):
    action=args[0]
    o=parse(args)
    inputs=o.inputs.resolve()
    lock=verify_lock()
    if action=="recalculate":
        from .recalculate import derive
        report=derive(o,inputs,lock)
        print(canonical(report))
        return 0 if report["status"]=="verified" else 3
    if action=="replay":
        pin=o.sha256
        if o.hearing:
            with tempfile.TemporaryDirectory() as stage:
                _,_,info=open_hearing(o.archive,pin,Path(stage)/"read",lock,inputs)
        else:
            info=verify(o.archive,pin,lock,inputs)
        print(canonical(dict(stage=info["metadata"]["stage"],study=EDITION,kind=info["kind"],
              sha256=info["sha256"],external_pin=bool(pin),hearing=info["metadata"]["unit"],
              verified_grades=info.get("verified_grades",0),events=info.get("hearing",info)["event_count"],
              crc=info["crc"],new_requests=0,independent_samples=0)))
        return 0
    home=o.output.resolve()/("formal" if o.formal else "isolated")/experiment(o.experiment)
    require(not home.is_relative_to(inputs) and not inputs.is_relative_to(home),"separate case and result paths")
    if action=="study-status":
        obj={"supervisor":read(home/"supervisor.json") if (home/"supervisor.json").is_file() else None,
             "progress":[read(f) for f in sorted((home/"units").glob("*/status/*.json"))]}
        obj["units"]=[read(f) for f in sorted((home/"units").glob("*/watch.json"))]
        if (home/"summary.json").is_file():
            obj["summary"]=read(home/"summary.json")
        print(canonical(obj))
        return 0
    if action in ("study","study-plan","regrade"):
        require(action=="study-plan" or not home.exists(),"experiment exists, use study-resume or a new ID")
        require(not o.source or action!="study","regrade has a separate command")
        o.output.mkdir(parents=True,exist_ok=True)
        master=compile_study(o,inputs,lock)
    else:
        master=read(home/"plan.json")
        require(master["experiment"]==o.experiment and master["kind"]==(LIVE if o.formal else LOCAL)
                and master["study"]==EDITION,"wrong study identity")
        if action.startswith("_"):
            require(o.pin==digest(master),"changed supervisor plan")
    if action=="_study_unit":
        from .unit_guard import child
        return child(home,master,o,inputs,lock)
    plans,blocked=check(master,lock,inputs)
    if action=="study-plan":
        pending=sorted(k for k,s in master["models"].items() if s.get("client_permission")=="pending")
        print(canonical(dict(study=EDITION,plan_sha256=digest(master),kind=master["kind"],release=lock["release"],
                 unapproved_clients=pending,dispatch_authorized=False,cost_mode=master["cost_mode"],
                 timing_version=master["timing"]["version"],
                 hearings=[p["unit"]["id"] for p in plans],regrade=bool(master.get("regrade")),
                 assessments=sum(len(p["reviews"]) for p in plans),capacity_blocks=blocked)))
        return 3 if blocked or pending else 0
    if o.formal:
        from .clearance import check_installed
        check_installed(inputs,master["inputs"])
    from .dc5_runtime import validate_master
    validate_master(home,master)
    limits=Limits(master,o)
    if action=="_study_coordinator":
        from .study_run import coordinate
        return coordinate(home,master,plans,limits,inputs,lock)
    if action=="_study_supervisor":
        return monitor(home,inputs,master,o,o.inherited)
    return launch(home,inputs,master,o)

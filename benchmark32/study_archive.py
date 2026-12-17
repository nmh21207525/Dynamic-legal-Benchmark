"""A sealed court record precedes scoring. Independent grading packages reference that record byte for byte."""
from __future__ import annotations

import csv
import io
import re
import tempfile
from pathlib import Path
from courtkit.util import require,read,digest,file_sha,canonical,loads
from . import LOCAL,PROTOCOL,COST_MODE
from .config import identification
from .identity import EDITION,manifest,graders
from .packs import TEST_RESULT,LIVE_RESULT,package,extract
from .results import evaluate_terminal,ArchiveReview
from .hearing import native_files
from .receipts import routing,transcript,verify_chain,validate
from .metrics import collect,usage_totals
from . import timing_report
from .review import score

def kind(plan):
    return TEST_RESULT if plan["kind"]==LOCAL else LIVE_RESULT

def metadata(plan,stage,source):
    return dict(stage=stage,unit=plan["unit"]["id"],case=plan["unit"]["case"],
                source=source,plan=digest(plan),study=EDITION,release=plan["release"],
                confidential=True,simulation=plan["kind"]==LOCAL,external_transfer=False)

def locked(plan,lock,inputs):
    from .realtime import POLICY
    require(plan.get("timing")==POLICY and plan.get("cost_mode")==COST_MODE,"unbound time or usage mode")
    u=manifest(plan)
    require(u and plan["release"]==lock["release"] and plan["runtime"]==lock["runtime"]
            and plan["protocol"]==PROTOCOL and u["study"]==EDITION,"unknown study edition")
    c=u["case"]
    require(lock["cases"][c]==dict(version=u["input"],rules=plan["rules"][c])
            and identification(inputs/c,c)==lock["cases"][c],"foreign source or grading definition")
    return u

def exchanges(room):
    base=room/"exchanges"
    def position(p):
        return (0,int(p.stem)) if p.parent.name=="turn" and p.stem.isdigit() else (1,str(p))
    for path in sorted(base.rglob("*.json"),key=position):
        yield path.relative_to(base).with_suffix("").as_posix(),read(path)

def seal(db,room,path,terminal):
    plan=db.plan
    run=plan["unit"]["id"]
    require(not plan.get("regrade") and db.result(run,"terminal")==terminal,"unsealed hearing")
    trial=native_files(room,terminal)
    listed=[room/"terminal.json",room/"objective.json",room/terminal["folder"]/"rubric/rubric.json",
            trial/"author_events.jsonl",trial/terminal["state_name"]]
    listed.extend(p for p in (trial/n for n in ("jury_record.json","summary.json","current_failure.json")) if p.is_file())
    listed.extend(p for p in (trial/"artifacts").rglob("*") if p.is_file())
    if (room/"sources.json").is_file():
        listed.append(room/"sources.json")
    files={"plan.json":plan}
    if plan["unit"]["agent"]["transport"]=="native-mcp":
        from .native_context import Context
        context=Context.prior(db,run)
        for key,value in context.items.items():
            files["record/client-input/"+key+".json"]=value
    for p in listed:
        require(not p.is_symlink() and p.resolve().is_relative_to(room.resolve()),"unsafe hearing file")
        files["record/"+p.relative_to(room).as_posix()]=p
    for slot,row in transcript(db,run,defer=True):
        if slot.startswith("turn/"):
            files["record/exchanges/"+slot+".json"]=row
    return package(path,kind(plan),files,metadata(plan,"hearing",digest(terminal)))

def open_hearing(path,pin,dest,lock,inputs,*,unit=None,seen=None,charges=None,actor_replay=True,clocks=None):
    receipt=extract(path,dest,(TEST_RESULT,LIVE_RESULT),pin)
    room=dest/"record"
    plan=read(dest/"plan.json")
    u=locked(plan,lock,inputs)
    c=u["case"]
    info=read(inputs/c/"INPUT.json")
    terminal=read(room/"terminal.json")
    require(not plan.get("regrade") and (unit is None or unit==u) and receipt["kind"]==kind(plan) and
            receipt["metadata"]==metadata(plan,"hearing",digest(terminal)) and terminal["case"]==c and
            terminal["run"]==u["id"] and terminal["contract"]==plan["rules"][c] and
            terminal["source"]==info["source_set"] and terminal["folder"]==info["folder"] and
            terminal["state_name"]==("engine_state.json" if c=="003" else "state.json") and
            terminal["kind"]==plan["kind"] and terminal["role_isolation"] is True,"hearing binding changed")
    from .study_observe import Activity
    activity=Activity()
    def rows():
        for slot,row in exchanges(room):
            activity.add(row)
            if clocks is not None:
                timing_report.append_observation(clocks,row)
            yield slot,row
    from .native_context import Context
    context=Context.archive(room)
    deadlines={}
    grades,votes,coverage=verify_chain(rows(),terminal,plan,seen,charges,context,deadlines=deadlines)
    require(context.used==context.items.keys(),"unbound client context")
    coverage["activity"]=activity.report(room,terminal)
    require(not grades and not (room/"publications.json").exists(),"previous grader in hearing archive")
    report=evaluate_terminal(room,terminal,votes,deadlines=deadlines)
    rubric=Path(terminal["folder"])/"rubric"/"rubric.json"
    require(file_sha(inputs/c/rubric)==file_sha(room/rubric)==read(room/"objective.json")["contract"]["rubric_sha256"],
            "changed original rubric")
    if actor_replay and c=="004":
        from .replay004 import verify_actions
        report["actor_replay"]=verify_actions(room,plan,terminal,inputs)
    return room,terminal,dict(receipt,unit=u,**report,**coverage)

def grade_rows(plan,ratings,publications):
    u=plan["unit"]
    require(set(ratings)==set(plan["reviews"]),"wrong review set")
    rows=[]
    for k,r in sorted(plan["reviews"].items()):
        g=ratings[k]
        details=publications["review/"+k]
        require(g["run"]==u["id"] and g["case"]==u["case"] and g["grader"]==k and
                details["grader"]==k and digest(details)==g["review"],"changed grade identity")
        rows.append(dict(g,experiment=plan["experiment"],hearing_experiment=u["experiment"],
              hearing_repeat_id=u["hearing_repeat_id"],system=u["system"],agent=u["agent"]["client"],
              model=u["agent"]["model"],client_version=u["agent"]["version"],
              agent_config=digest(u["agent"]),grading_repeat_id=r["grading_repeat_id"],
              evaluator=r["grader"],grading_model=r["model"],grading_config=r["model_config"],
              scoring_edition=plan["scoring_edition"]["id"],release=plan["release"],
              normalized=None if g["pending"] else g["points"]/g["possible"],
              items={i:e["score"] for i,e in details["items"].items()}))
    return rows

def csv_bytes(rows):
    stream=io.StringIO(newline="")
    names=("experiment hearing_experiment case run hearing_repeat_id system agent client_version model agent_config "
           "grader evaluator grading_model grading_repeat_id grading_config kind release protocol scoring_edition "
           "trial_status source script review objective_known subjective possible raw_possible pending excluded "
           "points normalized percent status formal items").split()
    out=csv.DictWriter(stream,fieldnames=names,extrasaction="ignore")
    out.writeheader()
    for row in rows:
        out.writerow({k:canonical(x) if isinstance(x,(list,dict)) else x for k,x in row.items()})
    return ("\ufeff"+stream.getvalue()).encode("utf-8")

def export(db,source,pin,path):
    plan=db.plan
    run=plan["unit"]["id"]
    require(file_sha(source)==pin,"changed hearing during grading")
    pubs={k:db.result(run,k) for k in ("snapshot","scores",*("review/"+g for g in graders(plan)))}
    rows=grade_rows(plan,pubs["scores"],pubs)
    files={"plan.json":plan,"hearing.zip":source,"scores.json":rows,"scores.csv":csv_bytes(rows),
           "publication.json":pubs,"metrics.json":collect(db)}
    clocks=timing_report.ledger(db,run)
    files["timing.json"]=clocks
    files["timing.csv"]=timing_report.spreadsheet(clocks)
    for slot,row in transcript(db,run,defer=True):
        if slot.startswith("grade/"):
            files["assessment/exchanges/"+slot+".json"]=row
    return package(path,kind(plan),files,metadata(plan,"assessment",pin))

def verify(path,pin,lock,inputs,*,expected=None,temp=None,actor_replay=True):
    with tempfile.TemporaryDirectory(dir=temp) as td:
        folder=Path(td)/"check"
        receipt=extract(path,folder,(TEST_RESULT,LIVE_RESULT),pin)
        plan=read(folder/"plan.json")
        u=locked(plan,lock,inputs)
        run=u["id"]
        source=receipt["metadata"]["source"]
        require((not expected or plan==expected) and receipt["kind"]==kind(plan) and
                receipt["metadata"]==metadata(plan,"assessment",source),"different frozen plan")
        regrade=plan.get("regrade")
        if regrade:
            require(regrade["sha256"]==source and regrade["unit"]==u and
                    u["experiment"]!=plan["experiment"],"wrong regrade source")
        seen,charges,clocks=set(),[],[]
        room,terminal,hearing=open_hearing(folder/"hearing.zip",source,Path(td)/"isolated",lock,inputs,
                                     unit=u,seen=seen,charges=None if regrade else charges,
                                     actor_replay=actor_replay and not regrade,clocks=None if regrade else clocks)
        if not regrade:
            require(read(room.parent/"plan.json")==plan,"mixed hearing and grading plans")
        pubs=read(folder/"publication.json")
        require(set(pubs)=={"scores","snapshot",*("review/"+g for g in plan["reviews"])},"missing or extra review")
        routes=routing(plan)
        from .study_observe import Activity
        activity=Activity()
        grades={}
        for slot,row in exchanges(folder/"assessment"):
            activity.add(row)
            timing_report.append_observation(clocks,row)
            require(slot.startswith("grade/") and slot not in grades,"unplanned exchange")
            validate(row,run,slot,plan,routes)
            identity=row["proof"]["response_id"]
            require(re.fullmatch("[a-f0-9]{64}",identity) and identity not in seen,"reused provider receipt")
            seen.add(identity)
            charges.extend(dict(a,descriptor=row["descriptor"]) for a in row["attempts"])
            grades[slot]=row
        from .realtime import verify_grade_group
        verify_grade_group(grades)
        ratings=score(ArchiveReview(plan,run,pubs,grades),room,terminal,replay=True,parallel=False)
        rows=grade_rows(plan,ratings,pubs)
        require(not grades and all(g["source"]==terminal["events"] for g in rows)
                and read(folder/"scores.json")==rows and (folder/"scores.csv").read_bytes()==csv_bytes(rows),
                "incomplete grading replay")
        timing=timing_report.summarize(clocks)
        require(read(folder/"timing.json")==timing and
                (folder/"timing.csv").read_bytes()==timing_report.spreadsheet(timing),
                "unbound realtime report")
        metrics=read(folder/"metrics.json")
        counts,_=usage_totals(charges)
        from .metrics import verify_usage
        require(len(charges)==metrics["attempts"] and metrics["accepted"]==sum(a["status"]=="received" for a in charges),
                "inconsistent attempt or adoption counts")
        verify_usage(metrics,counts,charges)
        return dict(receipt,hearing=hearing,grades=rows,metrics=metrics,decision_timing=timing["totals"],grading_activity=activity.report(),
                    verified_grades=len(rows),regrade=bool(regrade),replay_requests=0)

"""Emit both courts and their four ratings, then reconstruct and verify them without any service."""
from __future__ import annotations

from pathlib import Path
import tempfile
import re
import csv
import io

from courtkit.util import require,read,loads,canonical,digest,file_sha,sha
from . import LAWYERS,GRADERS,LOCAL,LIVE,PROTOCOL,CASES
from .packs import package,extract,TEST_RESULT,LIVE_RESULT
from .review import score
from .hearing import native_files
from .receipts import transcript,verify_chain
from .rubrics import validate
from .metrics import collect,usage_totals


def records_for(db,run):
    return {key:db.result(run,key) for key in ("snapshot","scores","review/GPT","review/Seed")}


def evaluate_terminal(room,terminal,vote_receipts=None,*,deadlines=None):
    """Second check from files, independent of process status or grade availability."""
    directory = native_files(room,terminal)
    state = read(directory/terminal["state_name"])
    result = terminal["terminal"]
    c = terminal["case"]
    terms = read(room/"objective.json")
    contract = terms["contract"]
    require(result["journal_ok"] and terminal["contract"]==contract["sha256"] and contract["case"]==c,
            "no native proof")
    validate(contract,terms["objective"],terms["subjective"],terms["excluded"],terms["failure"])
    rows = []
    prev = "0"*64
    with (directory/"author_events.jsonl").open("rb") as file:
        for n,line in enumerate(file,1):
            row = loads(line)
            if c=="003":
                require(row["event_id"]==f"E{n:04d}","003 event sequence")
            else:
                body = {k:v for k,v in row.items() if k!="hash"}
                require(row["seq"]==n and row["prev_hash"]==prev and
                        row["hash"]==sha((prev+canonical(body)).encode()),"broken event chain")
                prev = row["hash"]
            rows.append(row)
    require(len(rows)==terminal["event_count"]>0,"missing native events")
    known = {}
    ordered = []
    for e in rows:
        phase = e.get("stage_id",e.get("stage"))
        if phase and phase not in ordered:
            ordered.append(phase)
        if "event_id" in e:
            require(e["event_id"] not in known,"duplicate event")
            known[e["event_id"]] = e
    if deadlines is not None:
        from .timeout_proof import verify
        verify(c,state,rows,deadlines)
    if vote_receipts is not None:
        from .outcomes import binding
        require(terms["outcome_binding"]==binding(c,state,rows,result,vote_receipts),"altered jury/terminal evidence")
    overview = dict(outcome_binding=terms["outcome_binding"],status=result["status"],event_count=len(rows),events=terminal["events"],state=terminal["state"],
                    phases=ordered,stage=result["stage"],objective_items=len(terms["objective"]),
                    subjective_items=len(terms["subjective"]),excluded=terms["excluded"],
                    outcome_pending=[i["id"] for i in terms["objective"] if i["status"]!="scored"])
    if c=="003":
        require(result["events_chain"]==digest(rows) and state["state"]["stage"]==result["stage"]=="ended"
                and state["state"]["verdict"]==rows[-1]["meta"]==read(directory/"jury_record.json")
                and len(rows[-1]["meta"]["votes"])==6 and not terms["failure"],"003 verdict drift")
        return dict(overview,votes=6,outcome=digest(rows[-1]["meta"]))
    require(state["stage"]==result["stage"],"terminal stage mismatch")
    if result["status"]=="agent_failure":
        failure = result["failure"]
        require(terms["failure"]==read(directory/"current_failure.json")==failure and
                failure["original_rubric_sha256"]==contract["rubric_sha256"] and
                failure["original_possible"]==contract["raw_possible"] and
                failure["actual_event_count"]==len(rows) and
                failure["state"]==terminal["state"] and failure["events"]==terminal["events"] and
                failure["terminal_event_ids"] and all(i in known for i in failure["terminal_event_ids"])
                and state["stage"]!="done" and not state["flags"].get("verdict_done"),"invalid failure evidence")
        return dict(overview,votes=0,outcome=digest(failure))
    require(result["status"]=="completed" and state["stage"]=="done" and
            (result.get("completion") or {"complete":c=="004"})["complete"] and not terms["failure"],
            "unverified native result")
    flags = state["flags"]
    ballots = flags.get("jury_votes") or []
    order = flags.get("court_termination") or flags.get("acquitted_by_1118") or flags.get("termination_reason")
    require(order or flags.get("verdict_done") and flags.get("verdict") and ballots,
            "complete status without judicial disposition")
    if c!="004":
        delivery = read(directory/"jury_record.json")
        require(not ballots or delivery.get("juror_inputs"),"missing juror record")
        if "jury_receipts" in result:
            require(delivery.get("status")=="complete" and
                    len(result["jury_receipts"])==len(delivery["juror_inputs"])==len(ballots),"partial jury")
    return dict(overview,votes=len(ballots),outcome=digest([flags.get("verdict"),order]))


class ArchiveReview:
    """Replay grading decisions using only extracted, validated receipts."""
    def __init__(self,plan,run,published,grades):
        self.db = self
        self.plan,self.run,self.published,self.grades = plan,run,published,grades

    def result(self,run,slot):
        require(run==self.run,"foreign trial")
        return self.published[slot]

    def call(self,run,slot,job,*,grader,replay):
        require(replay and run==self.run and slot.startswith("grade/"+grader+"/"),"foreign grade")
        receipt = self.grades.pop(slot)
        require(receipt["descriptor"]["job"]==digest(job),"grader did not receive this full record")
        return receipt["response"],receipt["proof"]


def verify_one(root,run,plan,seen=None,charges=None,inputs=None):
    room = root/run
    terminal = read(room/"terminal.json")
    c = run[:3]
    require(terminal["run"]==run and terminal["case"]==c and terminal["kind"]==plan["kind"] and
            terminal["contract"]==plan["rules"][c] and
            (terminal["folder"] in ("cases/"+c,"CA-PILOT-"+c) or re.fullmatch(c+r"_[A-Za-z_]+",terminal["folder"])),"incorrect result identity")
    require(terminal["state_name"]==("engine_state.json" if c=="003" else "state.json"),"wrong state file")
    published = read(room/"publications.json")
    paths = sorted((room/"exchanges").rglob("*.json"))
    def rows():
        for path in paths:
            yield path.relative_to(room/"exchanges").with_suffix("").as_posix(),read(path)
    deadlines={}
    grades,votes,coverage = verify_chain(rows(),terminal,plan,seen,charges,deadlines=deadlines)
    report = evaluate_terminal(room,terminal,votes,deadlines=deadlines)
    if run.startswith("004-"):
        from .replay004 import verify_actions
        report["actor_replay"]=verify_actions(room,plan,terminal,inputs)
    played = ArchiveReview(plan,run,published,grades)
    results = score(played,room,terminal,replay=True,parallel=False)
    require(not grades and all(g["source"]==report["events"] and g["run"]==run for g in results.values()),
            "unaccounted grade receipts")
    return dict(**report,**coverage,ratings={k:digest(g) for k,g in results.items()},
                script=digest(published["snapshot"]["objective"]),snapshot=digest(published["snapshot"])),results


def ratings_csv(grades):
    target = io.StringIO()
    out = csv.writer(target)
    out.writerow(["案号","律师","评分器","环境","庭审终态","轨迹SHA256","共用脚本SHA256","主观复核SHA256",
                  "客观已核","主观分","待决","不适用","分母","得分","百分比","可作正式成绩"])
    for g in grades:
        out.writerow([g["case"],g["run"].split("-")[1],g["grader"],g["kind"],g["trial_status"],g["source"],
                      g["script"],g["review"],g["objective_known"],g["subjective"]," ".join(g["pending"]),
                      " ".join(g["excluded"]),g["possible"],g["points"],g["percent"],g["formal"]])
    return ("\ufeff"+target.getvalue()).encode()


def check_result_plan(receipt,plan,lock):
    from .models import LIMIT
    from . import COST_MODE
    c = receipt["metadata"]["case"]
    require(c in CASES and c in plan["inputs"] and plan["protocol"]==PROTOCOL and
            set(plan["rules"])==set(plan["inputs"])<=set(CASES) and
            plan["lawyers"]==list(LAWYERS) and plan["graders"]==list(GRADERS)
            and plan["deadline_seconds"]==LIMIT and
            (receipt["kind"],plan["kind"]) in ((TEST_RESULT,LOCAL),(LIVE_RESULT,LIVE)),"wrong mode or plan")
    require(receipt["metadata"]==dict(case=c,plan=digest(plan),release=plan["release"],
            confidential=True,external_transfer=False,simulation=plan["kind"]==LOCAL),
            "altered transfer or simulation declaration")
    if plan["kind"]==LIVE:
        require({"fault","latency_ms","offline_api"}.isdisjoint(plan) and plan.get("cost_mode")==COST_MODE,
                "synthetic controls in paid plan")
    if lock:
        require(plan["release"]==lock["release"] and plan["runtime"]==lock["runtime"] and
                all(lock["cases"][k]==dict(version=v,rules=plan["rules"][k]) for k,v in plan["inputs"].items()),
                "unapproved release")


def verify(path,*,expected=None,lock=None,temp=None,inputs=None):
    with tempfile.TemporaryDirectory(dir=temp) as name:
        root = Path(name)/"expanded"
        receipt = extract(path,root,(TEST_RESULT,LIVE_RESULT),pin=expected)
        meta = receipt["metadata"]
        c = meta["case"]
        plan = read(root/"plan.json")
        check_result_plan(receipt,plan,lock)
        verified,grades,seen,charges = {},[],set(),[]
        for attorney in LAWYERS:
            run = c+"-"+attorney
            report,result = verify_one(root,run,plan,seen,charges,inputs)
            verified[run] = report
            grades.extend(result[g] for g in GRADERS)
        require(len({g["review"] for g in grades})==4 and len({g["snapshot"] for g in grades})==2 and
                len(grades)==4 and read(root/"scores.json")==grades and
                (root/"scores.csv").read_bytes()==ratings_csv(grades),"incorrect score aggregation")
        if plan["kind"]==LOCAL:
            require(not any(g["formal"] for g in grades),"test grade marked as formal")
        metrics = read(root/"metrics.json")
        totals,_=usage_totals(charges)
        from .metrics import verify_usage
        verify_usage(metrics,totals,charges)
        total = sum(sum(r["role_requests"].values()) for r in verified.values())
        require(metrics["accepted"]==total and metrics["attempts"]==sum(metrics["status_counts"].values())
                and metrics["attempts"]==total+metrics["retries"] and
                metrics["status_counts"].get("received")==total,"inconsistent request counts")
        return dict(receipt,verified=verified,ratings=4,verified_hearings=2,
                    formally_scored=sum(g["formal"] for g in grades),metrics=metrics)


def export(db,case,rooms,destination,lock,inputs=None):
    plan = db.plan
    contents = {"plan.json":plan,"metrics.json":collect(db,case)}
    all_grades = []
    for attorney in LAWYERS:
        run = case+"-"+attorney
        room = rooms[run]
        terminal = read(room/"terminal.json")
        require(db.result(run,"terminal")==terminal,"result has not been finalized")
        trial = native_files(room,terminal)
        files = [room/"terminal.json",room/"objective.json",room/terminal["folder"]/"rubric/rubric.json",
                 trial/"author_events.jsonl", trial/terminal["state_name"]]
        files.extend(p for p in (trial/n for n in ("jury_record.json","summary.json","current_failure.json")) if p.is_file())
        files.extend(p for p in (trial/"artifacts").rglob("*") if p.is_file())
        if (room/"sources.json").is_file():
            files.append(room/"sources.json")
        for p in files:
            require(not p.is_symlink() and p.resolve().is_relative_to(room.resolve()),"unexpected export path")
            contents[run+"/"+p.relative_to(room).as_posix()] = p
        persisted = records_for(db,run)
        contents[run+"/publications.json"] = persisted
        all_grades.extend(persisted["scores"][name] for name in GRADERS)
        for slot,row in transcript(db,run,defer=True):
            contents[f"{run}/exchanges/{slot}.json"] = row
    contents["scores.csv"] = ratings_csv(all_grades)
    contents["scores.json"] = all_grades
    kind = TEST_RESULT if plan["kind"]==LOCAL else LIVE_RESULT
    meta = dict(case=case,plan=digest(plan),release=plan["release"],confidential=True,
                external_transfer=False,simulation=plan["kind"]==LOCAL)
    pin = package(destination,kind,contents,meta)
    del contents
    return verify(destination,expected=pin,lock=lock,temp=destination.parent,inputs=inputs)

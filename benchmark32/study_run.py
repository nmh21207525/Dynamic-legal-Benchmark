"""One independent durable ledger per hearing, or one new grading ledger for a read-only source."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import os
import tempfile
import time
from pathlib import Path
from collections import defaultdict
from courtkit.util import atomic,read,digest,file_sha,require,exclusive,loads
from . import LOCAL
from .conditions import outcome,code_for,disk_check
from .session import Session,needed_roles,incident
from .review import score
from .metrics import collect,overlap,study_usage
from .models import Stop
from .study_archive import seal,open_hearing,export,verify,csv_bytes
from .identity import manifest
from .terminal import isolate

def variation(values):
    vals=[n for n in values if n is not None]
    return dict(n=len(vals),missing=len(values)-len(vals),values=values,
                absolute_difference=abs(vals[1]-vals[0]) if len(vals)==2 else None,
                range=max(vals)-min(vals) if len(vals)>1 else None)

def diagnostics(master,plans,rows):
    units={}
    comparison=defaultdict(list)
    between=defaultdict(list)
    per_trial=defaultdict(list)
    for plan in plans:
        u=plan["unit"]
        for k,r in plan["reviews"].items():
            require(k not in units,"duplicate review schedule")
            units[k]=u["id"]
            comparison[(u["id"],r["grader"])].append((r["grading_repeat_id"],k))
            between[(u["case"],u["system"],r["grader"],r["grading_repeat_id"])].append((u["hearing_repeat_id"],k))
            per_trial[(u["id"],r["grading_repeat_id"])].append((r["grader"],k))
    results={v["grader"]:v for v in rows}
    require(len(rows)==len(results) and all(units.get(k)==v["run"] for k,v in results.items()),
            "duplicate, extra or incorrectly bound grade")
    def groups(group):
        for key,pairs in sorted(group.items()):
            ids=[i for _,i in sorted(pairs)]
            observed=[results.get(k,{}) for k in ids]
            items=sorted({i for row in observed for i in row.get("items",{})})
            yield dict(group=list(key),ids=ids,points=variation([x.get("points") for x in observed]),
                       normalized=variation([x.get("normalized") for x in observed]),
                       denominator=[x.get("possible") for x in observed],
                       items={i:variation([x.get("items",{}).get(i) for x in observed]) for i in items})
    return dict(protocol=master["diagnostics"],missing=sorted(set(units)-set(results)),
                pending=sum(bool(r["pending"]) for r in rows),real_stability="not_measured" if master["kind"]==LOCAL else "descriptive_only",
                fixed_trace=list(groups(comparison)),independent_trials=list(groups(between)),
                evaluator_difference=list(groups(per_trial)),trial_variance_includes_grading=True)

class Unit(Session):
    def assess(self,run,room,terminal):
        self.status(run,"scoring",terminal=terminal["terminal"]["status"],events=terminal["event_count"])
        try:
            return score(self.gw,room,terminal)
        except Exception as exc:
            if code_for(exc) not in ("disk_full","disk_reserve_low"):
                raise
            time.sleep(.2)
            disk_check(self.home)
            self.issue(run,"recover_scoring_storage",exc,transient=True)
            return score(self.gw,room,terminal)

    def execute(self,halt=None):
        plan=self.plan
        u=manifest(plan)
        run,c=u["id"],u["case"]
        source=plan.get("regrade")
        dest=self.home/"result.zip"
        step="preflight"
        terminal=None
        try:
            previous=self.db.result(run,"package")
            if previous:
                checked=verify(dest,previous["sha256"],self.lock,self.inputs,expected=plan,temp=self.home)
                require(checked==previous,"changed publication")
                self.reused.add(run)
                return dict(status="verified",**checked)
            if halt:
                step="watchdog"
                raise Stop(halt,run)
            if self.forecast["blocked"]:
                raise Stop("reference_capacity_unavailable",run)
            disk_check(self.home)
            if not self.isolated and not self.db.result(run,"scores"):
                roles=needed_roles(self.db,run)
                self.pool.prepare([k for k in roles if not source or k.startswith("grader.")])
            if source:
                step="source_check"
                path=Path(source["path"])
                pin=source["sha256"]
            else:
                step="court"
                original,terminal=self.hearing(run)
                step="seal"
                path=self.home/"hearing.zip"
                pin=seal(self.db,original,path,terminal)
            previous_seal=self.db.result(run,"hearing_seal")
            if previous_seal:
                require(previous_seal["sha256"]==pin,"different hearing seal")
            with tempfile.TemporaryDirectory(dir=self.home) as stage:
                room,terminal,proof=open_hearing(path,pin,Path(stage)/"frozen",self.lock,self.inputs,
                                                 unit=u,actor_replay=False)
                if source:
                    require(all(terminal[k]==source[k] for k in ("events","state","objective")),"not regradable")
                    self.db.publish(run,"terminal",terminal)
                self.db.publish(run,"hearing_seal",proof)
                atomic(self.home/"HEARING.json",proof)
                step="scoring"
                from .unit_guard import safe_boundary
                safe_boundary()
                self.assess(run,room,terminal)
            step="export"
            if source:
                require(self.db.one("select count(*) from calls where slot not like 'grade/%'")[0]==0 and
                        not (self.home/"rooms").exists(),"new hearing activity during regrade")
            self.status(run,step,terminal=terminal["terminal"]["status"],events=terminal["event_count"])
            digest_zip=export(self.db,path,pin,dest)
            checked=verify(dest,digest_zip,self.lock,self.inputs,expected=plan,temp=self.home)
            require(file_sha(path)==pin,"source changed during verification")
            self.db.publish(run,"package",checked)
            self.status(run,"graded",sha256=digest_zip,bound_scores=checked["verified_grades"])
            return dict(status="verified",**checked)
        except Exception as exc:
            error=self.issue(run,step,exc)
            terminal=terminal or self.db.result(run,"terminal")
            self.status(run,"isolated",step=step,issue=error)
            details=dict(**outcome(terminal,error),reviewers=[k for k in plan["graders"] if self.db.result(run,"review/"+k)],
                        score_verified=False)
            result=dict(status="isolated",issue=error,**details)
            try:
                result["failure_archive"]=isolate(self.home,self.db,c,{run:details},self.incidents,self.lock)
            except Exception as problem:
                result["archive_blocked"]=self.issue(run,"archive_failure_evidence",problem)
            return result

def execute_unit(parent,plan,limits,inputs,lock,*,halt=None):
    u=plan["unit"]
    run=u["id"]
    home=parent/"units"/run
    home.mkdir(parents=True,exist_ok=True,mode=0o700)
    with exclusive(home/"unit.lock"):
        if (home/"plan.json").exists():
            require(plan==read(home/"plan.json"),"unit rebound")
        else:
            atomic(home/"plan.json",plan)
        job=Unit(home,inputs,plan,lock,limits.routing(plan))
        try:
            limits.attach(job.pool)
            if not plan.get("regrade") and u["agent"]["transport"]=="native-mcp":
                from .native_gateway import Native
                job.gw.native=Native(job.gw,job.lab)
            result=job.execute(halt)
            job.pool.close()
            service=None
            if job.provider:
                service=job.provider.close()
                service["faults"]=job.lab.observations()
            totals=collect(job.db)
            calls=job.db.all("select slot,descriptor from calls")
            turns=sum(k.startswith("turn/") for k,d in calls)
            progress=dict(run=run,case=u["case"],system=u["system"],repeat=u["hearing_repeat_id"],
                      plan=digest(plan),kind=plan["kind"],steps=turns,
                      lawyer_actions=sum(loads(d)["role"]=="R_DEFENSE" for k,d in calls),
                      metrics=totals,new_attempts=totals["attempts"]-job.before,
                      new_adoptions=totals["accepted"]-job.prior,
                      client_processes=getattr(getattr(job.gw,"native",None),"launched",0),
                      actor_processes=job.gw.roles.started if job.gw.roles else 0,
                      workers=job.workers,reused=bool(job.reused),incidents=job.incidents,service=service,
                      elapsed_s=time.monotonic()-job.start)
            report=dict(progress,result=result,unit_pid=os.getpid())
            atomic(job.stat_path,report)
            atomic(home/"summary.json",report)
            atomic(home/"TERMINAL.json",dict(status=result["status"],plan=job.db.pin,
                summary_sha256=file_sha(home/"summary.json"),zip_sha256=result.get("sha256"),
                fault_sha256=result.get("failure_archive",{}).get("sha256")))
            return report
        finally:
            if getattr(job.gw,"native",None):
                job.gw.native.close()
            if job.gw.roles:job.gw.roles.close()
            job.close()

def coordinate(home,master,plans,limits,inputs,lock):
    start=time.monotonic()
    def one(plan):
        try:
            from .unit_guard import watch
            return watch(home,plan,limits,inputs)
        except Exception as exc:
            return dict(case=plan["unit"]["case"],run=plan["unit"]["id"],plan=digest(plan),
                        result=dict(status="blocked",issue=incident(exc)))
    with exclusive(home/"coordinator.lock"):
        with ThreadPoolExecutor(master["parallel"]) as threads:
            reports=list(threads.map(one,plans))
        events=[]
        identities=set()
        rows=[]
        progress={}
        failed=set()
        for plan,report in zip(plans,reports,strict=True):
            run,c=report["run"],report["case"]
            result=report["result"]
            require(plan["unit"]["id"]==run and digest(plan)==report["plan"] and run not in progress,"wrong schedule")
            progress[run]=dict(case=c,status=result["status"],sha256=result.get("sha256"),
                               failure=result.get("issue"),hearing_outcome=result.get("hearing",{}).get("status"),
                               steps=report.get("steps"),lawyer_actions=report.get("lawyer_actions"))
            if result["status"]!="verified":
                failed.add(c)
                continue
            require(set(plan["reviews"])=={g["grader"] for g in result["grades"]},"incomplete grading set")
            rows.extend(result["grades"])
            from .terminal import readonly
            with readonly(home/"units"/run/"ledger.db") as db:
                for (key,) in db.execute("select response_id from receipt_owners"):
                    require(key not in identities,"duplicate response across hearings")
                    identities.add(key)
                for (data,) in db.execute("select metrics from attempts"):
                    m=loads(data)
                    if "sent_wall_ns" in m and "end_wall_ns" in m:
                        events.append((m["sent_wall_ns"],m["end_wall_ns"],c))
        diagnostic=diagnostics(master,plans,rows)
        ok=sum(p["status"]=="verified" for p in progress.values())
        require(failed or not diagnostic["missing"],"incomplete experiment")
        new=not master.get("regrade")
        summary=dict(usage=study_usage(reports),kind=master["kind"],experiment=master["experiment"],release=master["release"],
                     status="partial" if failed else "verified",plan=digest(master),
                     verified_cases=len(master["inputs"])-len(failed),verified_hearings=ok if new else 0,
                     source_hearings=0 if new else ok,verified_grades=len(rows),
                     eligible_formal_grades=sum(r["formal"] for r in rows),failed_units=len(plans)-ok,
                     outcome_pending=diagnostic["pending"],progress=progress,concurrency=overlap(events),
                     coordinator=dict(pid=os.getpid(),elapsed_s=time.monotonic()-start,
                        workers=sum(r.get("workers",0) for r in reports),
                        new_attempts=sum(r.get("new_attempts",0) for r in reports),
                        new_adoptions=sum(r.get("new_adoptions",0) for r in reports)))
        atomic(home/"scores.json",rows)
        atomic(home/"scores.csv",csv_bytes(rows))
        atomic(home/"diagnostics.json",diagnostic)
        atomic(home/"summary.json",summary)
        seal=dict(plan=digest(master),status=summary["status"],progress=progress,hashes={
            k:file_sha(home/k) for k in ("scores.json","scores.csv","diagnostics.json","summary.json")})
        atomic(home/"seals"/(str(time.time_ns())+".json"),seal)
        atomic(home/"TERMINAL.json",seal)
        return 4 if failed else 0

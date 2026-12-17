"""Single-writer campaign coordinator. A crashed court replays its own accepted prefix only."""
from __future__ import annotations
from .identity import owner,graders,lanes

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import os
import errno
import threading
import time
import traceback
import uuid

from courtkit.util import read,atomic,require,file_sha,digest,canonical,exclusive,loads
from . import LOCAL,LAWYERS,GRADERS
from .models import Stop
from .network import Pool
from .ledger import Gateway,Ledger
from .hearing import process,native_files
from .review import score
from .results import export,verify,evaluate_terminal,ratings_csv
from .metrics import collect
from .conditions import code_for,disk_check,outcome


def incident(error):
    if isinstance(error,Stop):
        return dict(code=error.cause,reference=error.key)
    return dict(code=code_for(error),location=[
        [Path(x.filename).name,x.name,x.lineno] for x in traceback.extract_tb(error.__traceback__)[-6:]])


def unique_marker(path):
    try:
        with path.open("xb") as f:
            f.write(b"isolated test fault fired once\n")
            f.flush()
            os.fsync(f.fileno())
        return True
    except FileExistsError:
        return False


def bound_terminal(db,room,run):
    """Recover an interrupted publication only if all terminal files and response links agree."""
    result = read(room/"terminal.json")
    c,_ = owner(db.plan,run)
    meta = read(room/"INPUT.json")
    require(result["case"]==c and result["run"]==run and result["kind"]==db.plan["kind"] and
            result["source"]==meta["source_set"] and result["folder"]==meta["folder"] and
            db.plan["inputs"][c]==digest(meta) and db.plan["rules"][c]==result["contract"],
            "terminal edition mismatch")
    native_files(room,result)
    proofs = db.all("""SELECT c.slot,c.descriptor,a.proof,c.id FROM calls c LEFT JOIN accepted a ON a.id=c.id
        WHERE c.run=? AND c.slot LIKE 'turn/%'""",run)
    chain = []
    for n,row in enumerate(sorted(proofs,key=lambda x:int(x[0].split("/")[1]))):
        require(row["slot"]=="turn/"+str(n),"unfinished turn")
        if row["proof"]:
            desc,receipt = loads(row["descriptor"]),loads(row["proof"])
        else:
            from .receipts import exchange
            restored=exchange(db,row)
            desc,receipt=restored["descriptor"],restored["proof"]
        require(desc["plan"]==db.pin and digest(desc)==receipt["id"],"foreign receipt")
        chain.append([desc["job"],receipt["id"],receipt["reply"]])
    require(len(chain)==result["calls"]["actions"] and digest(chain)==result["calls"]["chain"],
            "unconsumed or altered turn")
    return result


def needed_roles(db,run):
    """A missing route must block only hearings that would need that route."""
    _,lawyer=owner(db.plan,run)
    lanes=["grader."+g for g in graders(db.plan) if db.result(run,"review/"+g) is None]
    if db.result(run,"terminal") is None:
        lanes.extend(("lawyer."+lawyer,"court","judge","juror"))
    return lanes


class Session:
    def __init__(self,home,inputs,plan,lock,routes):
        from .preflight import risk
        self.home,self.inputs,self.plan,self.lock = home,inputs,plan,lock
        self.forecast=risk(routes,plan)
        atomic(home/"capacity.json",self.forecast)
        self.db = Ledger(home/"ledger.db",plan)
        self.isolated = plan["kind"]==LOCAL
        self.fault = plan.get("fault") if self.isolated else None
        self.lab = self.provider = None
        if self.isolated:
            from .lab import Lab
            self.lab = Lab(self.fault)
            self.provider = self.lab.service(home/"local_service",plan["latency_ms"])
        self.pool = Pool(routes,self.provider,reuse=plan["schedule"]!="cold")
        from .dc5_runtime import attach
        attach(self.pool,plan)
        if self.lab:
            self.lab.attach(self.pool)
        self.gw = Gateway(self.db,self.pool,observer=self.inject if self.fault in ("grade-restart","coordinator-exit","grade-storage") else None)
        if self.fault:
            self.lab.bind_drills(self.gw)
        self.batch = plan["schedule"] in ("seats","parallel")
        self.parallel = plan["schedule"]=="parallel"
        self.write = threading.Lock()
        self.start = time.monotonic()
        self.arrivals = {}
        self.overlap = {}
        self.incidents = []
        self.workers = 0
        self.reused = set()
        self.prior = self.db.one("SELECT count(*) FROM accepted")[0]
        self.before = self.db.one("SELECT count(*) FROM attempts")[0]
        self.stat_path = home/"sessions"/(str(time.time_ns())+".json")

    def inject(self,ident,n):
        if self.fault not in ("grade-restart","coordinator-exit","grade-storage"):
            return
        row = self.db.one("SELECT run,slot FROM calls WHERE id=?",ident)
        eligible = row["slot"]=="turn/4" if self.fault=="coordinator-exit" else row["slot"]=="grade/"+graders(self.plan)[-1]+"/0"
        # One coordinator is shared by all units. Force only one crash there,
        # so other hearings exercise a real handoff with a request in flight.
        scope=self.home.parent.parent if "unit" in self.plan and self.fault=="coordinator-exit" else self.home
        if eligible and unique_marker(scope/("injected-"+self.fault)):
            if self.fault=="grade-storage":
                # Simulate disk exhaustion after the valid remote reply has reached
                # the journal but before adoption. No changes to any grading item.
                raise OSError(errno.ENOSPC,"offline storage injection")
            # This action belongs only to the isolated disposable coordinator process.
            os._exit(86)

    def status(self,run,phase,**facts):
        now = time.time()
        if phase in ("graded","isolated") and run in lanes(self.plan):
            facts.update(outcome(self.db.result(run,"terminal"),facts.get("issue")))
        entry = dict(run=run,phase=phase,updated=now,pid=os.getpid(),**facts)
        atomic(self.home/"status"/(run+".json"),entry)

    def issue(self,run,step,e,transient=False):
        record = dict(run=run,step=step,time=time.time(),transient=transient,**incident(e))
        with self.write:
            self.incidents.append(record)
            atomic(self.home/"incidents"/(uuid.uuid4().hex+".json"),record)
        return record

    def hearing(self,run):
        directory = self.home/"rooms"/run
        directory.mkdir(parents=True,exist_ok=True)
        old = self.db.result(run,"terminal")
        ready = [p.parent for p in directory.glob("*/terminal.json")]
        if old or ready:
            require(len(ready)==1,"conflicting or missing terminal publication")
            room, = ready
            terminal = bound_terminal(self.db,room,run)
            if old is None:
                evaluate_terminal(room,terminal)
                self.db.publish(run,"terminal",terminal)
            else:
                require(terminal==old,"replaced terminal")
            with self.write:
                self.reused.add(run)
            return room,terminal
        for generation in range(3):
            attempt = str(time.time_ns())+"-"+uuid.uuid4().hex[:8]
            room = directory/attempt
            self.status(run,"starting",attempt=attempt)
            last = [None,0.0]
            def event(child,frame,replies):
                stage = frame["jobs"][0]["stage"]
                if stage!=last[0] or time.monotonic()-last[1]>2:
                    self.status(run,"hearing",attempt=attempt,worker=child.pid,
                                stage=stage,received=frame["seq"]+len(replies))
                    last[:] = [stage,time.monotonic()]
                if self.fault in ("unit-stall","unit-overrun") and frame["seq"]>=4 and unique_marker(self.home/"injected-stall"):
                    time.sleep(20)
                if self.fault in ("field-replay","native-exit","dynamics") and frame["seq"]>=4 and unique_marker(self.home/"injected-native-exit"):
                    child.kill()
                    child.wait()
                    raise Stop("native_worker_exit_-9",run)
            try:
                with self.write:
                    self.workers += 1
                terminal = process(self.gw,self.inputs/owner(self.plan,run)[0],room,run,batch=self.batch,observe=event)
                require(terminal==bound_terminal(self.db,room,run),"diverging worker seal")
                self.db.publish(run,"terminal",terminal)
                return room,terminal
            except (Stop,BrokenPipeError,ConnectionResetError) as exc:
                if isinstance(exc,Stop) and not exc.cause.startswith("native_worker_exit_-"):
                    raise
                if generation==2:
                    raise
                self.issue(run,"automatic_worker_recovery",exc,transient=True)
                if (room/"terminal.json").exists():
                    return self.hearing(run)
                time.sleep(.05*2**generation)
        raise Stop("worker_limit",run)

    def scene(self,run):
        begin = time.monotonic()
        step = "preflight"
        try:
            from .preflight import check_scene
            disk_check(self.home)
            if self.db.result(run,"scores") is None:
                check_scene(self.forecast,run)
                if not self.isolated:
                    roles=needed_roles(self.db,run)
                    self.pool.prepare(roles)
            step = "hearing"
            room,terminal = self.hearing(run)
            step = "scoring"
            self.status(run,step,terminal=terminal["terminal"]["status"],events=terminal["event_count"])
            try:
                grades=score(self.gw,room,terminal,parallel=self.parallel)
            except Exception as exc:
                if code_for(exc) not in ("disk_full","disk_reserve_low"):
                    raise
                # A transient quota interruption may resolve. Do not keep writing
                # to a full disk, or retry success, refusal or unresolved delivery.
                time.sleep(.2)
                disk_check(self.home)
                self.issue(run,"recover_scoring_storage",exc,transient=True)
                grades=score(self.gw,room,terminal,parallel=self.parallel)
            self.status(run,"graded",terminal=terminal["terminal"]["status"],
                        events=terminal["event_count"],bound_scores=len(grades))
            return room
        except Exception as e:
            issue = self.issue(run,step,e)
            self.status(run,"isolated",step=step,issue=issue)
            return None
        finally:
            with self.write:
                self.arrivals[run] = dict(elapsed_s=time.monotonic()-begin,start_s=begin-self.start,
                                          end_s=time.monotonic()-self.start)

    def case(self,c):
        runs = [c+"-"+name for name in LAWYERS]
        path = self.home/"results"/(c+("-isolated.zip" if self.isolated else "-formal.zip"))
        try:
            with ThreadPoolExecutor(2 if self.parallel else 1) as threads:
                rooms = dict(zip(runs,threads.map(self.scene,runs),strict=True))
            if not all(rooms.values()):
                return {"status":"isolated","scored_runs":[r for r in runs if rooms[r]]}
            self.status(c,"exporting")
            disk_check(self.home)
            sealed = self.db.result(c,"archive")
            if sealed:
                report = verify(path,expected=sealed["sha256"],lock=self.lock,temp=path.parent,inputs=self.inputs)
                require(report==sealed,"prior verification changed")
            else:
                report = export(self.db,c,rooms,path,self.lock,self.inputs)
                self.db.publish(c,"archive",report)
            self.status(c,"verified",sha256=report["sha256"])
            return dict(status="verified",path=path.relative_to(self.home).as_posix(),**report)
        except Exception as e:
            issue = self.issue(c,"export",e)
            self.status(c,"isolated",issue=issue)
            return {"status":"isolated","issue":issue}

    def run(self):
        plan = self.plan
        with ThreadPoolExecutor(plan["parallel"]) as threads:
            cases = dict(zip(plan["inputs"],threads.map(self.case,plan["inputs"]),strict=True))
        grades,progress = [],{}
        for c in cases:
            for lawyer in LAWYERS:
                run = c+"-"+lawyer
                unit = self.db.result(run,"scores")
                if unit and cases[c]["status"]=="verified":
                    grades.extend(unit[k] for k in GRADERS)
                native=self.db.result(run,"terminal")
                problem=next((i for i in reversed(self.incidents) if i["run"] in (run,c) and not i["transient"]),None)
                progress[run] = dict(terminal=native is not None,**outcome(native,problem),
                    reviewers=[k for k in GRADERS if self.db.result(run,"review/"+k)])
        for c,result in cases.items():
            if result["status"]=="isolated":
                from .terminal import isolate
                try:
                    result["failure_archive"]=isolate(self.home,self.db,c,progress,self.incidents,self.lock)
                except Exception as e:
                    result["archive_blocked"]=self.issue(c,"archive_failure_evidence",e)
        aggregate = collect(self.db)
        self.pool.close()
        observer = None
        if self.provider:
            observer = self.provider.close()
            observer["faults"] = self.lab.observations()
        verified = sum(x["status"]=="verified" for x in cases.values())
        status = "verified" if verified==len(cases) else "partial"
        info = dict(experiment=plan["experiment"],plan=self.db.pin,kind=plan["kind"],release=plan["release"],
            status=status,verified_cases=verified,verified_hearings=2*verified,verified_grades=len(grades),
            eligible_formal_grades=sum(g["formal"] for g in grades),progress=progress,metrics=aggregate,cases=cases,
            coordinator=dict(elapsed_s=time.monotonic()-self.start,workers_started=self.workers,pid=os.getpid(),
                new_attempts=aggregate["attempts"]-self.before,new_adoptions=aggregate["accepted"]-self.prior,
                rooms_reused=sorted(self.reused),timings=self.arrivals,incidents=self.incidents,service=observer))
        atomic(self.stat_path,info)
        atomic(self.home/"scores.csv",ratings_csv(grades))
        atomic(self.home/"scores.json",grades)
        atomic(self.home/"summary.json",info)
        # Keep a receipt per invocation, including isolated failures before a resume.
        seal=dict(plan=self.db.pin,experiment=plan["experiment"],kind=plan["kind"],release=plan["release"],
                  status=status,progress=progress,summary_sha256=file_sha(self.home/"summary.json"),
                  packages={c:{k:entry[k] for k in ("path","sha256","members","crc","extracted") if k in entry}
                            for c,res in cases.items() for entry in [res.get("failure_archive",res)]},
                  archive_blocked=[c for c,r in cases.items() if "archive_blocked" in r])
        atomic(self.home/"seals"/(self.stat_path.stem+".json"),seal)
        atomic(self.home/"TERMINAL.json",seal)
        return info

    def close(self):
        self.pool.close()
        self.db.close()


def execute(home,inputs,plan,lock,routes):
    with exclusive(home/"coordinator.lock"):
        job = Session(home,inputs,plan,lock,routes)
        try:
            return job.run()
        finally:
            job.close()

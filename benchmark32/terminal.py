"""Archive isolated failures separately, without exporting another case or issuing a score."""
from __future__ import annotations
from .identity import owner,graders,lanes

import contextlib
from pathlib import Path
import sqlite3
import tempfile
import zlib

from courtkit.util import read,require,loads,canonical,digest,sha
from . import LOCAL,PROTOCOL,CASES,LAWYERS
from .metrics import collect
from .packs import package,extract,FAULT
from .network import corrected
from .contracts import feedback
from .receipts import exchange,validate,routing
from .ledger import DDL


def project_ledger(db,dest,case):
    # Build a pristine database. A filtered backup might still retain freed
    # pages belonging to other cases, including their non-public responses.
    ids=tuple(r for r,(c,_) in lanes(db.plan).items() if c==case)
    with db.lock, contextlib.closing(sqlite3.connect(dest)) as out, out:
        out.executescript("pragma foreign_keys=on;"+DDL)
        out.execute("insert into meta values('plan',?)",(canonical(db.plan),))
        where="run in ("+",".join("?" for _ in ids)+")"
        for table,size in (("calls",5),("attempts",7),("retry_bodies",3),("accepted",3),
                           ("receipt_owners",2),("publications",4)):
            cond=where if table in ("calls","publications") else "id in (select id from calls where "+where+")"
            source=db.db.execute("select * from "+table+" where "+cond+" order by rowid",ids)
            out.executemany("insert into "+table+" values("+",".join(["?"]*size)+")",source)


@contextlib.contextmanager
def readonly(path,*,immutable=False):
    require(path.is_file() and not path.is_symlink(),"missing trial ledger")
    query="?mode=ro"+("&immutable=1" if immutable else "")
    with contextlib.closing(sqlite3.connect(path.resolve().as_uri()+query,uri=True,timeout=5)) as db:
        db.row_factory=sqlite3.Row
        db.execute("pragma trusted_schema=OFF")
        db.execute("pragma query_only=ON")
        yield db


class Rows:
    def __init__(self,db):
        self.db=db

    def one(self,sql,*args):
        return self.db.execute(sql,args).fetchone()

    def all(self,sql,*args):
        return self.db.execute(sql,args).fetchall()


def validate_database(db,plan):
    require(db.execute("pragma integrity_check").fetchone()[0]=="ok" and
            not db.execute("pragma foreign_key_check").fetchall() and
            loads(db.execute("select data from meta where id='plan'").fetchone()[0])==plan,
            "invalid ledger snapshot")


def verify_db(path,plan,case):
    """Validate all successes and unadopted requests including the last failure."""
    with readonly(path,immutable=True) as db:
        validate_database(db,plan)
        runs={r for r,(c,_) in lanes(plan).items() if c==case}
        require(all(row[0] in runs for row in db.execute("select distinct run from publications")),
                "cross-case publications")
        rows=Rows(db)
        rows.plan=plan
        routes=routing(plan)
        linked=0
        actors={}
        contexts={}
        for item in rows.all("""select c.id,c.run,c.slot,c.descriptor,a.proof
                                from calls c left join accepted a using(id) order by c.rowid"""):
            d=loads(item["descriptor"])
            raw=zlib.decompress(rows.one("select request from calls where id=?",item["id"])[0])
            require(digest(d)==item["id"] and d["request"]==sha(raw) and d["slot"]==item["slot"]
                    and digest(plan)==d["plan"] and d["case"]==case and d["run"]==item["run"] in runs,"foreign request")
            actors[d["role"]]=actors.get(d["role"],0)+1
            if item["proof"]:
                record=exchange(rows,item)
                if d.get("transport")=="native-mcp" and d["run"] not in contexts:
                    from .native_context import Context
                    contexts[d["run"]]=Context.prior(rows,d["run"])
                validate(record,d["run"],d["slot"],plan,routes,contexts.get(d["run"]),incident=True)
                owner=rows.one("select response_id from receipt_owners where id=?",item["id"])
                require(owner and owner[0]==record["proof"]["response_id"],"receipt ownership mismatch")
                linked+=1
            elif rows.one("select 1 from attempts where id=? and status in ('window_timeout','assessment_timeout')",item["id"]):
                from .realtime import closure_row
                if d.get("transport")=="native-mcp" and d["run"] not in contexts:
                    from .native_context import Context
                    contexts[d["run"]]=Context.prior(rows,d["run"])
                validate(closure_row(rows,item),d["run"],d["slot"],plan,routes,contexts.get(d["run"]),incident=True)
            for n,t in enumerate(rows.all("select * from attempts where id=? order by n",item["id"]),1):
                m=loads(t["metrics"])
                if "delivery" in m or t["status"]=="native_failure":
                    from .native_receipts import verify_failure_delivery
                    require(t["status"]=="native_failure" and not item["proof"],
                            "failure trace attached to a settled call")
                    ref=rows.one("select pin,value from publications where run=? and slot=?",
                                 d["run"],"delivery/"+item["id"])
                    require(bool(ref)==("delivery" in m),"missing native progress evidence")
                    if ref:
                        expected=dict(attempt=n,delivery_sha256=digest(m["delivery"]))
                        require(ref["pin"]==digest(expected) and loads(zlib.decompress(ref["value"]))==expected,
                                "changed native progress evidence")
                        verify_failure_delivery(rows,d,m)
                payload=corrected(raw,m["correction"],feedback(case,m["correction_reason"]))
                require(n==t["n"]<=4 and m["sent_sha256"]==sha(payload)
                        and t["token"]==digest([item["id"],m["correction"]]),"attempt mismatch")
                if m["correction"]:
                    req=rows.one("select payload from retry_bodies where id=? and n=?",item["id"],n)
                    require(req and zlib.decompress(req[0])==payload,"missing recovery body")
                if t["body"] is not None:
                    require(sha(zlib.decompress(t["body"]))==m["wire_sha256"],"changed stored response")
        require(linked==rows.one("select count(*) from receipt_owners")[0]==
                rows.one("select count(*) from accepted")[0],"unlinked receipt")
        stats=collect(rows)
        last_error=rows.one("""select descriptor,status,metrics from attempts join calls using(id)
                               where status!='received' order by attempts.rowid desc limit 1""")
        error=None
        if last_error:
            d=loads(last_error[0])
            error=dict(role=d["role"],operation=d["operation"],stage=d["stage"],slot=d["slot"],
                       reason=last_error[1],detail=loads(last_error[2]).get("invalid_reason"))
        return dict(accepted=linked,logical_requests=actors,metrics=stats,last_issue=error)


def evidence(home,case,plan):
    for run,(c,_) in lanes(plan).items():
        if c!=case:continue
        for watch in sorted((home/"watch").glob("*.json")):
            if watch.is_file() and not watch.is_symlink():
                yield watch.relative_to(home).as_posix(),watch.read_bytes()
        status=home/"status"/(run+".json")
        if status.is_file():
            yield status.relative_to(home).as_posix(),status
        for room in sorted((home/"rooms"/run).glob("*")):
            if not room.is_dir() or room.is_symlink() or not room.resolve().is_relative_to(home.resolve()):
                continue
            paths=[room/k for k in ("objective.json","terminal.json","worker.json")]
            if (room/"INPUT.json").is_file():
                info=read(room/"INPUT.json")
                require(digest(info)==plan["inputs"][case],"unbound case data")
                paths.extend((room/info["folder"]/"runs"/run).rglob("*"))
            for path in paths:
                if path.is_file():
                    require(path.resolve().is_relative_to(room.resolve()) and not path.is_symlink(),
                            "unsafe checkpoint")
                    yield path.relative_to(home).as_posix(),path


def metadata(plan,case):
    return dict(case=case,plan=digest(plan),release=plan["release"],simulation=plan["kind"]==LOCAL,
                confidential=True,external_transfer=False,score_verified=False)


def verify_failure(path,*,expected=None,lock,temp=None):
    with tempfile.TemporaryDirectory(dir=temp) as tmp:
        folder=Path(tmp)/"check"
        receipt=extract(path,folder,FAULT,expected)
        case=receipt["metadata"]["case"]
        plan,report=read(folder/"plan.json"),read(folder/"failure.json")
        runs={r for r,(c,_) in lanes(plan).items() if c==case}
        require(case in CASES and plan["protocol"]==PROTOCOL and plan["release"]==lock["release"]
                and plan["runtime"]==lock["runtime"] and set(plan["inputs"])<=set(CASES)
                and all(lock["cases"][c]==dict(version=v,rules=plan["rules"][c]) for c,v in plan["inputs"].items())
                and receipt["metadata"]==metadata(plan,case)==report["metadata"]
                and set(report["progress"])==runs and report["issues"] and
                all(i["run"] in runs|{case} and not i["transient"] for i in report["issues"])
                and any(p["outcome"] in ("environment_failure","external_block") for p in report["progress"].values())
                and report["ledger"]==verify_db(folder/"ledger.db",plan,case),
                "invalid isolated failure evidence")
        return dict(receipt,progress=report["progress"],reason=[i["code"] for i in report["issues"]],
                    accepted=report["ledger"]["accepted"],score_verified=False)


def isolate(home,db,case,progress,incidents,lock):
    # Called after all the native workers have returned. A later successful
    # resume leaves every prior incident intact, with a different archive name.
    plan=db.plan
    target=home/"results"
    target.mkdir(parents=True,exist_ok=True)
    runs={r for r,(c,_) in lanes(plan).items() if c==case}
    with tempfile.TemporaryDirectory(dir=target) as tmp:
        dbfile=Path(tmp)/"ledger.db"
        project_ledger(db,dbfile,case)
        issues=[i for i in incidents if i["run"] in runs|{case} and not i["transient"]]
        report=dict(metadata=metadata(plan,case),progress={r:progress[r] for r in runs},
                    ledger=verify_db(dbfile,plan,case),issues=issues)
        dest=target/(case+"-failure-"+digest(report)[:16]+".zip")
        files=dict(evidence(home,case,plan))
        files.update({"plan.json":plan,"ledger.db":dbfile,"failure.json":report})
        expected=package(dest,FAULT,files,report["metadata"])
        check=verify_failure(dest,expected=expected,lock=lock,temp=tmp)
        return dict(check,path=dest.relative_to(home).as_posix())

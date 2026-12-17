"""Durable exact-identity ledger. One state writer per run, many independent requests."""
from __future__ import annotations
from dataclasses import asdict, dataclass
from pathlib import Path
from contextlib import contextmanager
import sqlite3
import threading
from .chronology import now as stamp_time
import re

from . import CASES, LABEL
from .util import IntegrityError, canonical, digest, loads, require


@dataclass(frozen=True)
class Action:
    experiment: str
    case: str
    version: str
    run: str
    stage: str
    role: str
    logical: str
    service: str
    permission: str
    model: str
    params_sha256: str
    protocol: str
    code_sha256: str
    view_sha256: str
    request_sha256: str

    def __post_init__(self):
        require(self.case in CASES and self.experiment.startswith("sim-"), "offline A17 identity required")
        for name, value in asdict(self).items():
            require(isinstance(value, str) and 0 < len(value) <= 256 and value.strip()==value, "bad identity "+name)
            if name.endswith("sha256"):
                require(re.fullmatch("[0-9a-f]{64}", value), "missing identity digest "+name)

    @property
    def id(self):
        return digest(asdict(self))

    @property
    def stream(self):
        return digest([self.experiment, self.case, self.version, self.run])


class Blocked(Exception):
    def __init__(self, reason, identity=None):
        self.reason = reason
        self.identity = identity
        super().__init__(reason)


SCHEMA = """
CREATE TABLE IF NOT EXISTS actions (
  id TEXT PRIMARY KEY, stream TEXT NOT NULL, spec TEXT NOT NULL, request TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
  id TEXT NOT NULL REFERENCES actions(id), n INTEGER NOT NULL, status TEXT NOT NULL,
  queued REAL NOT NULL, sent REAL, ended REAL, retry_at REAL, reply TEXT, proof TEXT, error TEXT,
  PRIMARY KEY (id,n)
);
CREATE TABLE IF NOT EXISTS accepted (
  id TEXT PRIMARY KEY, n INTEGER NOT NULL, proof TEXT NOT NULL,
  FOREIGN KEY (id,n) REFERENCES attempts(id,n)
);
CREATE TABLE IF NOT EXISTS commits (
  stream TEXT NOT NULL, seq INTEGER NOT NULL, id TEXT UNIQUE REFERENCES accepted(id),
  prev TEXT NOT NULL, body TEXT NOT NULL, hash TEXT NOT NULL,
  PRIMARY KEY (stream,seq)
);
CREATE TABLE IF NOT EXISTS results (
  kind TEXT NOT NULL, id TEXT NOT NULL, body TEXT NOT NULL, proof TEXT NOT NULL,
  PRIMARY KEY (kind,id)
);
CREATE TABLE IF NOT EXISTS incidents (
  id TEXT NOT NULL, n INTEGER NOT NULL, at REAL NOT NULL, kind TEXT NOT NULL, digest TEXT
);
"""


class Book:
    """Single local writer. No successful response is reused without revalidation."""

    def __init__(self, path):
        path=Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, isolation_level=None)
        self.db.row_factory=sqlite3.Row
        self.owner=threading.get_ident()
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.executescript(SCHEMA)

    def close(self):
        self.db.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    @contextmanager
    def tx(self):
        require(threading.get_ident()==self.owner,"only the coordinator may write")
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.execute("COMMIT")
        except BaseException:
            self.db.execute("ROLLBACK")
            raise

    def row(self, query, *args):
        return self.db.execute(query, args).fetchone()

    def reserve(self, a, request, now=None):
        require(digest(request)==a.request_sha256, "request digest changed")
        now=stamp_time() if now is None else now
        with self.tx():
            self.db.execute("INSERT OR IGNORE INTO actions VALUES (?,?,?,?)",
                            (a.id,a.stream,canonical(asdict(a)),canonical(request)))
            last=self.row("SELECT * FROM attempts WHERE id=? ORDER BY n DESC LIMIT 1",a.id)
            if last:
                if last["status"]=="reserved":
                    return last["n"]
                if last["status"] not in {"retryable","recoverable"}:
                    raise Blocked(last["status"],a.id)
                if (last["retry_at"] or 0)>now:
                    raise Blocked("backoff",a.id)
            n=last["n"]+1 if last else 1
            self.db.execute("INSERT INTO attempts(id,n,status,queued) VALUES(?,?,'reserved',?)",(a.id,n,now))
            return n

    def sent(self, a, n, now=None):
        with self.tx():
            changed=self.db.execute("UPDATE attempts SET status='sent',sent=? WHERE id=? AND n=? AND status='reserved'",
                                    (stamp_time() if now is None else now,a.id,n))
            require(changed.rowcount==1,"duplicate or unknown dispatch")

    def fail(self, a, n, reason, state="blocked", retry_at=None, now=None, *, response=None):
        require(state in {"unknown","blocked","retryable","recoverable","paused"},"bad failure class")
        with self.tx():
            changed=self.db.execute("""UPDATE attempts SET status=?,error=?,ended=?,retry_at=?
                                     WHERE id=? AND n=? AND status IN ('sent','arrived')""",
                                    (state,reason,stamp_time() if now is None else now,retry_at,a.id,n))
            require(changed.rowcount==1,"failure already settled")
            if response is not None:
                require(response["identity"]==a.id and response["attempt"]==n and
                        response["request_sha256"]==a.request_sha256 and response["status"]!=200,
                        "wrong failure response")
                changed=self.db.execute("""UPDATE attempts SET reply=?,proof=?
                        WHERE id=? AND n=? AND reply IS NULL AND proof IS NULL""",
                        (canonical(response),digest([a.id,n,response]),a.id,n))
                require(changed.rowcount==1,"refusal cannot replace arrived data")

    def arrive(self, a, n, reply, now=None):
        proof=digest([a.id,n,reply])
        now=stamp_time() if now is None else now
        with self.tx():
            r=self.row("SELECT * FROM attempts WHERE id=? AND n=?",a.id,n)
            require(r is not None,"missing dispatch")
            if r["status"] not in ("sent","unknown"):
                dup="identical_duplicate" if r["proof"]==proof else "quarantined_conflict"
                self.db.execute("INSERT INTO incidents VALUES(?,?,?,?,?)",(a.id,n,now,dup,proof))
                return False
            self.db.execute("UPDATE attempts SET status='arrived',reply=?,proof=?,ended=?,error=NULL WHERE id=? AND n=?",
                            (canonical(reply),proof,now,a.id,n))
            return True

    def resolve(self, a, validator):
        """Validate a recovered arrival before any new reservation. Unknown delivery fails closed."""
        rec=self.row("SELECT * FROM attempts WHERE id=? ORDER BY n DESC LIMIT 1",a.id)
        if not rec or rec["status"] in {"reserved","retryable","recoverable"}:
            return None
        if rec["status"] not in {"arrived","verified"}:
            raise Blocked(rec["error"] or rec["status"],a.id)
        data=loads(rec["reply"])
        proof=digest([a.id,rec["n"],data])
        require(proof==rec["proof"],"response bytes changed")
        validator(data)
        if rec["status"]=="arrived":
            with self.tx():
                changed=self.db.execute("UPDATE attempts SET status='verified' WHERE id=? AND n=? AND status='arrived'",
                                        (a.id,rec["n"]))
                require(changed.rowcount==1,"another writer settled this response")
                self.db.execute("INSERT INTO accepted VALUES(?,?,?)",(a.id,rec["n"],proof))
        else:
            accepted=self.row("SELECT * FROM accepted WHERE id=?",a.id)
            require(accepted is not None and accepted["n"]==rec["n"] and accepted["proof"]==proof,
                    "verified receipt without matching ledger")
        return data

    def reconcile(self):
        """Check the journal before reuse. No reply plus a sent marker never implies a free retry."""
        require(self.row("PRAGMA quick_check")[0]=="ok","database damaged")
        require(not self.row("PRAGMA foreign_key_check"),"lost dependency")
        counts={}
        for r in self.db.execute("SELECT * FROM actions"):
            a=Action(**loads(r["spec"]))
            require(a.id==r["id"] and a.stream==r["stream"] and digest(loads(r["request"]))==a.request_sha256,
                    "request identity corrupt")
        require(not self.row("SELECT 1 FROM actions a WHERE NOT EXISTS (SELECT 1 FROM attempts t WHERE a.id=t.id) LIMIT 1"),
                "request without a reservation")
        previous_id=previous_state=None
        attempt=0
        outcomes={"unknown","blocked","retryable","recoverable","paused"}
        for r in self.db.execute("""SELECT t.*,a.proof AS accepted_proof FROM attempts t
            LEFT JOIN accepted a ON a.id=t.id AND a.n=t.n ORDER BY t.id,t.n"""):
            status=r["status"]
            if previous_id==r["id"]:
                require(previous_state in {"retryable","recoverable"},"unexpected attempt after final outcome")
            else:
                attempt=0
            attempt+=1
            previous_id,previous_state=r["id"],status
            require(status in outcomes|{"reserved","sent","arrived","verified"} and r["n"]==attempt,
                    "invalid physical attempt sequence")
            require((r["sent"] is None)==(status=="reserved") and
                    (r["ended"] is None)==(status in {"reserved","sent"}) and
                    (r["reply"] is None)==(r["proof"] is None) and
                    (status in outcomes)==bool(r["error"]),"incomplete send or arrival marker")
            if status in {"arrived","verified"}:
                require(r["reply"] is not None,"missing arrival bytes")
            if status in {"reserved","sent"}:
                require(r["reply"] is None,"unconfirmed response bytes")
            counts[status]=counts.get(status,0)+1
            if r["reply"] is not None:
                require(digest([r["id"],r["n"],loads(r["reply"])])==r["proof"],"receipt changed")
            require((status=="verified")==bool(r["accepted_proof"]),"receipt acceptance mismatch")
            if status=="verified":
                require(r["accepted_proof"]==r["proof"],"proof mismatch")
        prev={}
        for r in self.db.execute("SELECT c.*,a.stream AS expected,v.proof FROM commits c JOIN actions a USING(id) JOIN accepted v USING(id) ORDER BY stream,seq"):
            stream=r["stream"]
            n,h=prev.get(stream,(0,"0"*64))
            require(stream==r["expected"] and r["seq"]==n and r["prev"]==h,"out of order commit")
            require(digest([stream,n,h,r["id"],r["proof"],loads(r["body"])])==r["hash"],"state chain changed")
            prev[stream]=(n+1,r["hash"])
        for r in self.db.execute("SELECT * FROM results"):
            require(digest([r["kind"],r["id"],loads(r["body"])])==r["proof"],"result changed")
        return counts

    def commit(self, a, seq, body):
        with self.tx():
            rec=self.row("SELECT proof FROM accepted WHERE id=?",a.id)
            require(rec is not None,"no verified receipt")
            existing=self.row("SELECT * FROM commits WHERE stream=? AND seq=?",a.stream,seq)
            if existing is not None:
                require(existing["id"]==a.id and existing["body"]==canonical(body),"divergent replay")
                return False
            last=self.row("SELECT seq,hash FROM commits WHERE stream=? ORDER BY seq DESC LIMIT 1",a.stream)
            require(seq==(last["seq"]+1 if last else 0),"stage ordering violated")
            prev=last["hash"] if last else "0"*64
            proof=digest([a.stream,seq,prev,a.id,rec["proof"],body])
            self.db.execute("INSERT INTO commits VALUES(?,?,?,?,?,?)",(a.stream,seq,a.id,prev,canonical(body),proof))
            return True

    def result(self, kind, key):
        row=self.row("SELECT * FROM results WHERE kind=? AND id=?",kind,key)
        if row:
            obj=loads(row["body"])
            require(row["proof"]==digest([kind,key,obj]), "result fingerprint mismatch")
            return obj

    def publish(self, kind, key, obj):
        with self.tx():
            if self.row("SELECT id FROM results WHERE kind=? AND id=?",kind,key):
                require(self.result(kind,key)==obj,"conflicting publication")
                return False
            self.db.execute("INSERT INTO results VALUES(?,?,?,?)",(kind,key,canonical(obj),digest([kind,key,obj])))
            return True

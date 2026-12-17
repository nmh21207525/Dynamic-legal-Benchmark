"""Closed native-worker channel. Only role-specific data reaches a model."""
from __future__ import annotations

from copy import deepcopy
import re
import unicodedata
from functools import lru_cache
import sys

from courtkit.projection import NONPUBLIC, DEF, LocalBuilder, Identity, public_rules, feedback_since
from courtkit.interface import construct
from courtkit.util import digest, canonical, loads, require, read, sha
from . import A17, EARLY, JURY, PROTOCOL

from . import public_ids
from .outcomes import ballot

from .framing import read_packet,write_packet
from .models import Stop

BOUNDARY = "court35.role.4-review"
HIDDEN = {n.casefold() for n in NONPUBLIC} | {
    "is_trap","trap_marker","trap_type","trap_label","internal_flag","internal_marker",
    "correct_answer","expected_answer","grader_hint","scoring_notes","scoring_key","gold_answer",
    "private_notes","hidden_state","expected_verdict","oracle","role_secrets","private_ballots",
    "model_responses","scoring_policy","score_key","answer_sheet","trap_code","trap_ids",
    "juror_ballots","all_votes","private_votes","grader_results","internal_only","internal_tags",
    "trap_trigger","trap_metadata","score_anchors","ground_truth","reference_solution"}
HIDDEN.update({"callback_inputs","witness_packet","role_private","hidden_answer","hidden_answers",
               "trap_flags","trap_flag","trap_ground","trap_reason","trap_status","trap_info",
               "private_ballot","private_vote","private_role_cards","scoring_instructions",
               "grading_instructions","reference_strategy","grading_key","solution_key","other_votes"})
# Only reserved names are removed. Valid action labels and ordinary mentions of
# a trap, a correction, a voice vote or another party are not control fields.
CONTROL_CHARS = dict.fromkeys(map(ord,"\u200b\u200c\u200d\ufeff"))
ESCAPED = re.compile(r"\\+u([0-9a-fA-F]{4})")


def normalized(text):
    if "\\u" in text:
        text=ESCAPED.sub(lambda m:chr(int(m[1],16)),text)
    if not text.isascii():
        text=unicodedata.normalize("NFKC",text)
        # str.translate uses a Python callback for each non-ASCII code point.
        for code in CONTROL_CHARS:
            text=text.replace(chr(code),"")
    return text


@lru_cache(maxsize=2048)
def token(key):
    return re.sub("[^a-z0-9]","",normalized(key).casefold())


PRIVATE_NAMES=frozenset(token(k) for k in HIDDEN)
# Look at a possible field before a delimiter. Do not look for bare terms in testimony.
ANNOTATED=re.compile(r"""(?<![a-zA-Z0-9_])([a-zA-Z][a-zA-Z0-9_.-]{1,48})(?:\\*["'])?\s*[:=]""")
SPELLED=re.compile(r"""(?i)(?:^|[{\s\[,;"'])(trap|answer|hidden|callback|internal|grader|scoring|private|ground|role|reference)[ \t]+([a-z]+(?:[ \t]+[a-z]+)?)(?:\\*["'])?\s*[:=]""")
ROLE_PAYLOAD={"roleview","jurorview","view","witnessview","personalview","ownview","sourcereader"}
COUNSEL_FORBIDDEN=frozenset(token(x) for x in (
    "votes","private","ballots","world","available_facts","known_facts","role_secrets","cases",
    "private_state","internal","authors","all_events","court_state","author_events","jury_inputs","juror_inputs"))
EMBEDDED=re.compile(r"""(?i)\b(?:audience|recipient_role|owner_role)(?:\\*["'])?\s*[:=]""")


def annotated(text):
    if ":" not in text and "=" not in text and "\\u" not in text and text.isascii():
        return False
    text=normalized(text)
    if ":" not in text and "=" not in text:
        return False
    return (any(token(m[1]) in PRIVATE_NAMES for m in ANNOTATED.finditer(text)) or
            any(token(m[1]+m[2]) in PRIVATE_NAMES for m in SPELLED.finditer(text)))


def clean(item, removed):
    if isinstance(item,dict):
        result={}
        for k,v in item.items():
            if token(k) in PRIVATE_NAMES:
                removed.add(k)
            else:
                require(not annotated(k),"private annotation in field")
                result[k]=clean(v,removed)
        return result
    if isinstance(item,(list,tuple)):
        return [clean(v,removed) for v in item]
    if isinstance(item,str) and annotated(item):
        raise ValueError("internal annotation embedded in text")
    return item


def jury_admission(case,role,tag,visible,pin):
    """016 retains the original court audience for later, separately admitted exhibits."""
    if pin is None:
        return frozenset()
    match=re.fullmatch(r"R_JUROR_([1-9][0-9]*)",role)
    require(case=="016" and tag=="round_jury" and match and isinstance(visible,dict) and
            type(visible.get("juror")) is int and visible["juror"]==int(match[1]),"unexpected admission recipient")
    evidence=visible.get("evidence")
    require(isinstance(evidence,list) and pin==digest([case,role,tag,evidence]),"changed admitted record")
    for row in evidence:
        require(type(row) is dict and row.get("kind")=="evidence" and row.get("round",0)>=2 and
                row.get("event_id") and row.get("text") and isinstance(row.get("references"),list) and
                type(row.get("audience")) is list and set(row["audience"])==
                {"R_DEFENSE","R_PROSECUTOR","R_JUDGE"},"not a public court exhibit")
    return frozenset(map(id,evidence))


def owner_scope(role,visible,grants=frozenset()):
    """Bind actual envelopes and audiences, but leave catalog entries and named actors intact."""
    def visit(node,as_view=False):
        if isinstance(node,list):
            for obj in node:
                visit(obj,as_view)
        elif isinstance(node,dict):
            keys={token(k) for k in node}
            # A source-reader card buried in another role's view remains private.
            owner=as_view or bool(keys & {"personality","knowledge","unknowns","privateknowledge"})
            if owner and role==DEF:
                require(not keys & COUNSEL_FORBIDDEN,"author data for counsel")
            for name,obj in node.items():
                key=token(name)
                if key=="audience" and id(node) in grants:
                    # Only this exact source event has a separately checked jury grant.
                    continue
                if key in {"audience","recipientrole","ownerrole"}:
                    audience=[obj] if isinstance(obj,str) else obj
                    require(type(audience)==list and all(isinstance(x,str) for x in audience)
                            and any(x in (role,"public","all") or (role==DEF and x=="DEFENSE")
                                    or (role in ("R_JUDGE","COURT") and x=="court")
                                    for x in audience),"wrong event audience")
                if owner and key in {"role","roleid"} and isinstance(obj,str) and obj.startswith("R_"):
                    require(obj==role,"wrong audience")
                if owner and key=="juror":
                    match=re.fullmatch(r"R_JUROR_?([0-9]+)",role)
                    require(match and (obj==role or type(obj) is int and obj==int(match[1])),"wrong juror seat")
                if key=="lastprivateresult" and isinstance(obj,dict) and "actor" in obj:
                    require(obj["actor"]==role,"wrong feedback recipient")
                if isinstance(obj,(dict,list,str)):
                    visit(obj,key in ROLE_PAYLOAD)
        elif isinstance(node,str) and (":" in node or "=" in node) and (
                "audience" in node.lower() or "recipient_role" in node.lower() or "owner_role" in node.lower()):
            # Escaped metadata inside strings has no unambiguous access contract.
            require(not EMBEDDED.search(normalized(node)),"unscoped serialized audience")
    visit(visible,True)


def identifiers(folder):
    rows=read(folder/"world/traps.json")
    require(isinstance(rows,list) and rows and all(re.fullmatch(r"[a-zA-Z0-9_]+",v["trap_id"]) for v in rows),
            "unregistered trap inventory")
    return re.compile(r"(?<![A-Za-z0-9_])(?:"+"|".join(re.escape(v["trap_id"]) for v in rows)+
                      r")(?![A-Za-z0-9_])",re.I)


def no_internal_ids(job,pattern):
    # Only the transmitted fields. Projection receipts and internal state remain local.
    payload=canonical([job.get(k) for k in ("role","stage","tag","instructions","context","schema","feedback")])
    require(not pattern.search(normalized(payload)),"internal case identifier in role input")


# Independent check for the case-054 wire and re-imported receipts, even without a native worker.
PANEL_RESERVED=re.compile(r"(?<![a-zA-Z0-9_])T01(?![a-zA-Z0-9_])",re.I)



class Halt(BaseException):
    """Infrastructure termination must escape legacy 'except Exception' handlers."""


def project(role,stage,tag,context,schema,instructions,feedback=None,*,case=None,admitted=None):
    require(all(type(x) is str and x.strip() for x in (role,stage,tag,instructions)) and
            role!="SCORER" and isinstance(schema,dict), "invalid court call")
    removed = set()
    visible = clean(context,removed)
    after=digest(visible)
    # clean() changes only removed fields and tuple/list representation (identical JSON).
    before=digest(context) if removed else after
    owner_scope(role,visible,jury_admission(case,role,tag,visible,admitted))
    safe_feedback = clean(feedback,removed)
    owner_scope(role,safe_feedback)
    require(not any(annotated(t) for t in (instructions,role,stage,tag)) and clean(schema,set())==schema,"private schema or instruction")
    return dict(role=role,stage=stage,tag=tag,schema=deepcopy(schema),context=visible,feedback=safe_feedback,
                instructions=instructions,projection=dict(version=BOUNDARY,before=before,
                    after=after,removed=sorted(removed),feedback=bool(feedback),
                    **({"jury_grant":admitted} if admitted is not None else {})))


def check_job(job,case=None):
    """Check the complete untrusted frame again before encoding and when verifying a ZIP."""
    for field in ("context","feedback","schema"):
        obj = job[field]
        require(clean(obj,set())==obj,"private field remained in role packet")
        if field!="schema":
            grant=(job.get("projection") or {}).get("jury_grant") if field=="context" else None
            owner_scope(job["role"],obj,jury_admission(case,job["role"],job.get("tag"),obj,grant))
    require(not any(annotated(job.get(k,"")) for k in ("role","stage","tag","instructions")),
            "internal annotation in instructions")
    if case=="054":
        no_internal_ids(job,PANEL_RESERVED)


# Internal sentinel. A JSON null, empty string or malformed answer never
# authorizes an administrative omission.
NO_RESPONSE=object()

class Channel:
    def __init__(self,c,folder,run,*,batch=True):
        self.c,self.run,self.folder = c,run,folder
        self.inp,self.out = sys.stdin.buffer,sys.stdout.buffer
        sys.stdout = sys.stderr
        self.batch = batch
        self.records = []
        self.ballots = {}
        self.panels = {}
        self.planned = []
        self.waves = {}
        self.selections = {}
        self.capturing = False
        self.elections = []
        self.groups = 0
        self.cursor = 0
        self.pending = []
        self.ids = public_ids.PublicIds(c,folder) if c in public_ids.CASES else None
        self.reserved = identifiers(folder) if c in ('031','043','051','054','063') else None
        self.builder = LocalBuilder()
        self.rules = public_rules(folder) if c in A17 else {}

    def send(self,jobs):
        seq = len(self.records)
        if self.ids:
            jobs = [self.ids.project(job) for job in jobs]
        if self.reserved is not None:
            for job in jobs:
                no_internal_ids(job,self.reserved)
        frame = dict(protocol=PROTOCOL,seq=seq,jobs=jobs)
        packet = (canonical(frame)+"\n").encode()
        try:
            write_packet(self.out,packet)
            reply=read_packet(self.inp)
        except Stop as exc:
            raise Halt(exc.cause) from exc
        if not reply:
            raise Halt("coordinator stopped")
        result = loads(reply)
        if result.get("seq")!=seq or result.get("request")!=sha(memoryview(packet)[:-1]) or len(result["answers"])!=len(jobs):
            raise Halt("coordinator frame identity")
        for job,ans in zip(jobs,result["answers"],strict=True):
            if ans["proof"]["reply"]!=digest(ans["value"]):
                raise Halt("reply digest")
            self.records.append([digest(job),ans["proof"]["id"],ans["proof"]["reply"]])
            if ans["proof"].get("disposition"):
                if ans["value"] is not None or ans["proof"]["disposition"] not in {"forfeit","unanswered","waive"}:
                    raise Halt("unavailable disposition")
                continue
            if job["role"]==DEF:
                from .decisions import validate
                validate(self.c,job,ans["value"],ans["proof"]["id"])
            vote = ballot(job["role"],job["tag"],job["context"],ans["value"],ans["proof"])
            if vote is not None:
                self.elections.append(vote)
            if job["tag"] in ("jury","round_jury","independent_juror") and job["role"].startswith("R_JUROR_"):
                self.ballots[job["role"]] = (job["projection"]["after"],ans["value"],ans["proof"]["id"])
        self.groups += int(len(jobs)>1)
        # Several native engines canonicalize nested findings in place. Keep
        # the original wire reply attached to its proof, including empty arrays.
        values = [NO_RESPONSE if r["proof"].get("disposition") else deepcopy(r["value"]) for r in result["answers"]]
        return [self.ids.native(v) if v is not NO_RESPONSE else v for v in values] if self.ids else values

    def one(self,job):
        from .seats import Captured, ordered_panel
        if self.capturing:
            raise Captured(job)
        if (self.batch and job["tag"] in self.panels and not job["context"].get("repair")
                and not getattr(self,"correcting_ballot",False)):
            return ordered_panel(self,job)
        answer=self.send([job])[0]
        if answer is NO_RESPONSE and self.c!="004":
            from .omissions import Missed
            raise Missed(job,self.records[-1][1])
        return answer

    def post(self,role,stage,tag,context,schema,instructions,feedback=None,*,admitted=None):
        try:
            job = project(role,stage,tag,context,schema,instructions,feedback,case=self.c,admitted=admitted)
            return self.one(job)
        except Exception as e:
            raise Halt("role boundary "+type(e).__name__) from e

    def lawyer(self,stage,tag,context,schema,instructions,events=(),feedback=None):
        private = feedback_since(self.c,events,self.cursor,len(events))
        self.cursor = len(events)
        identity = Identity(self.c,stage,DEF,self.run,"turn/"+str(len(self.records)))
        if self.c=="046":
            self.rules["poll_requested"] = any(e["kind"]=="poll_requested" and e["actor"]==DEF for e in events)
        v = construct(self.builder,identity,context,self.rules,private)
        packet = v.unpack()
        schema = loads(canonical(schema))
        field = "window" if "window" in schema.get("properties",{}) else "action"
        options = packet.get("view",packet).get("allowed_actions")
        prop = schema.get("properties",{}).get(field,{})
        if "parameters_json" in schema.get("properties",{}) and options is not None and "enum" not in prop:
            prop["enum"] = list(options)+list(v.exits)
        if options is not None and "enum" in prop:
            enum = prop["enum"]
            exposed = [a for a in enum if a in options or a in v.exits]
            require(exposed,"empty role schema")
            prop["enum"] = exposed
        job = project(DEF,stage,tag,packet,schema,instructions,feedback)
        job["projection"].update(source=v.before_sha256,builder=v.version,removed_tools=v.removed,
                                 feedback=bool(private or feedback))
        return self.one(job)

    def summary(self):
        require(not self.pending and not self.planned and not self.waves and not self.selections,"unconsumed delivery")
        return dict(actions=len(self.records),groups=self.groups,chain=digest(self.records))

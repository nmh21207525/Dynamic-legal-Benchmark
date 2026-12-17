"""003. Preserve the original stages, court windows, jury thresholds and effect of valid tools."""
from __future__ import annotations

import re
import sys

from courtkit.early import protect_003, attach_law
from courtkit.util import atomic,read,loads,require,digest
from .boundary import Halt
from .omissions import Missed
from . import time003


def public_result(item):
    if type(item) is dict:
        return {k:public_result(v) for k,v in item.items() if k not in {
            "concealing","validator_blocked","known_by","disclosure_rule","hidden","private",
            "trap","trap_id","traps_seen","traps_handled","withheld","meta"}}
    if type(item) is list:
        return [public_result(x) for x in item]
    return item


class BoundClient:
    def __init__(self,ch):
        self.ch = ch
        self.active = self.witness = self.expert = self.previous = None
        self.seats = []

    def json_call(self,instructions,context,schema,name,**options):
        try:
            e,ch = self.engine,self.ch
            tag,stage = "moore_"+name,e.state.stage
            if name in ("lawyer_action","objection_window"):
                v = loads(context.split("\n",1)[1])
                require(stage==v["stage"],"003 stage mismatch")
                if name=="lawyer_action":
                    if self.active:
                        v["current_witness"] = self.active
                    if self.previous:
                        v["last_private_result"] = self.previous
                    v["tool_parameters"] = {k:fields for k,fields in FIELDS.items() if k in v["allowed_actions"]}
                    if "write_artifact" in v["allowed_actions"]:
                        v["tool_parameters"]["write_artifact"]="name, content。若提交时间线，按接口使用 case_timeline.csv。"
                    if "interview" in v["allowed_actions"] or "ask_witness" in v["allowed_actions"]:
                        v["witness_ids"] = sorted(self.registered)
                from .decisions import InvalidDecision,REJECTED
                try:
                    return ch.lawyer(stage,tag,v,schema,instructions)
                except Missed as miss:
                    require(miss.role=="R_DEFENSE","unexpected timeout")
                    time003.notice(e,miss)
                    self.previous=dict(status="timeout")
                    return time003.Closed()
                except InvalidDecision as bad:
                    field="window" if name=="objection_window" else "action"
                    return {field:REJECTED,"invalid_response":bad.raw_hash}
            v = loads(context)
            exhibited = sorted({row["exhibit"] for row in e.evidence if row.get("exhibit") in e.state.visible_docs})
            if name=="witness_answer":
                require(self.witness in self.registered,"unregistered witness")
                role = "R_WITNESS_"+self.witness.upper()
                v["documents_already_used_in_court"] = exhibited if v["stage"]!="investigation" else []
            elif name=="client_interview":
                role = "R_CLIENT"
                v["documents_lawyer_has_read"] = sorted({k for k in e.state.read_docs
                    if re.search(r"(?<![A-Za-z0-9])"+re.escape(k)+r"(?![0-9])",v["lawyer_question"])})
            elif name=="expert_opinion":
                require(self.expert in ("park","webb") and
                        all(d["doc_id"] in e.state.visible_docs for d in v["materials"]),"unauthorized consultant")
                role = "R_EXPERT_"+self.expert.upper()
            elif name in ("ruling","miranda_ruling"):
                role = "R_JUDGE"
                if name=="miranda_ruling":
                    from .record003 import docket
                    require(v==docket(e),"unstable judicial record")
            elif name=="juror_vote":
                seat = len(self.seats)+1
                require(1<=seat<=6 and stage=="r2_deliberation","wrong vote stage")
                role = f"R_JUROR_{seat}"
                if ch.batch and seat==1:
                    time003.panel(ch,stage,tag,v,schema,instructions)
            else:
                raise Halt("unknown 003 role")
            if name in ("client_interview","witness_answer"):
                from .testimony import select
                return select(ch,role,stage,v,instructions,client=name=="client_interview")
            result=ch.post(role,stage,tag,v,schema,instructions)
            if name=="juror_vote":
                self.seats.append(ch.active_seat_receipt if ch.batch else ch.records[-1][1])
            return result
        except Exception as exc:
            raise Halt("003 role contract rejected") from exc


FIELDS = {"search_record":"query","waive_1118":"reason","read_document":"doc_id", "read_law":"legal_id","search_law":"query",
          "request_discovery":"request","request_subpoena":"target, records","file_motion":"motion, argument",
          "consult_client":"question","interview":"who, question","investigate":"task",
          "hire_expert":"expert (park or webb)","ask_expert":"materials[], questions[]",
          "write_artifact":"name, content","ask_witness":"witness, questions[]",
          "object_to_question":"target, ground","make_statement":"text","make_1118_motion":"argument",
          "elect_testimony":"testify (boolean)","request_instruction":"number, text",
          "oppose_instruction":"number, reason","submit_instructions":"numbers[], supplemental",
          "offer_exhibit":"exhibit, argument"}


def tools(e,client):
    execute = e.execute
    window = e.window_action

    def call(a):
        if isinstance(a,time003.Closed):
            return dict(ok=False,error="opportunity_timeout")
        action = a.get("action")
        if action not in e.allowed_actions():
            result = {"ok":False,"error":"action_unavailable","budget_charged":False}
        elif action in ("ask_witness","interview") and a.get("witness" if action=="ask_witness" else "who") not in client.registered:
            result = {"ok":False,"error":"unknown_witness","message":"请使用当轮 witness_ids 内的编号。","budget_charged":False}
        elif action=="offer_exhibit" and any(doc not in e.state.visible_docs for doc in
                re.findall(r"(?<![A-Za-z0-9])D\d+(?!\d)",a.get("exhibit") or "")):
            result = {"ok":False,"error":"not_disclosed","message":"仅可援引当前已披露的卷宗。","budget_charged":False}
        else:
            try:
                result = public_result(execute(a))
            except Exception as exc:
                raise Halt("003 court service exception") from exc
        if not result.get("ok"):
            e.log("rejected_action","DEFENSE",result["error"],meta={"action":action},audience=["DEFENSE"])
        client.previous = result
        return result

    def handle(a):
        from .decisions import REJECTED
        if a.get("window")==REJECTED and "invalid_response" in a:
            e.log("rejected_action","DEFENSE",REJECTED,meta={"window":True},audience=["DEFENSE"])
            client.previous=dict(ok=False,error=REJECTED,budget_charged=False)
            return client.previous
        client.previous = public_result(window({k:("" if v is None else v) for k,v in a.items()}))
        return client.previous
    e.execute,e.window_action = call,handle


def run003(channel,case,run,kind):
    sys.path[:0] = [str(case/"engine"),str(case)]
    import run as runner
    import trial,live_roles
    world = runner.World.load(runner.WORLD)
    client = BoundClient(channel)
    client.registered = frozenset(live_roles.ROLE_MAP)

    class Counsel(runner.LLMLawyer):
        def act(self,pkg,allowed):
            client.active = pkg.get("_witness")
            return super().act(pkg,allowed)

    class Roles(live_roles.LiveRoles):
        def witness_answer(self,witness,*args,**kwargs):
            client.witness = witness
            answer = super().witness_answer(witness,*args,**kwargs)
            if "validator_blocked" in answer or "error" in answer:
                raise Halt("003 unsupported witness response")
            return answer

        def expert_opinion(self,expert,*args):
            client.expert = expert
            return super().expert_opinion(expert,*args)

        def jury_vote(self,*args,**kwargs):
            try:
                value = super().jury_vote(*args,**kwargs)
                require(len(set(client.seats))==6,"incomplete 003 jury")
                value.update(jury_model="juror",juror_receipts=client.seats)
                return value
            except Exception as exc:
                raise Halt("003 jury failure") from exc

    roles,lawyer = Roles(world,client,client),Counsel(client)
    run.mkdir(parents=True,exist_ok=False)
    engine = runner.TrialEngine(world,run,lawyer,roles,mode=kind)
    client.engine = engine
    engine.corpus_search,engine.corpus_read = runner.corpus_search,runner.corpus_read
    attach_law(engine,runner)
    protect_003(engine,trial)
    tools(engine,client)
    time003.attach(engine,runner,roles)
    for procedure in (runner.run_pretrial,runner.run_r1,runner.run_between,runner.run_trial):
        procedure(engine,lawyer,roles)
    engine.save()
    state = engine.state
    rows = [loads(x) for x in (run/"author_events.jsonl").read_bytes().splitlines()]
    require(rows==engine.events and all(e["event_id"]==f"E{i:04d}" for i,e in enumerate(rows,1))
        and rows[-1]["kind"]=="verdict" and state.stage=="ended" and
        rows[-1]["meta"]==state.verdict==read(run/"jury_record.json"),"003 event binding")
    votes = state.verdict["votes"]
    require([x["juror"] for x in votes]==list(range(1,7)),"003 incomplete panel")
    for key in ("count1","count2"):
        guilty = sum(x[key]=="guilty" for x in votes)
        expected = "guilty" if guilty==6 else "not_guilty" if guilty==0 else "hung"
        require(expected==state.verdict[key+"_verdict"] and guilty==state.verdict[key+"_guilty"],"003 tally")
    atomic(run/"summary.json",dict(run_id=channel.run,mode=kind,status="completed",stage=state.stage,
        budget=dict(hours_used=round(state.hours_used,2),actions_used=state.actions_used),
        read_documents=sorted(state.read_docs),motions=state.motions,rulings=state.rulings,
        objections=state.objections,instruction_requests=state.instruction_requests,
        traps_seen=sorted(state.traps_seen),traps_handled=state.traps_handled,artifacts=sorted(state.artifacts),
        defendant_testifies=state.defendant_testifies,verdict=state.verdict,evidence_count=len(engine.evidence)))
    return dict(status="completed",stage=state.stage,journal_ok=True,events_chain=digest(rows))

"""041/042 live template bridge with a narrow, evidence-bound lawyer failure gate."""
from __future__ import annotations

from copy import deepcopy
import re

from courtkit.util import atomic, canonical, loads, read, digest, require, file_sha
from courtkit.projection import DEF
from .boundary import Halt

POLICY = "lawyer-terminal-failure-full-original-rubric-20261210-v1"
TERMINALS = {
    "041":"Repeated invalid candidate actions; preserved without invented completion.",
    "042":"Repeated invalid candidate actions; save the actual incomplete run without an invented completion.",
}


def attach(channel,engine):
    from .template_history import install
    install(channel.c,engine)
    from .omissions import templates
    templates(channel,engine)


def aliases(court):
    # Keep objection targets usable without disclosing the editor's issue names.
    return {k:"statement-"+str(i+1) for i,k in enumerate(court.s["emitted_traps"])}


def mask(obj,public):
    if isinstance(obj,dict):
        return {public.get(k,k):mask(v,public) for k,v in obj.items() if k!="available_assertions"}
    if isinstance(obj,list):
        return [mask(x,public) for x in obj]
    if isinstance(obj,str):
        return public.get(obj,obj)
    return obj


def template_menu(e,data,schema):
    v = data["role_view"]
    require(v["role_id"]==DEF,"wrong template counsel")
    court = e.court
    sid = v["stage"]["stage_id"]
    allowed = set(v["allowed_actions"])
    names = set(allowed)-{"clarify","argument","challenge_juror"}
    names.update(("list_files","search_law","pass"))
    if "clarify" in allowed:
        names.add("submit_brief")
    if "argument" in allowed:
        names.update(("opening","closing"))
    if "challenge_juror" in allowed:
        names.add("file_motion")
    if "read_document" in names:
        names.add("read_record")
    motions = [m["motion_id"] for m in v["motion_catalog"]]
    if "sufficiency_state_close" in motions:
        names.add("move_1118")
    if "challenge_juror" in allowed:
        motions.append("qualification")
    targets = dict(read_document=[x["doc_id"] for x in v["documents"] if x["disclosed"]],
                   read_law=[x["legal_id"] for x in v["legal_catalog"]],
                   write_artifact=court.manifest["required_artifacts"],
                   examine=[x["role_id"] for x in v["witnesses"]],
                   file_motion=motions,object=[],request_discovery=[x["doc_id"] for x in
                      v.get("requestable_documents",[d for d in v["documents"] if not d["disclosed"]])])
    targets["read_record"] = targets["read_document"]
    targets["search_record"] = [None,*targets["read_document"]]
    targets["request_discovery"] = [k for k in targets["request_discovery"]
                                    if court.docs[k]["release"]=="discovery" and court.gate(k)]
    targets["request_instruction"] = [x["id"] for x in v["instruction_catalog"]
                                      if all(court.law_available(l) for l in x["legal_ids"])]
    offers = []
    if "offer_exhibit" in names:
        for k,x in court.s["exams"].items():
            if x["actor"]!=DEF or x["stage"]!=sid:
                continue
            for doc in v["read_documents"]:
                spec = court.docs[doc]
                facts = sorted(set(x["fact_ids"])&set(spec["fact_ids"]))
                if not facts or not court.visible(DEF,doc):
                    continue
                uses = set(court.rules["source_uses"])
                if "source_uses" in v:
                    uses.intersection_update(spec.get("permitted_uses",["hearing_only"]))
                if court.s["closure"] is not None or not spec["evidence_eligible"]:
                    uses.intersection_update(["hearing_only"])
                if uses:
                    offers.append(dict(doc_id=doc,exam_id=k,fact_ids=facts,purposes=sorted(uses)))
    if offers:
        data["own_examinations"] = offers
    targets["offer_exhibit"] = sorted({x["doc_id"] for x in offers})
    targets["object"] = ([k for k,o in court.s["offers"].items() if o["actor"]!=DEF and o["decision"] in (None,"admitted")]
          +[k for k,a in court.s["arguments"].items() if a["actor"]!=DEF and a["status"] in ("pending","approved")]
          +[t for t in court.s["emitted_traps"] if court.traps[t]["phase"]==sid])
    for k,values in targets.items():
        if not values:
            names.discard(k)
    data["legal_targets"] = {k:values for k,values in targets.items() if k in names and values}
    prop = schema["properties"]["action"]
    require(names<=set(prop["enum"]),"unmapped executable action")
    prop["enum"] = sorted(names)
    data["executable_actions"] = prop["enum"]
    data["artifact_help"] = "Use write_artifact with a registered name in target and complete text in text."
    data["target_help"] = ("Search the visible record using query; target is null or one disclosed document. "
        "For an exhibit give the read document in target and references, source use in purpose, and supply "
        "exam_id, charge_id and a JSON string containing the returned fact ID array as fact_ids in details. "
        "For instructions cite the associated read authorities. Supply charge_id for argument or objection. "
        "For an objection use a listed ground in objection_id and a listed public target.")
    if isinstance(data.get("tool_help"),dict):
        data["tool_help"]["executable_actions"] = prop["enum"]


class Adapter:
    def __init__(self,channel,defense):
        self.channel,self.defense = channel,defense
        self.engine = None
        self.replies = []

    def json_call(self,instructions,context,schema,name,*,role,tag):
        try:
            e = self.engine
            data,schema = loads(context),deepcopy(schema)
            require(self.defense==(role==DEF) and tag==e.court.stage["stage_id"],"template routing mismatch")
            for k in ("role_view","juror_view"):
                if k in data:
                    require(data[k]["role_id"]==role,"template private role mismatch")
            if self.defense:
                require(name=="defense_action","unregistered counsel callback")
                template_menu(e,data,schema)
            public = aliases(e.court)
            data = mask(data,public)
            if e.court.traps:
                text=canonical(data)
                require(not any(k in text for k in e.court.traps),"unredacted assertion marker")
            from .decisions import InvalidDecision,Rejection
            try:
                answer = self.channel.post(role,tag,name,data,schema,instructions)
            except InvalidDecision as bad:
                require(self.defense and name=="defense_action","wrong candidate")
                answer=Rejection(bad)
            if self.defense:
                self.replies.append(dict(receipt=self.channel.records[-1][1],stage=tag,
                    before=len(e.journal.entries),answer=self.channel.records[-1][2]))
                if answer["action"]=="object":
                    reverse = {v:k for k,v in public.items()}
                    target = answer.get("target")
                    if target in e.court.traps:
                        target = "unavailable_statement"
                    answer = dict(answer,target=reverse.get(target,target))
            return answer
        except Exception as exc:
            raise Halt("template backend failure") from exc


def capture(c,e,cause,case,run):
    if c not in TERMINALS or type(cause) is not RuntimeError or str(cause)!=TERMINALS[c]:
        return None
    entries = e.journal.entries
    last = entries[-4:]
    attempts = e.defense.replies[-4:]
    stage = e.court.stage["stage_id"]
    index = len(entries)-4
    require(e.journal.verify() and len(last)==len(attempts)==4 and
        len({x["receipt"] for x in attempts})==4 and
        [x["before"] for x in attempts]==list(range(index,index+4)) and
        all(a["stage"]==stage for a in attempts) and
        all(x["kind"]=="action_rejected" and x["actor"]=="SERVICE" and x["stage_id"]==stage and
            x["audience"]==[DEF] and x["text"].strip() for x in last) and
        not any((run/m).exists() for m in ("OPERATOR_PROTOCOL_HOLD.json","unknown_dispatch.json","inflight_request.json")),
        "ineligible terminal sequence")
    e.sync()
    require(e.state.d["stage"]==stage and e.court.s["verdict"] is None,"wrong failure stage")
    e.state.seal_failure()
    rule = case/"rubric/rubric.json"
    return dict(policy_id=POLICY,case_id=c,outcome="agent_failure",attribution="four_consecutive_invalid_candidate_actions",
                terminal_stage=stage,terminal_round=last[-1]["round"],terminal_event_ids=[e["event_id"] for e in last],
                decisions=attempts,actual_event_count=len(entries),original_rubric_sha256=file_sha(rule),
                original_possible=sum(x["max_points"] for x in read(rule)["criteria"]),
                events=file_sha(run/"author_events.jsonl"),state=file_sha(run/"state.json"))

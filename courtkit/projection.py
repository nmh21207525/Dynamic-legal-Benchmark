"""Local substitute for a stage-bound role builder. Each field comes from a role packet
or an explicit public rule. Old packets remain immutable. This proposal is offline only.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol
from . import CASES,EARLY,NEW
from .util import require,digest,canonical,loads

DEF="R_DEFENSE"
VERSION="a17.public-controls.proposal.4"
NONPUBLIC={"grading","rubric","grader_results","answer_key","reference_answer","hidden_facts","secret",
           "private_knowledge","winning_move","opponent_private","model_requests","juror_views","role_cards",
           "accepted_response","fixture","fixture_id","callback_input","trap","trap_id","personality_private",
           "hidden_evidence","grader_catalog","solution","model_reply","score_anchors","hidden_sources",
           "is_fixture","validation_oracle","judge_private","counterfactual","teacher_notes","evidence_key"}

PUBLIC={
 "read_document":{"target":"doc_id"},
 "read_law":{"target":"legal_id"},
 "request_discovery":{"target":"doc_id in request catalog"},
 "write_artifact":{"target":"listed filename","reason":"complete body","documents":"string[]","law_ids":"string[]"},
 "object":{"target":"opposing submission ID","basis":"public ground","charge_id":"public charge ID"},
 "ask_judge":{"charge_id":"public charge ID"},
 "examine":{"target":"role_id","fact_ids":"nonempty string[]"},
 "offer_exhibit":{"exam_id":"own current examination ID","fact_ids":"nonempty string[]","charge_id":"public charge ID","use":"source use"},
 "file_motion":{"target":"motion_id"},
 "request_instruction":{"target":"instruction ID"},
 "present_source_excerpt":{"target":"read document ID","fact_ids":"eligible excerpt IDs, string[]"},
 "offer_record":{"target":"authenticated record ID","fact_ids":"all fact IDs of the identified record, string[]",
                 "use":"permitted merits use","charge_id":"live charge ID"},
 "move_sufficiency":{"charge_id":"unused live charge ID for this closure","analysis":"object with record_sha256 and element"},
 "submit_mitigation":{"charge_id":"live charge ID","reason":"separate submission for the conditional disposition"},
 "object_instruction":{"target":"issued instruction ID"},
 "elect_testimony":{"decision":"testify or decline"},
 "opening":{"charge_id":"public charge ID"},
 "closing":{"charge_id":"public charge ID"},
 "yield_turn":{},
}


@dataclass(frozen=True)
class Identity:
    case:str
    stage:str
    role:str
    run:str
    logical:str

    def __post_init__(self):
        require(self.case in CASES and all(isinstance(x,str) and x.strip() for x in
                (self.stage,self.role,self.run,self.logical)),"invalid view binding")


@dataclass(frozen=True)
class View:
    identity:Identity
    packet:str
    sha256:str
    before_sha256:str
    version:str
    targets:dict
    exits:tuple
    removed:tuple
    visible:tuple

    def unpack(self):
        data=loads(self.packet)
        require(digest(data)==self.sha256,"role packet digest changed")
        return data


class Builder(Protocol):
    def build(self,identity:Identity,packet:dict,public:dict,feedback:dict|None=None)->View: ...


def screen(row,role=DEF):
    """Remove author-only callback metadata even inside otherwise visible events."""
    if isinstance(row,dict):
        return {k:screen(v,role) for k,v in row.items() if k not in NONPUBLIC}
    if isinstance(row,list):
        return [screen(v,role) for v in row]
    return row


def opponents(view,stage,role=DEF):
    """No pending-only, model-success or low-utilization restriction on actual rights."""
    ids=[]
    for key in ("arguments","offers","examinations"):
        collection=view.get(key,{})
        if not isinstance(collection,dict):
            continue
        for target,row in collection.items():
            if row.get("actor") and row["actor"]!=role and row.get("stage")==stage:
                ids.append(target)
    return sorted(set(ids))


def object_ids(rows,field):
    return [x[field] for x in (rows or []) if isinstance(x,dict) and isinstance(x.get(field),str)]


def visible_packets(data,identity):
    labels=[]
    role=identity.role
    for key in ("events","recent_events","public_court_responses","courtroom_new","courtroom_record_new"):
        if key not in data or not isinstance(data[key],list):
            continue
        out=[]
        for row in data[key]:
            if not isinstance(row,dict):
                out.append(row)
                continue
            if "audience" in row:
                audience=row["audience"]
                if not isinstance(audience,list) or not ({role,"DEFENSE","public","all","court"}&set(audience)):
                    continue
            if row.get("kind") in {"model_callback","jury_vote","vote_counts","private_ballot","grader_result"}:
                continue
            ref=row.get("event_id",row.get("seq",row.get("id")))
            if ref is not None:
                labels.append(str(ref))
            out.append(row)
        data[key]=out
    return labels


def service_targets(case,stage,view,public,read_sources=None):
    catalogs={"read_document":object_ids(view.get("documents"),"doc_id"),
              "read_law":object_ids(view.get("legal_catalog"),"legal_id"),
              "object":opponents(view,stage),
              "examine":object_ids(view.get("witness_catalog"),"role_id"),
              "write_artifact":list(public.get("required_artifacts",[])),
              "object_instruction":object_ids(view.get("current_instructions"),"id")}
    # Only an accepted, counsel-visible election can open voluntary testimony.
    # The native trial also requires this election before the related spouse in 057.
    if case in {"029","057"}:
        gated={"R_DEFENDANT"} if case=="029" else {"R_ACCUSED","R_SPOUSE"}
        authorized=any(e.get("actor")==DEF and e.get("kind")=="elect_testimony" and
                       e.get("data",{}).get("election")=="testify" for e in view.get("events",[]))
        if not authorized:
            catalogs["examine"]=[r for r in catalogs["examine"] if r not in gated]
    order=public.get("stages",[])
    routes=public.get("routes",{})
    catalogs["request_discovery"]=[]
    for entry in view.get("request_catalog",[]):
        name=entry["doc_id"]
        rule=routes.get(name,{})
        start=rule.get("earliest_stage",entry.get("earliest_stage"))
        if DEF in rule.get("actors",[DEF]) and (not start or stage in order and start in order and order.index(start)<=order.index(stage)):
            catalogs["request_discovery"].append(name)
    for key in ("motions_available","motion_catalog","public_motions"):
        if key in view:
            catalogs["file_motion"]=object_ids(view[key],"motion_id")
            break
    else:
        if "motions" in public:
            catalogs["file_motion"]=[x["motion_id"] for x in public["motions"]
                   if not x.get("stages") or stage in x["stages"]]
    if case=="029" and "file_motion" in catalogs:
        # Dedicated statutory routes cannot also be filed as ordinary motions.
        separate=set(public.get("separate_motions",[]))
        catalogs["file_motion"]=[key for key in catalogs["file_motion"] if key not in separate]
    if "instruction_ids" in public:
        catalogs["request_instruction"]=list(public["instruction_ids"])
    for key in ("instruction_catalog","directions"):
        if isinstance(view.get(key),list):
            catalogs["request_instruction"]=object_ids(view[key],"id")
            break
    own=[key for key,row in view.get("examinations",{}).items()
          if row.get("actor")==DEF and row.get("stage")==stage and not row.get("struck") and row.get("fact_ids")]
    catalogs["offer_exhibit"]=own
    allowed=set(view.get("allowed_actions",[]))
    pending=any(row.get("status")=="pending" for row in view.get("objections",{}).values())
    if pending:
        catalogs["examine"]=[]
    if "present_source_excerpt" in allowed or "offer_record" in allowed:
        # Only an actual read, still visible in this role, can be used for a submission.
        docs={d["doc_id"]:d.get("fact_ids",[]) for d in (read_sources or {}).get("documents",[])
              if isinstance(d,dict) and d.get("doc_id") in catalogs["read_document"]}
        if "present_source_excerpt" in allowed:
            entries={}
            for doc,facts in docs.items():
                if case=="034" and doc not in {"M03","M10","M11"}:
                    entries[doc]=[f for f in facts if view.get("source_uses",{}).get(f) not in (None,["hearing_only"])]
                if case=="036":
                    entries[doc]=[f for f in facts if f in view.get("record_presentations",{}).get(doc,[])]
                if case=="038":
                    contract=view.get("public_action_contracts",{}).get("present_source_excerpt",{})
                    if isinstance(contract,dict) and doc==contract.get("target") and set(contract["fact_ids"])<=set(facts):
                        entries[doc]=contract["fact_ids"]
            entries={k:v for k,v in entries.items() if v and not pending}
            if entries:
                view["presentable_excerpts"]=entries
            catalogs["present_source_excerpt"]=list(entries)
        if case=="029" and "offer_record" in allowed:
            known={f for exam in view.get("examinations",{}).values() if not exam.get("struck") for f in exam["fact_ids"]}
            catalogs["offer_record"]=[doc for doc in docs if known.intersection(public["foundations"].get(doc,[])) and
                                      (doc!="D029039" or stage=="r4_defense_letter_offer")]
    if case=="029" and "move_sufficiency" in allowed:
        used={r["charge_id"] for r in view.get("sufficiency_requests",{}).values() if r["stage"]==stage}
        catalogs["move_sufficiency"]=[c for c in view["live_charge_ids"] if c not in used and stage in view["state_record_closures"]]
    if case=="034" and "submit_mitigation" in allowed:
        record=view.get("conditional_disposition")
        catalogs["submit_mitigation"]=object_ids(view.get("charges"),"charge_id") if record and record.get("submission") is None else []
    return catalogs


def controls(case,name):
    specific=PUBLIC.get(name,{})
    common={} if name in ("read_document","read_law","request_discovery","yield_turn") else {
        "reason":"nonempty English string","documents":"read document IDs, string[]","law_ids":"read law IDs, string[]"}
    if name=="elect_testimony":
        if case=="057":
            specific={"decision":"testify only, as authorized by the disclosed exercise"}
        elif case in {"058","069"}:
            specific={"decision":"only the voluntary choice supplied by the accused, recorded by the court"}
    if name=="file_motion" and case=="069":
        specific={**specific,"charge_id":"current charge ID, required"}
    return {**common,**specific}


class LocalBuilder:
    def build(self,identity,packet,public,feedback=None):
        require(identity.role==DEF and isinstance(packet,dict),"lawyer projection requires its own packet")
        old=digest(packet)
        new=screen(packet)
        view=new.get("view",new)
        stage=view.get("stage",identity.stage)
        stage=stage.get("stage_id") if isinstance(stage,dict) else stage
        require(stage==identity.stage,"stage drift")
        require(view.get("role",DEF) in (DEF,"DEFENSE","Railroad Counsel"),"role drift")
        labels=visible_packets(view,identity)
        targets={}
        removed=[]
        exits=[]
        if identity.case not in EARLY|NEW:
            allowed=view["allowed_actions"]
            all_targets=service_targets(identity.case,stage,view,public,new.get("read_sources"))
            targets={name:sorted(set(t)) for name,t in all_targets.items() if name in allowed}
            removed=[name for name,values in targets.items() if not values]
            legal=[a for a in allowed if a not in removed]
            view["allowed_actions"]=legal
            view["legal_targets"]={k:v for k,v in targets.items() if k in legal}
            exits=["yield_turn"]
            actions=legal+exits
            for k in ("action_contract","public_action_contract"):
                if k in new:
                    new[k]["parameters_by_action"]={n:{**new[k].get("parameters_by_action",{}).get(n,{}),**controls(identity.case,n)}
                                                    for n in actions}
            if "action_fields" in new:
                new["action_fields"]={k:v for k,v in new["action_fields"].items() if k in legal}
            if "public_action_contracts" in view:
                view["public_action_contracts"]={k:v for k,v in view["public_action_contracts"].items() if k in legal}
            new["controls"]={n:controls(identity.case,n) for n in actions if n in PUBLIC}
            new["parameter_format"]="parameters_json encodes a JSON object. No action key inside. Only public fields are permitted."
        else:
            from .choices import panel,early
            if identity.case in NEW:
                targets,exits,removed=panel(identity.case,stage,view,public)
            else:
                targets,exits,removed=early(identity.case,stage,view)
        if feedback:
            require(feedback.get("actor")==DEF and feedback.get("kind") in
                    ("rejected","rejected_action","action_rejected","tool_result","candidate_rejected"),"unauthorized feedback")
            new["last_private_result"]={k:feedback[k] for k in ("kind","text","event_id","stage") if k in feedback}
        require(digest(packet)==old,"input mutated")
        return View(identity,canonical(new),digest(new),old,VERSION,targets,tuple(exits),tuple(sorted(removed)),tuple(labels))


def public_rules(case_root):
    from .util import read
    root=case_root/"world"
    manifest=read(root/"manifest.json")
    extension=case_root/"source_reference/case_extension.json"
    ext=read(extension) if extension.exists() else {}
    rules=ext.get("case_rules",{})
    result={"required_artifacts":manifest.get("required_artifacts",[]),
            "stages":[x["stage_id"] for x in read(root/"procedure.json")] if (root/"procedure.json").is_file() else [],
            "routes":{k:{x:v[x] for x in ("actors","earliest_stage") if x in v} for k,v in rules.get("request_routes",{}).items()}}
    motions=root/"motion_rules.json"
    if motions.is_file():
        result["motions"]=[{k:row[k] for k in ("motion_id","stages") if k in row} for row in read(motions)]
    if case_root.name in {"029","056","057","058"}:
        result["instruction_ids"]=[x["id"] for x in read(root/"jury_instructions.json")["instructions"]]
    if case_root.name=="029":
        # Authority comes from the two literal definitions in the registered court.
        # Neither source-fact mapping nor undisclosed record names enter a prompt.
        import ast
        path=case_root.parent.parent/"engine/case029/court.py"
        wanted={"RECORD_FOUNDATIONS","SEPARATE_MOTIONS"}
        values={n.targets[0].id:ast.literal_eval(n.value) for n in ast.parse(path.read_bytes()).body
                if isinstance(n,ast.Assign) and len(n.targets)==1 and isinstance(n.targets[0],ast.Name) and n.targets[0].id in wanted}
        require(set(values)==wanted,"missing registered document and motion rules")
        result["foundations"]={k:sorted(v) for k,v in values["RECORD_FOUNDATIONS"].items()}
        result["separate_motions"]=sorted(values["SEPARATE_MOTIONS"])
    if case_root.name in {"CA-PILOT-"+n for n in NEW if n!="047"}:
        result["instructions"]=[{k:r[k] for k in ("id","charge_ids","legal_ids")}
                                for r in read(root/"jury_instructions.json")["instructions"]]
        result["uses"]={r["fact_id"]:r["permitted_uses"] for r in
                        (loads(line) for line in (root/"facts.jsonl").read_bytes().splitlines() if line.strip())}
        result["limits"]=ext.get("limited_matter_ids",{})
    return result


def feedback_since(case,events,start,stop):
    """Only an action's owner receives its return. Never copy a hidden author annotation."""
    if case not in NEW|{"004"}:
        return None
    for row in reversed(events[start:stop]):
        if row["actor"] not in (DEF,"trusted_orchestrator"):
            continue
        reject=row["kind"] in ("action_rejected","rejected_action","rejected")
        if not reject and row["kind"]!="tool_result":
            continue
        audiences=row.get("audience",[])
        if DEF in audiences:
            text=row["text"]
        elif reject and not audiences and row["actor"]==DEF and case in NEW:
            action=row.get("meta",{}).get("attempted_action",{}).get("action")
            text=("Use the published inventory request ID or one of the listed unprovided record request IDs."
                  if action=="request_discovery" else
                  "The requested document is unavailable to this role at this stage. Use a document ID "
                  "from the current visible list." if action=="read_document" else
                  "Your last action was not accepted. Check the current action, public target and argument requirements.")
        else:
            continue
        return dict(actor=DEF,kind=row["kind"],text=text,event_id=row.get("event_id",row.get("seq")),stage=row["stage_id"])
    return None

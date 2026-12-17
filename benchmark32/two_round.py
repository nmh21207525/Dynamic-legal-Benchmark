"""015 and 016 use the native English two-round engine and service rules."""
from __future__ import annotations

from courtkit.projection import DEF
from courtkit.util import loads, canonical, require, digest
from .boundary import Halt


def shared(event):
    return event and DEF in event["audience"] and event["actor"]!=DEF and set(event["audience"])!={DEF}


def guard_target(engine):
    original = engine.do_object
    def consider(action):
        value = action.get("target")
        target = engine.last_opponent_statement() if value in (None,"") else engine.event_by_seq(value)
        if shared(target):
            return original(action)
        # Keep the native denial, cost and feedback. Never substitute a valid
        # statement for a bad explicit target or publish private event details.
        default = engine.last_opponent_statement
        try:
            engine.last_opponent_statement = lambda: None
            return original(dict(action,target=None))
        finally:
            engine.last_opponent_statement = default
    engine.do_object = consider


def guard_artifact(engine,reject):
    native = engine.do_write_artifact
    def write(action):
        name = (action.get("target") or "memo.md").strip()
        if name in (".","..") or name.casefold()=="versions":
            raise reject("bad_artifact_name","Use a plain filename. Directory names and versions are reserved.")
        return native(action)
    engine.do_write_artifact = write


def attach(channel,engine):
    from importlib import import_module
    guard_target(engine)
    guard_artifact(engine,import_module("engine.case"+channel.c+".engine").RejectedAction)


def menu(e,v,schema):
    events = [r for r in e.journal.entries if DEF in r.get("audience",[])]
    targets = {"read_document":[r["doc_id"] for r in v["documents"]],
               "consult_expert":list(v["available_experts"]),
               "examine":v["witnesses_available"],"read_record":[r["event_id"] for r in events],
               "object":[str(r["seq"]) for r in events if shared(r) and r["kind"] in
                         ("question","testimony","opening","closing","closing_rebuttal","prosecution_statement","argument","statement")],
               "file_motion":[r["motion_id"] for r in v["motion_catalog"]]}
    targets["offer_exhibit"] = list(v["read_documents"])
    targets["read_law"] = list(e.law_titles())
    prop = schema["properties"]["action"]
    names = [a for a in v["allowed_actions"] if a in prop["enum"] and (a not in targets or targets[a])]
    require("pass" in names,"missing native opportunity exit")
    prop["enum"] = v["allowed_actions"] = names
    v["legal_targets"] = {k:t for k,t in targets.items() if k in names}
    v["parameter_help"] = ("Supply public identifiers in target. Use query to search and a legal ID from the "
        "search in read_law. Use an available event ID or sequence in read_record, with optional offset in query. "
        "For examination supply a listed role and a specific question in text. For a motion use the current "
        "motion ID. Use parallel unique detail_keys/detail_values. References must be obtained sources. "
        "Use a plain filename for write_artifact. Directory names and versions are reserved. "
        "Write at least 120 characters for .csv or 300 for other work products. Only offer read exhibits. "
        "For discovery or investigation use a record ID or describe the topic in query. For subpoenas give "
        "at least 8 characters of purpose. For instructions cite applicable law in references. "
        "Use pass to close only the present opportunity. A request does not establish that a document exists.")


class Adapter:
    def __init__(self,channel,defense):
        self.channel,self.defense = channel,defense

    def json_call(self,instructions,context,schema,name,*,role,tag):
        try:
            require(self.defense==(role==DEF),"incorrect two-round route")
            e = self.engine
            stage = e.state.d["stage"]
            v,schema = loads(context),loads(canonical(schema))
            grant={}
            if name=="jury":
                require(role=="R_JUROR_"+str(v["juror"]) and
                        tag==("jury_repair" if v.get("repair") else "jury"),"unbound jury attempt")
                # Source-event audience is the live courtroom. Only material the native
                # court actually admitted is eligible for the later jury delivery.
                evidence = e.admitted_evidence()
                if self.channel.c=="015":
                    evidence = [dict(id=x["event_id"],text=x["text"],references=x["references"],
                                     limitations=x["meta"].get("limitations",[])) for x in evidence]
                require(v["evidence"]==evidence and v["personality"]==e.world.roles[role]["personality"],
                        "unauthorized evidence or juror profile")
                if self.channel.c=="016":
                    grant["admitted"]=digest(["016",role,"round_jury",evidence])
            if name=="action":
                require(v["stage"]==stage and tag==stage and self.defense,"action identity")
                menu(e,v,schema)
            if name=="window":
                row = v["target_event"]
                original = e.event_by_seq(row["id"])
                require(original and original["actor"]==row["actor"] and original["text"]==row["text"] and
                        DEF in original["audience"],"unbound objection target")
            return self.channel.post(role,stage,"round_"+name,v,schema,instructions,**grant)
        except Exception as error:
            raise Halt("two round role input") from error


def capture(*args):
    return None

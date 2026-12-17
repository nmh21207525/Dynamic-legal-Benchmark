"""043. Environment query feedback never opens an unavailable source."""
from __future__ import annotations

from courtkit.util import require,digest,loads,canonical
from .boundary import Halt,clean


def catalog(data):
    section = data.get("current_evidence")
    if section is None:
        section = data.get("bound_evidence_closure",data.get("bound_prosecution_closure",{})).get("evidence",[])
    return [row["fact_id"] for row in section]


def validate_reply(tag,v,answer):
    if tag=="receive_source":
        ids = [x["fact_id"] for row in v["view"]["evidence"] for x in row["excerpts"]]
        if answer["source_ids"]!=ids or not answer["private_note"].strip():
            return "Copy every supplied excerpt ID in its original order and give your own note."
    elif tag=="private_record_read":
        if answer["fact_ids"]!=[x["fact_id"] for x in v["source_excerpts"]] or not answer["note"].strip():
            return "Acknowledge the ordered fact IDs of this batch only and give your own note."
    elif "record_query_contract" in v:
        action,facts = answer["action"],answer["fact_ids"]
        scope = set(catalog(v))
        if action=="retrieve" and (not facts or len(set(facts))!=len(facts) or not set(facts)<=scope):
            return "Use unique fact IDs in this authorized record for retrieve. No document was opened."
        if action=="respond" and facts:
            return "For respond, fact_ids must be empty. Put the complete decision inside response."
    elif tag=="vote":
        action,facts = answer["action"],answer["fact_ids"]
        if action=="vote" and facts:
            return "Vote requires an empty fact_ids array."
        if action=="retrieve":
            scope = {x for row in v["view"]["evidence"] for x in row.get("fact_ids",[])}
            if not facts or len(facts)!=len(set(facts)) or not set(facts)<=scope:
                return "Request distinct, currently admitted excerpt identifiers only."
    return None


def env_call(channel,role,stage,tag,data,schema,instructions,*,engine=None):
    from scoring.packing import expand_payload, pack_payload
    require(role!="R_DEFENSE","wrong feedback recipient")
    actual = expand_payload(data) if "text_encoding" in data else data
    if "record_query_contract" in actual:
        require(actual["record_recipient"]==role,"record recipient mismatch")
        contract = actual["record_query_contract"]
        contract["parameters_by_action"] = {
            "respond":"fact_ids must be [] and response must contain a complete decision.",
            "retrieve":"Use a nonempty array of distinct, authorized excerpt IDs, without invented identifiers."}
        if not catalog(actual):
            contract["actions"] = schema["properties"]["action"]["enum"] = ["respond"]
            contract["parameters_by_action"].pop("retrieve")
    if "recipient" in actual:
        require(actual["recipient"]==role,"private evidence batch for wrong recipient")
    view = actual.get("view",{})
    require(view.get("juror",role)==role,"private role view mismatch")
    if "own_source_notes" in view:
        require("JUROR" in role and view["juror"]==role,"foreign jury notes")
    projected = clean(actual,set())
    wire = pack_payload(projected) if "text_encoding" in data else projected
    feedback = None
    seen = set()
    for _ in range(4):
        if (feedback is None and engine is not None and channel.batch and
                tag in ("receive","receive_source") and "text_encoding" not in data):
            from .panel_delivery import deliver
            answer=deliver(channel,engine,role,stage,tag,wire,schema,instructions)
        else:
            require(feedback is not None or not getattr(channel,"pending",[]),"intervening panel decision")
            answer = channel.post(role,stage,tag,wire,schema,instructions,feedback)
        error = validate_reply(tag,actual,answer)
        if not error:
            return answer
        key = digest([error,answer.get("action"),answer.get("fact_ids"),answer.get("source_ids")])
        if key in seen:
            raise Halt("environment repeated invalid controls for "+tag)
        seen.add(key)
        feedback = dict(invalid_action=answer.get("action",tag),error=error,
                        attempted_ids=answer.get("fact_ids",answer.get("source_ids",[])),
                        bound_record=actual.get("authorized_record_sha256"),no_state_change=True)
    raise Halt("unresolved environment controls for "+tag)


def terminal_export_only(engine):
    original = engine.export
    published = False
    def export():
        nonlocal published
        if engine.d["stage"]=="done" and not published:
            original()
            published = True
    engine.export = export

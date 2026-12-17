"""Stage-bound menus for the restored service cases. The native court remains authoritative."""
from __future__ import annotations

from courtkit.projection import DEF,controls
from courtkit.util import require


def recovered(c,court,v,read,targets):
    stage = v["stage"]
    require(stage==court.sid and v["role"]==DEF,"stale counsel view")
    seen = {r["doc_id"]:r for r in read.get("documents",[])}
    allowed = v["allowed_actions"]
    if c=="031":
        from engine.case031.court import CLOSING,LATE_RELIEF
        counts = set(v["represented_charge_ids"])
        pending = v["motions"]
        targets["respond_motion"] = [k for k,row in pending.items() if row["decision"] is None and
            DEF in court.response_roles(court.s["motions"][k]) and DEF not in row["responses"]]
        targets["file_motion"] = [x["motion_id"] for x in v["available_motions"] if counts&set(x["charge_ids"])]
        choices = [x["id"] for x in v["available_instructions"] if counts&set(x["charge_ids"])]
        election = v.get("testimony_elections",{})
        targets["elect_testimony"] = [k for k,s in court.rules["testimony_election_stages"].items()
            if stage==s and k not in election and court.counsel_for_defendant(DEF,k)]
        targets["examine"] = [w for w in targets["examine"] if
            (w not in court.rules["defendant_roles"] or election.get(w)=="testify") and
            set(court.access.known_fact_ids(w))-court.s["struck_facts"].keys()]
        targets["object"] = [i for i in targets["object"] if i not in v["examinations"]
                             or v["examinations"][i].get("fact_ids")]
        if stage==LATE_RELIEF:
            targets["object"].extend(k for k,x in v["arguments"].items()
                                     if x["stage"]==CLOSING and x["actor"]!=DEF)
        targets["mark_record"] = []
        targets["offer_record"] = []
        doc = court.rules["complaint_document_id"]
        if "mark_record" in allowed and not court.s["complaint_mark"]:
            required = court.rules["evidence_foundation"]["complaint_marked_and_live_answer_received"]
            if {"D031081","D031082"}<=seen.keys() and set(required)<=court.returned():
                targets["mark_record"] = [doc]
        if ("offer_record" in allowed and court.s["complaint_mark"] and court.access.visible(DEF,doc) and
                {"D031081","D031082",doc}<=seen.keys() and
                court.rules["complaint_quote_fact_id"] in seen[doc]["fact_ids"]):
            targets["offer_record"] = [doc]
        closed = v.get("closures",{}).get(stage)
        used = {r["count"] for r in v["sufficiency"].values() if r["actor"]==DEF and r["stage"]==stage}
        targets["move_sufficiency"] = sorted(counts.intersection(closed["count_ids"])-used) if closed else []
    else:
        from engine.case063.access import DEFENDANTS
        require(c=="063","wrong recovered court")
        counts = set(v["live_counts"])
        choices = [i["id"] for i in court.instructions if counts&set(i["charge_ids"])]
        targets["request_discovery"] = [x["doc_id"] for x in v["available_requests"]
                                         if court.access.request_open(x["doc_id"])]
        targets["file_motion"] = [k for k in v["available_motion_ids"] if not k.startswith("M063_DIRECT_")
                                  or stage in court.s["closures"] and k.removeprefix("M063_DIRECT_") in counts]
        # The originating side marks this exhibit once. The actual defendants, not
        # counsel, each supply their own separate election in the scheduled callback.
        doc = "D063017"
        targets["mark_record"] = ([doc] if court.access.scope[doc]["stage_id"]==stage and
            doc not in court.access.state["source_available"] else [])
        targets["elect_testimony"] = []
        targets["examine"] = [w for w in targets["examine"] if v["question_topics"].get(w) and
            (w not in DEFENDANTS or DEFENDANTS[w] in counts and court.access.state["elections"].get(w)=="testify")]
        written = [k for k in seen if (p:=court.access.scope.get(k)) and p["stage_id"]==stage
            and p["document_fact_ids"] and p["publication_condition"]["id"] and
            counts.intersection(p["charge_ids"]) and court.access.visible(DEF,k)]
        if written and "offer_exhibit" in allowed:
            v["written_exhibit_targets"] = sorted(written)
            targets["offer_exhibit"].extend(written)
        if court.pending():
            targets["offer_exhibit"] = []
        valid = {}
        for k in targets["object"]:
            item = v["offers"].get(k) or v["arguments"].get(k)
            eligible = counts.intersection([item["charge_id"]]) if item else counts
            if eligible:
                valid[k] = sorted(eligible)
        if valid and "object" in allowed:
            v["objection_counts"] = valid
        targets["object"] = sorted(valid)
    targets["request_instruction"] = choices
    targets["object_instruction"] = sorted(set(choices)&set(targets["object_instruction"]))
    for k in ("ask_judge","opening","closing"):
        targets[k] = sorted(counts)


def fields(c,name):
    spec = controls(c,name)
    if name=="file_motion":
        spec.update(charge_id="current represented charge ID")
    if name=="mark_record":
        spec.update(target="listed record ID. Identification never admits an exhibit.")
    if c=="031":
        if name=="respond_motion":
            spec.update(target="pending motion ID",analysis="optional object with boolean assent for stipulations")
        if name=="file_motion":
            spec["analysis"] = "optional object with boolean assent for stipulations"
        if name=="elect_testimony":
            spec["target"] = "this defendant's listed role ID"
        if name=="offer_record":
            spec.update(use="impeachment",fact_ids="the read quotation ID as a one-element array")
        if name=="move_sufficiency":
            spec.update(analysis="object with record_sha256 from the current closure")
        if name=="object":
            spec.update(fact_ids="optional subset of the challenged portions, as a string array")
    if c=="063" and name=="offer_exhibit":
        spec.update(exam_id="use an own current examination ID for returned fragments",
                    target="for a written source, use the listed document instead of exam_id",
                    fact_ids="required for examinations only. Include the source in documents.")
    return spec

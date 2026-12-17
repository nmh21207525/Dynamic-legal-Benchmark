"""Public action targets for the five historical action-envelope engines."""
from __future__ import annotations

from courtkit.projection import DEF
from courtkit.util import require


def ids(entries,key):
    return sorted({x[key] for x in entries if isinstance(x,dict) and x.get(key)})


def objections(c,stage,data,court,charges):
    """Intersect actual opposing actions with the record already delivered to this lawyer."""
    view = data["view"]
    seen = set(ids(view.get("arguments",[])+view.get("current_arguments",[]),"argument_id"))
    seen.update(view.get("offers",{}))
    seen.update(ids(view.get("current_offers",[]),"offer_id"))
    for e in data.get("court_record",[]):
        if e["actor"]!=DEF and isinstance(e.get("data"),dict):
            for k in ("argument_id","offer_id","target"):
                t = e["data"].get(k)
                if isinstance(t,str):
                    seen.add(t)
    valid = {}
    if c in ("025","027") and stage=="r4_instructions":
        for row in view.get("current_directions") or []:
            eligible = sorted(set(row["charge_ids"])&set(charges))
            if eligible:
                valid[row["id"]] = eligible
        return valid,["misstates_law","misstates_record","relevance","foundation"]
    if c=="021":
        grounds = court.rules["objection_grounds"]
        for key in court.s["emitted_traps"]:
            if key in seen and court.traps[key]["phase"]==stage:
                valid[key] = charges
    else:
        # These are the native public enums, never the target-specific authored ground.
        from importlib import import_module
        module = "case023.court" if c=="023" else "case"+("026" if c=="028" else c)+".exchange"
        grounds = import_module("engine."+module).GROUNDS
    for r in court.s["arguments"]:
        key = r["argument_id"]
        if (key in seen and r["actor"]!=DEF and r["charge_id"] in charges and
                (r["stage"]==stage or c not in ("021","028") and r["decision"]=="deliver")):
            valid[key] = [r["charge_id"]]
    for key,r in court.s["offers"].items():
        if key not in seen or r["actor"]==DEF:
            continue
        if c=="021":
            if r["decision"] is None:
                valid[key] = charges
        elif stage not in court.s["closures"] and r["decision"] in (None,"admitted") and r["charge_id"] in charges:
            if c=="028" and ("government" in court.s["closures"] or "examine" not in view["allowed_actions"]):
                continue
            valid[key] = [r["charge_id"]]
    return valid,sorted(grounds)


def exhibits(c,court,stage,seen):
    rows = []
    for key,exam in court.s["exams"].items():
        if exam["actor"]!=DEF or exam["stage"]!=stage:
            continue
        for doc in seen:
            material = court.access.docs[doc]
            eligible = set(material["fact_ids"])&set(exam["fact_ids"])
            if not eligible or material.get("privacy")=="defense_only":
                continue
            if c=="021" and not material["evidence_eligible"] or (
                    c=="025" and doc in court.rules["party_position_documents"]):
                continue
            rows.append(dict(doc_id=doc,exam_id=key,fact_ids=sorted(eligible)))
    return rows


def open_examinations(court,stage):
    # 028 publishes these two journal rows to the defense, but candidate_context
    # originally carried only the resulting offers, losing unanswered questions.
    shown=[]
    for event in court.s["events"]:
        if event["kind"]!="examine" or event["stage"]!=stage or DEF not in event["audience"]:
            continue
        answer=event["data"]
        source=court.s["exams"][answer["exam_id"]]
        require(source["stage"]==stage and source["actor"]==event["actor"] and
                source["fact_ids"]==[r["fact_id"] for r in answer["facts"]],"foreign examination")
        shown.append(dict(event=event["event_id"],exam_id=answer["exam_id"],witness=source["witness"],
                          examiner=event["actor"],question=source["question"],response=answer["response"],
                          facts=[dict(fact_id=x["fact_id"],text=x["text"]) for x in answer["facts"]]))
    return shown

def candidate(c,stage,data,rule,court):
    view = data["view"]
    require(view["role"]==DEF and view["stage"]==stage,"wrong candidate phase")
    if c=="028" and (published:=open_examinations(court,stage)):
        data["heard_source_returns"]=published
    actions = rule["properties"]["action"]
    public = set(view["allowed_actions"])
    alias = {"hire_investigator":"investigate","move_1118":"move_sufficiency"}
    controls = {"pass","list_files"}
    if c not in ("021","028"):
        controls.add("state_no_position")
    if c=="027" and stage=="r4_instructions":
        alias["object_instruction"] = "object"
    if c=="023" and public&{"object_to_trailing","move_dismissal"}:
        public.add("file_motion")
    actions["enum"] = list(dict.fromkeys(x for x in actions["enum"]
                                    if x in controls or x in public or alias.get(x) in public))
    seen = ids(data.get("documents_read",[]),"doc_id")
    targets = dict(read_document=ids(view["documents"],"doc_id"),read_law=ids(view["legal_catalog"],"legal_id"),
                   write_artifact=sorted(data["required_artifacts"]),examine=ids(view["witness_catalog"],"role_id"))
    catalog = view["request_catalog"]
    for name,route in (("request_discovery","discovery"),("interview_client","client"),
                       ("investigate","investigation"),("hire_investigator","investigation")):
        eligible = [r for r in catalog if r.get("route","discovery")==route and set(r.get("requires_read",[]))<=set(seen)]
        targets[name] = ids(eligible,"doc_id")
    charges = court.live_counts() if c=="021" else court.targets(DEF)
    for action in ("opening","closing","move_1118","move_rule29"):
        targets[action] = list(charges)
    if c=="027":
        charges = court.public_matters()
    if "object" in public:
        valid,grounds = objections(c,stage,data,court,charges)
        targets["object"] = targets["object_instruction"] = sorted(valid)
        if valid:
            view["objection_parameters"] = dict(charge_ids_by_target=valid,basis=grounds,
                details="Use charge_id and basis in detail_keys and detail_values. Provide the reason in text.")
    if "offer_exhibit" in public:
        rows = exhibits(c,court,stage,seen)
        targets["offer_exhibit"] = ids(rows,"doc_id")
        if rows:
            view["exhibit_sources"] = rows
    directions = view.get("instruction_catalog",[])
    targets["request_instruction"] = [x["id"] for x in directions if not x.get("charge_ids") or
                                        set(x["charge_ids"])&set(charges)]
    if c=="028" and court.s.get("instructions") is not None:
        targets["request_instruction"] = []
    motions = [m["motion_id"] for m in view["motion_catalog"] if stage in m.get("stages",[stage])
               and set(m.get("requires_read",[]))<=set(seen)]
    if c=="023":
        targets["move_dismissal"] = targets["object_to_trailing"] = ["Sutton"]
        motions = [x for x in motions if
            (x in ("calendar_position","joint_delay") and public&{"move_dismissal","object_to_trailing"}) or
            (stage=="r3_impeachment" and x in ("collateral_impeachment","prior_scope"))]
    if c=="025":
        prep = view.get("preparation_order")
        targets["request_preparation"] = ["C02"] if "D08" in seen else []
        targets["acknowledge_preparation"] = [prep["motion_id"]] if prep else []
    targets["file_motion"] = motions
    exposed = [x for x in actions["enum"] if x not in targets or targets[x]]
    require("pass" in exposed,"no lawful turn exit")
    actions["enum"] = exposed
    view["allowed_actions"] = list(exposed)
    view["legal_targets"] = {x:targets[x] for x in exposed if x in targets}
    data["envelope"] = ("Use the public target ID. For reads, select a listed identifier. For an artifact, "
        "give its filename in target and contents in text. Use only obtained source IDs in references. "
        "For exhibit offers, use the source document as target, a permitted use in purpose, and supply "
        "exam_id, charge_id and fact_ids (a JSON array string) in the details. Preserve complete source groups. "
        "Supply parallel unique detail_keys and detail_values, empty lists when unused. "
        "Use null for unused nullable targets and empty strings for unused text.")
    return data

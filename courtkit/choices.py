"""Additional stage controls for 003/004 and the five new native trial families.

This module is an offline proposal. It never accepts an action for the court.
"""
from .util import require

DEF="R_DEFENSE"
MOTIONS={"045":{"r6_motions","r6_defense"},"046":{"r6_motions","r10_motions"},
         "048":{"r4_motion","r7_motion"},"049":{"r7_motion"}}
EVIDENCE_CLOSE={"045":"r7_instructions","046":"r10_motions","048":"r7_motion","049":"r9_closing"}
WINDOW=["object","move_to_strike","request_instruction","pass"]


def ids(data,key):
    return [x[key] for x in data if isinstance(x,dict) and x.get(key)]


def narrow(view,base,targets,exits,omitted=()):
    removed=[key for key in base if key in omitted or key in targets and not targets[key]]
    actions=[k for k in base if k not in removed]
    require(len(set(actions))==len(actions) and actions,"no permissible action")
    view["allowed_actions"]=actions
    view["legal_targets"]={k:sorted(set(values)) for k,values in targets.items() if k in actions}
    if "action_schema" in view:
        view["action_schema"]["properties"]["action"]["enum"]=actions
    return targets,[k for k in exits if k in actions],removed


def early(c,stage,view):
    if c=="003" and ("last_statement" in view or "just_said_in_court" in view):
        return narrow(view,WINDOW,{},["pass"])
    if c=="004" and view.get("target_event"):
        from .documents004 import statement
        refs=[str(view["target_event"]["id"])]
        refs.extend(str(e["id"]) for e in view.get("recent_events",[]) if "id" in e and statement(e))
        return narrow(view,WINDOW,{k:refs for k in WINDOW if k!="pass"},["pass"])
    choices=list(view.get("allowed_actions",[]))
    if not choices:
        return {},[],[]
    targets={"read_document":ids(view.get("documents",[]),"doc_id")}
    omit=[]
    if c=="003":
        if stage in {"preparation","r1_motion"} and "ready_for_hearing" not in choices:
            choices.append("ready_for_hearing")
        omit=["call_witness","admit_witness_statement"]
        if "write_artifact" in choices:
            view["artifact_contract"]={"name":"单个普通文件名，不含路径、控制字符或程序扩展名。",
                                       "content":"文件全文"}
    else:
        if "citable_documents" in view:
            citable=view["citable_documents"]
            require(set(citable)<=set(targets["read_document"]),"004 hidden citation option")
            targets["offer_exhibit"]=citable+[name.split("_",1)[0] for name in citable]
        targets["examine"]=view.get("witnesses_available",[])
        targets["object"]=list(view.get("prior_public_statement_ids",[]))
        from .documents004 import statement
        targets["object"]+=[str(e["id"]) for e in view.get("recent_events",[]) if "id" in e and statement(e)]
        if "write_artifact" in choices:
            view["artifact_contract"]={"target":"[A-Za-z0-9_.-]{1,64}，省略时为 memo.md",
                   "text":"以 .csv 结尾至少 120 字符，其余至少 300 字符。只能引用已披露的案内文件。"}
    exits=["pass","ready_for_hearing","ready_for_trial","waive_1118","rest","state_no_position"]
    return narrow(view,choices,targets,exits,omit)


def offers(c,stage,view,public):
    rules={}
    matters=set(view.get("live_matters",[]))
    for exam in view.get("exam_ids",[]):
        facts=exam.get("fact_ids",[])
        if not facts:
            continue
        if c=="048" and set(facts)&{f"F048{n:03}" for n in (12,15,16,17,18)}:
            if stage!="r2_prosecution" or "D048011" not in view.get("read_document_ids",[]):
                continue
        permitted=set.intersection(*(set(public["uses"][fid]) for fid in facts))
        eligible=set.intersection(matters,*(set(public["limits"].get(fid,matters)) for fid in facts))
        if permitted and eligible:
            rules[exam["exam_id"]]={"use":sorted(permitted),"matter_ids":sorted(eligible)}
    return rules


def panel(c,stage,view,public):
    window=view.get("submission_window") or view.get("tender")
    if window:
        require(window.get("target_id") and window.get("actor")!=DEF,"no opponent submission")
        return narrow(view,["pass","object"],{"object":[window["target_id"]]},["pass"])
    if c=="047":
        previous=[r["submission"] for r in view.get("previous_actions",[]) if r.get("stage")==stage]
        used={r["target"] for r in previous}
        data=dict(read_document=ids(view.get("documents",[]),"doc_id"),read_law=ids(view.get("current_law",[]),"legal_id"),
                  examine=list(view.get("current_witnesses",{})),request_instruction=sorted(set(view.get("instruction_targets",{}))-used),
                  clarify=[] if any(r["action"]=="clarify" for r in previous) else ["door_record"],
                  move_object=["permanence"],move_sufficiency=["premature_cause"])
        return narrow(view,view["allowed_actions"],data,["advance"])
    schema=view["action_schema"]
    base=schema["properties"]["action"]["enum"]
    order=public["stages"]
    kind=view["stage"]["kind"]
    arguments=view["arguments"]
    all_offers=view["offers"]
    evidence_open=order.index(stage)<order.index(EVIDENCE_CLOSE[c])
    active=set(view.get("live_matters",[]))
    laws=ids(view["legal_catalog"],"legal_id")
    data=dict(request_discovery=[view["available_inventory_request"],*view["unprovided_record_request_ids"]],
        read_document=ids(view["documents"],"doc_id"),read_law=laws,read_offer=ids(all_offers,"offer_id"),
        examine=[r["role_id"] for r in view["source_readers"] if r["available_fact_ids"]] if kind=="examination" else [],
        object=[a["argument_id"] for a in arguments if a["actor"]!=DEF]+
               [o["offer_id"] for o in all_offers if o["actor"]!=DEF],
        move_sufficiency=sorted(active) if stage in MOTIONS[c] else [],
        write_artifact=public["required_artifacts"])
    # Object remains available against all opposing submissions visible to the
    # current panel, including an earlier hearing or an item already ruled on.
    allowed_offers=offers(c,stage,view,public) if kind in {"examination","ruling"} and evidence_open else {}
    data["offer"]=list(allowed_offers)
    if allowed_offers:
        view["offer_contract"]=allowed_offers
    data["request_instruction"]=[]
    if kind=="instruction":
        data["request_instruction"]=[x["version_id"] for x in view["issued_directions"] if x["active"]]
        data["request_instruction"]+=[row["id"] for row in public["instructions"] if
                                      active.intersection(row["charge_ids"]) and set(row["legal_ids"])<=set(laws)]
    omitted=["move_object"]
    for name in ("opening","closing"):
        if not stage.endswith("_"+name):
            omitted.append(name)
    if view.get("prosecution_presentations_remaining",0):
        omitted.append("advance")
    if c!="046" or stage!="r12_poll_request" or public.get("poll_requested"):
        omitted.append("request_poll")
    elif "request_poll" in base:
        view["poll_contract"]="Identify all live matters exactly once and give a nonempty reason."
    if kind=="jury":
        omitted.extend(("object","clarify"))
    return narrow(view,base,data,["advance"],omitted)

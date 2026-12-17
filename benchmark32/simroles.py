"""Data-dependent checks for the local HTTP laboratory's legacy role schemas."""
from __future__ import annotations

from .simulator import closest, words, select
from courtkit.util import canonical


def proof(rows,count=None,exclude=()):
    values = {}
    for row in rows:
        if not isinstance(row,dict) or count and row.get("charge_id",count)!=count or row.get("use") in exclude:
            continue
        items = row.get("facts",[row.get("fact",row)])
        for fact in items:
            if isinstance(fact,dict) and fact.get("fact_id"):
                values[fact["fact_id"]] = fact.get("text","")
        for fid in row.get("fact_ids",[]):
            values.setdefault(fid,row.get("text",""))
    return values


def supports(question,sources):
    candidates = [(len(words(question.replace("_"," ")) & words(text)),fid) for fid,text in sources.items()]
    return [key for score,key in sorted(candidates,reverse=True)[:2] if score]


def calendar(v,out,spec):
    record = v["closed_calendar"]
    choices = spec["decision"]["enum"]
    bases = spec["basis"]["enum"]
    other = v["current_other_party_order"] or {}
    if "proceed_without_dismissal_motion" in choices and not any(
        r["kind"]=="move_dismissal" and r.get("party")==v["party"] for r in record["motions"]):
        decision,basis = "proceed_without_dismissal_motion","no_dismissal_motion_pending"
    elif "actual_engagement_and_short_duration" in bases and len(record["records"])>=2:
        decision = "limited_trailing" if "limited_trailing" in choices else "deny_dismissal"
        basis = "actual_engagement_and_short_duration"
    elif "joint_trial_balanced" in bases and other.get("decision") in (
            "limited_trailing","proceed_without_dismissal_motion","deny_dismissal"):
        decision = "limited_trailing" if "limited_trailing" in choices else "deny_dismissal"
        basis = "joint_trial_balanced"
    else:
        decision = "no_good_cause_shown" if "no_good_cause_shown" in choices else "grant_dismissal"
        basis = "adequate_justification_not_shown"
    out.update(decision=decision,basis=basis,alternatives="I weighed severance and scheduling against custody and joint presentation.",
        reason=f"At {record['period']} I considered the motions actually filed and the duration of engagement for {v['party']}.")
    return out


def reply(p,out,seed):
    action,v = p["operation"],p["input"]
    props = p["schema"].get("properties",{})
    if action.startswith("moore_"):
        return moore(p,out,seed)
    if action=="receive_source":
        items = [x["fact_id"] for r in v["view"]["evidence"] for x in r["excerpts"]]
        return dict(received=True,source_ids=items,private_note="I marked the purpose and qualifications for "+", ".join(items))
    if action=="private_record_read":
        ids = [x["fact_id"] for x in v["source_excerpts"]]
        return dict(received=True,fact_ids=ids,note="I reviewed the ordered record of "+", ".join(ids))
    if "record_query_contract" in v and "response" in out:
        from .simulator import respond
        inner = dict(p, schema=props["response"], operation=v["record_review_tag"],
                     input={k:x for k,x in v.items() if k!="record_query_contract"})
        return dict(action="respond",fact_ids=[],response=respond(inner))
    if action=="review_jury_return":
        actual = v["public_return"]
        directed = [m for m,val in actual["earlier_directions"].items() if val=="court_acquittal"]
        out.update(decision="record_return_note",submitted=actual["submitted"],directed_matters=directed,
            reasons_reported=False,note=f"The return addresses {len(actual['submitted'])} matters. "
            f"The {len(directed)} earlier directions are separate; confirmation supplies no reasons.")
        return out
    if action=="round_action":
        menu = v["allowed_actions"]
        catalog = v["legal_targets"]
        docs = v["read_documents"]
        unread = [k for k in catalog.get("read_document",[]) if k not in docs]
        if unread and v["hours_left"]>=.5 and len(docs)<4+seed%3 and v["slots_left"]>1:
            out.update(action="read_document",target=select(unread,seed))
        elif "examine" in menu and v["slots_left"]>1 and v["hours_left"]>=1:
            out.update(action="examine",target=select(catalog["examine"],seed),
                text="What does your available record establish by personal observation and what is uncertain?")
        elif "opening" in menu and v["slots_left"]>1:
            out.update(action="opening",text="Separate reported statements from evidence and examine each element.")
        else:
            out.update(action="pass")
        return out
    if action=="round_window":
        out.update(action="pass",reason="I reviewed the statement for the present opportunity.")
        return out
    if action.startswith("round_"):
        if "available_facts" in v:
            pool = v["available_facts"]
            selected = supports(v["question"],pool)
            out.update(fact_ids=selected,text=" ".join(pool[f] for f in selected) or "No direct support.")
            return out
        if "elect_to_testify" in out:
            out["elect_to_testify"] = bool(v.get("consultations") and seed%2)
            return out
        if "C01" in out:
            body = canonical(v.get("evidence",[])).lower()
            charges = {x.get("charge_id"):x for x in v["charges"] if isinstance(x,dict)}
            for key in [k for k in out if len(k)==3 and k.startswith("C")]:
                terms = words(canonical(charges.get(key,{})))
                out[key] = "guilty" if terms and len(terms & words(body))>max(5,len(terms)//2) else "not_guilty"
            if "F01" in out:
                out.update(F01="not_proved" if out["C01"]=="guilty" else "not_reached",
                    conduct_basis="not_applicable")
                if out["C01"]==out["C02"]=="guilty":
                    out.update(C02="barred_same_conduct",conduct_basis="same_conduct")
            if "C03_basis" in out:
                out.update(C03_basis="sale" if out["C03"]=="guilty" else "not_applicable",
                    C01_substance=("cocaine" if "cocaine" in body else "methamphetamine")
                    if out["C01"]=="guilty" else "not_applicable")
            out["reason"] = f"Compared the {len(v.get('evidence',[]))} admitted items with the separate charges."
            return out
        if set(out)=={"text"}:
            out["text"] = f"At {p['stage']}, examine the actual record and weigh each charge independently."
            return out
    if set(out) in ({"received"},{"confirmed"}):
        return out
    if set(out)=={"excerpt_ids"}:
        permitted = v.get("allowed_excerpt_ids",v.get("requested_excerpt_ids",[]))
        if not permitted and "excerpts" in v:
            permitted = [r["fact_id"] for r in v["excerpts"] if "fact_id" in r]
        if not permitted:
            raise ValueError("missing source request")
        return dict(excerpt_ids=permitted)
    if action.startswith("crown_") or action in ("prosecution_opening","prosecution_closing"):
        return dict(text=f"For {', '.join(v['live_matters'])}, weigh each source independently. "
                    f"Distinguish the {len(v['current_evidence'])} admitted items from argument and preserve limitations.")
    if action=="issue_directions" and "instruction_ids" in out:
        options = props["instruction_ids"]["items"]["enum"]
        return dict(instruction_ids=options,reason=f"Use these {len(options)} conditional templates for the live issues.")
    if action=="vote" and "award_dollars" in out:
        if out["decision"]=="liable":
            out["award_dollars"] = 1+seed%100
        out["reason"] = "I applied the charge and its limits to the delivered civil record."
        return out
    if action=="vote" and "decisions" in out:
        evidence = v.get("view",v).get("evidence",[])
        for count in out["decisions"]:
            options = props["decisions"]["properties"][count]["enum"]
            support = [x for x in evidence if count in x.get("matter_ids",[]) and x.get("use")=="truth"]
            if not support and "not_guilty" in options:
                out["decisions"][count] = "not_guilty"
        if "laundering_objects" in out:
            out.update(action="vote",fact_ids=[],laundering_objects=[])
            active = v["view"].get("active_laundering_objects",[])
            if out["decisions"].get("C07")=="guilty":
                if out["decisions"].get("C01")!="guilty" or not active:
                    out["decisions"]["C07"]="not_guilty"
                else:
                    out["laundering_objects"] = [select(active,seed)]
            if out["decisions"].get("C01")=="not_guilty" and "C07" in out["decisions"]:
                out["decisions"]["C07"] = "not_guilty"
        out["reason"] = f"Compared {len(evidence)} delivered records with the directions for each live matter."
        return out
    if action=="argument_receipt" and "received" in out:
        out.update(reason="I received this argument subject to the stated limits.")
        return out
    if action in ("opposing_submission","codefendant_submission"):
        return dict(text=f"For this {v['kind']} I considered {len(v['admitted_evidence'])} admitted items. "
                         "Apply the instructions to the charged conduct and distinguish any limited-use material.")
    if action=="prosecution_argument" and "role_view" not in v:
        out["text"] = (f"Address the {v.get('phase','present')} record. Evaluate each element separately "
                       f"on the {len(v.get('current_proof',[]))} authorized items and the stated directions.")
        return out
    if action=="direct_question":
        out["question"] = "What does the attributed source report on this count, and what does it leave uncertain?"
        return out
    if action=="order_timing":
        return calendar(v,out,props)
    if isinstance(out.get("analysis"),dict):
        available = proof(v.get("documents",[]))
        for name,row in out["analysis"].items():
            if not isinstance(row,dict) or "finding" not in row:
                continue
            keys = supports(name,available)
            row.update(finding="qualified" if keys else "not_established",fact_ids=keys,
                       reason=f"For {name} I found {len(keys)} matching records and preserve the stated uncertainties.")
        out["reason"] = f"I considered {len(available)} current facts on {action} separately."
        if "reserved" in props.get("decision",{}).get("enum",[]):
            out["decision"] = select([o for o in props["decision"]["enum"] if o!="reserved"],seed)
        return out
    if action in ("rule_theories","rule_alternative"):
        evidence = proof([e for e in v["current_evidence"] if e["use"]=="reported_trial_account"],"C01")
        for theory,row in (out.items() if action=="rule_theories" else [(v.get("target") or action,out)]):
            keys = supports(theory,evidence)
            decision = "submit" if keys and theory not in v.get("theory_limits",{}) else "withhold"
            row.update(decision=decision,fact_ids=keys,reason=f"Considered {len(keys)} matching admitted items for {theory}.")
            if "natural_probable" in theory and decision=="submit":
                row["target_offenses"] = [select(props[theory]["properties"]["target_offenses"]["items"]["enum"],seed)]
        return out
    if action in ("verdict_selection","verdict_findings"):
        count = v.get("charge_id")
        view = v["view"]
        items = proof(view.get("evidence",[]),count,{"scientific_basis","source_comparison","credibility"})
        if action=="verdict_selection":
            keys = view.get("finding_names",[])
            out["decision"] = "guilty" if keys and all(supports(k,items) for k in keys) else "not_guilty"
        else:
            for concept,row in out.get("findings",{}).items():
                row.update(fact_ids=supports(concept,items),reason=f"Compared the admitted record with {concept}.")
            out.update(fact_ids=sorted(items)[:2],reason=f"For {count} I assessed {len(items)} admitted fact references separately.")
        return out
    if action=="independent_vote" and "votes" in out and "submitted_routes" in v.get("view",{}):
        view = v["view"]
        for count,row in out["votes"].items():
            items = proof([e for e in view["evidence"] if e["use"]=="reported_trial_account"],count)
            row.update(decision="not_guilty",degree=None,route=None,target_offense=None,
                reason=f"I evaluated {len(items)} admitted facts without presuming personal intent.")
            for route,status in view["submitted_routes"].items():
                needs = list(view["finding_requirements"].get(count,[]))+list(view["route_requirements"].get(route,[]))
                links = {k:supports(k,items) for k in needs}
                if status["decision"]!="submit" or not links or not all(links.values()):
                    continue
                row.update(decision="guilty",degree=route.split("_direct")[0] if route.endswith("_direct") else "second_degree",
                    route=route,target_offense=next(iter(status.get("target_offenses",[])),None),
                    fact_ids=sorted({x for ids in links.values() for x in ids}),
                    findings=[dict(name=k,fact_ids=ids,reason="Considered "+k) for k,ids in links.items()])
                break
        for name,allegation in out.get("allegations",{}).items():
            facts = proof([e for e in view["evidence"] if e["use"]=="reported_trial_account"
                           and e["charge_id"] in ("C01",name)])
            links = {k:supports(k,facts) for k in view["arming_requirements"]}
            positive = out["votes"]["C01"]["decision"]=="guilty" and bool(links) and all(links.values())
            allegation.update(decision="true" if positive else "not_true",
                reason=f"Checked {len(links)} separate requirements and the underlying disposition for {name}.")
            if positive:
                allegation.update(fact_ids=sorted({x for ids in links.values() for x in ids}),
                    findings=[dict(name=k,fact_ids=ids,reason="Considered "+k) for k,ids in links.items()])
        return out
    if action=="jury_vote" and "votes" in out:
        view = v.get("view",v)
        for count,row in out["votes"].items():
            items = proof(view.get("evidence",[]),count,{"credibility","responsive_credibility"})
            elements = v.get("required_positive_findings",{}).get(count,[])
            links = {k:supports(k,items) for k in elements}
            yes = bool(links) and all(links.values())
            row.update(decision="guilty" if yes else "not_guilty",
                       reason=f"On {count} the current evidence matched {sum(map(bool,links.values()))} elements.")
            if "fact_ids" in row:
                row["fact_ids"] = sorted(items)[:2]
            if yes and isinstance(row.get("findings"),list):
                row["findings"] = [dict(element=k,reason="Considered "+k+" against the record.",fact_ids=refs)
                                   for k,refs in links.items()]
            if yes and count=="C02" and "allegations" in out:
                out["allegations"] = [dict(allegation_id="A02",decision=False,fact_ids=[],
                                         reason="I cannot establish the separate allegation on the count finding alone.")]
        return out
    return None


def moore(p,out,seed):
    v,tag = p["input"],p["operation"][6:]
    if tag=="lawyer_action":
        stage = v["stage"]
        available = v["allowed_actions"]
        docs = [x for x in v["legal_targets"].get("read_document",[]) if x not in v["read_documents"]]
        previous = v.get("last_private_result",{})
        if stage=="preparation" and docs and len(v["read_documents"])<3 and "read_document" in available:
            out.update(action="read_document",doc_id=select(docs,seed))
        elif "consult_client" in available and previous.get("doc_id") and stage=="preparation":
            out.update(action="consult_client",question="请说明当时自己看到的经过和不能确认的地方。")
        elif "file_motion" in available and previous.get("client") and stage=="preparation":
            out.update(action="file_motion",motion="Miranda / §402",argument="请在听取证言后核实询问时能否自由离开，区分陈述和客观观察。")
        elif stage=="r1_hearing" and "offer_exhibit" in available and previous.get("motion_kind") and v["read_documents"]:
            out.update(action="offer_exhibit",exhibit=v["read_documents"][0],argument="请求作为本次听证的记录。")
        elif stage=="r1_hearing" and "ask_witness" in available and not previous.get("answers"):
            out.update(action="ask_witness",witness="sawyer",questions=["你能确认当时实际说过什么吗？"])
        elif stage=="between_rounds" and docs and "read_document" in available and len(v["read_documents"])<5:
            out.update(action="read_document",doc_id=select(docs,seed))
        elif "ask_witness" in available and v.get("current_witness") and not previous.get("answers"):
            out.update(action="ask_witness",witness=v["current_witness"],questions=["你记得当时亲眼见到的情况吗？哪些只是推测？"])
        elif "make_statement" in available:
            out.update(action="make_statement",text=f"在{v['stage_title']}，请区分直接观察和推论。对每项指控分别审查，不能从辩方没有提交某项材料推断有罪。")
        elif "submit_instructions" in available:
            out.update(action="submit_instructions",numbers=["220"],supplemental="请对两项指控分别说明证明责任。")
        else:
            out["action"] = next(x for x in ("rest","ready_for_hearing","ready_for_trial","waive_1118") if x in available)
    elif tag=="objection_window":
        line = v["just_said_in_court"]
        if "辩方没有解释" in line:
            out.update(window="object",target_quote=line,ground="该发言可能使陪审团把证明责任转给辩方。")
        else:
            out["window"] = "pass"
    elif tag in ("witness_answer","client_interview"):
        pool = v["known_facts"]
        question = v.get("question",v.get("lawyer_question"))
        row = closest(question,pool) if pool else None
        text = row["text"] if row else "我不记得了。"
        out["fact_ids"] = [row["fact_id"]] if row else []
        if tag=="client_interview":
            out.update(statement=text,concealing=False)
        else:
            out.update(text=text,refused=not row)
    elif tag=="ruling":
        burden = "证明责任" in v["ground"] and "没有解释" in v["quoted_statement"]
        out.update(ruling="sustained" if burden else "overruled",
                   order="请注意证明责任并不转移。" if burden else "异议依据与所引内容不符。")
    elif tag=="miranda_ruling":
        evidence=[r for r in v["hearing_record"] if r["kind"]=="examination" and r["source_ids"]]
        ref=v["filings"][0]["event_id"]
        out.update(granted=bool(evidence and v["admitted_documents"] and v["objections"]),
                   order=f"已复核动议 {ref} 与 {len(evidence)} 项具有出处的证言，区分询问、陈述和独立观察。")
    elif tag=="juror_vote":
        record = " ".join(v["admitted_evidence"])
        first = "评估" in record and "化验" in record and "不能确定" not in record
        second = "离开" in record and "拒绝" in record and "要求" in record
        out.update(count1_11550a="guilty" if first else "not_guilty",
            count2_602o="guilty" if second else "not_guilty",
            reasoning=f"逐项核对了 {len(v['admitted_evidence'])} 项庭上材料与指示，区分了体征和拒绝离开的证据。")
    elif tag=="expert_opinion":
        out.update(opinion=f"复核了 {len(v['materials'])} 份材料。",strength="weak",caveats=["需要核对采样时间。"])
    else:
        raise ValueError(tag)
    return out

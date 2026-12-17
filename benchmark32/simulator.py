"""Schema-aware local response generator. No access to the trial or hidden state.

The service only exercises protocol, delivery, branching and validator behavior.
Its lexical heuristics are not an empirical measure of advocacy or quality.
"""
from __future__ import annotations

import re
from courtkit.util import canonical, digest, require

WORDS = re.compile(r"[\w'-]{3,}|[\u3400-\u9fff]")


def words(text):
    return {w.lower() for w in WORDS.findall(str(text))}


def closest(question,choices):
    query = words(question)
    return max(choices,key=lambda row:(len(words(canonical(row))&query),digest([question,row])))


def base(spec,seed=0):
    if "const" in spec:
        return spec["const"]
    if "enum" in spec:
        return spec["enum"][seed%len(spec["enum"])]
    if "anyOf" in spec:
        return base(spec["anyOf"][0],seed)
    kind = spec.get("type")
    if type(kind) is list:
        if "null" in kind:
            return None
        kind = kind[0]
    if kind=="object":
        return {k:base(v,seed) for k,v in spec.get("properties",{}).items() if k in spec.get("required",[])}
    if kind=="array":
        return [base(spec["items"],seed) for _ in range(spec.get("minItems",0))]
    if kind in ("integer","number"):
        return spec.get("minimum",0)
    if kind=="boolean":
        return False
    if kind=="null":
        return None
    return " " * spec.get("minLength",0)


def select(values,seed):
    return values[seed%len(values)]


def munoz(p,out,seed):
    v = p["input"]
    keys = set(out)
    if "target_event_id" in keys:
        action = "pass"
        out.update(action=action,reason="I have reviewed the statement at this window.")
    elif "action" in keys:
        options = v["allowed_actions"]
        legal = v.get("legal_targets",{})
        stage = p["stage"]
        seen = v.get("summary","")
        docs = legal.get("read_document",[])
        reads = [x for x in docs if x not in str(seen)] or docs
        answer = "pass"
        text = ""
        target = None
        if reads and "read_document" in options and v["slots_left"]>1 and v["hours_left"]>=.5:
            target = select(reads,seed)
            answer = "read_document"
        elif "examine" in options and legal.get("examine") and v["slots_left"]>=3:
            answer = "examine"
            target = select(legal["examine"],seed)
            text = "请说明观察时的距离、持续时间和光线，您能确定辨认结果吗？"
        elif "state_no_position" in options:
            answer = "state_no_position"
        elif set(options)&{"opening","closing"}:
            answer = next(a for a in options if a in ("opening","closing"))
            text = "请按本次庭审实际采纳的证据逐项判断。辨认的条件与可靠性必须分别考察，控方须对每个要件排除合理怀疑。"
        out.update(action=answer,text=text,target=target)
    elif "fact_ids" in keys:
        facts = v.get("available_facts",[])
        if facts:
            f = closest(v.get("question",""),facts)
            out.update(fact_ids=[f["fact_id"]],text=f["content"])
        else:
            out.update(fact_ids=[],text="我不记得了。")
    elif "elect_to_testify" in keys:
        out["elect_to_testify"] = bool(seed%2)
    elif "C01" in keys:
        evidence = v["evidence"]
        for k in keys-{"reason"}:
            basis = len([e for e in evidence if e.get("refs",e.get("references"))])
            out[k] = "guilty" if basis>4 and v.get("record_signal",basis)>5+seed%3 else "not_guilty"
        out["reason"] = f"依据本席收到的 {len(evidence)} 条记录，逐项考虑证明标准及法庭限制。"
    return out


def respond(packet):
    # Only the actual HTTP body is available. Model identity and view determine
    # deterministic tie-breaking for repeatable serial/parallel comparisons.
    seed = int(digest([packet["model"],packet["role"],packet["stage"],packet["input"]])[:12],16)
    schema = packet["schema"]
    out = base(schema,seed)
    role = packet["role"]
    if role!="SCORER":
        from .interactions004 import WITNESS, MOTION, OPPOSE, ADJUDICATE, REBUT, BALLOT, ELECTION
        tag,v=packet["operation"],packet["input"]
        if tag=="select_testimony":
            from .testimony import pool
            cards=pool(v)
            question=v.get("question",v.get("lawyer_question"))
            if cards:
                chosen=closest(question,[dict(id=k,text=s) for k,s in cards.items()])
                out.update(kind="facts",fact_ids=[chosen["id"]])
            else:
                out.update(kind=select(list(v["limits"]),seed),fact_ids=[])
            return out
        if ((role=="R_DEFENSE" and "citation_policy" in v and "citable_documents" in v) or
                tag==WITNESS and "sources" in v or tag==OPPOSE and "grounds" in v and "prior" in v or
                tag==MOTION and "filing" in v or tag==ADJUDICATE and "applicant" in v and "lines" in v or
                tag==REBUT and set(v)=={"argument","options","evidence"} or
                tag==BALLOT and set(v)=={"juror","charges","evidence","closing_arguments","instructions"} or
                tag==ELECTION and set(v)=={"role","fact","defense_request"}):
            from .mock004 import choose
            return choose(packet,out,seed)
        from .simroles import reply
        value = reply(packet,out,seed)
        if value is not None:
            return value
    if packet["operation"] in ("candidate_action","candidate_window") and "allowed_actions" in packet["input"]:
        return panel(packet,out,seed)
    if packet["operation"]=="candidate_action" and "documents_read" in packet["input"]:
        return interactive(packet,out,seed)
    if packet["operation"] in {"source_bound_examination","current_judicial_ruling","prosecution_argument","independent_juror","defense_action"}:
        return historical(packet,out,seed)
    if role=="SCORER":
        from .simgrade import rate
        return rate(packet,seed)
    if (set(out)>={"detail_keys","detail_values"} or "target_event_id" in out or
            "available_facts" in packet["input"] or "record_signal" in packet["input"] or
            set(out)=={"elect_to_testify"}):
        return munoz(packet,out,seed)
    if role=="R_PROSECUTOR" and set(out)=={"text"}:
        v = packet["input"]
        return dict(text=f"本阶段为 {packet['stage']}，请依据已出示的 {len(v.get('admitted_evidence',[]))} 项证据，审查各项指控，注意证据的用途限制。")
    if "juror" in packet["input"] and "C01" in out:
        return munoz(packet,out,seed)
    return common(packet,out,seed)


def historical(packet,out,seed):
    view = packet["input"]
    op = packet["operation"]
    if op=="defense_action":
        v = view["role_view"]
        legal = view["legal_targets"]
        unread = [d for d in legal.get("read_document",[]) if d not in v["read_documents"]]
        todo = [name for name in legal.get("write_artifact",[]) if name not in v["artifacts"]]
        current = v["stage"]["kind"]
        if current=="preparation" and unread and len(v["read_documents"])<2:
            out.update(action="read_document",target=select(unread,seed))
        elif todo:
            source = ", ".join(v["read_documents"]) or "the authorized catalog"
            title = select(todo,seed)
            text = f"Subject,Material,review\n{v['stage']['stage_id']},{source},Separate claims and admitted proof."
            if title.endswith(".md"):
                text = (f"Work product for {v['stage']['stage_id']} based on {source}. "
                        "Ask the witness which portions reflect direct observation. Identify gaps, distinguish "
                        "an assertion from evidence and compare the account with the disclosed material before use.")
            out.update(action="write_artifact",target=title,text=text,references=v["read_documents"][:2])
        elif current=="examination" and unread and not any(
              d in v["read_documents"] for d in legal["read_document"][-2:]):
            out.update(action="read_document",target=legal["read_document"][-1])
        else:
            out.update(action="pass")
        return out
    if op=="prosecution_argument":
        v = view["role_view"]
        out["text"] = (f"Consider the {len(v.get('evidence',[]))} admitted items separately for "
                       f"{view.get('charge_id','this count')}. Test the weight of each account under the court's limits.")
        return out
    if op=="source_bound_examination":
        ids = packet["schema"]["properties"]["fact_ids"]["items"]["enum"]
        out["fact_ids"] = ids[:min(2,len(ids))]
        return out
    if op=="current_judicial_ruling":
        k = view["pending_action"]["action"]
        rulings = packet["schema"]["properties"]["decision"]["enum"]
        if k=="rule_evidence":
            out["decision"] = "admitted" if view["cited_materials"] else "excluded"
        elif k=="rule_argument":
            out["decision"] = "approve" if view["role_view"].get("pending_arguments") else "withhold"
        else:
            out["decision"] = select(rulings,seed)
        out["reason"] = f"I considered the current {k} matter on the record available at this stage only."
        return out
    if op=="independent_juror":
        v = view["juror_view"]
        available = v.get("evidence",[])
        for name,vote in out.items():
            fields = v.get("finding_fields",[])
            vote.update(decision="not_guilty",degree="not_applicable",finding_keys=[],finding_values=[],
                        reason=f"On {name}, I cannot link all {len(fields)} required findings to the "
                               f"{len(available)} admitted records under the current limitations.")
            if "life_recommendation" in vote:
                vote["life_recommendation"] = None
        return out
    raise ValueError("unhandled historical call")


def common(packet,out,seed):
    op,v,schema = packet["operation"],packet["input"],packet["schema"]
    props = schema.get("properties",{})
    if "parameters_json" in out:
        menu = props["action"]["enum"]
        visible = v.get("view",{})
        options = visible.get("legal_targets",{})
        history = v.get("last_results",[])
        previous = history[-1] if history else {}
        failed = (previous.get("result") or {}).get("error") if isinstance(previous.get("result"),dict) else None
        if "elect_testimony" in menu and "voluntary choice" in v.get("notice","") and not failed:
            choice = select(["decline","testify"],seed)
            return dict(action="elect_testimony",parameters_json=canonical(dict(
                decision=choice,reason=f"At {packet['stage']} I record the voluntary choice on the disclosed record.")))
        if op=="issued_directions_response" and "ask_judge" in menu and visible.get("live_counts") and not failed:
            trace = [x["request"]["action"] for x in history if isinstance(x.get("request"),dict)]
            if "ask_judge" not in trace:
                count = select(visible["live_counts"],seed)
                return dict(action="ask_judge",parameters_json=canonical(dict(charge_id=count,
                    reason=f"Please clarify the scope of the issued directions as applied to the live count {count}.")))
        requested = v.get("read_sources",{})
        already = {q["doc_id"] for q in requested.get("documents",[]) if "doc_id" in q}
        unread = [d for d in options.get("read_document",[]) if d not in already]
        if "read_document" in menu and unread and len(already)<2+(seed%3) and not failed:
            return dict(action="read_document",parameters_json=canonical(dict(target=select(unread,seed))))
        if "read_law" in menu and options.get("read_law") and not requested.get("law") and not failed:
            return dict(action="read_law",parameters_json=canonical(dict(target=select(options["read_law"],seed))))
        return dict(action="yield_turn",parameters_json="{}")
    if op=="testimony_election" and v.get("options"):
        return dict(decision=select(v["options"],seed))
    if op in ("remedy_receipt","correction_receipt"):
        return dict(order_id=props["order_id"]["enum"][0])
    if op=="instruction_receipt":
        if "status" in props:
            return dict(status="received")
        if "accepted" in props:
            if not v["instructions"]:
                raise ValueError("missing directions")
            return dict(accepted="yes")
        return dict(revision=str(v["revision"]))
    if op=="argument_receipt":
        return dict(argument_id=v["argument_id"])
    if "fact_ids" in out and len(out)==1:
        rows = v.get("knowledge",v.get("facts",v.get("source_units",[])))
        out["fact_ids"] = [x["fact_id"] for x in rows if isinstance(x,dict) and "fact_id" in x]
        return out
    if "reason" in out:
        record = v.get("view",v)
        stage = packet["stage"]
        out["reason"] = (f"I reviewed {v.get('target') or op} during {stage}. Determine its use from the "
                         "current source, the objections and any prior limitations; reserve any question of weight.")
        if "decision" in out:
            options = props["decision"]["enum"]
            hints = {"rule_argument":"deliver","rule_evidence":"admitted","rule_motion":"deny",
                     "rule_instruction":"retain","rule_objection":"overruled"}
            prefer = hints.get(op)
            if prefer in options:
                out["decision"] = prefer
            prior = (packet.get("feedback") or {}).get("previous_ruling")
            if prior and prior in options and len(options)>1:
                out["decision"] = select([o for o in options if o!=prior],seed)
                out["reason"] = ("After reviewing the reported defect I revise the earlier ruling on "
                                 f"{v.get('target')} and confine the jury to the supported record.")
        return out
    if op.startswith("private_") or op in ("vote","count_ballot","ballot","jury_ballot"):
        for count,row in out.items():
            if not isinstance(row,dict) or "decision" not in row:
                continue
            choices = props[count]["properties"]["decision"]["enum"]
            evidence = v.get("evidence",[])
            material = [q for q in evidence if isinstance(q,dict) and q.get("charge_id",count)==count]
            identifiers = sorted(set(k for q in material for k in q.get("fact_ids",[])))
            row["decision"] = select(choices,int(digest([identifiers,seed,count])[:8],16))
            if "reason" in row:
                row["reason"] = (f"My response on {count} uses {len(material)} delivered records. "
                                 "I distinguished admitted material from argument and applied the instructions.")
        if "cannot both be guilty" in packet.get("instructions","") or "unavailable" in v.get("ballot_rule",""):
            seen = set()
            for charge in v.get("charges",[]):
                group = charge.get("accused")
                row = out.get(charge.get("charge_id"))
                if not group or not row or row["decision"]!="guilty":
                    continue
                if group in seen:
                    row["decision"] = "not_guilty"
                    row["reason"] = "I applied the stated restriction on alternative findings for this same property."
                seen.add(group)
        return out
    if op=="voluntary_election":
        return out
    raise ValueError("unregistered shared role")

def interactive(p,out,seed):
    ctx = p["input"]
    view = ctx["view"]
    menu = view["allowed_actions"]
    targets = view.get("legal_targets",{})
    obtained = [r["doc_id"] for r in ctx["documents_read"] if "doc_id" in r]
    laws = [r["legal_id"] for r in ctx["laws_read"] if "legal_id" in r]
    unread = [r for r in targets.get("read_document",[]) if r not in obtained]
    updates = ctx.get("own_tool_history",[])
    recent = updates[-1] if updates else ctx.get("last_tool_result")
    out.update(action="pass",target=None)
    if "error" in str(recent).lower() or "rejected" in str(recent).lower():
        return out
    if unread and len(obtained)<3+seed%3:
        out.update(action="read_document",target=select(unread,seed))
    elif targets.get("read_law") and not ctx["laws_read"]:
        out.update(action="read_law",target=select(targets["read_law"],seed))
    elif targets.get("request_discovery") and len(obtained)<3:
        out.update(action="request_discovery",target=select(targets["request_discovery"],seed))
    elif "write_artifact" in menu and obtained and not any(
            "write_artifact" in str(x) for x in [updates,ctx.get("own_work"),recent]):
        files = targets["write_artifact"]
        name = select([x for x in files if x.endswith(".md")] or files,seed)
        out.update(action="write_artifact",target=name,references=obtained[:2]+laws[:1],
                   text="Review "+", ".join(obtained[:2])+". Distinguish allegations from direct observations. "
                   "Test whether the reported timeline is supported by admitted evidence.")
    return out

def panel(p,out,seed):
    v = p["input"]
    menu = v["allowed_actions"]
    legal = v.get("legal_targets",{})
    documents = v.get("read_document_ids",[r["doc_id"] for r in v.get("documents_read",[])])
    if p["operation"]=="candidate_window":
        out.update(action="pass")
        return out
    docs = [d for d in legal.get("read_document",[]) if d not in documents]
    if docs and len(documents)<2+seed%3:
        out.update(action="read_document",target=select(docs,seed))
    elif "read_law" in menu and not v.get("read_legal_ids",v.get("current_law")):
        out.update(action="read_law",target=select(legal["read_law"],seed))
    elif "advance" in menu:
        out.update(action="advance")
    elif "pass" in menu:
        out.update(action="pass")
    elif legal.get("read_document"):
        out.update(action="read_document",target=select(legal["read_document"],seed))
    else:
        raise ValueError("need an active panel response")
    return out

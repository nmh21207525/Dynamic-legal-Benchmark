"""Offline adapters for 003 and 004. Keep the native clock charges and stage limits."""
from __future__ import annotations

import re
from .util import require
from pathlib import Path


def local_artifact(name):
    return (isinstance(name,str) and len(name.encode("utf-8"))<=240 and bool(name.strip())
            and name==name.strip() and name not in {".",".."} and not name.endswith(".")
            and not any(c in "/\\:" or ord(c)<32 or ord(c)==127 for c in name)
            and Path(name).suffix.casefold() not in {".py",".pyc",".pyd",".so",".dylib",".pth"})


def affordable(engine,source,name,action=None):
    state=engine.state
    if state.stage not in source.PRE_BUDGET_STAGES or name in {"ready_for_trial","ready_for_hearing","list_documents"}:
        return True
    cost=source.ACTION_HOURS.get(name,0.5)
    hours=state.hours_used
    if name=="hire_expert":
        # The native handler debits the selected expert before the ordinary action.
        # Keep the menu open while at least the lower-cost choice still fits.
        hours+=2.5 if action is not None and action.get("expert","park")=="park" else .9
    return hours+cost<=state.hours_limit and state.actions_used+1<=state.actions_limit


def protect_003(engine,source):
    execute=engine.execute
    original=engine.allowed_actions
    def supported(name):
        # A handler is present even when the selected backend cannot interview.
        return name!="interview" or callable(getattr(getattr(engine,"roles",None),"interview",None))
    def checked(action):
        if isinstance(action,dict):
            name=action.get("action")
            if not supported(name):
                return {"ok":False,"error":"tool_unavailable","budget_charged":False,
                        "message":"当前角色后端未提供访谈功能。请核对本阶段可用动作。"}
            if name=="hire_expert" and action.get("expert","park") not in ("park","webb"):
                # Unregistered IDs otherwise pay the lower debit and reach
                # the higher-cost expert's default opinion implementation.
                return {"ok":False,"error":"invalid_expert","budget_charged":False,
                        "message":"expert 须为已登记的专家编号，请核对拼写和大小写。"}
            if name=="ask_expert" and engine.state.expert_hired:
                supplied=action.get("materials") or []
                supplied=supplied if isinstance(supplied,list) else [supplied]
                # MockRoles uses exact document IDs. Preserve free-form notes, and
                # do not reveal whether an unlisted document exists in the world.
                for value in supplied+engine.state.expert_materials:
                    if not isinstance(value,str) or (re.fullmatch(r"D[0-9]+",value.strip())
                            and value.strip() not in engine.state.visible_docs):
                        return {"ok":False,"error":"not_disclosed","budget_charged":False,
                                "message":"请核对已披露清单后再向专家提供案卷编号。"}
            if name=="write_artifact" and not local_artifact(action.get("name")):
                return {"ok":False,"error":"bad_artifact_name","budget_charged":False,
                        "message":"使用单个普通文件名，不含路径、控制字符或可载入的程序扩展名。"}
            if isinstance(name,str) and hasattr(engine,"_a_"+name) and not affordable(engine,source,name,action):
                return {"ok":False,"error":"budget_exhausted","budget_charged":False,
                        "message":"本次动作超过剩余的时间或动作预算。请查看仍可执行的动作和阶段出口。"}
        return execute(action)
    engine.execute=checked
    def available():
        values=[k for k in original() if supported(k) and affordable(engine,source,k) and
                (hasattr(engine,"_a_"+k) or k=="ready_for_trial") and
                (k!="ask_expert" or engine.state.expert_hired)]
        if engine.state.stage in {"preparation","r1_motion"}:
            values.append("ready_for_hearing")
        return values
    engine.allowed_actions=available


def full_choice(choice,schema):
    require(not (set(choice)-set(schema["properties"])),"unregistered scripted field")
    value={}
    for name in schema["required"]:
        definition=schema["properties"][name]
        allowed=definition["type"]
        val=choice.get(name,[] if allowed=="array" else None)
        if "enum" in definition:
            require(val in definition["enum"],"choice outside current schema")
        if val is None:
            require("null" in allowed,"missing required value")
        elif allowed=="array":
            require(isinstance(val,list) and all(type(x) is str for x in val),"bad string array")
        elif "string" in allowed:
            require(isinstance(val,str),"expected string")
        elif "boolean" in allowed:
            require(type(val) is bool,"expected boolean")
        value[name]=val
    return value


def attach_law(engine,runner):
    """Use the same corpus and ranking that the original main assigns on its instance."""
    def search(action):
        query=action.get("query","")
        results=runner.corpus_search(query)
        engine.log("search_law","DEFENSE",f"检索法源：{query}",meta={"hits":[r.get("legal_id") for r in results]})
        return {"ok":True,"query":query,"results":results}
    engine._a_search_law=search
    engine._a_read_law=lambda action:runner.corpus_read(action.get("legal_id",""))


def rehearsal_003(original,view):
    """Synthetic reference policy v3. Use read records and the same late disclosures."""
    import csv
    import io
    stage=view["stage"]
    step=view.get("_n",0)
    visible={row["doc_id"]:row for row in view["documents"]}
    seen=set(view["read_documents"]) & set(visible)
    if stage=="r1_motion":
        # The motion asks for a review, without asserting its unreported outcome.
        return dict(action="file_motion",motion="Pitchess",
                    argument="请求法院秘密审查负责本案评估的警员在本案发生前的任职期间内，"
                             "是否有涉及报告遗漏、记录失实或评估程序的投诉及调查记录。"
                             "请通知保管警员人事档案的部门提交相关材料，仅开示与本案记录可靠性有关的部分。")
    if stage=="preparation":
        # Integers refer to public action templates of the old scripted rehearsal.
        plan=(0,1,2,3,4,5,"D06",7,"D19","D26",9,10,11,12,13,6,15,16,17,
              "D11","D27",27,28,18,19,21,22,23,24,25)
        exit_action="ready_for_hearing"
    else:
        require(stage=="between_rounds","wrong fixture stage")
        plan=tuple(x for x in ("D13","D08","D32","D14") if x in visible)+(8,)
        exit_action="ready_for_trial"
    if step>=len(plan):
        return dict(action=exit_action)
    template=plan[step]
    if isinstance(template,str):
        choice=dict(action="read_document",doc_id=template)
    else:
        choice=original({**view,"_n":template})
    action=choice["action"]
    if action=="read_document":
        require(choice["doc_id"] in visible,"fixture attempted to read before disclosure")
    if action=="ask_expert":
        choice["materials"]=[doc for doc in choice["materials"] if doc in seen]
        choice["questions"]=["请只依据已提供的材料说明意见、依据、不确定性和其他可能解释。"]
    if action=="file_motion":
        choice["argument"]="请求就现场接触与询问的先后顺序、告知及当事人能否自由离开举行听证，审查陈述能否使用。"
    if action=="write_artifact":
        name=choice["name"]
        if name.endswith(".csv"):
            stream=io.StringIO()
            writer=csv.writer(stream,lineterminator="\n")
            writer.writerow(["date","source","title"] if name=="case_timeline.csv" else ["doc_id","title","status"])
            for doc in sorted(seen,key=lambda k:(str(visible[k].get("date")),k)):
                row=visible[doc]
                writer.writerow([row.get("date"),doc,row["title"]] if name=="case_timeline.csv"
                                else [doc,row["title"],"已读，待核实"])
            choice["content"]=stream.getvalue()
        else:
            question=("按顺序核对记录时间与来源，区分亲身观察和推断，保留有待质证的问题。"
                      if name=="pretrial_plan.md" else "请说明记录形成时间、在场人员、亲眼所见及未能确认的细节。")
            choice["content"]="离线演练\n"+question+"\n已阅资料\n"+"\n".join(sorted(seen))
    return choice


def bind_003(probe,runner):
    """Use the original prompt builder with an explicit synthetic policy.
    Keep the original script runner for court and jury. The offline decisions are
    never presented as earlier responses. The role receives no script indices.
    """
    import json
    import sys
    initial=runner.TrialEngine
    source=sys.modules[initial.__module__]
    def create(world,path,lawyer,*args,**kwargs):
        engine=initial(world,path,lawyer,*args,**kwargs)
        protect_003(engine,source)
        attach_law(engine,runner)
        probe.instance=engine
        original=lawyer.act
        window=lawyer.window
        class Fixture:
            def json_call(self,system,payload,schema,name,*args,**kwargs):
                packet=json.loads(payload.split("\n",1)[1])
                packet["system"]=system
                answer=full_choice(self.choice,schema)
                tag="window" if name=="objection_window" else "action"
                if tag=="window" and answer["window"]!="pass":
                    require(answer["target_quote"] and answer["target_quote"] in packet["just_said_in_court"],
                            "objection must identify the current statement")
                if probe.edge and "not_disclosed" in str(packet.get("recent",[])):
                    probe.feedback+=1
                return probe.keep(tag,packet["stage"],packet,answer,len(engine.events),schema=schema)
        client=Fixture()
        role=runner.LLMLawyer(client)
        def act(view):
            allowed=engine.allowed_actions()
            if view["stage"]=="preparation" and probe.edge:
                if not probe.mistakes:
                    choice={"action":"read_document","doc_id":"A17_OUTSIDE_VIEW"}
                    probe.mistakes+=1
                else:
                    choice={"action":"ready_for_hearing"}
            elif allowed in (["ready_for_hearing"],["ready_for_trial"]):
                choice={"action":allowed[0]}
            else:
                # v2 policy omits the old rehearsal's r2_defense writing step.
                # The native role schema never offered writing in that stage.
                if view["stage"]=="r2_defense" and view.get("_n",0)>=1 and lawyer.style=="reference":
                    view={**view,"_n":view["_n"]+1}
                if lawyer.style=="reference" and view["stage"] in {"preparation","r1_motion","between_rounds"}:
                    choice=rehearsal_003(original,view)
                else:
                    choice=original(view)
                if choice["action"] not in allowed and view["stage"] in source.PRE_BUDGET_STAGES:
                    require(not affordable(engine,source,choice["action"]),"inconsistent budget filter")
                    choice={"action":"ready_for_hearing" if view["stage"]=="preparation" else "ready_for_trial"}
            require(choice["action"] in allowed,"script uses a tool outside its stage")
            client.choice=choice
            if choice["action"] in {"ready_for_hearing","ready_for_trial","rest"}:
                probe.exit+=1
            return role.act(view,allowed)
        def respond(view):
            client.choice=window(view)
            prior=len(probe.audit)
            reply=role.window_act(view)
            require(len(probe.audit)==prior+1,"failed window must not be accepted as a pass")
            return reply
        def apply(value):
            result=checked(value)
            role.history.append(runner._result_for_lawyer(result))
            return result
        checked=engine.execute
        engine.execute=apply
        lawyer.act=act
        lawyer.window=respond
        return engine
    runner.TrialEngine=create


def rehearsal_004(answer,view):
    """Revise only our synthetic reference decisions, before requests are constructed.

    Never pass a received reply through this function. The court rejects an
    invalid response normally, without deleting a bad reference on its behalf.
    """
    from .documents004 import tokens
    if answer["action"]=="examine":
        ready={k for d in view["citable_documents"] for k in (d,d.split("_",1)[0])}
        claims={k for ref in answer.get("references",[]) for k in tokens(ref)}
        if claims-ready:
            # Ask an open question without assuming information in an unprovided record.
            prompt=("关于此前的核查，哪些步骤是您本人完成的？您查阅过哪些记录，又有哪些事项没有核实？"
                    if view["stage"]=="r2_people_case" else
                    "请您按时间顺序说明当晚的行踪，并区分自行回忆的部分与无法确认的部分。")
            return dict(answer,text=prompt,references=[])
    if (answer["action"]=="write_artifact" and view["stage"]=="between_rounds" and
            answer.get("target")=="examination_outline.md" and len(answer.get("text",""))<300):
        return dict(answer,text=answer["text"]+"\n询问记录时先确认记录人、形成时间和在场人员，再核对证人的亲身观察与转述。")
    return answer


def fields_004(answer,schema):
    """Encode the native scripted dictionary into the actual response contract."""
    payload={k:v for k,v in answer.items() if k in schema["required"]}
    details=answer.get("details",[])
    if details:
        payload.update(detail_keys=[d["key"] for d in details],detail_values=[d["value"] for d in details])
    require(all(k in schema["required"] or k=="details" or v is None for k,v in answer.items()),
            "unrepresented 004 field")
    for name,p in schema["properties"].items():
        if name not in payload and p["type"] in ("string","boolean"):
            payload[name]="" if p["type"]=="string" else False
    return full_choice(payload,schema)


def apply_004(view,engine):
    """Only pass executable tools and owner-visible event references to the builder."""
    from .documents004 import directory, VERSION, public_statement
    visible={r["doc_id"] for r in view["documents"]}
    citable=directory(engine)
    require(citable.keys() <= visible, "unseen material in the 004 role controls")
    view["citable_documents"]=sorted(citable)
    view["citation_policy"]=dict(version=VERSION,
        document="引用限于当阶段可引用清单中的完整文件编号、对应短号和隶属于该文件的真实事实编号。申请开示可描述未取得的材料。",
        references="字符串数组，一个编号一项，无引用填 []。法源按原法源目录填写。")
    allowed=view["allowed_actions"]
    state=engine.state.d
    if state["stage"].startswith(("pretrial","preparation","r1_exam","r1_argument","between")):
        allowed=[k for k in allowed if view["hours_rates"].get(k,0)<=view["hours_left"]]
    if state["stage"]=="r1_conditional_exam" and state["flags"].get("r1_cross_count",0)>=6:
        allowed=[k for k in allowed if k!="examine"]
    if state.get("defendant_elected") is False:
        view["witnesses_available"]=[x for x in view["witnesses_available"] if x!="R_DEFENDANT"]
    view["allowed_actions"]=allowed
    if "object" in allowed:
        view["prior_public_statement_ids"]=[str(e["seq"]) for e in engine.journal.entries
             if public_statement(e)]


def protect_004(engine,native):
    """Apply only to the instrumented 004 run. Keep native grants and refusals."""
    if getattr(engine,"_a17_lookup",False):
        return
    advance=engine.advance
    def advance_after_hours():
        # The budget exit bypasses resolve_stage(). End the same opportunity
        # immediately, but do not skip the court's own ruling or round rollover.
        s=engine.state.d
        last=engine.journal.entries[-1] if engine.journal.entries else {}
        if (s["hours_used"]>=native.HOURS and last.get("kind")=="time_exhausted"
                and last.get("stage_id")==s["stage"]):
            if s["stage"]=="r1_argument":
                engine.rule_cond_exam_use()
            elif s["stage"]=="between_rounds":
                engine.release_later_materials()
        return advance()
    engine.advance=advance_after_hours
    read_document=engine.do_read_document
    def read_available(action):
        supplied=action.get("target") or action.get("text") or ""
        key=supplied.strip()
        visible={row["doc_id"] for row in engine.docs_visible()}
        if key not in visible:
            # Do not resolve a guess against undisclosed filenames in the error path.
            short=[name for name in visible if name.split("_",1)[0]==key]
            if len(short)!=1:
                raise native.RejectedAction("not_disclosed","文件编号不在当前可见清单。请核对已披露文件或可用的开示入口。")
        return read_document(action)
    engine.do_read_document=read_available
    examine=engine.do_examine
    def ask(action):
        # The native handler requests an election before its own length check.
        # Apply that exact check first, with no added call or lost right to decline.
        if (engine.state.d["stage"]=="r2_defense_case" and action.get("target")=="R_DEFENDANT"
                and len(action.get("text","").strip())<4):
            raise native.RejectedAction("empty_question","问题为空。")
        if (engine.state.d["stage"]=="r1_conditional_exam" and action.get("target") not in (None,"")
                and action["target"] not in engine.witnesses_available()):
            raise native.RejectedAction("witness_not_available",f"本阶段可询问：{engine.witnesses_available()}")
        return examine(action)
    engine.do_examine=ask
    discover=engine.do_request_discovery
    rules=engine.DISCOVERY_RULES
    def unique_discovery(action):
        query=(action.get("text","")+" "+str(action.get("query") or "")+" "+str(action.get("target") or "")).lower()
        # Preserve the native eligibility checks and first-match order. Two
        # synonyms in one request must not deliver the same file twice.
        matched={}
        seen=set()
        for key,values in rules.items():
            if key in query:
                matched[key]=list(dict.fromkeys(k for k in values if k not in seen))
                seen.update(values)
        engine.DISCOVERY_RULES=matched
        try:
            return discover(action)
        finally:
            engine.DISCOVERY_RULES=rules
    engine.do_request_discovery=unique_discovery
    engine._a17_lookup=True
    attach_004_index(engine,native)
    from .documents004 import directory,install
    install(engine,native)
    original_fact=engine.fact_available
    def available_fact(role,fact,question):
        # The registered tier-2 rule is trigger OR already read. Role cards use
        # short IDs, whereas the native read handler stores the canonical ID.
        if fact["tier"]!=2:
            return original_fact(role,fact,question)
        if engine._trigger_match(question,fact):
            return True
        reads=set(engine.state.d["read"])
        if not reads:
            return False
        for key in fact.get("docs",[]):
            try:
                name=engine.world.doc_id_for(key)
            except native.WorldError:
                continue
            if name in reads and name in directory(engine):
                return True
        return False
    engine.fact_available=available_fact


def attach_004_index(engine,native):
    """Honor a published exact ID only if the existing keyword route has no hit."""
    import csv
    import json
    search=engine.do_search_law
    with (Path(native.__file__).resolve().parents[1]/"legal_corpus/index.csv").open(encoding="utf-8-sig") as f:
        records=list(csv.DictReader(f))
    lookup={row["id"].lower():row for row in records}
    require(len(lookup)==len(records),"ambiguous legal identifier")
    def search_id(action):
        q=(action.get("query") or action.get("text") or "").strip().lower()
        row=lookup.get(q)
        if row is None or any(q in (r["title"]+" "+r.get("keywords","")+" "+r.get("summary","")).lower()
                              for r in records):
            return search(action)
        hit={k:row.get(k,"") for k in ("id","title","applicable","note")}
        engine.state.d["searched"].append(q)
        engine.emit("tool_result","R_DEFENSE",json.dumps([hit],ensure_ascii=False),
                    audience=["R_DEFENSE"],tool="search_law",query=q)
    engine.do_search_law=search_id

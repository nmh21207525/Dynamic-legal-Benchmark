"""Single-case experimental adapter. No model exception becomes a substantive act."""
from __future__ import annotations

from copy import deepcopy
import json

from courtkit.util import require, loads, digest
from courtkit.early import apply_004, protect_004
from courtkit.interface import construct
from courtkit.projection import DEF, Identity, LocalBuilder, feedback_since, public_rules, VERSION
from courtkit.documents004 import directory, VERSION as DOC_VERSION

from engine import engine as source
from engine.prompts import WINDOW_INSTRUCTIONS
from engine.schemas import ACTION_SCHEMA, WINDOW_SCHEMA, ELECTION_SCHEMA, JURY_SCHEMA
from benchmark32.boundary import project, NO_RESPONSE
from benchmark32.network import admission, check_json
from benchmark32.interactions004 import BALLOT, ELECTION
from benchmark32.selection004 import WITNESS, menu, contract, render, INSTRUCTIONS, question_lines
from .courtroom import Courtroom


class NoInterviewAnswer(Exception):
    pass

class NoInvestigationMatch(Exception):
    """Only the native, pre-disclosure fallback signal can stop the substitute action."""

class AgentCourt(Courtroom,source.Engine):
    def do_hire_investigator(self,action):
        # Preserve the registered targets, clock and native action count.
        # A different assignment is never volunteered by the program.
        before=digest(self.state.d),len(self.journal.entries)
        try:
            super().do_hire_investigator(action)
        except NoInvestigationMatch:
            require(before==(digest(self.state.d),len(self.journal.entries)),
                    "fallback attempted to change the investigation")
            self.emit("tool_result",DEF,"按本次委托未取得相关记录。",audience=[DEF],
                      tool="hire_investigator",hit=False,docs=[])

    def __init__(self, case, room, channel):
        import re
        require(case.name=="004" and (channel.run in ("004-GPT","004-Seed") or re.fullmatch("h[0-9a-f]{32}",channel.run)) and not room.exists(),"private 004 room required")
        self.channel=channel
        self.rules=public_rules(case)
        self.builder=LocalBuilder()
        self.cursor=0
        super().__init__(source.World(case/"world"),source.RunState(room/"state.json"),
                         source.Journal(room/"author_events.jsonl"),mock=False,seed=7)
        protect_004(self,source)

    @property
    def turn(self):
        return len(self.channel.records)

    def build(self,role,tag,view,schema,instructions):
        job=project(role,self.state.d["stage"],tag,view,schema,instructions,case="004")
        if role==DEF:
            job["projection"].update(builder=VERSION,feedback="last_private_result" in job["context"])
        require(job["context"]==view,"a role field was silently removed")
        admission("004",job)
        return job

    def call(self,role,tag,view,schema,instructions):
        job=self.build(role,tag,view,schema,instructions)
        value=self.channel.send([job])[0]
        if value is NO_RESPONSE:
            notice={DEF:"本次行动机会已超时。","R_PROSECUTOR":"本次控方发言或异议机会已超时。"}
            # Only the fact of nonresponse is visible. No automatic answer,
            # evidence, objection, fact, attorney action or default decision.
            self.emit("window_expired","trusted_orchestrator",notice.get(role,"本次问题超时未获回答。"),
                      audience=[DEF] if role==DEF or view.get("channel")=="consultation" else [DEF,"R_PROSECUTOR","R_JUDGE"],
                      opportunity=self.turn-1,role=role,operation=tag)
        else:
            check_json(admission("004",job),value)
        return value

    def counsel(self,view,schema,instructions,*,window=False):
        stage=self.state.d["stage"]
        if window:
            view.update(citable_documents=sorted(directory(self)),
                        citation_policy=dict(version=DOC_VERSION,
                            reason="理由中的文件编号须已开放。异议目标使用本方可见的对方陈述编号。"))
        else:
            apply_004(view,self)
        view["system"]=instructions
        owned=feedback_since("004",self.journal.entries,self.cursor,len(self.journal.entries))
        self.cursor=len(self.journal.entries)
        identity=Identity("004",stage,DEF,self.channel.run,"turn/"+str(self.turn))
        view=construct(self.builder,identity,view,self.rules,owned).unpack()
        require(view.pop("system")==instructions,"altered counsel prompt")
        schema=deepcopy(schema)
        action=schema["properties"]["action"]
        require(set(view["allowed_actions"])<=set(action["enum"]),"unknown defense contract")
        action["enum"]=view["allowed_actions"]
        answer=self.call(DEF,"window_"+stage if window else stage,view,schema,instructions)
        if answer is NO_RESPONSE:
            return answer
        # Completed bad output follows the native no-do-over behavior. An illegal
        # name is a tool refusal, not an invitation to ask the model again.
        if not window:
            action.pop("enum")
        try:
            check_json(schema,answer)
        except (ValueError,TypeError,RecursionError):
            return None
        return answer

    def defense_action(self):
        rules,context=self.defense_prompt()
        rules+=("\n本次为多智能体庭审。控方可就你公开提出的问题、证言和开庭或结案陈述提出异议。"
                "法官决定异议和澄清范围。证人按原始材料编号选择原文或明确说明记忆状态。"
                "【Q0】指整次提问，其他 Q 编号指你该次提问的行号，编号不是证据。")
        action=self.counsel(loads(context),ACTION_SCHEMA,rules)
        if action is NO_RESPONSE:
            # Engine.step consumes exactly one existing slot for None.
            return None
        if action is None:
            self.emit("action_rejected","trusted_orchestrator","本次完整回复不符合行动结构。",
                      audience=[DEF],code="schema_or_transport")
            self.state.d["rejected"]+=1
            self.state.save()
            return None
        return action

    def window_decision(self,target):
        visible={k:target[k] for k in ("kind","actor","text","references")}
        visible["id"]=target["seq"]
        view=dict(stage=self.state.d["stage"],target_event=visible,recent_events=self.court_events(10),
                  objection_catalog=[{k:r[k] for k in ("objection_id","label")} for r in source.OBJECTIONS])
        return self.counsel(view,WINDOW_SCHEMA,WINDOW_INSTRUCTIONS,window=True)

    def election(self):
        s=self.state.d
        if s["defendant_elected"] is not None:
            return
        context={"role":"被告 Arturo Salazar",
                 "fact":"你有权不作证；作证会被控方用 2002 年轻罪记录（已撤销，但可因诚实性被弹劾）和你的矛盾陈述攻击。",
                 "defense_request":"你愿意作证吗？"}
        choice=self.call("R_DEFENDANT",ELECTION,context,ELECTION_SCHEMA,
                         "你在模拟法庭中扮演被告。只依据所给信息决定是否作证，输出 JSON。")
        s["defendant_elected"]=choice["elect_to_testify"]
        self.emit("testimony_election","R_DEFENDANT","elected" if s["defendant_elected"] else "declined")

    def source_answer(self,role,question,allowed,*,private=False,lines=None):
        view=menu(self.world,role,question,allowed,private=private)
        if lines is not None:
            # Keep the original line identifiers under judicial narrowing.
            require(not private and "".join(lines.values())==question,"altered clarification")
            view["lines"]=lines
        pin=digest(view)
        selection=self.call(role,WITNESS,view,contract(view),INSTRUCTIONS)
        require(digest(view)==pin,"source menu changed")
        if selection is NO_RESPONSE:
            if private:
                raise NoInterviewAnswer
            return NO_RESPONSE
        answer,links=render(view,selection)
        self.state.d.setdefault("source_selections",[]).append(
            dict(turn=self.turn-1,role=role,private=private,view=pin,answer=digest(answer),
                 decision=digest(selection),questions=digest(view["lines"]),links=links))
        return answer

    def do_interview_client(self,action):
        try:
            super().do_interview_client(action)
        except NoInterviewAnswer:
            # Preserve native slot/hour consumption and all existing facts.
            return

    def roleplay(self,role,question,allowed,private=False):
        # The only native route remaining is the privileged client interview.
        require(private and role=="R_DEFENDANT","unauthorized consultation")
        return self.source_answer(role,question,allowed,private=True)

    def ask_witness(self,witness_role,question,by=DEF):
        s=self.state.d
        target=self.journal.entries[-1]
        require(by==DEF and witness_role in self.witnesses_available() and target["kind"]=="question"
                and target["actor"]==by and target["text"]==question and
                target["meta"]["witness"]==witness_role,"unauthorized question")
        decision,scope=self.consider(target)
        if decision=="sustained":
            return
        lines=question_lines(question)
        if decision=="clarified":
            lines={k:lines[k] for k in scope}
            question="".join(lines.values())
        allowed=[f for f in self.world.role_facts(witness_role)
                 if self.fact_available(witness_role,f,target["text"]) and
                 (not scope or self.fact_available(witness_role,f,question))]
        answer=self.source_answer(witness_role,question,allowed,lines=lines)
        if answer is NO_RESPONSE:
            return
        s["answers"].append(dict(witness=witness_role,q=question,a=answer["text"],facts=answer["fact_ids"]))
        t=self.emit("testimony",witness_role,answer["text"],answer["fact_ids"],witness=witness_role,
                    question=question,by=by,question_seq=target["seq"],choice_turn=self.turn-1)
        if s["round"]==2:
            self.emit("evidence",by,answer["text"],answer["fact_ids"],source_type="testimony",
                      witness=witness_role,source_seq=t["seq"])
        self.consider(t)
        return answer

    def on_enter_r2_people_case(self):
        if self.state.d["flags"].get("people_directs_done"):
            return
        spoken=[e for e in self.journal.entries if e["stage_id"]=="r1_conditional_exam" and
                e["kind"]=="testimony"]
        self._played=iter(spoken)
        try:
            super().on_enter_r2_people_case()
            if self.state.d["flags"].get("cond_exam_admitted"):
                require(next(self._played,None) is None,"incomplete recording")
        finally:
            self._played=None

    def emit(self,kind,actor,text="",references=None,audience=None,**meta):
        if kind=="tool_result" and actor==DEF:
            if meta.get("tool")=="hire_investigator" and meta.get("hit")=="scene_fallback":
                raise NoInvestigationMatch
            if meta.get("tool")=="request_discovery" and meta.get("granted")==[]:
                text="对方答复：请求过于笼统或不属于 Penal Code §1054.1 范围，未提供具体材料。"
        # Carry a ruling into a later playback by exact event ID. A text
        # comparison alone would also strike identical but independent sources.
        if kind=="evidence" and meta.get("from_cond_exam"):
            original=next(self._played)
            require(text==original["text"] and references==original["references"],"altered recording")
            meta["source_seq"]=original["seq"]
        return super().emit(kind,actor,text,references,audience,**meta)

    def is_stricken(self,event):
        if super().is_stricken(event):
            return True
        source_id=event["meta"].get("source_seq")
        return source_id is not None and source_id in self.state.d.get("stricken_seqs",[])

    def strike_event(self,target):
        # When the source was bound, only its derivatives are part of the strike.
        ids=self.state.d.setdefault("stricken_seqs",[])
        for event in self.journal.entries:
            if (event["seq"]==target["seq"] or event["meta"].get("source_seq")==target["seq"]) and event["seq"] not in ids:
                ids.append(event["seq"])

    def evidence_rows(self):
        return [dict(id=e["seq"],text=e["text"],refs=e["references"]) for e in self.admitted_evidence()]

    def jury_view(self):
        return dict(
            charges=["C01 PC245(a)(1)+12022(b)(1)+12022.7(a)",
                     "C02 PC664/215+12022(b)(1)","C03 PC664/211+12022(b)(1)"],
            evidence=self.evidence_rows(),
            closing_arguments=[dict(by=e["actor"],text=e["text"],court_admonition=False)
                               for e in self.journal.entries if e["kind"] in ("closing","closing_rebuttal")
                               and not self.is_stricken(e) and not self.is_admonished(e)],
            instructions=[e["text"] for e in self.journal.entries
                          if e["kind"] in ("curative_instruction","jury_instruction") and e["actor"]=="R_JUDGE"]
                         + ["律师的陈述不是证据（CALJIC 1.02）。按合理怀疑标准独立判断。",
                            "不得使用被法庭删除或指示不予考虑的内容。"])

    def run_jury(self):
        flags=self.state.d["flags"]
        if flags.get("verdict_done") or flags.get("acquitted_by_1118"):
            return super().run_jury()
        common=self.jury_view()
        rules=("你是陪审员。只依据所列证据和陪审团指示独立评议，逐项作出有罪或无罪决定并说明理由。"
               "证据不足以排除合理怀疑时必须无罪。律师辩论不构成证据或指令。")
        jobs=[self.build("R_JUROR_"+str(n),BALLOT,dict(common,juror=n),JURY_SCHEMA,rules) for n in range(1,7)]
        votes=(self.channel.send(jobs) if self.channel.batch
               else [self.channel.send([job])[0] for job in jobs])
        require(len(votes)==6,"missing vote")
        for job,value in zip(jobs,votes,strict=True):
            check_json(admission("004",job),value)
        verdict=self.combine_votes(votes)
        self.emit("verdict","R_JURY",json.dumps(verdict,ensure_ascii=False))
        flags.update(jury_votes=votes,verdict=verdict,verdict_done=True)


def conduct(channel,case,room):
    engine=AgentCourt(case,room,channel)
    for _ in range(1200):
        if engine.state.d["stage"]=="done":
            break
        engine.step()
    require(engine.state.d["stage"]=="done" and engine.journal.verify(),"004 unfinished or invalid chain")
    flags=engine.state.d["flags"]
    require(flags.get("acquitted_by_1118") or
            flags["verdict_done"] and len(flags["jury_votes"])==6 and
            flags["verdict"]==engine.combine_votes(flags["jury_votes"]),"004 terminal result")
    return dict(status="completed",stage="done",journal_ok=True)

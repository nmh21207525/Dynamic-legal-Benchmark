"""Administrative window closures. Never manufacture a client response."""
from __future__ import annotations

from courtkit.util import require

class Missed(BaseException):
    """Cannot be caught by a historical backend's fallback or invalid-action guard."""
    def __init__(self,job,receipt):
        self.role=job["role"]
        self.stage=job["stage"]
        self.tag=job["tag"]
        self.receipt=receipt
        super().__init__("opportunity_closed")

    def metadata(self):
        return dict(participant=self.role,operation=self.tag,timeout_receipt=self.receipt)

    def message(self):
        if self.role=="R_DEFENSE":
            return "Time expired. This opportunity closed without a submission."
        if self.role in ("R_CODEFENDANT_COUNSEL","R_PROSECUTOR"):
            return "Time expired. No submission was made."
        return "Time expired. No response was received."


def rounds(ch,e):
    """Fixed-slot calendars. Omitting one slot is different from passing the stage."""
    step=e.step
    window=e.window

    def note(miss):
        e.emit("opportunity_timeout","trusted_orchestrator",miss.message(),
               audience=["R_DEFENSE"],**miss.metadata())

    def take():
        try:
            return step()
        except Missed as miss:
            s=e.state.d
            stage=s["stage"]
            require(miss.stage==stage and miss.role=="R_DEFENSE" and miss.tag in (stage,"round_action"),
                    "unhandled round timeout")
            require(s["slots_used"].get(stage,0)<e.stage["slots"],"no slot to close")
            s["slots_used"][stage]=s["slots_used"].get(stage,0)+1
            note(miss)
            e.state.save()
            return "timeout"

    def single(target):
        try:
            return window(target)
        except Missed as miss:
            s=e.state.d
            require(miss.role=="R_DEFENSE" and miss.tag in ("round_window","window_"+s["stage"]),
                    "unexpected window timeout")
            s.setdefault("windows",[]).append(dict(stage=s["stage"],target_seq=target["seq"],
                target_trap=target["meta"].get("trap"),action="timeout",objection_id=None))
            note(miss)

    def optional(method,tags):
        def conduct(*args,**kw):
            try:
                return method(*args,**kw)
            except Missed as miss:
                require(miss.tag in tags and miss.role!="R_DEFENSE","wrong non-response boundary")
                if method.__name__=="do_consult_expert":
                    # Hiring is already logged and paid before consultation.
                    # Keep that hire, with neither an opinion nor cited facts.
                    staff=e.state.d["experts"]
                    if not any(x["role"]==miss.role for x in staff):
                        hired=next(x for x in reversed(e.journal.entries) if
                                   x["kind"]=="expert_hired" and x["meta"]["expert"]==miss.role)
                        supplied=hired["references"]
                        required=e.world.manifest["experts"][miss.role]["required_documents"]
                        staff.append(dict(role=miss.role,kind=miss.role,materials=supplied,
                            materials_supplied=supplied,complete_materials=set(required)<=set(supplied),
                            opinion=None,facts=[],consultation_status="no_response"))
                note(miss)
        return conduct

    e.step=take
    e.window=single
    for key in ("ask_witness","do_interview_client","do_consult_expert"):
        setattr(e,key,optional(getattr(e,key),("select_testimony","round_witness")))
    e.prosecution_statement=optional(e.prosecution_statement,("opening","closing","closing_rebuttal","round_prosecution"))
    if ch.batch:
        from .seats import collect_native
        def prepare():
            return [collect_native(ch,lambda:e.juror_vote(i,None)) for i in range(6)]
        ch.panels["jury" if ch.c in ("005","006") else "round_jury"]=prepare

def templates(ch,e):
    """041/042 give each candidate a bounded stage loop. A timeout spends
    that iteration, not an additional tool, action or rejection."""
    t=e.controller
    candidate=t.candidate_action
    model=t.model
    def note(miss):
        e.record("opportunity_timeout","SERVICE",miss.message(),
                 audience=["R_DEFENSE"],meta=miss.metadata())
        t.last_tools=[dict(status="no_response",operation=miss.tag)]
        e.sync()
    def request(*a,**kw):
        try:
            return model(*a,**kw)
        except Missed as miss:
            if miss.role=="R_DEFENSE" and miss.tag=="defense_action":
                return miss
            raise
    def answer(value):
        if isinstance(value,Missed):
            note(value)
            return
        try:
            return candidate(value)
        except Missed as miss:
            require(miss.tag=="source_bound_examination" and value["action"]=="examine",
                    "unrelated defense callback")
            # act has already charged the examination. The callback did not
            # return a set of facts, so no examination/exhibit is recorded.
            note(miss)
    def optional(method,tag):
        def run(*a,**kw):
            try:
                return method(*a,**kw)
            except Missed as miss:
                require(miss.tag==tag and miss.role!="R_DEFENSE","wrong calendar event")
                note(miss)
        return run
    t.model=request
    t.candidate_action=answer
    t.offer=optional(t.offer,"source_bound_examination")
    t.argument=optional(t.argument,"prosecution_argument")
    if ch.batch:
        from .seats import collect_native
        def build():
            return [collect_native(ch,lambda:t.act(seat,dict(action="vote")))
                    for seat in sorted(e.court.jurors)]
        ch.panels["independent_juror"]=build

class MissingPrerequisite(BaseException):
    """No lawful substitution after this authenticated missed opportunity."""

    def __init__(self,reason,role,opportunity,stage,receipt):
        self.reason=reason
        self.notice=dict(reason=reason,role=role,operation=opportunity,
                         stage=stage,receipt=receipt,status="environment_failure",scored=False)
        super().__init__(reason)

def closure_failure(row):
    # This describes the order of events without claiming the missing evidence
    # would have been sufficient, or that a later ruling would be different.
    raise MissingPrerequisite("native_gate_closed_after_unanswered_question",
        row["participant"],row["operation"],row["stage"],row["timeout_receipt"])

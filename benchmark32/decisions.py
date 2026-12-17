"""Consume completed invalid decisions at the court's own rejection boundary.

No model retry, substituted pass, fabricated election, or administrative score.
Only the native engine counts the stage opportunity and decides termination.
"""
from __future__ import annotations
from importlib import import_module
from courtkit.util import digest, require
from .contracts import PANELS, native_text

INTERACTIVE=("021","023","025","027","028")
ROUNDS=("005","006","015","016")
REJECTED="invalid_counsel_reply"
NOTICE="Rejected. The completed response does not conform to this opportunity's contract."


class InvalidDecision(BaseException):
    """Escape the historical catch-all handlers that would simulate a response."""
    def __init__(self,job,value,receipt):
        self.tag=job["tag"]
        self.raw_hash=digest(value)
        self.receipt=receipt
        self.parameters="parameters_json" in job["schema"].get("properties",{})
        super().__init__(REJECTED)


def validate(case,job,value,receipt):
    from .network import check_json
    if case=="004" or job["role"]!="R_DEFENSE":
        return
    if case in ("029","059") and "parameters_json" in job["schema"].get("properties",{}):
        # Native guards validate the original reply inside their own try block.
        return
    try:
        require(isinstance(value,dict),"expected defense object")
        check_json(job["schema"],value)
        native_text(case,value)
        if case in PANELS and job["tag"]=="candidate_window" and value.get("action")=="object":
            view=job["context"]
            target=view.get("submission_window",view.get("tender"))
            require(target and value.get("target")==target["target_id"],"foreign window target")
    except (ValueError,TypeError,KeyError,RecursionError):
        raise InvalidDecision(job,value,receipt) from None


def attach_rounds(ch,e):
    """Return a non-action to the native RejectedAction branch. Windows are single-use."""
    action,window=e.defense_action,e.window
    def take():
        try:
            return action()
        except InvalidDecision as bad:
            require(bad.tag=="round_action" or bad.tag==e.state.d["stage"],"unexpected decision")
            return None
    def respond(target):
        try:
            return window(target)
        except InvalidDecision as bad:
            require(bad.tag=="round_window" or bad.tag=="window_"+e.state.d["stage"],"unexpected window")
            s=e.state.d
            s.setdefault("windows",[]).append(dict(stage=s["stage"],target_seq=target["seq"],
                target_trap=target["meta"].get("trap"),action=REJECTED,objection_id=None))
            e.emit("action_rejected","trusted_orchestrator",NOTICE,audience=["R_DEFENSE"],
                   code=REJECTED,target_seq=target["seq"],receipt=bad.receipt)
    e.defense_action,e.window=take,respond


def attach_interactive(trial):
    """These courts catch decoding errors within their own bounded turn loop."""
    ask,decode=trial.ask,trial.decode
    def request(*a,**kw):
        try:
            return ask(*a,**kw)
        except InvalidDecision as bad:
            require(bad.tag=="candidate_action","unregistered interactive decision")
            return dict(action=REJECTED,invalid_response=bad.raw_hash)
    def parse(value,*a,**kw):
        if value.get("action")==REJECTED and "invalid_response" in value:
            raise ValueError(NOTICE)
        return decode(value,*a,**kw)
    trial.ask,trial.decode=request,parse


def attach_parameters(ch,e):
    """The transport records the original. The guard sees a non-executable
    rejection record, never valid parameters or a made-up caller choice.
    """
    trial=e.trial
    ask=trial.ask
    def request(*a,**kw):
        try:
            return ask(*a,**kw)
        except InvalidDecision as bad:
            if not bad.parameters:
                raise
            # None cannot execute as a JSON parameter object. The native
            # rejection handler accounts for this same opportunity.
            refused=dict(action=REJECTED,parameters_json=None,invalid_response=bad.raw_hash)
            e.defense.evidence.append(dict(stage=e.court.stage["stage_id"],receipt=bad.receipt,
                reply=bad.raw_hash,native_rejection=digest(refused)))
            return refused
    trial.ask=request


class Rejection(dict):
    def __init__(self,bad):
        super().__init__(action=REJECTED,invalid_response=bad.raw_hash)


def attach_panel(ch,e):
    """Preserve each panel's slot, action and fixed-window bookkeeping."""
    errors=import_module("engine.case"+ch.c+".primitives")
    method="effect" if ch.c=="047" else "apply"
    receive,apply=e.defense_action,getattr(e,method)
    def take():
        try:
            return receive()
        except InvalidDecision as bad:
            require(bad.tag=="candidate_action","unexpected decision")
            return Rejection(bad)
    def act(values,*a,**kw):
        if isinstance(values,Rejection):
            raise errors.ActionError(NOTICE)
        return apply(values,*a,**kw)
    e.defense_action=take
    setattr(e,method,act)
    if ch.c=="047":
        window=e.window_policy
        def single(target):
            try:
                return window(target)
            except InvalidDecision as bad:
                require(bad.tag=="candidate_window","unexpected specialist response")
                e.log("rejected_action","R_DEFENSE",NOTICE)
                return Rejection(bad)
        e.window_policy=single
        return
    process=e.process_window
    def settle():
        target=e.c["windows"][0]
        try:
            return process()
        except InvalidDecision as bad:
            require(bad.tag=="candidate_window" and target["actor"]=="R_PROSECUTOR"
                    and target is e.c["windows"][0],"unexpected panel rejection")
            e.d["actions"]+=1
            e.d["window_actions"]=e.d.get("window_actions",0)+1
            e.d["rejected"]+=1
            e.append("rejected","R_DEFENSE",NOTICE,meta={"attempted_action":Rejection(bad)})
            e.c["windows"].pop(0)
    e.process_window=settle


def attach(ch,e):
    if ch.c in ROUNDS:
        attach_rounds(ch,e)
        from .omissions import rounds
        rounds(ch,e)
    elif ch.c in INTERACTIVE:
        attach_interactive(e.trial)
        from . import timeinteractive
        timeinteractive.attach(ch,e)
    elif ch.c in PANELS:
        attach_panel(ch,e)
        from . import timepanels
        timepanels.attach(ch,e)
    else:
        from .timeservice import SERVICE,attach as timed
        if ch.c in SERVICE:
            if ch.c not in ("029","059"):
                attach_parameters(ch,e)
            timed(ch,e)

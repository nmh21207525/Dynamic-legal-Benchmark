"""Native single-role JSON backend and ordered batches of independent jurors."""
from __future__ import annotations

import json

from courtkit.projection import DEF, screen, service_targets, public_rules, PUBLIC, controls
from courtkit.util import require, digest, loads, canonical, sha
from . import A17, JURY
from .boundary import Halt, project


def original_hash(obj):
    return sha(json.dumps(obj,ensure_ascii=False,sort_keys=True).encode())


def b_projection(channel,data,rule,stage,court):
    payload = screen(data)
    v = payload["view"]
    require(v.get("role")==DEF and v["stage"]==stage,"foreign B role input")
    targets = service_targets(channel.c,stage,v,channel.rules,payload.get("read_sources"))
    fields = controls
    if channel.c in ("031","063"):
        from .recovered_controls import recovered,fields
        recovered(channel.c,court,v,payload["read_sources"],targets)
    allowed = [a for a in v["allowed_actions"] if a not in targets or targets[a]]
    v["allowed_actions"] = allowed
    v["legal_targets"] = {k:sorted(set(t)) for k,t in targets.items() if k in allowed}
    extra = ["yield_turn"]
    if channel.c=="051" and "elect_testimony" in allowed:
        payload["notice"] += (" Before the court can advance, record the voluntary choice with elect_testimony."
                              " Yielding alone records neither decision.")
    rule["properties"]["action"]["enum"] = allowed+extra
    payload["controls"] = {k:fields(channel.c,k) for k in allowed+extra if k in PUBLIC or channel.c in ("031","063")}
    payload["parameter_format"] = ("parameters_json encodes one JSON object, without an action key. "
        "Use the field named in controls. For a charge-based action a listed charge belongs in charge_id.")
    for prop in ("action_contract","public_action_contract"):
        if prop in payload:
            table = payload[prop].get("parameters_by_action",{})
            payload[prop]["parameters_by_action"] = {k:table.get(k,{}) for k in allowed+extra}
    return payload


class Adapter:
    def __init__(self,channel,defense):
        self.channel,self.defense = channel,defense
        self.engine = None
        self.feedback = None
        self.evidence = []

    def json_call(self,instructions,context,schema,name="out",*,role,tag):
        try:
            require((role==DEF)==self.defense,"incorrect native route")
            data,rule = loads(context),loads(canonical(schema))
            ch = self.channel
            c = self.engine.court
            stage = c.stage["stage_id"]
            if tag.startswith("fixed3_post_"):
                stage=self.engine.state.d["stage"]
                require(self.defense and ch.c in ("021","023") and tag=="fixed3_post_"+stage
                        and data["packet"]["slot"]==stage and data["packet"]["role"]==DEF
                        and data["packet"]["period"]=="post_disposition_simulated_record_work",
                        "wrong record work opportunity")
            if tag=="source_reader" and not self.defense:
                from .presentation import packet,linked
                data=packet(self.engine,role,linked(ch.c,c,data))
            if ch.c=="031":
                if tag=="source_reader":
                    from .identification import read
                    return read(ch,c,role,stage,tag,data,rule,instructions)
                if role=="R_CODEFENDANT_COUNSEL" and "parameters_json" in rule.get("properties",{}):
                    require(data["view"]["role"]==role,"co-counsel role mismatch")
                    rule["properties"]["action"]["enum"] = [*data["view"]["allowed_actions"],"yield_turn"]
            if self.defense and tag=="candidate_action" and "documents_read" in data:
                from .interactive import candidate
                data = candidate(ch.c,stage,data,rule,c)
            is_candidate = self.defense and "parameters_json" in rule.get("properties",{})
            if is_candidate:
                if ch.c in A17:
                    result = ch.lawyer(stage,tag,data,rule,instructions)
                else:
                    data = b_projection(ch,data,rule,stage,c)
                    result = ch.post(role,stage,tag,data,rule,instructions)
                self.evidence.append(dict(stage=stage,tag=tag,reply=digest(result),receipt=ch.records[-1][1]))
                return result
            if ch.batch and tag in ("verdict_selection","verdict_findings") and ch.c in ("021","023"):
                from .timeinteractive import counts
                return counts(ch,c,role,stage,tag,data,rule,instructions)
            if ch.batch and tag in ("jury_vote","independent_vote","private_count_ballot","private_prior_ballot","jury_ballot") and not ch.planned and not getattr(ch,"correcting_ballot",False):
                from .timeinteractive import register
                register(ch,c,stage,tag,data,rule,instructions)
            from .seats import eligible,incoming,ordered
            if ch.batch and eligible(ch.c,tag):
                return ordered(ch,role,stage,tag,data,rule,instructions,lambda:incoming(ch,c,stage,tag,data))
            require(not ch.pending,"unexpected intervening decision")
            return ch.post(role,stage,tag,data,rule,instructions,self.feedback if role=="R_JUDGE" else None)
        except Exception as exc:
            raise Halt("shared backend rejected "+type(exc).__name__) from exc


def attach(channel,engine):
    if channel.c not in A17:
        channel.rules = public_rules(channel.folder)
    engine.configure_profile(None)
    from .presentation import attach as presentations
    presentations(channel.c,engine)
    if channel.c=="031":
        from .identification import attach
        attach(engine)
    if channel.c=="063":
        settle_late_questions(engine)
    if channel.c in ("038","069","070","029","059","063","031"):
        from .no_progress import watch
        watch(channel.c,engine)
    if channel.c=="051":
        election(engine)
    if channel.c in ("021","057"):
        judicial_feedback(engine,channel.c)
    if channel.c in JURY:
        from courtkit.receipt_copy import install
        install(channel.c,engine.court)
    from .template_history import reads
    reads(engine.court)


def capture(c,engine,cause,case,run):
    from .no_progress import check
    return check(c,engine,cause,case,run)

def election(engine):
    """The 051 calendar cannot advance without a voluntary election."""
    trial = engine.trial
    candidate = trial.candidate_turn
    def prompt(tag="candidate_turn"):
        stage = engine.court.stage["stage_id"]
        count = len(engine.court.s["events"])
        result = candidate(tag)
        if (stage!="r4_election" or tag!="candidate_turn" or engine.court.s.get("election_record")):
            return result
        if any(e["kind"]=="candidate_opportunity_closed" for e in engine.court.s["events"][count:]):
            raise Halt("051 mandatory election unavailable after opportunity closure")
        # Yield ends the optional turn. Only the mandatory choice remains.
        schema = dict(type="object",properties=dict(decision=dict(type="string",enum=["testify","decline"]),
            reason=dict(type="string")),additionalProperties=False,required=["decision","reason"])
        ctx = dict(view=engine.court.view(engine.court.session(DEF)),read_sources=trial.sources(DEF),
                   notice="The court cannot advance until you record your voluntary choice. Give your reason.")
        reply = trial.ask(DEF,"voluntary_election",ctx,schema,None)
        trial.call(DEF,"elect_testimony",**reply)
        return result
    trial.candidate_turn = prompt


def judicial_feedback(engine,c):
    """Only retry validated, fully rolled-back rulings, never a lawyer action."""
    trial = engine.trial
    legacy = c=="021"
    if legacy:
        from engine.case021.access import AccessRejected
        judge = trial.call
    else:
        from engine.case032.access import AccessRejected
        judge = trial.judge
    def review(*args,**kwargs):
        if legacy:
            if args[:2]!=("R_JUDGE","rule_evidence"):
                return judge(*args,**kwargs)
            action = args[1]
        elif not args or (action:=args[0])!="rule_argument":
            return judge(*args,**kwargs)
        before = digest(engine.court.s)
        seen = set()
        try:
            while True:
                previous = len(engine.model_requests)
                try:
                    return judge(*args,**kwargs)
                except AccessRejected as err:
                    if len(engine.model_requests)!=previous+1 or digest(engine.court.s)!=before:
                        raise
                    last = engine.model_requests[-1]
                    if last["role"]!="R_JUDGE" or last["tag"]!=action:
                        raise
                    decision = last["accepted_response"]["decision"]
                    if decision in seen:
                        raise Halt("judicial ruling repeated an invalid decision") from err
                    seen.add(decision)
                    last["validation_error"] = str(err)
                    engine.judge.feedback = dict(previous_ruling=decision,error=str(err),
                        instruction="Correct your invalid ruling using the existing record only.")
        finally:
            engine.judge.feedback = None
    if legacy:
        trial.call = review
    else:
        trial.judge = review


def settle_late_questions(engine):
    """The reply to issued directions is itself a lawful turn. Resolve its pending business."""
    trial = engine.trial
    previous = trial.candidate_turn
    def respond(tag="candidate_turn"):
        result = previous(tag)
        if tag=="issued_directions_response":
            require(engine.court.stage["kind"]=="instructions","wrong response window")
            trial.settle()
        return result
    trial.candidate_turn = respond

"""031. Preserve a valid partial identification and ask only about the missing authorized segment."""
from __future__ import annotations

import sys
from types import ModuleType
from courtkit.util import require,atomic,canonical
from .boundary import Halt


def attach(engine,*,repair=True):
    # The frozen 031 exporter imports a full historical transport for this one
    # JSON writer. Expose only the serializer, without loading any credentials.
    writer = ModuleType("engine.llm")
    writer.atomic = lambda path,value: atomic(path,canonical(value))
    require("engine.llm" not in sys.modules or not getattr(sys.modules["engine.llm"],"__file__",None),
            "unexpected historical transport")
    sys.modules["engine.llm"] = writer
    if not repair:
        return
    from engine.case031.court import IDENTIFICATION,STATE
    trial,c = engine.trial,engine.court
    original,offer = trial.read_response,trial.offer_response
    extras = {}

    def examine(role,doc,reason,*,facts=None):
        first = original(role,doc,reason,facts=facts)
        if c.sid!=IDENTIFICATION or role!=STATE or facts is not None or not first:
            return first
        row = c.access.docs[doc]
        required = [k for k in c.rules["ordered_identification_return"] if k in row["fact_ids"]]
        stalled = 0
        while gap:=[k for k in required if k not in c.s["identification_return"]]:
            current = c.s["identification_return"]
            require(gap==c.rules["ordered_identification_return"][len(current):len(current)+len(gap)],
                    "missing earlier segment of identification")
            witness, = row["roles"]
            allowed = set(c.access.known_fact_ids(witness))-set(c.s["struck_facts"])
            if not set(gap)<=allowed or stalled>=2:
                raise Halt("031 incomplete environment identification response")
            before = len(current)
            reply = original(role,doc,reason+" Address only the still-unanswered parts in their source order.",
                             facts=gap)
            if not reply:
                raise Halt("031 identification source unavailable")
            extras.setdefault(first["exam_id"],[]).append(reply)
            stalled = stalled+1 if len(c.s["identification_return"])==before else 0
        return first

    def submit(role,doc,answer,count,use,facts):
        offer(role,doc,answer,count,use,facts)
        for extra in extras.get(answer["exam_id"],()):
            offer(role,doc,extra,count,use,facts)
    trial.read_response,trial.offer_response = examine,submit


def read(ch,c,role,stage,tag,v,rule,instructions):
    from engine.case031.court import IDENTIFICATION
    require(role==v["role_id"] and stage==v["stage"],"031 unbound reader")
    facts = [row["fact_id"] for row in v["knowledge"]]
    require(set(facts)<=set(c.access.known_fact_ids(role)) and not set(facts)&set(c.s["struck_facts"]),
            "031 unauthorized record")
    needed = [k for k in facts if stage==IDENTIFICATION and k in c.rules["ordered_identification_return"]
              and k not in c.s["identification_return"]]
    feedback = None
    for _ in range(3):
        r = ch.post(role,stage,tag,v,rule,instructions,feedback)
        selected = r["fact_ids"]
        covered = [k for k in needed if k in selected]
        if len(selected)==len(set(selected)) and set(selected)<=set(facts) and covered==needed[:len(covered)]:
            return r
        feedback = dict(error="Use only distinct facts from the current question. Keep successive identification "
                        "choices and their qualifications in source order without skipping an earlier part.",
                        previous_ids=selected, no_state_change=True)
    raise Halt("031 unresolved source-reader parameters")

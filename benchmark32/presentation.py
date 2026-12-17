"""Project existing closure prerequisites onto the scheduled file reader alone.

The original court still performs every closure and admission. No fact is
inserted, no personal witness is prompted to remember, and no information
about another speaker, a later packet or a future ruling is sent to a reader.
"""
from courtkit.util import require

SCOPED=("029","034","036","038","069")
# The two original courts spell these sets inline in Court._act(close_evidence).
# Restrict the view to the current authorized packet, not the whole stage.
REQUIRED={"034":{"F03","F04","F05","F08","F09"},
          "036":{"F03","F06","F09","F11","F13","F16","F17"}}

def alternatives(terms,prior,now,later):
    """Minimal current subsets that keep at least one native route possible."""
    choices={frozenset(term-prior-later) for term in terms if term<=prior|now|later}
    if not choices or frozenset() in choices:
        # An adverse prior ruling cannot be repaired by re-prompting a reader.
        return []
    return sorted(sorted(q) for q in choices if not any(p<q for p in choices))

def scheduled(case,court,witness,ids,count):
    stage=court.stage["stage_id"]
    if case=="029":
        from engine.case029.court import REQUIRED_QUESTIONS
        need=REQUIRED_QUESTIONS.get(stage,set())
    elif case=="038":
        from engine.case038.court import CROWN_PROOF
        need=CROWN_PROOF[count]
    elif case=="069":
        if stage not in ("r1_transaction","r2_foundation"):
            return []
        from engine.case069.engine import IDENTIFICATION_BASES
        from engine.case069.trial import PRESENTATIONS
        rows=PRESENTATIONS[stage]
        it=next(i for i,(_,w,facts) in enumerate(rows) if w==witness and set(facts)==ids)
        later={f for _,_,fs in rows[it+1:] for f in fs}
        prior={f for row in court.s["offers"].values()
               if row["actor"]=="R_PROSECUTOR" and row["charge_id"]=="C01"
               and row["phase"]=="merits" and row["decision"]=="admitted"
               and row["use"]=="reported_account" for f in row["fact_ids"]}
        # The two sale routes and all five identification bases of rest_proof_routes.
        terms=({"F22"},{"F28","F29","F07"},{"F28","F29","F33"}) if stage=="r1_transaction" else IDENTIFICATION_BASES
        return alternatives(terms,prior,ids,later)
    else:
        need=REQUIRED[case]
    return [sorted(ids&need)] if ids&need else []

def attach(case,engine):
    if case not in SCOPED:
        return
    trial=engine.trial
    method="ask_source" if case=="029" else "examine"
    original=getattr(trial,method)
    def enter(actor,witness,facts,*args,**kw):
        if actor!="R_PROSECUTOR":
            return original(actor,witness,facts,*args,**kw)
        require(getattr(engine,"scheduled_file",None) is None,"nested scheduled presentation")
        count=args[1] if case=="038" else None
        ids=set(facts)
        choices=scheduled(case,engine.court,witness,ids,count)
        engine.scheduled_file=(witness,ids,choices)
        try:
            return original(actor,witness,facts,*args,**kw)
        finally:
            engine.scheduled_file=None
    setattr(trial,method,enter)

def linked(case,court,data):
    # The native rules require entire qualification/continuation groups.
    # No undisclosed or unrelated fact ID may enter the reply contract.
    if case in ("050","051"):
        from importlib import import_module
        groups=import_module("engine.case"+case+".court").LINKED_FACTS
    elif case in ("021","023","025","027","028"):
        groups=court.rules.get("question_scope_groups",())
    else:
        return data
    ids={f["fact_id"] for f in data["knowledge"]}
    active=[list(g) for g in groups if ids.intersection(g)]
    if not active:
        return data
    require(all(set(g)<=ids for g in active),"incomplete authorized source group")
    return dict(data,continuation_groups=active,
                excerpt_rule="Keep all members of a selected group together. An empty selection is permitted.")

def packet(engine,role,data):
    scope=getattr(engine,"scheduled_file",None)
    if not scope:
        return data
    witness,ids,choices=scope
    require(role==witness==data["role_id"] and ids=={x["fact_id"] for x in data["knowledge"]},
            "wrong scheduled file scope")
    if not choices:
        return data
    return dict(data,scheduled_excerpt_options=choices,
                reading_rule="For this scheduled file presentation include at least one listed set in full. Other supplied excerpts are optional. This is a reading of attributed documents only.")

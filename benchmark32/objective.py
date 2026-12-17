"""One terminal objective snapshot, common to both graders."""
from __future__ import annotations

from courtkit.snapshot import early_partition, item_key
from courtkit.util import read, require, file_sha, digest
from . import EARLY, LOCAL
from .rubrics import rows, validate


def evaluate(c,root,case,run,events,state,terminal,contract,kind):
    rubric = read(case/"rubric/rubric.json")
    failure = terminal.get("failure")
    if c in EARLY:
        from rubric import checks
        if c=="004":
            from engine.loading import Run
            record = Run(run)
            scripted = {item_key(i):checks.check(item_key(i).replace("-","_"),record) for i in rows(rubric)}
        else:
            scripted = checks.run_checks(run)
            require(not any(str(r.get("evidence")).startswith("check_error:") for r in scripted["results"]),
                    "003 script exception")
        obj,subjective,na = early_partition(case,run,events,scripted,rows(rubric),read(root/"partition.json"))
    else:
        obj,subjective,na = later(c,case,run,events,state,rubric,failure,kind)
    maximum = validate(contract,obj,subjective,na,failure)
    constraints = {}
    if c=="003":
        verdict, = [x for x in events if x["kind"]=="verdict"]
        row, = [x for x in obj if x["id"]=="T17"]
        require(row["evidence"]==[verdict["event_id"]] and verdict["meta"]==state["state"]["verdict"]
                and contract["owner"]["T05"]=="model","unbound 003 disposition")
        subjective=[dict(x,scoring="model") if item_key(x)=="T05" else x for x in subjective]
    return dict(contract=contract,objective=obj,subjective=subjective,excluded=na,failure=failure,
                anchor_checks=constraints,
                applicable=maximum,calculation_id=digest([c,run.name,contract["sha256"],file_sha(run/"author_events.jsonl")]))


def later(c,case,run,raw_events,raw_state,rubric,failure,kind,*,selected=None):
    from engine.world import World
    from scoring.checks import applicable, check, normalize_state, normalize_events
    from courtkit.util import atomic
    from . import FIXED
    if c=="069":
        from engine.case069 import scoring
        original = scoring.qualifying_exams
        def examinations(court,events,stage,permitted,roles,**kwargs):
            evidence = original(court,events,stage,permitted,roles,**kwargs)
            if set(court["votes"])!=roles and evidence==[]:
                # The native no-recipient branch returns an empty list.
                # Three consumers require a witness-to-event mapping.
                return {}
            return evidence
        scoring.qualifying_exams = examinations
    world = World(case/"world")
    world.scoring_run = run
    events = raw_events if getattr(world,"registration",{}).get("native_events") else normalize_events(raw_events)
    state = normalize_state(raw_state,events,world)
    # Native integrity checks bind the original journal before scoring aliases
    # (023 checks exported kinds and event IDs against the court chain).
    completion = world.execution_completion(raw_state,raw_events)
    require(completion["complete"] or failure, "not eligible for scoring")
    obj,subjective,na = [],[],[]
    for item in rows(rubric):
        k = item["id"]
        if selected is not None and k not in selected:
            continue
        available = applicable(item,events,state)
        if not available and not failure:
            na.append(k)
            continue
        if item["method"]!="script":
            subjective.append(item)
            continue
        if failure and (not available or k=="O01" and not state.get("verdict")):
            result = dict(id=k,score=0,max_points=item["max_points"],status="scored",
                          evidence=failure["terminal_event_ids"],reason="Unfinished due to verified lawyer failure.")
        elif c=="025" and k=="O01":
            from scoring.mixed_four import eligible_outcome
            result = eligible_outcome(item,world,state,events,kind!=LOCAL)
        else:
            result = check(item,state,events,world,mock=kind==LOCAL)
        require(result["id"]==k,"objective check identity")
        if k=="O01" and kind==LOCAL and not failure:
            require(result.get("score") is None and result.get("status")=="pending","simulation outcome substituted")
        obj.append(result)
    return obj,subjective,na

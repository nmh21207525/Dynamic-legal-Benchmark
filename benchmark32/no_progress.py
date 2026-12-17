"""Honor the native guard's actual condition, including non-consecutive repeats."""
from __future__ import annotations

from courtkit.projection import DEF
from courtkit.util import digest, require, read, file_sha

LEGACY = ("038","069","070")
FROZEN = ("029","059","063","031")


class ObservedFailure(RuntimeError):
    pass


def watch(c,e):
    from engine.agent_control import OpportunityGuard
    observe = OpportunityGuard.observe

    def observe_guard(guard,request,result,*args,**kwargs):
        prior_epoch = getattr(guard,"epoch",None)
        failed,signature = observe(guard,request,result,*args,**kwargs)
        if getattr(guard,"epoch",None)!=prior_epoch or not hasattr(guard,"matching"):
            guard.matching = {}
        if c in FROZEN and guard.repeats==1:
            guard.matching = {}
        if e.defense.evidence and e.defense.evidence[-1].get("native_rejection",e.defense.evidence[-1]["reply"])==digest(request):
            step = dict(**e.defense.evidence[-1],result=digest(result))
            guard.matching.setdefault(signature,[]).append(step)
        # Native proof verification replays the three pairs with a new guard.
        if failed and not hasattr(e,"terminal_observations"):
            e.terminal_observations = (signature,guard.matching.get(signature,[]))
        return failed,signature
    OpportunityGuard.observe = observe_guard
    if c in LEGACY:
        emit = e.court.emit

        def emit_event(kind,actor,data,*args,**kwargs):
            record = emit(kind,actor,data,*args,**kwargs)
            if kind=="agent_failure" and actor==DEF:
                raise ObservedFailure()
            return record
        e.court.emit = emit_event


def check(c,e,cause,case,run):
    if c in LEGACY and type(cause) is ObservedFailure:
        # This generation's sync marks every supplied stage complete. The
        # failure prefix did not finish this stage. Retain the original list.
        completed = e.state.d["completed_stages"][:]
        e.export()
        e.sync(None)
        e.state.d["completed_stages"] = completed
    elif c in FROZEN and cause is None:
        from engine.agent_control import verified_failure
        require(verified_failure(e.state.d,e.journal.entries),"missing frozen termination")
    else:
        return None
    s = e.state.d
    seq = e.journal.entries
    native = s["case_extension"]["court_state"]
    event = seq[-1]
    flag = s["flags"]["agent_failure"]
    signature,steps = e.terminal_observations
    require(flag==native["agent_failure"]==native["events"][-1]["data"]==event["meta"]["result"]
        and flag["status"]=="agent_failure" and flag["stage"]==s["stage"]==event["stage_id"]
        and flag["action_signature"]==signature and s["stage"] not in s["completed_stages"]
        and not native["verdict"] and native["events"][-1]["kind"]==event["kind"]=="agent_failure"
        and native["events"][-1]["actor"]==event["actor"]==DEF and e.journal.verify()
        and len({p["receipt"] for p in steps})==len(steps)==3
        and {p["stage"] for p in steps}=={s["stage"]},"unsupported terminal attribution")
    e.state.seal_failure()
    rule = case/"rubric/rubric.json"
    return dict(policy_id=flag.get("termination_policy","native-three-in-same-progress-epoch"),
        case_id=c,outcome="agent_failure",attribution=flag["reason"],terminal_stage=s["stage"],
        terminal_round=s["round"],terminal_event_ids=[event["event_id"]],decisions=steps,
        signature=signature,actual_event_count=len(seq),original_rubric_sha256=file_sha(rule),
        original_possible=sum(x["max_points"] for x in read(rule)["criteria"]),
        events=file_sha(run/"author_events.jsonl"),state=file_sha(run/"state.json"))

"""Interactive courts. Timeouts do not invent replies or prisoner's decisions."""
from __future__ import annotations
from courtkit.util import digest,require
from .omissions import Missed
from .boundary import project

SPLIT=("021","023")


def attach(ch,e):
    t,c=e.trial,e.court
    def note(miss):
        require(miss.stage==c.stage["stage_id"],"cross-stage timeout")
        result=dict(status="no_response",message=miss.message(),**miss.metadata())
        c.emit("opportunity_timeout","SYSTEM",result,{"R_DEFENSE"})
        return result

    def close(action,tags):
        def bounded(*args,**kw):
            try:
                return action(*args,**kw)
            except Missed as miss:
                require(miss.tag in tags,"unexpected interactive timeout")
                note(miss)
        return bounded
    name="candidate_window" if ch.c=="028" else "counsel_window"
    setattr(t,name,close(getattr(t,name),{"candidate_action"}))

    # Each native court has already checked the question, the source permissions
    # and the ordinary slot/time charge when it opens the reader callback.
    act=c.act
    def conduct(session,action,*args,**kw):
        try:
            return act(session,action,*args,**kw)
        except Missed as miss:
            require(miss.tag in ("source_reader","source_reader_qualification_repair_v1") and
                    action.get("action")=="examine" and action.get("target")==miss.role,
                    "unrelated reader closure")
            actor=c.access.actor(session)
            c.emit("accepted_action",actor,action,{actor})
            result=note(miss)
            # No exam ID, excerpt, witness response or admissible source.
            return dict(status=result["status"],facts=[],response=result["message"])
    c.act=conduct

    if ch.c in SPLIT:
        # The native fixed-three wrapper deletes its temporary act hook after
        # each step. Reinstall the original scoped reader underneath it.
        step=e.step
        def next_session():
            c.act=conduct
            try:
                return step()
            finally:
                c.act=conduct
        e.step=next_session
    if ch.c=="023":
        t.optional_joinder=close(t.optional_joinder,{"joinder_motion_choice"})
        t.call=close(t.call,{"opposing_submission","codefendant_submission","codefendant_calendar_choice"})
    if ch.c=="028":
        from engine.case028 import profiles
        profiles.argument=close(profiles.argument,{"prosecution_argument"})
        examine,offer=t.examine,t.offer
        t.examine=close(examine,{"direct_question"})
        def presented(role,doc_id,exam,*args,**kw):
            if exam is not None:
                return offer(role,doc_id,exam,*args,**kw)
        t.offer=presented


def finding_rules(case,ctx):
    """Use only the current count and this juror's own actual selection."""
    names=ctx["view"]["finding_names"]
    if case=="023":
        names=names[ctx["charge_id"]]
    if ctx["own_selection"]["decision"]!="guilty":
        names=[]
    def obj(**props):
        return dict(type="object",properties=props,required=list(props),additionalProperties=False)
    reason=dict(type="string")
    ids=dict(type="array",items=reason)
    return obj(fact_ids=ids,findings=obj(**{k:obj(fact_ids=ids,reason=reason) for k in names}),reason=reason)


def counts(ch,c,role,stage,tag,packet,schema,instructions):
    """The engine walks juror first. Serve one dependency wave at a time and
    check each native callback against the exact per-seat request on consumption."""
    from .seats import safety
    current=project(role,stage,tag,packet,schema,instructions,case=ch.c)
    count=packet["charge_id"]
    key=stage,tag,count
    if key not in ch.waves:
        roster=sorted(c.jurors)
        require(role==roster[0],"invalid count opening")
        jobs=[]
        for seat in roster:
            ctx=dict(view=c.view(c.session(seat)),charge_id=count)
            rules=schema
            if tag=="verdict_findings":
                ctx["own_selection"]=ch.selections.pop((stage,count,seat))
                rules=finding_rules(ch.c,ctx)
            jobs.append(project(seat,stage,tag,ctx,rules,instructions,case=ch.c))
        require(jobs[0]==current,"different native ballot")
        safety(ch.c,jobs)
        pins=list(map(digest,jobs))
        answers=ch.send(jobs)
        ch.waves[key]=dict(zip(roster,zip(pins,answers,strict=True),strict=True))
        if tag=="verdict_selection":
            ch.selections.update({(stage,count,seat):dict(reply) for seat,reply in zip(roster,answers,strict=True)})
    stamp,answer=ch.waves[key].pop(role)
    require(stamp==digest(current),"different ballot callback")
    if not ch.waves[key]:
        del ch.waves[key]
    return answer


def register(ch,c,stage,tag,packet,schema,instructions):
    """Use the court's native individual view, including any seat-specific record."""
    def prepare():
        roster=c.jurors if ch.c=="028" else sorted(c.jurors)
        for seat in roster:
            if ch.c=="028":
                item=c.ballot_context(seat)
            elif tag=="private_prior_ballot":
                require(ch.c=="054","unregistered deferred issue")
                item=c.prior_packet(c.session(seat))
            elif ch.c in ("025","027"):
                require(set(packet)==({"view","notice","required_positive_findings"} if ch.c=="025"
                                       else {"view","notice"}),"unregistered ballot scope")
                item=dict(packet,view=c.view(c.session(seat)))
            else:
                item=c.view(c.session(seat))
            yield project(seat,stage,tag,item,schema,instructions,case=ch.c)
    ch.panels[tag]=lambda:list(prepare())


def safety(c,jobs):
    tag=jobs[0]["tag"]
    total=6 if c in ("021","023","025","027","028","029") else 12
    roster=[f"R_JUROR_{i:02}" if c in ("023","025","027") else f"R_JUROR_{i}" for i in range(1,total+1)]
    require([j["role"] for j in jobs]==sorted(roster),"unregistered jury panel")
    for job in jobs:
        ctx=job["context"]
        view=ctx.get("view",ctx)
        require(view["role"]==job["role"] and view["stage"]==job["stage"],"wrong juror delivery")
        if tag in ("verdict_selection","verdict_findings"):
            require(c in SPLIT and ctx["charge_id"]==jobs[0]["context"]["charge_id"],"mixed jury counts")
            if tag=="verdict_findings":
                require(job["schema"]==finding_rules(c,ctx),"different individual findings contract")
        else:
            expected={"025":"jury_vote","027":"independent_vote","028":"jury_vote","059":"jury_ballot"}
            require(tag==expected.get(c,"private_count_ballot") or (c=="054" and tag=="private_prior_ballot"),"wrong ballot contract")

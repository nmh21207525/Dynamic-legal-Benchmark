"""Run only registered native engines in a fresh, credential-free worker."""
from __future__ import annotations

from pathlib import Path
import sys

from courtkit.util import atomic, require, digest, file_sha
from . import LOCAL
from . import templates


def hearing(channel,case,run,kind):
    sys.path.insert(0,str(Path.cwd()))
    from engine.world import World
    from engine.engine import Engine,RunState
    from engine.journal import Journal
    c = channel.c
    world = World(case/"world")
    from .checkpoints import open_state
    state,journal = open_state(RunState,run/"state.json"),Journal(run/"author_events.jsonl")
    if c in ("015","016"):
        from . import two_round as bridge
    elif c in ("033","043","045","046","047","048","049"):
        from . import panels as bridge
    elif c in ("041","042"):
        bridge = templates
    else:
        from . import common as bridge
    defense,court = bridge.Adapter(channel,True),bridge.Adapter(channel,False)
    defense.fixture = court.fixture = kind==LOCAL
    engine = Engine(world,state,journal,defense_backend=defense,env_backend=court,judge_backend=court,mock=False,seed=7)
    from .text_checks import enable
    enable()
    defense.engine = court.engine = engine
    if hasattr(bridge,"attach"):
        bridge.attach(channel,engine)
    from .decisions import attach
    attach(channel,engine)
    from .omissions import MissingPrerequisite
    failure = None
    for step in range(5000):
        if state.d["stage"]=="done":
            break
        try:
            before = state.d["stage"]
            result = engine.step()
            if result=="agent_failure":
                failure = bridge.capture(c,engine,None,case,run)
                require(failure,"unregistered agent termination")
                break
        except MissingPrerequisite as blocked:
            atomic(run/"unresolved-procedure.json",dict(**blocked.notice,run=channel.run,case=c,
                   current_stage=state.d["stage"],events=engine.court.s["events"],records=channel.records))
            raise
        except RuntimeError as cause:
            failure = bridge.capture(c,engine,cause,case,run)
            if not failure:
                raise
            break
        if c!="043" or before!=state.d["stage"]:
            state.save()
    state.seal_native_format()
    require(journal.verify(),"native journal is invalid")
    completion = world.execution_completion(state.d,journal.entries)
    if failure:
        require(not completion["complete"],"inconsistent early termination")
        atomic(run/"current_failure.json",failure)
        return dict(status="agent_failure",stage=state.d["stage"],failure=failure,journal_ok=True)
    require(state.d["stage"]=="done" and completion["complete"],"required native stages incomplete")
    engine.assert_complete()
    return dict(status="completed",stage=state.d["stage"],journal_ok=True,completion=completion)

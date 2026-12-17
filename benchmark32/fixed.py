"""Current-hearing bridge for the 005 and 006 three-round engines."""
from copy import deepcopy
from pathlib import Path
import sys

from courtkit.util import require, loads
from courtkit.projection import DEF
from .boundary import Halt


def controls(e,context,schema):
    targets = {}
    if "target_event" in context:
        row = context["target_event"]
        target = e.event_by_seq(row["id"])
        require(target and DEF in target["audience"] and target["actor"]==row["actor"] and
                row["text"]==target["text"] and row["kind"]==target["kind"],"wrong fixed window")
        return
    scope = [q for q in e.journal.entries if DEF in q["audience"]]
    targets["read_document"] = [d["doc_id"] for d in context["documents"]]
    targets["examine"] = context["witnesses_available"]
    targets["offer_exhibit"] = list(context["read_documents"])
    targets["read_record"] = [q["event_id"] for q in scope]
    targets["object"] = [q["event_id"] for q in scope if q["actor"]!=DEF and set(q["audience"])!={DEF}]
    targets["file_motion"] = [m["motion_id"] for m in context["motion_catalog"]]
    targets["read_law"] = list(e.law_titles())
    targets["consult_expert"] = list(context["available_experts"])
    actions = [k for k in context["allowed_actions"] if k not in targets or targets[k]]
    if e.stage["kind"]=="preparation":
        actions = [k for k in actions if context["hours_rates"].get(k,0)<=context["hours_left"]]
    context["allowed_actions"] = actions
    context["legal_targets"] = {k:targets[k] for k in actions if k in targets}
    context["parameter_guide"] = {
        "target":"Use a listed ID when available. Use the full current event ID for an objection.",
        "references":"List of document, legal or event ID strings. Motions must include applicable legal authority.",
        "query":"Search terms for a lookup.", "text":"Question, submission, or full file content.",
        "write_artifact":"One plain filename, excluding versions. Minimum 120 characters for .csv or 300 otherwise.",
        "request_instruction":"Set text and include authority effective at the cutoff in references.",
        "offer_exhibit":"Use a read document ID and specify purpose.",
        "request_discovery/hire_investigator":"Use a document ID or describe the topic in query.",
        "subpoena":"Identify the requested record and state a purpose or relevance of at least 8 characters."}
    require(set(actions)<=set(schema["properties"]["action"]["enum"]),"fixed court exposes unknown action")
    schema["properties"]["action"]["enum"] = actions


class Backend:
    def __init__(self,channel,defense):
        self.channel,self.defense = channel,defense
        self.engine = None

    def json_call(self,instructions,context,schema,name,*,role,tag):
        try:
            require((role==DEF)==self.defense,"wrong fixed court backend")
            v,rule = loads(context),deepcopy(schema)
            if self.defense:
                controls(self.engine,v,rule)
            return self.channel.post(role,self.engine.state.d["stage"],tag,v,rule,instructions)
        except Exception as exc:
            raise Halt("fixed court request failure") from exc


def hearing(channel,case,run,kind):
    sys.path.insert(0,str(Path.cwd()))
    from engine.engine import Engine, World, Journal, RunState
    defense,court = Backend(channel,True),Backend(channel,False)
    from .checkpoints import open_state
    e = Engine(World(case/"world"),open_state(RunState,run/"state.json"),Journal(run/"author_events.jsonl"),
               defense_backend=defense,env_backend=court,judge_backend=court,mock=False,seed=7)
    defense.engine = court.engine = e
    from .testimony import attach_fixed
    attach_fixed(channel,e)
    from .decisions import attach_rounds
    attach_rounds(channel,e)
    from .omissions import rounds
    rounds(channel,e)
    for _ in range(1200):
        if e.state.d["stage"]=="done":
            break
        e.step()
    e.state.save()
    done = e.assert_complete()
    require(e.journal.verify() and done["complete"] and run.name==channel.run,"fixed trace not eligible")
    flags = e.state.d["flags"]
    if flags.get("jury_votes"):
        votes = flags["jury_votes"]
        require([v["juror"] for v in votes]==list(range(1,7)) and
                flags["verdict"]==e.combine_votes(votes),"unbound jury result")
    require(flags.get("verdict_done") and flags.get("verdict"),"no fixed disposition")
    return dict(status="completed",stage="done",journal_ok=True,completion=done)

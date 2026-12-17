"""Serve a single eligible panel at a time and preserve real objection windows."""
from __future__ import annotations

from courtkit.choices import narrow, ids
from courtkit.projection import DEF, public_rules, screen
from courtkit.util import require, loads, canonical
from .boundary import Halt


def continuing_view(engine,data,schema,channel):
    p = screen(data)
    window = p.get("submission_window") or p.get("tender")
    if window:
        require(window["actor"]!=DEF and window["target_id"],"invalid window")
        narrow(p,["pass","object"],{"object":[window["target_id"]]},["pass"])
    else:
        kind = p["stage"]["kind"]
        sessions = engine.panel
        targets = dict(read_document=ids(p["documents"],"doc_id"),read_law=ids(p["legal_catalog"],"legal_id"),
            examine=ids(p["source_readers"],"role_id") if kind=="examination" else [],
            object=[r[k] for key,k in (("arguments","argument_id"),("offers","offer_id"))
                    for r in p[key] if r["actor"]!=DEF and kind!="jury"],
            request_discovery=[p["available_inventory_request"],*p["unprovided_record_request_ids"]],
            move_sufficiency=p["live_matters"] if sessions and sessions["prosecution_closure"]
                and kind in ("examination","ruling") else [],write_artifact=channel.rules["required_artifacts"])
        if channel.c=="043":
            for offer in p["offers"]:
                offer["actor"] = engine.c["offers"][offer["offer_id"]]["actor"]
            targets["object"] = [x[k] for seq,k in (("arguments","argument_id"),("offers","offer_id"))
                                 for x in p[seq] if x["actor"]!=DEF]
            targets["read_offer"] = ids(p["offers"],"offer_id")
            targets["move_object"] = p["object_motion_targets"] if targets["move_sufficiency"] else []
        targets["request_instruction"] = []
        if kind=="instruction":
            targets["request_instruction"] = ([r["id"] for r in engine.eligible_instructions()] +
                                              [r["version_id"] for r in p["issued_directions"] if r["active"]])
        omit = [k for k in ("opening","closing") if not engine.d["stage"].endswith("_"+k)]
        if not sessions or kind=="jury":
            omit.append("clarify")
        if sessions and not sessions["evidence_closure"] and kind in ("examination","ruling"):
            targets["offer"] = ids(p["exam_ids"],"exam_id")
        else:
            targets["offer"] = []
        if p["prosecution_presentations_remaining"]:
            omit.append("advance")
        narrow(p,p["action_schema"]["properties"]["action"]["enum"],targets,["advance","pass"],omit)
    schema["properties"]["action"]["enum"] = p["allowed_actions"]
    return p


class Adapter:
    def __init__(self,channel,defense):
        self.channel,self.defense = channel,defense

    def json_call(self,instructions,context,schema,name="out",*,role,tag):
        try:
            require((role==DEF)==self.defense,"role mismatch")
            e,ch = self.engine,self.channel
            stage = e.d["stage"]
            v,s = loads(context),loads(canonical(schema))
            if ch.c=="043" and not self.defense:
                from .exchange import env_call
                return env_call(ch,role,stage,tag,v,s,instructions,engine=e)
            if ch.batch and tag in ("vote","poll_confirmation") and not ch.planned:
                from .timepanels import register
                register(ch,e,tag,v,s,instructions)
            if ch.batch and tag=="receive":
                from .panel_delivery import deliver
                return deliver(ch,e,role,stage,tag,v,s,instructions)
            require(not ch.pending,"intervening decision during panel receipt")
            if role==DEF and tag in ("candidate_action","candidate_window"):
                if ch.c not in ("033","043"):
                    if ch.c=="047":
                        heard=[dict(event_id=r["event_id"],stage=r["stage_id"],kind=r["kind"],
                                    actor=r["actor"],text=r["text"]) for r in e.journal.entries[ch.cursor:]
                               if r["kind"]=="no_source_answer" and DEF in r["audience"]]
                        if heard:
                            v["heard_source_returns"]=heard
                    return ch.lawyer(stage,tag,v,s,instructions,e.journal.entries)
                if ch.c=="043" and "text_encoding" in v:
                    from scoring.packing import expand_payload
                    v = expand_payload(v)
                v = continuing_view(e,v,s,ch)
                for event in reversed(e.journal.entries[ch.cursor:]):
                    if event["actor"]==role and (event["kind"]=="rejected" or
                                                 event["kind"]=="tool_result" and DEF in event["audience"]):
                        v["last_private_result"] = dict(actor=role,event_id=event["event_id"],
                            kind=event["kind"],text=event["text"],stage=event["stage_id"])
                        break
                ch.cursor = len(e.journal.entries)
                if ch.c=="043":
                    from scoring.packing import pack_payload
                    v = pack_payload(v)
            return ch.post(role,stage,tag,v,s,instructions)
        except Exception as error:
            raise Halt("invalid panel role packet") from error


def attach(channel,engine):
    engine.configure_profile(None)
    if channel.c=="043":
        from .exchange import terminal_export_only
        terminal_export_only(engine)
    if channel.c in ("033","043"):
        channel.rules = public_rules(channel.folder)


def capture(*args):
    return None

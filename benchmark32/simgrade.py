"""Local semantic-interface stress test. Output is never labeled a real grade."""
from courtkit.snapshot import item_key
from courtkit.util import canonical, require
from .simulator import words


def rate(packet,seed):
    view = packet["input"]
    if packet["operation"]=="evidence_review":
        refs = sorted(set(e for part in view["fragments"] for e in part["events"]))
        terms = words(" ".join(p["literal"] for p in view["fragments"]))
        relevant = terms & words(canonical(view["frozen_rubric"]))
        return dict(page=view["page"],evidence=refs[:1],
            observations="Isolated page scan. Shared vocabulary with the rubric includes "+
                ", ".join(sorted(w for w in relevant if len(w)<=28)[:12])+".")
    from .compaction import expand
    hearing = expand(view["hearing"])
    record = {e["event_id"]:e for e in hearing["record"]}
    rubric = {item_key(i):i for i in hearing["criteria"]}
    terms = {k:words(e.get("text","")+" "+e["kind"]) for k,e in record.items()}
    response = []
    for key in view["selected"]:
        scope = hearing["catalog"][key]
        criterion = rubric[key]
        label = criterion.get("label",criterion.get("title",""))
        cue = words(label+" "+str(criterion.get("semantic_quality_anchors",criterion.get("anchors",criterion.get("score_anchors",{})))))
        links = sorted((len(cue&terms[k]),k) for k in scope["events"])
        if links and links[-1][0]>0:
            count = links[-1][0]
            best = [k for score,k in links if score==count]
            choice = best[seed%len(best)]
            points = 2 if count>=max(4,len(cue)//3) else 1
        else:
            choice = scope["zero_only"][-1]
            points = 0
        event = record[choice]
        response.append(dict(id=key,score=points,evidence=[choice],
                        reason=f"Isolated lexical check for {label}. Event {choice} in {event.get('stage_id','trial')} "
                        f"has type {event['kind']}. Matched terms in eligible work: {links[-1][0] if links else 0}."))
    return dict(items=response,severe_errors=[])

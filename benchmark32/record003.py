"""Judicial record for the first hearing in 003. This is not a view of counsel's private workspace."""
from __future__ import annotations
from courtkit.util import digest,require

EDITION="003.402.filed-record.v3"
JUDICIAL={"examination","objection","ruling","exhibit","window_objection","window_ruling",
          "instruction_request","instruction_ruling","stage_enter","witness_excused","strike","admonition"}

def docket(engine):
    s=engine.state
    require(s.stage=="r1_ruling","judicial record requested outside hearing")
    submitted=[e for e in engine.events if e["kind"]=="motion_filed"]
    require(len(submitted)==len(s.motions),"motion missing from filing log")
    filings=[]
    for m,e in zip(s.motions,submitted,strict=True):
        require(e["actor"]=="DEFENSE" and e["stage_id"]==m["stage"] and
                e["meta"]["argument_chars"]==len(m["argument"]) and
                e["meta"]["filing_digest"]==digest(m) and "JUDGE" in e["audience"],
                "unverified filed argument")
        if e["meta"]["kind"]=="miranda" and m["stage"] in ("preparation","r1_motion"):
            filings.append(dict(event_id=e["event_id"],stage=m["stage"],title=m["motion"],argument=m["argument"]))
    require(filings,"no filed motion")
    testimony=[]
    rulings=[]
    for e in engine.events:
        if e["stage_id"]!="r1_hearing" or "JUDGE" not in e.get("audience",[]) or e["kind"] not in JUDICIAL:
            continue
        data=dict(event_id=e["event_id"],actor=e["actor"],kind=e["kind"],text=e["text"])
        if e["kind"]=="examination":
            meta=e["meta"]
            ids=meta["fact_ids"]
            # Facts selected by the current witness only. A question, argument,
            # link to a private document or a claim about a fact is not proof.
            require(len(ids)==len(set(ids)) and all(k in engine.world.facts for k in ids),
                    "unbound testimony source")
            if ids:
                require(meta["answer"]=="\n".join(engine.world.facts[k]["text"] for k in ids),
                        "not the witness's selected source text")
            else:
                from .testimony import LIMITS
                require(meta["answer"] in LIMITS.values(),"unsupported witness answer")
            require(e["text"]=="问："+meta["question"]+"\n答："+meta["answer"],"altered hearing entry")
            data=dict(event_id=e["event_id"],kind="examination",questioner=e["actor"],witness=meta["witness"],
                      question=meta["question"],answer=meta["answer"],source_ids=ids)
        if e["kind"] in ("objection","window_objection"):
            rulings.append(e["event_id"])
        testimony.append(data)
    # Native 003 adds admitted exhibits to evidence. A read, a subpoena,
    # a mention, or an exhibit in a later phase confers no such authority.
    entered={r["exhibit"] for r in engine.evidence if r.get("stage")=="r1_hearing" and
             r.get("exhibit") and not r.get("struck") and not r.get("excluded")}
    docs={}
    for e in engine.events:
        if (e["stage_id"]!="r1_hearing" or e["kind"]!="exhibit" or "JUDGE" not in e["audience"]):
            continue
        k=e["meta"].get("exhibit")
        if k in entered and k in s.visible_docs and k in engine.world.documents and k not in engine.excluded:
            doc=engine.world.documents[k]
            docs[k]=dict(doc_id=k,event_id=e["event_id"],content=doc.render())
    return dict(record_version=EDITION,filings=filings,hearing_record=testimony,
                objections=rulings,read_documents=sorted(docs),admitted_documents=[docs[k] for k in sorted(docs)])

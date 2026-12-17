"""Response boundary shared by HTTP, durable adoption and archive verification.

Checks only machine-readable constraints. Neither semantic judgments nor a
second chance at a completed defense decision belong in this layer.
"""
from __future__ import annotations

from dataclasses import dataclass
from courtkit.util import canonical, require
from .contract_envelope import unpack_reply as inner_reply,EchoMismatch
from .text_checks import OLD, PANEL

PANELS = ("033","045","046","047","048","049")
SOURCE_TAGS = ("source_reader","source_bound_examination","round_witness","select_testimony")
HINTS = {
    "envelope": "Return only the declared response fields. Do not copy role, operation or schema metadata.",
    "format": "Check every required field, array, type and enum. Return only the contract object.",
    "language": "Use the English text and punctuation required by this case.",
    "presentation": "For this scheduled reading, include all IDs of any one scheduled_excerpt_options set. Add only excerpts authorized in this packet.",
    "source": "Choose only identifiers from your own current source list, without inventions.",
    "group": "Keep all the linked parts of each selected source group, or omit that group.",
    "mode": "Choose at least one current source for facts. Use no source IDs for a memory limit.",
    "receipt": "Bind the acknowledgement to the exact item or revision in this request.",
    "limit": "The service ended an incomplete generation. Return a complete compact object.",
}


class ContractError(ValueError):
    def __init__(self,key):
        require(key in HINTS,"unknown correction reason")
        self.key=key
        super().__init__(key)


def unpack_reply(text,role,operation,schema,audit=None):
    try:
        return inner_reply(text,role,operation,schema,audit)
    except EchoMismatch as exc:
        raise ContractError("envelope") from exc


def native_text(case,reply):
    # Same character ranges as the original English-only engines. This is
    # a language constraint, never a criterion for a valid argument or claim.
    if case in ("003","004","005","006","015","016"):
        return
    pattern=PANEL if case in PANELS else OLD
    if pattern.search(canonical(reply)):
        raise ContractError("language")


def sourced(job,value):
    v=job["context"]
    if job["tag"]=="select_testimony":
        from .testimony import check
        check(v,value)
        return
    if "allowed_excerpt_ids" in v:
        pool=v["allowed_excerpt_ids"]
        ids=value["excerpt_ids"]
    else:
        if "available_facts" in v:
            pool=v["available_facts"]
        else:
            records=v["knowledge"] if "knowledge" in v else v["source_units"]
            pool={f["fact_id"] for f in records}
        ids=value["fact_ids"]
    if any(k not in pool for k in ids):
        raise ContractError("source")
    if job["tag"]=="source_reader" and v.get("scheduled_excerpt_options") and not any(
            set(group)<=set(ids) for group in v["scheduled_excerpt_options"]):
        raise ContractError("presentation")
    for group in v.get("continuation_groups",()):
        chosen=set(ids)
        if chosen.intersection(group) and not set(group)<=chosen:
            raise ContractError("group")


@dataclass(frozen=True)
class Contract:
    case: str
    job: dict
    shape: object

    @property
    def counsel(self):
        return self.job["role"]=="R_DEFENSE"

    def parse(self,text,audit=None):
        return unpack_reply(text,self.job["role"],self.job["tag"],self.job["schema"],audit)

    def check(self,value):
        from .network import check_json
        if self.counsel:
            # Worker records the actual invalid turn before issuing native
            # rejection feedback. Never regenerate a finished lawyer choice.
            return
        check_json(self.shape,value)
        if self.job["role"]=="SCORER" or self.case=="004":
            return
        native_text(self.case,value)
        op,v=self.job["tag"],self.job["context"]
        if op in SOURCE_TAGS:
            sourced(self.job,value)
        if op=="argument_receipt" and "argument_id" in v and value.get("argument_id")!=v["argument_id"]:
            raise ContractError("receipt")
        if op=="instruction_receipt" and "revision" in v and "revision" in value and str(value["revision"])!=str(v["revision"]):
            raise ContractError("receipt")


def wire_contract(case,job):
    from .network import admission
    shape={"type":"object"} if job["role"]=="SCORER" else admission(case,job)
    return Contract(case,job,shape)


def feedback(case,reason):
    if reason is None:
        return None
    # The 004 agent protocol has its own structured instructions. Other roles
    # keep their native schemas, including their independent ballot semantics.
    if case=="004" and reason!="envelope":
        return reason
    if reason in ("format","limit"):
        return None
    if case in ("003","005","006") and reason in ("mode","source"):
        return "hint:只从本次获准事实选取编号。选择 facts 时至少一项，其余记忆状态使用空数组。"
    return "hint:"+HINTS[reason]

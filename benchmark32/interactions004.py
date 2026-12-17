"""One auditable correction budget for every environment decision.

Counsel's completed reply is an observation even when it is an illegal action.
Only a provider-declared incomplete generation is a technical non-answer.
"""
from __future__ import annotations

from dataclasses import dataclass
from courtkit.util import loads, require
from .selection004 import WITNESS, HINTS, validate, must

MOTION = "identify_motion"
OPPOSE = "consider_objection"
ADJUDICATE = "decide_objection"
REBUT = "select_rebuttal"
BALLOT = "jury"
ELECTION = "election"
ENVIRONMENT = {MOTION:"R_JUDGE", OPPOSE:"R_PROSECUTOR", ADJUDICATE:"R_JUDGE",
               REBUT:"R_PROSECUTOR", ELECTION:"R_DEFENDANT"}
CORRECTABLE = ("malformed_completion", "truncated_completion")
MAX_CORRECTIONS = 1


def parse_content(content, counsel):
    require(type(content) is str, "missing assistant content")
    try:
        return loads(content)
    except (ValueError,RecursionError):
        if counsel:
            # Transport status was completed. Preserve the exact invalid text as
            # data, never as an action. The native parser consumes this decision.
            return content
        raise


@dataclass(frozen=True)
class Admission:
    job: dict

    @property
    def counsel(self):
        return self.job["role"]=="R_DEFENSE"

    def check(self, value):
        from .network import check_json
        if self.counsel:
            return
        job = self.job
        tag, view = job["tag"],job["context"]
        check_json(job["schema"],value)
        if tag==WITNESS:
            validate(view,value)
        elif tag==MOTION:
            must(value["motion"] in view["options"] and value["reason"].strip(),"remedy")
        elif tag==OPPOSE:
            must(value["target_id"]==view["target"]["id"],"target")
            ground = value["ground"]
            must(ground=="pass" or ground in view["grounds"] and value["reason"].strip(),"ground")
        elif tag==ADJUDICATE:
            must(value["target_id"]==view["target"]["id"],"target")
            must(value["reason"].strip(),"empty_reason")
            decision = value["decision"]
            ids = value["scope"]
            must(decision in view["options"],"remedy")
            must(len(ids)==len(set(ids)) and all(i in view["lines"] and view["lines"][i].strip() for i in ids)
                 and bool(ids)==(decision=="clarify"),"reference")
        elif tag==REBUT:
            ids = value["segments"]
            must(ids and len(ids)==len(set(ids)) and all(i in view["options"] for i in ids)
                 and ("general" not in ids or len(ids)==1),
                 "reference")
        elif tag==BALLOT:
            must(value["reason"].strip(),"empty_reason")
        else:
            require(tag==ELECTION,"unregistered 004 environment operation")


def check_actor(job):
    """Fail before making a request if an adapter crosses a role boundary."""
    role,tag,view=job["role"],job["tag"],job["context"]
    if role=="R_DEFENSE":
        require(tag in (job["stage"],"window_"+job["stage"]),"wrong defense decision")
        return
    if tag==WITNESS:
        require(role in ("R_ATTENDANT","R_CLERK","R_COMPANION","R_DEFENDANT","R_DETECTIVE",
                         "R_LANDLORD","R_OFFICER","R_SISTER","R_SURGEON","R_VICTIM")
                and set(view)=={"speaker","function","channel","lines","sources","limits"}
                and (view["channel"]=="court" or view["channel"]=="consultation" and role=="R_DEFENDANT"),
                "wrong witness audience")
    elif tag==BALLOT:
        require(set(view)=={"juror","charges","evidence","closing_arguments","instructions"}
                and type(view["juror"]) is int and 1<=view["juror"]<=6 and role==f"R_JUROR_{view['juror']}"
                and job["stage"]=="r2_verdict", "wrong ballot audience")
    else:
        fields = {MOTION:{"filing","options"},OPPOSE:{"target","grounds","prior"},
                  ADJUDICATE:{"target","applicant","grounds","reason","options","lines","prior"},
                  REBUT:{"argument","options","evidence"}, ELECTION:{"role","fact","defense_request"}}
        require(tag in ENVIRONMENT and role==ENVIRONMENT[tag] and set(view)==fields[tag],
                "wrong environment audience")


def correction_hint(operation, key):
    if key=="limit":
        return "上次服务明确报告输出未完成。压缩格式，重新给出完整对象，不能续接片段。"
    require(key in HINTS,"unknown correction reason")
    return HINTS[key] + {
        WITNESS:"只提交 selections。不得写证词正文或新增事实。",
        BALLOT:"每项各一项合法决定，reason 只陈述本席理由。",
        ELECTION:"elect_to_testify 只能是布尔值。",
        OPPOSE:"ground 使用 pass 或当前异议编号。",
        ADJUDICATE:"只用当前可选的决定。仅澄清时 scope 包含提问行号。",
        MOTION:"motion 选择本次给定的程序分类或 unresolved。",
        REBUT:"只提交 segments 原文编号数组。general 只能单独选择。",
    }.get(operation,"")

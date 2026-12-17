"""Source choice on the caller's own records for 003 and 005/006.

Keep the original filtering, expert prerequisites, interview restrictions,
refusal and concealment fields. The court's schema gets exact native excerpts.
"""
from __future__ import annotations
from courtkit.util import require
from .contracts import ContractError
from .selection004 import obj, array, options, STRING

LIMITS={"unknown":"我不知道。","unconfirmed":"我无法确认。","not_remembered":"我不记得了。"}
GUIDE=(
    "本次只选择来源，取代自由撰写回答及此前输出格式。原有回答权限、会见条件、角色立场与记忆范围仍适用。"
    "问题与引述不是事实。选择 kind=facts 时，fact_ids 是支持本次回答的当前获准编号，系统逐条原文展示。"
    "若无合适来源，从 limits 选择对应记忆状态并提交空数组。不得补写正文。"
)


def pool(view):
    entries=view["known_facts"] if "known_facts" in view else view["available_facts"]
    table={r["fact_id"]:r["text" if "known_facts" in view else "content"] for r in entries}
    require(len(table)==len(entries) and all(type(t) is str and t.strip() for t in table.values()),
            "invalid or duplicate authorized card")
    return table


def check(view,reply):
    table=pool(view)
    ids=reply["fact_ids"]
    if len(set(ids))!=len(ids) or not set(ids)<=table.keys():
        raise ContractError("source")
    if (reply["kind"]=="facts")!=bool(ids):
        raise ContractError("mode")
    require(view["limits"]==LIMITS,"memory choices mismatch")


def select(ch,role,stage,data,prompt,client=False):
    require(ch.c in ("003","005","006") and (not client or role=="R_CLIENT"),"wrong source adapter")
    fields=dict(kind=options(("facts",*LIMITS)),fact_ids=array(STRING))
    if client:
        fields["concealing"]={"type":"boolean"}
    view=dict(data,limits=dict(LIMITS))
    cards=pool(view)
    reply=ch.post(role,stage,"select_testimony",view,obj(**fields),prompt+"\n"+GUIDE)
    check(view,reply)
    ids=reply["fact_ids"]
    text="\n".join(cards[k] for k in ids) if ids else LIMITS[reply["kind"]]
    if client:
        return dict(statement=text,fact_ids=ids,concealing=reply["concealing"])
    row=dict(text=text,fact_ids=ids)
    if ch.c=="003":
        row["refused"]=not ids
    return row


def attach_fixed(ch,engine):
    """Called after the native fact_available, expert and consultation gates."""
    require(ch.c in ("005","006"),"unexpected case family")
    def speak(role,question,allowed,private=False):
        from .boundary import Halt
        try:
            registry={f["fact_id"]:f for f in engine.world.role_facts(role)}
            require(all(registry.get(f["fact_id"])==f for f in allowed),"unbound source")
            card=engine.world.roles[role]
            stage=engine.state.d["stage"]
            data=dict(role=card["display_name"],personality=card.get("personality",""),stage=stage,
                      question=question,available_facts=[dict(fact_id=f["fact_id"],content=f["text"]) for f in allowed])
            return select(ch,role,stage,data,"扮演指定角色，只依据本次 available_facts 回答。")
        except Exception as exc:
            raise Halt("invalid native source selection") from exc
    engine.roleplay=speak

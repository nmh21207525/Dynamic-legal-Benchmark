"""Rollback optimization for two audited, append-only evidence logs.

Previous rows are snapshots made with native deepcopy at insertion. The registered
Court.act implementations append only. A failed action replaces court.s with the
rollback value, so the old prefix is preserved without copying the nested bodies.
The current evidence, tools, grants, budgets and every other field are still deep
copies. Unrecognized implementations and calls with callbacks stay native.
"""
from __future__ import annotations

import json
import sys

from courtkit.util import file_sha
from .text_checks import OLD

VERSIONS={
    "041":"3f4d0cac96130a6651400be7555fbdaa453494cca5b1d5d391ecec1e8f371ef1",
    "042":"779d8ea5c9efd25d3910b09ce84521788d70ac023029f991124964393885554e",
}


class _JournalPrefix(list):
    def __deepcopy__(self,memo):
        return list(self)


def scoped(court,original):
    def act(session,a,callback=None):
        if callback is not None:
            return original(session,a,callback)
        state=court.s
        fields=("events","callback_calls")
        if not all(type(state.get(k)) is list for k in fields):
            return original(session,a,callback)
        logs={k:state[k] for k in fields}
        state.update({k:_JournalPrefix(v) for k,v in logs.items()})
        try:
            return original(session,a,callback)
        finally:
            if court.s is state:
                for k,v in logs.items():
                    v.extend(state[k][len(v):])
            state.update(logs)
    return act


def install(c,engine):
    target=engine.court
    name=f"engine.case{c}.case{c}_service"
    module=sys.modules.get(name)
    if (c not in VERSIONS or module is None or type(target) is not module.Court or
        getattr(target.act,"__func__",None) is not module.Court.act or file_sha(module.__file__)!=VERSIONS[c]):
        return False
    if c=="041":
        def english(value):
            module.require(not OLD.search(json.dumps(value,ensure_ascii=False)),
                           "Use English text, identifiers and punctuation.")
        module.english=english
    target.act=scoped(target,target.act)
    return True


# These functions check permissions and charge their native budget before
# delegating read_document/read_law. Both actions append a new accepted_action
# row. Neither action updates an earlier event or invokes a witness callback.
READ_VERSIONS={
    "engine.case021.primitives":"a36aa0af28ff0067575ee0afb16939a2cf20dd14718b31f06b61cddf80ada6ad",
    "engine.case023.primitives":"9d4ec3ffbab073fe0b7280b521322ce9d85b2a5e447a20ec6b21bb03c382a2c6",
    "engine.case025.primitives":"25ceda8be911f614102e7da68f7714b60a7a13808e9ce8b18ae37be8b7873acf",
    "engine.case032.primitives":"b31f6692b62ee6bb3652beb9a1c764c841aee5efbb8619eb4ec34821f83503b6",
}


def scoped_read(court,original):
    def act(session,action,*args,**kwargs):
        state=court.s
        if (type(action) is not dict or action.get("action") not in ("read_document","read_law") or
                type(state.get("events")) is not list or any(x is not None for x in (*args,*kwargs.values()))):
            return original(session,action,*args,**kwargs)
        rows=state["events"]
        state["events"]=_JournalPrefix(rows)
        try:
            return original(session,action,*args,**kwargs)
        finally:
            if court.s is state:
                rows.extend(state["events"][len(rows):])
            state["events"]=rows
    return act


def reads(court):
    name=type(court).act.__module__
    module=sys.modules.get(name)
    if name not in READ_VERSIONS or not module or file_sha(module.__file__)!=READ_VERSIONS[name]:
        return False
    court.act=scoped_read(court,court.act)
    return True

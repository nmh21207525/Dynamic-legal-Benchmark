"""Non-semantic argument identifiers on the wire. Native records keep the source IDs."""
from __future__ import annotations

import re
from courtkit.util import digest, read, require

CASES = ("021","023","025","027","028","047")
ANNOTATIONS = {
    "authored_opposing_assertion":"prosecution_statement",
    "authored_opponent_assertion":"prosecution_statement",
    "Present the current authored opposing assertion for a live response window.":
        "Present the prosecution statement for a response."
}


class PublicIds:
    """A bijection for public identifiers only. No raw id or list of hidden items goes into a job."""
    def __init__(self,c,case):
        self.c = c
        entries = read(case/"world"/"traps.json")
        ids = {r["trap_id"] for r in entries}
        require(c in CASES and len(ids)==len(entries)>0 and all(re.fullmatch(r"\w+",x) for x in ids),
                "unregistered target namespace")
        keys = list(map(re.escape,sorted(ids)))
        if c!="047":
            # Use the same public namespace for ordinary speeches and contested assertions.
            keys.append(r"AR[0-9]{3,}")
        self.pattern = re.compile("(?<![a-zA-Z0-9_])(?:"+"|".join(keys)+")(?![a-zA-Z0-9_])")
        self.registered = {}

    def name(self,match):
        raw = match[0]
        alias = "ARG-"+digest([self.c,"court.argument.1",raw])[:14]
        require(self.registered.setdefault(alias,raw)==raw,"target collision")
        return alias

    def public(self,x):
        if type(x) is str:
            return self.pattern.sub(self.name,ANNOTATIONS.get(x,x) if self.c=="021" else x)
        if type(x) is dict:
            obj = {self.public(k):self.public(v) for k,v in x.items()}
            require(len(obj)==len(x),"target key collision")
            return obj
        if type(x) is list:
            return [self.public(v) for v in x]
        return x

    def project(self,job):
        visible = dict(job)
        for field in ("schema","context","instructions","feedback"):
            visible[field] = self.public(job[field])
        visible["projection"] = dict(job["projection"],target_ids="court.argument.1",after=digest(visible["context"]))
        return visible

    def native(self,answer):
        # Only an objection/application target or an argument acknowledgement can
        # reference these IDs. Never rewrite counsel's reasoning or a quoted document.
        result = dict(answer)
        for key in ("target","argument_id"):
            value = result.get(key)
            if not isinstance(value,str):
                continue
            if self.pattern.fullmatch(value):
                result[key] = "UNLISTED_ARGUMENT"
            elif key=="argument_id" or result.get("action")=="object":
                result[key] = self.registered.get(value,value)
        return result

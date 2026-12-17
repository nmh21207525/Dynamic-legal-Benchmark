"""Reversible long-string references. Never summarize, truncate, or skip an event."""
from __future__ import annotations

from collections import Counter
from courtkit.util import require, canonical, digest

MARKER = "$court32_exact_text"


def compact(packet):
    seen = Counter()
    def inspect(obj):
        if type(obj) is dict:
            require(MARKER not in obj,"reserved record key")
            for val in obj.values():
                inspect(val)
        elif type(obj) is list:
            for val in obj:
                inspect(val)
        elif type(obj) is str and len(obj)>120:
            seen[obj] += 1
    inspect(packet)
    index = {s:f"T{j:05d}" for j,s in enumerate(sorted(x for x,n in seen.items() if n>1))}
    if not index:
        return packet
    def encode(obj):
        if type(obj) is dict:
            return {k:encode(v) for k,v in obj.items()}
        if type(obj) is list:
            return [encode(v) for v in obj]
        if type(obj) is str and obj in index:
            return {MARKER:index[obj]}
        return obj
    body = encode(packet)
    body["text_library"] = {v:k for k,v in index.items()}
    body["dictionary_rule"] = "Every single-field object keyed "+MARKER+" stands for the complete corresponding text_library value."
    require(expand(body)==packet,"non-reversible score packet")
    return body


def expand(packet):
    if "dictionary_rule" not in packet:
        return packet
    library = packet["text_library"]
    def decode(obj):
        if type(obj) is dict:
            if set(obj)=={MARKER}:
                return library[obj[MARKER]]
            return {k:decode(v) for k,v in obj.items()}
        if type(obj) is list:
            return [decode(v) for v in obj]
        return obj
    return decode({k:v for k,v in packet.items() if k not in ("text_library","dictionary_rule")})

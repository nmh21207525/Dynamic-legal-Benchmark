"""One deterministic, versioned envelope parser for every role and both transports.

Raw bytes are journalled before adoption. Routing echoes can never supply a
missing field, an authority, a schema, an answer, a remedy or a citation.
"""
from __future__ import annotations

from courtkit.util import canonical, digest, loads, require, sha
from json import JSONDecodeError

POLICY="court32.envelope.v2"
WRAPPERS=frozenset(("response","output"))
ECHOES=frozenset(("role","operation","schema"))


class EchoMismatch(ValueError):
    pass


def _fields(schema):
    fields=set(schema.get("properties",{}))
    for k in ("anyOf","oneOf","allOf"):
        for s in schema.get(k,[]):
            fields.update(_fields(s))
    return fields


def _bare(text,steps):
    # A single complete JSON code block is unambiguous. Never search inside
    # prose, concatenate alternatives, parse an embedded string, or fix syntax.
    raw=text.strip(" \t\n\r")
    if raw.startswith("\ufeff"):
        raw=raw[1:].strip(" \t\n\r")
        steps.append("bom")
    fence=chr(96)*3
    if raw.startswith(fence):
        start,_,rest=raw.partition("\n")
        inside,sep,end=rest.rpartition("\n")
        require(start.rstrip(" \r\t").lower() in (fence,fence+"json") and sep and end.strip(" \r\t")==fence,
                "ambiguous fenced output")
        steps.append("json_fence")
        raw=inside
    return loads(raw)


def _extract(value,role,operation,schema,steps):
    fields=_fields(schema)
    if type(value)!=dict or not fields:
        return value
    spec={"role":role,"operation":operation,"schema":schema}
    echoes=value.keys() & (ECHOES-fields)
    for k in sorted(echoes):
        if canonical(value[k])!=canonical(spec[k]):
            raise EchoMismatch("conflicting request field")
    if echoes:
        value={k:v for k,v in value.items() if k not in echoes}
        steps.extend("echo_"+k for k in sorted(echoes))
    if len(value)==1 and value.keys()<=(WRAPPERS-fields):
        key=next(iter(value))
        if type(value[key])!=dict:
            raise EchoMismatch("invalid response wrapper")
        value=value[key]
        steps.append("wrapped_"+key)
    unknown=value.keys()-fields
    if unknown & ((WRAPPERS|ECHOES)-fields):
        raise EchoMismatch("nested or ambiguous response")
    if unknown and role not in ("SCORER","R_DEFENSE") and schema.get("additionalProperties") is not True:
        raise EchoMismatch("unknown response field")
    # Extra scorer rows are left for the item-level validator. It preserves valid
    # siblings, reports unassigned rows and never credits them. Extra counsel
    # fields are judged by the original action contract in the native worker.
    if "parameters_json" in fields and type(value.get("parameters_json")) is str:
        # Several native tools use a permissive loader. Check duplicate keys at
        # every level here, without rewriting the parameter string.
        try:
            loads(value["parameters_json"])
        except JSONDecodeError:
            # Some legacy yield actions ignore this field. Preserve their
            # treatment of empty/invalid syntax. Strict duplicate errors escape.
            pass
    return value


def unpack_reply(text,role,operation,schema,audit=None):
    require(type(text) is str,"missing assistant text")
    steps=[]
    record=dict(policy=POLICY,content_sha256=sha(text.encode()),contract=digest([role,operation,schema]),
                steps=steps)
    if audit is not None:
        audit["normalization"]=record
    try:
        value=_extract(_bare(text,steps),role,operation,schema,steps)
        # Reject non-finite numeric overflow and malformed Unicode before dispatch.
        record["value_sha256"]=digest(value)
        return value
    except (ValueError,TypeError,RecursionError) as exc:
        record["rejection"]="contract" if isinstance(exc,EchoMismatch) else "json"
        if role!="R_DEFENSE":
            raise
        # An invalid, completed decision consumes its opportunity. Deliver the
        # original non-object to the native rejection path. No re-generation.
        record["value_sha256"]=digest(text)
        return text

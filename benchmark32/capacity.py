"""Keep request size, token forecasts, metered usage and money separate."""
from __future__ import annotations
from courtkit.util import require,loads
from . import LOCAL,LIVE
from .models import Stop
from .token_count import VOCABULARIES,installed

MAX_BYTES=64*1024**2-1
MAX_RESPONSE=16*1024**2
MAX_CAPTURE=64*1024**2
OPTIONAL={"input_rate","output_rate","protocol","service_limit","client_permission","cached_input_rate","max_request_bytes","max_input_tokens","tokenizer","max_response_bytes","max_output_tokens"}
MARGIN=128


def validate_limits(profile):
    for key in ("max_request_bytes","max_input_tokens"):
        if key in profile:
            ceiling=MAX_BYTES if key=="max_request_bytes" else profile["context"]
            require(type(profile[key]) is int and 0<profile[key]<=ceiling,"invalid "+key)
    if "max_output_tokens" in profile:
        cap=profile["max_output_tokens"]
        require(type(cap) is int and profile["reply"]<=cap<=profile["context"],
                "approved output exceeds model limit")
    if "max_response_bytes" in profile:
        ceiling=profile["max_response_bytes"]
        require(type(ceiling) is int and 0<ceiling<=MAX_CAPTURE,"invalid max_response_bytes")
    if "tokenizer" in profile:
        d=profile["tokenizer"]
        require(type(d) is dict and set(d)=={"model","encoding","vocabulary_sha256","framing_tokens"} and
             d["model"]==profile["model"] and d["encoding"] in VOCABULARIES and
             d["vocabulary_sha256"]==VOCABULARIES[d["encoding"]][1] and
             type(d["framing_tokens"]) is int and MARGIN<=d["framing_tokens"]<=profile["context"],
             "unverified local tokenizer binding")


def limits(route):
    return (route.max_request_bytes or MAX_BYTES,route.max_input_tokens or route.context,
            route.reply,route.context)


def method(route,kind):
    if kind==LOCAL:
        return "local_unicode",MARGIN,None
    declared=route.tokenizer
    if declared:
        validate_limits(route.public())
        try:
            bpe=installed(declared["encoding"])
        except (ValueError,OSError,IndexError,OverflowError):
            return "conservative_bytes",declared["framing_tokens"],None
        return bpe.name,declared["framing_tokens"],bpe
    return "conservative_bytes",MARGIN,None


def allowance(route,wire_size,tokens,unit,overhead):
    maximum,limit,reply,context=limits(route)
    require(type(tokens) is int and tokens>=0 and type(wire_size) is int and wire_size>=0
            and 0<reply<context and overhead>=0,"invalid capacity calculation")
    reserve=tokens+overhead
    headroom=min(limit-reserve,context-reply-reserve)
    return dict(method=unit,wire_bytes=wire_size,input_tokens=tokens,framing_tokens=overhead,
        reserved_input=reserve,reserved_output=reply,context=context,max_request_bytes=maximum,
        available_for_output=min(context-reserve,route.max_output_tokens or context),
        max_output_tokens=route.max_output_tokens,max_response_bytes=route.max_response_bytes or MAX_RESPONSE,
        max_input_tokens=limit,remaining_bytes=maximum-wire_size,remaining_tokens=headroom,
        remaining_context=context-reply-reserve)


def enforce(stat,where,*,kind=LOCAL,wire=True):
    """Only the simulator has an exact local counter. Real limits apply to actual data."""
    require(kind in (LIVE,LOCAL),"missing capacity policy")
    hard_output=stat["max_output_tokens"]
    if hard_output is not None and stat["reserved_output"]>hard_output:
        raise Stop("output_token_limit_shortfall_"+str(stat["reserved_output"]-hard_output),where)
    for excess,code in ((stat["remaining_bytes"],"request_byte_limit"),
            (stat["max_input_tokens"]-stat["reserved_input"],"input_token_limit"),
            (stat["remaining_context"],"context_capacity"),
            (stat["available_for_output"]-stat["reserved_output"],"output_token_limit")):
        if excess<0:
            issue=code+"_shortfall_"+str(-excess)
            if kind==LOCAL or (wire and code=="request_byte_limit"):
                raise Stop(issue,where)
            stat.setdefault("forecast_warnings",[]).append(issue)
    return stat


def usage_issue(route,kind,actual_in,actual_out,*,native=False,usage=None,total=None):
    """Check confirmed totals or lower bounds, never a local estimate."""
    if usage:
        if actual_in is None:
            actual_in=usage.get("cached")
        if actual_out is None:
            actual_out=usage.get("reasoning")
    if total is not None and total>route.context:
        return "provider_context_limit"
    if actual_in is not None and actual_in>(route.max_input_tokens or route.context):
        return "provider_input_limit"
    if (actual_out is not None and (kind==LIVE or native) and
            actual_out>min(route.reply,route.max_output_tokens or route.context)):
        return "provider_output_limit"
    if (actual_in or 0)+(actual_out or 0)>route.context:
        return "provider_context_limit"
    return None


def measure(route,kind,body,texts=None):
    unit,overhead,bpe=method(route,kind)
    if unit=="conservative_bytes":
        # Keep the old conservative upper bound for unproven provider tokenizers.
        tokens=len(body)
    else:
        if texts is None:
            from .protocols import pair
            texts=pair(loads(body))
        require(len(texts)==2 and all(type(t) is str for t in texts),"missing measured messages")
        if bpe is not None:
            try:
                tokens=sum(bpe.count(s) for s in texts)
            except (ValueError,KeyError,OverflowError,UnicodeError):
                tokens,unit=len(body),"conservative_bytes"
        else:
            tokens=sum(map(len,texts))
    return allowance(route,len(body),tokens,unit,overhead)


def check(route,kind,body,where,texts=None,*,wire=True):
    if (wire or kind==LOCAL) and len(body)>limits(route)[0]:
        raise Stop("request_byte_limit_shortfall_"+str(len(body)-limits(route)[0]),where)
    return enforce(measure(route,kind,body,texts),where,kind=kind,wire=wire)


def both_routes(routes,job):
    """Size both evaluator envelopes before the first grading call. No partial dispatch on bad capacity."""
    from .network import packet
    stats={}
    for name in (k.removeprefix("grader.") for k in routes.mapping if k.startswith("grader.")):
        lane,client=routes.resolve(None,"SCORER",name)
        body,texts=packet(client,job)
        stats[name]=check(client,routes.kind,body,lane,texts)
    return stats

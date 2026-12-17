"""Two stateless transports for the same pair of role-specific strings."""
from __future__ import annotations

from courtkit.util import canonical,require

CHAT="chat"
RESPONSES="responses"
PATHS={CHAT:"/chat/completions",RESPONSES:"/responses"}


def validate_params(protocol,params,reply):
    require(protocol in PATHS and type(params) is dict,"invalid protocol or parameters")
    caps={"max_output_tokens"} if protocol==RESPONSES else {"max_tokens","max_completion_tokens"}
    options={"temperature","top_p","reasoning_effort"}
    if protocol==CHAT:
        options.add("seed")
    selected=caps&params.keys()
    require(len(selected)==1 and set(params)<=options|caps and
            all(type(params[k]) is int and params[k]==reply for k in selected),
            "invalid or uncapped parameters")
    for key,high in (("temperature",2),("top_p",1)):
        if key in params:
            require(type(params[key]) in (int,float) and 0<=params[key]<=high,"invalid sampling parameter "+key)
    if "seed" in params:
        require(type(params["seed"]) is int,"sampling seed must be an integer")
    if "reasoning_effort" in params:
        require(type(params["reasoning_effort"]) is str and
                params["reasoning_effort"] in ("none","minimal","low","medium","high","xhigh"),
                "invalid reasoning effort")


def encode_pair(route,texts):
    system,user=texts
    params=dict(route.params)
    if route.protocol==RESPONSES:
        if "reasoning_effort" in params:
            params["reasoning"]={"effort":params.pop("reasoning_effort")}
        body=dict(model=route.model,instructions=system,
                  input=[dict(role="user",content=[dict(type="input_text",text=user)])],
                  text={"format":{"type":"json_object"}},stream=False,store=False,**params)
    else:
        require(route.protocol==CHAT,"unknown route protocol")
        body=dict(model=route.model,messages=[dict(role="system",content=system),
                  dict(role="user",content=user)],response_format={"type":"json_object"},
                  stream=False,**params)
    return canonical(body).encode()


def pair(request):
    """Extract both strings without relaxing the one-system/one-user boundary."""
    require(("messages" in request)!=("input" in request),"mixed or missing API payload")
    if "messages" in request:
        system,user=request["messages"]
        require(set(system)==set(user)=={"role","content"} and system["role"]=="system" and
                user["role"]=="user" and "instructions" not in request,"unexpected messages")
        first,second=system["content"],user["content"]
    else:
        user,=request["input"]
        text,=user["content"]
        require(set(user)=={"role","content"} and user["role"]=="user" and
                set(text)=={"type","text"} and text["type"]=="input_text","unexpected response input")
        first,second=request["instructions"],text["text"]
    require(type(first) is str and type(second) is str,"non-text input")
    return first,second


def accounting(raw,protocol):
    """Provider counters include reasoning in output and cache hits in input."""
    u=raw.get("usage")
    if u is None:
        u={}
    require(type(u) is dict,"invalid usage")
    inp,out=("input_tokens","output_tokens") if protocol==RESPONSES else ("prompt_tokens","completion_tokens")
    def detail(name,key):
        data=u.get(name+"_details")
        require(data is None or type(data) is dict,"invalid usage details")
        return (data or {}).get(key)
    hit=detail(inp,"cached_tokens")
    other=u.get("prompt_cache_hit_tokens")
    require(hit is None or other is None or hit==other,"conflicting cache counts")
    counters=dict(input=u.get(inp),output=u.get(out),cached=other if hit is None else hit,
                  reasoning=detail(out,"reasoning_tokens"))
    validate_usage(counters)
    total=u.get("total_tokens")
    if total is not None:
        minimum=(counters["input"] or counters["cached"] or 0)+(counters["output"] or counters["reasoning"] or 0)
        require(type(total) is int and total>=minimum and
                (counters["input"] is None or counters["output"] is None or
                 total==counters["input"]+counters["output"]),"conflicting total")
    return counters


def validate_usage(counters):
    for name in ("input","output","cached","reasoning"):
        n=counters[name]
        require(n is None or type(n) is int and n>=0,"invalid token count")
    for key,parent in (("cached","input"),("reasoning","output")):
        n=counters[key]
        require(n is None or counters[parent] is None or n<=counters[parent],"usage exceeds total")


def charge(route,n_in,n_out,cached=None):
    """Optional per-response estimate in micro-USD. It can never authorize a dispatch."""
    rates=(route.input_rate,route.output_rate)
    if not all(type(v) is int and v>=0 for v in (n_in,n_out,*rates)):
        return None
    discount=0
    price=route.cached_input_rate
    if price is None and n_in and rates[0] and cached!=0:
        # A missing cache tariff cannot establish a full-price invoice.
        return None
    if price is not None:
        if type(price) is not int or not 0<=price<=rates[0]:
            return None
        if cached is None and price!=rates[0] and n_in:
            return None
        if cached is not None:
            if type(cached) is not int or not 0<=cached<=n_in:
                return None
            discount=cached*(rates[0]-price)
    result=(n_in*rates[0]+n_out*rates[1]-discount+999999)//1000000
    # SQLite's optional integer column cannot represent larger estimates.
    return result if result.bit_length()<=63 else None

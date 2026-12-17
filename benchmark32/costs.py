"""Provider telemetry only. No balances, monetary decisions, or changes to court state."""
from __future__ import annotations

from courtkit.util import loads,require
from .protocols import accounting,charge,validate_usage
from .dc5_diagnostics import BEFORE_CODES

FIELDS=("input","output","cached","reasoning")
BEFORE_SEND=frozenset(("connect_error","capacity_timeout","official_auth_unavailable",
                       "certificate_rejected","cancelled_before_send"))|BEFORE_CODES


def sample(usage,source="response"):
    return dict(source=source,**{k:usage.get(k) for k in FIELDS})


def observed(body,route,source):
    """Unaccepted or incomplete replies may still have provider counters."""
    from .network import WireIssue
    try:
        if isinstance(body,bytes) and body.lstrip().startswith((b"event:",b"data:")):
            from .codex_wire import from_sse
            body=from_sse(body)
        raw=loads(body)
        if raw.get("model") in (None,*route.accepts):
            return sample(accounting(raw,route.protocol),source)
    except (WireIssue,ValueError,TypeError,KeyError,IndexError,AttributeError,RecursionError,OverflowError):
        pass
    return sample({},source)


def native_samples(records):
    rows=[]
    for entry in records:
        if entry.get("reused_compaction"):
            continue
        for a in entry["attempts"][:-1]:
            if a.get("not_sent"):
                require("write_started_ns" not in a and "upload_complete_ns" not in a and
                        not a.get("uncertain") and a["reason"] in BEFORE_SEND,"unverified pre-send exclusion")
                continue
            rows.append(a.get("observed_usage",sample({},"failure")))
        from .protocols import RESPONSES
        usage=accounting(entry["response"],RESPONSES)
        source="compression" if entry["context"]["compaction"] else (
            "incomplete" if entry["response"].get("status")!="completed" else "response")
        rows.append(sample(usage,source))
    return rows


def estimate(route,rows):
    amounts=[charge(route,row["input"],row["output"],row["cached"]) for row in rows]
    subtotal=sum(n for n in amounts if n is not None)
    unknown=amounts.count(None)
    value=subtotal if amounts and not unknown and subtotal.bit_length()<=63 else None
    return dict(known_cost_micro_usd=subtotal,unknown_cost_requests=unknown,metered_micro_usd=value)


def observe(metrics,route,rows):
    metrics.update(usage_samples=rows,**estimate(route,rows))


def verify_observations(route,attempt,expected=None):
    m=attempt["metrics"]
    rows=m.get("usage_samples",[])
    if expected is not None:
        require(expected==rows,"request observations differ from the receipt")
    for row in rows:
        require(set(row)=={"source",*FIELDS} and row["source"] in
                {"response","failure","late","compression","incomplete","unknown"},"invalid usage record")
        validate_usage(row)
    costs=estimate(route,rows)
    require(attempt["amount"]==costs["metered_micro_usd"] and
            all(m.get(k)==v for k,v in costs.items()),"inconsistent fee observations")


def totals(rows):
    """Return partial sums explicitly, never a zero invoice for an unknown request."""
    samples=[r["metrics"] for r in rows]
    known=sum(m.get("known_cost_micro_usd",0) for m in samples)
    unknown=sum(m.get("unknown_cost_requests",0) for m in samples)
    return dict(known_cost_micro_usd=known,unknown_cost_requests=unknown,
                estimated_cost_micro_usd=None if unknown else known)

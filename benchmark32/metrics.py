"""Use a monotonic timeline within one coordinator and wall time only across restarts."""
from __future__ import annotations

from collections import Counter,defaultdict
from statistics import median

from courtkit.util import loads,require


def overlap(intervals,cases_by_id=None):
    active = Counter()
    peak = cases = 0
    witness = []
    edges = sorted((t,change,run) for a,b,run in intervals if a<b for t,change in ((a,1),(b,-1)))
    for t,delta,run in edges:
        active[run] += delta
        if not active[run]:
            active.pop(run)
        present = sorted({cases_by_id[k] if cases_by_id else k[:3] for k in active})
        if len(present)>cases:
            cases,witness = len(present),present
        peak = max(peak,sum(active.values()))
    return dict(peak_requests=peak,peak_cases=cases,concurrent_cases=witness)


def usage_totals(entries,accumulator=None,minima=None):
    """Retain physical attempts. Idempotent replay cannot settle the same completion twice."""
    if accumulator is None:
        accumulator=Counter()
    if minima is None:
        minima={}
    charged=set()
    confirmed={row["token"] for row in entries if row["status"]=="received"}
    for row in entries:
        m=row["metrics"]
        if isinstance(m,str):
            m=loads(m)
        modern="usage_samples" in m
        if not modern and (row["token"] in charged or ("usage" not in m and row["token"] in confirmed)):
            continue
        if modern:
            rows=m["usage_samples"]
            # A retry sharing the key of an indeterminate attempt can be a redelivery.
            # Retain the attempt in the trace without counting an extra completion.
            if m.get("uncertain") and row["token"] in confirmed:
                accumulator["reconciled_attempts"]+=1
                continue
        elif "usage" in m:
            rows=[m["usage"]]
        elif "partial_usage" in m:
            partial=m["partial_usage"]
            rows=[dict(input=partial.get("prompt_tokens"),output=partial.get("completion_tokens"),
                        cached=partial.get("prompt_cache_hit_tokens",partial.get("cached_tokens")),
                        reasoning=partial.get("reasoning_tokens"))]
        elif row["status"]=="inflight":
            # Durable intent with unknown dispatch. Never infer a zero invoice.
            accumulator["unknown_cost_requests"]+=1
            accumulator["unknown_dispatches"]+=1
            continue
        else:
            rows=[]
        if not rows:
            continue
        charged.add(row["token"])
        accumulator["metered_micro_usd"]+=m.get("known_cost_micro_usd",m.get("metered_micro_usd")) or 0
        accumulator["unknown_cost_requests"]+=m.get("unknown_cost_requests",int(m.get("metered_micro_usd") is None))
        for usage in rows:
            accumulator["observed_requests"]+=1
            source=usage.get("source","response")
            if source!="response":
                accumulator[source+"_requests"]+=1
            if usage.get("output") is not None and "capacity" in m:
                accumulator["peak_output_tokens"]=max(accumulator["peak_output_tokens"],usage["output"])
                room=m["capacity"]["reserved_output"]-usage["output"]
                minima["remaining_output"]=min(minima.get("remaining_output",room),room)
            for name in ("input","output","cached","reasoning"):
                if usage.get(name) is None:
                    accumulator["unknown_"+name]+=1
                else:
                    accumulator[name+"_tokens"]+=usage[name]
                    if source!="response":
                        accumulator[source+"_"+name+"_tokens"]+=usage[name]
    return accumulator,charged


def estimate(total):
    return None if total["unknown_cost_requests"] else total["metered_micro_usd"]


def verify_usage(report,total,entries):
    fields=("input_tokens","output_tokens","cached_tokens","reasoning_tokens",
            "metered_micro_usd","unknown_cost_requests","observed_requests",
            "unknown_input","unknown_output","unknown_cached","unknown_reasoning")
    require(all(report.get(k,0)==total[k] for k in fields)
            and report["known_cost_micro_usd"]==total["metered_micro_usd"]
            and report["usage_by_role"]==by_role(entries)
            and "estimated_cost_micro_usd" in report and report["estimated_cost_micro_usd"]==estimate(total),
            "inconsistent request observations")


def by_role(entries):
    groups=defaultdict(list)
    for row in entries:
        if "descriptor" not in row.keys():
            continue
        d=row["descriptor"]
        if isinstance(d,str):
            d=loads(d)
        groups[(d["role"],d["model"],d["route"])].append(row)
    out=[]
    for (role,model,lane),items in sorted(groups.items()):
        stats,_=usage_totals(items)
        out.append(dict(stats,role=role,model=model,route=lane,attempts=len(items),
                        known_cost_micro_usd=stats["metered_micro_usd"],estimated_cost_micro_usd=estimate(stats)))
    return out


def study_usage(reports):
    """Summarize all experiment units, including failures. No pricing is required."""
    sources=[r["metrics"] for r in reports if r.get("metrics")]
    missing=len(reports)-len(sources)
    known=sum(m["known_cost_micro_usd"] for m in sources)
    unknown=sum(m["unknown_cost_requests"] for m in sources)
    groups=defaultdict(Counter)
    for metrics in sources:
        for row in metrics["usage_by_role"]:
            dest=groups[row["role"],row["model"],row["route"]]
            for k,v in row.items():
                if k in ("known_cost_micro_usd","attempts") or k.startswith("unknown_") or k.endswith(("_tokens","_requests")):
                    if k=="peak_output_tokens":
                        dest[k]=max(v,dest[k])
                    else:
                        dest[k]+=v
    return dict(known_cost_micro_usd=known,estimated_cost_micro_usd=None if missing or unknown else known,
                unknown_cost_requests=unknown,missing_unit_metrics=missing,
                observed_requests=sum(m.get("observed_requests",0) for m in sources),
                usage_by_role=[dict(values,role=r,model=m,route=k,
                                    estimated_cost_micro_usd=None if values["unknown_cost_requests"] else values["known_cost_micro_usd"])
                               for (r,m,k),values in sorted(groups.items())])


def collect(db,case=None):
    from .identity import lanes
    plan=getattr(db,"plan",{})
    by_id={k:c for k,(c,s) in lanes(plan).items()} if "unit" in plan else None
    extra = " WHERE substr(c.run,1,3)=?" if case else ""
    params = (case,) if case else ()
    if by_id and case:
        extra=" WHERE c.run=?"
        params=(next(k for k,c in by_id.items() if c==case),)
    entries = db.all("""SELECT c.id,c.run,c.descriptor,a.n,a.status,a.token,a.metrics,a.amount,b.n as used
        FROM calls c JOIN attempts a ON a.id=c.id LEFT JOIN accepted b ON b.id=c.id"""+extra,*params)
    accumulator = Counter()
    durations,active = [],[]
    nodes,connections,accepted = set(),set(),set()
    codes = Counter()
    intervals, monotonic = [], []
    minima={}
    methods=Counter()
    for row in entries:
        m = loads(row["metrics"])
        codes[row["status"]] += 1
        if "capacity" in m:
            cap=m["capacity"]
            methods[cap["method"]]+=1
            for key in ("remaining_bytes","remaining_tokens","remaining_context"):
                value=cap[key]
                if key=="remaining_context":
                    value-=m.get("over_nominal_reply",0)
                minima[key]=min(minima.get(key,value),value)
            accumulator["peak_input_tokens"]=max(accumulator["peak_input_tokens"],cap["input_tokens"])
            accumulator["peak_input_bytes"]=max(accumulator["peak_input_bytes"],cap["wire_bytes"])
            accumulator["over_nominal_reply_count"]+=int("over_nominal_reply" in m)
            if "captured_bytes" in m:
                size=m["captured_bytes"]
                accumulator["response_bytes"]+=size
                accumulator["peak_response_bytes"]=max(accumulator["peak_response_bytes"],size)
                if "max_response_bytes" in cap:
                    room=cap["max_response_bytes"]-size
                    minima["remaining_response_bytes"]=min(minima.get("remaining_response_bytes",room),room)
            if row["status"]=="truncated_completion":
                accumulator["truncations"]+=1
        nodes.add(m["pid"])
        if row["used"]==row["n"]:
            accepted.add(row["id"])
        accumulator["retries"] += int(row["n"]>1)
        accumulator["wait_s"] += m.get("wait_s",0)
        accumulator["queue_s"] += m.get("queue_s",0)
        if "connection" in m:
            connections.add((m["pid"],m["connection"]))
        if "sent_ns" in m:
            accumulator["http_requests"] += 1
            accumulator["connections_reused"] += int(m.get("reused",False))
            accumulator["request_bytes"] += m.get("input_bytes",0)
            if "end_ns" in m:
                durations.append((m["end_ns"]-m["sent_ns"])*1e-9)
                monotonic.append((m["sent_ns"],m["end_ns"],row["run"]))
                if "sent_wall_ns" in m and "end_wall_ns" in m:
                    intervals.append((m["sent_wall_ns"],m["end_wall_ns"],row["run"]))
    usage_totals(entries,accumulator,minima)
    # Usage telemetry is not evidence that a particular request was settled.
    # A successful retry can reconcile only the same idempotency token.
    completed={r["token"] for r in entries if r["status"]=="received"}
    unresolved={r["token"] for r in entries if r["status"]=="inflight" or
                loads(r["metrics"]).get("uncertain")}-completed
    for k in ("http_requests","retries","connections_reused","input_tokens","output_tokens",
              "cached_tokens","known_cost_micro_usd","unknown_cost_requests","request_bytes","wait_s","queue_s"):
        accumulator.setdefault(k,0)
    # Never infer a negative interval or extra concurrency from a local clock correction.
    if len(nodes)==1:
        intervals = monotonic
    accumulator["known_cost_micro_usd"]=accumulator["metered_micro_usd"]
    return dict(accumulator,estimated_cost_micro_usd=estimate(accumulator),usage_by_role=by_role(entries),
                capacity_minima=minima,token_measures=dict(methods),timeline="monotonic" if len(nodes)==1 else "wall_across_restarts",attempts=len(entries),accepted=len(accepted),connections=len(connections),
                status_counts=dict(codes),unresolved=len(unresolved),coordinator_processes=len(nodes),
                response_s=sum(durations),median_request_s=median(durations) if durations else None,
                model_time_window_s=(max(i[1] for i in intervals)-min(i[0] for i in intervals))*1e-9 if intervals else 0,
                **overlap(intervals,by_id))

"""Compute the two time bases without turning missing provider telemetry into zero."""
from __future__ import annotations
from collections import Counter
import csv,io
from courtkit.util import canonical,digest,loads,require
from .realtime import SECOND,VERSION,LIMITS
from .costs import totals as cost_totals


def line(d,attempts):
    """Use only the last cumulative clock. Other attempts remain in the exchange."""
    a=attempts[-1]
    t=a["metrics"].get("timing")
    timed=t is not None and t["state"] in ("timeout","submitted")
    base=dict(case=d["case"],run=d["run"],slot=d["slot"],role=d["role"],stage=d["stage"],
              operation=d["operation"],model=d["model"],route=d["route"],id=digest(d),
              status=a["status"],standby=d["slot"].startswith("reserve/"),
              adopted=a["status"]=="received",**cost_totals(attempts))
    base["unknown_cost"]=bool(base["unknown_cost_requests"])
    if not t:
        return dict(base,observation="no_delivery")
    spans=t["transfers"]
    delays=Counter()
    for p in t["exclusions"]:
        delays[p["reason"].split("/")[0]]+=p["ns"]
    elapsed=t["elapsed_ns"]
    charged=t["charged_ns"]
    generated=[p["provider_generation_ns"] for p in spans if not p["reason"] and not p.get("compression_token")]
    first=[p["first_output_ns"] for p in spans]
    reported=bool(generated) and None not in generated
    unknown=any(p["basis"]=="provider_queue_and_reasoning_not_separated" for p in spans)
    basis=("upper_bound_queue_and_inference_unresolved" if unknown else
           "reported_by_verified_adapter" if reported else
           "offline_service_proxy" if any(p["basis"]=="isolated_service_elapsed_proxy" for p in spans)
           else "no_model_time_observed")
    return dict(base,observation=basis,kind=t["category"],start_wall_ns=t["start_wall_ns"],
                budget_ns=LIMITS[t["category"]]*SECOND,wall_ns=elapsed,
                api_elapsed_ns=sum(p["elapsed_ns"] for p in spans),
                local_capacity_ns=sum(p.get("local_capacity_ns") or 0 for p in spans),
                capacity_unmeasured=sum(p.get("local_capacity_ns") is None for p in spans),
                route_wait_ns=sum(p.get("route_wait_ns") or 0 for p in spans),
                host_wait_ns=sum(p.get("host_wait_ns") or 0 for p in spans),
                api_communication_and_wait_known_ns=delays["verified_api_overhead"],
                first_output_ns=first,
                model_thinking_and_generation_ns=sum(generated) if reported else None,
                failed_api_ns=delays["failed_api"],retry_setup_ns=delays["retry_setup"],
                backoff_ns=delays["backoff"],coordinator_recovery_ns=delays["coordinator_recovery"],
                pre_delivery_recovery_ns=t["pre_delivery_ns"],technical_ns=t["technical_ns"],
                mcp_execution_ns=t["court_ns"]-delays["mcp_return"],attempted_transfers=len(spans),
                compression_ns=t.get("compression_ns",0),program_ns=t.get("program_ns",0),
                client_setup_ns=delays["client_initialize_or_resume"],
                client_apply_ns=delays["client_summary_apply"],
                mcp_result_delivery_ns=delays["mcp_return"],
                compression_transfers=sum(bool(p.get("compression_token")) for p in spans),
                reused_compressions=a["metrics"].get("reused_compressions",0),
                summary_redeliveries=a["metrics"].get("summary_redeliveries",0),
                document=t["document"],locked_at_decision_ns=t["selection_ns"],
                effective_ns=charged-t["prior_ns"] if timed else None,unit_cumulative_ns=charged if timed else None,
                writing_ns=charged-t["selection_ns"] if timed and t["document"] else None,
                simulated_delay_ns=t["simulation_ns"],expiry=t["state"]=="timeout",
                over_30_wall=elapsed>30*SECOND,
                over_30_effective=charged>30*SECOND if timed else None,
                clock_digest=digest(t))


def summarize(items):
    rows=sorted(items,key=lambda r:r["slot"])
    require(len({r["slot"] for r in rows})==len(rows),"duplicate timing slots")
    totals=Counter()
    for r in rows:
        totals["opportunities"]+=1
        for key in ("compression_ns","compression_transfers","reused_compressions","summary_redeliveries","program_ns",
                    "local_capacity_ns","host_wait_ns","route_wait_ns","capacity_unmeasured",
                    "mcp_result_delivery_ns","client_setup_ns","client_apply_ns"):
            totals[key]+=r.get(key,0)
        if r["standby"]:
            totals["standby_opportunities"]+=1
            for key in ("known_cost_micro_usd","unknown_cost_requests","attempted_transfers","wall_ns","effective_ns"):
                if r.get(key) is not None:
                    totals["standby_"+key]+=r[key]
        if r.get("kind")=="interaction":
            totals["interaction"]+=1
            totals["wall_over_30"]+=int(r["over_30_wall"])
            totals["effective_over_30"]+=int(bool(r["over_30_effective"]))
        totals["queue_uncertain"]+=int("unresolved" in r["observation"])
        totals["expired"]+=int(r.get("expiry",False))
    return dict(protocol=VERSION,unit="ns",rows=rows,totals=dict(totals),notes=[
            "Elapsed API time overlaps reasoning and generation. Only proved overhead is excluded.",
            "No first generated delta or provider time means unknown, not zero.",
            "All simulated increments are separate from measured wall time.",
            "Fee estimates are informational. Unknown prices remain null. Parallel durations overlap."])


def ledger(db,run):
    items=[]
    for c in db.all("SELECT id,descriptor FROM calls WHERE run=?",run):
        d=loads(c["descriptor"])
        require(digest(d)==c["id"],"wrong clock binding")
        history=[dict(status=a[0],amount=a[1],metrics=loads(a[2])) for a in db.all(
                     "SELECT status,amount,metrics FROM attempts WHERE id=? ORDER BY n",c["id"])]
        items.append(line(d,history))
    return summarize(items)


def spreadsheet(doc):
    rows=doc["rows"]
    out=io.StringIO(newline="")
    fields=list(dict.fromkeys(k for r in rows for k in r))
    w=csv.DictWriter(out,fieldnames=fields)
    w.writeheader()
    for item in rows:
        w.writerow({k:canonical(v) if isinstance(v,list) else v for k,v in item.items()})
    return ("\ufeff"+out.getvalue()).encode("utf-8")


def append_observation(target,row):
    if "standby_after" in row:
        before=row["standby_after"]
        target.append(line(before["descriptor"],before["attempts"]))
    target.append(line(row["descriptor"],row["attempts"]))

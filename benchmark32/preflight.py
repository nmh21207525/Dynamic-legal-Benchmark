"""Planning never opens a client. Reference peaks detect known risks, each actual envelope is still checked."""
from __future__ import annotations
from courtkit.util import canonical,require
from . import LOCAL,LIVE
from .capacity import enforce,allowance,limits,method
from .models import Stop,Routes,DESTINATIONS
from .forecast import PEAKS
from .response_forecast import RESPONSE
from .page_forecast import SAMPLES
from .reading import EDITION


def ready_routes(plan):
    if plan["kind"]==LOCAL:
        if "unit" in plan:return Routes.isolated_unit(plan)
        return Routes.offline(plan.get("offline_api","chat"))
    require(plan["kind"]==LIVE,"unknown route policy")
    return Routes(LIVE,plan["routes"],Routes.validate_routes(plan))


def extra(route):
    from .protocols import encode_pair
    return len(encode_pair(route,("","")))


def estimate(row,route,base,method):
    wire,chars,reply_chars,o_in,o_out,cl_in,cl_out=row
    wire+=extra(route)-extra(base)
    unit,overhead=method
    tokens,output={"o200k_base":(o_in,o_out),"cl100k_base":(cl_in,cl_out),
                   "local_unicode":(chars,reply_chars)}.get(unit,(wire,None))
    return allowance(route,wire,tokens,unit,overhead),output


def risk(routes,plan):
    reference=Routes.offline()
    methods={k:method(v,routes.kind)[:2] for k,v in routes.routes.items()}
    window=plan.get("review_bytes",0)
    lines={}
    for c,version in plan["inputs"].items():
        expected,lanes=PEAKS[c]
        require(version==expected and {"grader.GPT","grader.Seed","lawyer.GPT","lawyer.Seed"}<=lanes.keys(),
                "no matched offline reference for "+c)
        rows={}
        # The original two measured lanes are peak observations, never identity or route slots.
        comparisons=[]
        for lane,row in lanes.items():
            if "unit" in plan:
                group=lane.partition(".")[0]
                comparisons.extend((lane,row,name) for name in routes.mapping if name.partition(".")[0]==group)
            else:
                comparisons.append((lane,row,lane))
        for lane,row,destination in comparisons:
            route=routes.routes[routes.mapping[destination]]
            base=reference.routes[reference.mapping[lane]]
            unit,overhead=methods[route.name]
            profile,output=estimate(row,route,base,methods[route.name])
            wire=profile["wire_bytes"]
            unpaged=None
            reasons=[]
            warnings=[]
            paged=bool(lane.startswith("grader.") and window and wire>window)
            if paged:
                warnings.append("check_each_page_and_final_index")
                if window>limits(route)[0]:
                    reasons.append("review_window_exceeds_wire_limit")
                observed=SAMPLES.get((plan.get("review_edition",EDITION),c),{}).get(lane) if window==1_000_000 else None
                if observed:
                    unpaged=profile
                    profile,output=estimate(observed,route,base,methods[route.name])
                    if profile["wire_bytes"]>window:
                        reasons.append("adjusted_envelope_exceeds_review_window")
                else:
                    warnings.append("no_matched_page_sample_apply_byte_bound")
                if not observed or unit=="conservative_bytes":
                    if min(limits(route)[1],route.context-route.reply)<window+overhead:
                        reasons.append("review_window_not_conservatively_covered")
            if not paged or unpaged:
                edition=plan.get("review_edition",EDITION) if paged else "whole"
                body_bytes,reply_bytes=RESPONSE[edition,c][lane]
                profile.update(reference_response_bytes=body_bytes,reference_output_bytes=reply_bytes)
                if body_bytes>profile["max_response_bytes"]:
                    reasons.append("sample_above_response_byte_limit")
                if unit=="conservative_bytes":
                    output=reply_bytes
                profile["reference_output_margin"]=route.reply-output if output is not None else None
                try:
                    enforce(profile,lane)
                except Stop as exc:
                    reasons.append(exc.cause)
                if output is not None and output>route.reply:
                    if routes.kind==LOCAL:
                        profile["observed_local_output"]=output
                        profile["remaining_after_observed_output"]=profile["remaining_context"]-(output-route.reply)
                        warnings.append("sample_above_local_nominal_reserve")
                        if profile["remaining_after_observed_output"]<0:
                            reasons.append("observed_local_output_exceeds_context")
                    else:
                        reasons.append("sample_above_reply_limit")
            if paged and not unpaged:
                warnings.append("unmeasured_response_limit_dynamic_only")
            if unit=="conservative_bytes":
                warnings.append("encoding_unverified_byte_upper_bound")
            if routes.kind==LIVE:
                # Rehearsal peaks describe a different trajectory. Keep the actual
                # review window, output and request checks at dispatch.
                warnings.extend(issue for issue in reasons if issue!="review_window_exceeds_wire_limit")
                reasons=[issue for issue in reasons if issue=="review_window_exceeds_wire_limit"]
            if "unit" in plan:lane=destination+"@reference:"+lane
            rows[lane]=dict(reference=profile,reference_output_tokens=output,paged=paged,issues=reasons,warnings=warnings)
            if unpaged:
                rows[lane].update(unpaged_reference=unpaged,page_sample_window=window)
        faults={name:d["issues"] for name,d in rows.items() if d["issues"]}
        lines[c]=dict(ready=not faults,blocked=faults,lanes=rows)
    return dict(basis="matched_offline_peaks",dynamic_check=True,review_bytes=window,cases=lines,
                blocked=[c for c,row in lines.items() if not row["ready"]])


def check_scene(summary,run):
    c,lawyer=run.split("-")
    for lane,issues in summary["cases"][c]["blocked"].items():
        if not lane.startswith("lawyer.") or lane=="lawyer."+lawyer:
            raise Stop("reference_capacity_"+issues[0],run+"/"+lane)

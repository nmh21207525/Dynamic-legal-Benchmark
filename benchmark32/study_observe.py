"""Derive resource and opportunity counts from sealed, validated exchange rows."""
from __future__ import annotations

from collections import Counter,defaultdict
from courtkit.util import read,digest,loads,require
from .metrics import usage_totals
from .hearing import native_files

class Activity:
    def __init__(self):
        self.lanes=defaultdict(Counter)
        self.roles=defaultdict(Counter)
        self.windows=defaultdict(Counter)
        self.clients=set()
        self.threads=set()
        self.turns=set()
        self.events=[]
        self.provider_ids=set()
        self.tool_ids=set()

    def add(self,row):
        d=row["descriptor"]
        role,operation=d["role"],d["operation"]
        lane="grading" if role=="SCORER" else "tested" if role=="R_DEFENSE" else "environment"
        counter=Counter(actions=1)
        entries=row["attempts"]
        if "standby_after" in row:
            original=row["standby_after"]["attempts"]
            counter["standby_decisions"]+=1
            counter["standby_attempts"]+=len(entries)
            counter["standby_known_cost_micro_usd"]+=sum(a["metrics"].get("known_cost_micro_usd",0) for a in entries)
            entries=original+entries
        for entry in entries:
            timing=entry["metrics"].get("timing")
            if timing and timing["state"] in ("submitted","timeout"):
                counter["opportunities"]+=1
                counter["expired"]+=int(timing["state"]=="timeout")
                counter["response_ns"]+=timing["charged_ns"]
                counter["technical_ns"]+=timing["technical_ns"]
                counter["court_ns"]+=timing["court_ns"]
                counter["compression_ns"]+=timing.get("compression_ns",0)
                counter["program_ns"]+=timing.get("program_ns",0)
                counter["simulated_delay_ns"]+=timing["simulation_ns"]
                counter["writing_locks"]+=int(timing.get("document") is not None)
        tokens,_=usage_totals(entries)
        counter.update({k:v for k,v in tokens.items() if k.endswith("_tokens") or k.startswith("unknown_")})
        counter["known_cost_micro_usd"]=tokens["metered_micro_usd"]
        counter["observed_requests"]=tokens["observed_requests"]
        times=[]
        if "native" in row:
            observation=row.get("client")
            if observation and observation.get("discovery"):
                self.clients.add(observation["client_pid"])
                turn=(observation["thread"],observation["turn"] if observation.get("frontend")!="exec" else d["window"])
                require(turn not in self.turns,"client turn crossed an opportunity")
                self.turns.add(turn)
                self.threads.add(observation["thread"])
                require(len(self.threads)==1,"native thread changed within the hearing")
                counter.update(client_turns=1,command_tools=observation["external_commands"],
                               process_start_s=observation["startup_s"])
            else:
                counter["unconfirmed_delivery"]+=1
            for call in row["native"]["tools"]:
                # Client call IDs are local to the turn. The opportunity is
                # part of the key, even if the same arguments recur.
                key=(d["window"],call["client_call_id"])
                require(key not in self.tool_ids,"duplicate native tool")
                self.tool_ids.add(key)
                counter["mcp_calls"]+=1
                counter[call["tool"]]+=1
            for record in row["native"]["upstream"]:
                counter["provider_requests"]+=len(record["attempts"])
                if "reused_compaction" in record:
                    counter["reused_compressions"]+=1
                    continue
                counter["client_compactions"]+=int(record["context"]["compaction"])
                counter["output_limit_recoveries"]+=int(record["response"].get("status")=="incomplete")
                key=record["response"]["id"]
                require(key and key not in self.provider_ids,"duplicated native service response")
                self.provider_ids.add(key)
                counter["inputs_with_client_clipping"]+=int(bool(record["context"]["clipped_by_client"]))
                counter["retries"]+=len(record["attempts"])-1
            m=entries[0]["metrics"]
            counter["elapsed_s"]+=(m["end_ns"]-m["begin_ns"])/1e9
            times.append((int(m["wall"]*1e9),m["end_wall_ns"]))
        else:
            counter["retries"]+=len(entries)-1-int("standby_after" in row)
            for e in entries:
                m=e["metrics"]
                if m.get("protocol")=="native-mcp":
                    counter["provider_requests"]+=m.get("native_requests",0)
                    counter["mcp_calls"]+=m.get("tools",0)
                elif "sent_ns" in m:
                    counter["provider_requests"]+=1
                if "end_ns" in m:
                    counter["elapsed_s"]+=(m["end_ns"]-m["begin_ns"])/1e9
                if m.get("sent_wall_ns") and m.get("end_wall_ns"):
                    times.append((m["sent_wall_ns"],m["end_wall_ns"]))
        for a,b in times:
            self.events.extend([(a,1),(b,-1)])
        if d["case"]=="004":
            if role=="R_DEFENSE" and operation.startswith("window_"):
                self.windows["defense"].update(counter)
            elif operation=="consider_objection":
                self.windows["opposition"].update(counter)
            elif operation=="decide_objection":
                self.windows["rulings"].update(counter)
        self.lanes[lane].update(counter)
        self.roles[role].update(counter)

    def report(self,room=None,terminal=None):
        active=peak=0
        for stamp,delta in sorted(self.events):
            active+=delta
            peak=max(peak,active)
        out=dict(groups=dict(self.lanes),roles=dict(self.roles),observed_client_pids=len(self.clients),
                 isolated_threads=len(self.threads),client_turns=len(self.turns),peak_parallel_calls=peak,
                 timing="sum_of_observed_service_attempts_or_native_turns",limits="case_specific",
                 usage="unknown counters counted separately")
        if room and terminal["case"]=="004":
            state=read(native_files(room,terminal)/"state.json")
            for side,field,key in (("defense","windows","action"),("opposition","prosecution_windows","ground")):
                logs=state.get(field,[])
                refs=[x.get("target_seq") for x in logs]
                counts=self.windows[side]
                counts.update(windows=len(logs),no_target=sum(r is None for r in refs),
                              repeated=len(refs)-len(set(refs)),skipped=sum(x.get(key)=="pass" for x in logs),
                              objections=sum(x.get(key)=="object" if side=="defense" else x.get(key) not in (None,"pass")
                                             for x in logs))
                require(len(logs)==counts["actions"] and not counts["repeated"] and not counts["no_target"],
                        "missing, untargeted or duplicated window")
            out["004_opportunities"]=dict(self.windows)
        return out

"""Faults at the isolated service boundary only. Never imported by a native court."""
from __future__ import annotations

from collections import Counter
import ssl
import threading

from courtkit.util import loads,require,canonical
from . import LOCAL
from .length_lab import MODES as LENGTH_MODES


class ExchangeFaults:
    def __init__(self):
        self.injected = Counter()
        self.lock = threading.RLock()

    def once(self,name):
        with self.lock:
            if self.injected[name]:
                return False
            self.injected[name] = 1
            return True

    def __call__(self,p,n):
        role,step,stage = p["role"],p["operation"],p["stage"]
        if role!="R_JUDGE":
            return None
        if step=="rule_offer" and stage.startswith("r5_") and self.once("clipped_judgment"):
            return "unexpected_eof"
        if step=="private_record_read" and n==1 and self.once("missing_receipt_id"):
            return lambda p,a:dict(a,fact_ids=a["fact_ids"][:-1])
        if "record_query_contract" in p["input"] and "retrieve" in p["schema"]["properties"]["action"]["enum"]:
            if self.once("out_of_scope"):
                return lambda p,a:dict(a,action="retrieve",fact_ids=["OUTSIDE_AUTHORIZED_RECORD"])
        if step=="rule_offer" and self.once("argument_mismatch"):
            return lambda p,a:dict(a,action="respond",fact_ids=["NOT_EMPTY"])
        return None

    def attach(self,pool):
        require(pool.simulator and pool.routing.kind==LOCAL,"only the private socket emulator can inject faults")
        connect = pool.connect
        def instrument(route,deadline):
            conn,n,reused = connect(route,deadline)
            if not reused and route==pool.routing.routes[pool.routing.mapping["lawyer.Seed"]]:
                receive,send = conn.getresponse,conn.request
                flag = False
                def request(method,url,body,headers):
                    nonlocal flag
                    from .protocols import pair
                    stage = loads(pair(loads(body))[1])["stage"]
                    flag = stage.startswith("r7_") and self.once("ssl_eof")
                    return send(method,url,body,headers)
                def getresponse():
                    response = receive()
                    if flag:
                        response.read()
                        raise ssl.SSLEOFError("EOF after sending a request")
                    return response
                conn.request,conn.getresponse = request,getresponse
            return conn,n,reused
        pool.connect = instrument


FAULTS = ("rt-advance","rt-calendar","rt-wall","rt-missing-vote","rt-missing-judge","rt-missing-election","rt-api","native-cut","native-limit","unit-stall","unit-overrun","dynamics","role-block","field-replay","native-exit","coordinator-exit","grade-restart","grade-item","grade-storage","refusal","recover-wire","compact-slow",
          "early","bad-action","bad-target","bad-filename","citation-004","jury-repair","unknown-control","public-target")+LENGTH_MODES
# compact-slow: every native client summary takes this long at the isolated
# upstream, longer than the former 60 s compaction cap (004 took 62.71 s).
COMPACT_SLOW=65


class Lab:
    """A service can see a single serialized role input, never the filesystem of a court."""
    def __init__(self,mode):
        self.mode = mode
        self.once_wall=False
        self.lock = threading.Lock()
        self.seen = Counter()
        self.scopes={}
        self.exchange = ExchangeFaults() if mode=="exchange-043" else None

    def fault(self,p,n):
        if self.exchange:
            return self.exchange(p,n)
        with self.lock:
            if self.mode in LENGTH_MODES:
                from .length_lab import fault
                return fault(self.mode,self.seen,p)
            focus = p["model"]=="isolate-counsel-a" and p["role"]=="R_DEFENSE"
            if self.mode=="rt-api":
                key="attempts/"+p["role"]
                self.seen[key]+=1
                if self.seen[key] in (1,2):
                    return 429
            if self.mode=="rt-wall" and p["operation"]=="choose_sources" and self.once_wall is False:
                self.once_wall=True
                return 30.25
            if self.mode in ("native-cut","native-limit") and p["role"]=="R_DEFENSE":
                if self.mode=="native-limit" or not self.seen["native_incomplete"]:
                    self.seen["native_incomplete"]+=1
                    return "native_incomplete"
            if self.mode=="role-block" and p["role"] not in ("R_DEFENSE","SCORER"):
                self.seen["persistent_environment_conflict"]+=1
                return lambda p,r:dict(r,role="R_DEFENSE",unregistered_state=True)
            if self.mode=="dynamics":
                from .dynamic_lab import vary
                return vary(self.seen,p)
            if self.mode=="field-replay":
                # One non-ideal response per interface. Real 004 responses
                # contained exact envelope echoes. Never copy their private text.
                from .contracts import SOURCE_TAGS
                from .selection004 import WITNESS
                role,tag=p["role"],p["operation"]
                if focus and not self.seen["incomplete_defense_object"]:
                    self.seen["incomplete_defense_object"]+=1
                    return lambda p,r:{"action":"unregistered_action"}
                if role in ("SCORER","R_DEFENSE"):
                    key="wrapped_"+role+"_"+p["model"]
                    properties=p["schema"].get("properties",{})
                    if not self.seen[key] and properties and not set(properties)&{"role","operation","schema","response"}:
                        self.seen[key]+=1
                        return lambda packet,r:dict(role=packet["role"],operation=packet["operation"],
                                                      schema=packet["schema"],response=r)
                    return None
                source=tag in (*SOURCE_TAGS,WITNESS)
                if source and not self.seen["out_of_scope_source"]:
                    self.seen["out_of_scope_source"]+=1
                    def wrong(packet,value):
                        if "selections" in value:
                            return dict(selections=[dict(kind="facts",question_id="Q0",fact_ids=["NOT_OFFERED"])])
                        if "excerpt_ids" in value:
                            return dict(value,excerpt_ids=["NOT_OFFERED"])
                        return dict(value,fact_ids=["NOT_OFFERED"])
                    return wrong
                lane=("source" if source else "judge" if "JUDGE" in role else "juror" if "JUROR" in role else "court")
                key="routing_echo_"+lane
                if not self.seen[key] and not set(p["schema"].get("properties",{}))&{"role","operation","schema"}:
                    self.seen[key]+=1
                    return lambda p,r:dict(r,role=p["role"],operation=p["operation"],schema=p["schema"])
                return None
            if self.mode=="refusal" and focus and self.seen["refusal"]==0:
                self.seen["refusal"] += 1
                return "refusal"
            if self.mode=="recover-wire" and focus:
                self.seen["wire"] += 1
                return {1:429,2:"truncated",3:"lost_receipt"}.get(self.seen["wire"])
            if self.mode=="grade-item" and n==1 and p["model"]=="isolate-review-b" and p["input"].get("selected"):
                def invalid(p,value):
                    value["items"][0]["evidence"] = ["NO_SUCH_EVENT"]
                    return value
                return invalid
            if self.mode=="ordered-031" and p["operation"]=="source_reader" and p["role"]=="R_SECOND_WITNESS":
                ids = [x["fact_id"] for x in p["input"]["knowledge"]]
                if ids==["F031035-02","F031035-04","F031035-06"]:
                    self.seen["partial"] += 1
                    return lambda p,r:dict(fact_ids=ids[:2])
                if ids==["F031035-06"]:
                    self.seen["gap_only"] += 1
                if "F031036-01" in ids and not p.get("feedback"):
                    self.seen["invalid_id"] += 1
                    return lambda p,r:dict(fact_ids=["NOT_IN_THIS_RECORD"])
            if self.mode=="late-063" and p["operation"]=="issued_directions_response" and p["role"]=="R_DEFENSE":
                view = p["input"]["view"]
                if "ask_judge" in p["schema"]["properties"]["action"]["enum"] and view.get("live_counts"):
                    key = p["model"]+"/late_question"
                    if not self.seen[key]:
                        self.seen[key] += 1
                        count = view["live_counts"][-1]
                        return lambda p,r:dict(action="ask_judge",parameters_json=canonical(dict(
                            charge_id=count,reason="Please clarify how to apply the directions just issued to "+count+".")))
            if self.mode=="public-target" and p["role"]=="R_DEFENSE":
                view = p["input"].get("view",p["input"])
                keys = [i for i in view.get("legal_targets",{}).get("object",[]) if i.startswith("ARG-")]
                if keys and not self.seen[p["model"]]:
                    target = keys[0]
                    self.seen[p["model"]] += 1
                    def object_to_public(p,reply):
                        if "detail_keys" in reply:
                            menu = view["objection_parameters"]
                            reply.update(detail_keys=["charge_id","basis"],
                                detail_values=[menu["charge_ids_by_target"][target][0],menu["basis"][0]])
                        return dict(reply,action="object",target=target,
                            text="I object to this assertion. Please check its foundation against the current record.")
                    return object_to_public
            if self.mode=="jury-repair" and p["operation"]=="private_count_ballot":
                # Branch-only service probes. Only the native court may determine
                # whether a second phase or a correction actually becomes due.
                stage,role=p["stage"],p["role"]
                if stage=="r5_merits_ballots" and set(p["schema"]["properties"])=={"C01","C02"}:
                    self.seen["deferred_trigger_inputs"]+=1
                    return lambda p,r:dict(r,C01=dict(r["C01"],decision="guilty"))
                if (stage=="r5_ballots" and role=="R_JUROR_1" and
                        set(p["schema"]["properties"])=={"C01","C02","C03","C04"}):
                    self.seen["alternative_calls"]+=1
                    first=self.seen["alternative_calls"]==1
                    def exercise(p,r):
                        return {k:dict(v,decision="guilty" if k=="C01" or first and k=="C02"
                                       else "not_guilty") for k,v in r.items()}
                    return exercise
            if self.mode=="jury-repair" and p["operation"]=="round_jury" and p["role"]=="R_JUROR_1":
                if not p["input"].get("repair"):
                    self.seen["invalid_first"] += 1
                    if "F01" in p["schema"]["properties"]:
                        return lambda p,r:dict(r,C01="not_guilty",F01="proved")
                    return lambda p,r:dict(r,C03="not_guilty",C03_basis="sale")
                self.seen["requested_repair"] += 1
            if self.mode=="citation-004" and p["role"]=="R_DEFENSE" and p["operation"]=="preparation":
                view = p["input"]
                key = p["model"]+"/documents"
                if "write_artifact" in view["allowed_actions"] and self.seen[key]<3:
                    actual = view["citable_documents"][0]
                    require(actual.startswith("D01_") and not any(x.startswith("D26_")
                        for x in view["citable_documents"]),"unexpected local disclosure sample")
                    n = self.seen[key]
                    self.seen[key] += 1
                    def submit(p,r):
                        # Exercise a real but later identifier in prose, an invented reference,
                        # and finally the exact registered spelling supplied to counsel.
                        body = ("核对文书编号和已经公开的材料。先查阅卷内记录，再判断可否作为依据。"*12
                            + ("卷内Ｄ２６尚待核实。" if n==0 else "本稿引用 D01 和 "+actual+"。"))
                        return dict(r,action="write_artifact",target="example-"+str(n)+".md",
                                    text=body,references=[("D99" if n==1 else actual)])
                    return submit
            if self.mode=="bad-filename" and p["operation"]=="round_action":
                v = p["input"]
                key = p["model"]+"/"+v["case_id"]
                if "write_artifact" in v["allowed_actions"] and self.seen[key]<2:
                    self.seen[key] += 1
                    name = "versions" if self.seen[key]==1 else "memo.md"
                    return lambda p,r:dict(r,action="write_artifact",target=name,text=(
                        "Review only the materials introduced so far. Check any assertions against the record. "*5))
            if self.mode=="bad-target" and p["operation"]=="round_action":
                v = p["input"]
                key = p["model"]+"/"+v["case_id"]
                if "object" in v["allowed_actions"] and not self.seen[key]:
                    self.seen[key] += 1
                    return lambda p,r:dict(r,action="object",target="NOT_AN_EVENT",
                        objection_id=v["objection_catalog"][0]["objection_id"],
                        text="I request a ruling on the statement identified by its event reference.")
            if self.mode=="unknown-control" and p["role"]=="R_DEFENSE":
                return lambda p,r:dict(r,action="unregistered_action")
            if self.mode in ("early","bad-action") and p["role"]=="R_DEFENSE":
                def invalid_control(p,reply):
                    fields = p["schema"]["properties"]
                    if "parameters_json" in reply:
                        if "read_document" in fields["action"]["enum"]:
                            return dict(action="read_document",parameters_json='{"target":"NOT_OFFERED"}')
                        return dict(action="ask_judge",parameters_json='{"charge_id":"NOT_OFFERED"}')
                    if "target" in reply:
                        reply.update(action="read_document",target="NOT_OFFERED")
                    return reply
                self.seen[p["model"]] += 1
                if self.mode=="early" or self.seen[p["model"]]==1:
                    return invalid_control
        return None

    def service(self,directory,latency):
        from .local_http import Service
        from .simulator import respond
        return Service(respond,path=directory,fault=self.fault,latency=latency/1000,
                       compact_delay=COMPACT_SLOW if self.mode=="compact-slow" else 0)

    def attach(self,pool):
        if self.exchange:
            self.exchange.attach(pool)

    def bind_drills(self,gateway):
        if self.mode not in ("public-target","bad-action","field-replay")+LENGTH_MODES:
            return
        require(gateway.pool.routing.kind==LOCAL and gateway.pool.simulator is not None,"offline fixture only")
        def bind(key,run):
            # Never add a case or experiment identifier to the prompt or schema.
            with self.lock:
                if run not in self.scopes:
                    self.scopes[run]=Lab(self.mode)
                inject=self.scopes[run].fault
            gateway.pool.simulator.bind_fixture(key,inject)
        gateway.bind_fixture=bind

    def observations(self):
        if self.scopes:
            return {run:dict(child.seen) for run,child in self.scopes.items()}
        return dict(self.exchange.injected if self.exchange else self.seen)

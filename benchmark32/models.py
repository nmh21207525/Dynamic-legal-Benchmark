"""Explicit routes. No key lookup at import, planning, or isolated-test time."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import os
import re
from urllib.parse import urlsplit

from courtkit.util import digest, require
from . import CASES, LIVE, LOCAL, PROTOCOL, COST_MODE
from .protocols import CHAT, RESPONSES, PATHS, validate_params

DESTINATIONS = ("lawyer.GPT","lawyer.Seed","court","judge","juror","grader.GPT","grader.Seed")
HOLD = {"043":"deidentified-b6402b12b29d","051":"v1","054":"v2"}
LIMIT = 600
TEST_MODELS = {"A":"isolate-counsel-a", "B":"isolate-counsel-b", "C":"isolate-court",
               "D":"isolate-judge", "E":"isolate-panel", "F":"isolate-review-a","G":"isolate-review-b"}
ACK = "I_AUTHORIZE_THIS_FROZEN_PAID_PLAN"


class Stop(Exception):
    """No raw HTTP response, key, request or case text in the public incident."""
    def __init__(self, cause, key=None):
        self.cause = cause
        self.key = key
        super().__init__(cause)


@dataclass(frozen=True)
class Route:
    name: str
    url: str
    model: str
    params: dict
    accepts: tuple
    limit: int
    context: int
    reply: int
    idem: bool
    env: str = ""
    input_rate: int | None = None
    output_rate: int | None = None
    max_request_bytes: int | None = None
    max_input_tokens: int | None = None
    tokenizer: dict | None = None
    max_response_bytes: int | None = None
    max_output_tokens: int | None = None
    protocol: str = CHAT
    cached_input_rate: int | None = None
    client_permission: str | None = None
    service_limit: int | None = None

    def check_client(self):
        # Service access and study authorization are separate. A plan may describe a
        # pending account but it cannot consult a secret or open a connection.
        host=(urlsplit(self.url).hostname or "").lower().rstrip(".")
        if (self.client_permission=="pending" or
            host in {"cf.api.fan","slb-v1.api.fan"} and not self.client_permission):
            raise Stop("provider_client_permission_pending")


    def public(self):
        return {k:v for k,v in vars(self).items() if k!="env" and v is not None}


def destinations(plan):
    if "study" not in plan:
        return set(DESTINATIONS)
    lanes={"grader."+g for g in plan.get("graders",plan.get("grading_counts",{}))}
    if not plan.get("regrade"):
        lanes.update(("court","judge","juror"))
        lanes.update("lawyer."+s for s in plan.get("lawyers",plan.get("hearing_counts",{})))
    return lanes


def public_profile(conf):
    """Consume old route files without carrying any monetary policy into a new plan."""
    require(isinstance(conf,dict) and set(conf)-{"budget_micro_usd","cost_mode"}=={"models","routes"}
            and conf.get("cost_mode",COST_MODE)==COST_MODE,"invalid model file")
    models={}
    for k,row in conf["models"].items():
        spec=dict(row)
        for field in ("input_rate","output_rate","cached_input_rate"):
            if field in spec and (type(spec[field]) is not int or spec[field]<0):
                spec.pop(field)
        if "cached_input_rate" in spec and ("input_rate" not in spec or spec["cached_input_rate"]>spec["input_rate"]):
            spec.pop("cached_input_rate")
            spec.pop("input_rate",None)
        models[k]=spec
    return dict(models=models,routes=conf["routes"],cost_mode=COST_MODE)


class Routes:
    def __init__(self, kind, mapping, routes, *, expires=0, plan_hash=""):
        self.kind, self.mapping, self.routes = kind, mapping, routes
        self.expires, self.plan_hash = expires, plan_hash
        self.cleared_inputs={}

    @classmethod
    def offline(cls,profile=CHAT):
        require(profile in (CHAT,RESPONSES,"mixed"),"unknown isolated protocol")
        routes={}
        for k,v in TEST_MODELS.items():
            mode=(CHAT if k in ("B","G") else RESPONSES) if profile=="mixed" else profile
            params={}
            if profile!=CHAT:
                limit="max_completion_tokens" if mode==CHAT else "max_output_tokens"
                params={limit:16384,"reasoning_effort":"medium" if k in "CDE" else "high"}
            routes[k]=Route(k,"http://isolated.invalid/v1"+PATHS[mode],v,params,
                            (v,),24,16_000_000,16384,True,protocol=mode,input_rate=0,output_rate=0)
        return cls(LOCAL,dict(zip(DESTINATIONS,TEST_MODELS,strict=True)),routes)

    @classmethod
    def isolated_unit(cls,plan):
        from courtkit.util import loads,canonical
        template=cls.offline(plan["offline_api"])
        keys=set(plan["routes"].values())
        require(keys==set(plan["models"]) and keys<=set(template.routes) and
                plan["cost_mode"]==COST_MODE and plan["kind"]==LOCAL and
                set(plan["routes"])==destinations(plan),"bad local profile")
        routes={k:template.routes[k] for k in keys}
        require(loads(canonical({k:r.public() for k,r in routes.items()}))==plan["models"],
                "changed local service profile")
        return cls(LOCAL,plan["routes"],routes)

    @classmethod
    def authorize(cls, plan, config, confirmation):
        require(confirmation==ACK and plan["kind"]==LIVE and plan["protocol"]==PROTOCOL
                and config.get("plan_sha256")==digest(plan), "paid approval absent or wrong plan")
        # A legacy balance field has no authority. A new signed plan is always required.
        require(set(config)-{"available_micro_usd"}=={"plan_sha256","valid_until","case_permissions","approved"},
                "unexpected approval keys")
        require(config["approved"] is True and plan.get("cost_mode")==COST_MODE,
                "explicit approval for this release required")
        expires = datetime.fromisoformat(config["valid_until"])
        require(expires.tzinfo is not None and expires>datetime.now(timezone.utc),"expired approval")
        require(set(plan["inputs"])==set(config["case_permissions"]) and set(plan["inputs"])<=set(CASES)
                and plan["inputs"], "case selection and authorization differ")
        from .clearance import REVIEW_VERSIONS,check_record
        checked={}
        for c,version in plan["inputs"].items():
            permission = config["case_permissions"][c]
            require(permission.get("external_transfer") is True and permission.get("version")==version,
                    "external transfer not approved "+c)
            if c in HOLD:
                require(permission.get("screening_approved") is True and
                        permission.get("source_review")==HOLD[c] and
                        len(str(permission.get("clearance_id","")).strip())>=8, "screening hold "+c)
            if c=="043":
                require(permission.get("deidentification_verified") is True and
                        permission.get("deidentified_packet")==version, "043 independent review outstanding")
            if plan.get("review_bytes"):
                from .reading import EDITIONS
                require(plan.get("review_edition")==permission.get("review_edition") in EDITIONS,
                        "separate reading protocol not approved "+c)
            from .rubrics import REVIEW,APPROVED_RULES
            if c in REVIEW and (c not in APPROVED_RULES or plan.get("rules",{}).get(c)!=APPROVED_RULES[c]):
                require(plan.get("rules",{}).get(c) and
                        permission.get("scoring_approved")==plan["rules"][c], "unconfirmed scoring edition "+c)
            if c in REVIEW_VERSIONS:
                checked[c]=check_record(c,version,permission,REVIEW_VERSIONS[c])
        routes = cls.validate_routes(plan)
        if "study" in plan:
            from .codex_wire import bind
            bind(plan)
        for key,profile in plan.get("systems",{}).items():
            if profile.get("transport")=="native-mcp":
                require(routes[plan["routes"]["lawyer."+key]].client_permission is not None,
                        "client-specific permission required before dispatch")
        for route in routes.values():
            route.check_client()
            require(urlsplit(route.url).hostname!="192.0.2.1" and not route.model.startswith("SET-"),
                    "the configuration template is not a live provider")
        result=cls(LIVE,plan["routes"],routes,expires=expires.timestamp(),
                   plan_hash=digest(plan))
        result.cleared_inputs=checked
        return result

    @staticmethod
    def validate_routes(plan):
        from .capacity import OPTIONAL,validate_limits
        mapping = plan["routes"]
        require(set(mapping)==destinations(plan) and set(mapping.values())==set(plan["models"]),
                "incomplete role assignment")
        routes = {}
        limits = {}
        for k,s in plan["models"].items():
            require(re.fullmatch(r"[A-Za-z_][\w-]{0,63}",k) and
                    set(s)-OPTIONAL=={"url","model","accepts","env","params","limit","context","reply","idem"}, "endpoint format")
            protocol=s.get("protocol",CHAT)
            require(type(protocol) is str and protocol in PATHS,"unknown protocol")
            if "service_limit" in s:
                require(type(s["service_limit"]) is int and 1<=s["service_limit"]<=256,
                        "invalid shared service concurrency")
            if "client_permission" in s:
                ref=s["client_permission"]
                require(type(ref) is str and (ref=="pending" or len(set(ref))>1 and re.fullmatch("[0-9a-f]{64}",ref)),
                        "client permission must be pending or a reviewed reference digest")
            for rate in ("input_rate","output_rate","cached_input_rate"):
                require(s.get(rate) is None or type(s[rate]) is int and s[rate]>=0,"invalid public rate field")
            if s.get("cached_input_rate") is not None and s.get("input_rate") is not None:
                require(s["cached_input_rate"]<=s["input_rate"],"invalid cache price")
            u = urlsplit(s["url"])
            require(u.scheme=="https" and not u.username and not u.password and not u.query and not u.fragment
                    and u.hostname and not u.hostname.endswith((".invalid",".example",".local","example.com"))
                    and re.fullmatch(r"(?:/[a-zA-Z0-9_-]+)*"+PATHS[protocol],u.path)
                    and u.port in (None,443),
                    "pinned secure endpoint and protocol disagree")
            require(re.fullmatch(r"[A-Z][A-Z_0-9]{2,63}",s["env"]), "invalid key environment variable name")
            require(type(s["accepts"]) is list and len(s["accepts"])>=1 and all(
                    isinstance(m,str) and re.fullmatch(r"[a-zA-Z0-9_./:-]{4,200}",m)
                    and not re.search("(?i)(?:unknown|placeholder|dummy|example|mock|isolate|change[-_]?me|^seed$|^gpt$|^null$)",m)
                    for m in [s["model"],*s["accepts"]]),"unverified model id")
            validate_params(protocol,s["params"],s["reply"])
            require(all(type(s[n]) is int and s[n]>0 for n in
                        ("limit","reply","context")) and s["reply"]<s["context"]
                    and 1<=s["limit"]<=256 and type(s["idem"]) is bool, "limits or retry policy")
            service=u.hostname.lower().rstrip(".")
            require(limits.setdefault(service,s.get("service_limit"))==s.get("service_limit"),
                    "inconsistent service concurrency")
            validate_limits(s)
            routes[k]=Route(k,**{**s,"accepts":tuple(s["accepts"])})
        # Lawyer and reviewer versions can differ, but an identity registered to
        # either family must never be accepted on the opposite family's route.
        if "study" in plan:
            # Independent reviewer or system repetitions may intentionally use one model.
            from .identity import EDITION
            require(plan["study"]==EDITION and bool(routes),"unsupported study")
            return routes
        identities = {}
        for family in ("GPT","Seed"):
            choices = [routes[mapping[group+"."+family]] for group in ("lawyer","grader")]
            identities[family] = {key for r in choices for key in (r.model,*r.accepts)}
        require(identities["GPT"].isdisjoint(identities["Seed"]),"overlapping lawyer/grader families")
        return routes

    def resolve(self, lawyer, role, grader=None):
        if grader is not None:
            require(role=="SCORER" and isinstance(grader,str) and "grader."+grader in self.mapping, "illegal score route")
            name = "grader."+grader
        elif role=="R_DEFENSE":
            name = "lawyer."+lawyer
        elif "JUROR" in role or role.startswith(("JUR","R_JURY","PANEL_")):
            name = "juror"
        elif "JUDGE" in role or role in ("COURT","BENCH","JUDICIAL_OFFICER"):
            name = "judge"
        else:
            require(role and role!="SCORER", "wrong role route")
            name = "court"
        return name, self.routes[self.mapping[name]]

    def open_secrets(self,names=None):
        if self.kind==LOCAL:
            return {}
        require(self.kind==LIVE and self.expires and self.plan_hash,
                "paid route validation required")
        result = {}
        for k in self.routes if names is None else sorted(names):
            v=self.routes[k]
            v.check_client()
            from . import dc5_runtime
            if not dc5_runtime.BRIDGE:
                raise Stop("dc5_independent_entry_required")
            dc5_runtime.checkpoint()
            # The terminal alone holds the keys. Keep only a prepared route marker.
            result[k] = None
        return result

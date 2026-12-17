"""Fail-closed replacement for legacy client factories. Only local fixture data is permitted."""
from __future__ import annotations
from pathlib import Path
import json
from courtkit.util import atomic,canonical,loads,digest,require


class StopRequested(RuntimeError):
    pass


class BackendError(RuntimeError):
    pass


LLMError=BackendError


def blocked(*args,**kwargs):
    raise BackendError("OFFLINE_ONLY_no_service_backend")


scorer=candidate=environment=LLMClient=blocked


class ClientConfig:
    from_env=staticmethod(blocked)


class UsageLedger:
    def __init__(self,*args):
        self.calls=0
        self.usage=self

    def as_dict(self):
        return {"calls":0,"kind":"simulated_no_provider"}


def check_stop(case):
    if (Path(case)/"STOP_REQUESTED.json").exists():
        raise StopRequested("local stop")


def redact(exc):
    return type(exc).__name__ + ": " + str(exc)[:250]


def append(path, row):
    with Path(path).open("a",encoding="utf8") as f:
        f.write(canonical(row)+"\n")


class FixtureBackend:
    """Single-turn test double with no environment, network, retries, or fallback."""
    is_test_double=True

    def __init__(self, role, replies):
        self.role=role
        self.replies=iter(replies)
        self.calls=[]

    def json_call(self,instructions,input_text,schema,schema_name,*args,role="",tag="",**kwargs):
        require(role==self.role, "fixture role mismatch")
        request=dict(role=role,tag=tag,instructions=instructions,input=input_text,schema=schema,name=schema_name)
        expected,response=next(self.replies)
        require(expected==digest(request),"fixture input divergence")
        self.calls.append(expected)
        return loads(canonical(response))

"""Wire gate for genuine app-server POSTs. Never creates a live model request.

The client owns messages, identity headers, tools and native history. The
credential boundary forwards only complete, scoped requests to the pinned
official authenticator. Authorization headers never enter an agent, evidence
or log. The isolated service has no access to the credential boundary.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import os
import sys
from courtkit.util import require, canonical, digest, file_sha, loads, sha
from . import LIVE, LOCAL
from .capacity import check as capacity
from .models import Stop
from .network import WireIssue

EDITION="codex-direct-v1"
ENDPOINT="https://cf.api.fan/v1/responses"
CLI_LINUX="3a06dba71debee8e224a2456767df20081b94478eae5341af05a8ba5f132885f"
AUTH_LINUX="3f7f09ba31ee6ed673176217a556a26a4432c452a95d3f090ee314678cc6bb4e"
CREDENTIALS={"PACKY_CODEX_API_KEY","PACKY_CODEX_004_API_KEY"}
PASSIVE={"list_mcp_resources","list_mcp_resource_templates","read_mcp_resource"}

def freeze_wire(spec,model,kind):
    require(spec.get("wire")==EDITION and spec["version"]=="0.177.4" and
            set(model["params"])=={"reasoning_effort","max_output_tokens"} and
            model["protocol"]=="responses","unsupported direct client configuration")
    result=dict(wire=EDITION)
    if kind==LOCAL:
        require("responses_proxy" not in spec,"isolated clients do not accept a credential proxy")
        return result
    require(kind==LIVE and sys.platform in ("darwin","linux") and model["url"]==ENDPOINT and
            not model["idem"] and model.get("max_output_tokens") and
            model["env"] in CREDENTIALS,"unbound official route")
    proxy=Path(spec["responses_proxy"])
    require(proxy.is_absolute() and proxy.resolve()==proxy and not proxy.stat().st_mode&0o022
            and os.access(proxy,os.X_OK),"insecure authenticator path")
    pin=file_sha(proxy)
    if sys.platform=="linux":
        require(pin==AUTH_LINUX and file_sha(spec["binary"])==CLI_LINUX,
                "expected verified official Linux client and authenticator")
    else:
        from .mac_auth import signature
        require(spec.get("dedicated_macos") is True,"trusted single-operator macOS host required")
        signature(proxy,"codex-responses-api-proxy")
        signature(spec["binary"],"codex")
        result["dedicated_macos"]=True
    result.update(responses_proxy=str(proxy),proxy_sha256=pin)
    return result

def bind(plan):
    """Validate at planning and again before opening a credential, including expanded units."""
    for lane,name in plan["routes"].items():
        route=plan["models"][name]
        if lane.startswith("lawyer."):
            profile=(plan["unit"]["agent"] if "unit" in plan else plan["systems"][lane[7:]])
        else:
            profile=plan.get("role_clients",{}).get(lane,{})
        direct=profile.get("wire")==EDITION
        if plan["kind"]==LIVE:
            if route["env"]=="PACKY_CODEX_004_API_KEY":
                require(set(plan["inputs"])=={"004"},"case-specific token scope")
            require(direct==(route["env"] in CREDENTIALS),
                    "Codex-only token cannot be assigned to another API client")
            if direct:
                target=profile["sandbox"]
                require(route["url"]==ENDPOINT and not route["idem"] and
                        ((target.startswith("linux-") and profile["binary_sha256"]==CLI_LINUX
                         and profile["proxy_sha256"]==AUTH_LINUX)
                         or (target=="darwin-seatbelt-v1" and profile.get("dedicated_macos") is True)),
                        "direct route or executable mismatch")
        if direct:
            require(profile.get("client")=="codex" and profile["transport"]==(
                    "native-mcp" if lane.startswith("lawyer.") else "codex-role")
                    and profile["parameters"]==digest(route) and profile["model"]==route["model"],
                    "unbound direct role")

def validate(body,route,*,role=None):
    """Allow only actual message types from the pinned client. No hidden tools or state handles."""
    require(set(body)<=set(("model","stream","input","tools","tool_choice","parallel_tool_calls",
                          "reasoning","store","include","prompt_cache_key","client_metadata","instructions")) and
            body["model"]==route.model and body["stream"] is True and body.get("store") is False and
            body.get("tool_choice")=="auto" and not body.get("instructions") and
            body["reasoning"]["effort"]==route.params["reasoning_effort"] and
            set(body["reasoning"])<={"effort","summary"} and
            set(body.get("include",[]))<={"reasoning.encrypted_content"},
            "changed route, effort or request capabilities")
    meta=body.get("client_metadata",{})
    require(set(meta)<={"turn_id","root_turn_id","x-codex-window-id","x-codex-installation-id",
                     "x-codex-turn-metadata","thread_id","session_id","parent_thread_id"} and
            all(isinstance(v,str) and "/" not in v.replace('"/root"','""') for v in meta.values()),
            "unexpected client metadata")
    if role is not None:
        require(not body["tools"] and len(body["input"])==2,"foreign role context or tools")
        for obj,who,source in zip(body["input"],("developer","user"),role,strict=True):
            require(obj["type"]=="message" and obj["role"]==who and
                    obj["content"]==[dict(type="input_text",text=source)],
                    "role input differs from frozen authorized pair")
        return
    from .agent_provider import INSTRUCTION,verify_tools
    from .native_context import is_compact
    if not is_compact(body):
        court=[t for t in body["tools"] if t.get("name")=="mcp__court"]
        verify_tools(court)
        require(all(t in court or t["type"]=="function" and t["name"] in PASSIVE
                    for t in body["tools"]),"foreign client tools")
    for item in body["input"]:
        if item.get("role")=="developer":
            require(item.get("content")==[dict(type="input_text",text=INSTRUCTION)],
                    "unapproved developer context")
        if item.get("role")=="user":
            for part in item.get("content",[]):
                require(not part.get("text","").startswith("<environment_context>"),"unapproved OS context")

@dataclass(repr=False)
class Frame:
    head: bytes
    raw: bytes
    stream: bytes | None = None

    def inspect(self,route,kind,texts=None):
        b=loads(self.raw)
        validate(b,route,role=texts)
        require(0<len(self.head)<=65536 and self.head.endswith(b"\r\n\r\n") and
                b"\r\n\r\n" not in self.head[:-4],"invalid client framing")
        names=[s.partition(b":")[0].lower() for s in self.head[:-4].split(b"\r\n")]
        require(len(set(names))==len(names) and
                {b"content-type",b"content-length",b"user-agent",b"originator",b"host"}<=set(names)
                and not {b"authorization",b"proxy-authorization",b"transfer-encoding",b"cookie",
                         b"connection",b"upgrade",b"expect",b"forwarded"}&set(names)
                and all(k and k.replace(b"-",b"").isalnum() for k in names),"invalid client headers")
        profile=capacity(route,kind,self.raw,"official_client",(self.raw.decode(), ""))
        return b,profile

def from_sse(data):
    """Use the service's final event or its own completed items when output is elided."""
    final=None
    pieces={}
    try:
        frames=data.decode("utf-8").replace("\r\n","\n").split("\n\n")
        for frame in frames:
            rows=[row[5:].lstrip(" ") for row in frame.splitlines() if row.startswith("data:")]
            if not rows or rows==["[DONE]"]:continue
            item=loads("\n".join(rows))
            ty=item["type"]
            require(final is None,"extra reply after terminal event")
            if ty=="response.output_item.done":
                idx=item["output_index"]
                require(type(idx) is int and idx>=0 and idx not in pieces,"duplicate service item")
                pieces[idx]=item["item"]
            if ty in ("response.completed","response.incomplete","response.failed"):
                final=item["response"]
                require(final["status"]==ty.split(".")[-1],"contradictory service status")
            if ty=="error":
                raise WireIssue("official_stream_error",uncertain=True,body=data)
        require(final and final["id"] and final["model"],"unconfirmed service execution")
        if pieces:
            require(set(pieces)==set(range(len(pieces))),"missing service item")
            ordered=[pieces[i] for i in range(len(pieces))]
            if not final.get("output"):
                final=dict(final,output=ordered)
            else:
                require(ordered==final["output"],"conflicting copies of provider output")
        return canonical(final).encode()
    except (ValueError,KeyError,IndexError,TypeError,AttributeError,RecursionError):
        raise WireIssue("unconfirmed_official_stream",uncertain=True,body=data) from None

def role_capacity(route,measure,kind):
    # This reports a forecast for comparison. Only Frame.inspect sees the real
    # serialized request and enforces its provider byte ceiling before transmission.
    from .capacity import allowance,enforce
    return enforce(allowance(route,measure["wire_bytes"]+8192,measure["input_tokens"]+8192,
                             measure["method"],measure["framing_tokens"]),"native_role",
                   kind=kind,wire=False)

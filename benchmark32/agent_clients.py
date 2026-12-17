"""The client plug-in seam. Adding a host never touches courtroom code or a scoring contract."""
from __future__ import annotations
import abc
import sys
from pathlib import Path
from courtkit.util import require,digest,file_sha
from .mcp_server import CONTRACT
from .models import Stop
from . import LIVE

class Adapter(abc.ABC):
    # A host must run its own actual client. The runtime cannot issue MCP
    # tools for it and never passes a courtroom filesystem or API credential.
    @classmethod
    @abc.abstractmethod
    def freeze(cls,config,backend,kind):
        """Return a public, JSON-compatible, immutable client description."""
    @classmethod
    @abc.abstractmethod
    def open(cls,profile,gateway,route):
        """Build a credential-free client and a supervised provider boundary."""

    @classmethod
    @abc.abstractmethod
    def evidence(cls):
        """Provider-specific counters, tool provenance and receipt validation."""

    def interrupt_for_test(self):
        raise Stop("client_interruption_probe_unavailable")

    @abc.abstractmethod
    def turn(self,window):
        """Open one scoped turn. Return observable client events."""
    @abc.abstractmethod
    def close(self):
        """Release only this hearing's processes and listeners."""

def registered():
    from .agent_codex import Codex
    return {"codex":Codex}

def adapter(key):
    available=registered()
    if key not in available:
        raise Stop("native_client_not_validated")
    cls=available[key]
    require(issubclass(cls,Adapter),"invalid host adapter")
    return cls

def freeze_client(config,backend,kind):
    key=config["client"]
    if kind==LIVE:
        require(backend.get("client_permission") is not None,"record pending or reviewed client permission")
    details=adapter(key).freeze(config,backend,kind)
    return dict(details,client=key,transport="native-mcp",contract=digest(CONTRACT),
                server=file_sha(Path(__file__).with_name("mcp_server.py")))

def contract():
    return CONTRACT

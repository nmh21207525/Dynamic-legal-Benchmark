"""Shared offline fixtures for the unit tests. No network, model or credential."""
from pathlib import Path
import sys

ROOT=Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0,str(ROOT))

from benchmark32 import LOCAL  # noqa: E402

SECOND=1_000_000_000
T0=1_000*SECOND


class FakeClock:
    """Monotonic and wall time that only move when a test advances them."""
    def __init__(self):
        self.t=T0

    def now(self):
        return self.t

    def wall(self):
        return 1_700_000_000*SECOND+self.t

    def advance(self,seconds):
        self.t+=round(seconds*SECOND)


def lawyer_desc(**extra):
    """A native-MCP defense opportunity in an isolated test plan."""
    return dict(dict(case="004",role="R_DEFENSE",stage="r1_pretrial",operation="round_action",
                     slot="turn/7",run="run-1",kind=LOCAL,transport="native-mcp"),**extra)


def open_clock(desc=None):
    from benchmark32.realtime import DecisionClock
    fake=FakeClock()
    clock=DecisionClock(desc or lawyer_desc(),now=fake.now,wall=fake.wall)
    clock.deliver()
    return clock,fake


def compaction_packet(token):
    """The recorded client request that authorizes one native summary request."""
    from benchmark32.native_memory import COMPACT_REQUEST
    return dict(token=token,context=dict(compaction=True),
                request=dict(tools=[],input=[COMPACT_REQUEST]))

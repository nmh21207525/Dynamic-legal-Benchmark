"""Dynamic Courtroom · joint protocol. Historical A17 execution stays offline."""
from courtkit import CASES as A17

B15 = tuple("005 006 015 016 021 023 025 027 028 033 041 042 051 054 070".split())
BASE = tuple(sorted((*A17,*B15)))
CASES = BASE
GROUPS = {k:("A" if k in A17 else "B") for k in CASES}
if len(A17)!=17 or len(CASES)!=32 or len(B15)!=15 or len(GROUPS)!=len(CASES):
    raise ValueError("duplicate or missing case in the author-confirmed roster")
EARLY = ("003", "004")
FIXED = ("005", "006")
HISTORY = ("021", "023", "025", "027", "028", "033")
JURY = ("050", "051", "054", "056", "057", "058")
TWELVE = ("038", "041", "042", "069", "070")
LAWYERS = GRADERS = ("GPT", "Seed")
# Timing track. "liveness-600s" is the main experiment: a loose per-opportunity
# liveness timeout, so service latency does not become a forfeit. "stress-30s"
# keeps the former 30-second decision limit as a separate realtime stress test.
# Changing it changes PROTOCOL and realtime.POLICY and needs its own LOCK.json.
TIMING = "liveness-600s"
PROTOCOL = "dynamic.court.hybrid.32.native3."+TIMING
LOCAL = "DYNAMIC_COURT_32_ISOLATED_TEST"
LIVE = "DYNAMIC_COURT_32_AUTHORIZED_LIVE"
COST_MODE = "statistics-only-v1"

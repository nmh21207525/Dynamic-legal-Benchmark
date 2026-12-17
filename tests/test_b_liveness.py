"""B: the main experiment uses a loose liveness timeout instead of a 30 s forfeit (problem 2)."""
import json
import os
import subprocess
import sys
import unittest

from _support import LOCAL,ROOT,SECOND,open_clock

from benchmark32 import PROTOCOL,TIMING
from benchmark32.realtime import Expired,LIMITS,PROFILES,VERSION,verify_time


class LivenessTimeout(unittest.TestCase):
    def test_35_second_answer_stays_open(self):
        # A model exchange of 35 s used to expire a 30 s interaction window.
        clock,fake=open_clock()
        self.assertEqual(clock.kind,"interaction")
        clock.begin_api()
        fake.advance(35)
        clock.finish_api({})
        snap=clock.snapshot()
        self.assertEqual(snap["state"],"open")
        self.assertEqual(snap["charged_ns"],35*SECOND)
        verify_time(clock.desc,snap,LOCAL,"open")

    def test_liveness_timeout_still_expires(self):
        clock,fake=open_clock()
        clock.begin_api()
        fake.advance(LIMITS["interaction"]+1)
        with self.assertRaises(Expired):
            clock.finish_api({})
        verify_time(clock.desc,clock.snapshot(),LOCAL,"timeout")

    def test_rt_advance_drill_path_still_times_out(self):
        # --fault rt-advance sets progress=ns+1 on the isolated route.
        clock,fake=open_clock()
        clock.progress=clock.ns+1
        clock.begin_api()
        fake.advance(1)
        with self.assertRaises(Expired):
            clock.finish_api({})

    def test_document_lock_after_30_seconds_is_verifiable(self):
        clock,fake=open_clock()
        fake.advance(45)
        clock.lock_document("submit_brief")
        snap=clock.snapshot()
        self.assertEqual(snap["selection_ns"],45*SECOND)
        self.assertEqual(snap["limit_ns"],(45+LIMITS["written"])*SECOND)
        verify_time(clock.desc,snap,LOCAL,"open")

    def test_main_profile_and_names(self):
        self.assertEqual(TIMING,"liveness-600s")
        self.assertEqual(LIMITS["interaction"],600)
        self.assertTrue(all(v>=LIMITS["interaction"] for v in LIMITS.values()))
        self.assertTrue(PROTOCOL.endswith(".liveness-600s"))
        self.assertNotIn("30",VERSION)
        # The 30-second track is kept as a named stress-test setting.
        self.assertEqual(PROFILES["stress-30s"]["limits"]["interaction"],30)

    def test_counsel_sees_the_configured_limit(self):
        from benchmark32.agent_api import public
        from benchmark32.agent_provider import INSTRUCTION
        from benchmark32.mcp_server import TOOLS
        job=dict(role="R_DEFENSE",stage="r1_pretrial",tag="round_action",instructions="",
                 schema=dict(properties=dict(action=dict(enum=["submit_brief","object"]))),context={})
        packet=public(job)
        self.assertEqual(packet["decision_seconds"],LIMITS["interaction"])
        self.assertEqual(packet["document_seconds"],{"submit_brief":LIMITS["written"]})
        self.assertNotIn("30 seconds",INSTRUCTION)
        self.assertIn("decision_seconds",INSTRUCTION)
        self.assertFalse(any("30 seconds" in t["description"] for t in TOOLS))

    def test_stress_profile_switch(self):
        # Selecting the stress track at import restores the former limits under
        # a new version. Run in a child so this process keeps the main track.
        code=("import json,benchmark32;benchmark32.TIMING='stress-30s';"
              "from benchmark32 import realtime as r;"
              "print(json.dumps([r.VERSION,r.LIMITS]))")
        env=dict(os.environ,PYTHONDONTWRITEBYTECODE="1")
        out=subprocess.run([sys.executable,"-c",code],cwd=ROOT,env=env,check=True,
                           capture_output=True,text=True,timeout=60).stdout
        version,limits=json.loads(out)
        self.assertEqual(version,"realtime-30s-effective-v3")
        self.assertEqual(limits,{"interaction":30,"written":180,"closing_document":300,"assessment":600})


if __name__=="__main__":
    unittest.main()

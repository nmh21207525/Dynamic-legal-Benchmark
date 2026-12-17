"""A: a completed native compaction is never rejected after the fact (problem 3)."""
import unittest

from _support import LOCAL,SECOND,open_clock,compaction_packet

from benchmark32.models import Stop
from benchmark32.realtime import verify_time,MAINTENANCE_INFLIGHT,POLICY

OBSERVED=62_710_954_500  # the 004 compaction in docs/02-compression.md


class CompletedCompaction(unittest.TestCase):
    def test_resume_records_62_71_seconds(self):
        # The fake-clock reproduction from ANALYSIS section 7-A.
        clock,fake=open_clock()
        t0=fake.now()
        clock.hold=("compression",t0,"native_compression/x")
        fake.t=t0+OBSERVED
        clock._resume(fake.now())
        snap=clock.snapshot()
        self.assertEqual(snap["state"],"open")
        self.assertEqual(snap["compression_ns"],OBSERVED)
        self.assertEqual(snap["charged_ns"],0)

    def test_finish_api_accepts_and_verifies(self):
        # The same interval through the request path, so the transfer record
        # binds the maintenance interval and verify_time can check it.
        clock,fake=open_clock()
        clock.requests.append(compaction_packet("x"))
        clock.begin_api(compression_token="x")
        fake.t+=OBSERVED
        clock.finish_api({})
        snap=clock.snapshot()
        self.assertEqual(snap["state"],"open")
        self.assertEqual(snap["compression_ns"],OBSERVED)
        self.assertEqual(snap["charged_ns"],0)
        verify_time(clock.desc,snap,LOCAL,"open")
        # native_gateway.committed() verifies the clock again after submission.
        clock.submit()
        verify_time(clock.desc,clock.snapshot(),LOCAL,"submitted")

    def test_second_compaction_after_cumulative_60s(self):
        clock,fake=open_clock()
        for token in ("x","y"):
            clock.requests.append(compaction_packet(token))
            clock.begin_api(compression_token=token)
            fake.advance(70)
            clock.finish_api({})
        snap=clock.snapshot()
        self.assertEqual(snap["compression_ns"],140*SECOND)
        verify_time(clock.desc,snap,LOCAL,"open")

    def test_inflight_liveness_bound_still_aborts(self):
        # Only a request that is still running can be abandoned.
        clock,fake=open_clock()
        clock.requests.append(compaction_packet("x"))
        clock.begin_api(compression_token="x")
        fake.advance(MAINTENANCE_INFLIGHT-1)
        clock.check()
        fake.advance(2)
        with self.assertRaises(Stop) as stop:
            clock.check()
        self.assertEqual(stop.exception.cause,"native_compression_timeout")

    def test_policy_records_instead_of_sealing(self):
        maintenance=POLICY["native_maintenance"]
        self.assertIsNone(maintenance["cumulative_s"])
        self.assertEqual(maintenance["repeated_stall"],"record")
        self.assertEqual(maintenance["inflight_s"],MAINTENANCE_INFLIGHT)

    def test_technical_cap_unchanged(self):
        clock,fake=open_clock()
        t0=fake.now()
        clock.hold=("technical",t0,"backoff")
        fake.advance(61)
        with self.assertRaises(Stop) as stop:
            clock._resume(fake.now())
        self.assertEqual(stop.exception.cause,"technical_window_exhausted")


if __name__=="__main__":
    unittest.main()

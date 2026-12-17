"""Process-local timing for the complete coordinator cycle, in seconds.

The initial wall anchor makes records interpretable as epoch-like values.
All differences *within* one process, including socket and worker durations,
depend solely on the monotonic clock. Across restarts the real time reference
is sampled again. Do not stitch separate passes into one latency interval.
"""
import time


_MONO = time.monotonic_ns()
_EPOCH = time.time_ns()


def now():
    return (_EPOCH + time.monotonic_ns() - _MONO) / 1_000_000_000


def evidence():
    return dict(clock="monotonic_ns", monotonic_origin_ns=_MONO, epoch_anchor_ns=_EPOCH,
                scope="one coordinator process", observed_wall_minus_projected_s=time.time() - now())

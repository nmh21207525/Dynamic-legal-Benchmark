"""Reduce rollback copies for one audited action in the registered seat engines.

During acknowledge_argument the existing court only appends to events and
receipt_history, replaces the target/recipient cell, and changes the chain head.
The original permission, input hash, acceptance, journal and rollback code run.
All other state is deep-copied by the original function. No court data is shared
between processes or retained here when that one operation returns.
"""
from . import EIGHT
from .util import require,file_sha

JOINT_SEATS = frozenset(("051","054"))


class _AppendLog(list):
    def __deepcopy__(self,memo):
        return list(self)


class _Slots(dict):
    def __deepcopy__(self,memo):
        return {key:dict(row) for key,row in self.items()}


def install(case,court):
    require(case in EIGHT|JOINT_SEATS and not hasattr(court,"_a17_seat_copies"),"wrong or repeated court adapter")
    if case in JOINT_SEATS:
        # Both editions use the exact reviewed transaction and acknowledgement code of 050.
        from engine.case032 import primitives
        from engine.case_service_v1 import court as shared
        require(file_sha(primitives.__file__)=="b31f6692b62ee6bb3652beb9a1c764c841aee5efbb8619eb4ec34821f83503b6"
                and file_sha(shared.__file__)=="7472c1a3f686dd3905841ed195a9ed8793d1a24263f2314180f393a1de432966",
                "unreviewed receipt implementation")
    require(type(court).__module__.startswith("engine.case"+case+".")
            and court.act.__func__.__module__=="engine.case032.primitives","unknown seat implementation")
    original=court.act
    stats={"accepted":0,"refused":0}
    def apply(session,action,*args,**kwargs):
        if not isinstance(action,dict) or action.get("action")!="acknowledge_argument":
            return original(session,action,*args,**kwargs)
        current=court.s
        require(type(current["events"]) is list and type(current["receipt_history"]) is list
                and type(current["receipts"]) is dict,"state not ready for isolated seat adoption")
        # Plain serializable values are restored even on an exception. The native
        # rollback replaces court.s if an exception occurs after its save point.
        logs,history,receipts=current["events"],current["receipt_history"],current["receipts"]
        current.update(events=_AppendLog(logs),receipt_history=_AppendLog(history),receipts=_Slots({key:dict(row) for key,row in receipts.items()}))
        try:
            success=original(session,action,*args,**kwargs)
        except BaseException:
            stats["refused"]+=1
            raise
        else:
            stats["accepted"]+=1
            return success
        finally:
            if court.s is current:
                logs[:]=current["events"]
                history[:]=current["receipt_history"]
                receipts.update(current["receipts"])
            current.update(events=logs,receipt_history=history,receipts=receipts)
    court.act=apply
    court._a17_seat_copies=stats
    return stats

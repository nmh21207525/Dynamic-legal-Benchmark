"""New per-case registration inferred from review modules and Continuation.json."""
from . import REVISION
from .. import OVERLAY
from ..util import require


def registration(case, extension_sha256, hashes, policy):
    require(case in OVERLAY and policy.get("applied") is True and policy.get("prior_maximum")==30 and
            "new_maximum" in policy and policy["new_maximum"] is None and
            policy.get("termination")=="native_lawyer_yield_turn" and policy["original_action_validation"] is True,
            "unverified continuation contract")
    mod="engine.case"+case
    engine={"034":"LibelEngine","036":"EndorsementEngine"}[case]
    return dict(kind="source_scoped_v1",folder="cases/"+case,aliases=[case],rounds=5,
                extension="source_reference/case_extension.json",extension_sha256=extension_sha256,
                engine=mod+".engine:"+engine,score_item=mod+".scoring:score_item",
                applicable=mod+".scoring:case_applicable",completion=mod+".scoring:completion_if_terminated",
                normal_completion=mod+".scoring:normal_completion",adapter_code_sha256=hashes,
                procedure_note="Use the reviewed five-stage-round schedule and native completion checks.",
                terminal_motion_policy="No alternate completion is returned by completion_if_terminated.",
                offline_overlay=REVISION,lawyer_policy=policy["protocol"])


def yield_contract(text):
    """Apply just the documented single-turn change to the matching reviewed implementation."""
    bound="        for _ in range(30):"
    end="        raise RuntimeError('Candidate turn exceeded its action bound; no invented completion.')"
    require(text.count(bound)==1 and text.count(end)==1 and "reply['action']=='yield_turn'" in text,
            "unrecognized baseline lawyer contract")
    return text.replace(bound,"        while True:  # a17.overlay.offline.v1, Continuation.json lawyer_policy").replace(end,"")

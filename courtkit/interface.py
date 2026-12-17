"""Contract checks for reviewed builder implementations. No dynamic plug-in loading."""
from .projection import Builder,Identity,View,VERSION,screen,DEF
from .util import digest,require


def construct(builder:Builder,identity:Identity,packet:dict,public:dict,feedback:dict|None=None)->View:
    """The caller has already selected a role-specific source; never pass the author state."""
    original=digest(packet)
    view=builder.build(identity,packet,public,feedback)
    require(isinstance(view,View) and view.identity==identity and view.version==VERSION and identity.role==DEF,
            "view implementation or identity not registered")
    require(view.before_sha256==original==digest(packet),"mutated or unrelated source")
    data=view.unpack()
    require(isinstance(data,dict) and screen(data)==data,"author-only fields in prepared view")
    role=data.get("view",data)
    stage=role.get("stage",role.get("stage_id",identity.stage))
    if isinstance(stage,dict):
        stage=stage["stage_id"]
    require(stage==identity.stage and role.get("role",DEF) in {DEF,"DEFENSE","Railroad Counsel"},"role origin drift")
    allowed=role.get("allowed_actions",[])
    require(not set(view.removed).intersection(allowed),"unexecutable option retained")
    for name,values in role.get("legal_targets",{}).items():
        require(name in allowed and values and set(view.targets[name])==set(values),"target list drift")
    require(all(e in allowed or e=="yield_turn" for e in view.exits),"exit not bound")
    if feedback:
        require(feedback.get("actor")==DEF and data.get("last_private_result",{}).get("text")==feedback["text"],
                "lost owner feedback")
    return view

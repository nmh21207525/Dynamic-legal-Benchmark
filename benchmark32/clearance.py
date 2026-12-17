"""Separate authority to run a specific edition from installation and local testing."""
from __future__ import annotations
import re
import time
from courtkit.util import read,require,digest
from . import LIVE,LOCAL

REVIEW_VERSIONS={
    "031":"00d47f5a21ef4af66c1974e578db1860ecf5484e368b67d52662b7eb6e84a924",
    "043":"b198b8d73fc6c92010fd72ed0b2d06065cb5194d99d49ac907f6bc2fe1919f24",
    "051":"abe5eaebe4a6f2dbf23de0e1f12b8fda954b066c5c95d5497bb70c6716edb4a2",
    "054":"54b8e79d4f67105b90ad8e64e29fd14442a4af044978cca3805a4fa67a925486",
    "063":"00aaf1c696011d2851270a1f8c085a86d00c9c71b212261211e7339e08940553",
}

SCOPE="external_model_api"
DENIAL="Separate evidence of authority to transfer the reviewed derivative is required."


def check_installed(where,versions):
    """Cross-check lineage against the locked derivative. An unknown derivative fails closed."""
    for c,pin in versions.items():
        row=read(where/c/"INPUT.json")
        require(digest(row)==pin,"changed input before planning")
        if c in REVIEW_VERSIONS or "review_parent" in row or pin in REVIEW_VERSIONS.values():
            require(REVIEW_VERSIONS.get(c)==pin and row["case"]==c and
                    row["review_parent"]["release"]=="DC35-d4edd1700b825ac5",DENIAL)


def requirements(plan):
    return {c:dict(version=v,scope=SCOPE,review_required=True,
                    materials=True,project=True,independent_deidentification=(c=="043"))
            for c,v in plan["inputs"].items() if c in REVIEW_VERSIONS}


def check_record(c,version,permission,expected):
    """Check a pre-existing authorization record. Never grant rights by screening or by file name."""
    evidence=permission.get("material_clearance")
    require(version==expected and permission.get("external_transfer") is True and
            permission.get("version")==version and type(evidence) is dict and
            set(evidence)=={"scope","case","edition","source_rights_verified","project_approved",
                             "evidence_sha256","reference"} and
            evidence["scope"]==SCOPE and evidence["case"]==c and evidence["edition"]==version and
            evidence["source_rights_verified"] is True and evidence["project_approved"] is True and
            type(evidence["reference"]) is str and 8<=len(evidence["reference"].strip())<=200 and
            type(evidence["evidence_sha256"]) is str and
            re.fullmatch(r"[a-f0-9]{64}",evidence["evidence_sha256"]) and
            len(set(evidence["evidence_sha256"]))>1,DENIAL)
    if c=="043":
        require(permission.get("deidentification_verified") is True and
                permission.get("deidentified_packet")==version and
                permission.get("reidentification_reviewed") is True,"043 independent residual-risk review required")
    return version


def gate(routes,plan,c):
    """A native worker has no provider credentials. Only the authorized coordinator can dispatch."""
    if plan["kind"]==LOCAL:
        require(routes.kind==LOCAL,"wrong isolated mode")
        return
    require(routes.kind==LIVE and routes.plan_hash==digest(plan) and routes.expires>time.time(),
            "authorization missing, expired or bound elsewhere")
    if c in REVIEW_VERSIONS:
        require(routes.cleared_inputs.get(c)==plan["inputs"][c]==REVIEW_VERSIONS[c],DENIAL)


def native_scope(c,run,record,kind):
    if kind==LIVE and ("review_parent" in record or c in REVIEW_VERSIONS):
        version=digest(record)
        require(REVIEW_VERSIONS.get(c)==version and "review_parent" in record,DENIAL)
        return dict(case=c,run=run,version=version,scope=SCOPE)
    return None

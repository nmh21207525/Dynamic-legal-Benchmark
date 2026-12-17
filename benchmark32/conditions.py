"""Distinguish the native disposition from execution failures. No scoring policy here."""
from __future__ import annotations

import errno
from pathlib import Path
import shutil
import sqlite3

from courtkit.util import require
from .models import Stop


EXTERNAL = frozenset(("provider_client_permission_pending","provider_effort_mismatch","duplicate_service_receipt","authorization_expired","billing_blocked","rate_limited",
                      "service_refusal","unapproved_response_model","certificate_rejected",
                      "provider_input_limit","provider_output_limit",
                      "provider_request_too_large","provider_context_limit"))
DISK_ERRNOS = {errno.ENOSPC,getattr(errno,"EDQUOT",errno.ENOSPC)}


def code_for(error):
    if isinstance(error,Stop):
        return error.cause
    if ((isinstance(error,OSError) and error.errno in DISK_ERRNOS) or
        (isinstance(error,sqlite3.Error) and getattr(error,"sqlite_errorcode",None)==sqlite3.SQLITE_FULL)):
        return "disk_full"
    return type(error).__name__


def failure_kind(code):
    if code in EXTERNAL or code.startswith(("unknown_execution_","missing_or_invalid_credential_","http_4")):
        return "external_block"
    return "environment_failure"


def outcome(terminal,issue=None):
    # A later error publishing grades or an archive must never replace the verdict.
    native=terminal["terminal"]["status"] if terminal else None
    require(native in (None,"completed","agent_failure"),"unrecognized native disposition")
    failure=failure_kind(issue["code"]) if issue else None
    return {"outcome":failure or native,"hearing_outcome":native,
            "failed_step":issue.get("step") if issue else None}


def disk_check(path,needed=0):
    # Keep space for a rollback journal and a diagnostic checkpoint. A failure is
    # resumable, and never acknowledges an action before the ledger commits.
    if shutil.disk_usage(Path(path)).free<16*1024**2+needed:
        raise Stop("disk_reserve_low")

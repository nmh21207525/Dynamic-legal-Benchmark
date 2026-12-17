"""Non-content diagnostic vocabulary shared with the independent, signed 004 broker."""
from __future__ import annotations
import errno
import socket
import ssl
import subprocess

PREPARE=frozenset(("proxy_spawn","proxy_boot","proxy_exit","proxy_connect","proxy_request","proxy_receive",
                 "dns","tcp","tls_context","tls_handshake","route_capacity","host_capacity","ipc_receive",
                 "ipc_handoff","client_start","client_channel","storage","policy","intent_check"))
AFTER=frozenset(("reply_ready","wait_go","write_intent","tls_write","http_headers","http_body","proxy_return",
                 "client_return","commit_receipt","response_end"))
TEMP=frozenset(("timeout","dns_temporary","connection_reset","connection_aborted","broken_pipe","tls_eof",
                "early_eof","unreachable","temporarily_unavailable","connection_refused","proxy_interrupted"))
SEVERE=frozenset(("certificate","tls_policy","permission","resources","policy_rejected","invalid_frame",
                  "unsupported_host","dns_permanent","proxy_invalid","unclassified"))
ALL=TEMP|SEVERE|{"proxy_exited","broken_ipc","deadline","stopped","incomplete_response","protocol_error"}
# The broker's own integrity checks. A failure there is never retried.
INTEGRITY=frozenset(("policy","intent_check","storage"))
TERMINAL={"certificate":"certificate_rejected","tls_policy":"tls_setup_rejected",
          "dns_permanent":"dns_resolution_failed","proxy_exited":"official_proxy_exited",
          "permission":"transport_permission_denied","resources":"transport_resources_exhausted",
          "policy_rejected":"transport_policy_rejected","invalid_frame":"transport_frame_rejected",
          "deadline":"capacity_timeout","stopped":"cancelled_before_send"}
BEFORE_CODES=frozenset(TERMINAL.values())|{"transport_preparation_failed","unconfirmed_channel_setup"}
ERR={errno.ECONNRESET:"connection_reset",errno.ECONNABORTED:"connection_aborted",
     errno.EPIPE:"broken_pipe",errno.ETIMEDOUT:"timeout",errno.EAGAIN:"temporarily_unavailable",
     errno.ECONNREFUSED:"connection_refused",errno.EINTR:"temporarily_unavailable",
     errno.ENETUNREACH:"unreachable",errno.EHOSTUNREACH:"unreachable",errno.ENETDOWN:"unreachable",
     errno.ENOSPC:"resources",errno.EMFILE:"resources",errno.ENFILE:"resources",errno.ENOMEM:"resources",
     errno.EACCES:"permission",errno.EPERM:"permission"}
STEPS=("case","route","stage","reason","exception","system_errno","system_code","tls_alert","verify_code",
       "process_exit","attempt","delivery","elapsed_ns","retryable","attempt_id")
TYPES=(ssl.SSLCertVerificationError,ssl.SSLEOFError,ssl.SSLError,socket.gaierror,ConnectionResetError,
       ConnectionRefusedError,ConnectionAbortedError,BrokenPipeError,TimeoutError,PermissionError,
       subprocess.TimeoutExpired,subprocess.CalledProcessError,EOFError,OSError,ValueError)
TLS_ALERTS=frozenset(("CERTIFICATE_VERIFY_FAILED","WRONG_VERSION_NUMBER","TLSV1_ALERT_PROTOCOL_VERSION",
            "SSLV3_ALERT_HANDSHAKE_FAILURE","TLSV1_ALERT_INTERNAL_ERROR","UNEXPECTED_EOF_WHILE_READING",
            "UNSUPPORTED_PROTOCOL","TLSV1_UNRECOGNIZED_NAME","NO_SHARED_CIPHER","TLSV1_ALERT_DECODE_ERROR"))
NAMES={getattr(socket,k):k for k in dir(socket) if k.startswith("EAI_") and isinstance(getattr(socket,k),int)}
SSL_NAMES={getattr(ssl,k):k for k in dir(ssl) if k.startswith("SSL_ERROR_") and isinstance(getattr(ssl,k),int)}

class ProxyExit(Exception):
    def __init__(self,exitcode):
        self.exitcode=exitcode
        super().__init__("proxy_exit")

def fields(error):
    # Only class names from this fixed list, validated integers and enumerated
    # platform symbols are serializable. Never capture text, request IDs or URLs.
    typ=next((t.__name__ for t in TYPES if isinstance(error,t)),"Other")
    num=getattr(error,"errno",None)
    if not isinstance(num,int) or isinstance(num,bool) or abs(num)>65535:num=None
    if num is not None:num=int(num)
    symbol=errno.errorcode.get(num)
    reason=ERR.get(num,"unclassified")
    alert=verify=exitcode=None
    if isinstance(error,ProxyExit):
        typ="ProxyExit"
        exitcode=error.exitcode
        if type(exitcode) is not int or abs(exitcode)>65535:exitcode=None
        reason="proxy_interrupted" if exitcode in (-1,-9,-15) else "proxy_exited"
    elif isinstance(error,ssl.SSLError):
        symbol=SSL_NAMES.get(num)
        key=getattr(error,"reason",None)
        if key in TLS_ALERTS:alert=key
        if isinstance(error,ssl.SSLCertVerificationError):
            reason="certificate"
            val=getattr(error,"verify_code",None)
            if type(val) is int and 0<=val<=65535:verify=val
        elif isinstance(error,ssl.SSLEOFError) or key=="UNEXPECTED_EOF_WHILE_READING":reason="tls_eof"
        else:reason="tls_policy"
    elif isinstance(error,socket.gaierror):
        reason="dns_temporary" if num==socket.EAI_AGAIN else "dns_permanent"
        symbol=NAMES.get(num)
    elif isinstance(error,(TimeoutError,subprocess.TimeoutExpired)):reason="timeout"
    elif isinstance(error,EOFError):reason="early_eof"
    elif isinstance(error,PermissionError):reason="permission"
    elif isinstance(error,ConnectionResetError):reason="connection_reset"
    elif isinstance(error,ConnectionRefusedError):reason="connection_refused"
    elif isinstance(error,ConnectionAbortedError):reason="connection_aborted"
    elif isinstance(error,BrokenPipeError):reason="broken_pipe"
    elif isinstance(error,ValueError):reason="invalid_frame"
    return dict(exception=typ,reason=reason,system_errno=num,system_code=symbol,
                tls_alert=alert,verify_code=verify,process_exit=exitcode)

def eligible(stage,reason):
    # Nothing has been written upstream in a preparation stage, so a retry can
    # never duplicate a request. The reason is evidence for the log only; a
    # local capacity wait ("deadline") or an unmapped errno is not fatal.
    return stage in PREPARE and stage not in INTEGRITY and reason!="stopped"

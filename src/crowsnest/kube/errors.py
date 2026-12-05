"""Map exceptions from kubeconfig loading and HTTP calls to scan statuses."""

from __future__ import annotations

import socket
import ssl

import urllib3.exceptions as u3
from kubernetes.client.exceptions import ApiException
from kubernetes.config.config_exception import ConfigException

from crowsnest.model import ClusterStatus, ResourceStatus


def _root_cause(exc: BaseException) -> BaseException:
    """Unwrap urllib3's MaxRetryError and friends to the underlying error."""
    seen = set()
    while id(exc) not in seen:
        seen.add(id(exc))
        nxt = getattr(exc, "reason", None)
        if isinstance(nxt, BaseException):
            exc = nxt
            continue
        if exc.__cause__ is not None:
            exc = exc.__cause__
            continue
        break
    return exc


def describe(exc: BaseException) -> str:
    cause = _root_cause(exc)
    if isinstance(cause, ApiException):
        reason = " ".join((cause.reason or "").split())  # flatten multi-line reasons
        return reason if cause.status == 0 else f"HTTP {cause.status} {reason}".strip()
    text = str(cause) or type(cause).__name__
    # urllib3 messages embed object reprs; keep the human part.
    if ": " in text and text.startswith("<"):
        text = text.split(": ", 1)[1]
    return text


def classify_cluster_error(exc: BaseException) -> tuple[ClusterStatus, str]:
    cause = _root_cause(exc)
    match cause:
        case ConfigException() | FileNotFoundError() | PermissionError() | KeyError():
            status = ClusterStatus.CONFIG_ERROR
        # The client wraps urllib3 SSLErrors as ApiException(status=0, reason="SSLError\n...")
        case ApiException(status=0) if "timed out" in str(cause.reason):
            status = ClusterStatus.TIMEOUT
        case ApiException(status=0) if str(cause.reason).startswith("SSLError"):
            status = ClusterStatus.TLS_ERROR
        case ApiException(status=401 | 403):
            status = ClusterStatus.AUTH_ERROR
        case ApiException():
            status = ClusterStatus.ERROR
        # NewConnectionError subclasses ConnectTimeoutError, so it must come first.
        case u3.NewConnectionError() | ConnectionRefusedError() | socket.gaierror():
            status = ClusterStatus.UNREACHABLE
        case u3.SSLError() | ssl.SSLError():
            status = ClusterStatus.TLS_ERROR
        case u3.TimeoutError() | TimeoutError():
            status = ClusterStatus.TIMEOUT
        case u3.ProtocolError() | ConnectionError() | OSError():
            status = ClusterStatus.UNREACHABLE
        case _:
            status = ClusterStatus.ERROR
    return status, describe(exc)


def classify_resource_error(exc: BaseException) -> tuple[ResourceStatus, str]:
    cause = _root_cause(exc)
    if isinstance(cause, ApiException):
        if cause.status in (401, 403):
            return ResourceStatus.FORBIDDEN, describe(exc)
        if cause.status == 404:
            return ResourceStatus.NOT_INSTALLED, describe(exc)
    return ResourceStatus.ERROR, describe(exc)

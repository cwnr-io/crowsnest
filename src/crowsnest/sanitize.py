"""Strip noise and sensitive data from objects before they leave the collector.

This runs at the edge (in the collector), so secret material never reaches a sink.
What is kept: structure and keys (you can still see *which* env vars or values
exist). What is dropped: values that commonly carry credentials.
"""

from __future__ import annotations

from typing import Any

LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"
REDACTED = "<redacted>"

# (group, kind) -> paths whose values are redacted. A dict value keeps its keys.
_SENSITIVE: dict[tuple[str, str], tuple[tuple[str, ...], ...]] = {
    ("", "Secret"): (("data",), ("stringData",)),
    ("helm.toolkit.fluxcd.io", "HelmRelease"): (("spec", "values"),),
    ("kustomize.toolkit.fluxcd.io", "Kustomization"): (("spec", "postBuild", "substitute"),),
}


def sanitize(obj: dict[str, Any], group: str, kind: str) -> dict[str, Any]:
    """Return `obj` cleaned in place (and returned for convenience)."""
    meta = obj.get("metadata") or {}
    meta.pop("managedFields", None)
    if annotations := meta.get("annotations"):
        annotations.pop(LAST_APPLIED, None)
        if not annotations:
            meta.pop("annotations")

    for path in _SENSITIVE.get((group, kind), ()):
        _redact_path(obj, path)
    _redact_env(obj.get("spec"))
    return obj


def _redact_path(obj: dict[str, Any], path: tuple[str, ...]) -> None:
    *parents, leaf = path
    for key in parents:
        obj = obj.get(key) if isinstance(obj, dict) else None
        if obj is None:
            return
    if not isinstance(obj, dict) or leaf not in obj:
        return
    value = obj[leaf]
    obj[leaf] = dict.fromkeys(value, REDACTED) if isinstance(value, dict) else REDACTED


def _redact_env(node: Any) -> None:
    """Redact literal `env[].value` anywhere in a spec: pods, workload templates, and
    CRDs embedding pod templates. `valueFrom` references are kept (they are not secret)."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "env" and isinstance(value, list):
                for var in value:
                    if isinstance(var, dict) and "value" in var:
                        var["value"] = REDACTED
            else:
                _redact_env(value)
    elif isinstance(node, list):
        for item in node:
            _redact_env(item)

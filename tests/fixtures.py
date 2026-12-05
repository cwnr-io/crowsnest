"""Small builders for realistic Kubernetes objects."""

from __future__ import annotations

import itertools
from datetime import datetime, timedelta
from typing import Any

from crowsnest.model import UTC

NOW = datetime(2026, 12, 5, 12, 0, 0, tzinfo=UTC)
_uids = itertools.count(1)


def ts(delta: timedelta = timedelta()) -> str:
    return (NOW + delta).isoformat().replace("+00:00", "Z")


def ago(**kw: float) -> str:
    return ts(-timedelta(**kw))


def meta(name: str, namespace: str | None = "default", **extra: Any) -> dict[str, Any]:
    m = {"name": name, "uid": f"uid-{next(_uids)}", "creationTimestamp": ago(days=1), **extra}
    if namespace:
        m["namespace"] = namespace
    return m


def owner(kind: str, obj: dict[str, Any]) -> list[dict[str, Any]]:
    return [{"kind": kind, "name": obj["metadata"]["name"], "uid": obj["metadata"]["uid"],
             "controller": True}]  # fmt: skip


def deployment(name: str, replicas: int = 2, ready: int = 2) -> dict[str, Any]:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": meta(name),
        "spec": {"replicas": replicas,
                 "template": {"spec": {"containers": [{"name": "app", "image": f"ghcr.io/acme/{name}:1.2.3"}]}}},
        "status": {"readyReplicas": ready, "availableReplicas": ready, "updatedReplicas": replicas},
    }  # fmt: skip


def replicaset(deploy: dict[str, Any], hash_: str = "7f9c") -> dict[str, Any]:
    name = f"{deploy['metadata']['name']}-{hash_}"
    return {
        "apiVersion": "apps/v1",
        "kind": "ReplicaSet",
        "metadata": meta(name, ownerReferences=owner("Deployment", deploy),
                         labels={"pod-template-hash": hash_}),
        "spec": deploy["spec"],
    }  # fmt: skip


def pod(
    name: str,
    *,
    rs: dict[str, Any] | None = None,
    node: str = "node-1",
    image: str = "nginx:1.27",
    phase: str = "Running",
    ready: bool = True,
    waiting: str | None = None,
    restarts: int = 0,
    created: str | None = None,
    pvc: str | None = None,
) -> dict[str, Any]:
    labels = {"app": name}
    refs = []
    if rs:
        labels["pod-template-hash"] = rs["metadata"]["labels"]["pod-template-hash"]
        refs = owner("ReplicaSet", rs)
    state = {"waiting": {"reason": waiting, "message": "back-off"}} if waiting else {"running": {}}
    m = meta(name, labels=labels, ownerReferences=refs)
    if created:
        m["creationTimestamp"] = created
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": m,
        "spec": {
            "nodeName": node,
            "containers": [{"name": "app", "image": image,
                            "resources": {"requests": {"cpu": "250m", "memory": "128Mi"},
                                          "limits": {"memory": "256Mi"}}}],
            "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": pvc}}] if pvc else [],
        },
        "status": {
            "phase": phase,
            "qosClass": "Burstable",
            "conditions": [{"type": "Ready", "status": "True" if ready else "False",
                            "lastTransitionTime": ago(hours=1)}],
            "containerStatuses": [] if phase == "Pending" else [{
                "name": "app", "ready": ready, "restartCount": restarts, "state": state,
                "imageID": "docker.io/library/nginx@sha256:abc",
            }],
        },
    }  # fmt: skip


def node(name: str, ready: bool = True, pressure: str | None = None) -> dict[str, Any]:
    conditions = [
        {
            "type": "Ready",
            "status": "True" if ready else "False",
            "lastTransitionTime": ago(days=3),
            "reason": "KubeletReady",
        }
    ]
    if pressure:
        conditions.append({"type": pressure, "status": "True"})
    return {
        "apiVersion": "v1",
        "kind": "Node",
        "metadata": meta(name, namespace=None, labels={
            "node-role.kubernetes.io/worker": "",
            "node.kubernetes.io/instance-type": "m6i.xlarge",
            "topology.kubernetes.io/zone": "eu-west-1a",
            "eks.amazonaws.com/nodegroup": "general",
        }),
        "spec": {"providerID": f"aws:///eu-west-1a/i-{name}"},
        "status": {
            "conditions": conditions,
            "capacity": {"cpu": "4", "memory": "16Gi", "pods": "110"},
            "allocatable": {"cpu": "3920m", "memory": "15Gi", "pods": "110"},
            "addresses": [{"type": "InternalIP", "address": "10.0.0.1"}],
            "nodeInfo": {"kubeletVersion": "v1.31.2", "containerRuntimeVersion": "containerd://1.7.22"},
        },
    }  # fmt: skip


def pvc(name: str, phase: str = "Bound", created: str | None = None) -> dict[str, Any]:
    m = meta(name)
    if created:
        m["creationTimestamp"] = created
    return {
        "apiVersion": "v1",
        "kind": "PersistentVolumeClaim",
        "metadata": m,
        "spec": {"storageClassName": "gp3", "accessModes": ["ReadWriteOnce"],
                 "resources": {"requests": {"storage": "10Gi"}}, "volumeName": f"pv-{name}"},
        "status": {"phase": phase, "capacity": {"storage": "10Gi"} if phase == "Bound" else {}},
    }  # fmt: skip


def kustomization(
    name: str, *, ready: bool = True, suspended: bool = False, last: str | None = None
) -> dict[str, Any]:
    return {
        "apiVersion": "kustomize.toolkit.fluxcd.io/v1",
        "kind": "Kustomization",
        "metadata": meta(name, namespace="flux-system"),
        "spec": {"suspend": suspended, "interval": "10m", "path": f"./apps/{name}",
                 "sourceRef": {"kind": "GitRepository", "name": "flux-system"}},
        "status": {
            "lastAppliedRevision": "main@sha1:abc123",
            "conditions": [{"type": "Ready", "status": "True" if ready else "False",
                            "reason": "ReconciliationSucceeded" if ready else "BuildFailed",
                            "message": "ok" if ready else "kustomize build failed",
                            "lastTransitionTime": last or ago(minutes=10)}],
        },
    }  # fmt: skip


def certificate(
    name: str, *, not_after: str, ready: bool = True, renewal: str | None = None
) -> dict[str, Any]:
    return {
        "apiVersion": "cert-manager.io/v1",
        "kind": "Certificate",
        "metadata": meta(name),
        "spec": {"dnsNames": [f"{name}.example.com"], "secretName": f"{name}-tls",
                 "issuerRef": {"kind": "ClusterIssuer", "name": "letsencrypt"}},
        "status": {"notAfter": not_after, "renewalTime": renewal,
                   "conditions": [{"type": "Ready", "status": "True" if ready else "False",
                                   "lastTransitionTime": ago(days=30)}]},
    }  # fmt: skip

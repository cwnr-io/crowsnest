"""Built-in resource sets. Versions are omitted on purpose: discovery picks the
server's preferred version per cluster, so one config works across clusters running
different releases of Flux, Gateway API or cert-manager."""

from __future__ import annotations

from crowsnest.model import ResourceSpec


def _specs(group: str, *kinds: str) -> list[ResourceSpec]:
    return [ResourceSpec(group=group, kind=k) for k in kinds]


PRESETS: dict[str, list[ResourceSpec]] = {
    "core": [
        *_specs("", "Namespace", "Node", "Pod"),
        *_specs("apps", "Deployment", "StatefulSet", "DaemonSet", "ReplicaSet"),
        *_specs("batch", "Job", "CronJob"),
    ],
    "storage": [
        *_specs("", "PersistentVolume", "PersistentVolumeClaim"),
        *_specs("storage.k8s.io", "StorageClass"),
    ],
    "network": [
        *_specs("", "Service"),
        *_specs("networking.k8s.io", "Ingress", "IngressClass"),
    ],
    "gateway-api": _specs(
        "gateway.networking.k8s.io",
        "GatewayClass",
        "Gateway",
        "HTTPRoute",
        "GRPCRoute",
        "TLSRoute",
        "TCPRoute",
        "ReferenceGrant",
    ),
    "flux": [
        *_specs(
            "source.toolkit.fluxcd.io",
            "GitRepository",
            "HelmRepository",
            "OCIRepository",
            "HelmChart",
            "Bucket",
        ),
        *_specs("kustomize.toolkit.fluxcd.io", "Kustomization"),
        *_specs("helm.toolkit.fluxcd.io", "HelmRelease"),
        *_specs("fluxcd.controlplane.io", "FluxInstance", "ResourceSet"),
    ],
    "cert-manager": _specs(
        "cert-manager.io", "Certificate", "Issuer", "ClusterIssuer", "CertificateRequest"
    ),
}

DEFAULT_PRESETS = ["core", "storage", "network"]

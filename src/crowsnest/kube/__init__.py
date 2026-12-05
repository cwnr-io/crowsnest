"""Kubernetes access: a thin raw-JSON client, API discovery and error classification.

Deliberately minimal (GET + JSON only) so it maps 1:1 onto a future Go agent."""

from crowsnest.kube.client import KubeClient
from crowsnest.kube.discovery import ApiResource, Discovery
from crowsnest.kube.errors import classify_cluster_error, classify_resource_error

__all__ = [
    "ApiResource",
    "Discovery",
    "KubeClient",
    "classify_cluster_error",
    "classify_resource_error",
]

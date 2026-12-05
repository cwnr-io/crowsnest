"""Collector against a fake API server: discovery, pagination, statuses."""

from typing import Any

import pytest
from kubernetes.client.exceptions import ApiException

from crowsnest.collect import collect_resource
from crowsnest.kube import Discovery
from crowsnest.model import ClusterTarget, ResourceSpec, ResourceStatus


class FakeClient:
    """Serves canned discovery documents and paginated lists by path."""

    def __init__(self, routes: dict[str, Any], page_size: int = 2) -> None:
        self.routes = routes
        self.target = ClusterTarget(name="fake", page_size=page_size)
        self.calls: list[tuple[str, dict]] = []

    def get(self, path: str, params: dict | None = None, *, timeout: float | None = None):
        self.calls.append((path, params or {}))
        route = self.routes.get(path)
        if isinstance(route, Exception):
            raise route
        if route is None:
            raise ApiException(status=404, reason="Not Found")
        if isinstance(route, list):  # paginate a list of items
            start = int((params or {}).get("continue") or 0)
            limit = (params or {}).get("limit") or len(route)
            end = start + limit
            return {
                "items": route[start:end],
                "metadata": {"continue": str(end) if end < len(route) else ""},
            }
        return route


def resources(*entries):
    return {
        "resources": [
            {"name": n, "kind": k, "namespaced": ns, "verbs": ["get", "list"]}
            for n, k, ns in entries
        ]
    }


ROUTES = {
    "/api": {"versions": ["v1"]},
    "/apis": {
        "groups": [
            {
                "name": "apps",
                "versions": [{"version": "v1"}],
                "preferredVersion": {"version": "v1"},
            },
            {
                "name": "helm.toolkit.fluxcd.io",
                "versions": [{"version": "v2"}, {"version": "v2beta2"}],
                "preferredVersion": {"version": "v2"},
            },
        ]
    },
    "/api/v1": resources(
        ("pods", "Pod", True), ("pods/log", "Pod", True), ("secrets", "Secret", True)
    ),
    "/apis/apps/v1": resources(("deployments", "Deployment", True)),
    "/apis/helm.toolkit.fluxcd.io/v2": resources(("helmreleases", "HelmRelease", True)),
    "/apis/helm.toolkit.fluxcd.io/v2beta2": resources(("helmreleases", "HelmRelease", True)),
    "/api/v1/pods": [
        {"metadata": {"name": f"p{i}", "uid": f"u{i}", "managedFields": [1]}} for i in range(5)
    ],
    "/apis/helm.toolkit.fluxcd.io/v2/helmreleases": [{"metadata": {"name": "hr", "uid": "h"}}],
    "/apis/helm.toolkit.fluxcd.io/v2beta2/helmreleases": [
        {"metadata": {"name": "old", "uid": "o"}}
    ],
    "/api/v1/secrets": [{"metadata": {"name": "s", "uid": "s"}, "data": {"k": "c2VjcmV0"}}],
    "/apis/apps/v1/deployments": ApiException(status=403, reason="Forbidden"),
}


@pytest.fixture
def client():
    return FakeClient(ROUTES)


def collect(client, **spec):
    return collect_resource(client, Discovery(client), ResourceSpec(**spec))


def test_paginates_sets_kind_and_sanitizes(client):
    res = collect(client, kind="Pod")
    assert res.status is ResourceStatus.OK
    assert res.count == 5
    assert [i["metadata"]["name"] for i in res.items] == [f"p{i}" for i in range(5)]
    assert all(i["kind"] == "Pod" and i["apiVersion"] == "v1" for i in res.items)
    assert all("managedFields" not in i["metadata"] for i in res.items)
    list_calls = [c for c in client.calls if c[0] == "/api/v1/pods"]
    assert len(list_calls) == 3  # 5 items, page size 2


def test_preferred_version_is_used(client):
    res = collect(client, group="helm.toolkit.fluxcd.io", kind="HelmRelease")
    assert (res.version, res.items[0]["metadata"]["name"]) == ("v2", "hr")
    assert res.items[0]["apiVersion"] == "helm.toolkit.fluxcd.io/v2"


def test_pinned_version_is_respected(client):
    res = collect(client, group="helm.toolkit.fluxcd.io", kind="HelmRelease", version="v2beta2")
    assert res.items[0]["metadata"]["name"] == "old"


def test_missing_group_kind_or_version_is_not_installed(client):
    assert (
        collect(client, group="cert-manager.io", kind="Certificate").status
        is ResourceStatus.NOT_INSTALLED
    )
    assert collect(client, group="apps", kind="Nope").status is ResourceStatus.NOT_INSTALLED
    assert (
        collect(client, group="apps", kind="Deployment", version="v1beta1").status
        is ResourceStatus.NOT_INSTALLED
    )


def test_forbidden(client):
    res = collect(client, group="apps", kind="Deployment")
    assert res.status is ResourceStatus.FORBIDDEN
    assert res.error == "HTTP 403 Forbidden"
    assert res.items == []


def test_secret_values_never_leave_the_collector(client):
    res = collect(client, kind="Secret")
    assert res.items[0]["data"] == {"k": "<redacted>"}


def test_subresources_are_not_kinds(client):
    discovery = Discovery(client)
    assert set(discovery.resources("", "v1")) == {"Pod", "Secret"}
    assert discovery.resolve(ResourceSpec(kind="Pod")).plural == "pods"

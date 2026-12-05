"""API discovery: resolve (group, kind[, version]) to a list path, lazily and per cluster."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from crowsnest.kube.client import KubeClient
from crowsnest.model import ResourceSpec


@dataclass(frozen=True, slots=True)
class ApiResource:
    group: str
    version: str
    kind: str
    plural: str
    namespaced: bool
    verbs: frozenset[str]

    @property
    def api_version(self) -> str:
        return f"{self.group}/{self.version}" if self.group else self.version

    @property
    def list_path(self) -> str:
        prefix = f"/apis/{self.group}/{self.version}" if self.group else f"/api/{self.version}"
        return f"{prefix}/{self.plural}"

    @property
    def listable(self) -> bool:
        return "list" in self.verbs


@dataclass(frozen=True, slots=True)
class _Group:
    preferred: str
    versions: tuple[str, ...]


class Discovery:
    def __init__(self, client: KubeClient) -> None:
        self._client = client
        self._groups: dict[str, _Group] | None = None
        self._resources: dict[tuple[str, str], dict[str, ApiResource]] = {}

    def groups(self) -> dict[str, _Group]:
        if self._groups is None:
            core = self._client.get("/api")
            groups = {"": _Group(preferred="v1", versions=tuple(core.get("versions", ["v1"])))}
            for g in self._client.get("/apis").get("groups", []):
                versions = tuple(v["version"] for v in g.get("versions", []))
                preferred = (g.get("preferredVersion") or {}).get("version") or versions[0]
                groups[g["name"]] = _Group(preferred=preferred, versions=versions)
            self._groups = groups
        return self._groups

    def resources(self, group: str, version: str) -> dict[str, ApiResource]:
        """Top-level resources served at group/version, keyed by kind."""
        key = (group, version)
        if key not in self._resources:
            path = f"/apis/{group}/{version}" if group else f"/api/{version}"
            self._resources[key] = {
                r["kind"]: _api_resource(group, version, r)
                for r in self._client.get(path).get("resources", [])
                if "/" not in r["name"]  # skip subresources (pods/log, deployments/scale...)
            }
        return self._resources[key]

    def resolve(self, spec: ResourceSpec) -> ApiResource | None:
        """Find where a kind is served. None means: not served by this cluster.

        Without a pinned version, the group's preferred version is tried first, then
        the other served versions in server order. Kinds are often served only at a
        non-preferred version (e.g. TCPRoute at v1alpha2 while Gateway API prefers v1)."""
        group = self.groups().get(spec.group)
        if group is None:
            return None
        if spec.version:
            candidates = [spec.version] if spec.version in group.versions else []
        else:
            candidates = [group.preferred, *(v for v in group.versions if v != group.preferred)]
        for version in candidates:
            if found := self.resources(spec.group, version).get(spec.kind):
                return found
        return None

    def all_listable(self) -> list[ApiResource]:
        """Every listable kind, once, at the version `resolve` would pick (for
        `discover`). Group versions whose discovery fails (e.g. a broken aggregated
        API) are skipped."""
        out: dict[tuple[str, str], ApiResource] = {}
        for name, group in sorted(self.groups().items()):
            ordered = [group.preferred, *(v for v in group.versions if v != group.preferred)]
            for version in ordered:
                try:
                    served = self.resources(name, version).values()
                except Exception:
                    continue
                for r in served:
                    if r.listable:
                        out.setdefault((name, r.kind), r)
        return list(out.values())


def _api_resource(group: str, version: str, r: dict[str, Any]) -> ApiResource:
    return ApiResource(
        group=group,
        version=version,
        kind=r["kind"],
        plural=r["name"],
        namespaced=bool(r.get("namespaced")),
        verbs=frozenset(r.get("verbs", [])),
    )

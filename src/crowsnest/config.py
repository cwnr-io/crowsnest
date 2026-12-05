"""Scan configuration: which clusters to scan and which resources to collect."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, model_validator

from crowsnest.model import ClusterTarget, ResourceSpec
from crowsnest.presets import DEFAULT_PRESETS, PRESETS
from crowsnest.selector import Selector

_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*(ms|s|m|h)?\s*$")
_UNIT_SECONDS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, None: 1}


def parse_duration(value: object) -> float:
    """Accept seconds as a number, or strings such as '500ms', '15s', '2m', '1h'."""
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str) and (m := _DURATION.match(value)):
        return float(m.group(1)) * _UNIT_SECONDS[m.group(2)]
    raise ValueError(f"invalid duration {value!r} (examples: 15, '15s', '2m')")


Duration = Annotated[float, BeforeValidator(parse_duration)]


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Defaults(_Strict):
    timeout: Duration = 15.0  # connect + probe timeout
    request_timeout: Duration = 60.0  # per LIST page
    deadline: Duration = 600.0  # whole-cluster budget
    page_size: int = Field(500, ge=1)
    parallel: int = Field(8, ge=1)  # clusters scanned at once; `scan -p` overrides
    labels: dict[str, str] = Field(default_factory=dict)


class ResourceSelector(_Strict):
    """Matches resources by kind and, optionally, group (for `exclude`)."""

    kind: str
    group: str | None = None

    def matches(self, spec: ResourceSpec) -> bool:
        return spec.kind == self.kind and (self.group is None or spec.group == self.group)


class ClusterConfig(_Strict):
    name: str = Field(min_length=1)
    kubeconfig: Path | None = None  # None: default kubeconfig resolution
    context: str | None = None  # None: current-context
    in_cluster: bool = False
    labels: dict[str, str] = Field(default_factory=dict)
    timeout: Duration | None = None
    request_timeout: Duration | None = None
    deadline: Duration | None = None

    @model_validator(mode="after")
    def _check(self) -> ClusterConfig:
        if self.in_cluster and (self.kubeconfig or self.context):
            raise ValueError(f"cluster {self.name!r}: in_cluster excludes kubeconfig/context")
        return self


# Fleet-wide dimensions every cluster must declare; they become filterable columns
# (`kind` is exposed as `cluster_kind` to avoid clashing with an object's kind).
REQUIRED_LABELS = ["region", "environment", "ecosystem", "zone", "kind"]


class ScanConfig(_Strict):
    required_labels: list[str] = Field(default_factory=lambda: list(REQUIRED_LABELS))
    defaults: Defaults = Field(default_factory=Defaults)
    presets: list[str] = Field(default_factory=lambda: list(DEFAULT_PRESETS))
    resources: list[ResourceSpec] = Field(default_factory=list)
    exclude: list[ResourceSelector] = Field(default_factory=list)
    clusters: list[ClusterConfig] = Field(min_length=1)

    @model_validator(mode="after")
    def _check(self) -> ScanConfig:
        if unknown := [p for p in self.presets if p not in PRESETS]:
            raise ValueError(f"unknown presets {unknown}; available: {sorted(PRESETS)}")
        seen: set[str] = set()
        for c in self.clusters:
            if c.name in seen:
                raise ValueError(f"duplicate cluster name {c.name!r}")
            seen.add(c.name)
            labels = {**self.defaults.labels, **c.labels}
            if missing := [k for k in self.required_labels if not labels.get(k)]:
                raise ValueError(f"cluster {c.name!r} is missing required labels: {missing}")
        return self

    def resource_specs(self) -> list[ResourceSpec]:
        """Presets + explicit resources - excludes, de-duplicated by (group, kind).

        An explicit entry overrides a preset entry (e.g. to pin a version)."""
        specs: dict[tuple[str, str], ResourceSpec] = {}
        for preset in self.presets:
            specs.update((s.key, s) for s in PRESETS[preset])
        specs.update((s.key, s) for s in self.resources)
        return [s for s in specs.values() if not any(x.matches(s) for x in self.exclude)]

    def targets(
        self, only: list[str] | None = None, selector: Selector | None = None
    ) -> list[ClusterTarget]:
        """Resolved clusters, optionally restricted by name and/or label selector
        (matched against the merged labels). Raises ValueError if nothing matches."""
        if only and (missing := set(only) - {c.name for c in self.clusters}):
            raise ValueError(f"unknown clusters: {sorted(missing)}")
        targets = [t for t in self._all_targets() if not only or t.name in only]
        if selector:
            targets = [t for t in targets if selector.matches(t.labels)]
        if not targets:
            raise ValueError(
                f"no clusters match selector {str(selector)!r}" if selector else "no clusters"
            )
        return targets

    def _all_targets(self) -> list[ClusterTarget]:
        d = self.defaults
        return [
            ClusterTarget(
                name=c.name,
                kubeconfig=c.kubeconfig.expanduser() if c.kubeconfig else None,
                context=c.context,
                in_cluster=c.in_cluster,
                labels={**d.labels, **c.labels},
                timeout=c.timeout if c.timeout is not None else d.timeout,
                request_timeout=c.request_timeout
                if c.request_timeout is not None
                else d.request_timeout,
                page_size=d.page_size,
                deadline=c.deadline if c.deadline is not None else d.deadline,
            )
            for c in self.clusters
        ]


def load_config(path: Path) -> ScanConfig:
    with path.open() as f:
        data = yaml.safe_load(f) or {}
    config = ScanConfig.model_validate(data)
    # Relative kubeconfig paths are relative to the config file, not the CWD.
    for c in config.clusters:
        if c.kubeconfig and not c.kubeconfig.expanduser().is_absolute():
            c.kubeconfig = (path.parent / c.kubeconfig).resolve()
    return config

"""Core data model shared by the collector, the scanner and the sinks.

These types are the contract between "collect" and "store". A future remote agent
would serialize `ResourceResult` / `ClusterResult` as JSON and send them to an API
instead of handing them to a local sink.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

UTC = timezone.utc  # datetime.UTC is 3.11+


class StrEnum(str, Enum):
    """enum.StrEnum (3.11+) for 3.10: members are str and format as their value."""

    def __str__(self) -> str:
        return self.value

    __format__ = str.__format__


def utcnow() -> datetime:
    return datetime.now(UTC)


class ResourceSpec(BaseModel):
    """A resource type to collect. `version=None` means: use the server's preferred version."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    group: str = ""
    kind: str
    version: str | None = None

    @property
    def key(self) -> tuple[str, str]:
        return (self.group, self.kind)

    def __str__(self) -> str:
        return f"{self.kind}.{self.group}" if self.group else self.kind


class ClusterTarget(BaseModel):
    """Everything needed to connect to one cluster."""

    model_config = ConfigDict(frozen=True)

    name: str
    kubeconfig: Path | None = None
    context: str | None = None
    in_cluster: bool = False
    labels: dict[str, str] = Field(default_factory=dict)
    timeout: float = 15.0
    request_timeout: float = 60.0
    page_size: int = 500
    deadline: float = 600.0  # whole-cluster budget; a hung cluster never blocks the scan


class ClusterStatus(StrEnum):
    OK = "ok"
    PARTIAL = "partial"  # some resources failed
    FAILED = "failed"  # connected, but every resource failed
    UNREACHABLE = "unreachable"
    TIMEOUT = "timeout"
    TLS_ERROR = "tls_error"
    AUTH_ERROR = "auth_error"
    CONFIG_ERROR = "config_error"
    ERROR = "error"

    @property
    def healthy(self) -> bool:
        return self is ClusterStatus.OK


class ResourceStatus(StrEnum):
    OK = "ok"
    NOT_INSTALLED = "not_installed"  # API/CRD not served by this cluster; not an error
    FORBIDDEN = "forbidden"
    ERROR = "error"

    @property
    def failed(self) -> bool:
        return self in (ResourceStatus.FORBIDDEN, ResourceStatus.ERROR)


class ResourceSummary(BaseModel):
    group: str
    kind: str
    version: str | None = None
    status: ResourceStatus
    error: str | None = None
    count: int = 0
    duration_s: float = 0.0
    collected_at: datetime = Field(default_factory=utcnow)


class ResourceResult(ResourceSummary):
    """One resource type of one cluster, including the (sanitized) objects."""

    items: list[dict[str, Any]] = Field(default_factory=list, repr=False)

    def summary(self) -> ResourceSummary:
        return ResourceSummary.model_validate(self.model_dump(exclude={"items"}))


class ClusterResult(BaseModel):
    """Outcome of scanning one cluster. Objects are streamed separately as `ResourceResult`s."""

    name: str
    labels: dict[str, str] = Field(default_factory=dict)
    status: ClusterStatus
    error: str | None = None
    server_version: str | None = None
    api_server: str | None = None
    started_at: datetime
    finished_at: datetime
    resources: list[ResourceSummary] = Field(default_factory=list)

    @property
    def duration_s(self) -> float:
        return (self.finished_at - self.started_at).total_seconds()

    @property
    def object_count(self) -> int:
        return sum(r.count for r in self.resources)


class ScanReport(BaseModel):
    started_at: datetime
    finished_at: datetime | None = None
    resources: list[ResourceSpec] = Field(default_factory=list)  # what was requested
    clusters: list[ClusterResult] = Field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(c.status.healthy for c in self.clusters)

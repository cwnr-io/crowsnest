from __future__ import annotations

from typing import Protocol

from crowsnest.model import ClusterResult, ClusterTarget, ResourceResult, ScanReport


class Sink(Protocol):
    """Called from a single thread, in this order per cluster:
    write_resource() for each resource type, then write_cluster()."""

    def begin(self, report: ScanReport) -> None: ...

    def write_resource(self, target: ClusterTarget, result: ResourceResult) -> None: ...

    def write_cluster(self, target: ClusterTarget, result: ClusterResult) -> None: ...

    def finish(self, report: ScanReport) -> None: ...


class NullSink:
    """Discards everything (dry runs)."""

    def begin(self, report: ScanReport) -> None:
        pass

    def write_resource(self, target: ClusterTarget, result: ResourceResult) -> None:
        pass

    def write_cluster(self, target: ClusterTarget, result: ClusterResult) -> None:
        pass

    def finish(self, report: ScanReport) -> None:
        pass

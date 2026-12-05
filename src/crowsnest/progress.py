"""Terminal progress for scans.

Interactive terminal: an overall bar (all resource types of all clusters, so it moves
smoothly; clusters done shown next to it), one live row per running cluster (its
resource types done), and a permanent result line per finished cluster.
Not a terminal (cron, CI, pipes): only the result lines, so logs stay clean.
"""

from __future__ import annotations

from rich.console import Console
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TextColumn,
    TimeElapsedColumn,
)

from crowsnest.model import ClusterResult, ClusterStatus, ClusterTarget, ResourceResult
from crowsnest.scanner import ScanObserver

STYLE = {
    ClusterStatus.OK: "green",
    ClusterStatus.PARTIAL: "yellow",
    ClusterStatus.FAILED: "red",
}


def result_line(result: ClusterResult) -> str:
    style = STYLE.get(result.status, "red")
    reached = result.status in STYLE
    detail = f"{result.object_count} objects" if reached else result.error
    return (
        f"  [{style}]●[/{style}] {result.name:<24} [{style}]{result.status.value:<12}[/{style}]"
        f" {result.duration_s:5.1f}s  {detail or ''}"
    )


class ScanProgress(ScanObserver):
    """Use as a context manager around `run_scan(..., observer=progress)`."""

    def __init__(self, console: Console, clusters: int, resource_types: int) -> None:
        self.console = console
        self.resource_types = resource_types
        self.live = console.is_terminal
        self._progress = Progress(
            SpinnerColumn(finished_text="[green]✓"),
            TextColumn("{task.description:<26}"),
            BarColumn(bar_width=30),
            MofNCompleteColumn(),
            TextColumn("{task.fields[detail]}", style="dim"),
            TimeElapsedColumn(),
            console=console,
            transient=True,
            disable=not self.live,
        )
        self.clusters = clusters
        self._finished = 0
        self._overall = self._progress.add_task(
            "[bold]overall", total=clusters * resource_types, detail=self._clusters_text()
        )
        self._rows: dict[str, TaskID] = {}
        self._done: dict[str, int] = {}  # resource types done, per running cluster

    def __enter__(self) -> ScanProgress:
        self._progress.start()
        return self

    def _clusters_text(self) -> str:
        return f"clusters {self._finished}/{self.clusters}"

    def __exit__(self, *_: object) -> None:
        self._progress.stop()

    # -- ScanObserver ------------------------------------------------------------

    def cluster_started(self, target: ClusterTarget) -> None:
        self._done[target.name] = 0
        self._rows[target.name] = self._progress.add_task(
            f"  {target.name}", total=self.resource_types, detail="connecting"
        )

    def resource_done(self, target: ClusterTarget, result: ResourceResult) -> None:
        if (row := self._rows.get(target.name)) is not None:
            self._done[target.name] += 1
            self._progress.update(row, advance=1, detail=f"{result.kind} ({result.count})")
            self._progress.advance(self._overall)

    def cluster_finished(self, result: ClusterResult) -> None:
        if (row := self._rows.pop(result.name, None)) is not None:
            self._progress.remove_task(row)
        # A failed or timed-out cluster skips its remaining types: count them as done.
        remaining = self.resource_types - self._done.pop(result.name, 0)
        self._finished += 1
        self._progress.update(self._overall, advance=remaining, detail=self._clusters_text())
        # Printed through the progress console: stays above the live bars.
        self._progress.console.print(result_line(result))

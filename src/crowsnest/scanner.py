"""Run the collector against many clusters in parallel and feed one sink.

Workers only collect and enqueue; the calling thread is the single consumer that
writes to the sink. That keeps sinks simple (no locking) and SQLite free of write
contention. The queue is bounded, so a slow sink applies backpressure to collectors.

Each cluster runs in its own daemon thread with a deadline. A cluster that hangs
(stuck exec auth plugin, trickling API server) is reported as `timeout` and its slot
is given to the next cluster; the abandoned thread can never block the scan or exit.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
from collections import deque

from crowsnest.collect import collect_cluster
from crowsnest.model import (
    ClusterResult,
    ClusterStatus,
    ClusterTarget,
    ResourceResult,
    ResourceSpec,
    ScanReport,
    utcnow,
)
from crowsnest.sinks import Sink

log = logging.getLogger(__name__)


class ScanObserver:
    """Progress hooks, called from the scanning (caller's) thread. Override what you need."""

    def cluster_started(self, target: ClusterTarget) -> None:
        pass

    def resource_done(self, target: ClusterTarget, result: ResourceResult) -> None:
        pass

    def cluster_finished(self, result: ClusterResult) -> None:
        pass


_Event = tuple[ClusterTarget, ResourceResult | ClusterResult]
_TICK = 0.5  # seconds between deadline checks


class _Cancelled(Exception):
    """Raised inside a worker whose results are no longer wanted."""


def run_scan(
    targets: list[ClusterTarget],
    specs: list[ResourceSpec],
    sink: Sink,
    *,
    parallel: int = 8,
    observer: ScanObserver | None = None,
) -> ScanReport:
    observer = observer or ScanObserver()
    report = ScanReport(started_at=utcnow(), resources=specs)
    events: queue.Queue[_Event] = queue.Queue(maxsize=max(4, parallel * 2))
    stopped = threading.Event()
    waiting = deque(targets)
    running: dict[str, tuple[ClusterTarget, float]] = {}  # name -> (target, started)

    def put(event: _Event) -> None:
        while not stopped.is_set():
            try:
                return events.put(event, timeout=_TICK)
            except queue.Full:
                continue
        raise _Cancelled

    def work(target: ClusterTarget) -> None:
        try:
            try:
                result = collect_cluster(target, specs, lambda res: put((target, res)))
            except _Cancelled:
                raise
            except Exception as exc:  # collect_cluster never raises by design; safety net
                log.exception("%s: collector crashed", target.name)
                result = _failed(target, ClusterStatus.ERROR, f"internal error: {exc!r}")
            put((target, result))
        except _Cancelled:
            log.debug("%s: abandoned", target.name)

    def start_more() -> None:
        while waiting and len(running) < max(1, parallel):
            target = waiting.popleft()
            running[target.name] = (target, time.monotonic())
            observer.cluster_started(target)
            threading.Thread(
                target=work, args=(target,), name=f"scan-{target.name}", daemon=True
            ).start()

    def done(target: ClusterTarget, result: ClusterResult) -> None:
        del running[target.name]
        sink.write_cluster(target, result)
        report.clusters.append(result)
        observer.cluster_finished(result)

    sink.begin(report)
    try:
        start_more()
        while running:
            try:
                target, event = events.get(timeout=_TICK)
            except queue.Empty:
                pass
            else:
                if target.name in running:  # ignore late events from abandoned clusters
                    if isinstance(event, ResourceResult):
                        sink.write_resource(target, event)
                        observer.resource_done(target, event)
                    else:
                        done(target, event)
            now = time.monotonic()
            for target, started in list(running.values()):
                if now - started > target.deadline:
                    log.warning(
                        "%s: no result within %gs, abandoning", target.name, target.deadline
                    )
                    msg = f"scan did not finish within the {target.deadline:g}s deadline"
                    done(target, _failed(target, ClusterStatus.TIMEOUT, msg))
            start_more()
    finally:
        stopped.set()  # unblocks and cancels any remaining or abandoned workers

    report.finished_at = utcnow()
    sink.finish(report)
    return report


def _failed(target: ClusterTarget, status: ClusterStatus, error: str) -> ClusterResult:
    now = utcnow()
    return ClusterResult(
        name=target.name,
        labels=target.labels,
        status=status,
        error=error,
        started_at=now,
        finished_at=now,
    )

"""Scanner orchestration with a fake collector (no cluster needed)."""

import threading
import time

import pytest

from crowsnest import scanner
from crowsnest.model import (
    ClusterResult,
    ClusterStatus,
    ClusterTarget,
    ResourceResult,
    ResourceSpec,
    ResourceStatus,
    utcnow,
)
from crowsnest.sinks import NullSink


class RecordingSink(NullSink):
    def __init__(self):
        self.events = []
        self.threads = set()

    def write_resource(self, target, result):
        self.threads.add(threading.get_ident())
        self.events.append(("resource", target.name, result.kind))

    def write_cluster(self, target, result):
        self.threads.add(threading.get_ident())
        self.events.append(("cluster", target.name, result.status))


def fake_collect(target, specs, emit):
    if target.name == "down":
        now = utcnow()
        return ClusterResult(
            name=target.name, status=ClusterStatus.UNREACHABLE, error="refused",
            started_at=now, finished_at=now,
        )  # fmt: skip
    if target.name == "boom":
        raise RuntimeError("bug")
    if target.name == "hang":
        time.sleep(30)  # e.g. an exec auth plugin waiting for an interactive login
    for spec in specs:
        time.sleep(0.01)
        emit(ResourceResult(group=spec.group, kind=spec.kind, status=ResourceStatus.OK))
    now = utcnow()
    return ClusterResult(name=target.name, status=ClusterStatus.OK, started_at=now, finished_at=now)


@pytest.fixture(autouse=True)
def _fake(monkeypatch):
    monkeypatch.setattr(scanner, "collect_cluster", fake_collect)


SPECS = [ResourceSpec(kind="Pod"), ResourceSpec(group="apps", kind="Deployment")]


def test_all_clusters_reported_and_single_writer_thread():
    targets = [ClusterTarget(name=n) for n in ("a", "b", "c", "down", "boom")]
    sink = RecordingSink()

    class Recorder(scanner.ScanObserver):
        def __init__(self):
            self.started, self.resources, self.finished = [], 0, []

        def cluster_started(self, target):
            self.started.append(target.name)

        def resource_done(self, target, result):
            self.resources += 1

        def cluster_finished(self, result):
            self.finished.append(result.name)

    seen = Recorder()
    report = scanner.run_scan(targets, SPECS, sink, parallel=3, observer=seen)

    statuses = {c.name: c.status for c in report.clusters}
    assert statuses == {
        "a": ClusterStatus.OK,
        "b": ClusterStatus.OK,
        "c": ClusterStatus.OK,
        "down": ClusterStatus.UNREACHABLE,
        "boom": ClusterStatus.ERROR,
    }
    assert not report.ok
    assert sorted(seen.started) == sorted(seen.finished) == sorted(t.name for t in targets)
    assert seen.resources == 3 * len(SPECS)  # a, b, c
    assert sink.threads == {threading.get_ident()}  # sink only ever called from caller

    # per cluster: all resources arrive before the cluster result
    for name in ("a", "b", "c"):
        mine = [e for e in sink.events if e[1] == name]
        assert [e[0] for e in mine] == ["resource", "resource", "cluster"]


def test_sink_failure_does_not_hang():
    class FailingSink(NullSink):
        def write_resource(self, target, result):
            raise OSError("disk full")

    targets = [ClusterTarget(name=f"c{i}") for i in range(10)]
    with pytest.raises(OSError, match="disk full"):
        scanner.run_scan(targets, SPECS * 5, FailingSink(), parallel=2)


def test_hung_cluster_times_out_and_frees_its_slot():
    targets = [
        ClusterTarget(name="hang", deadline=0.5),
        ClusterTarget(name="a"),
        ClusterTarget(name="b"),
    ]
    started = time.monotonic()
    report = scanner.run_scan(targets, SPECS, RecordingSink(), parallel=1)
    assert time.monotonic() - started < 5
    statuses = {c.name: c.status for c in report.clusters}
    assert statuses == {"hang": ClusterStatus.TIMEOUT, "a": ClusterStatus.OK, "b": ClusterStatus.OK}
    assert "deadline" in report.clusters[0].error

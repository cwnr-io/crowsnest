"""SQLite sink: replace semantics and every view, against fixture objects."""

from datetime import timedelta

import pytest

from crowsnest.model import (
    ClusterResult,
    ClusterStatus,
    ClusterTarget,
    ResourceResult,
    ResourceStatus,
    ScanReport,
)
from crowsnest.sinks.sqlite import SQLiteSink
from tests import fixtures as f

LABELS = {
    "environment": "prod",
    "region": "eu",
    "zone": "eu-1a",
    "ecosystem": "shop",
    "kind": "eks",
}
TARGET = ClusterTarget(name="prod", labels=LABELS)


def resource(group, kind, items, status=ResourceStatus.OK, error=None):
    return ResourceResult(
        group=group, kind=kind, version="v1", status=status, error=error,
        items=items, count=len(items), collected_at=f.NOW,
    )  # fmt: skip


def cluster(status=ClusterStatus.OK, error=None, name="prod"):
    return ClusterResult(
        name=name, labels=LABELS, status=status, error=error,
        server_version="v1.31.2" if status is ClusterStatus.OK else None,
        started_at=f.NOW, finished_at=f.NOW + timedelta(seconds=3),
    )  # fmt: skip


@pytest.fixture
def sink(tmp_path):
    s = SQLiteSink(tmp_path / "test.db")
    s.begin(ScanReport(started_at=f.NOW))
    yield s
    s.close()


@pytest.fixture
def populated(sink):
    api = f.deployment("api", replicas=2, ready=2)
    web = f.deployment("web", replicas=3, ready=1)
    rs = f.replicaset(api)
    pods = [
        f.pod("api-7f9c-a", rs=rs, pvc="data"),
        f.pod("api-7f9c-b", rs=rs, node="node-2"),
        f.pod("crash", ready=False, waiting="CrashLoopBackOff", restarts=12),
        f.pod("stuck", phase="Pending", created=f.ago(hours=1)),
    ]
    # an orphan pod whose ReplicaSet was not collected
    orphan_rs = f.replicaset(f.deployment("worker"), hash_="55aa")
    pods.append(f.pod("worker-55aa-z", rs=orphan_rs))

    sink.write_resource(
        TARGET, resource("", "Node", [f.node("node-1"), f.node("node-2", ready=False)])
    )
    sink.write_resource(TARGET, resource("", "Pod", pods))
    sink.write_resource(TARGET, resource("apps", "Deployment", [api, web]))
    sink.write_resource(TARGET, resource("apps", "ReplicaSet", [rs]))
    sink.write_resource(TARGET, resource("", "PersistentVolumeClaim", [
        f.pvc("data"), f.pvc("waiting", phase="Pending", created=f.ago(hours=2)),
    ]))  # fmt: skip
    sink.write_resource(TARGET, resource("kustomize.toolkit.fluxcd.io", "Kustomization", [
        f.kustomization("ok"),
        f.kustomization("broken", ready=False),
        f.kustomization("paused-recent", suspended=True, last=f.ago(days=1)),
        f.kustomization("paused-stale", suspended=True, last=f.ago(days=30)),
    ]))  # fmt: skip
    sink.write_resource(TARGET, resource("cert-manager.io", "Certificate", [
        f.certificate("fresh", not_after=f.ts(timedelta(days=60))),
        f.certificate("soon", not_after=f.ts(timedelta(days=3))),
        f.certificate("stuck", not_after=f.ts(timedelta(days=5)), renewal=f.ago(days=2)),
        f.certificate("expired", not_after=f.ago(days=1)),
    ]))  # fmt: skip
    sink.write_cluster(TARGET, cluster())
    return sink


def rows(sink, sql, *params):
    cur = sink.conn.execute(sql, params)
    cols = [d[0] for d in cur.description]
    return [dict(zip(cols, r, strict=True)) for r in cur.fetchall()]


def test_pods_view_resolves_workloads(populated):
    pods = {r["name"]: r for r in rows(populated, "SELECT * FROM v_pods")}
    assert pods["api-7f9c-a"]["workload_kind"] == "Deployment"
    assert pods["api-7f9c-a"]["workload_name"] == "api"
    assert pods["api-7f9c-a"]["ready"] == "1/1"
    assert pods["worker-55aa-z"]["workload_name"] == "worker"  # via pod-template-hash
    assert pods["crash"]["workload_kind"] == "Pod"
    assert pods["crash"]["status"] == "CrashLoopBackOff"
    assert pods["crash"]["restarts"] == 12


def test_images_view(populated):
    (api,) = rows(populated, "SELECT * FROM v_images WHERE workload_name = 'api'")
    assert api["pod_count"] == 2
    assert api["repository"] == "library/nginx"
    assert api["digest"] == "sha256:abc"


def test_nodes_view(populated):
    nodes = {r["name"]: r for r in rows(populated, "SELECT * FROM v_nodes")}
    n1 = nodes["node-1"]
    assert n1["status"] == "Ready"
    assert n1["provider"] == "aws"
    assert n1["pod_count"] == 4  # api-a, crash, stuck (Pending, but bound), worker
    assert n1["cpu_requested_m"] == 4 * 250
    assert n1["cpu_requested_pct"] == round(100 * 1000 / 3920, 1)
    assert nodes["node-2"]["status"] == "NotReady"


def test_pvcs_view(populated):
    pvcs = {r["name"]: r for r in rows(populated, "SELECT * FROM v_pvcs")}
    assert pvcs["data"]["used_by"] == "api-7f9c-a"
    assert pvcs["data"]["requested_bytes"] == 10 * 2**30


def test_problems_view(populated):
    problems = {(r["kind"], r["name"]): r for r in rows(populated, "SELECT * FROM v_problems")}
    assert problems[("Pod", "crash")]["severity"] == "critical"
    assert problems[("Pod", "stuck")]["reason"] == "Pending"
    assert problems[("Node", "node-2")]["reason"] == "NotReady"
    assert problems[("PersistentVolumeClaim", "waiting")]["reason"] == "Pending"
    assert problems[("Deployment", "web")]["reason"] == "Unavailable"
    assert problems[("Kustomization", "broken")]["severity"] == "critical"
    assert problems[("Kustomization", "paused-stale")]["reason"] == "SuspendedStale"
    assert ("Kustomization", "paused-recent") not in problems  # suspended + ready + recent: ok
    assert ("Kustomization", "ok") not in problems
    assert (
        "Certificate",
        "soon",
    ) not in problems  # renewalTime not passed: cert-manager will renew
    assert ("Certificate", "fresh") not in problems
    assert problems[("Certificate", "stuck")]["reason"] == "RenewalOverdue"
    assert problems[("Certificate", "expired")]["severity"] == "critical"
    assert ("Pod", "api-7f9c-a") not in problems
    assert ("Deployment", "api") not in problems


def test_clusters_view(populated):
    (c,) = rows(populated, "SELECT * FROM v_clusters")
    assert c["status"] == "ok"
    assert c["node_count"] == 2
    assert c["provider"] == "aws"
    assert c["k8s_version"] == "v1.31.2"
    assert c["critical"] >= 3


def test_every_view_executes(populated):
    views = [
        r[0] for r in populated.conn.execute("SELECT name FROM sqlite_master WHERE type='view'")
    ]
    assert {"v_pods", "v_nodes", "v_images", "v_problems", "v_exposure", "v_flux"} <= set(views)
    for v in views:
        populated.conn.execute(f"SELECT * FROM {v}").fetchall()


def test_ok_replaces_rows(populated):
    populated.write_resource(TARGET, resource("apps", "Deployment", [f.deployment("only")]))
    names = [r["name"] for r in rows(populated, "SELECT name FROM v_workloads")]
    assert names == ["only"]


def test_failed_resource_keeps_previous_rows(populated):
    populated.write_resource(
        TARGET,
        resource("apps", "Deployment", [], status=ResourceStatus.FORBIDDEN, error="HTTP 403"),
    )
    assert len(rows(populated, "SELECT * FROM v_workloads")) == 2
    (res,) = rows(populated, "SELECT * FROM resources WHERE kind = 'Deployment'")
    assert (res["status"], res["count"], res["error"]) == ("forbidden", 2, "HTTP 403")


def test_not_installed_deletes_rows(populated):
    populated.write_resource(
        TARGET, resource("cert-manager.io", "Certificate", [], status=ResourceStatus.NOT_INSTALLED)
    )
    assert rows(populated, "SELECT * FROM v_certificates") == []


def test_unreachable_cluster_keeps_data_and_last_success(populated):
    populated.write_cluster(TARGET, cluster(ClusterStatus.UNREACHABLE, error="connection refused"))
    (c,) = rows(populated, "SELECT * FROM clusters")
    assert c["status"] == "unreachable"
    assert c["k8s_version"] == "v1.31.2"  # kept from the last good scan
    assert c["last_success_at"] is not None
    assert len(rows(populated, "SELECT * FROM v_pods")) == 5
    problems = rows(populated, "SELECT * FROM v_problems WHERE kind = 'Cluster'")
    assert problems[0]["reason"] == "unreachable"


def test_reopen_is_idempotent(populated, tmp_path):
    populated.close()
    again = SQLiteSink(populated.path)
    assert again.conn.execute("SELECT count(*) FROM objects").fetchone()[0] > 0
    again.close()


def test_unconfigured_types_are_pruned(populated):
    from crowsnest.model import ResourceSpec

    populated.begin(ScanReport(started_at=f.NOW, resources=[ResourceSpec(kind="Pod")]))
    populated.write_cluster(TARGET, cluster())
    kinds = {r["kind"] for r in rows(populated, "SELECT DISTINCT kind FROM objects")}
    assert kinds == {"Pod"}
    assert {r["kind"] for r in rows(populated, "SELECT kind FROM resources")} == {"Pod"}


def test_database_file_is_private(sink):
    assert sink.path.stat().st_mode & 0o077 == 0


def test_find_by_ip(sink):
    svc = {
        "apiVersion": "v1", "kind": "Service", "metadata": f.meta("web"),
        "spec": {"type": "LoadBalancer", "clusterIP": "10.96.0.10", "clusterIPs": ["10.96.0.10"]},
        "status": {"loadBalancer": {"ingress": [{"ip": "203.0.113.7"}, {"hostname": "lb.example.com"}]}},
    }  # fmt: skip
    p1, p2, hostnet = f.pod("a"), f.pod("old"), f.pod("agent")
    p1["status"]["podIPs"] = [{"ip": "10.244.1.5"}, {"ip": "fd00::5"}]
    p2["status"].update(phase="Succeeded", podIP="10.244.1.5")  # IP reused after the pod died
    hostnet["spec"]["hostNetwork"] = True
    hostnet["status"]["podIP"] = "10.0.0.1"
    sink.write_resource(TARGET, resource("", "Service", [svc]))
    sink.write_resource(TARGET, resource("", "Pod", [p1, p2, hostnet]))
    sink.write_resource(TARGET, resource("", "Node", [f.node("node-1")]))  # InternalIP 10.0.0.1

    hits = rows(sink, "SELECT kind, name, role FROM v_ips WHERE ip = '10.244.1.5' ORDER BY name")
    assert hits == [
        {"kind": "Pod", "name": "a", "role": "pod"},
        {"kind": "Pod", "name": "old", "role": "pod"},
    ]
    node_ip = rows(sink, "SELECT kind, role FROM v_ips WHERE ip = '10.0.0.1' ORDER BY kind")
    assert node_ip == [
        {"kind": "Node", "role": "internal-ip"},
        {"kind": "Pod", "role": "pod-host-network"},
    ]
    assert {r["role"] for r in rows(sink, "SELECT role FROM v_ips WHERE name = 'web'")} == {
        "cluster-ip", "load-balancer",
    }  # fmt: skip
    assert len(rows(sink, "SELECT * FROM v_ips WHERE ip GLOB '10.244.*'")) == 2
    assert rows(sink, "SELECT name FROM v_ips WHERE ip = 'fd00::5'") == [{"name": "a"}]

    # replacing a resource type drops its IPs too (cascade)
    sink.write_resource(TARGET, resource("", "Pod", []))
    assert rows(sink, "SELECT * FROM v_ips WHERE kind = 'Pod'") == []


def test_cluster_dimensions_on_every_object_view(populated):
    views = [r[0] for r in populated.conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'view' AND name NOT IN ('v_image_tags')"
    )]  # fmt: skip
    for v in views:
        cols = [r[1] for r in populated.conn.execute(f"PRAGMA table_info({v})")]
        assert {"environment", "region", "zone", "ecosystem", "cluster_kind"} <= set(cols), v
        assert not [c for c in cols if ":" in c], f"duplicate columns in {v}: {cols}"
    pod = rows(populated, "SELECT * FROM v_pods WHERE name = 'crash'")[0]
    assert (pod["environment"], pod["cluster_kind"], pod["k8s_version"]) == (
        "prod",
        "eks",
        "v1.31.2",
    )
    assert (
        rows(populated, "SELECT count(*) AS n FROM v_problems WHERE environment = 'staging'")[0][
            "n"
        ]
        == 0
    )

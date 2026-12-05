from decimal import Decimal

import pytest

from crowsnest.derive import derive, parse_image, pod_status, quantity
from tests import fixtures as f


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("100m", Decimal("0.1")),
        ("2", Decimal(2)),
        ("1.5Gi", Decimal(1.5 * 2**30)),
        ("128Mi", Decimal(128 * 2**20)),
        ("1e3", Decimal(1000)),
        ("2E", Decimal(2 * 10**18)),
        ("1Ei", Decimal(2**60)),
        ("10k", Decimal(10_000)),
        ("garbage", None),
        (None, None),
    ],
)
def test_quantity(raw, expected):
    assert quantity(raw) == expected


@pytest.mark.parametrize(
    ("ref", "registry", "repository", "tag", "digest"),
    [
        ("nginx", "docker.io", "library/nginx", "latest", None),
        ("nginx:1.27", "docker.io", "library/nginx", "1.27", None),
        ("bitnami/redis:7", "docker.io", "bitnami/redis", "7", None),
        ("ghcr.io/acme/api:1.2.3", "ghcr.io", "acme/api", "1.2.3", None),
        ("localhost:5000/app:dev", "localhost:5000", "app", "dev", None),
        ("quay.io/x/y@sha256:abc", "quay.io", "x/y", None, "sha256:abc"),
        ("reg.io:443/a/b:1@sha256:d", "reg.io:443", "a/b", "1", "sha256:d"),
    ],
)
def test_parse_image(ref, registry, repository, tag, digest):
    assert parse_image(ref) == {
        "registry": registry,
        "repository": repository,
        "tag": tag,
        "digest": digest,
    }


def test_pod_status_variants():
    assert pod_status(f.pod("ok")) == "Running"
    assert pod_status(f.pod("bad", ready=False, waiting="CrashLoopBackOff")) == "CrashLoopBackOff"
    assert pod_status(f.pod("pending", phase="Pending")) == "Pending"
    terminating = f.pod("t")
    terminating["metadata"]["deletionTimestamp"] = f.ago(minutes=1)
    assert pod_status(terminating) == "Terminating"


def test_pod_facts_and_problems():
    deploy = f.deployment("api")
    rs = f.replicaset(deploy)
    facts = derive(f.pod("api-7f9c-x", rs=rs), "", "Pod", f.NOW)
    assert facts.owner_kind == "ReplicaSet"
    assert facts.ready == "True"
    d = facts.derived
    assert d["status"] == "Running"
    assert (d["ready_containers"], d["total_containers"]) == (1, 1)
    assert d["cpu_request_m"] == 250
    assert d["mem_limit_bytes"] == 256 * 2**20
    assert d["containers"][0]["digest"] == "sha256:abc"  # running digest wins
    assert "problem" not in d

    crash = derive(f.pod("c", ready=False, waiting="CrashLoopBackOff"), "", "Pod", f.NOW).derived
    assert crash["problem"]["severity"] == "critical"
    assert crash["problem"]["reason"] == "CrashLoopBackOff"

    young = derive(f.pod("p", phase="Pending", created=f.ago(minutes=1)), "", "Pod", f.NOW)
    assert "problem" not in young.derived
    old = derive(f.pod("p", phase="Pending", created=f.ago(minutes=30)), "", "Pod", f.NOW)
    assert old.derived["problem"]["reason"] == "Pending"


def test_init_container_requests_dominate():
    p = f.pod("x")
    p["spec"]["initContainers"] = [
        {"name": "init", "image": "busybox", "resources": {"requests": {"cpu": "2"}}}
    ]
    d = derive(p, "", "Pod", f.NOW).derived
    assert d["cpu_request_m"] == 2000  # max(sum(main)=250, max(init)=2000)


def test_node_facts():
    d = derive(f.node("n1", pressure="DiskPressure"), "", "Node", f.NOW).derived
    assert d["status"] == "Ready"
    assert d["roles"] == "worker"
    assert d["provider"] == "aws"
    assert d["node_pool"] == "general"
    assert d["pressure"] == "DiskPressure"
    assert d["cpu_allocatable_m"] == 3920
    assert d["mem_capacity_bytes"] == 16 * 2**30


def test_flux_last_reconciled():
    k = f.kustomization("apps", suspended=True, last=f.ago(days=10))
    k["status"]["lastHandledReconcileAt"] = f.ago(days=2)
    d = derive(k, "kustomize.toolkit.fluxcd.io", "Kustomization", f.NOW).derived
    assert d["last_reconciled_at"] == f.ago(days=2)


def test_sidecars_add_to_main_containers():
    p = f.pod("x")  # main container requests 250m
    p["spec"]["initContainers"] = [
        {"name": "mesh", "image": "envoy", "restartPolicy": "Always",
         "resources": {"requests": {"cpu": "100m"}}},
        {"name": "migrate", "image": "app", "resources": {"requests": {"cpu": "300m"}}},
    ]  # fmt: skip
    d = derive(p, "", "Pod", f.NOW).derived
    # max(250 + 100 sidecar, 300 init + 100 sidecar started before it) = 400
    assert d["cpu_request_m"] == 400


def test_pod_level_resources_and_overhead():
    p = f.pod("x")
    p["spec"]["resources"] = {"requests": {"cpu": "1", "memory": "1Gi"}}
    p["spec"]["overhead"] = {"cpu": "50m"}
    d = derive(p, "", "Pod", f.NOW).derived
    assert d["cpu_request_m"] == 1050
    assert d["mem_request_bytes"] == 2**30
    assert d["mem_limit_bytes"] == 256 * 2**20  # no pod-level limit: per-container


def test_crash_loop_detected_between_backoffs():
    p = f.pod("c", ready=False, restarts=5)
    p["status"]["containerStatuses"][0]["state"] = {
        "terminated": {"exitCode": 1, "reason": "Error", "finishedAt": f.ago(seconds=5)}
    }
    d = derive(p, "", "Pod", f.NOW).derived
    assert d["status"] == "Error"  # what kubectl shows at this instant
    assert d["problem"]["reason"] == "CrashLoopBackOff"
    assert d["problem"]["severity"] == "critical"
    assert "restarted 5x" in d["problem"]["message"]

    once = f.pod("c", ready=False, restarts=1)
    once["status"]["containerStatuses"][0]["state"] = {"terminated": {"exitCode": 1}}
    assert derive(once, "", "Pod", f.NOW).derived["problem"]["reason"] != "CrashLoopBackOff"

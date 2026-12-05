"""Interpretation of raw objects into flat, query-friendly facts.

Things that are painful or impossible in SQL (quantity units, kubectl-style pod
status, image reference parsing) are computed here, once, at write time. The result
is stored next to the raw object, so views stay short and readable.

This is the "smart" side (sink/server side), kept apart from the dumb collector.
Add support for a new kind with the `@deriver(group, kind)` decorator.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

Obj = dict[str, Any]

_DERIVERS: dict[tuple[str, str], Callable[[Obj, datetime], dict[str, Any]]] = {}


def deriver(group: str, kind: str):
    def register(fn: Callable[[Obj, datetime], dict[str, Any]]):
        _DERIVERS[(group, kind)] = fn
        return fn

    return register


@dataclass(slots=True)
class Facts:
    """Generic columns (any kind) + kind-specific `derived` JSON."""

    ready: str | None = None
    ready_reason: str | None = None
    ready_since: str | None = None
    owner_kind: str | None = None
    owner_name: str | None = None
    owner_uid: str | None = None
    derived: dict[str, Any] = field(default_factory=dict)
    ips: list[tuple[str, str]] = field(default_factory=list)  # (ip, role)


def derive(obj: Obj, group: str, kind: str, now: datetime) -> Facts:
    facts = Facts()
    if ready := condition(obj, "Ready"):
        facts.ready = ready.get("status")
        facts.ready_reason = ready.get("reason")
        facts.ready_since = ready.get("lastTransitionTime")
        if message := ready.get("message"):
            facts.derived["ready_message"] = message[:1000]
    if owner := controller_owner(obj):
        facts.owner_kind, facts.owner_name, facts.owner_uid = (
            owner.get("kind"),
            owner.get("name"),
            owner.get("uid"),
        )
    if fn := _DERIVERS.get((group, kind)):
        facts.derived.update({k: v for k, v in fn(obj, now).items() if v is not None})
    elif group.endswith(".fluxcd.io"):
        facts.derived.update(flux(obj))
    facts.ips = addresses(obj, group, kind)
    return facts


# --------------------------------------------------------------------------- addresses


def addresses(obj: Obj, group: str, kind: str) -> list[tuple[str, str]]:
    """Every IP an object answers on, with its role. IPs are not unique: a pod IP is
    reused after the pod dies, hostNetwork pods share the node's IP, and two clusters
    can use the same ranges. Hostnames (LoadBalancer DNS names) are not IPs: skipped."""
    spec, status = obj.get("spec") or {}, obj.get("status") or {}
    found: list[tuple[str, str]] = []
    match (group, kind):
        case ("", "Pod"):
            role = "pod-host-network" if spec.get("hostNetwork") else "pod"
            ips = [p.get("ip") for p in status.get("podIPs") or []] or [status.get("podIP")]
            found += [(ip, role) for ip in ips]
        case ("", "Service"):
            cluster_ips = spec.get("clusterIPs") or [spec.get("clusterIP")]
            found += [(ip, "cluster-ip") for ip in cluster_ips if ip != "None"]
            found += [(ip, "external-ip") for ip in spec.get("externalIPs") or []]
            found += _lb_ips(status)
        case ("", "Node"):
            for a in status.get("addresses") or []:
                if a.get("type") in ("InternalIP", "ExternalIP"):
                    found.append((a.get("address"), a["type"].lower().replace("ip", "-ip")))
        case ("networking.k8s.io", "Ingress"):
            found += _lb_ips(status)
        case ("gateway.networking.k8s.io", "Gateway"):
            found += [
                (a.get("value"), "gateway")
                for a in status.get("addresses") or []
                if a.get("type", "IPAddress") == "IPAddress"
            ]
    seen: set[tuple[str, str]] = set()
    return [x for x in found if x[0] and not (x in seen or seen.add(x))]


def _lb_ips(status: Obj) -> list[tuple[str, str]]:
    return [
        (i.get("ip"), "load-balancer") for i in dig(status, "loadBalancer", "ingress", default=[])
    ]


# --------------------------------------------------------------------------- helpers


def dig(obj: Any, *path: str | int, default: Any = None) -> Any:
    for key in path:
        try:
            obj = obj[key]
        except (KeyError, IndexError, TypeError):
            return default
    return default if obj is None else obj


def condition(obj: Obj, type_: str) -> Obj | None:
    for c in dig(obj, "status", "conditions", default=[]):
        if isinstance(c, dict) and c.get("type") == type_:
            return c
    return None


def controller_owner(obj: Obj) -> Obj | None:
    refs = dig(obj, "metadata", "ownerReferences", default=[])
    return next((r for r in refs if r.get("controller")), refs[0] if refs else None)


def parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


_SUFFIX = {
    "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "Pi": 2**50, "Ei": 2**60,
    "n": Decimal("1e-9"), "u": Decimal("1e-6"), "m": Decimal("1e-3"),
    "k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "P": 10**15, "E": 10**18,
}  # fmt: skip


_QUANTITY = re.compile(r"^([+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?)([a-zA-Z]*)$")


def quantity(value: str | int | float | None) -> Decimal | None:
    """Parse a Kubernetes resource quantity ('100m', '1.5Gi', '2', '1e3')."""
    if value is None or not (m := _QUANTITY.match(str(value).strip())):
        return None
    number, suffix = m.groups()
    if suffix and suffix not in _SUFFIX:
        return None
    return Decimal(number) * Decimal(_SUFFIX.get(suffix, 1))


def millicores(value: Any) -> int | None:
    q = quantity(value)
    return None if q is None else int(q * 1000)


def bytes_(value: Any) -> int | None:
    q = quantity(value)
    return None if q is None else int(q)


def parse_image(ref: str) -> dict[str, str | None]:
    """Split an image reference into registry / repository / tag / digest,
    applying Docker Hub defaults ('nginx' -> docker.io/library/nginx:latest)."""
    name, _, digest = ref.partition("@")
    tag = None
    last = name.rsplit("/", 1)[-1]
    if ":" in last:
        name, tag = name.rsplit(":", 1)
    first, sep, rest = name.partition("/")
    if sep and ("." in first or ":" in first or first == "localhost"):
        registry, repository = first, rest
    else:
        registry, repository = "docker.io", name
    if registry == "docker.io" and "/" not in repository:
        repository = f"library/{repository}"
    return {
        "registry": registry,
        "repository": repository,
        "tag": tag or (None if digest else "latest"),
        "digest": digest or None,
    }


def _running_digest(image_id: str | None) -> str | None:
    if not image_id:
        return None
    if "@" in image_id:
        return image_id.rsplit("@", 1)[1]
    return image_id if image_id.startswith("sha256:") else None


def _join(values: list[str]) -> str | None:
    return ", ".join(values) if values else None


def template_images(pod_spec: Obj | None) -> str | None:
    containers = dig(pod_spec, "containers", default=[])
    return _join([c["image"] for c in containers if c.get("image")])


# --------------------------------------------------------------------------- pods

_BAD_WAITING = {
    "CrashLoopBackOff": "critical",
    "ImagePullBackOff": "critical",
    "ErrImagePull": "critical",
    "InvalidImageName": "critical",
    "CreateContainerConfigError": "critical",
    "CreateContainerError": "critical",
    "RunContainerError": "critical",
}
_STUCK_AFTER = timedelta(minutes=5)
_RECENT_OOM = timedelta(hours=24)


def pod_status(pod: Obj) -> str:
    """The STATUS column of `kubectl get pods`, simplified."""
    status = pod.get("status") or {}
    reason = status.get("reason") or status.get("phase") or "Unknown"
    init_specs = dig(pod, "spec", "initContainers", default=[])
    initializing = False
    for i, cs in enumerate(status.get("initContainerStatuses") or []):
        state = cs.get("state") or {}
        term, wait = state.get("terminated"), state.get("waiting")
        if term and term.get("exitCode") == 0:
            continue
        if _is_sidecar(init_specs, cs.get("name")) and cs.get("started"):
            continue
        initializing = True
        if term:
            reason = "Init:" + (term.get("reason") or f"ExitCode:{term.get('exitCode')}")
        elif wait and wait.get("reason") not in (None, "PodInitializing"):
            reason = "Init:" + wait["reason"]
        else:
            reason = f"Init:{i}/{len(init_specs)}"
        break

    if not initializing:
        has_running = False
        for cs in reversed(status.get("containerStatuses") or []):
            state = cs.get("state") or {}
            wait, term = state.get("waiting"), state.get("terminated")
            if wait and wait.get("reason"):
                reason = wait["reason"]
            elif term:
                reason = term.get("reason") or (
                    f"Signal:{term['signal']}"
                    if term.get("signal")
                    else f"ExitCode:{term.get('exitCode')}"
                )
            elif state.get("running") and cs.get("ready"):
                has_running = True
        if reason == "Completed" and has_running:
            ready = condition(pod, "Ready")
            reason = "Running" if ready and ready.get("status") == "True" else "NotReady"

    if dig(pod, "metadata", "deletionTimestamp"):
        reason = "Unknown" if status.get("reason") == "NodeLost" else "Terminating"
    return reason


def _is_sidecar(init_specs: list[Obj], name: str | None) -> bool:
    spec = next((c for c in init_specs if c.get("name") == name), None)
    return bool(spec and spec.get("restartPolicy") == "Always")


def _pod_resources(spec: Obj) -> dict[str, int]:
    """Effective pod requests/limits, the way the scheduler computes them:

    * pod-level `spec.resources` (beta in 1.34), when set, wins;
    * otherwise max(sum(containers) + sum(sidecars),
                    max over regular init containers of (init + sidecars started before it));
    * plus `spec.overhead` (RuntimeClass).
    """
    main = spec.get("containers") or []
    init = spec.get("initContainers") or []

    def effective(section: str, key: str, parse: Callable[[Any], int | None]) -> int:
        def value(resources: Obj | None) -> int:
            return parse(dig(resources, section, key)) or 0

        pod_level = value(spec.get("resources"))
        if pod_level:
            total = pod_level
        else:
            sidecars = peak_init = 0
            for c in init:
                if c.get("restartPolicy") == "Always":  # sidecar: runs alongside the pod
                    sidecars += value(c.get("resources"))
                else:
                    peak_init = max(peak_init, value(c.get("resources")) + sidecars)
            total = max(sum(value(c.get("resources")) for c in main) + sidecars, peak_init)
        return total + (parse(dig(spec, "overhead", key)) or 0)

    return {
        "cpu_request_m": effective("requests", "cpu", millicores),
        "cpu_limit_m": effective("limits", "cpu", millicores),
        "mem_request_bytes": effective("requests", "memory", bytes_),
        "mem_limit_bytes": effective("limits", "memory", bytes_),
    }


@deriver("", "Pod")
def pod(obj: Obj, now: datetime) -> dict[str, Any]:
    spec, status = obj.get("spec") or {}, obj.get("status") or {}
    display = pod_status(obj)

    statuses = {s.get("name"): s for s in status.get("containerStatuses") or []}
    init_statuses = {s.get("name"): s for s in status.get("initContainerStatuses") or []}
    containers = []
    for ctype, specs, sts in (
        ("init", spec.get("initContainers") or [], init_statuses),
        ("main", spec.get("containers") or [], statuses),
    ):
        for c in specs:
            st = sts.get(c.get("name"), {})
            image = c.get("image") or ""
            parsed = parse_image(image)
            parsed["digest"] = _running_digest(st.get("imageID")) or parsed["digest"]
            containers.append(
                {"name": c.get("name"), "type": ctype, "image": image, **parsed,
                 "ready": int(bool(st.get("ready")))}
            )  # fmt: skip

    main_statuses = list(statuses.values())
    restarts = sum(s.get("restartCount") or 0 for s in main_statuses)
    last_term = max(
        (
            dig(s, "lastState", "terminated")
            for s in main_statuses
            if dig(s, "lastState", "terminated")
        ),
        key=lambda t: t.get("finishedAt") or "",
        default=None,
    )

    pvcs = [
        v["persistentVolumeClaim"]["claimName"]
        for v in spec.get("volumes") or []
        if dig(v, "persistentVolumeClaim", "claimName")
    ]

    return {
        "status": display,
        "ready_containers": sum(1 for s in main_statuses if s.get("ready")),
        "total_containers": len(spec.get("containers") or []),
        "restarts": restarts,
        "last_restart_at": last_term.get("finishedAt") if last_term else None,
        "last_termination_reason": last_term.get("reason") if last_term else None,
        "images": _join([c["image"] for c in containers if c["type"] == "main"]),
        "containers": containers,
        "pvcs": pvcs or None,
        "problem": _pod_problem(obj, display, last_term, now),
        **_pod_resources(spec),
    }


def _pod_problem(pod: Obj, display: str, last_term: Obj | None, now: datetime) -> Obj | None:
    status = pod.get("status") or {}
    phase = status.get("phase")
    created = parse_time(dig(pod, "metadata", "creationTimestamp"))
    reason = display.removeprefix("Init:")

    if display == "Terminating":
        deleted = parse_time(dig(pod, "metadata", "deletionTimestamp"))
        if deleted and now - deleted > timedelta(minutes=15):
            return _problem("warning", "StuckTerminating", None, deleted)
        return None
    if reason in _BAD_WAITING:
        return _problem(_BAD_WAITING[reason], display, _waiting_message(status), None)
    if looping := _crash_looping(status):
        name, restarts, term = looping
        detail = term.get("reason") or f"exit code {term.get('exitCode')}"
        message = f"container {name} restarted {restarts}x, last exit: {detail}"
        return _problem("critical", "CrashLoopBackOff", message, parse_time(term.get("finishedAt")))
    if phase == "Failed":
        return _problem("warning", display, status.get("message"), None)
    if phase == "Pending" and created and now - created > _STUCK_AFTER:
        scheduled = condition(pod, "PodScheduled") or {}
        return _problem("warning", "Pending", scheduled.get("message"), created)
    if phase == "Running":
        ready = condition(pod, "Ready") or {}
        since = parse_time(ready.get("lastTransitionTime"))
        if ready.get("status") == "False" and since and now - since > _STUCK_AFTER:
            return _problem("warning", "NotReady", ready.get("message"), since)
        if last_term and last_term.get("reason") == "OOMKilled":
            finished = parse_time(last_term.get("finishedAt"))
            if finished and now - finished < _RECENT_OOM:
                return _problem("warning", "OOMKilled", "container restarted after OOM", finished)
    return None


_CRASH_LOOP_RESTARTS = 3


def _crash_looping(status: Obj) -> tuple[str, int, Obj] | None:
    """A crash loop alternates between `waiting: CrashLoopBackOff` and `terminated`;
    a snapshot can land on either. Not ready + not running + repeated restarts = loop."""
    for cs in status.get("containerStatuses") or []:
        state = cs.get("state") or {}
        restarts = cs.get("restartCount") or 0
        if cs.get("ready") or "running" in state or restarts < _CRASH_LOOP_RESTARTS:
            continue
        term = state.get("terminated") or dig(cs, "lastState", "terminated") or {}
        return cs.get("name"), restarts, term
    return None


def _waiting_message(status: Obj) -> str | None:
    for cs in (status.get("initContainerStatuses") or []) + (status.get("containerStatuses") or []):
        if msg := dig(cs, "state", "waiting", "message"):
            return msg[:500]
    return None


def _problem(severity: str, reason: str, message: str | None, since: datetime | None) -> Obj:
    return {
        "severity": severity,
        "reason": reason,
        "message": message[:500] if message else None,
        "since": since.isoformat().replace("+00:00", "Z") if since else None,
    }


# --------------------------------------------------------------------------- nodes

_PROVIDERS = {
    "aws": "aws", "gce": "gcp", "azure": "azure", "kind": "kind", "k3s": "k3s",
    "openstack": "openstack", "vsphere": "vsphere", "digitalocean": "digitalocean",
    "hcloud": "hetzner", "linode": "linode", "ibm": "ibm", "oci": "oracle",
    "equinixmetal": "equinix", "kubevirt": "kubevirt", "proxmox": "proxmox",
}  # fmt: skip
_POOL_LABELS = (
    "eks.amazonaws.com/nodegroup",
    "alpha.eksctl.io/nodegroup-name",
    "karpenter.sh/nodepool",
    "cloud.google.com/gke-nodepool",
    "kubernetes.azure.com/agentpool",
    "agentpool",
    "node.kubernetes.io/pool",
)
_PRESSURES = ("MemoryPressure", "DiskPressure", "PIDPressure", "NetworkUnavailable")


@deriver("", "Node")
def node(obj: Obj, now: datetime) -> dict[str, Any]:
    labels = dig(obj, "metadata", "labels", default={})
    status = obj.get("status") or {}
    provider_id = dig(obj, "spec", "providerID", default="")
    scheme = provider_id.split("://", 1)[0] if "://" in provider_id else ""

    roles = sorted(
        {k.split("/", 1)[1] for k in labels if k.startswith("node-role.kubernetes.io/")}
        | ({labels["kubernetes.io/role"]} if "kubernetes.io/role" in labels else set())
    )
    ready = condition(obj, "Ready")
    state = {"True": "Ready", "False": "NotReady"}.get((ready or {}).get("status"), "Unknown")
    if dig(obj, "spec", "unschedulable"):
        state += ",SchedulingDisabled"

    addresses = {a.get("type"): a.get("address") for a in status.get("addresses") or []}
    capacity, allocatable = status.get("capacity") or {}, status.get("allocatable") or {}
    return {
        "status": state,
        "roles": _join(roles),
        "pressure": _join(
            [p for p in _PRESSURES if (condition(obj, p) or {}).get("status") == "True"]
        ),
        "internal_ip": addresses.get("InternalIP"),
        "external_ip": addresses.get("ExternalIP"),
        "provider": _PROVIDERS.get(scheme, scheme or None),
        "instance_type": labels.get("node.kubernetes.io/instance-type")
        or labels.get("beta.kubernetes.io/instance-type"),
        "zone": labels.get("topology.kubernetes.io/zone")
        or labels.get("failure-domain.beta.kubernetes.io/zone"),
        "region": labels.get("topology.kubernetes.io/region"),
        "node_pool": next((labels[k] for k in _POOL_LABELS if k in labels), None),
        "cpu_capacity_m": millicores(capacity.get("cpu")),
        "cpu_allocatable_m": millicores(allocatable.get("cpu")),
        "mem_capacity_bytes": bytes_(capacity.get("memory")),
        "mem_allocatable_bytes": bytes_(allocatable.get("memory")),
        "pods_capacity": int(quantity(capacity.get("pods")) or 0) or None,
    }


# --------------------------------------------------------------------------- workloads


def _replicas(desired, ready, available, updated) -> dict[str, Any]:
    desired, ready, available, updated = (int(v or 0) for v in (desired, ready, available, updated))
    return {
        "desired": desired,
        "ready_replicas": ready,
        "available": available,
        "updated": updated,
        "healthy": int(ready >= desired and available >= desired and updated >= desired),
    }


@deriver("apps", "Deployment")
def deployment(obj: Obj, now: datetime) -> dict[str, Any]:
    spec, st = obj.get("spec") or {}, obj.get("status") or {}
    return {
        **_replicas(
            spec.get("replicas", 1),
            st.get("readyReplicas"),
            st.get("availableReplicas"),
            st.get("updatedReplicas"),
        ),
        "paused": int(bool(spec.get("paused"))),
        "images": template_images(dig(spec, "template", "spec")),
    }


@deriver("apps", "StatefulSet")
def statefulset(obj: Obj, now: datetime) -> dict[str, Any]:
    spec, st = obj.get("spec") or {}, obj.get("status") or {}
    return {
        **_replicas(
            spec.get("replicas", 1),
            st.get("readyReplicas"),
            st.get("availableReplicas", st.get("readyReplicas")),
            st.get("updatedReplicas"),
        ),
        "images": template_images(dig(spec, "template", "spec")),
    }


@deriver("apps", "DaemonSet")
def daemonset(obj: Obj, now: datetime) -> dict[str, Any]:
    spec, st = obj.get("spec") or {}, obj.get("status") or {}
    return {
        **_replicas(
            st.get("desiredNumberScheduled"),
            st.get("numberReady"),
            st.get("numberAvailable"),
            st.get("updatedNumberScheduled"),
        ),
        "images": template_images(dig(spec, "template", "spec")),
    }


@deriver("apps", "ReplicaSet")
def replicaset(obj: Obj, now: datetime) -> dict[str, Any]:
    return {"images": template_images(dig(obj, "spec", "template", "spec"))}


@deriver("batch", "Job")
def job(obj: Obj, now: datetime) -> dict[str, Any]:
    failed = condition(obj, "Failed")
    return {
        "images": template_images(dig(obj, "spec", "template", "spec")),
        "complete": int((condition(obj, "Complete") or {}).get("status") == "True"),
        "failed": int((failed or {}).get("status") == "True"),
        "failed_reason": (failed or {}).get("reason"),
    }


@deriver("batch", "CronJob")
def cronjob(obj: Obj, now: datetime) -> dict[str, Any]:
    return {"images": template_images(dig(obj, "spec", "jobTemplate", "spec", "template", "spec"))}


# --------------------------------------------------------------------------- storage


@deriver("", "PersistentVolumeClaim")
def pvc(obj: Obj, now: datetime) -> dict[str, Any]:
    return {
        "requested_bytes": bytes_(dig(obj, "spec", "resources", "requests", "storage")),
        "capacity_bytes": bytes_(dig(obj, "status", "capacity", "storage")),
    }


@deriver("", "PersistentVolume")
def pv(obj: Obj, now: datetime) -> dict[str, Any]:
    return {"capacity_bytes": bytes_(dig(obj, "spec", "capacity", "storage"))}


# --------------------------------------------------------------------------- flux


def flux(obj: Obj) -> dict[str, Any]:
    """Flux has no single 'last reconciled' timestamp; take the latest of the signals."""
    status = obj.get("status") or {}
    candidates = [
        (condition(obj, "Ready") or {}).get("lastTransitionTime"),
        status.get("lastHandledReconcileAt"),
        dig(status, "artifact", "lastUpdateTime"),
        dig(status, "history", 0, "lastDeployed"),
    ]
    times = [t for t in map(parse_time, candidates) if t]
    return {
        "last_reconciled_at": max(times).isoformat().replace("+00:00", "Z") if times else None,
    }

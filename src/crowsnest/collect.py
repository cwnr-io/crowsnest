"""The collector: connect to one cluster, list resources, sanitize, emit.

Pure "dumb agent" logic: no storage, no interpretation. Results are streamed via
`emit` one resource at a time so memory stays bounded by the largest resource type.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterator
from typing import Any

from kubernetes.client.exceptions import ApiException

from crowsnest.kube import (
    ApiResource,
    Discovery,
    KubeClient,
    classify_cluster_error,
    classify_resource_error,
)
from crowsnest.model import (
    ClusterResult,
    ClusterStatus,
    ClusterTarget,
    ResourceResult,
    ResourceSpec,
    ResourceStatus,
    utcnow,
)
from crowsnest.sanitize import sanitize

log = logging.getLogger(__name__)

Emit = Callable[[ResourceResult], None]


def collect_cluster(target: ClusterTarget, specs: list[ResourceSpec], emit: Emit) -> ClusterResult:
    """Scan one cluster. Never raises: every failure becomes a status on the result."""
    started = utcnow()

    def result(status: ClusterStatus, **kw: Any) -> ClusterResult:
        return ClusterResult(
            name=target.name,
            labels=target.labels,
            status=status,
            started_at=started,
            finished_at=utcnow(),
            **kw,
        )

    try:
        client = KubeClient(target)
    except Exception as exc:
        status, error = classify_cluster_error(exc)
        return result(status, error=error)

    with client:
        try:
            version = client.version().get("gitVersion")
        except Exception as exc:
            status, error = classify_cluster_error(exc)
            return result(status, error=error, api_server=client.server)

        log.info("%s: connected (%s, %s)", target.name, client.server, version)
        discovery = Discovery(client)
        summaries = []
        for spec in specs:
            res = collect_resource(client, discovery, spec)
            log.debug("%s: %s -> %s (%d)", target.name, spec, res.status, res.count)
            emit(res)
            summaries.append(res.summary())

    failed = [s for s in summaries if s.status.failed]
    if not failed:
        status, error = ClusterStatus.OK, None
    else:
        status = ClusterStatus.FAILED if len(failed) == len(summaries) else ClusterStatus.PARTIAL
        error = "; ".join(f"{s.kind}: {s.error}" for s in failed[:5])
    return result(
        status,
        error=error,
        server_version=version,
        api_server=client.server,
        resources=summaries,
    )


def collect_resource(
    client: KubeClient, discovery: Discovery, spec: ResourceSpec
) -> ResourceResult:
    started = time.monotonic()

    def result(status: ResourceStatus, **kw: Any) -> ResourceResult:
        return ResourceResult(
            group=spec.group,
            kind=spec.kind,
            status=status,
            duration_s=round(time.monotonic() - started, 3),
            **kw,
        )

    try:
        api = discovery.resolve(spec)
        if api is None:
            return result(ResourceStatus.NOT_INSTALLED, version=spec.version)
        if not api.listable:
            return result(ResourceStatus.ERROR, version=api.version, error="not listable")
        items = [sanitize(item, spec.group, spec.kind) for item in list_all(client, api)]
    except Exception as exc:
        status, error = classify_resource_error(exc)
        return result(status, version=spec.version, error=error)
    return result(ResourceStatus.OK, version=api.version, items=items, count=len(items))


def list_all(client: KubeClient, api: ApiResource) -> list[dict[str, Any]]:
    """LIST across all namespaces, following `continue` tokens.

    A continue token expires after ~5 minutes (etcd compaction) and the server answers
    410 Gone; for very large or slow lists the whole list is then restarted once."""
    try:
        return list(_pages(client, api))
    except ApiException as exc:
        if exc.status != 410:
            raise
        log.info("%s: continue token expired listing %s; restarting", client.target.name, api.kind)
        return list(_pages(client, api))


def _pages(client: KubeClient, api: ApiResource) -> Iterator[dict[str, Any]]:
    token: str | None = None
    while True:
        page = client.get(api.list_path, {"limit": client.target.page_size, "continue": token})
        for item in page.get("items") or []:
            # List items omit apiVersion/kind.
            item["apiVersion"] = api.api_version
            item["kind"] = api.kind
            yield item
        token = (page.get("metadata") or {}).get("continue")
        if not token:
            return

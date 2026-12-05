"""SQLite sink: one file, browsable with Datasette, VisiData, Harlequin or sqlite3.

Semantics per (cluster, resource type):
  ok             -> replace all rows of that type with the fresh set
  not_installed  -> delete rows of that type (the API is gone)
  forbidden/error-> keep previous rows (stale beats missing); record the error
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from importlib.resources import files
from pathlib import Path
from typing import Any

from crowsnest.derive import derive
from crowsnest.model import (
    ClusterResult,
    ClusterStatus,
    ClusterTarget,
    ResourceResult,
    ResourceStatus,
    ScanReport,
)

SCHEMA_VERSION = 1
_SQL = files("crowsnest.sinks") / "sql"

# Statuses where the cluster API answered, so its data is current.
_REACHED = {ClusterStatus.OK, ClusterStatus.PARTIAL, ClusterStatus.FAILED}


def _ts(value: datetime | None) -> str | None:
    return value.isoformat(timespec="seconds").replace("+00:00", "Z") if value else None


def _json(value: Any) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


# Generated columns need 3.31; JSON is via json_extract() (not ->>, which needs 3.38)
# so stock Ubuntu 22.04 (3.37) and RHEL 9 (3.34) work.
MIN_SQLITE = (3, 31, 0)


def connect(path: Path | str) -> sqlite3.Connection:
    """Open (and create or upgrade) a Crowsnest database."""
    if sqlite3.sqlite_version_info < MIN_SQLITE:
        need = ".".join(map(str, MIN_SQLITE))
        raise RuntimeError(f"crowsnest needs SQLite >= {need}, found {sqlite3.sqlite_version}")
    path = Path(path)
    if not path.exists():  # objects may reveal internals: owner-only by default
        path.touch(mode=0o600)
    conn = sqlite3.connect(path, isolation_level=None)  # explicit transactions only
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, SCHEMA_VERSION):
        raise RuntimeError(
            f"{path}: schema version {version}, expected {SCHEMA_VERSION}; use a new database file"
        )
    _script(
        conn, _SQL.joinpath("schema.sql").read_text(), f"PRAGMA user_version = {SCHEMA_VERSION};"
    )
    apply_views(conn)
    return conn


def apply_views(conn: sqlite3.Connection) -> None:
    """Drop and re-create all views, so views.sql is always the source of truth."""
    views = conn.execute("SELECT name FROM sqlite_master WHERE type = 'view'").fetchall()
    drops = "".join(f'DROP VIEW "{name}";\n' for (name,) in views)
    _script(conn, drops, _SQL.joinpath("views.sql").read_text())


def _script(conn: sqlite3.Connection, *parts: str) -> None:
    """Run SQL scripts atomically. (executescript() commits any open transaction
    first, so the transaction has to live inside the script itself.)"""
    try:
        conn.executescript("BEGIN IMMEDIATE;\n" + "\n".join(parts) + "\nCOMMIT;")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


_INSERT_OBJECT = """
INSERT INTO objects (cluster, api_group, api_version, kind, namespace, name, uid, labels,
                     created_at, ready, ready_reason, ready_since, owner_kind, owner_name,
                     owner_uid, derived, body, scan_id, scanned_at)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT (cluster, uid) DO UPDATE SET
    api_group = excluded.api_group, api_version = excluded.api_version, kind = excluded.kind,
    namespace = excluded.namespace, name = excluded.name, labels = excluded.labels,
    created_at = excluded.created_at, ready = excluded.ready, ready_reason = excluded.ready_reason,
    ready_since = excluded.ready_since, owner_kind = excluded.owner_kind,
    owner_name = excluded.owner_name, owner_uid = excluded.owner_uid, derived = excluded.derived,
    body = excluded.body, scan_id = excluded.scan_id, scanned_at = excluded.scanned_at
"""


class SQLiteSink:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self.conn = connect(self.path)
        self.scan_id: int | None = None
        self.configured: set[tuple[str, str]] = set()

    # -- Sink protocol --------------------------------------------------------

    def begin(self, report: ScanReport) -> None:
        self.configured = {s.key for s in report.resources}
        with transaction(self.conn) as c:
            cur = c.execute("INSERT INTO scans (started_at) VALUES (?)", (_ts(report.started_at),))
            self.scan_id = cur.lastrowid

    def write_resource(self, target: ClusterTarget, result: ResourceResult) -> None:
        now = result.collected_at  # time-based facts are relative to collection time
        with transaction(self.conn) as c:
            if result.status in (ResourceStatus.OK, ResourceStatus.NOT_INSTALLED):
                c.execute(
                    "DELETE FROM objects WHERE cluster = ? AND api_group = ? AND kind = ?",
                    (target.name, result.group, result.kind),
                )
            if result.status is ResourceStatus.OK:
                ips: list[tuple[str, str, str, str]] = []
                c.executemany(_INSERT_OBJECT, self._rows(target.name, result, now, ips))
                c.executemany("INSERT OR IGNORE INTO object_ips VALUES (?, ?, ?, ?)", ips)
            c.execute(
                """
                INSERT INTO resources (cluster, api_group, kind, version, status, error, count,
                                       scanned_at, duration_s)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (cluster, api_group, kind) DO UPDATE SET
                    version = coalesce(excluded.version, resources.version),
                    status = excluded.status, error = excluded.error,
                    -- on failure keep the count of the rows we still hold
                    count = CASE WHEN excluded.status IN ('ok', 'not_installed')
                                 THEN excluded.count ELSE resources.count END,
                    scanned_at = excluded.scanned_at, duration_s = excluded.duration_s
                """,
                (
                    target.name,
                    result.group,
                    result.kind,
                    result.version,
                    result.status.value,
                    result.error,
                    result.count,
                    _ts(now),
                    result.duration_s,
                ),
            )

    def write_cluster(self, target: ClusterTarget, result: ClusterResult) -> None:
        reached = result.status in _REACHED
        with transaction(self.conn) as c:
            self._prune_unconfigured(c, result.name)
            node_count, provider = c.execute(
                """
                SELECT count(*),
                       (SELECT json_extract(derived, '$.provider') FROM objects
                         WHERE cluster = :c AND api_group = '' AND kind = 'Node'
                         GROUP BY 1 ORDER BY count(*) DESC LIMIT 1)
                  FROM objects WHERE cluster = :c AND api_group = '' AND kind = 'Node'
                """,
                {"c": result.name},
            ).fetchone()
            c.execute(
                """
                INSERT INTO clusters (name, labels, status, error, k8s_version, api_server,
                                      provider, node_count, last_scan_id, last_scanned_at,
                                      last_success_at, duration_s)
                VALUES (:name, :labels, :status, :error, :version, :server, :provider, :nodes,
                        :scan_id, :scanned_at, :success_at, :duration)
                ON CONFLICT (name) DO UPDATE SET
                    labels = excluded.labels, status = excluded.status, error = excluded.error,
                    k8s_version = coalesce(excluded.k8s_version, clusters.k8s_version),
                    api_server = coalesce(excluded.api_server, clusters.api_server),
                    provider = coalesce(excluded.provider, clusters.provider),
                    node_count = excluded.node_count,
                    last_scan_id = excluded.last_scan_id,
                    last_scanned_at = excluded.last_scanned_at,
                    last_success_at = coalesce(excluded.last_success_at, clusters.last_success_at),
                    duration_s = excluded.duration_s
                """,
                {
                    "name": result.name,
                    "labels": _json(result.labels),
                    "status": result.status.value,
                    "error": result.error,
                    "version": result.server_version,
                    "server": result.api_server,
                    "provider": provider,
                    "nodes": node_count,
                    "scan_id": self.scan_id,
                    "scanned_at": _ts(result.finished_at),
                    "success_at": _ts(result.finished_at) if reached else None,
                    "duration": round(result.duration_s, 2),
                },
            )

    def finish(self, report: ScanReport) -> None:
        with transaction(self.conn) as c:
            c.execute(
                "UPDATE scans SET finished_at = ?, cluster_count = ?, ok_count = ? WHERE id = ?",
                (
                    _ts(report.finished_at),
                    len(report.clusters),
                    sum(1 for r in report.clusters if r.status.healthy),
                    self.scan_id,
                ),
            )
        self.conn.execute("PRAGMA optimize")

    def close(self) -> None:
        self.conn.close()

    # -- helpers --------------------------------------------------------------

    def _prune_unconfigured(self, c: sqlite3.Connection, cluster: str) -> None:
        """Drop rows of resource types no longer in the config, so they cannot pose
        as current data. (Clusters removed from the config are left alone: another
        config may own them.)"""
        if not self.configured:
            return
        keep = ",".join("(?, ?)" for _ in self.configured)
        params = [cluster, *(v for key in sorted(self.configured) for v in key)]
        for table in ("objects", "resources"):
            c.execute(
                f"DELETE FROM {table} "
                f"WHERE cluster = ? AND (api_group, kind) NOT IN (VALUES {keep})",
                params,
            )

    def _rows(
        self,
        cluster: str,
        result: ResourceResult,
        now: datetime,
        ips: list[tuple[str, str, str, str]],
    ) -> Iterator[tuple]:
        """Object rows; IP rows are appended to `ips` as a side output."""
        for obj in _dedupe(result.items):
            meta = obj.get("metadata") or {}
            facts = derive(obj, result.group, result.kind, now)
            ips.extend((cluster, meta["uid"], ip, role) for ip, role in facts.ips)
            yield (
                cluster,
                result.group,
                obj.get("apiVersion"),
                result.kind,
                meta.get("namespace"),
                meta.get("name"),
                meta["uid"],
                _json(meta.get("labels") or {}),
                meta.get("creationTimestamp"),
                facts.ready,
                facts.ready_reason,
                facts.ready_since,
                facts.owner_kind,
                facts.owner_name,
                facts.owner_uid,
                _json(facts.derived),
                _json(obj),
                self.scan_id,
                _ts(now),
            )


def _dedupe(items: Iterable[dict[str, Any]]) -> Iterator[dict[str, Any]]:
    """Paginated LISTs can repeat an object across pages; keep the last copy. Objects
    without a uid (should not happen for real API objects) are skipped."""
    by_uid = {uid: o for o in items if (uid := (o.get("metadata") or {}).get("uid"))}
    return iter(by_uid.values())

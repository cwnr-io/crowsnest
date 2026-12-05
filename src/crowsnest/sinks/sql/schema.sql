-- Crowsnest SQLite schema. Timestamps are ISO-8601 UTC strings ('2026-12-05T10:00:00Z').
-- JSON columns are stored as text so every SQLite tool can read them.

CREATE TABLE IF NOT EXISTS scans (
    id            INTEGER PRIMARY KEY,
    started_at    TEXT NOT NULL,
    finished_at   TEXT,
    cluster_count INTEGER,
    ok_count      INTEGER
);

CREATE TABLE IF NOT EXISTS clusters (
    name            TEXT PRIMARY KEY,
    labels          TEXT NOT NULL DEFAULT '{}',   -- JSON, from the scan config
    status          TEXT NOT NULL,                -- ok | partial | failed | unreachable | timeout | ...
    error           TEXT,
    k8s_version     TEXT,
    api_server      TEXT,
    provider        TEXT,                         -- most common node provider
    node_count      INTEGER,
    last_scan_id    INTEGER REFERENCES scans(id),
    last_scanned_at TEXT,
    last_success_at TEXT,                         -- last scan that reached the cluster
    duration_s      REAL
);

-- Outcome of the last attempt per (cluster, resource type).
CREATE TABLE IF NOT EXISTS resources (
    cluster     TEXT NOT NULL,
    api_group   TEXT NOT NULL,
    kind        TEXT NOT NULL,
    version     TEXT,
    status      TEXT NOT NULL,                    -- ok | not_installed | forbidden | error
    error       TEXT,
    count       INTEGER NOT NULL DEFAULT 0,
    scanned_at  TEXT NOT NULL,
    duration_s  REAL,
    PRIMARY KEY (cluster, api_group, kind)
);

CREATE TABLE IF NOT EXISTS objects (
    cluster      TEXT NOT NULL,
    api_group    TEXT NOT NULL,
    api_version  TEXT NOT NULL,
    kind         TEXT NOT NULL,
    namespace    TEXT,                            -- NULL for cluster-scoped
    name         TEXT NOT NULL,
    uid          TEXT NOT NULL,
    labels       TEXT NOT NULL DEFAULT '{}',      -- JSON
    created_at   TEXT,
    -- generic facts, filled by crowsnest.derive
    ready        TEXT,                            -- Ready condition: True | False | Unknown
    ready_reason TEXT,
    ready_since  TEXT,
    owner_kind   TEXT,                            -- controller ownerReference
    owner_name   TEXT,
    owner_uid    TEXT,
    derived      TEXT NOT NULL DEFAULT '{}',      -- JSON, kind-specific facts
    body         TEXT NOT NULL,                   -- JSON, the sanitized object
    scan_id      INTEGER NOT NULL,
    scanned_at   TEXT NOT NULL,
    -- hot fields, extracted on the fly
    phase        TEXT GENERATED ALWAYS AS (json_extract(body, '$.status.phase')) VIRTUAL,
    node_name    TEXT GENERATED ALWAYS AS (json_extract(body, '$.spec.nodeName')) VIRTUAL,
    PRIMARY KEY (cluster, uid)
);

-- Every IP an object answers on (pod, service, node, LB, gateway). Not unique.
CREATE TABLE IF NOT EXISTS object_ips (
    cluster TEXT NOT NULL,
    uid     TEXT NOT NULL,
    ip      TEXT NOT NULL,
    role    TEXT NOT NULL,   -- pod | pod-host-network | cluster-ip | external-ip
                             -- | load-balancer | internal-ip | gateway
    PRIMARY KEY (cluster, uid, ip, role),
    FOREIGN KEY (cluster, uid) REFERENCES objects (cluster, uid) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS object_ips_ip ON object_ips (ip);

CREATE INDEX IF NOT EXISTS objects_kind_ns_name  ON objects (kind, namespace, name);
CREATE INDEX IF NOT EXISTS objects_cluster_kind  ON objects (cluster, api_group, kind, namespace);
CREATE INDEX IF NOT EXISTS objects_group_kind    ON objects (api_group, kind);
CREATE INDEX IF NOT EXISTS objects_name          ON objects (name);
CREATE INDEX IF NOT EXISTS objects_kind_phase    ON objects (kind, phase);
CREATE INDEX IF NOT EXISTS objects_node          ON objects (cluster, node_name) WHERE node_name IS NOT NULL;
CREATE INDEX IF NOT EXISTS objects_ready         ON objects (ready, kind) WHERE ready IS NOT NULL;
CREATE INDEX IF NOT EXISTS objects_owner         ON objects (cluster, owner_uid) WHERE owner_uid IS NOT NULL;

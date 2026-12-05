# crowsnest

Know what runs where across your Kubernetes clusters, and in what state.

`crowsnest scan` reads one YAML config, scans many clusters **in parallel**, once, and writes
everything into a single **SQLite** file. You browse that file with whatever you like:
[Datasette](https://datasette.io), [VisiData](https://visidata.org),
[Harlequin](https://harlequin.sh) or `sqlite3`. It collects object **state**, not metrics.

## Quick start

Requires Python ≥ 3.10 and SQLite ≥ 3.31 (the system library Python uses). Tested on Python 3.10 with Debian 12 (SQLite 3.40) and Ubuntu 22.04 (SQLite 3.37), and on Python 3.14.

```bash
uv sync                                   # or: python -m venv .venv && pip install -e .
cp crowsnest.example.yaml crowsnest.yaml  # list your clusters
uv run crowsnest validate crowsnest.yaml
uv run crowsnest scan crowsnest.yaml --db crowsnest.db
datasette crowsnest.db                    # or: vd crowsnest.db / harlequin -a sqlite crowsnest.db
```

```
Scanning 3 cluster(s) for 31 resource types, 3 at a time
  ● dev          ok             2.1s  1874 objects
  ● prod-eu      partial        6.8s  9120 objects
  ● edge-1       unreachable    3.0s  [Errno 111] Connection refused
```

The exit code is `0` if every cluster is `ok`, `1` if any cluster failed or was partial, and `2` for config errors.

## Commands

| Command | What it does |
|---|---|
| `crowsnest scan CONFIG [--db F] [-p N] [--only NAME] [-l SELECTOR] [--report F] [--dry-run]` | scan clusters once and write the results to SQLite; a live progress display appears in a terminal |
| `-p N` | clusters scanned at once; default `defaults.parallel` in the config (8 if unset) |
| `crowsnest validate CONFIG [-l SELECTOR]` | check the config; with `-l`, show which clusters match |

Rescan a subset by config labels, using Kubernetes selector syntax (repeat `-l` to AND):
`-l region=EMEA`, `-l 'environment in (prod,staging)'`, `-l kind!=k3s`, `-l '!tier'`.
Only the matched clusters are replaced in the DB; the others keep their last scan.
| `crowsnest validate CONFIG` | show the resolved clusters and resource list |
| `crowsnest discover CONFIG -c NAME [--selected-only]` | list what a cluster serves and mark what is selected (useful for finding CRD group/kind) |

## Config

See [`crowsnest.example.yaml`](crowsnest.example.yaml). Things to know:

- **Presets**: `core`, `storage`, `network`, `gateway-api`, `flux` and `cert-manager`. You can add any other
  resource or CRD under `resources:`, and remove entries with `exclude:`.
- **Versions are optional.** Each cluster's preferred version is used, so one config works across
  clusters running different Flux or Gateway API releases.
- **CRDs that aren't installed** are recorded as `not_installed`. That is not an error.
- **Required cluster labels**: every cluster must have `region`, `environment`, `ecosystem`, `zone` and `kind`, after merging `defaults.labels`. Otherwise the config is rejected. Change the list with `required_labels:`. Other labels are free-form and end up in `clusters.labels`.
- **Filter columns**: every view gets `environment`, `region`, `zone`, `ecosystem`, `cluster_kind` and `k8s_version`. The label `kind` becomes `cluster_kind` because `kind` is already the object kind, and the node's own topology zone is `node_zone`.
- **Authentication**: anything a kubeconfig can do (tokens, client certs, `exec` plugins such as
  `aws eks get-token`), plus `in_cluster: true`.

## What is collected

- Every object of the selected types, cluster-wide.
- `metadata.managedFields` and the `last-applied-configuration` annotation are removed.
- **Values that commonly hold credentials are redacted in the collector**, before anything is stored. Keys are kept.
  - Secret `data` and `stringData`.
  - Literal `env[].value` anywhere in a spec: pods, workload templates, and CRDs that embed pod templates. `valueFrom` references are kept.
  - Flux HelmRelease `spec.values` and Kustomization `spec.postBuild.substitute`.
- The database file is created with mode `0600`.
- Resource types you remove from the config are pruned from the database on the next scan of each cluster.

The scanner needs only `get`/`list` permissions on the selected resources.

How a rescan updates the data:

| Outcome for a resource type | Effect on its stored rows |
|---|---|
| `ok` | replaced with the fresh set (deleted objects disappear) |
| `not_installed` | removed |
| `forbidden` / `error` | **kept** (stale beats missing); the error is recorded in `resources` |
| cluster unreachable | all rows kept; `clusters.status` and `last_success_at` show how old they are |

## Database

SQL uses `json_extract(col, '$.path')` rather than `col ->> '$.path'`, because the operators need SQLite 3.38. Ad-hoc queries can use either if your SQLite is newer.

Tables: `clusters`, `resources` (last outcome per cluster × type), `objects` (one row per object,
with the full sanitized JSON in `body`), and `scans`.

| View | Answers |
|---|---|
| `v_clusters` | per cluster: status, version, provider, node/pod counts, critical/warning counts, data age |
| `v_problems` | everything that needs attention, across clusters (severity, kind, reason, message, since) |
| `v_pods` | kubectl-style status, ready x/y, restarts, node, owning **workload** (Deployment/CronJob/...), requests/limits |
| `v_images` | which image/tag/digest runs where (cluster × namespace × workload × container) |
| `v_image_tags` | one row per repository:tag across the fleet: clusters, workloads, pods, digests (version drift) |
| `v_ips` | **find by IP**: pod IPs, service cluster/external/LB IPs, node IPs, ingress/gateway addresses. Not unique, by nature. Prefix search uses an index: `WHERE ip GLOB '10.244.1.*'` |
| `v_nodes` | readiness, pressure, roles, versions, pool/zone/instance type, capacity vs **requested** |
| `v_workloads` | Deployments/StatefulSets/DaemonSets: desired/ready/available/updated, images |
| `v_pvcs`, `v_pvs` | phase, class, size, bound volume, which pods use the claim |
| `v_services`, `v_exposure`, `v_gateways` | service ports, LB addresses; hostname → Ingress/Route → Service |
| `v_flux` | Ready, suspended, revision, source, chart/version, last reconcile |
| `v_certificates` | DNS names, issuer, Ready, expiry, days left |
| `v_objects` | every object without the body, for search |

`v_problems` rules, briefly:
- **Pods**: CrashLoop, image pull, config errors, Failed, Pending or NotReady for more than 5 minutes, OOMKilled in the last 24 hours, stuck Terminating.
- **Nodes**: NotReady or under pressure.
- **PVCs**: Lost, or Pending for more than 5 minutes. A Pending claim is ignored when its storage class is `WaitForFirstConsumer` and no pod uses it yet.
- **Workloads and Jobs**: unavailable workloads, failed Jobs.
- **Flux**:
  - Not Ready is always a problem. The exception is OCI HelmRepositories, which never report Ready.
  - Suspended and Ready is fine, unless the object hasn't reconciled for more than 7 days.
- **Certificates**:
  - not Ready
  - expired
  - past `renewalTime` by more than 1 hour (cert-manager failed to renew)
- **Gateway API**: Gateways or routes not Accepted, Programmed or ResolvedRefs.
- **Clusters**: not `ok`.

Example queries:

```sql
-- Which versions of an image run where?
SELECT cluster, namespace, workload_name, tag, sum(pod_count) FROM v_images
WHERE repository = 'acme/api' GROUP BY 1, 2, 3, 4;

-- Most requested nodes
SELECT cluster, name, cpu_requested_pct, mem_requested_pct FROM v_nodes ORDER BY cpu_requested_pct DESC;

-- Anything with a label
SELECT cluster, kind, namespace, name FROM v_objects WHERE json_extract(labels, '$.team') = 'payments';
```

## Architecture

```
config.py ──► scanner.py ──(threads)──► collect.py ──► kube/ (raw GET+JSON, discovery, errors)
                  │                          │ sanitize.py (at the edge)
                  │◄──── ResourceResult ─────┘
                  ▼
              sinks/ (single writer)  ──► sqlite.py + derive.py + sql/{schema,views}.sql
```

The parts are separated so the collector can move to remote agents later:

- **The collector is dumb.** It does GET/LIST, pagination and sanitizing, with no storage and no
  interpretation. Its output (`ResourceResult`, `ClusterResult` in `model.py`) is plain
  JSON-serializable data. That is the contract a future Go agent would send over the wire.
- **Interpretation lives in the sink.** `derive.py` computes pod status, quantities and image
  parsing, and `views.sql` turns that into answers. Adding an HTTP sink (pushing to an
  ingestion API) does not change the collector.
- **One writer.** Workers stream results through a bounded queue to the caller thread. Sinks
  never need locking, and a slow sink applies backpressure to the workers.

## Demo playground

```bash
demo/up.sh        # kind clusters on 1.37 / 1.33 / 1.30 with Flux, cert-manager, Gateway API
                  # and deliberately broken workloads, plus 2 unscannable entries
crowsnest scan demo/crowsnest.yaml --db demo/crowsnest.db
datasette demo/crowsnest.db -m demo/datasette.yaml   # titles, facets, saved queries
demo/down.sh
```

Host notes:
- **Several kind clusters** exhaust the default inotify limits. Raise them with
  `sudo sysctl -w fs.inotify.max_user_instances=512 fs.inotify.max_user_watches=524288`.
- **Kubelet ≥ 1.36 on Docker over ZFS/btrfs** cannot stat its root filesystem. The script
  disables `localStorageCapacityIsolation` to work around this.

## Development

```bash
uv sync
uv run pytest            # unit + SQLite view tests (no cluster needed)
uv run ruff check .
tests/e2e/run.sh         # real kind cluster + an unreachable one (needs docker, kind)
```

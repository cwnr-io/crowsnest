-- Crowsnest views. Re-created on every open, so editing this file is all it takes.
-- Interpretation that is awkward in SQL (pod status, quantities, image parsing)
-- lives in crowsnest/derive.py and arrives here via `objects.derived`.

-- ------------------------------------------------------------------ cluster dimensions
-- The required cluster labels as columns, joined onto every object view so any view
-- can be filtered by environment / region / zone / ecosystem / cluster kind / version.
-- (Label `kind` is `cluster_kind` here: `kind` is already the object's kind.)
CREATE VIEW v_cluster_dims AS
SELECT
    name                       AS cluster,
    json_extract(labels, '$.environment') AS environment,
    json_extract(labels, '$.region') AS region,
    json_extract(labels, '$.zone') AS zone,
    json_extract(labels, '$.ecosystem') AS ecosystem,
    json_extract(labels, '$.kind') AS cluster_kind,
    k8s_version
FROM clusters;

-- ------------------------------------------------------------------ all objects
CREATE VIEW v_objects AS
SELECT base.*, d.environment, d.region, d.zone, d.ecosystem, d.cluster_kind, d.k8s_version
FROM (
    SELECT cluster, kind, api_version, namespace, name, ready, ready_reason,
           owner_kind, owner_name, labels, created_at, uid, scanned_at
    FROM objects
) base
LEFT JOIN v_cluster_dims d ON d.cluster = base.cluster;

-- ------------------------------------------------------------------ IPs
-- Find by IP. Not unique by nature: IPs are reused after pods die, hostNetwork pods
-- share their node's IP, and clusters may overlap. Prefix search uses the index:
--   SELECT * FROM v_ips WHERE ip GLOB '10.244.1.*'
CREATE VIEW v_ips AS
SELECT base.*, d.environment, d.region, d.zone, d.ecosystem, d.cluster_kind, d.k8s_version
FROM (
    SELECT
        i.ip,
        i.cluster,
        o.kind,
        o.namespace,
        o.name,
        i.role,
        CASE o.kind
            WHEN 'Pod'     THEN json_extract(o.derived, '$.status')
            WHEN 'Node'    THEN json_extract(o.derived, '$.status')
            WHEN 'Service' THEN json_extract(o.body, '$.spec.type')
            ELSE o.ready
        END          AS status,
        o.node_name  AS node,
        o.created_at,
        o.uid,
        o.scanned_at
    FROM object_ips i
    JOIN objects o ON o.cluster = i.cluster AND o.uid = i.uid
) base
LEFT JOIN v_cluster_dims d ON d.cluster = base.cluster;

-- ------------------------------------------------------------------ pods
CREATE VIEW v_pods AS
SELECT base.*, d.environment, d.region, d.zone, d.ecosystem, d.cluster_kind, d.k8s_version
FROM (
    SELECT
        p.cluster,
        p.namespace,
        p.name,
        json_extract(p.derived, '$.status')                    AS status,
        p.phase,
        (json_extract(p.derived, '$.ready_containers')) || '/' || (json_extract(p.derived, '$.total_containers')) AS ready,
        json_extract(p.derived, '$.ready_containers')          AS ready_containers,
        json_extract(p.derived, '$.total_containers')          AS total_containers,
        json_extract(p.derived, '$.restarts')                  AS restarts,
        json_extract(p.derived, '$.last_restart_at')           AS last_restart_at,
        json_extract(p.derived, '$.last_termination_reason')   AS last_termination_reason,
        p.node_name                                            AS node,
        json_extract(p.body, '$.status.podIP')                 AS pod_ip,
        -- Walk Pod -> ReplicaSet -> Deployment and Pod -> Job -> CronJob. If ReplicaSets
        -- were not collected, fall back to stripping the pod-template-hash suffix.
        CASE
            WHEN o.owner_kind IS NOT NULL THEN o.owner_kind
            WHEN p.owner_kind = 'ReplicaSet' AND o.uid IS NULL
                 AND json_extract(p.labels, '$."pod-template-hash"') IS NOT NULL THEN 'Deployment'
            ELSE coalesce(p.owner_kind, 'Pod')
        END                                                    AS workload_kind,
        CASE
            WHEN o.owner_name IS NOT NULL THEN o.owner_name
            WHEN p.owner_kind = 'ReplicaSet' AND o.uid IS NULL
                 AND json_extract(p.labels, '$."pod-template-hash"') IS NOT NULL
                THEN substr(p.owner_name, 1,
                            length(p.owner_name) - length(json_extract(p.labels, '$."pod-template-hash"')) - 1)
            ELSE coalesce(p.owner_name, p.name)
        END                                                    AS workload_name,
        p.owner_kind,
        p.owner_name,
        json_extract(p.body, '$.status.qosClass')              AS qos_class,
        json_extract(p.body, '$.spec.serviceAccountName')      AS service_account,
        json_extract(p.body, '$.spec.priorityClassName')       AS priority_class,
        json_extract(p.derived, '$.cpu_request_m')             AS cpu_request_m,
        json_extract(p.derived, '$.cpu_limit_m')               AS cpu_limit_m,
        json_extract(p.derived, '$.mem_request_bytes')         AS mem_request_bytes,
        json_extract(p.derived, '$.mem_limit_bytes')           AS mem_limit_bytes,
        json_extract(p.derived, '$.images')                    AS images,
        p.labels,
        p.created_at,
        json_extract(p.body, '$.status.startTime')             AS started_at,
        json_extract(p.body, '$.metadata.deletionTimestamp') IS NOT NULL  AS terminating,
        p.uid,
        p.scanned_at
    FROM objects p
    LEFT JOIN objects o
           ON o.cluster = p.cluster AND o.uid = p.owner_uid AND o.kind IN ('ReplicaSet', 'Job')
    WHERE p.api_group = '' AND p.kind = 'Pod'
) base
LEFT JOIN v_cluster_dims d ON d.cluster = base.cluster;

-- ------------------------------------------------------------------ images
-- One row per cluster x namespace x workload x container (x running digest).
CREATE VIEW v_images AS
SELECT
    p.cluster,
    p.namespace,
    p.workload_kind,
    p.workload_name,
    p.environment, p.region, p.zone, p.ecosystem, p.cluster_kind, p.k8s_version,
    json_extract(c.value, '$.name') AS container,
    json_extract(c.value, '$.type') AS container_type,
    json_extract(c.value, '$.image') AS image,
    json_extract(c.value, '$.registry') AS registry,
    json_extract(c.value, '$.repository') AS repository,
    json_extract(c.value, '$.tag') AS tag,
    json_extract(c.value, '$.digest') AS digest,
    count(*)                    AS pod_count,
    sum(json_extract(c.value, '$.ready')) AS ready_pods,
    max(p.scanned_at)           AS scanned_at
FROM v_pods p
JOIN objects o ON o.cluster = p.cluster AND o.uid = p.uid
JOIN json_each(o.derived, '$.containers') c
GROUP BY 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17;

-- One row per repository:tag, for version drift across the fleet.
CREATE VIEW v_image_tags AS
SELECT
    registry,
    repository,
    tag,
    count(DISTINCT cluster)                             AS clusters,
    group_concat(DISTINCT cluster)                      AS cluster_list,
    count(DISTINCT cluster || '/' || namespace || '/' || workload_kind || '/' || workload_name)
                                                        AS workloads,
    sum(pod_count)                                      AS pods,
    count(DISTINCT digest)                              AS digests
FROM v_images
GROUP BY registry, repository, tag;

-- ------------------------------------------------------------------ nodes
CREATE VIEW v_nodes AS
SELECT base.*, d.environment, d.region, d.zone, d.ecosystem, d.cluster_kind, d.k8s_version
FROM (
    SELECT
        n.cluster,
        n.name,
        json_extract(n.derived, '$.status')                    AS status,
        n.ready_since,
        coalesce(json_extract(n.body, '$.spec.unschedulable'), 0) AS unschedulable,
        json_extract(n.derived, '$.roles')                     AS roles,
        json_extract(n.derived, '$.pressure')                  AS pressure,
        json_extract(n.body, '$.status.nodeInfo.kubeletVersion') AS kubelet_version,
        json_extract(n.body, '$.status.nodeInfo.containerRuntimeVersion') AS container_runtime,
        json_extract(n.body, '$.status.nodeInfo.osImage')      AS os_image,
        json_extract(n.body, '$.status.nodeInfo.kernelVersion') AS kernel_version,
        json_extract(n.body, '$.status.nodeInfo.architecture') AS arch,
        json_extract(n.derived, '$.internal_ip')               AS internal_ip,
        json_extract(n.derived, '$.provider')                  AS provider,
        json_extract(n.derived, '$.instance_type')             AS instance_type,
        json_extract(n.derived, '$.zone')                      AS node_zone,
        json_extract(n.derived, '$.node_pool')                 AS node_pool,
        json_extract(n.derived, '$.cpu_capacity_m')            AS cpu_capacity_m,
        json_extract(n.derived, '$.cpu_allocatable_m')         AS cpu_allocatable_m,
        json_extract(n.derived, '$.mem_capacity_bytes')        AS mem_capacity_bytes,
        json_extract(n.derived, '$.mem_allocatable_bytes')     AS mem_allocatable_bytes,
        json_extract(n.derived, '$.pods_capacity')             AS pods_capacity,
        coalesce(p.pod_count, 0)                               AS pod_count,
        coalesce(p.cpu_requested_m, 0)                         AS cpu_requested_m,
        round(100.0 * p.cpu_requested_m / nullif(json_extract(n.derived, '$.cpu_allocatable_m'), 0), 1)
                                                               AS cpu_requested_pct,
        coalesce(p.mem_requested_bytes, 0)                     AS mem_requested_bytes,
        round(100.0 * p.mem_requested_bytes / nullif(json_extract(n.derived, '$.mem_allocatable_bytes'), 0), 1)
                                                               AS mem_requested_pct,
        json_extract(n.body, '$.spec.taints')                   AS taints,
        coalesce(json_array_length(n.body, '$.spec.taints'), 0) AS taint_count,
        n.labels,
        n.created_at,
        n.uid,
        n.scanned_at
    FROM objects n
    LEFT JOIN (
        SELECT cluster, node_name,
               count(*)                               AS pod_count,
               sum(json_extract(derived, '$.cpu_request_m')) AS cpu_requested_m,
               sum(json_extract(derived, '$.mem_request_bytes')) AS mem_requested_bytes
        FROM objects
        WHERE api_group = '' AND kind = 'Pod' AND phase NOT IN ('Succeeded', 'Failed')
        GROUP BY cluster, node_name
    ) p ON p.cluster = n.cluster AND p.node_name = n.name
    WHERE n.api_group = '' AND n.kind = 'Node'
) base
LEFT JOIN v_cluster_dims d ON d.cluster = base.cluster;

-- ------------------------------------------------------------------ workloads
CREATE VIEW v_workloads AS
SELECT base.*, d.environment, d.region, d.zone, d.ecosystem, d.cluster_kind, d.k8s_version
FROM (
    SELECT
        w.cluster,
        w.namespace,
        w.kind,
        w.name,
        json_extract(w.derived, '$.desired') AS desired,
        json_extract(w.derived, '$.ready_replicas') AS ready,
        json_extract(w.derived, '$.available') AS available,
        json_extract(w.derived, '$.updated') AS updated,
        json_extract(w.derived, '$.healthy') AS healthy,
        coalesce(json_extract(w.derived, '$.paused'), 0) AS paused,
        json_extract(w.derived, '$.images') AS images,
        w.labels,
        w.created_at,
        w.uid,
        w.scanned_at
    FROM objects w
    WHERE w.api_group = 'apps' AND w.kind IN ('Deployment', 'StatefulSet', 'DaemonSet')
) base
LEFT JOIN v_cluster_dims d ON d.cluster = base.cluster;

-- ------------------------------------------------------------------ storage
CREATE VIEW v_pvcs AS
SELECT base.*, d.environment, d.region, d.zone, d.ecosystem, d.cluster_kind, d.k8s_version
FROM (
    SELECT
        c.cluster,
        c.namespace,
        c.name,
        c.phase,
        json_extract(c.body, '$.spec.storageClassName') AS storage_class,
        json_extract(c.body, '$.spec.resources.requests.storage') AS requested,
        json_extract(c.body, '$.status.capacity.storage') AS capacity,
        json_extract(c.derived, '$.requested_bytes')   AS requested_bytes,
        json_extract(c.derived, '$.capacity_bytes')    AS capacity_bytes,
        json_extract(c.body, '$.spec.volumeName')      AS volume,
        (SELECT group_concat(m.value, ', ') FROM json_each(c.body, '$.spec.accessModes') m)
                                                       AS access_modes,
        json_extract(c.body, '$.spec.volumeMode')      AS volume_mode,
        (SELECT group_concat(p.name, ', ')
           FROM objects p, json_each(p.derived, '$.pvcs') j
          WHERE p.cluster = c.cluster AND p.api_group = '' AND p.kind = 'Pod'
            AND p.namespace = c.namespace AND j.value = c.name)
                                                       AS used_by,
        c.labels,
        c.created_at,
        c.uid,
        c.scanned_at
    FROM objects c
    WHERE c.api_group = '' AND c.kind = 'PersistentVolumeClaim'
) base
LEFT JOIN v_cluster_dims d ON d.cluster = base.cluster;

CREATE VIEW v_pvs AS
SELECT base.*, d.environment, d.region, d.zone, d.ecosystem, d.cluster_kind, d.k8s_version
FROM (
    SELECT
        v.cluster,
        v.name,
        v.phase,
        json_extract(v.body, '$.spec.storageClassName')   AS storage_class,
        json_extract(v.body, '$.spec.capacity.storage')   AS capacity,
        json_extract(v.derived, '$.capacity_bytes')       AS capacity_bytes,
        json_extract(v.body, '$.spec.persistentVolumeReclaimPolicy') AS reclaim_policy,
        json_extract(v.body, '$.spec.claimRef.namespace') AS claim_namespace,
        json_extract(v.body, '$.spec.claimRef.name')      AS claim_name,
        json_extract(v.body, '$.spec.csi.driver')         AS csi_driver,
        json_extract(v.body, '$.spec.csi.volumeHandle')   AS volume_handle,
        (SELECT group_concat(m.value, ', ') FROM json_each(v.body, '$.spec.accessModes') m)
                                                          AS access_modes,
        v.labels,
        v.created_at,
        v.uid,
        v.scanned_at
    FROM objects v
    WHERE v.api_group = '' AND v.kind = 'PersistentVolume'
) base
LEFT JOIN v_cluster_dims d ON d.cluster = base.cluster;

-- ------------------------------------------------------------------ networking
CREATE VIEW v_services AS
SELECT base.*, d.environment, d.region, d.zone, d.ecosystem, d.cluster_kind, d.k8s_version
FROM (
    SELECT
        s.cluster,
        s.namespace,
        s.name,
        json_extract(s.body, '$.spec.type') AS type,
        json_extract(s.body, '$.spec.clusterIP') AS cluster_ip,
        (SELECT group_concat(coalesce(json_extract(i.value, '$.ip'), json_extract(i.value, '$.hostname')), ', ')
           FROM json_each(s.body, '$.status.loadBalancer.ingress') i) AS load_balancer,
        (SELECT group_concat(e.value, ', ') FROM json_each(s.body, '$.spec.externalIPs') e)
                                      AS external_ips,
        (SELECT group_concat(
                    (json_extract(pt.value, '$.port')) || '/' || coalesce(json_extract(pt.value, '$.protocol'), 'TCP')
                    || coalesce('→' || (json_extract(pt.value, '$.targetPort')), ''), ', ')
           FROM json_each(s.body, '$.spec.ports') pt) AS ports,
        json_extract(s.body, '$.spec.selector') AS selector,
        s.labels,
        s.created_at,
        s.uid,
        s.scanned_at
    FROM objects s
    WHERE s.api_group = '' AND s.kind = 'Service'
) base
LEFT JOIN v_cluster_dims d ON d.cluster = base.cluster;

-- One row per hostname/path -> backend, from Ingresses and Gateway API routes.
CREATE VIEW v_exposure AS
SELECT base.*, d.environment, d.region, d.zone, d.ecosystem, d.cluster_kind, d.k8s_version
FROM (
    SELECT
        i.cluster,
        i.namespace,
        coalesce(json_extract(r.value, '$.host'), '*')       AS hostname,
        coalesce(json_extract(p.value, '$.path'), '/')       AS path,
        'Ingress'                                            AS via_kind,
        i.name                                               AS via_name,
        json_extract(i.body, '$.spec.ingressClassName')      AS via_parent,
        json_extract(p.value, '$.backend.service.name')      AS service,
        coalesce(json_extract(p.value, '$.backend.service.port.number'),
                 json_extract(p.value, '$.backend.service.port.name')) AS port,
        EXISTS (SELECT 1 FROM json_each(i.body, '$.spec.tls') t, json_each(t.value, '$.hosts') h
                 WHERE h.value = json_extract(r.value, '$.host')) AS tls,
        i.uid
    FROM objects i
    JOIN json_each(i.body, '$.spec.rules') r
    JOIN json_each(r.value, '$.http.paths') p
    WHERE i.api_group = 'networking.k8s.io' AND i.kind = 'Ingress'
    UNION ALL
    SELECT
        rt.cluster,
        rt.namespace,
        coalesce(h.value, '*'),
        coalesce(json_extract(ru.value, '$.matches[0].path.value'),
                 json_extract(ru.value, '$.matches[0].method.service'), '/'),
        rt.kind,
        rt.name,
        (SELECT group_concat(coalesce(json_extract(pr.value, '$.namespace'), rt.namespace) || '/'
                             || (json_extract(pr.value, '$.name')), ', ')
           FROM json_each(rt.body, '$.spec.parentRefs') pr),
        json_extract(b.value, '$.name'),
        json_extract(b.value, '$.port'),
        NULL,  -- TLS terminates on the Gateway listener; see v_gateways
        rt.uid
    FROM objects rt
    LEFT JOIN json_each(rt.body, '$.spec.hostnames') h
    LEFT JOIN json_each(rt.body, '$.spec.rules') ru
    LEFT JOIN json_each(ru.value, '$.backendRefs') b
    WHERE rt.api_group = 'gateway.networking.k8s.io'
      AND rt.kind IN ('HTTPRoute', 'GRPCRoute', 'TLSRoute', 'TCPRoute')
) base
LEFT JOIN v_cluster_dims d ON d.cluster = base.cluster;

CREATE VIEW v_gateways AS
SELECT base.*, d.environment, d.region, d.zone, d.ecosystem, d.cluster_kind, d.k8s_version
FROM (
    SELECT
        g.cluster,
        g.namespace,
        g.name,
        json_extract(g.body, '$.spec.gatewayClassName') AS class,
        (SELECT group_concat((json_extract(l.value, '$.name')) || ' ' || (json_extract(l.value, '$.protocol')) || ':'
                             || (json_extract(l.value, '$.port'))
                             || coalesce(' ' || (json_extract(l.value, '$.hostname')), ''), ', ')
           FROM json_each(g.body, '$.spec.listeners') l) AS listeners,
        (SELECT group_concat(json_extract(a.value, '$.value'), ', ')
           FROM json_each(g.body, '$.status.addresses') a) AS addresses,
        (SELECT json_extract(c.value, '$.status') FROM json_each(g.body, '$.status.conditions') c
          WHERE json_extract(c.value, '$.type') = 'Accepted') AS accepted,
        (SELECT json_extract(c.value, '$.status') FROM json_each(g.body, '$.status.conditions') c
          WHERE json_extract(c.value, '$.type') = 'Programmed') AS programmed,
        (SELECT sum(json_extract(l.value, '$.attachedRoutes'))
           FROM json_each(g.body, '$.status.listeners') l) AS attached_routes,
        g.labels,
        g.created_at,
        g.uid,
        g.scanned_at
    FROM objects g
    WHERE g.api_group = 'gateway.networking.k8s.io' AND g.kind = 'Gateway'
) base
LEFT JOIN v_cluster_dims d ON d.cluster = base.cluster;

-- ------------------------------------------------------------------ flux
CREATE VIEW v_flux AS
SELECT base.*, d.environment, d.region, d.zone, d.ecosystem, d.cluster_kind, d.k8s_version
FROM (
    SELECT
        f.cluster,
        f.namespace,
        f.kind,
        f.name,
        f.ready,
        f.ready_reason,
        json_extract(f.derived, '$.ready_message')         AS ready_message,
        f.ready_since,
        coalesce(json_extract(f.body, '$.spec.suspend'), 0) AS suspended,
        json_extract(f.derived, '$.last_reconciled_at')    AS last_reconciled_at,
        coalesce(json_extract(f.body, '$.status.lastAppliedRevision'),
                 json_extract(f.body, '$.status.artifact.revision'),
                 json_extract(f.body, '$.status.lastAttemptedRevision')) AS revision,
        coalesce((json_extract(f.body, '$.spec.sourceRef.kind')) || '/' || (json_extract(f.body, '$.spec.sourceRef.name')),
                 (json_extract(f.body, '$.spec.chart.spec.sourceRef.kind')) || '/'
                     || (json_extract(f.body, '$.spec.chart.spec.sourceRef.name')),
                 (json_extract(f.body, '$.spec.chartRef.kind')) || '/' || (json_extract(f.body, '$.spec.chartRef.name')))
                                                           AS source,
        json_extract(f.body, '$.spec.url')                 AS url,
        json_extract(f.body, '$.spec.type')                AS source_type,
        json_extract(f.body, '$.spec.path')                AS path,
        CASE f.kind
            WHEN 'HelmRelease' THEN json_extract(f.body, '$.spec.chart.spec.chart')
            WHEN 'HelmChart'   THEN json_extract(f.body, '$.spec.chart')
        END                                                AS chart,
        CASE f.kind
            WHEN 'HelmRelease' THEN coalesce(json_extract(f.body, '$.status.history[0].chartVersion'),
                                             json_extract(f.body, '$.spec.chart.spec.version'))
            WHEN 'HelmChart'   THEN json_extract(f.body, '$.spec.version')
        END                                                AS chart_version,
        json_extract(f.body, '$.spec.interval')            AS interval,
        f.labels,
        f.created_at,
        f.uid,
        f.scanned_at
    FROM objects f
    WHERE f.api_group IN ('source.toolkit.fluxcd.io', 'kustomize.toolkit.fluxcd.io',
                          'helm.toolkit.fluxcd.io', 'fluxcd.controlplane.io')
) base
LEFT JOIN v_cluster_dims d ON d.cluster = base.cluster;

-- ------------------------------------------------------------------ cert-manager
CREATE VIEW v_certificates AS
SELECT base.*, d.environment, d.region, d.zone, d.ecosystem, d.cluster_kind, d.k8s_version
FROM (
    SELECT
        c.cluster,
        c.namespace,
        c.name,
        (SELECT group_concat(d.value, ', ') FROM json_each(c.body, '$.spec.dnsNames') d) AS dns_names,
        json_extract(c.body, '$.spec.commonName')          AS common_name,
        coalesce(json_extract(c.body, '$.spec.issuerRef.kind'), 'Issuer') || '/'
            || (json_extract(c.body, '$.spec.issuerRef.name')) AS issuer,
        json_extract(c.body, '$.spec.secretName')          AS secret_name,
        c.ready,
        c.ready_reason,
        json_extract(c.derived, '$.ready_message')         AS ready_message,
        c.ready_since,
        json_extract(c.body, '$.status.notAfter')          AS not_after,
        json_extract(c.body, '$.status.renewalTime')       AS renewal_time,
        round(julianday(json_extract(c.body, '$.status.notAfter')) - julianday(c.scanned_at), 1)
                                                           AS days_to_expiry,
        c.labels,
        c.created_at,
        c.uid,
        c.scanned_at
    FROM objects c
    WHERE c.api_group = 'cert-manager.io' AND c.kind = 'Certificate'
) base
LEFT JOIN v_cluster_dims d ON d.cluster = base.cluster;

-- ------------------------------------------------------------------ problems
-- Everything that needs attention, across clusters and kinds.
-- severity: critical | warning. `since` is when the condition started, if known.
CREATE VIEW v_problems AS
SELECT base.*, d.environment, d.region, d.zone, d.ecosystem, d.cluster_kind, d.k8s_version
FROM (
    SELECT name AS cluster, CASE status WHEN 'partial' THEN 'warning' ELSE 'critical' END AS severity,
           'Cluster' AS kind, NULL AS namespace, name, status AS reason, error AS message,
           last_success_at AS since
      FROM clusters WHERE status <> 'ok'
    UNION ALL
    SELECT cluster, json_extract(derived, '$.problem.severity'), 'Pod', namespace, name,
           json_extract(derived, '$.problem.reason'), json_extract(derived, '$.problem.message'), json_extract(derived, '$.problem.since')
      FROM objects
     WHERE api_group = '' AND kind = 'Pod' AND json_type(derived, '$.problem') = 'object'
    UNION ALL
    SELECT cluster, 'critical', 'Node', NULL, name, 'NotReady', json_extract(derived, '$.ready_message'), ready_since
      FROM objects WHERE api_group = '' AND kind = 'Node' AND coalesce(ready, 'Unknown') <> 'True'
    UNION ALL
    SELECT cluster, 'warning', 'Node', NULL, name, json_extract(derived, '$.pressure'), NULL, NULL
      FROM objects WHERE api_group = '' AND kind = 'Node' AND json_extract(derived, '$.pressure') IS NOT NULL
    UNION ALL
    -- PVCs. A Pending claim of a WaitForFirstConsumer class that no pod uses yet is normal.
    SELECT p.cluster, CASE p.phase WHEN 'Lost' THEN 'critical' ELSE 'warning' END,
           'PersistentVolumeClaim', p.namespace, p.name, p.phase,
           CASE WHEN sc.uid IS NULL AND p.storage_class IS NOT NULL
                THEN 'storage class ' || p.storage_class || ' not found' END,
           p.created_at
      FROM v_pvcs p
      LEFT JOIN objects sc
             ON sc.cluster = p.cluster AND sc.api_group = 'storage.k8s.io'
            AND sc.kind = 'StorageClass' AND sc.name = p.storage_class
     WHERE p.phase = 'Lost'
        OR (p.phase = 'Pending'
            AND (julianday(p.scanned_at) - julianday(p.created_at)) * 1440 > 5
            AND NOT (coalesce(json_extract(sc.body, '$.volumeBindingMode'), '') = 'WaitForFirstConsumer'
                     AND p.used_by IS NULL))
    UNION ALL
    SELECT cluster, 'warning', kind, namespace, name, 'Unavailable',
           printf('%d/%d ready, %d/%d available, %d/%d updated',
                  ready, desired, available, desired, updated, desired), NULL
      FROM v_workloads WHERE healthy = 0 AND desired > 0 AND paused = 0
    UNION ALL
    SELECT cluster, 'warning', 'Job', namespace, name,
           coalesce(json_extract(derived, '$.failed_reason'), 'Failed'), json_extract(derived, '$.ready_message'), NULL
      FROM objects WHERE api_group = 'batch' AND kind = 'Job' AND json_extract(derived, '$.failed') = 1
    UNION ALL
    -- Flux: not Ready is a problem, suspended or not.
    SELECT cluster, CASE ready WHEN 'False' THEN 'critical' ELSE 'warning' END, kind, namespace, name,
           coalesce(ready_reason, 'NotReady'), ready_message, ready_since
      FROM v_flux
     WHERE coalesce(ready, 'Unknown') <> 'True'
       AND NOT (kind = 'HelmRepository' AND source_type = 'oci')
    UNION ALL
    -- Flux: suspended + Ready is fine, unless it has not reconciled for 7 days.
    SELECT cluster, 'warning', kind, namespace, name, 'SuspendedStale',
           'suspended; last reconciled ' || coalesce(last_reconciled_at, 'never'), last_reconciled_at
      FROM v_flux
     WHERE suspended AND ready = 'True'
       AND (last_reconciled_at IS NULL OR julianday(scanned_at) - julianday(last_reconciled_at) > 7)
    UNION ALL
    SELECT cluster, 'critical', 'Certificate', namespace, name, coalesce(ready_reason, 'NotReady'),
           ready_message, ready_since
      FROM v_certificates WHERE coalesce(ready, 'Unknown') <> 'True'
    UNION ALL
    -- Certificates: expired, or past renewalTime without having been renewed (+1h grace).
    -- Using renewalTime instead of a fixed window keeps short-lived certs quiet.
    SELECT cluster, CASE WHEN days_to_expiry < 0 THEN 'critical' ELSE 'warning' END, 'Certificate',
           namespace, name, CASE WHEN days_to_expiry < 0 THEN 'Expired' ELSE 'RenewalOverdue' END,
           printf('notAfter %s (%.1f days), renewalTime %s', not_after, days_to_expiry,
                  coalesce(renewal_time, '-')),
           renewal_time
      FROM v_certificates
     WHERE days_to_expiry < 0
        OR (julianday(scanned_at) - julianday(renewal_time)) * 24 > 1
    UNION ALL
    SELECT cluster, 'warning', 'Gateway', namespace, name,
           CASE WHEN accepted IS NOT 'True' THEN 'NotAccepted' ELSE 'NotProgrammed' END, NULL, NULL
      FROM v_gateways WHERE accepted IS NOT 'True' OR programmed IS NOT 'True'
    UNION ALL
    SELECT r.cluster, 'warning', r.kind, r.namespace, r.name, json_extract(c.value, '$.reason'),
           json_extract(c.value, '$.message'), json_extract(c.value, '$.lastTransitionTime')
      FROM objects r
      JOIN json_each(r.body, '$.status.parents') pa
      JOIN json_each(pa.value, '$.conditions') c
     WHERE r.api_group = 'gateway.networking.k8s.io'
       AND r.kind IN ('HTTPRoute', 'GRPCRoute', 'TLSRoute', 'TCPRoute', 'UDPRoute')
       AND json_extract(c.value, '$.type') IN ('Accepted', 'ResolvedRefs') AND json_extract(c.value, '$.status') = 'False'
) base
LEFT JOIN v_cluster_dims d ON d.cluster = base.cluster;

-- ------------------------------------------------------------------ clusters
CREATE VIEW v_clusters AS
SELECT
    c.name                                                          AS cluster,
    d.environment, d.region, d.zone, d.ecosystem, d.cluster_kind,
    c.status,
    c.error,
    c.k8s_version,
    c.provider,
    c.node_count,
    coalesce(o.pods, 0)                                             AS pods,
    coalesce(o.objects, 0)                                          AS objects,
    coalesce(p.critical, 0)                                         AS critical,
    coalesce(p.warnings, 0)                                         AS warnings,
    c.labels,
    c.api_server,
    c.last_scanned_at,
    c.last_success_at,
    round((julianday('now') - julianday(c.last_success_at)) * 24, 1) AS data_age_hours,
    c.duration_s
FROM clusters c
JOIN v_cluster_dims d ON d.cluster = c.name
LEFT JOIN (SELECT cluster, count(*) AS objects,
                  sum(api_group = '' AND kind = 'Pod') AS pods
             FROM objects GROUP BY cluster) o ON o.cluster = c.name
LEFT JOIN (SELECT cluster, sum(severity = 'critical') AS critical,
                  sum(severity = 'warning') AS warnings
             FROM v_problems GROUP BY cluster) p ON p.cluster = c.name;

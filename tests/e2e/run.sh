#!/usr/bin/env bash
# End-to-end: scan a real kind cluster plus one unreachable entry.
# Requires: docker, kind, kubectl, and `crowsnest` on PATH (uv run / venv).
set -euo pipefail

CLUSTER=crowsnest-e2e
WORK=$(mktemp -d)
trap 'kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true; rm -rf "$WORK"' EXIT

kind create cluster --name "$CLUSTER" --kubeconfig "$WORK/kind.yaml" --wait 120s
export KUBECONFIG="$WORK/kind.yaml"

kubectl create deployment web --image=nginx:1.27 --replicas=2
kubectl run crasher --image=busybox:1.36 --restart=Always -- sh -c 'exit 1'
kubectl apply -f - <<'EOF'
apiVersion: v1
kind: PersistentVolumeClaim
metadata: {name: data}
spec:
  accessModes: [ReadWriteOnce]
  resources: {requests: {storage: 1Gi}}
EOF
kubectl rollout status deployment/web --timeout=120s
sleep 30  # let the crasher reach CrashLoopBackOff

cat >"$WORK/crowsnest.yaml" <<EOF
defaults:
  timeout: 3s
  labels: {region: local, environment: e2e, ecosystem: test, zone: local-a, kind: kind}
presets: [core, storage, network, flux, cert-manager]
clusters:
  - name: kind
    kubeconfig: $WORK/kind.yaml
  - name: gone
    kubeconfig: $WORK/gone.yaml
EOF
sed 's#server: .*#server: https://127.0.0.1:1#' "$WORK/kind.yaml" >"$WORK/gone.yaml"

DB="$WORK/e2e.db"
set +e
crowsnest scan "$WORK/crowsnest.yaml" --db "$DB" --report "$WORK/report.json"
code=$?
set -e
[[ $code == 1 ]] || { echo "expected exit 1 (one cluster down), got $code"; exit 1; }

q() { sqlite3 -batch -noheader "$DB" "$1"; }
check() { [[ "$(q "$1")" == "$2" ]] || { echo "FAIL: $1 -> '$(q "$1")' (want '$2')"; exit 1; }; echo "ok: $1"; }

check "SELECT status FROM clusters WHERE name='kind'" ok
check "SELECT status FROM clusters WHERE name='gone'" unreachable
check "SELECT count(*) FROM v_pods WHERE workload_kind='Deployment' AND workload_name='web'" 2
check "SELECT count(*) > 0 FROM v_problems WHERE kind='Pod' AND name='crasher'" 1
check "SELECT status FROM resources WHERE cluster='kind' AND kind='HelmRelease'" not_installed
check "SELECT count(*) FROM v_pvcs WHERE name='data'" 1

# Deletions are picked up on rescan.
kubectl delete deployment web --wait
crowsnest scan "$WORK/crowsnest.yaml" --db "$DB" --only kind
check "SELECT count(*) FROM v_workloads WHERE name='web'" 0
echo "e2e passed"

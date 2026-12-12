#!/usr/bin/env bash
# stop-stack.sh — stops the local agent + observability stack, in layers.
# Mirrors deploy-stack.sh: same namespaces, same release names, reverse order.
#
# Usage:
#   ./stop-stack.sh            stop agent processes + kubectl port-forwarding
#                              (safe, reversible — cluster and data untouched)
#   ./stop-stack.sh --full     also delete custom alerts/observability manifests,
#                              helm-uninstall every release deployed by
#                              deploy-stack.sh, then delete their namespaces
#                              (destructive — asks for confirmation)
#   ./stop-stack.sh --full -y  same as above, without the confirmation prompt
#
# Does NOT stop the Kubernetes cluster itself (Docker Desktop keeps its VM
# running regardless), nor shared cluster add-ons such as local-path-storage or
# cert-manager. To reclaim Docker Desktop's VM, disable Kubernetes manually in
# Docker Desktop > Settings > Kubernetes.
#
# Note: `helm uninstall` intentionally does not remove CRDs it installed
# (e.g. kube-prometheus-stack's ServiceMonitor/PrometheusRule/Alertmanager
# CRDs or clickhouse-operator CRDs) — that's a deliberate Helm safety
# behaviour, not a bug in this script. They're harmless to leave in place for
# the next deploy-stack.sh run.

set -euo pipefail

FULL=false
ASSUME_YES=false

for arg in "$@"; do
    case "$arg" in
        --full)
            FULL=true
            ;;
        -y | --yes)
            ASSUME_YES=true
            ;;
        -h | --help)
            sed -n '/^#!/,/^set -euo pipefail/p' "$0" | sed '1d;$d;s/^# \{0,1\}//'
            exit 0
            ;;
        *)
            echo "Unknown option: $arg" >&2
            echo "Run with --help for usage." >&2
            exit 1
            ;;
    esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXAMPLE_INFRA_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"

log() {
    echo "==> $*"
}

stop_matching() {
    # $1 = human-readable name, $2 = pattern for pkill -f
    local name="$1"
    local pattern="$2"
    if pkill -f "$pattern" 2>/dev/null; then
        log "Stopped: $name"
    else
        log "Not running: $name"
    fi
}

# --- Layer 1: agent processes -----------------------------------------------

log "Stopping agent processes..."
stop_matching "main.py (polling agent)" "python.*main\.py"
stop_matching "webhook_server.py (FastAPI webhook receiver)" "uvicorn webhook_server"

# --- Layer 2: kubectl port-forwarding ---------------------------------------

log "Stopping kubectl port-forward processes..."
stop_matching "kubectl port-forward" "kubectl port-forward"

if ! $FULL; then
    log "Done. Helm releases and the cluster are untouched."
    log "Re-run with --full to also tear down everything deploy-stack.sh installed."
    exit 0
fi

# --- Layer 3: Helm releases + manifests + namespaces (destructive) ----------

if ! command -v kubectl >/dev/null 2>&1 || ! command -v helm >/dev/null 2>&1; then
    echo "kubectl and/or helm not found on PATH — cannot tear down the cluster. Aborting." >&2
    exit 1
fi

# Same releases/namespaces as deploy-stack.sh, reverse order of install.
# idar comes before otel-demo (idar holds an RBAC Role/RoleBinding in otel-demo);
# langfuse is uninstalled before clickhouse-operator so finalizers on
# ClickHouseCluster/KeeperCluster can clear while the operator is still up.
RELEASES=(
    "idar:idar"
    "otel-demo:otel-demo"
    "langfuse:langfuse"
    "clickhouse-operator:clickhouse-operator"
    "grafana-mcp:observability"
    "prom-stack:observability"
    "promtail:observability"
    "loki:observability"
    "tempo:observability"
)
NAMESPACES=(idar otel-demo langfuse clickhouse-operator observability)

log "About to delete custom alerts/observability manifests, helm-uninstall these releases, then delete their namespaces:"
for entry in "${RELEASES[@]}"; do
    release="${entry%%:*}"
    namespace="${entry##*:}"
    echo "    - $release (namespace: $namespace)"
done
log "Deleting these namespaces removes PVCs and in-cluster data (IDAR reports,"
log "Qdrant/Ollama volumes, Langfuse DB/ClickHouse/S3, Loki/Prometheus/Tempo)."

if ! $ASSUME_YES; then
    read -r -p "Type 'yes' to continue: " confirm
    if [[ "$confirm" != "yes" ]]; then
        log "Aborted — nothing was uninstalled."
        exit 0
    fi
fi

for manifest_dir in "${EXAMPLE_INFRA_DIR}/observability" "${EXAMPLE_INFRA_DIR}/alerts"; do
    if [[ -d "$manifest_dir" ]]; then
        log "Deleting manifests in: $manifest_dir"
        kubectl delete -f "$manifest_dir" --ignore-not-found 2>/dev/null || true
    fi
done

for entry in "${RELEASES[@]}"; do
    release="${entry%%:*}"
    namespace="${entry##*:}"
    if helm status "$release" -n "$namespace" >/dev/null 2>&1; then
        log "Uninstalling: $release (namespace: $namespace)"
        helm uninstall "$release" -n "$namespace"
        if [[ "$release" == "langfuse" ]]; then
            kubectl wait --for=delete clickhousecluster/langfuse keepercluster/langfuse -n "$namespace" --timeout=60s 2>/dev/null || true
        fi
    else
        log "Not installed, skipping: $release (namespace: $namespace)"
    fi
done

log "Deleting namespaces (catches anything helm uninstall didn't own directly)..."
for ns in "${NAMESPACES[@]}"; do
    if kubectl get namespace "$ns" >/dev/null 2>&1; then
        log "Deleting namespace: $ns"
        kubectl delete namespace "$ns" --wait=false
    else
        log "Namespace does not exist, skipping: $ns"
    fi
done

log "Namespace deletion requested in the background (--wait=false)."
log "Check progress with: kubectl get namespaces"
log "The Kubernetes cluster itself is still running — disable it manually in"
log "Docker Desktop > Settings > Kubernetes if you also want to reclaim its VM."

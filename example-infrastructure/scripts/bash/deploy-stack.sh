#!/usr/bin/env bash
set -euo pipefail

SKIP_LANGFUSE=false
for arg in "$@"; do
  case "$arg" in
    --skip-langfuse)
      SKIP_LANGFUSE=true
      ;;
    -h | --help)
      echo "Usage: $0 [--skip-langfuse]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
EXAMPLE_INFRA_DIR="$(cd "${SCRIPT_DIR}/../.." && pwd)"
VALUES_DIR="${EXAMPLE_INFRA_DIR}/values"

echo "==================================================================="
echo " DEPLOYING OBSERVABILITY STACK AND OTEL-DEMO"
echo "==================================================================="

# 0. Deploy Local Path Provisioner (for local PV provisioning)
echo -e "\n[0/5] Deploying Local Path Provisioner for local storage..."
kubectl apply -f https://raw.githubusercontent.com/rancher/local-path-provisioner/v0.0.30/deploy/local-path-storage.yaml

# 1. Create namespaces
if [[ "$SKIP_LANGFUSE" == "true" ]]; then
  echo -e "\n[1/6] Creating namespaces (observability, otel-demo, idar)..."
else
  echo -e "\n[1/7] Creating namespaces (observability, otel-demo, idar, langfuse)..."
fi
kubectl create namespace observability --dry-run=client -o yaml | kubectl apply -f -
kubectl create namespace otel-demo --dry-run=client -o yaml | kubectl apply -f -
kubectl create namespace idar --dry-run=client -o yaml | kubectl apply -f -
kubectl label namespace idar \
  pod-security.kubernetes.io/enforce=restricted \
  pod-security.kubernetes.io/enforce-version=latest \
  --overwrite
if [[ "$SKIP_LANGFUSE" != "true" ]]; then
  kubectl create namespace langfuse --dry-run=client -o yaml | kubectl apply -f -
fi

# 2. Add and update Helm repositories
echo -e "\n[2/5] Configuring Helm repositories..."
helm repo add grafana https://grafana.github.io/helm-charts --force-update
helm repo add grafana-community https://grafana-community.github.io/helm-charts --force-update
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts --force-update
helm repo add open-telemetry https://open-telemetry.github.io/opentelemetry-helm-charts --force-update
helm repo update

# 3. Deploy Observability stack
echo -e "\n[3/5] Deploying Observability components (Tempo, Loki, Promtail, Kube-Prometheus-Stack)..."

echo " -> Deploying Grafana Tempo..."
helm upgrade --install tempo grafana/tempo -n observability -f "${VALUES_DIR}/tempo-values.yaml"

echo " -> Deploying Grafana Loki..."
helm upgrade --install loki grafana/loki -n observability -f "${VALUES_DIR}/loki-values.yaml"

echo " -> Deploying Grafana Promtail..."
helm upgrade --install promtail grafana/promtail -n observability -f "${VALUES_DIR}/promtail-values.yaml"

echo " -> Deploying Prometheus & Grafana Stack..."
helm upgrade --install prom-stack prometheus-community/kube-prometheus-stack -n observability -f "${VALUES_DIR}/prom-values.yaml"

echo " -> Deploying Grafana MCP Server (read-only)..."
helm upgrade --install grafana-mcp grafana-community/grafana-mcp -n observability -f "${VALUES_DIR}/grafana-mcp-values.yaml"

# 3.5 Deploy self-hosted Langfuse (cert-manager + clickhouse-operator + Langfuse)
if [[ "$SKIP_LANGFUSE" != "true" ]]; then
  echo -e "\n[3.5/7] Deploying Langfuse (cert-manager + clickhouse-operator + Langfuse)..."

  if ! kubectl get crd certificates.cert-manager.io >/dev/null 2>&1 || ! kubectl get crd issuers.cert-manager.io >/dev/null 2>&1; then
    echo " -> Installing cert-manager..."
    helm upgrade --install cert-manager oci://quay.io/jetstack/charts/cert-manager \
      --version v1.20.2 -n cert-manager --create-namespace --set crds.enabled=true
    kubectl wait --for=condition=Available deployment --all -n cert-manager --timeout=120s
  else
    echo " -> cert-manager CRDs already present; skipping cert-manager install."
  fi
  kubectl wait --for=condition=Established crd/certificates.cert-manager.io crd/issuers.cert-manager.io --timeout=120s

  echo " -> Installing ClickHouse Kubernetes Operator..."
  helm upgrade --install clickhouse-operator oci://ghcr.io/clickhouse/clickhouse-operator-helm \
    --version 0.0.8 -n clickhouse-operator --create-namespace
  kubectl wait --for=condition=Established crd/clickhouseclusters.clickhouse.com crd/keeperclusters.clickhouse.com --timeout=120s
  kubectl wait --for=condition=Available deployment --all -n clickhouse-operator --timeout=120s

  echo " -> Deploying Langfuse..."
  helm upgrade --install langfuse oci://ghcr.io/langfuse/langfuse-k8s/charts/langfuse \
    --version 2.0.0 -n langfuse -f "${VALUES_DIR}/langfuse-values.yaml"
fi

# 4. Deploy OpenTelemetry Demo application
echo -e "\n[4/5] Deploying OpenTelemetry Demo e-commerce application (pinned to v0.42.4)..."
helm upgrade --install otel-demo open-telemetry/opentelemetry-demo -n otel-demo --version 0.42.4 -f "${VALUES_DIR}/otel-demo-values.yaml"

# 4.5 Deploy custom thesis alerts and agent-core observability
echo -e "\n[4.5/5] Deploying Custom Prometheus Alerts & Agent Observability..."
kubectl apply -f "${EXAMPLE_INFRA_DIR}/alerts"
kubectl apply -f "${EXAMPLE_INFRA_DIR}/observability"

# 5. Deploy IDAR System via Helm (default values: port-forward on localhost:3000, Ingress disabled)
echo -e "\n[5/6] Deploying IDAR System via Helm..."
REPO_ROOT="$(cd "${EXAMPLE_INFRA_DIR}/.." && pwd)"
IDAR_CHART_DIR="${REPO_ROOT}/helm/idar"
SECRETS_VALUES_FILE="${IDAR_CHART_DIR}/values-secrets.yaml"

HELM_ARGS=(upgrade --install idar "${IDAR_CHART_DIR}" -n idar)
if [[ -f "${SECRETS_VALUES_FILE}" ]]; then
  echo " -> Using local secrets file: helm/idar/values-secrets.yaml"
  HELM_ARGS+=(-f "${SECRETS_VALUES_FILE}")
elif [[ -n "${ANTHROPIC_API_KEY:-}" ]]; then
  echo " -> Creating/updating Secret agent-core-secrets from ANTHROPIC_API_KEY..."
  kubectl create secret generic agent-core-secrets -n idar \
    --from-literal="ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}" \
    --dry-run=client -o yaml | kubectl apply -f -
elif ! kubectl get secret agent-core-secrets -n idar >/dev/null 2>&1; then
  echo "WARNING: Neither 'helm/idar/values-secrets.yaml' nor Secret 'agent-core-secrets' found." >&2
  echo "         Copy 'helm/idar/values-secrets.yaml.example' to 'helm/idar/values-secrets.yaml' and set ANTHROPIC_API_KEY." >&2
fi

helm "${HELM_ARGS[@]}"

# 6. Start background port forwarding
echo -e "\n[6/6] Starting background port forwarding..."

chmod +x "${SCRIPT_DIR}/start-port-forwards.sh" || true
"${SCRIPT_DIR}/start-port-forwards.sh"

echo -e "\n==================================================================="
echo " DEPLOYMENT AND PORT FORWARDING COMPLETED SUCCESSFULLY!"
echo "==================================================================="
echo -e "\nActive port forwarding running in the background:"
echo "  1. Grafana (Observability UI):          http://localhost:8081  (admin / admin)"
echo "  2. OpenTelemetry Demo Store & UI:       http://localhost:8080"
echo "  3. Prometheus API:                      http://localhost:9090"
echo "  4. Alertmanager UI:                     http://localhost:9093"
echo "  5. IDAR Client UI:                      http://localhost:3000"
if [[ "$SKIP_LANGFUSE" != "true" ]]; then
  echo "  6. Langfuse UI:                         http://localhost:3001"
fi
echo ""

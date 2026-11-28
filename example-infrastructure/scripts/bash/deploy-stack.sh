#!/usr/bin/env bash
set -euo pipefail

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
echo -e "\n[1/6] Creating namespaces (observability, otel-demo, idar)..."
kubectl create namespace observability --dry-run=client -o yaml | kubectl apply -f -
kubectl create namespace otel-demo --dry-run=client -o yaml | kubectl apply -f -
kubectl create namespace idar --dry-run=client -o yaml | kubectl apply -f -
kubectl label namespace idar \
  pod-security.kubernetes.io/enforce=restricted \
  pod-security.kubernetes.io/enforce-version=latest \
  --overwrite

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

# 4. Deploy OpenTelemetry Demo application
echo -e "\n[4/5] Deploying OpenTelemetry Demo e-commerce application (pinned to v0.42.4)..."
helm upgrade --install otel-demo open-telemetry/opentelemetry-demo -n otel-demo --version 0.42.4 -f "${VALUES_DIR}/otel-demo-values.yaml"

# 4.5 Deploy custom thesis alerts
echo -e "\n[4.5/5] Deploying Custom Prometheus Alerts..."
kubectl apply -f "${EXAMPLE_INFRA_DIR}/alerts"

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
echo ""

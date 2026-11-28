<#
.SYNOPSIS
    Script to deploy/upgrade the full Observability stack and the OpenTelemetry Demo e-commerce application on Kubernetes.
#>

$ErrorActionPreference = "Stop"

# Find values directory relative to script location
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ExampleInfraDir = (Get-Item $ScriptDir).Parent.Parent.FullName
$ValuesDir = Join-Path $ExampleInfraDir "values"

Write-Host "===================================================================" -ForegroundColor Cyan
Write-Host " DEPLOYING OBSERVABILITY STACK AND OTEL-DEMO" -ForegroundColor Cyan
Write-Host "===================================================================" -ForegroundColor Cyan

# 0. Deploy Local Path Provisioner (for local PV provisioning)
Write-Host "`n[0/5] Deploying Local Path Provisioner for local storage..." -ForegroundColor Yellow
kubectl apply -f https://raw.githubusercontent.com/rancher/local-path-provisioner/v0.0.30/deploy/local-path-storage.yaml

# 1. Create Kubernetes namespaces
Write-Host "`n[1/6] Creating namespaces (observability, otel-demo, idar)..." -ForegroundColor Yellow
kubectl create namespace observability --dry-run=client -o yaml | kubectl apply -f -
kubectl create namespace otel-demo --dry-run=client -o yaml | kubectl apply -f -
kubectl create namespace idar --dry-run=client -o yaml | kubectl apply -f -
kubectl label namespace idar pod-security.kubernetes.io/enforce=restricted pod-security.kubernetes.io/enforce-version=latest --overwrite

# 2. Add and update Helm repositories
Write-Host "`n[2/5] Configuring Helm repositories..." -ForegroundColor Yellow
helm repo add grafana https://grafana.github.io/helm-charts --force-update
helm repo add grafana-community https://grafana-community.github.io/helm-charts --force-update
helm repo add prometheus-community https://prometheus-community.github.io/helm-charts --force-update
helm repo add open-telemetry https://open-telemetry.github.io/opentelemetry-helm-charts --force-update
helm repo update

# 3. Deploy Observability stack in 'observability' namespace
Write-Host "`n[3/5] Deploying Observability components (Tempo, Loki, Promtail, Kube-Prometheus-Stack)..." -ForegroundColor Yellow

Write-Host " -> Deploying Grafana Tempo..."
helm upgrade --install tempo grafana/tempo -n observability -f "$ValuesDir\tempo-values.yaml"

Write-Host " -> Deploying Grafana Loki..."
helm upgrade --install loki grafana/loki -n observability -f "$ValuesDir\loki-values.yaml"

Write-Host " -> Deploying Grafana Promtail..."
helm upgrade --install promtail grafana/promtail -n observability -f "$ValuesDir\promtail-values.yaml"

Write-Host " -> Deploying Prometheus & Grafana Stack..."
helm upgrade --install prom-stack prometheus-community/kube-prometheus-stack -n observability -f "$ValuesDir\prom-values.yaml"

Write-Host " -> Deploying Grafana MCP Server (read-only)..."
helm upgrade --install grafana-mcp grafana-community/grafana-mcp -n observability -f "$ValuesDir\grafana-mcp-values.yaml"

# 4. Deploy OpenTelemetry Demo application in 'otel-demo' namespace
Write-Host "`n[4/5] Deploying OpenTelemetry Demo e-commerce application (pinned to v0.42.4)..." -ForegroundColor Yellow
helm upgrade --install otel-demo open-telemetry/opentelemetry-demo -n otel-demo --version 0.42.4 -f "$ValuesDir\otel-demo-values.yaml"

# 4.5 Deploy custom thesis alerts
Write-Host "`n[4.5/5] Deploying Custom Prometheus Alerts..." -ForegroundColor Yellow
kubectl apply -f "$ExampleInfraDir\alerts"

# 5. Deploy IDAR System via Helm (default values: port-forward on localhost:3000, Ingress disabled)
Write-Host "`n[5/6] Deploying IDAR System via Helm..." -ForegroundColor Yellow
$RepoRoot = (Get-Item $ExampleInfraDir).Parent.FullName
$IdarChartDir = Join-Path $RepoRoot "helm\idar"
$SecretsValuesFile = Join-Path $IdarChartDir "values-secrets.yaml"

$HelmArgs = @("upgrade", "--install", "idar", $IdarChartDir, "-n", "idar")
if (Test-Path $SecretsValuesFile) {
    Write-Host " -> Using local secrets file: helm\idar\values-secrets.yaml"
    $HelmArgs += @("-f", $SecretsValuesFile)
} elseif (-not [string]::IsNullOrWhiteSpace($env:ANTHROPIC_API_KEY)) {
    Write-Host " -> Creating/updating Secret agent-core-secrets from ANTHROPIC_API_KEY..."
    kubectl create secret generic agent-core-secrets -n idar `
        --from-literal="ANTHROPIC_API_KEY=$($env:ANTHROPIC_API_KEY)" `
        --dry-run=client -o yaml | kubectl apply -f -
} else {
    kubectl get secret agent-core-secrets -n idar *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Warning "Neither 'helm\idar\values-secrets.yaml' nor Secret 'agent-core-secrets' found."
        Write-Warning "Copy 'helm\idar\values-secrets.yaml.example' to 'helm\idar\values-secrets.yaml' and set ANTHROPIC_API_KEY before running."
    }
}

& helm @HelmArgs

# 6. Start persistent background port forwarding
Write-Host "`n[6/6] Starting persistent port forwarding windows..." -ForegroundColor Yellow

& "$ScriptDir\start-port-forwards.ps1"

Write-Host "`n===================================================================" -ForegroundColor Green
Write-Host " DEPLOYMENT AND PORT FORWARDING COMPLETED SUCCESSFULLY!" -ForegroundColor Green
Write-Host "===================================================================" -ForegroundColor Green
Write-Host "`nActive port forwarding running in the background:"
Write-Host "  1. Grafana (Observability UI):          http://localhost:8081  (admin / admin)" -ForegroundColor Cyan
Write-Host "  2. OpenTelemetry Demo Store & UI:       http://localhost:8080" -ForegroundColor Cyan
Write-Host "  3. Prometheus API:                      http://localhost:9090" -ForegroundColor Cyan
Write-Host "  4. Alertmanager UI:                     http://localhost:9093" -ForegroundColor Cyan
Write-Host "  5. IDAR Client UI:                      http://localhost:3000" -ForegroundColor Cyan
Write-Host ""

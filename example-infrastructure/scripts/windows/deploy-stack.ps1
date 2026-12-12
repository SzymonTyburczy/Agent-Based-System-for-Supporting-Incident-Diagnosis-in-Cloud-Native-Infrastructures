<#
.SYNOPSIS
    Script to deploy/upgrade the full Observability stack, Langfuse, and the OpenTelemetry Demo e-commerce application on Kubernetes.
#>

param(
    [switch]$SkipLangfuse
)

$ErrorActionPreference = "Stop"

function Test-CrdExists {
    param([string]$Name)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    kubectl get crd $Name *> $null
    $exists = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $prev
    return $exists
}

function Invoke-Checked {
    param([scriptblock]$Command, [string]$ErrorMessage)
    & $Command
    if ($LASTEXITCODE -ne 0) {
        throw $ErrorMessage
    }
}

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
Write-Host "`n[1/7] Creating namespaces (observability, otel-demo, idar$(if (-not $SkipLangfuse) { ', langfuse' }))..." -ForegroundColor Yellow
kubectl create namespace observability --dry-run=client -o yaml | kubectl apply -f -
kubectl create namespace otel-demo --dry-run=client -o yaml | kubectl apply -f -
kubectl create namespace idar --dry-run=client -o yaml | kubectl apply -f -
kubectl label namespace idar pod-security.kubernetes.io/enforce=restricted pod-security.kubernetes.io/enforce-version=latest --overwrite
if (-not $SkipLangfuse) {
    kubectl create namespace langfuse --dry-run=client -o yaml | kubectl apply -f -
}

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

# 3.5 Deploy self-hosted Langfuse (cert-manager + clickhouse-operator + Langfuse)
if (-not $SkipLangfuse) {
    Write-Host "`n[3.5/7] Deploying Langfuse (cert-manager + clickhouse-operator + Langfuse)..." -ForegroundColor Yellow

    if (-not (Test-CrdExists "certificates.cert-manager.io") -or -not (Test-CrdExists "issuers.cert-manager.io")) {
        Write-Host " -> Installing cert-manager..."
        Invoke-Checked {
            helm upgrade --install cert-manager oci://quay.io/jetstack/charts/cert-manager `
                --version v1.20.2 -n cert-manager --create-namespace --set crds.enabled=true
        } "cert-manager installation failed."
        Invoke-Checked {
            kubectl wait --for=condition=Available deployment --all -n cert-manager --timeout=120s
        } "cert-manager deployments did not become ready."
    } else {
        Write-Host " -> cert-manager CRDs already present; skipping cert-manager install."
    }
    Invoke-Checked {
        kubectl wait --for=condition=Established crd/certificates.cert-manager.io crd/issuers.cert-manager.io --timeout=120s
    } "cert-manager CRDs did not become established."

    Write-Host " -> Installing ClickHouse Kubernetes Operator..."
    Invoke-Checked {
        helm upgrade --install clickhouse-operator oci://ghcr.io/clickhouse/clickhouse-operator-helm `
            --version 0.0.8 -n clickhouse-operator --create-namespace
    } "clickhouse-operator installation failed."
    Invoke-Checked {
        kubectl wait --for=condition=Established crd/clickhouseclusters.clickhouse.com crd/keeperclusters.clickhouse.com --timeout=120s
    } "clickhouse-operator CRDs did not become established."
    Invoke-Checked {
        kubectl wait --for=condition=Available deployment --all -n clickhouse-operator --timeout=120s
    } "clickhouse-operator deployments did not become ready."

    Write-Host " -> Deploying Langfuse..."
    Invoke-Checked {
        helm upgrade --install langfuse oci://ghcr.io/langfuse/langfuse-k8s/charts/langfuse `
            --version 2.0.0 -n langfuse -f "$ValuesDir\langfuse-values.yaml"
    } "Langfuse installation failed."
}

# 4. Deploy OpenTelemetry Demo application in 'otel-demo' namespace
Write-Host "`n[4/5] Deploying OpenTelemetry Demo e-commerce application (pinned to v0.42.4)..." -ForegroundColor Yellow
helm upgrade --install otel-demo open-telemetry/opentelemetry-demo -n otel-demo --version 0.42.4 -f "$ValuesDir\otel-demo-values.yaml"

# 4.5 Deploy custom thesis alerts and agent-core observability
Write-Host "`n[4.5/5] Deploying Custom Prometheus Alerts & Agent Observability..." -ForegroundColor Yellow
kubectl apply -f "$ExampleInfraDir\alerts"
kubectl apply -f "$ExampleInfraDir\observability"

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
if (-not $SkipLangfuse) {
    Write-Host "  6. Langfuse UI:                         http://localhost:3001" -ForegroundColor Cyan
}
Write-Host ""

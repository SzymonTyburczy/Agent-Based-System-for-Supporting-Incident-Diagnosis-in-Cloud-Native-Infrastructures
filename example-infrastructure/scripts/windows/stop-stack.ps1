<#
.SYNOPSIS
    Stops the local agent + observability stack, in layers.
    Mirrors deploy-stack.ps1: same namespaces, same release names, reverse order.

.DESCRIPTION
    By default, stops only local agent processes and persistent kubectl
    port-forward loops/windows (safe and reversible; cluster and data stay intact).

    With -Full, also deletes custom alerts/observability manifests, runs
    helm uninstall for every release installed by deploy-stack.ps1, and deletes
    their namespaces (destructive; prompts for confirmation unless -Yes is passed).

    Does NOT stop the Kubernetes cluster itself, nor shared cluster add-ons such
    as local-path-storage or cert-manager.

.PARAMETER Full
    Uninstall Helm releases deployed by deploy-stack.ps1 and delete their namespaces.

.PARAMETER Yes
    Skip the confirmation prompt when -Full is specified (alias: -y).

.EXAMPLE
    .\example-infrastructure\scripts\windows\stop-stack.ps1
    Stops local agent processes and port-forwarding windows only.

.EXAMPLE
    .\example-infrastructure\scripts\windows\stop-stack.ps1 -Full -y
    Tears down all IDAR, Langfuse, OTel Demo, and Observability releases and namespaces without prompting.
#>

param(
    [switch]$Full,
    [Alias("y")]
    [switch]$Yes
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ExampleInfraDir = (Get-Item $ScriptDir).Parent.Parent.FullName

function Write-Step {
    param([string]$Message)
    Write-Host "==> $Message" -ForegroundColor Cyan
}

function Stop-MatchingProcesses {
    param(
        [string]$DisplayName,
        [string]$CommandPattern
    )

    $procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object {
        $_.ProcessId -ne $PID -and
        $_.CommandLine -and
        $_.CommandLine -match $CommandPattern
    }

    if (-not $procs) {
        Write-Step "Not running: $DisplayName"
        return
    }

    $stopped = 0
    foreach ($proc in $procs) {
        try {
            Stop-Process -Id $proc.ProcessId -Force -ErrorAction Stop
            $stopped++
        } catch {
            # Process may have already exited between enumeration and termination.
        }
    }

    if ($stopped -gt 0) {
        Write-Step "Stopped: $DisplayName ($stopped process(es))"
    } else {
        Write-Step "Not running: $DisplayName"
    }
}

function Test-HelmRelease {
    param([string]$Release, [string]$Namespace)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    helm status $Release -n $Namespace *> $null
    $exists = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $prev
    return $exists
}

function Test-NamespaceExists {
    param([string]$Namespace)
    $prev = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    kubectl get namespace $Namespace *> $null
    $exists = ($LASTEXITCODE -eq 0)
    $ErrorActionPreference = $prev
    return $exists
}

# --- Layer 1: local agent processes -----------------------------------------

Write-Step "Stopping local agent processes..."
Stop-MatchingProcesses -DisplayName "main.py (polling agent)" -CommandPattern "python.*main\.py"
Stop-MatchingProcesses -DisplayName "webhook_server.py (FastAPI webhook receiver)" -CommandPattern "uvicorn\s+webhook_server"

# --- Layer 2: kubectl port-forwarding (stop wrapper shells first!) ----------

Write-Step "Stopping kubectl port-forward windows and processes..."
Stop-MatchingProcesses -DisplayName "port-forward PowerShell wrappers" -CommandPattern "powershell.*kubectl\s+port-forward"
Stop-MatchingProcesses -DisplayName "kubectl port-forward" -CommandPattern "kubectl.*port-forward"

if (-not $Full) {
    Write-Step "Done. Helm releases and the cluster are untouched."
    Write-Step "Re-run with -Full to also tear down everything deploy-stack.ps1 installed."
    exit 0
}

# --- Layer 3: Helm releases + manifests + namespaces (destructive) ----------

if (-not (Get-Command kubectl -ErrorAction SilentlyContinue) -or -not (Get-Command helm -ErrorAction SilentlyContinue)) {
    Write-Error "kubectl and/or helm not found on PATH — cannot tear down the cluster."
    exit 1
}

# Same releases/namespaces as deploy-stack.ps1, reverse order of install.
# idar comes before otel-demo (idar holds an RBAC Role/RoleBinding in otel-demo);
# langfuse is uninstalled before clickhouse-operator so finalizers on
# ClickHouseCluster/KeeperCluster can clear while the operator is still up.
$Releases = @(
    @{ Name = "idar"; Namespace = "idar" },
    @{ Name = "otel-demo"; Namespace = "otel-demo" },
    @{ Name = "langfuse"; Namespace = "langfuse" },
    @{ Name = "clickhouse-operator"; Namespace = "clickhouse-operator" },
    @{ Name = "grafana-mcp"; Namespace = "observability" },
    @{ Name = "prom-stack"; Namespace = "observability" },
    @{ Name = "promtail"; Namespace = "observability" },
    @{ Name = "loki"; Namespace = "observability" },
    @{ Name = "tempo"; Namespace = "observability" }
)
$Namespaces = @("idar", "otel-demo", "langfuse", "clickhouse-operator", "observability")

Write-Step "About to delete custom alerts/observability manifests, helm-uninstall these releases, then delete their namespaces:"
foreach ($entry in $Releases) {
    Write-Host "    - $($entry.Name) (namespace: $($entry.Namespace))"
}
Write-Step "Deleting these namespaces removes PVCs and in-cluster data (IDAR reports,"
Write-Step "Qdrant/Ollama volumes, Langfuse DB/ClickHouse/S3, Loki/Prometheus/Tempo)."

if (-not $Yes) {
    $confirm = Read-Host "Type 'yes' to continue"
    if ($confirm -ne "yes") {
        Write-Step "Aborted — nothing was uninstalled."
        exit 0
    }
}

foreach ($dirName in @("observability", "alerts")) {
    $manifestDir = Join-Path $ExampleInfraDir $dirName
    if (Test-Path $manifestDir) {
        Write-Step "Deleting manifests in: $manifestDir"
        $prev = $ErrorActionPreference
        $ErrorActionPreference = "Continue"
        kubectl delete -f $manifestDir --ignore-not-found *> $null
        $ErrorActionPreference = $prev
    }
}

foreach ($entry in $Releases) {
    $release = $entry.Name
    $namespace = $entry.Namespace
    if (Test-HelmRelease -Release $release -Namespace $namespace) {
        Write-Step "Uninstalling: $release (namespace: $namespace)"
        helm uninstall $release -n $namespace
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to uninstall release '$release' in namespace '$namespace'."
        }
        if ($release -eq "langfuse") {
            $prev = $ErrorActionPreference
            $ErrorActionPreference = "Continue"
            kubectl wait --for=delete clickhousecluster/langfuse keepercluster/langfuse -n $namespace --timeout=60s *> $null
            $ErrorActionPreference = $prev
        }
    } else {
        Write-Step "Not installed, skipping: $release (namespace: $namespace)"
    }
}

Write-Step "Deleting namespaces (catches anything helm uninstall didn't own directly)..."
foreach ($ns in $Namespaces) {
    if (Test-NamespaceExists -Namespace $ns) {
        Write-Step "Deleting namespace: $ns"
        kubectl delete namespace $ns --wait=false
    } else {
        Write-Step "Namespace does not exist, skipping: $ns"
    }
}

Write-Step "Namespace deletion requested in the background (--wait=false)."
Write-Step "Check progress with: kubectl get namespaces"
Write-Step "The Kubernetes cluster itself is still running — disable it manually in"
Write-Step "Docker Desktop > Settings > Kubernetes if you also want to reclaim its VM."

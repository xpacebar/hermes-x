# ==============================================================================
# HERMES X — Interactive Agent Launcher (Windows Host Launcher)
# ==============================================================================
param(
    [ValidateSet("dev", "prod")]
    [string]$Mode = "dev",

    [Parameter(ValueFromRemainingArguments = $true)]
    [string[]]$CliArgs
)

if ($Mode -eq "prod") {
    $composeFiles = @("-f", "compose.yaml", "-f", "compose.prod.yaml")
    $modeLabel = "PRODUCTION"
} else {
    $composeFiles = @("-f", "compose.yaml", "-f", "compose.dev.yaml")
    $modeLabel = "DEVELOPMENT"
}

Write-Host "=================================================" -ForegroundColor Cyan
Write-Host "         HERMES X — INTERACTIVE CLI LAUNCHER     " -ForegroundColor Green
Write-Host "         Mode: $modeLabel                        " -ForegroundColor Magenta
Write-Host "=================================================" -ForegroundColor Cyan

$running = docker ps --filter "name=^/hermes-x$" --format "{{.Names}}"
if (-not $running) {
    Write-Host "Starting HERMES X container in background..." -ForegroundColor Yellow
    docker compose @composeFiles up -d
    Start-Sleep -Seconds 3
}

Write-Host "Connecting to HERMES X interactive CLI..." -ForegroundColor Cyan
if ($CliArgs.Count -gt 0) {
    docker compose @composeFiles exec -it hermes python -m hermes_cli.main $CliArgs
} else {
    docker compose @composeFiles exec -it hermes python -m hermes_cli.main --cli
}


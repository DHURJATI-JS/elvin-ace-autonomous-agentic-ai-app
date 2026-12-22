<#
  Elvin Ace - one-click install / start / stop / status for Windows.

    powershell -ExecutionPolicy Bypass -File scripts\elvin.ps1 install   # venv + packages + .env + docker + css
    powershell -ExecutionPolicy Bypass -File scripts\elvin.ps1 start     # docker services + app (background)
    powershell -ExecutionPolicy Bypass -File scripts\elvin.ps1 stop      # app (+ -Docker to stop containers too)
    powershell -ExecutionPolicy Bypass -File scripts\elvin.ps1 status
    powershell -ExecutionPolicy Bypass -File scripts\elvin.ps1 --system "why is it busy?"   # ask about this PC

  --system (or -System) answers questions about this PC in plain text and changes nothing: why is it busy, who is
  using the GPU, how many devices, are the connections ok, troubleshoot. Without a question: a full status report.
  Every step is skipped when already done. Your data (.env, data/, Docker volumes) is always kept.
#>
[CmdletBinding(DefaultParameterSetName = "Run")]
param(
  [Parameter(ParameterSetName = "Run", Position = 0)]
  [ValidateSet("install", "start", "stop", "status", "restart", "system", "--system")][string]$Action = "start",
  [Parameter(ParameterSetName = "Run")][switch]$Docker,
  [Parameter(ParameterSetName = "Ask", Mandatory = $true)][switch]$System,
  [Parameter(ParameterSetName = "Run", Position = 1, ValueFromRemainingArguments = $true)]
  [Parameter(ParameterSetName = "Ask", Position = 0, ValueFromRemainingArguments = $true)][string[]]$Question
)
$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $PSScriptRoot
Set-Location $Root
$Py = Join-Path $Root ".venv\Scripts\python.exe"
$Log = Join-Path $Root "data\logs\server.log"

function Write-Step($msg) { Write-Host "==> $msg" -ForegroundColor Cyan }

function Get-AppPid {
  $c = Get-NetTCPConnection -LocalPort 8777 -State Listen -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($c) { return $c.OwningProcess } else { return $null }
}

function Install-Elvin {
  if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Step "Installing uv"
    powershell -ExecutionPolicy Bypass -c "irm https://astral.sh/uv/install.ps1 | iex"
    $env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
  }
  if (-not (Test-Path $Py)) { Write-Step "Creating .venv (Python 3.13)"; uv venv --python 3.13 .venv }
  Write-Step "Installing Python packages"
  uv pip install --python $Py -r requirements-dev.txt
  Write-Step "Installing Chromium for the built-in browser"
  & $Py -m playwright install chromium
  Write-Step "Writing .env (secrets are generated once and kept)"
  & $Py scripts\init_env.py
  Write-Step "Starting PostgreSQL + pgvector, Redis, ClamAV, Kokoro (Docker)"
  docker compose up -d
  if (-not (Test-Path "tools\tailwindcss.exe")) {
    Write-Step "Downloading the Tailwind CSS compiler"
    New-Item -ItemType Directory -Force tools | Out-Null
    Invoke-WebRequest -UseBasicParsing "https://github.com/tailwindlabs/tailwindcss/releases/latest/download/tailwindcss-windows-x64.exe" -OutFile "tools\tailwindcss.exe"
  }
  Write-Step "Building CSS"
  & tools\tailwindcss.exe -i app\static\src\tailwind.css -o app\static\css\tailwind.css --minify
  Write-Host "Installed. Optional models: scripts\setup_acestep.ps1 (music). Start with: scripts\elvin.ps1 start" -ForegroundColor Green
}

function Start-Elvin {
  if (Get-AppPid) { Write-Host "Elvin Ace is already running on http://127.0.0.1:8777" -ForegroundColor Yellow; return }
  Write-Step "Starting Docker services"
  docker compose up -d | Out-Null
  New-Item -ItemType Directory -Force (Split-Path $Log) | Out-Null
  Write-Step "Starting Elvin Ace (log: data\logs\server.log)"
  Start-Process -FilePath $Py -ArgumentList "manage.py", "run", "--no-reload" -WorkingDirectory $Root `
    -RedirectStandardOutput $Log -RedirectStandardError "$Log.err" -WindowStyle Hidden
  for ($i = 0; $i -lt 60; $i++) {
    Start-Sleep -Seconds 1
    try { if ((Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8777/healthz -TimeoutSec 2).StatusCode -eq 200) { break } } catch {}
  }
  $ips = (Get-NetIPAddress -AddressFamily IPv4 | Where-Object { $_.IPAddress -like "192.168.*" -or $_.IPAddress -like "10.*" }).IPAddress
  Write-Host "Elvin Ace is running:" -ForegroundColor Green
  Write-Host "  this PC : http://127.0.0.1:8777"
  foreach ($ip in $ips) { Write-Host "  LAN     : http://${ip}:8777" }
  Start-Process "http://127.0.0.1:8777"
}

function Stop-Elvin {
  $appPid = Get-AppPid
  if ($appPid) { Write-Step "Stopping Elvin Ace (pid $appPid)"; Stop-Process -Id $appPid -Force } else { Write-Host "Elvin Ace is not running" }
  if ($Docker) { Write-Step "Stopping Docker services (data is kept)"; docker compose stop }
}

if ($System -or $Action -in "system", "--system") {
  if (-not (Test-Path $Py)) { Write-Host "Elvin Ace is not installed yet: run scripts\elvin.ps1 install" -ForegroundColor Yellow; exit 1 }
  # One argument without quotes inside: the question can never be read as options or commands.
  $text = ((@($Question) | Where-Object { $_ }) -join " ") -replace '"', ""
  if ($text) { & $Py manage.py system -- $text } else { & $Py manage.py system }
  exit $LASTEXITCODE
}

switch ($Action) {
  "install" { Install-Elvin }
  "start" { Start-Elvin }
  "stop" { Stop-Elvin }
  "restart" { Stop-Elvin; Start-Sleep 2; Start-Elvin }
  "status" {
    $appPid = Get-AppPid
    if ($appPid) { Write-Host "app: running (pid $appPid) on :8777" -ForegroundColor Green } else { Write-Host "app: stopped" -ForegroundColor Yellow }
    docker compose ps --format "table {{.Name}}\t{{.Status}}"
  }
}

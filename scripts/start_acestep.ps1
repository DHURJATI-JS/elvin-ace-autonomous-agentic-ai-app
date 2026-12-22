<#
.SYNOPSIS
  Starts the ACE-Step 1.5 REST API (installed by scripts\setup_acestep.ps1) on 127.0.0.1:18601.

.DESCRIPTION
  Runs   <InstallDir>\.venv\Scripts\python.exe <InstallDir>\launch_acestep_api.py --host 127.0.0.1 --port 18601
  in the ACE-Step-1.5 checkout - the same argv Elvin Ace uses (ACESTEP_LAUNCH). The launcher sets the tested
  defaults (XL turbo DiT kept on the GPU + 0.6B LM, PyTorch LM backend, bfloat16, caches on the install drive);
  any ACESTEP_* environment variable you set wins.

  API key: the ACESTEP_API_KEY environment variable; when it is not set the launcher reads
  <InstallDir>\api_key.txt. The key is never printed or put on the command line. Clients send it as
  "Authorization: Bearer <key>" (/health needs no key).

  The models load at startup (about 1-2 minutes); the port answers only once they are ready. ACE-Step
  needs most of the 16 GB GPU: free it first (Elvin Ace releases the LLM gateway's GPU before starting it).

  Default: runs in this console (Ctrl+C stops it). -Background: starts it hidden, logs to
  <InstallDir>\logs\acestep-<time>.log (via ACESTEP_LOG_FILE), writes <InstallDir>\acestep.pid and waits
  until /health reports the models loaded.
  -Stop: stops a server started with -Background (the whole process tree).
  This file must stay pure ASCII: Windows PowerShell 5.1 reads BOM-less UTF-8 as ANSI.

.PARAMETER InstallDir
  The -InstallDir given to setup_acestep.ps1.

.PARAMETER BindHost
  Address to listen on (keep 127.0.0.1: the API can read server-side audio paths).

.PARAMETER Port
  Port to listen on (8001, ACE-Step's default, belongs to the LLM gateway).

.PARAMETER DitModel
  Override the DiT model (ACESTEP_CONFIG_PATH), e.g. acestep-v15-turbo (2B, faster) or acestep-v15-xl-sft.

.PARAMETER LmModel
  Override the 5 Hz LM (ACESTEP_LM_MODEL_PATH), e.g. acestep-5Hz-lm-1.7B.

.PARAMETER NoLm
  Do not load the LM (DiT only: no "thinking", no sample/format modes, less RAM, faster start).

.PARAMETER Background
  Start detached and wait for /health (up to -WaitSeconds).

.PARAMETER Stop
  Stop the server started with -Background.

.EXAMPLE
  $env:ACESTEP_API_KEY = Get-Content M:\ElvinAce\acestep\api_key.txt; .\scripts\start_acestep.ps1
  .\scripts\start_acestep.ps1 -Background
  .\scripts\start_acestep.ps1 -Stop
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "M:\ElvinAce\acestep",
    [string]$BindHost = "127.0.0.1",
    [int]$Port = 18601,
    [string]$DitModel = "",
    [string]$LmModel = "",
    [switch]$NoLm,
    [switch]$Background,
    [switch]$Stop,
    [int]$WaitSeconds = 900
)

$ErrorActionPreference = "Stop"
$InstallDir = [System.IO.Path]::GetFullPath($InstallDir).TrimEnd("\")
$Py = Join-Path $InstallDir ".venv\Scripts\python.exe"
$Launcher = Join-Path $InstallDir "launch_acestep_api.py"
$Repo = Join-Path $InstallDir "ACE-Step-1.5"
$PidFile = Join-Path $InstallDir "acestep.pid"
$Health = "http://${BindHost}:$Port/health"

function Stop-Tree([int]$ProcessId) {
    # The venv python.exe starts the real interpreter as a child: stop children first, then the parent.
    Get-CimInstance Win32_Process -Filter "ParentProcessId=$ProcessId" -ErrorAction SilentlyContinue |
        ForEach-Object { Stop-Tree ([int]$_.ProcessId) }
    Stop-Process -Id $ProcessId -Force -ErrorAction SilentlyContinue
}

function Get-Health {
    try { return (Invoke-RestMethod -Uri $Health -TimeoutSec 5).data } catch { return $null }
}

if ($Stop) {
    if (-not (Test-Path -LiteralPath $PidFile)) { Write-Host "no ${PidFile}: nothing to stop"; exit 0 }
    $serverPid = [int](Get-Content -LiteralPath $PidFile -Raw)
    if (Get-Process -Id $serverPid -ErrorAction SilentlyContinue) { Stop-Tree $serverPid; Write-Host "stopped ACE-Step (PID $serverPid)" }
    else { Write-Host "PID $serverPid is not running" }
    Remove-Item -LiteralPath $PidFile -Force
    exit 0
}

foreach ($path in @($Py, $Launcher, $Repo)) {
    if (-not (Test-Path -LiteralPath $path)) { throw "$path not found: run scripts\setup_acestep.ps1 first" }
}
$running = Get-Health
if ($running) {
    if ($running.service -eq "ACE-Step API") { Write-Host "ACE-Step already answers on $Health (models loaded: $($running.models_initialized))"; exit 0 }
    throw "port $Port is in use by another service"
}
if (Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue) { throw "port $Port is already in use" }

if (-not $env:ACESTEP_API_KEY -and -not (Test-Path -LiteralPath (Join-Path $InstallDir "api_key.txt"))) {
    throw "set ACESTEP_API_KEY (or run setup_acestep.ps1, which creates $InstallDir\api_key.txt)"
}
if ($DitModel) { $env:ACESTEP_CONFIG_PATH = $DitModel }
if ($LmModel) { $env:ACESTEP_LM_MODEL_PATH = $LmModel }
if ($NoLm) { $env:ACESTEP_INIT_LLM = "false" }
$arguments = @($Launcher, "--host", $BindHost, "--port", "$Port")

if (-not $Background) {
    Push-Location -LiteralPath $Repo
    try {
        $ErrorActionPreference = "Continue"  # the server logs to stderr
        & $Py @arguments
        exit $LASTEXITCODE
    } finally { Pop-Location }
}

$logDir = Join-Path $InstallDir "logs"
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$logFile = Join-Path $logDir ("acestep-" + (Get-Date -Format "yyyyMMdd-HHmmss") + ".log")
# The launcher writes its own log (ACESTEP_LOG_FILE). No -RedirectStandard* here on purpose: with them
# Start-Process lets the server inherit this console's handles, and a caller that reads this script's
# output through a pipe would then wait until the server exits.
$env:ACESTEP_LOG_FILE = $logFile
$quoted = $arguments | ForEach-Object { if ($_ -match '\s') { '"' + $_ + '"' } else { $_ } }
$proc = Start-Process -FilePath $Py -ArgumentList $quoted -WorkingDirectory $Repo -WindowStyle Hidden -PassThru
$err = $logFile
Set-Content -LiteralPath $PidFile -Value $proc.Id -Encoding ascii
Write-Host "ACE-Step starting (PID $($proc.Id)); log: $logFile"
$started = Get-Date
while ($true) {
    Start-Sleep -Seconds 3
    $h = Get-Health
    if ($h -and $h.models_initialized) {
        Write-Host ("ready after {0:N0} s: DiT {1}, LM {2}" -f ((Get-Date) - $started).TotalSeconds, $h.loaded_model, $h.loaded_lm_model) -ForegroundColor Green
        exit 0
    }
    if ($proc.HasExited) { Remove-Item -LiteralPath $PidFile -Force; throw "ACE-Step exited (code $($proc.ExitCode)); see $err" }
    if (((Get-Date) - $started).TotalSeconds -gt $WaitSeconds) { throw "ACE-Step not ready after $WaitSeconds s (still running, PID $($proc.Id)); see $err" }
}

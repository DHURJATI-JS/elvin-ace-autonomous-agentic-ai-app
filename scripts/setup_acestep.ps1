<#
.SYNOPSIS
  Installs ACE-Step 1.5 (local music generation REST API) for Elvin Ace on Windows with an AMD
  Radeon RX 9000 series GPU (RDNA4, gfx120X) - the setup that was tested on this machine.

.DESCRIPTION
  1. clones ACE-Step-1.5 into <InstallDir>\ACE-Step-1.5 (pinned to the tested commit; see -Ref)
  2. creates <InstallDir>\.venv (Python 3.12, with uv) OUTSIDE the checkout, so a "uv run" inside the
     checkout cannot swap the ROCm torch for the CUDA wheels pinned in ACE-Step's pyproject.toml
  3. installs torch / torchaudio / torchvision from AMD's ROCm nightly index (gfx120X-all), pins them
     in <InstallDir>\constraints.txt, then ACE-Step's locked dependencies (from its uv.lock) minus the
     CUDA-only ones (torch*, torchcodec, torchao, triton, flash-attn, nano-vllm), then ACE-Step itself
     (editable, no dependencies)
  4. puts ffmpeg.exe (from the imageio-ffmpeg wheel) in <InstallDir>\bin: ACE-Step's mp3 output needs it
  5. keeps the model weights in <HfHome>\acestep-checkpoints, linked (junction) as <checkout>\checkpoints
  6. writes <InstallDir>\launch_acestep_api.py (the server entry point, with the tested settings) and
     generates <InstallDir>\api_key.txt once (kept on re-runs unless -NewApiKey)
  7. downloads the models: the main bundle (VAE, text encoder, 2B turbo DiT, 1.7B LM), -DitModel,
     -LmModel and -ExtraModels
  Everything (venv, uv cache, temp files, weights) stays on the install drive. Safe to run again: every
  step checks what is already there and downloads resume. The GPU is not used (one device query at the
  end). Start the server with scripts\start_acestep.ps1. Details: docs\models\ACESTEP.md.
  This file must stay pure ASCII: Windows PowerShell 5.1 reads BOM-less UTF-8 as ANSI.

.PARAMETER InstallDir
  Folder for the checkout, the venv, the uv cache, ffmpeg, the launcher and the API key.

.PARAMETER HfHome
  HF_HOME (Hugging Face cache) - the model weights go to <HfHome>\acestep-checkpoints.

.PARAMETER Ref
  ACE-Step-1.5 git commit/branch/tag to check out (default: the tested commit). "" = leave as is.

.PARAMETER TorchIndex
  Wheel index for torch. The default is AMD's ROCm nightly index for RDNA4 (gfx120X).

.PARAMETER TorchPackages
  Exact torch packages to install from -TorchIndex (default: the tested ROCm 7.13 build).

.PARAMETER DitModel
  DiT model to download (default acestep-v15-xl-turbo, the XL (4B-class) turbo).

.PARAMETER LmModel
  5 Hz LM to download (default acestep-5Hz-lm-0.6B, the one that fits next to the XL DiT on 16 GB; the
  1.7B comes with the main bundle; acestep-5Hz-lm-4B needs about 45 GB of free system RAM here).

.PARAMETER ExtraModels
  More models to download, e.g. acestep-v15-xl-sft (python -m acestep.model_downloader --list).

.PARAMETER SkipModels
  Do not download any weights.

.PARAMETER NoFfmpeg
  Do not install ffmpeg (mp3 output then fails; wav/flac still work).

.PARAMETER NewApiKey
  Replace <InstallDir>\api_key.txt with a new random key.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\setup_acestep.ps1
  powershell -ExecutionPolicy Bypass -File scripts\setup_acestep.ps1 -InstallDir D:\acestep -HfHome D:\hf
  powershell -ExecutionPolicy Bypass -File scripts\setup_acestep.ps1 -ExtraModels acestep-v15-xl-sft
#>
[CmdletBinding()]
param(
    [string]$InstallDir = "M:\ElvinAce\acestep",
    [string]$HfHome = "M:\ElvinAce\hf",
    [string]$Ref = "2e59c9d00d62c86ddb3d3b779203a20663f001f7",
    [string]$Python = "3.12",
    [string]$TorchIndex = "https://rocm.nightlies.amd.com/v2/gfx120X-all/",
    [string[]]$TorchPackages = @(
        "torch==2.11.0+rocm7.13.0a20260416",
        "torchaudio==2.11.0+rocm7.13.0a20260416",
        "torchvision==0.26.0+rocm7.13.0a20260416"
    ),
    [string]$DitModel = "acestep-v15-xl-turbo",
    [string]$LmModel = "acestep-5Hz-lm-0.6B",
    [string[]]$ExtraModels = @(),
    [switch]$SkipModels,
    [switch]$NoFfmpeg,
    [switch]$NewApiKey
)

$ErrorActionPreference = "Stop"
$RepoUrl = "https://github.com/ACE-Step/ACE-Step-1.5.git"

function Write-Step([string]$Message) { Write-Host ""; Write-Host "==> $Message" -ForegroundColor Cyan }
function Write-Ok([string]$Message) { Write-Host "    $Message" -ForegroundColor Green }
function Write-Warn2([string]$Message) { Write-Host "    $Message" -ForegroundColor Yellow }

function Invoke-Native {
    # Run a native command and stop on a non-zero exit code. "Continue" while it runs: with "Stop",
    # Windows PowerShell 5.1 turns a program's redirected stderr (uv and git report progress there)
    # into a terminating error.
    param([Parameter(Mandatory = $true)][string]$Exe, [string[]]$Arguments = @(), [string]$What = $Exe)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { & $Exe @Arguments } finally { $ErrorActionPreference = $previous }
    if ($LASTEXITCODE -ne 0) { throw "$What failed (exit code $LASTEXITCODE)" }
}

function Get-NativeOutput {
    # Run a native command and return its stdout lines (stderr dropped); throw on a non-zero exit code.
    param([Parameter(Mandatory = $true)][string]$Exe, [string[]]$Arguments = @(), [string]$What = $Exe)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try { $out = & $Exe @Arguments 2>$null } finally { $ErrorActionPreference = $previous }
    if ($LASTEXITCODE -ne 0) { throw "$What failed (exit code $LASTEXITCODE)" }
    return @($out | ForEach-Object { "$_" })
}

foreach ($tool in @("uv", "git")) {
    if (-not (Get-Command $tool -ErrorAction SilentlyContinue)) { throw "$tool is not on PATH (install it first)" }
}

$InstallDir = [System.IO.Path]::GetFullPath($InstallDir).TrimEnd("\")
$HfHome = [System.IO.Path]::GetFullPath($HfHome).TrimEnd("\")
$Repo = Join-Path $InstallDir "ACE-Step-1.5"
$Venv = Join-Path $InstallDir ".venv"
$Py = Join-Path $Venv "Scripts\python.exe"
$Checkpoints = Join-Path $HfHome "acestep-checkpoints"
$Launcher = Join-Path $InstallDir "launch_acestep_api.py"
$KeyFile = Join-Path $InstallDir "api_key.txt"

Write-Step "Folders ($InstallDir, $HfHome)"
foreach ($dir in @($InstallDir, $HfHome, $Checkpoints, "$InstallDir\tmp", "$InstallDir\bin", "$InstallDir\samples", "$InstallDir\logs", "$InstallDir\miopen")) {
    New-Item -ItemType Directory -Force -Path $dir | Out-Null
}
# Keep every download, cache and temp file on the install drive (C: may be nearly full).
$env:UV_CACHE_DIR = Join-Path $InstallDir "uv-cache"
$env:TEMP = Join-Path $InstallDir "tmp"
$env:TMP = $env:TEMP
$env:HF_HOME = $HfHome
$env:HF_HUB_DISABLE_TELEMETRY = "1"
$env:PIP_DISABLE_PIP_VERSION_CHECK = "1"
Write-Ok "uv cache $env:UV_CACHE_DIR, temp $env:TEMP, HF_HOME $HfHome"

Write-Step "ACE-Step-1.5 checkout ($Repo)"
if (-not (Test-Path -LiteralPath (Join-Path $Repo ".git"))) {
    Invoke-Native git @("clone", $RepoUrl, $Repo) "git clone"
}
if ($Ref) {
    $head = (Get-NativeOutput git @("-C", $Repo, "rev-parse", "HEAD") "git rev-parse") -join ""
    if ($head -ne $Ref) {
        $dirty = Get-NativeOutput git @("-C", $Repo, "status", "--porcelain", "--untracked-files=no") "git status"
        if ($dirty.Count -gt 0) {
            Write-Warn2 "local changes in the checkout: staying on $head (wanted $Ref)"
        } else {
            Invoke-Native git @("-C", $Repo, "fetch", "--quiet", "--tags", "origin") "git fetch"
            Invoke-Native git @("-C", $Repo, "-c", "advice.detachedHead=false", "checkout", "--quiet", $Ref) "git checkout $Ref"
            $head = (Get-NativeOutput git @("-C", $Repo, "rev-parse", "HEAD") "git rev-parse") -join ""
        }
    }
    Write-Ok "at commit $head"
}

Write-Step "Python $Python venv ($Venv)"
if (-not (Test-Path -LiteralPath $Py)) {
    Invoke-Native uv @("venv", "--python", $Python, $Venv) "uv venv"
} else {
    Write-Ok "exists"
}

Write-Step "torch from $TorchIndex"
Invoke-Native uv (@("pip", "install", "--python", $Py, "--index-url", $TorchIndex) + $TorchPackages) "torch install"
$pins = Get-NativeOutput uv @("pip", "freeze", "--python", $Py) "uv pip freeze" |
    Where-Object { $_ -match '^(torch|torchaudio|torchvision)==' }
$Constraints = Join-Path $InstallDir "constraints.txt"
[System.IO.File]::WriteAllText($Constraints, (($pins -join "`r`n") + "`r`n"), (New-Object System.Text.ASCIIEncoding))
Write-Ok ("pinned in constraints.txt: " + ($pins -join ", "))

Write-Step "ACE-Step dependencies (from its uv.lock, CUDA-only packages left out)"
$Locked = Join-Path $InstallDir "requirements-locked.txt"
$Filtered = Join-Path $InstallDir "requirements-rocm-win.txt"
Invoke-Native uv @("export", "--project", $Repo, "--frozen", "--no-hashes", "--no-dev", "--no-emit-project",
    "--format", "requirements-txt", "--quiet", "-o", $Locked) "uv export"
# torch* come from the ROCm index (constraints.txt); torchcodec, torchao, triton, flash-attn and nano-vllm are
# CUDA-only builds (ACE-Step falls back to soundfile, no quantization, no torch.compile, the "pt" LM backend).
$skip = '^(torch|torchaudio|torchvision|torchcodec|torchao|triton|triton-windows|flash-attn|nano-vllm)\b|third_parts[\\/]nano-vllm'
$reqs = Get-Content -LiteralPath $Locked | Where-Object { $_ -notmatch '^\s*(#|$)' -and $_ -notmatch $skip }
[System.IO.File]::WriteAllText($Filtered, (($reqs -join "`r`n") + "`r`n"), (New-Object System.Text.ASCIIEncoding))
Invoke-Native uv @("pip", "install", "--python", $Py, "-r", $Filtered, "-c", $Constraints) "dependency install"
Invoke-Native uv @("pip", "install", "--python", $Py, "--no-deps", "-e", $Repo) "ACE-Step install"

if (-not $NoFfmpeg) {
    Write-Step "ffmpeg (for mp3 output)"
    $ffmpeg = Join-Path $InstallDir "bin\ffmpeg.exe"
    if (-not (Test-Path -LiteralPath $ffmpeg)) {
        Invoke-Native uv @("pip", "install", "--python", $Py, "-c", $Constraints, "imageio-ffmpeg") "imageio-ffmpeg install"
        $src = (Get-NativeOutput $Py @("-c", "import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())") "imageio_ffmpeg") -join ""
        Copy-Item -LiteralPath $src.Trim() -Destination $ffmpeg -Force
    }
    Write-Ok $ffmpeg
}

Write-Step "Model folder ($Checkpoints)"
$link = Join-Path $Repo "checkpoints"
$item = Get-Item -LiteralPath $link -Force -ErrorAction SilentlyContinue
if (-not $item) {
    New-Item -ItemType Junction -Path $link -Target $Checkpoints | Out-Null
    Write-Ok "junction $link -> $Checkpoints"
} elseif ($item.LinkType -eq "Junction" -or $item.LinkType -eq "SymbolicLink") {
    $target = @($item.Target)[0]
    if ($target.TrimEnd("\") -ne $Checkpoints) { Write-Warn2 "$link points to $target (not $Checkpoints): left as is" }
    else { Write-Ok "junction $link -> $Checkpoints" }
} elseif (-not (Get-ChildItem -LiteralPath $link -Force)) {
    Remove-Item -LiteralPath $link -Force
    New-Item -ItemType Junction -Path $link -Target $Checkpoints | Out-Null
    Write-Ok "junction $link -> $Checkpoints"
} else {
    Write-Warn2 "$link is a real folder with files: the models stay there (not in $Checkpoints)"
    $Checkpoints = $link
}

Write-Step "Launcher ($Launcher)"
$launcherCode = @'
"""Launcher for the ACE-Step 1.5 REST API as set up for Elvin Ace (Windows, AMD ROCm GPU).

Written by Elvin Ace's scripts/setup_acestep.ps1 - change that script, not this copy.

    <install dir>\\.venv\\Scripts\\python.exe <install dir>\\launch_acestep_api.py --host 127.0.0.1 --port 18601

* The API key comes from ACESTEP_API_KEY, else from the file named by ACESTEP_API_KEY_FILE (default:
  api_key.txt next to this file). The server refuses to start without one.
* Every entry of DEFAULTS is only a default: an environment variable of the same name wins.
* ACESTEP_LOG_FILE=<path> sends all output to that file (appending) instead of the console.
* One process: stopping it (Ctrl+C, or killing its PID) frees the GPU.
"""

from __future__ import annotations

import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.join(HERE, "ACE-Step-1.5")
FALSE = {"0", "false", "no", "n", "off"}

DEFAULTS = {
    "ACESTEP_API_HOST": "127.0.0.1",
    "ACESTEP_API_PORT": "18601",
    # all downloads and caches on the install drive
    "HF_HOME": r"__HF_HOME__",
    "HF_HUB_DISABLE_TELEMETRY": "1",
    "ACESTEP_DOWNLOAD_SOURCE": "huggingface",
    "ACESTEP_PROJECT_ROOT": REPO,
    "ACESTEP_TMPDIR": os.path.join(HERE, "tmp"),
    # the largest DiT (XL, kept on the GPU) + the LM that still fits next to it on a 16 GB card; the 4B LM
    # needs both models shuttled through system RAM (~45 GB peak here) - see docs/models/ACESTEP.md in Elvin Ace
    "ACESTEP_CONFIG_PATH": "acestep-v15-xl-turbo",
    "ACESTEP_LM_MODEL_PATH": "acestep-5Hz-lm-0.6B",
    "ACESTEP_INIT_LLM": "true",
    # load at startup: /health answers only once the models are ready, and the LM is never
    # lazy-loaded with a request's lm_backend (whose default, vllm, does not exist here)
    "ACESTEP_NO_INIT": "false",
    "ACESTEP_LM_BACKEND": "pt",  # nano-vllm needs CUDA + Triton
    "ACESTEP_DEVICE": "auto",
    # ACE-Step runs ROCm in float32 by default: the 4B XL DiT alone would then need ~20 GB
    "ACESTEP_ROCM_DTYPE": "bfloat16",
    # the XL DiT (~10 GB) stays on the GPU; the LM, text encoder and VAE wait in system RAM between uses
    "ACESTEP_OFFLOAD_TO_CPU": "true",
    "ACESTEP_OFFLOAD_DIT_TO_CPU": "false",
    "ACESTEP_LM_OFFLOAD_TO_CPU": "true",
    "ACESTEP_COMPILE_MODEL": "false",  # torch.compile needs Triton (not on ROCm Windows)
    "TORCH_COMPILE_BACKEND": "eager",
    "MIOPEN_FIND_MODE": "FAST",  # without it the first VAE decode benchmarks every conv for minutes
    "MIOPEN_USER_DB_PATH": os.path.join(HERE, "miopen"),
    "MIOPEN_CUSTOM_CACHE_DIR": os.path.join(HERE, "miopen"),
    "TOKENIZERS_PARALLELISM": "false",
    # torch's CPU allocator on Windows (mimalloc) otherwise keeps freed memory committed: every model moved
    # between CPU and GPU, and every load-time float32 copy, stays charged to this process (seen: 47 GB)
    "MIMALLOC_PURGE_DELAY": "0",
    "MIMALLOC_PURGE_DECOMMITS": "1",
    # dtype for ACE-Step's PyTorch LM loader, which passes none (transformers then builds the 4B LM in
    # float32, ~17 GB, before ACE-Step casts it to bfloat16); "auto" = as stored (bfloat16)
    "ACESTEP_LM_LOAD_DTYPE": "auto",
}


def _redirect_output() -> None:
    """ACESTEP_LOG_FILE=<path>: append stdout and stderr (Python and native code) to that file instead of the
    console or inherited pipes - an unread pipe would block the server."""
    path = os.environ.get("ACESTEP_LOG_FILE", "").strip()
    if not path:
        return
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0), 0o644)
    os.dup2(fd, 1)
    os.dup2(fd, 2)
    os.close(fd)
    sys.stdout = open(1, "w", encoding="utf-8", errors="replace", buffering=1, closefd=False)
    sys.stderr = open(2, "w", encoding="utf-8", errors="replace", buffering=1, closefd=False)


def _api_key() -> str:
    key = os.environ.get("ACESTEP_API_KEY", "").strip()
    if key:
        return key
    path = os.environ.get("ACESTEP_API_KEY_FILE") or os.path.join(HERE, "api_key.txt")
    try:
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def _allow_configured_lm() -> None:
    """ACE-Step offers the 4B LM only on GPUs with 20 GB or more and silently falls back to 1.7B; here the
    configured LM is used on every tier that runs an LM at all (ACESTEP_FORCE_LM_MODEL=false restores ACE-Step's
    own choice). On 16 GB the 4B LM needs ACESTEP_OFFLOAD_DIT_TO_CPU=true (DiT and LM take turns on the GPU),
    which costs ~45 GB of system RAM on this machine."""
    lm = os.environ.get("ACESTEP_LM_MODEL_PATH", "").strip()
    if not lm or os.environ.get("ACESTEP_FORCE_LM_MODEL", "true").strip().lower() in FALSE:
        return
    from acestep import gpu_config

    size = gpu_config.get_lm_model_size(lm)
    for tier in gpu_config.GPU_TIER_CONFIGS.values():
        models = list(tier.get("available_lm_models") or [])
        if models and lm not in models:
            tier["available_lm_models"] = [*models, lm]
            tier.setdefault("lm_memory_gb", {}).setdefault(size, 12)


def _lm_load_dtype() -> None:
    """Give ACE-Step's PyTorch LM loader (acestep.llm_inference: AutoModelForCausalLM.from_pretrained without a
    dtype) the dtype from ACESTEP_LM_LOAD_DTYPE, so the LM is not built in float32 first."""
    name = os.environ.get("ACESTEP_LM_LOAD_DTYPE", "").strip()
    if not name or name.lower() in FALSE:
        return
    import torch
    from acestep import llm_inference

    dtype = name if name == "auto" else getattr(torch, name)
    base = llm_inference.AutoModelForCausalLM

    class AutoModelForCausalLMWithDtype:
        @staticmethod
        def from_pretrained(*args, **kwargs):
            if "dtype" not in kwargs and "torch_dtype" not in kwargs:
                kwargs["dtype"] = dtype
            return base.from_pretrained(*args, **kwargs)

    llm_inference.AutoModelForCausalLM = AutoModelForCausalLMWithDtype


def _stub_torch_distributed(torch) -> None:
    """The ROCm Windows torch is built without torch.distributed, but vector_quantize_pytorch (the DiT's
    audio-code quantizer) imports torch.distributed.nn when it is imported. Single-process stand-ins let it
    load; a real collective call raises."""
    import types

    dist = torch.distributed

    def unavailable(*_args, **_kwargs):
        raise RuntimeError("torch.distributed is not available in this torch build")

    for name, stand_in in (("is_initialized", lambda: False), ("get_world_size", lambda group=None: 1),
                           ("get_rank", lambda group=None: 0)):
        if not hasattr(dist, name):
            setattr(dist, name, stand_in)
    if "torch.distributed.nn" not in sys.modules:
        nn_module = types.ModuleType("torch.distributed.nn")
        functional = types.ModuleType("torch.distributed.nn.functional")
        for module in (nn_module, functional):
            module.all_reduce = unavailable
            module.all_gather = unavailable
        nn_module.functional = functional
        sys.modules["torch.distributed.nn"] = nn_module
        sys.modules["torch.distributed.nn.functional"] = functional
        dist.nn = nn_module


def _torch_workarounds() -> None:
    import torch

    if getattr(torch.version, "hip", None) and os.environ.get("ACESTEP_MIOPEN", "true").strip().lower() in FALSE:
        # AMD: run convolutions on PyTorch's own kernels instead of MIOpen
        torch.backends.cudnn.enabled = False
    if not torch.distributed.is_available():
        _stub_torch_distributed(torch)


def main() -> int:
    _redirect_output()
    for name, value in DEFAULTS.items():
        os.environ.setdefault(name, value)
    key = _api_key()
    if not key:
        print("[launcher] no API key: set ACESTEP_API_KEY (or ACESTEP_API_KEY_FILE)", file=sys.stderr)
        return 2
    os.environ["ACESTEP_API_KEY"] = key
    os.environ["PATH"] = os.path.join(HERE, "bin") + os.pathsep + os.environ.get("PATH", "")  # ffmpeg.exe (mp3)
    for folder in (os.environ["ACESTEP_TMPDIR"], os.environ["MIOPEN_USER_DB_PATH"]):
        os.makedirs(folder, exist_ok=True)
    os.chdir(REPO)
    if REPO not in sys.path:
        sys.path.insert(0, REPO)
    _torch_workarounds()
    _allow_configured_lm()
    _lm_load_dtype()
    from acestep.api.server_cli import run_api_server_main
    from acestep.api.server_utils import env_bool

    run_api_server_main(env_bool=env_bool, argv=sys.argv[1:])
    return 0


if __name__ == "__main__":
    sys.exit(main())
'@
$launcherCode = $launcherCode.Replace("__HF_HOME__", $HfHome).Replace("`r`n", "`n")
[System.IO.File]::WriteAllText($Launcher, $launcherCode, (New-Object System.Text.ASCIIEncoding))
Write-Ok "written (defaults: XL turbo DiT on the GPU + 0.6B LM, pt backend, bf16)"

Write-Step "API key ($KeyFile)"
if ($NewApiKey -or -not (Test-Path -LiteralPath $KeyFile)) {
    $bytes = New-Object byte[] 32
    $rng = [System.Security.Cryptography.RandomNumberGenerator]::Create()
    $rng.GetBytes($bytes)
    $rng.Dispose()
    $key = "ace-" + (($bytes | ForEach-Object { $_.ToString("x2") }) -join "")
    [System.IO.File]::WriteAllText($KeyFile, $key, (New-Object System.Text.ASCIIEncoding))
    Remove-Variable key, bytes
    Write-Ok "generated (not shown)"
} else {
    Write-Ok "kept"
}

if (-not $SkipModels) {
    Write-Step "Models into $Checkpoints"
    # The main bundle (ACE-Step/Ace-Step1.5) already holds these.
    $inMain = @("acestep-v15-turbo", "acestep-5Hz-lm-1.7B", "vae", "Qwen3-Embedding-0.6B")
    $models = @("main", $DitModel, $LmModel) + $ExtraModels | Where-Object { $_ -and ($inMain -notcontains $_) } | Select-Object -Unique
    Push-Location -LiteralPath $Repo
    try {
        foreach ($model in $models) {
            Write-Ok "$model ..."
            Invoke-Native $Py @("-m", "acestep.model_downloader", "--dir", $Checkpoints, "--model", $model, "--skip-main") "download $model"
        }
    } finally { Pop-Location }
}

Write-Step "Check"
$check = "import torch, acestep; hip = torch.version.hip; ok = torch.cuda.is_available(); " +
    "print('torch', torch.__version__, '| HIP', hip, '| GPU:', torch.cuda.get_device_name(0) if ok else 'none (CPU only)')"
Invoke-Native $Py @("-c", $check) "torch check"

$argv = @($Py, $Launcher, "--host", "127.0.0.1", "--port", "18601") | ConvertTo-Json -Compress
Write-Host ""
Write-Host "ACE-Step 1.5 is installed. Start it with:  scripts\start_acestep.ps1  (or let Elvin Ace start it):" -ForegroundColor Green
Write-Host "  ACESTEP_URL=http://127.0.0.1:18601"
Write-Host "  ACESTEP_LAUNCH=$argv"
Write-Host "  ACESTEP_CWD=$Repo"
Write-Host "  ACESTEP_API_KEY=<the key in $KeyFile>"

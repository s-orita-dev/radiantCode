#requires -Version 5.1
[CmdletBinding()]
param(
    [ValidateSet('vulkan', 'hip')][string]$Backend = 'vulkan',
    [switch]$SkipModel,
    [switch]$SkipBinary
)
$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$assets = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'assets.json') | ConvertFrom-Json

function Invoke-Checked {
    param([string]$Program, [string[]]$Arguments)
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Program failed (exit $LASTEXITCODE)" }
}

function Assert-Checksum {
    param([string]$Path, [string]$Expected)
    $actual = (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash.ToLowerInvariant()
    Write-Host "SHA256 $([IO.Path]::GetFileName($Path)): $actual"
    if ($actual -ne $Expected) { throw "SHA256 mismatch: $Path" }
}

$missing = @()
foreach ($item in @(
    @{ Name = 'uv'; Hint = 'winget install astral-sh.uv' },
    @{ Name = 'git'; Hint = 'winget install Git.Git' },
    @{ Name = 'claude'; Hint = 'https://code.claude.com/docs/en/setup' }
)) {
    if (-not (Get-Command $item.Name -ErrorAction SilentlyContinue)) {
        $missing += "$($item.Name): $($item.Hint)"
    }
}
if (-not $SkipModel -and -not (Get-Command hf -ErrorAction SilentlyContinue)) {
    $missing += 'hf: uv tool install huggingface_hub'
}
if ($missing.Count -gt 0) {
    Write-Host ('Missing prerequisites:' + [Environment]::NewLine + ($missing -join [Environment]::NewLine))
    exit 1
}
if ($Backend -eq 'hip' -and -not $SkipBinary) {
    Write-Host 'HIP setup is manual. See README.md and https://github.com/ggml-org/llama.cpp/blob/master/docs/build.md#hip'
    Write-Host 'Place the complete build in vendor/llama.cpp/hip, then run with -Backend hip -SkipBinary.'
    exit 1
}

Push-Location -LiteralPath $projectRoot
try {
    Invoke-Checked -Program 'uv' -Arguments @('sync', '--locked', '--python', '3.12')
    if (-not $SkipBinary) {
        $destination = Join-Path $projectRoot 'vendor/llama.cpp/vulkan'
        $binary = Join-Path $destination 'llama-server.exe'
        if (-not (Test-Path -LiteralPath $binary)) {
            New-Item -ItemType Directory -Force -Path $destination | Out-Null
            $archive = Join-Path $projectRoot ('vendor/' + $assets.llama_asset)
            $uri = "https://github.com/ggml-org/llama.cpp/releases/download/$($assets.llama_tag)/$($assets.llama_asset)"
            Invoke-WebRequest -Uri $uri -OutFile $archive -UseBasicParsing
            Assert-Checksum -Path $archive -Expected $assets.llama_sha256
            Expand-Archive -LiteralPath $archive -DestinationPath $destination -Force
            if (-not (Test-Path -LiteralPath $binary)) {
                throw "llama-server.exe missing in archive; inspect $destination"
            }
        } else {
            Write-Host "Existing binary retained: $binary"
        }
    }
    if (-not $SkipModel) {
        $modelDir = Join-Path $projectRoot 'models'
        $modelPath = Join-Path $modelDir $assets.model_file
        New-Item -ItemType Directory -Force -Path $modelDir | Out-Null
        if (-not (Test-Path -LiteralPath $modelPath)) {
            Write-Host "Downloading model: $($assets.model_size) bytes (about 18 GB)."
            Invoke-Checked -Program 'hf' -Arguments @(
                'download', $assets.model_repo, $assets.model_file,
                '--revision', $assets.model_revision, '--local-dir', $modelDir
            )
        }
        Assert-Checksum -Path $modelPath -Expected $assets.model_sha256
    }
    $configPath = Join-Path $projectRoot 'radiant.toml'
    if (-not (Test-Path -LiteralPath $configPath)) {
        $template = Get-Content -Raw -LiteralPath (Join-Path $projectRoot 'radiant.example.toml')
        if ($Backend -eq 'hip') { $template = $template.Replace('backend = "vulkan"', 'backend = "hip"') }
        # BOM なし UTF-8 で書く。Windows PowerShell 5 と PS7 のどちらでも tomllib で読める。
        [IO.File]::WriteAllText($configPath, $template, (New-Object Text.UTF8Encoding $false))
    }
    Write-Host 'Ready: uv run radiant status; uv run radiant start; uv run radiant -p "create hello.py"'
    Write-Warning 'The 18 GB model exceeds 16 GB VRAM. Adjust n_cpu_moe, ctx_size, parallel and concurrency before starting. See README.md.'
    Write-Host 'Optional: uv tool install -e . (or add .venv\Scripts to PATH manually).'
} finally {
    Pop-Location
}

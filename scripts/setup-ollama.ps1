#requires -Version 5.1
[CmdletBinding()]
param()

$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$ollamaDir = Join-Path $projectRoot '.tools/ollama'
$archive = Join-Path $projectRoot '.tools/downloads/ollama-windows-amd64-v0.40.16.zip'
& (Join-Path $PSScriptRoot 'download-verified.ps1') `
    -Uri 'https://github.com/ollama/ollama/releases/download/v0.40.16/ollama-windows-amd64.zip' `
    -Destination $archive -Size 1618244995 `
    -Sha256 '50fcf5ad54277f2fa5d173ebfc93bcb017adbc0c9ef2314daabc96ca9e6aa64e'
if (-not (Test-Path -LiteralPath (Join-Path $ollamaDir 'ollama.exe'))) {
    New-Item -ItemType Directory -Force -Path $ollamaDir | Out-Null
    Expand-Archive -LiteralPath $archive -DestinationPath $ollamaDir -Force
}
$assets = Get-Content -Raw -LiteralPath (Join-Path $PSScriptRoot 'assets.json') | ConvertFrom-Json
& (Join-Path $PSScriptRoot 'download-verified.ps1') `
    -Uri "https://huggingface.co/$($assets.model_repo)/resolve/$($assets.model_revision)/$($assets.model_file)" `
    -Destination (Join-Path $projectRoot "models/$($assets.model_file)") `
    -Size $assets.model_size -Sha256 $assets.model_sha256
& (Join-Path $PSScriptRoot 'ollama.ps1') import
Write-Host 'Ready: .\scripts\ollama.ps1 chat'

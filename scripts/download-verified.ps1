#requires -Version 5.1
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][uri]$Uri,
    [Parameter(Mandatory = $true)][string]$Destination,
    [Parameter(Mandatory = $true)][long]$Size,
    [Parameter(Mandatory = $true)][string]$Sha256
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$targetPath = [IO.Path]::GetFullPath($Destination)
New-Item -ItemType Directory -Force -Path (Split-Path $targetPath -Parent) | Out-Null
$chunkPath = $targetPath + '.chunk'
$offset = if (Test-Path -LiteralPath $targetPath) { (Get-Item -LiteralPath $targetPath).Length } else { 0L }
if ($offset -gt $Size) { throw "Existing file is larger than expected: $targetPath" }
$chunkSize = 32MB
$nextReport = $offset + 256MB
while ($offset -lt $Size) {
    $end = [Math]::Min($offset + $chunkSize, $Size) - 1
    $response = $null
    for ($attempt = 1; $attempt -le 4; $attempt++) {
        try {
            $response = Invoke-WebRequest -Uri $Uri -Headers @{ Range = "bytes=$offset-$end" } `
                -OutFile $chunkPath -PassThru -TimeoutSec 120 -UseBasicParsing
            $range = [string]($response.Headers['Content-Range'] -join '')
            if ($response.StatusCode -ne 206 -or $range -ne "bytes $offset-$end/$Size" -or
                (Get-Item -LiteralPath $chunkPath).Length -ne ($end - $offset + 1)) {
                throw "Unexpected range response at byte $offset"
            }
            break
        } catch {
            if ($attempt -eq 4) { throw }
            Start-Sleep -Seconds 2
        }
    }
    $outputStream = [IO.File]::Open($targetPath, [IO.FileMode]::Append, [IO.FileAccess]::Write, [IO.FileShare]::Read)
    $inputStream = [IO.File]::OpenRead($chunkPath)
    try { $inputStream.CopyTo($outputStream) }
    finally { $inputStream.Dispose(); $outputStream.Dispose() }
    $offset = $end + 1
    if ($offset -ge $nextReport -or $offset -eq $Size) {
        Write-Output ('{0}: {1:N2}/{2:N2} GiB' -f [IO.Path]::GetFileName($targetPath), ($offset / 1GB), ($Size / 1GB))
        $nextReport = $offset + 256MB
    }
}
$actual = (Get-FileHash -LiteralPath $targetPath -Algorithm SHA256).Hash.ToLowerInvariant()
if ($actual -ne $Sha256.ToLowerInvariant()) { throw "SHA256 mismatch: $targetPath" }
if (Test-Path -LiteralPath $chunkPath) { Remove-Item -LiteralPath $chunkPath }
Write-Output "Verified SHA256: $actual"

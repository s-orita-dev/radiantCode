#requires -Version 5.1
param(
    [ValidateSet('start', 'stop', 'status', 'import', 'prepare', 'chat')]
    [string]$Action = 'chat',
    # radiant.toml の ctx_size に合わせる。32768 では Claude Code の固定プロンプトだけで自動圧縮が空回りする。
    [ValidateRange(4096, 262144)]
    [int]$ContextLength = 65536
)

# -p などのネイティブ CLI のスイッチが PowerShell の共通パラメーターに束縛されないようにする。
$ClaudeArgs = @($args)

$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$executable = Join-Path $projectRoot '.tools/ollama/ollama.exe'
$stateDir = Join-Path $projectRoot '.state/ollama'
$processFile = Join-Path $stateDir 'server.json'
$model = 'radiant-qwen3-coder:30b'
# Modelfile の num_ctx は OLLAMA_CONTEXT_LENGTH より優先されるため、コンテキスト長ごとに派生タグを作る。
$ctxModel = "radiant-qwen3-coder:30b-ctx$ContextLength"
$baseUrl = 'http://127.0.0.1:11434'
$modelPath = Join-Path $projectRoot 'models/Qwen3-Coder-30B-A3B-Instruct-Q4_K_M.gguf'

function Get-OwnedServer {
    if (-not (Test-Path -LiteralPath $processFile)) { return $null }
    $record = Get-Content -Raw -LiteralPath $processFile | ConvertFrom-Json
    $serverProcess = Get-Process -Id $record.id -ErrorAction SilentlyContinue
    if ($serverProcess -and $serverProcess.Path -eq $executable -and
        $serverProcess.StartTime.ToUniversalTime().Ticks.ToString() -eq $record.started) {
        return $serverProcess
    }
    return $null
}

function Get-ServerVersion {
    try { return Invoke-RestMethod "$baseUrl/api/version" -TimeoutSec 2 }
    catch { return $null }
}

function Start-LocalServer {
    if (Get-ServerVersion) {
        if (-not (Get-OwnedServer)) {
            throw 'Port 11434 belongs to another Ollama instance. Stop it before using this comparison environment.'
        }
        return
    }
    if (-not (Test-Path -LiteralPath $executable)) {
        throw "Ollama is not installed at $executable. See docs/OLLAMA.md."
    }
    if (Get-OwnedServer) { throw 'Ollama is running but its API is unavailable. Check .state/ollama/server.stderr.log.' }
    New-Item -ItemType Directory -Force -Path $stateDir | Out-Null
    $serverProcess = Start-Process -FilePath $executable -ArgumentList 'serve' -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $stateDir 'server.stdout.log') `
        -RedirectStandardError (Join-Path $stateDir 'server.stderr.log')
    $record = @{ id = $serverProcess.Id; started = $serverProcess.StartTime.ToUniversalTime().Ticks.ToString() }
    [IO.File]::WriteAllText($processFile, ($record | ConvertTo-Json), (New-Object Text.UTF8Encoding $false))
    for ($i = 0; $i -lt 30; $i++) {
        if (Get-ServerVersion) { return }
        if ($serverProcess.HasExited) { throw 'Ollama exited. Check .state/ollama/server.stderr.log.' }
        Start-Sleep -Milliseconds 500
    }
    throw 'Ollama API did not become ready. Check .state/ollama/server.stderr.log.'
}

function Initialize-ContextModel {
    $tags = Invoke-RestMethod "$baseUrl/api/tags" -TimeoutSec 5
    $names = @($tags.models.name)
    if ($model -notin $names) { throw 'Import the model first: .\scripts\ollama.ps1 import' }
    if ($ctxModel -in $names) { return }
    # 派生タグは元モデルの blob を共有するため、GGUF は再コピーされない。
    $modelfile = Join-Path $stateDir "ctx$ContextLength.Modelfile"
    $content = "FROM $model`nPARAMETER num_ctx $ContextLength`nPARAMETER temperature 0.2`n"
    [IO.File]::WriteAllText($modelfile, $content, (New-Object Text.UTF8Encoding $false))
    & $executable create $ctxModel -f $modelfile
    if ($LASTEXITCODE -ne 0) { throw "Unable to create $ctxModel." }
}

# 変更はすべてこのスクリプトと子プロセスに限定する(ドットソースで読み込んだ場合も同様)。
$overrides = @{
    OLLAMA_HOST = '127.0.0.1:11434'
    OLLAMA_MODELS = (Join-Path $projectRoot '.state/ollama/models')
    OLLAMA_NO_CLOUD = '1'
    OLLAMA_VULKAN = '1'
    OLLAMA_NUM_PARALLEL = '1'
    OLLAMA_MAX_LOADED_MODELS = '1'
    OLLAMA_CONTEXT_LENGTH = "$ContextLength"
    OLLAMA_FLASH_ATTENTION = '1'
    OLLAMA_KV_CACHE_TYPE = 'q8_0'
    OLLAMA_KEEP_ALIVE = '10m'
}
$original = @{}
foreach ($key in $overrides.Keys) {
    $original[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
    [Environment]::SetEnvironmentVariable($key, $overrides[$key], 'Process')
}
try {
    switch ($Action) {
        'stop' {
            $serverProcess = Get-OwnedServer
            if ($serverProcess) {
                # このスクリプトが所有するサーバーを止める前に、ランナーをアンロードする。
                if (Get-ServerVersion) {
                    $loaded = Invoke-RestMethod "$baseUrl/api/ps" -TimeoutSec 5
                    foreach ($name in @($loaded.models.name)) {
                        if ($name -notlike 'radiant-qwen3-coder:*') { continue }
                        & $executable stop $name
                        if ($LASTEXITCODE -ne 0) { throw "Unable to unload $name." }
                    }
                }
                Stop-Process -InputObject $serverProcess
                $serverProcess.WaitForExit(10000) | Out-Null
                Remove-Item -LiteralPath $processFile
                Write-Host 'Comparison Ollama stopped.'
            } else { Write-Host 'Comparison Ollama is not running.' }
        }
        'status' {
            $version = Get-ServerVersion
            if ($version) {
                Write-Host "Ollama $($version.version) at $baseUrl"
                & $executable list
                & $executable ps
                if ($LASTEXITCODE -ne 0) { throw 'Ollama status failed.' }
            } else { Write-Host 'Ollama is not running.' }
        }
        'start' {
            Start-LocalServer
            Write-Host "Ollama is ready at $baseUrl"
        }
        'import' {
            if (-not (Test-Path -LiteralPath $modelPath)) { throw "Missing GGUF: $modelPath" }
            $expected = 'f6050b4da22869aa3fb9d94bb3314e9fc5a027d4741c1f97761c387d6b2b2335'
            if ((Get-FileHash -LiteralPath $modelPath -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expected) {
                throw 'GGUF checksum mismatch. Complete the verified download first.'
            }
            Start-LocalServer
            & $executable create $model -f (Join-Path $PSScriptRoot 'ollama.Modelfile')
            if ($LASTEXITCODE -ne 0) { throw 'Ollama model import failed.' }
        }
        'prepare' {
            # radiant compare 用: 読み込み時間がタスクの計測に入らないよう、起動とモデルの読み込みを先に済ませる。
            Start-LocalServer
            Initialize-ContextModel
            $body = @{ model = $ctxModel; keep_alive = '30m' } | ConvertTo-Json
            Invoke-RestMethod "$baseUrl/api/generate" -Method Post -Body $body -ContentType 'application/json' -TimeoutSec 900 | Out-Null
            Write-Output $ctxModel
        }
        'chat' {
            Start-LocalServer
            Initialize-ContextModel
            $model = $ctxModel
            $claudeCommand = Get-Command claude -ErrorAction Stop
            $claudeEnv = @{
                ANTHROPIC_BASE_URL = $baseUrl
                ANTHROPIC_AUTH_TOKEN = 'ollama'
                ANTHROPIC_API_KEY = ''
                ANTHROPIC_MODEL = $model
                ANTHROPIC_SMALL_FAST_MODEL = $model
                CLAUDE_CODE_USE_BEDROCK = '0'
                CLAUDE_CODE_USE_VERTEX = '0'
                CLAUDE_CODE_USE_FOUNDRY = '0'
                CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC = '1'
                CLAUDE_CODE_MAX_OUTPUT_TOKENS = '8192'
                CLAUDE_CODE_MAX_CONTEXT_TOKENS = "$ContextLength"
                API_TIMEOUT_MS = '3600000'
            }
            foreach ($family in @('HAIKU', 'SONNET', 'OPUS', 'FABLE')) {
                $claudeEnv["ANTHROPIC_DEFAULT_${family}_MODEL"] = $model
            }
            foreach ($key in $claudeEnv.Keys) {
                if (-not $original.ContainsKey($key)) { $original[$key] = [Environment]::GetEnvironmentVariable($key, 'Process') }
                [Environment]::SetEnvironmentVariable($key, $claudeEnv[$key], 'Process')
            }
            # 個人・プロジェクトのプロバイダー環境設定より CLI の設定を優先する。
            $settingsPath = Join-Path $stateDir 'claude-settings.json'
            [IO.File]::WriteAllText($settingsPath, (@{ env = $claudeEnv } | ConvertTo-Json), (New-Object Text.UTF8Encoding $false))
            & $claudeCommand.Source --settings $settingsPath --model $model --permission-mode manual @ClaudeArgs
            if ($LASTEXITCODE -ne 0) { throw "Claude Code exited with code $LASTEXITCODE" }
        }
    }
} finally {
    foreach ($key in $original.Keys) { [Environment]::SetEnvironmentVariable($key, $original[$key], 'Process') }
}

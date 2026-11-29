param(
    [switch]$OpenBrowser,
    [switch]$StartOllama,
    [ValidateRange(1024, 65535)][int]$BackendPort = 8000,
    [ValidateRange(1024, 65535)][int]$FrontendPort = 5173
)

$ErrorActionPreference = 'Stop'
$root = Split-Path $PSScriptRoot -Parent
$backend = Join-Path $root 'backend'
$frontend = Join-Path $root 'frontend'

foreach ($command in @('uv', 'node', 'npm.cmd')) {
    if (-not (Get-Command $command -ErrorAction SilentlyContinue)) {
        throw "Required command '$command' was not found on PATH. See the Windows setup in README.md."
    }
}

if ($BackendPort -eq $FrontendPort) { throw 'The backend and frontend ports must differ.' }
foreach ($port in @($BackendPort, $FrontendPort)) {
    $listener = New-Object System.Net.Sockets.TcpListener -ArgumentList ([System.Net.IPAddress]::Loopback), $port
    $listener.ExclusiveAddressUse = $true
    try {
        $listener.Start()
    } catch {
        throw "Loopback port $port is unavailable. Stop the existing instance or free the port and retry."
    } finally {
        $listener.Stop()
    }
}

Write-Host 'Checking locked Python dependencies...'
uv sync --project $backend --locked
if ($LASTEXITCODE -ne 0) { throw 'Could not synchronize backend dependencies.' }

$frontendLock = (Get-FileHash -LiteralPath (Join-Path $frontend 'package-lock.json')).Hash
$npmStamp = Join-Path $frontend 'node_modules/.investment-lock'
$vite = Join-Path $frontend 'node_modules/vite/bin/vite.js'
if (-not (Test-Path -LiteralPath $vite) -or -not (Test-Path -LiteralPath $npmStamp) -or
    (Get-Content -LiteralPath $npmStamp -Raw).Trim() -ne $frontendLock) {
    Write-Host 'Installing locked frontend dependencies...'
    if ((Test-Path -LiteralPath $vite) -and -not (Test-Path -LiteralPath $npmStamp)) {
        # Adopt an installation made before the launcher recorded the lock hash.
        npm.cmd --prefix $frontend install --no-save --prefer-offline --no-audit --no-fund
    } else {
        npm.cmd --prefix $frontend ci --no-audit --no-fund
    }
    if ($LASTEXITCODE -ne 0) {
        throw 'Could not install frontend dependencies. If a Vite instance is using this checkout, stop it and retry.'
    }
    Set-Content -LiteralPath $npmStamp -Value $frontendLock
} else {
    Write-Host 'Frontend dependencies are up to date.'
}

$server = $null
$ollamaServer = $null
try {
    Write-Host 'Checking local Ollama and installed models...'
    $ollamaUrl = 'http://127.0.0.1:11434'
    if ($env:INVESTMENT_OLLAMA_URL) { $ollamaUrl = $env:INVESTMENT_OLLAMA_URL.TrimEnd('/') }
    if ($ollamaUrl -cnotmatch '^http://(?:127\.0\.0\.1|\[::1\])(?::[0-9]+)?$') {
        throw 'INVESTMENT_OLLAMA_URL must be a loopback HTTP origin.'
    }
    try {
        $tags = Invoke-RestMethod "$ollamaUrl/api/tags" -MaximumRedirection 0 -TimeoutSec 2
    } catch {
        $tags = $null
    }
    if ($StartOllama -and -not $tags -and $ollamaUrl -eq 'http://127.0.0.1:11434') {
        $ollama = Get-Command ollama.exe -ErrorAction SilentlyContinue
        $installRoot = Split-Path $root -Parent
        $ollamaPath = if ($ollama) { $ollama.Source } else { Join-Path $installRoot 'Ollama\ollama.exe' }
        if (Test-Path -LiteralPath $ollamaPath -PathType Leaf) {
            $models = Join-Path $installRoot 'Models'
            if (-not $env:OLLAMA_MODELS -and (Test-Path -LiteralPath (Join-Path $models 'manifests'))) {
                $env:OLLAMA_MODELS = $models
            }
            try {
                $ollamaServer = Start-Process -FilePath $ollamaPath -ArgumentList 'serve' -WindowStyle Hidden -PassThru
                for ($attempt = 0; $attempt -lt 20 -and -not $ollamaServer.HasExited; $attempt++) {
                    try {
                        $tags = Invoke-RestMethod "$ollamaUrl/api/tags" -MaximumRedirection 0 -TimeoutSec 1
                        break
                    } catch {
                        Start-Sleep -Milliseconds 300
                    }
                }
            } catch {
                Write-Warning "Ollama could not start: $($_.Exception.Message)"
            }
        }
    }
    if (-not $tags) {
        Write-Warning 'Ollama is unavailable. The portfolio can still be used. Start Ollama to use Local Agent.'
    } else {
        $embedding = if ($env:INVESTMENT_EMBEDDING_MODEL) { $env:INVESTMENT_EMBEDDING_MODEL } else { 'bge-m3' }
        foreach ($model in @('gemma4:31b', $embedding)) {
            if ($model -notin $tags.models.name -and "${model}:latest" -notin $tags.models.name) {
                Write-Warning "Ollama model '$model' was not found. Install it separately if needed."
            }
        }
    }

    $logDirectory = Join-Path $root '.data'
    New-Item -ItemType Directory -Path $logDirectory -Force | Out-Null
    $backendLog = Join-Path $logDirectory "backend-$PID-$(Get-Date -Format 'yyyyMMdd-HHmmss-fff').log"
    Write-Host 'Starting FastAPI and migrating local databases...'
    $server = Start-Process -FilePath (Join-Path $backend '.venv\Scripts\python.exe') `
        -WorkingDirectory $backend -ArgumentList @('-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', $BackendPort) `
        -WindowStyle Hidden -RedirectStandardError $backendLog -PassThru
    Write-Host "Backend log: $backendLog"
    $ready = $false
    for ($attempt = 0; $attempt -lt 30; $attempt++) {
        if ($server.HasExited) {
            throw "FastAPI exited during startup. See $backendLog."
        }
        try {
            $api = Invoke-RestMethod "http://127.0.0.1:${BackendPort}/api/agent/status" -TimeoutSec 2
            if ($api.executor -eq 'langgraph') {
                $ready = $true
                break
            }
        } catch {
            Start-Sleep -Milliseconds 300
        }
    }
    if (-not $ready) { throw "FastAPI did not become ready on port $BackendPort. See $backendLog." }

    Write-Host 'FastAPI is ready. Starting React. Press Ctrl+C to stop this launch.'
    Write-Host "Portfolio UI: http://127.0.0.1:$FrontendPort"
    Write-Host "FastAPI docs: http://127.0.0.1:$BackendPort/docs"
    Push-Location $frontend
    $previousDevPort = $env:INVESTMENT_DEV_API_PORT
    try {
        $env:INVESTMENT_DEV_API_PORT = [string]$BackendPort
        $viteArgs = @('--host', '127.0.0.1', '--port', $FrontendPort, '--strictPort')
        if ($OpenBrowser) { $viteArgs += '--open' }
        node .\node_modules\vite\bin\vite.js @viteArgs
        if ($LASTEXITCODE -ne 0) { throw "Vite exited with an error. Check that port $FrontendPort is free." }
    } finally {
        $env:INVESTMENT_DEV_API_PORT = $previousDevPort
        Pop-Location
    }
} finally {
    if ($server -and -not $server.HasExited) { Stop-Process -Id $server.Id }
    if ($ollamaServer -and -not $ollamaServer.HasExited) { Stop-Process -Id $ollamaServer.Id }
}

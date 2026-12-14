[CmdletBinding()]
param(
    [ValidateSet('fake', 'live')][string]$Mode = 'fake',
    [ValidateRange(1, 65535)][int]$Port = 3000,
    [switch]$SkipApi,
    [switch]$Production,
    [switch]$ApiOnly
)

$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$frontendRoot = Join-Path $projectRoot 'frontend'
$api = $null
$previousHostFile = $env:DATAPILOT_WEB_HOST_FILE
$previousMode = $env:DATAPILOT_LLM_MODE
$previousPythonUtf8 = $env:PYTHONUTF8
$locationPushed = $false

function Test-LoopbackPort([int]$LocalPort) {
    $client = New-Object System.Net.Sockets.TcpClient
    try {
        $connection = $client.ConnectAsync('127.0.0.1', $LocalPort)
        return $connection.Wait(250) -and $client.Connected
    } catch {
        return $false
    } finally {
        $client.Dispose()
    }
}

function Test-DataPilotListener {
    # FastAPI rejects this deliberately unauthenticated probe before opening a session.
    try {
        $response = $probe.GetAsync('http://127.0.0.1:8000/api/v1/health').GetAwaiter().GetResult()
        try {
            if ([int]$response.StatusCode -ne 403) { return $false }
            $body = $response.Content.ReadAsStringAsync().GetAwaiter().GetResult() | ConvertFrom-Json
            return $body.schema_version -eq 'api-v1' -and $body.error.code -eq 'WEB_FORBIDDEN'
        } finally {
            $response.Dispose()
        }
    } catch {
        return $false
    }
}

if ($SkipApi -and $ApiOnly) { throw '-SkipApi and -ApiOnly cannot be used together.' }

Add-Type -AssemblyName System.Net.Http
$handler = New-Object System.Net.Http.HttpClientHandler
$handler.UseProxy = $false
$handler.AllowAutoRedirect = $false
$probe = New-Object System.Net.Http.HttpClient($handler)
$probe.Timeout = [TimeSpan]::FromSeconds(2)

try {
    Push-Location -LiteralPath $projectRoot
    $locationPushed = $true
    if (!$ApiOnly) {
        $node = (Get-Command node.exe -ErrorAction Stop).Source
        $next = Join-Path $frontendRoot 'node_modules\next\dist\bin\next'
        if (!(Test-Path -LiteralPath $next -PathType Leaf)) {
            throw 'Frontend dependencies are missing. Run pnpm install --frozen-lockfile in frontend.'
        }
        if ($Production -and !(Test-Path -LiteralPath (Join-Path $frontendRoot '.next\BUILD_ID') -PathType Leaf)) {
            throw 'Production build is missing. Run pnpm build in frontend.'
        }
        if ($Port -eq 8000 -and !$SkipApi) { throw 'Port 8000 is reserved for the local API.' }
        if (Test-LoopbackPort $Port) { throw "Frontend loopback port $Port is already in use." }
    }

    if (!$env:DATAPILOT_WEB_HOST_FILE) {
        $env:DATAPILOT_WEB_HOST_FILE = Join-Path $projectRoot 'artifacts\web\host.json'
    } else {
        $env:DATAPILOT_WEB_HOST_FILE = [IO.Path]::GetFullPath($env:DATAPILOT_WEB_HOST_FILE)
    }

    if (!$SkipApi) {
        if (Test-LoopbackPort 8000) {
            if (!(Test-DataPilotListener)) { throw 'Port 8000 is occupied by an unrecognized listener.' }
            Write-Host 'Using the existing local DataPilot API. The frontend reports its actual mode.'
        } else {
            $env:DATAPILOT_LLM_MODE = $Mode
            $env:PYTHONUTF8 = '1'
            $apiExecutable = Join-Path $projectRoot '.venv\Scripts\datapilot-web.exe'
            $apiPrefix = @()
            if (!(Test-Path -LiteralPath $apiExecutable -PathType Leaf)) {
                $apiExecutable = (Get-Command uv.exe -ErrorAction Stop).Source
                $apiPrefix = @('run', '--locked', 'datapilot-web')
            }
            if (!(Test-Path -LiteralPath $env:DATAPILOT_WEB_HOST_FILE -PathType Leaf)) {
                & $apiExecutable @apiPrefix bootstrap | Out-Null
                if ($LASTEXITCODE -ne 0) { throw 'DataPilot host bootstrap failed.' }
            }
            $apiArguments = $apiPrefix + @('serve', '--mode', $Mode)
            $api = Start-Process -FilePath $apiExecutable -ArgumentList $apiArguments -WorkingDirectory $projectRoot -PassThru -WindowStyle Hidden
            $deadline = [DateTime]::UtcNow.AddSeconds(40)
            while (!(Test-DataPilotListener)) {
                if ($api.HasExited) { throw 'DataPilot API exited before readiness. Check the local host configuration.' }
                if ([DateTime]::UtcNow -ge $deadline) { throw 'DataPilot API did not become ready on 127.0.0.1:8000.' }
                Start-Sleep -Milliseconds 300
            }
        }
    }

    if ($ApiOnly) {
        Write-Host 'DataPilot API: http://127.0.0.1:8000/api/v1'
        if ($api) {
            while (!$api.WaitForExit(250)) { Start-Sleep -Milliseconds 100 }
        }
    } else {
        Set-Location -LiteralPath $frontendRoot
        $command = if ($Production) { 'start' } else { 'dev' }
        Write-Host "DataPilot Pro: http://127.0.0.1:$Port"
        & $node $next $command --hostname 127.0.0.1 --port $Port
        if ($LASTEXITCODE -ne 0) { throw "Next.js exited with code $LASTEXITCODE." }
    }
} finally {
    try {
        if ($api) {
            try {
                if (!$api.HasExited) {
                    # Stop only the owned tree, including Python under an executable/uv wrapper.
                    $stop = Start-Process -FilePath taskkill.exe -ArgumentList @('/PID', $api.Id, '/T') -PassThru -Wait -WindowStyle Hidden
                    $stop.Dispose()
                    if (!$api.WaitForExit(5000)) {
                        $stop = Start-Process -FilePath taskkill.exe -ArgumentList @('/PID', $api.Id, '/T', '/F') -PassThru -Wait -WindowStyle Hidden
                        $stop.Dispose()
                        $null = $api.WaitForExit(5000)
                    }
                }
            } finally {
                $api.Dispose()
            }
        }
    } finally {
        $probe.Dispose()
        $env:DATAPILOT_WEB_HOST_FILE = $previousHostFile
        $env:DATAPILOT_LLM_MODE = $previousMode
        $env:PYTHONUTF8 = $previousPythonUtf8
        if ($locationPushed) { Pop-Location }
    }
}

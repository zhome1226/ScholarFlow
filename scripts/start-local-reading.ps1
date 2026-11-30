$ErrorActionPreference = 'Stop'
$releaseRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$releaseBackend = Join-Path $releaseRoot 'local_backend'
$releasePython = Join-Path $releaseBackend '.venv\Scripts\python.exe'
$releaseFrontend = Join-Path $releaseRoot 'frontend\dist\index.html'
if (-not (Test-Path -LiteralPath $releasePython -PathType Leaf) -or
    -not (Test-Path -LiteralPath $releaseFrontend -PathType Leaf)) {
    throw 'Run .\scripts\setup-local-reading.ps1 first.'
}
if (Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue) {
    throw 'Port 8765 is in use. Stop or use the existing service; this script never stops processes.'
}

Write-Output 'Open http://127.0.0.1:8765/ after application startup. Stop with Ctrl+C.'
Push-Location -LiteralPath $releaseBackend
try {
    & $releasePython -m uvicorn mycotoxin_search.ui.app:app --host 127.0.0.1 --port 8765 --no-access-log
    if ($LASTEXITCODE -ne 0) { throw 'The local-reading server stopped with an error.' }
} finally {
    Pop-Location
}

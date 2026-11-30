param([string]$Python = '')
$ErrorActionPreference = 'Stop'
$releaseRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path
$releaseBackend = Join-Path $releaseRoot 'local_backend'
$releaseFrontend = Join-Path $releaseRoot 'frontend'
$releaseEnvironment = Join-Path $releaseBackend '.venv'
$releaseVenvPython = Join-Path $releaseEnvironment 'Scripts\python.exe'

if (-not (Test-Path -LiteralPath (Join-Path $releaseBackend 'pyproject.toml') -PathType Leaf)) {
    throw 'The local backend is missing from this checkout.'
}
$releaseNpm = (Get-Command npm.cmd -CommandType Application -ErrorAction Stop).Source

if (-not (Test-Path -LiteralPath $releaseVenvPython -PathType Leaf)) {
    $releasePythonArgs = @()
    if ($Python) {
        $releasePython = (Get-Command $Python -CommandType Application -ErrorAction Stop).Source
    } elseif (Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue) {
        $releasePython = (Get-Command py.exe -CommandType Application).Source
        $releasePythonArgs = @('-3.12')
    } else {
        $releasePython = (Get-Command python.exe -CommandType Application -ErrorAction Stop).Source
    }
    & $releasePython @releasePythonArgs -c 'import sys; sys.exit(int(sys.version_info < (3, 12)))'
    if ($LASTEXITCODE -ne 0) { throw 'Install Python 3.12 or supply -Python <path to python.exe>.' }
    & $releasePython @releasePythonArgs -m venv $releaseEnvironment
    if ($LASTEXITCODE -ne 0) { throw 'Could not create the release virtual environment.' }
}

& $releaseVenvPython -c "import sqlite3; sqlite3.connect(':memory:').execute('CREATE VIRTUAL TABLE probe USING fts5(body, tokenize=trigram)')"
if ($LASTEXITCODE -ne 0) { throw 'This Python installation lacks SQLite FTS5 with the trigram tokenizer.' }
& $releaseVenvPython -m pip install -e $releaseBackend
if ($LASTEXITCODE -ne 0) { throw 'Backend dependency installation failed.' }
& $releaseVenvPython -m pip check
if ($LASTEXITCODE -ne 0) { throw 'Backend dependency validation failed.' }

Push-Location -LiteralPath $releaseFrontend
try {
    & $releaseNpm ci --no-audit --no-fund
    if ($LASTEXITCODE -ne 0) { throw 'Frontend dependency installation failed.' }
    & $releaseNpm run build
    if ($LASTEXITCODE -ne 0) { throw 'Frontend build failed.' }
} finally {
    Pop-Location
}
Write-Output 'Setup complete. Run .\scripts\start-local-reading.ps1.'

# Foreground launcher for the Agent Bridge. Serves 127.0.0.1 on AGENT_BRIDGE_PORT (default 7788).
# Runs in this console until Ctrl+C; nothing is started in the background or hidden.
$ErrorActionPreference = 'Stop'

$repo = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repo

$python = Join-Path $repo '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    throw "Python not found at $python. Create the venv first."
}

# The package is installed into .venv in editable mode (pip install -e .), so no PYTHONPATH is needed.

# AGENT_BRIDGE_PORT is inherited by the Python process unchanged; show which port will be used.
$port = '7788'
if ($env:AGENT_BRIDGE_PORT) {
    $port = $env:AGENT_BRIDGE_PORT
}
Write-Host ('Agent Bridge on http://127.0.0.1:' + $port + ' (Ctrl+C to stop)')

& $python -m agent_bridge
exit $LASTEXITCODE

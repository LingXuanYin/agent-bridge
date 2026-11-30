# Foreground launcher for the Agent Bridge. Serves 127.0.0.1 on AGENT_BRIDGE_PORT (default 7788).
# Runs in this console until Ctrl+C; nothing is started in the background or hidden.
$ErrorActionPreference = 'Stop'

$repo = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $repo

# Prefer an agent-bridge command on PATH (pipx or a global install); otherwise run the repo's .venv.
$agentBridge = Get-Command agent-bridge -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
$python = Join-Path $repo '.venv\Scripts\python.exe'
if (-not $agentBridge -and -not (Test-Path -LiteralPath $python)) {
    throw "agent-bridge is not on PATH and Python was not found at $python. Install agent-bridge or create the venv first."
}

# The package is installed into .venv in editable mode (pip install -e .), so no PYTHONPATH is needed.

# AGENT_BRIDGE_PORT is inherited by the Python process unchanged; show which port will be used.
$port = '7788'
if ($env:AGENT_BRIDGE_PORT) {
    $port = $env:AGENT_BRIDGE_PORT
}
Write-Host ('Agent Bridge on http://127.0.0.1:' + $port + ' (Ctrl+C to stop)')

if ($agentBridge) {
    & $agentBridge.Source
} else {
    & $python -m agent_bridge
}
exit $LASTEXITCODE

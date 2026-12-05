param(
    [string]$Server,
    [string]$Distribution = $env:REMOTE_WS_WSL_DISTRO,
    [string]$WslUser = $env:REMOTE_WS_WSL_USER,
    [switch]$InWindow,
    [switch]$Close
)
$ErrorActionPreference = 'Stop'
$wslPrefix = @()
if (-not [string]::IsNullOrWhiteSpace($Distribution)) { $wslPrefix += @('-d', $Distribution) }
if (-not [string]::IsNullOrWhiteSpace($WslUser)) { $wslPrefix += @('-u', $WslUser) }
$projectRoot = Split-Path -Parent $PSScriptRoot
$wslRoot = (& wsl.exe @wslPrefix --exec wslpath -u $projectRoot)
if ($LASTEXITCODE -ne 0) { throw 'Cannot resolve the tool path in WSL.' }
$wslRoot = ($wslRoot -join "`n").Trim()
if ([string]::IsNullOrWhiteSpace($Server)) {
    $Server = (& wsl.exe @wslPrefix --exec python3 -B "$wslRoot/mcp/local_connection.py" resolve-server)
    if ($LASTEXITCODE -ne 0) { throw 'Cannot resolve the default server in WSL.' }
    $Server = ($Server -join "`n").Trim()
}
if ($Server.StartsWith('srv-')) { $Server = $Server.Substring(4) }
if ($Server -notmatch '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$') { throw 'Invalid server name in configuration.' }

function Quote-Argument([string]$Value) {
    if ($Value.Contains('"')) { throw 'An argument contains an unsupported quote.' }
    return '"' + $Value + '"'
}

if (-not $InWindow) {
    # Deliberately visible: the user types the SSH password in this window.
    $arguments = @('-NoProfile', '-ExecutionPolicy', 'Bypass', '-File',
        (Quote-Argument $PSCommandPath), '-Server', (Quote-Argument $Server), '-InWindow')
    if (-not [string]::IsNullOrWhiteSpace($Distribution)) { $arguments += @('-Distribution', (Quote-Argument $Distribution)) }
    if (-not [string]::IsNullOrWhiteSpace($WslUser)) { $arguments += @('-WslUser', (Quote-Argument $WslUser)) }
    if ($Close) { $arguments += '-Close' }
    Start-Process -FilePath "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" `
        -ArgumentList $arguments -WindowStyle Normal | Out-Null
    exit 0
}

$exitCode = 1
do {
  try {
    $Host.UI.RawUI.WindowTitle = "remote-ws | $Server"
    Write-Host "Tool: $projectRoot"
    $wslLabel = if ([string]::IsNullOrWhiteSpace($Distribution)) { '(default)' } else { $Distribution }
    $userLabel = if ([string]::IsNullOrWhiteSpace($WslUser)) { '(default)' } else { $WslUser }
    Write-Host "Server: $Server | WSL: $wslLabel | User: $userLabel"
    Write-Host 'Enter your SSH password in this window. The MCP client cannot read it.'
    $wslArgs = @($wslPrefix + @('--exec', 'bash', "$wslRoot/scripts/connect.sh", $Server))
    if ($Close) { $wslArgs += '--close' }
    & wsl.exe @wslArgs
    $exitCode = $LASTEXITCODE
    if ($exitCode -ne 0) { Write-Host "Connection failed (exit=$exitCode)." -ForegroundColor Red }
  } catch {
    $exitCode = 1
    Write-Host $_.Exception.Message -ForegroundColor Red
  }
  if ($exitCode -eq 0) { break }
  # Read only an explicit local retry choice, never SSH input or its output.
  $retryChoice = Read-Host 'Press R to retry in this window, or Enter to close'
} while ($retryChoice -eq 'r')
exit $exitCode

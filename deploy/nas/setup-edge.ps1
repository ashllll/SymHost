param(
    [Parameter(Mandatory = $false)]
    [string]$HubUrl = $(if ($env:SYMHOST_HUB_URL) { $env:SYMHOST_HUB_URL } else { "" }),
    [Parameter(Mandatory = $false)]
    [string]$HostId = "pc",
    [Parameter(Mandatory = $false)]
    [string]$HostName = "Windows PC",
    [Parameter(Mandatory = $false)]
    [string]$Token = "",
    [switch]$Schedule
)

$ErrorActionPreference = "Stop"
if (-not $HubUrl.Trim()) {
    throw "Missing -HubUrl (or env SYMHOST_HUB_URL), e.g. -HubUrl 'http://192.0.2.10:8880'"
}
$CleanHostId = ($HostId.Trim().ToLower())
if ($CleanHostId -notmatch '^[a-z0-9._-]{1,48}$') {
    throw "Invalid -HostId '$HostId': must match ^[A-Za-z0-9._-]{1,48}$"
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$PyConsole = (Get-Command python -ErrorAction Stop).Source
$SiblingPythonw = Join-Path (Split-Path $PyConsole -Parent) "pythonw.exe"
$PyBg = if (Test-Path $SiblingPythonw) { $SiblingPythonw } else { $PyConsole }

# Install standalone runtime copy under %LOCALAPPDATA%\SymHost\runtime so background Scheduled Task
# survives archiving/deleting ephemeral Git/Orca worktrees.
$SymHostAppDir = Join-Path $env:LOCALAPPDATA "SymHost"
$RuntimeRoot = Join-Path $SymHostAppDir "runtime"
$LogDir = Join-Path $SymHostAppDir "logs"
$LogFile = Join-Path $LogDir "edge-sync.log"
New-Item -ItemType Directory -Path $RuntimeRoot, $LogDir -Force | Out-Null

$RelFiles = @(
    "ai-town\fleet\edge_sync.py",
    "ai-town\fleet\fleet_agent.py",
    "palimpsest\chat-recall\recall.py"
)
foreach ($rel in $RelFiles) {
    $src = Join-Path $RepoRoot $rel
    $dst = Join-Path $RuntimeRoot $rel
    New-Item -ItemType Directory -Path (Split-Path $dst -Parent) -Force | Out-Null
    $bytes = [System.IO.File]::ReadAllBytes($src)
    $lfText = [System.Text.Encoding]::UTF8.GetString($bytes).Replace("`r`n", "`n")
    [System.IO.File]::WriteAllBytes($dst, (New-Object System.Text.UTF8Encoding($false)).GetBytes($lfText))
}
$EdgeSyncPy = Join-Path $RuntimeRoot "ai-town\fleet\edge_sync.py"

# Persist user-scoped edge config (~/.config/symhost/edge.json) so manual CLI `recall` in any shell
# (even before Windows broadcasts User environment variable changes) resolves the exact same host_id & hub_url.
$EdgeCfgDir = Join-Path $HOME ".config\symhost"
$EdgeCfgFile = Join-Path $EdgeCfgDir "edge.json"
New-Item -ItemType Directory -Path $EdgeCfgDir -Force | Out-Null
$CfgObj = [ordered]@{
    hub_url   = $HubUrl
    host_id   = $CleanHostId
    host_name = $HostName
}
if ($Token) { $CfgObj["token"] = $Token }
$CfgJson = ($CfgObj | ConvertTo-Json -Depth 4).Replace("`r`n", "`n")
[System.IO.File]::WriteAllBytes($EdgeCfgFile, (New-Object System.Text.UTF8Encoding($false)).GetBytes($CfgJson))

[Environment]::SetEnvironmentVariable("SYMHOST_HUB_URL", $HubUrl, "User")
[Environment]::SetEnvironmentVariable("CHAT_RECALL_HUB_URL", $HubUrl, "User")
[Environment]::SetEnvironmentVariable("CHAT_RECALL_HOST_ID", $CleanHostId, "User")
$env:SYMHOST_HUB_URL = $HubUrl
$env:CHAT_RECALL_HUB_URL = $HubUrl
$env:CHAT_RECALL_HOST_ID = $CleanHostId
if ($Token) {
    [Environment]::SetEnvironmentVariable("SYMHOST_EDGE_TOKEN", $Token, "User")
    [Environment]::SetEnvironmentVariable("CHAT_RECALL_HUB_TOKEN", $Token, "User")
    $env:SYMHOST_EDGE_TOKEN = $Token
    $env:CHAT_RECALL_HUB_TOKEN = $Token
} else {
    [Environment]::SetEnvironmentVariable("SYMHOST_EDGE_TOKEN", $null, "User")
    [Environment]::SetEnvironmentVariable("CHAT_RECALL_HUB_TOKEN", $null, "User")
    Remove-Item Env:SYMHOST_EDGE_TOKEN -ErrorAction SilentlyContinue
    Remove-Item Env:CHAT_RECALL_HUB_TOKEN -ErrorAction SilentlyContinue
}

Write-Host "[1/2] Running initial one-shot sync ($CleanHostId -> $HubUrl)..."
$ArgsList = @($EdgeSyncPy, "--hub", $HubUrl, "--host-id", $CleanHostId, "--name", $HostName, "--log-file", $LogFile, "--once")
if ($Token) { $ArgsList += @("--token", $Token) }
& $PyConsole @ArgsList
if ($LASTEXITCODE -ne 0) { throw "Initial edge_sync failed with exit code $LASTEXITCODE" }

if ($Schedule) {
    $TaskName = "SymHostEdgeSync"
    $SafeName = ($HostName -replace '["\r\n]', '').Trim()
    if (-not $SafeName) { $SafeName = "Windows PC" }
    # Token & Hub URL are read from User env / ~/.config/symhost/edge.json so plaintext secrets never enter Task XML
    $ArgStr = "`"$EdgeSyncPy`" --host-id `"$CleanHostId`" --name `"$SafeName`" --log-file `"$LogFile`" --once"
    $Action = New-ScheduledTaskAction -Execute $PyBg -Argument $ArgStr
    $Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) -RepetitionInterval (New-TimeSpan -Minutes 1)
    $Settings = New-ScheduledTaskSettingsSet `
        -AllowStartIfOnBatteries `
        -DontStopIfGoingOnBatteries `
        -DontStopOnIdleEnd `
        -ExecutionTimeLimit (New-TimeSpan -Minutes 10) `
        -MultipleInstances IgnoreNew `
        -StartWhenAvailable `
        -Hidden
    $RegTask = Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Force
    # Ensure indefinite repetition (clear finite Repetition.Duration / StopAtDurationEnd if PowerShell version populated one)
    if ($RegTask.Triggers -and $RegTask.Triggers[0].Repetition) {
        $RegTask.Triggers[0].Repetition.Duration = $null
        $RegTask.Triggers[0].Repetition.StopAtDurationEnd = $false
        Set-ScheduledTask -InputObject $RegTask | Out-Null
    }
    Write-Host "[2/2] Registered resilient background Scheduled Task '$TaskName' (every 1 min, runtime: $RuntimeRoot)."
} else {
    Write-Host "[2/2] Runtime & env vars configured at $RuntimeRoot. Add -Schedule to register automatic 2-min silent background sync."
}

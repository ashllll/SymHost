param(
    [string]$BinDir = (Join-Path $HOME ".local\bin")
)

$ErrorActionPreference = "Stop"

$RepoDir = if ($PSScriptRoot) { $PSScriptRoot } else { Split-Path -Parent $MyInvocation.MyCommand.Definition }
$SrcSkill = Join-Path $RepoDir "skill\SKILL.md"
$LedgerPy = Join-Path $RepoDir "token_ledger.py"

if (-not (Test-Path -LiteralPath $SrcSkill)) {
    Write-Error "未找到技能源文件: $SrcSkill"
    exit 1
}

$PythonExe = $null
foreach ($cand in @("python", "python3", "py")) {
    $cmd = Get-Command $cand -ErrorAction SilentlyContinue
    if ($cmd) {
        $PythonExe = $cmd.Source
        break
    }
}
if (-not $PythonExe) {
    throw "未检测到 Python 3.10+，请先安装 Python 并加入 PATH。"
}

New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
$TargetCmd = Join-Path $BinDir "token-ledger.cmd"
$CmdContent = "@echo off`r`n`"$PythonExe`" `"$LedgerPy`" %*`r`n"
[System.IO.File]::WriteAllText($TargetCmd, $CmdContent, (New-Object System.Text.UTF8Encoding($false)))
Write-Host "已安装命令包装器: $TargetCmd"

$CanonicalDir = Join-Path $HOME ".agents\skills\ai-token-ledger"
New-Item -ItemType Directory -Force -Path $CanonicalDir | Out-Null
Copy-Item -LiteralPath $SrcSkill -Destination (Join-Path $CanonicalDir "SKILL.md") -Force
Write-Host "已安装技能至: $(Join-Path $CanonicalDir 'SKILL.md')"

$ClaudeSkillDir = Join-Path $HOME ".claude\skills\ai-token-ledger"
$IsSameTarget = $false
if (Test-Path -LiteralPath $ClaudeSkillDir) {
    $it = Get-Item -LiteralPath $ClaudeSkillDir -Force
    if ($it.LinkType) { $IsSameTarget = $true }
}
if (-not $IsSameTarget) {
    New-Item -ItemType Directory -Force -Path $ClaudeSkillDir | Out-Null
    Copy-Item -LiteralPath $SrcSkill -Destination (Join-Path $ClaudeSkillDir "SKILL.md") -Force
}

Write-Host "安装完成。现在可在各 AI 客户端中直接通过 token-ledger 查询算力账单。"

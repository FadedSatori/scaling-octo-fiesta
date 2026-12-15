<#
.SYNOPSIS
  Mirror every GitHub repo you own to local disk, with dated snapshots.

.DESCRIPTION
  For each repo:
    1. mirrors/<name>.git  -- `git clone --mirror`, then `git remote update`
       on later runs. No --prune, so a branch deleted on GitHub stays here.
    2. snapshots/<yyyy-MM-dd>/<name>.bundle -- a single-file, point-in-time
       copy of every ref (`git bundle create --all`), verified after writing.
       A force-push or a deleted repo on GitHub cannot reach these.
  Snapshots older than -KeepDays are deleted. Exits 1 if any repo failed,
  so a scheduled task shows the run as failed.

  The repo list comes from, in order: -Repos, <BackupRoot>\repos.txt (one
  name per line), or `gh repo list <Owner>`. Using gh means a repo you create
  later is backed up with no change here. Private repos clone through Git
  Credential Manager, the same login `git push` uses.

  Restore one repo:  git clone <BackupRoot>\snapshots\<date>\<name>.bundle <name>
  Restore a mirror:  git clone <BackupRoot>\mirrors\<name>.git <name>

.EXAMPLE
  .\backup-repos.ps1 -BackupRoot E:\github-backup
.EXAMPLE
  .\backup-repos.ps1 -BackupRoot E:\github-backup -Register   # daily task, 03:17
#>
[CmdletBinding()]
param(
    [string]$Owner = 'FadedSatori',
    [string]$BackupRoot = $(if ($env:LOCALAPPDATA) { Join-Path $env:LOCALAPPDATA 'Hermes\repo-backups' } else { Join-Path $HOME 'repo-backups' }),
    [string[]]$Repos,
    [int]$KeepDays = 30,
    [switch]$Register,
    [string]$At = '03:17'
)

$ErrorActionPreference = 'Stop'

if ($Register) {
    $self = $MyInvocation.MyCommand.Path
    $exe = (Get-Process -Id $PID).Path   # register under the same PowerShell that ran this
    $arg = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$self`" -Owner $Owner -BackupRoot `"$BackupRoot`" -KeepDays $KeepDays"
    $action = New-ScheduledTaskAction -Execute $exe -Argument $arg
    $trigger = New-ScheduledTaskTrigger -Daily -At $At
    # StartWhenAvailable: a run missed while off or signed out happens at next sign-in.
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 2)
    Register-ScheduledTask -TaskName 'Hermes repo backup' -Action $action -Trigger $trigger `
        -Settings $settings -Description "Mirror $Owner GitHub repos to $BackupRoot" -Force | Out-Null
    Write-Host "Registered 'Hermes repo backup' daily at $At -> $BackupRoot" -ForegroundColor Green
    return
}

$mirrors = Join-Path $BackupRoot 'mirrors'
$snapRoot = Join-Path $BackupRoot 'snapshots'
$today = Join-Path $snapRoot (Get-Date -Format 'yyyy-MM-dd')
$log = Join-Path $BackupRoot 'backup.log'
New-Item -ItemType Directory -Force -Path $mirrors, $today | Out-Null

function Write-Log([string]$msg) {
    $line = '{0:yyyy-MM-dd HH:mm:ss} {1}' -f (Get-Date), $msg
    Add-Content -Path $log -Value $line
    Write-Host $line
}

# git reports progress on stderr. Under Windows PowerShell 5.1 with
# ErrorActionPreference=Stop, `git ... 2>&1` turns the first stderr line into
# a terminating error, so every fetch would "fail". Relax it per call and
# judge success by exit code only.
function Invoke-Git {
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try { $out = & git @args 2>&1; $code = $LASTEXITCODE } finally { $ErrorActionPreference = $old }
    if ($code -ne 0) { throw "git $($args -join ' ') exited ${code}: $(($out | Select-Object -Last 3) -join ' | ')" }
    $out | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] }
}

if (-not $Repos) {
    $listFile = Join-Path $BackupRoot 'repos.txt'
    if (Test-Path $listFile) {
        $Repos = Get-Content $listFile | ForEach-Object { $_.Trim() } | Where-Object { $_ -and -not $_.StartsWith('#') }
    } elseif (Get-Command gh -ErrorAction SilentlyContinue) {
        $Repos = gh repo list $Owner --limit 500 --json name --jq '.[].name'
        if ($LASTEXITCODE -ne 0) { throw "gh repo list failed; run 'gh auth login' or pass -Repos" }
    } else {
        throw "No repo list: pass -Repos, create $listFile, or install gh"
    }
}

# `pwsh -File ... -Repos a,b` (Task Scheduler, cmd) passes one string, not an array.
$Repos = @($Repos | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })

$failed = @()
foreach ($name in $Repos) {
    $dir = Join-Path $mirrors "$name.git"
    try {
        if (Test-Path $dir) {
            Invoke-Git -C $dir remote update | Out-Null
        } else {
            Invoke-Git clone --quiet --mirror "https://github.com/$Owner/$name.git" $dir | Out-Null
        }

        # An empty repo has no refs and git refuses to bundle it; the mirror is enough.
        if (-not (Invoke-Git -C $dir for-each-ref --count=1)) { Write-Log "OK   $name (empty, mirror only)"; continue }

        $bundle = Join-Path $today "$name.bundle"
        Invoke-Git -C $dir bundle create --quiet $bundle --all | Out-Null
        Invoke-Git -C $dir bundle verify --quiet $bundle | Out-Null
        Write-Log ('OK   {0} ({1:N0} KB)' -f $name, ((Get-Item $bundle).Length / 1KB))
    } catch {
        $failed += $name
        Write-Log "FAIL $name : $_"
    }
}

$cutoff = (Get-Date).Date.AddDays(-$KeepDays)
Get-ChildItem $snapRoot -Directory | Where-Object {
    $d = [datetime]::MinValue
    [datetime]::TryParseExact($_.Name, 'yyyy-MM-dd', $null, 'None', [ref]$d) -and $d -lt $cutoff
} | ForEach-Object { Remove-Item $_.FullName -Recurse -Force; Write-Log "PRUNE snapshot $($_.Name)" }

Write-Log ("DONE {0} ok, {1} failed {2}" -f ($Repos.Count - $failed.Count), $failed.Count, ($failed -join ' '))
if ($failed) { exit 1 }

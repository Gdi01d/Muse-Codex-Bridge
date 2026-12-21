<#
.SYNOPSIS
  Install the Chief Cat doorbell as a resident logon task (issue #14).
.DESCRIPTION
  Idempotent. If no doorbell state exists, creates ONE dedicated Codex
  session for dispatch (never reuses the owner's manual session), then
  baselines existing chief-cat issues so old issues are not replayed.
  Registers Scheduled Task "ChiefCatDoorbell" at logon and starts it.
  -Uninstall stops/removes the task only; state and logs are kept.
  Requires: python, gh (logged in), codex on PATH. No credentials read.
#>
param(
  [string]$RepoPath = "D:\Orca\orca-codex-sample",
  [string]$StateDir = "$env:LOCALAPPDATA\ChiefCatDoorbell",
  [switch]$Uninstall
)
$ErrorActionPreference = "Stop"
$TaskName = "ChiefCatDoorbell"

if ($Uninstall) {
  Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
  Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false -ErrorAction SilentlyContinue
  Write-Host "Task removed. State kept at $StateDir (delete manually if wanted)."
  return
}

foreach ($cmd in @("python", "gh", "codex")) {
  if (-not (Get-Command $cmd -ErrorAction SilentlyContinue)) { throw "$cmd not on PATH" }
}
if (-not (Test-Path "$RepoPath\scripts\chief_cat_doorbell.py")) { throw "doorbell script not found under $RepoPath (pull latest main first)" }
if (-not (Test-Path "$RepoPath\scripts\doorbell_resident.py")) { throw "resident script not found under $RepoPath (merge/pull the install PR first)" }
New-Item -ItemType Directory -Force $StateDir | Out-Null
Remove-Item "$StateDir\STOP" -ErrorAction SilentlyContinue

if (-not (Test-Path "$StateDir\state.json")) {
  Write-Host "Creating dedicated Codex dispatch session..."
  $prompt = "You are the dedicated Codex session for Chief Cat dispatch via the GitHub doorbell. Future turns will name an authorized issue to process. Reply only: ready"
  $events = & codex exec --sandbox workspace-write -C $RepoPath --model gpt-6.2-sol -c 'model_reasoning_effort="low"' --json $prompt
  if ($LASTEXITCODE -ne 0) { throw "codex exec failed (quota?); nothing installed, rerun when quota is back" }
  $session = $null
  foreach ($line in $events) {
    try { $e = $line | ConvertFrom-Json } catch { continue }
    if ($e.type -eq "thread.started") { $session = $e.thread_id }
  }
  if (-not $session) { throw "could not parse thread_id from codex --json output; nothing installed" }
  & python "$RepoPath\scripts\chief_cat_doorbell.py" --state-dir $StateDir --init --session $session --sandbox workspace-write
  if ($LASTEXITCODE -ne 0) { throw "doorbell --init failed" }
  Write-Host "Dedicated session bound: $session"
} else {
  Write-Host "Existing state found; keeping bound session (not overwriting)."
}

$pythonw = (Get-Command python).Source -replace "python\.exe$", "pythonw.exe"
if (-not (Test-Path $pythonw)) { $pythonw = (Get-Command python).Source }
$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$RepoPath\scripts\doorbell_resident.py`" --state-dir `"$StateDir`" --interval 60" -WorkingDirectory $RepoPath
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 5) -ExecutionTimeLimit (New-TimeSpan -Hours 0)
try {
  Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
  Start-ScheduledTask -TaskName $TaskName
} catch {
  # No admin rights: fall back to the Startup folder (same logon autostart).
  Write-Host "Task Scheduler denied; using Startup folder instead."
  $bat = "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Startup\ChiefCatDoorbell.bat"
  Set-Content $bat "@echo off`r`nstart `"`" /min `"$pythonw`" `"$RepoPath\scripts\doorbell_resident.py`" --state-dir `"$StateDir`" --interval 60"
  Start-Process $pythonw -ArgumentList @("$RepoPath\scripts\doorbell_resident.py", "--state-dir", $StateDir, "--interval", "60") -WindowStyle Hidden
}
Write-Host "Installed and started. Log: $StateDir\resident.log  Stop: create $StateDir\STOP or run with -Uninstall"

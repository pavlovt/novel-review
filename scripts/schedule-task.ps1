<#
.SYNOPSIS
  Register (or remove) a daily Windows scheduled task that runs `novel-review run`.
.PARAMETER Time
  Daily start time, HH:mm (default 03:00).
.PARAMETER Exe
  Path to novel-review.exe. Default: <repo>\.venv\Scripts\novel-review.exe.
.PARAMETER WorkingDirectory
  Folder holding config.yaml and the database (default: the repo root).
.PARAMETER TaskName
  Name of the scheduled task (default: novel-review daily).
.PARAMETER Remove
  Unregister the task instead of creating it.
.EXAMPLE
  .\scripts\schedule-task.ps1 -Time 02:30
  .\scripts\schedule-task.ps1 -Remove
.NOTES
  The AI review needs ANTHROPIC_API_KEY in the user environment of the account running the task.
#>
[CmdletBinding()]
param(
    [string]$Time = '03:00',
    [string]$Exe,
    [string]$WorkingDirectory,
    [string]$TaskName = 'novel-review daily',
    [switch]$Remove
)

$ErrorActionPreference = 'Stop'
$repo = Split-Path -Parent $PSScriptRoot

if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed task '$TaskName'."
    return
}

if (-not $Exe) { $Exe = Join-Path $repo '.venv\Scripts\novel-review.exe' }
if (-not $WorkingDirectory) { $WorkingDirectory = $repo }
if (-not (Test-Path $Exe)) { throw "Executable not found: $Exe (pass -Exe)" }
$at = [datetime]::ParseExact($Time, 'HH:mm', $null)

$action = New-ScheduledTaskAction -Execute $Exe -Argument 'run' -WorkingDirectory $WorkingDirectory
$trigger = New-ScheduledTaskTrigger -Daily -At $at
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 12)
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Write-Host "Registered '$TaskName': daily at $Time, running '$Exe run' in '$WorkingDirectory'."

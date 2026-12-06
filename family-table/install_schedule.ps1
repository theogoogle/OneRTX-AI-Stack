# Idempotently installs or updates the twice-weekly Windows Scheduled Task for The Family Table.
# Default cadence: Monday (Weekly edition) and Friday (Weekend edition) at the configured -Time (default 08:00).
# Usage:
#   powershell -ExecutionPolicy Bypass -File install_schedule.ps1 [-Time '08:00'] [-DaysOfWeek Monday,Friday]
param(
    [string]$Time = '08:00',
    [string[]]$DaysOfWeek = @('Monday', 'Friday')
)
$ErrorActionPreference = 'Stop'

$taskName = 'The Family Table - Daily Edition'
$runner = Join-Path $PSScriptRoot 'run.ps1'
if (-not (Test-Path $runner)) { throw "Missing runner script: $runner" }

$action = New-ScheduledTaskAction `
    -Execute 'powershell.exe' `
    -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$runner`" -Today" `
    -WorkingDirectory $PSScriptRoot

$resolvedDays = [System.DayOfWeek[]]@(
    $DaysOfWeek | ForEach-Object { $_ -split '[,\s]+' } | Where-Object { $_ } | ForEach-Object { [System.DayOfWeek]$_ }
)
if (-not $resolvedDays.Count) { throw "No valid DaysOfWeek provided." }

$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $resolvedDays -At $Time

$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -WakeToRun:$false `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 25) `
    -RestartCount 1 `
    -RestartInterval (New-TimeSpan -Minutes 3)

$principal = New-ScheduledTaskPrincipal `
    -UserId "$env:USERDOMAIN\$env:USERNAME" `
    -LogonType Interactive `
    -RunLevel Limited

Register-ScheduledTask `
    -TaskName $taskName `
    -Action $action `
    -Trigger $trigger `
    -Settings $settings `
    -Principal $principal `
    -Description "Generates The Family Table twice weekly (Monday Weekly edition & Friday Weekend edition), saves a Gmail draft, and prints a 1-page A4 copy." `
    -Force | Out-Null

$t = Get-ScheduledTask -TaskName $taskName
$info = Get-ScheduledTaskInfo -TaskName $taskName
Write-Host "Scheduled task ready: '$($t.TaskName)' | State=$($t.State) | Weekly on $($DaysOfWeek -join ', ') at $Time | NextRun=$($info.NextRunTime)"

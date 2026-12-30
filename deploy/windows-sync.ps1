# Registers a weekly Windows Scheduled Task for `valarchive sync`.
# NOT run automatically. Run from an elevated PowerShell when you want to enable it:
#   .\deploy\windows-sync.ps1
param(
    [string]$TaskName = "ValorantArchiveSync",
    [string]$DayOfWeek = "Wednesday",
    [string]$At = "06:30"
)

$ErrorActionPreference = "Stop"
$uv = (Get-Command uv -ErrorAction Stop).Source
$action = New-ScheduledTaskAction -Execute $uv -Argument "tool run valarchive sync"
$trigger = New-ScheduledTaskTrigger -Weekly -DaysOfWeek $DayOfWeek -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings -Force
Write-Host "Registered '$TaskName' ($DayOfWeek at $At)."

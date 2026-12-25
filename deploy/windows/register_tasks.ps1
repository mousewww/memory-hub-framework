# Register Memory Hub scheduled jobs on Windows (run as the target user).
# The .env file in the project root is loaded automatically by hub_config.
param([string]$Root = (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent))

$ErrorActionPreference = "Stop"
$python = (Get-Command python).Source
$mh = Join-Path $Root "mh.py"

function Register-MhTask($name, $arguments, $trigger) {
    $action = New-ScheduledTaskAction -Execute $python -Argument "`"$mh`" $arguments" -WorkingDirectory $Root
    $settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
}

Register-MhTask "MemoryHub-Sync" "sync" (New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 10))
Register-MhTask "MemoryHub-Tree" "tree" (New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 10))
Register-MhTask "MemoryHub-Embed" "embed" (New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 30))
Register-MhTask "MemoryHub-Health" "health" (New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Minutes 30))
Register-MhTask "MemoryHub-Backup" "backup" (New-ScheduledTaskTrigger -Daily -At "03:10")
Register-MhTask "MemoryHub-Auto" "auto" (New-ScheduledTaskTrigger -Once -At (Get-Date) -RepetitionInterval (New-TimeSpan -Hours 3))

Write-Host "Registered Memory Hub tasks under $Root"
Write-Host "Start the server with: .\deploy\windows\start_server.ps1"

# Start the Memory Hub HTTP + MCP server in the background on Windows.
param([string]$Root = (Split-Path (Split-Path $PSScriptRoot -Parent) -Parent))

$ErrorActionPreference = "Stop"
$python = (Get-Command python).Source
$mh = Join-Path $Root "mh.py"
$action = New-ScheduledTaskAction -Execute $python -Argument "`"$mh`" serve" -WorkingDirectory $Root
$trigger = New-ScheduledTaskTrigger -AtLogOn
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Seconds 10)
Register-ScheduledTask -TaskName "MemoryHub-Server" -Action $action -Trigger $trigger -Settings $settings -Force | Out-Null
Start-ScheduledTask -TaskName "MemoryHub-Server"
Write-Host "MemoryHub-Server started. Check: python $mh health"

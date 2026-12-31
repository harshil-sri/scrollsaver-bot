# Registers the ScrollSaver task: runs start.ps1 hidden at login, as you (no admin needed).
# Run once in a normal (non-admin) PowerShell:  pwsh -File scripts\install-task.ps1
# conhost --headless: Windows Terminal ignores -WindowStyle Hidden and leaves a window that,
# when closed, kills the restart loop.
$start = Join-Path $PSScriptRoot 'start.ps1'
$action  = New-ScheduledTaskAction -Execute 'conhost.exe' -Argument "--headless powershell.exe -NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$start`""
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$set     = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit 0 -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)
Register-ScheduledTask -TaskName 'ScrollSaver' -Action $action -Trigger $trigger -Settings $set -Description 'Scroll Saver Telegram bot (Instagram resources to Notion)' -Force | Out-Null
Start-ScheduledTask -TaskName 'ScrollSaver'
"ScrollSaver registered and started. Log: $HOME\.local\state\scrollsaver\start.log"

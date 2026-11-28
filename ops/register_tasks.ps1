# M5 schedule - Windows Task Scheduler. Run once, in PowerShell, from the repository root:
#
#     powershell -ExecutionPolicy Bypass -File ops\register_tasks.ps1
#
# It registers two tasks for the current user and exports them to ops\task_scheduler.xml
# and ops\task_scheduler_monitor.xml - commit those two files (the PDF asks for the
# exported XML). Check them in Task Scheduler (taskschd.msc) -> Task Scheduler Library.
#
#   steam-pipeline   every 6 h from 03:07 local (= 00:07 UTC in Istanbul, UTC+3):
#                    ops\run_scheduled.bat -> src\run_pipeline.py --scheduled
#   steam-monitor    the same, 20 minutes later: ops\run_monitor.bat -> src\monitor.py
#
# Settings that matter (Appendix B of the M5 PDF):
#   - S4U logon: runs whether you are logged on or not, without storing a password.
#   - "If the task is already running: Do not start a new instance" (the lock is still
#     required: it also protects against runs started by hand).
#   - StartWhenAvailable is OFF: a run missed while the laptop slept is NOT run later.
#     ingest.py heals itself on the next scheduled run anyway, and this keeps the
#     missed-run demonstration (docs/pipeline.md, section 4) honest.
#   - The batch files cd into the repository ("Start in") and use .venv\Scripts\python.exe.

$ErrorActionPreference = "Stop"
$repo = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$user = "$env:USERDOMAIN\$env:USERNAME"
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType S4U -RunLevel Limited
$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 4) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$settings.StartWhenAvailable = $false

function Register-Job($name, $batch, $start) {
    $trigger = New-ScheduledTaskTrigger -Daily -At $start
    $repeat = New-ScheduledTaskTrigger -Once -At $start -RepetitionInterval (New-TimeSpan -Hours 6) `
        -RepetitionDuration (New-TimeSpan -Hours 23 -Minutes 59)
    $trigger.Repetition = $repeat.Repetition
    $action = New-ScheduledTaskAction -Execute (Join-Path $repo $batch) -WorkingDirectory $repo
    Register-ScheduledTask -TaskName $name -Action $action -Trigger $trigger -Principal $principal `
        -Settings $settings -Description "M5 steam-catalog-trends-pipeline ($batch)" -Force | Out-Null
    Write-Host "registered $name -> $batch, every 6 h from $start"
}

Register-Job "steam-pipeline" "ops\run_scheduled.bat" "03:07"
Register-Job "steam-monitor" "ops\run_monitor.bat" "03:27"

Export-ScheduledTask -TaskName "steam-pipeline" | Out-File -Encoding utf8 (Join-Path $repo "ops\task_scheduler.xml")
Export-ScheduledTask -TaskName "steam-monitor" | Out-File -Encoding utf8 (Join-Path $repo "ops\task_scheduler_monitor.xml")
Write-Host "exported ops\task_scheduler.xml and ops\task_scheduler_monitor.xml - commit them"

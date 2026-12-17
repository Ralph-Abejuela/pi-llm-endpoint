# Registers the endpoint for the current user so it is listening after every
# logon: pythonw runs shim.py with no console window and ~19 MB idle working set.

param(
  [string]$Pythonw = "",
  [string]$Task = "llm-endpoint",
  [switch]$Remove
)

$ErrorActionPreference = 'Stop'
if (-not $Pythonw) {
  $found = Get-Command pythonw.exe -ErrorAction SilentlyContinue
  if (-not $found) { throw "pythonw.exe not found on PATH; pass -Pythonw <path>" }
  $Pythonw = $found.Source
}
$shim = Join-Path (Split-Path -Parent $PSScriptRoot) "shim.py"
if (-not (Test-Path $Pythonw)) { throw "pythonw not found: $Pythonw" }
if (-not (Test-Path $shim)) { throw "shim not found: $shim" }

if ($Remove) {
  Unregister-ScheduledTask -TaskName $Task -Confirm:$false -ErrorAction SilentlyContinue
  "removed scheduled task $Task"
  return
}

$action = New-ScheduledTaskAction -Execute $Pythonw -Argument "`"$shim`"" -WorkingDirectory (Split-Path -Parent $shim)
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
  -MultipleInstances IgnoreNew -Hidden
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $Task -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
  Where-Object { $_.CommandLine -like '*shim.py*' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 1
Start-ScheduledTask -TaskName $Task
"registered $Task at logon -> $Pythonw `"$shim`""
Start-Sleep -Seconds 3
Get-ScheduledTask -TaskName $Task | Select-Object TaskName, State | Format-Table -AutoSize
try {
  $cfg = Get-Content -Raw (Join-Path (Split-Path -Parent $PSScriptRoot) 'config.json') | ConvertFrom-Json
  $listen = if ($cfg.listen.host) { $cfg.listen.host } else { '127.0.0.1' }
  Invoke-RestMethod -Uri "http://${listen}:$($cfg.listen.port)/v1/models" -TimeoutSec 5 | ConvertTo-Json -Depth 5
} catch {
  "endpoint not answering yet: $($_.Exception.Message)"
}

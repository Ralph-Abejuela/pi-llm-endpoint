# Registers the endpoint for the current user so it is listening after every
# logon: pythonw runs shim.py with no console window and ~19 MB idle working set.

param(
  [string]$Pythonw = "",
  [string]$Task = "llm-endpoint",
  [switch]$Remove
)

$ErrorActionPreference = 'Stop'
$shim = Join-Path (Split-Path -Parent $PSScriptRoot) "shim.py"
if (-not (Test-Path $shim)) { throw "shim not found: $shim" }

if ($Remove) {
  Unregister-ScheduledTask -TaskName $Task -Confirm:$false -ErrorAction SilentlyContinue
  "removed scheduled task $Task"
  return
}

function Resolve-Python([string]$hint) {
  if ($hint) {
    $c = @($hint)
    if ((Split-Path -Leaf $hint) -ieq 'python.exe') {
      $c = @((Join-Path (Split-Path -Parent $hint) 'pythonw.exe'), $hint)
    }
    foreach ($x in $c) {
      if (Test-Path -LiteralPath $x -PathType Leaf) { return (Resolve-Path -LiteralPath $x).Path }
    }
    throw "python not found: $hint"
  }
  $candidates = @()
  foreach ($name in 'pythonw.exe', 'python.exe') {
    $cmd = Get-Command $name -ErrorAction SilentlyContinue
    if ($cmd) {
      $candidates += (Join-Path (Split-Path -Parent $cmd.Source) 'pythonw.exe')
      $candidates += $cmd.Source
    }
  }
  $py = Get-Command py.exe -ErrorAction SilentlyContinue
  if ($py) {
    try {
      $exe = & $py.Source -3 -c "import os, sys; print(os.path.join(os.path.dirname(sys.executable), 'pythonw.exe'))" 2>$null | Select-Object -Last 1
      if ($exe) { $candidates += $exe.Trim() }
    } catch {}
  }
  foreach ($root in 'HKCU:\Software\Python\PythonCore', 'HKLM:\SOFTWARE\Python\PythonCore') {
    foreach ($ver in Get-ChildItem $root -ErrorAction SilentlyContinue) {
      $props = Get-ItemProperty (Join-Path $ver.PSPath 'InstallPath') -ErrorAction SilentlyContinue
      foreach ($val in @($props.WindowedExecutablePath, $props.ExecutablePath)) {
        if ($val) {
          $candidates += $val
          $candidates += (Join-Path (Split-Path -Parent $val) 'pythonw.exe')
        }
      }
    }
  }
  foreach ($pattern in @(
      (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python3*\pythonw.exe'),
      (Join-Path $env:ProgramFiles 'Python3*\pythonw.exe'),
      (Join-Path $env:USERPROFILE 'scoop\apps\python\current\pythonw.exe'),
      'C:\Python3*\pythonw.exe')) {
    $candidates += @(Get-ChildItem -Path $pattern -ErrorAction SilentlyContinue | ForEach-Object FullName)
  }
  $pythonw = $candidates | Where-Object {
    $_ -and (Split-Path -Leaf $_) -ieq 'pythonw.exe' -and (Test-Path -LiteralPath $_ -PathType Leaf)
  } | Select-Object -First 1
  if ($pythonw) { return (Resolve-Path -LiteralPath $pythonw).Path }
  $python = $candidates | Where-Object {
    $_ -and (Split-Path -Leaf $_) -ieq 'python.exe' -and (Test-Path -LiteralPath $_ -PathType Leaf)
  } | Select-Object -First 1
  if ($python) {
    Write-Warning "pythonw.exe not found, using $python (a console window may show at logon)"
    return (Resolve-Path -LiteralPath $python).Path
  }
  throw "Python not found on PATH, py launcher, registry or common install dirs; pass -Pythonw <path>"
}

$Pythonw = Resolve-Python $Pythonw

$action = New-ScheduledTaskAction -Execute $Pythonw -Argument "`"$shim`"" -WorkingDirectory (Split-Path -Parent $shim)
$trigger = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
  -MultipleInstances IgnoreNew -Hidden
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $Task -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Force | Out-Null
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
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

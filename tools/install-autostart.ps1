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

function Get-PeSubsystem([string]$path) {
  try {
    $fs = [System.IO.File]::OpenRead($path)
    try {
      $br = [System.IO.BinaryReader]::new($fs)
      $fs.Position = 0x3c
      $pe = $br.ReadInt32()
      $fs.Position = $pe + 0x5c
      return [int]$br.ReadUInt16()
    } finally {
      $fs.Dispose()
    }
  } catch {
    return 0
  }
}

function Test-Pythonw([string]$path) {
  if (-not $path) { return $false }
  if ((Split-Path -Leaf $path) -ine 'pythonw.exe') { return $false }
  if (-not (Test-Path -LiteralPath $path -PathType Leaf)) { return $false }
  return ((Get-PeSubsystem $path) -eq 2)
}

function Get-PythonHome([string]$exe) {
  if (-not $exe) { return }
  if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { return }
  if ((Get-Item -LiteralPath $exe).Length -eq 0) { return }
  try {
    $out = & $exe -c "import sys; print(sys.executable)" 2>$null | Select-Object -Last 1
    if ($out) { return (Split-Path -Parent ($out.Trim())) }
  } catch {}
  return
}

function Get-PythonHomes {
  $homes = @()
  foreach ($name in 'python.exe', 'pythonw.exe') {
    foreach ($cmd in @(Get-Command $name -All -ErrorAction SilentlyContinue)) {
      $dir = Split-Path -Parent $cmd.Source
      $homes += $dir
      $real = Get-PythonHome (Join-Path $dir 'python.exe')
      if ($real) { $homes += $real }
    }
  }
  $py = Get-Command py.exe -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($py) {
    $real = Get-PythonHome $py.Source
    if ($real) { $homes += $real }
  }
  foreach ($root in 'HKCU:\Software\Python\PythonCore', 'HKLM:\SOFTWARE\Python\PythonCore') {
    foreach ($ver in Get-ChildItem $root -ErrorAction SilentlyContinue) {
      $props = Get-ItemProperty (Join-Path $ver.PSPath 'InstallPath') -ErrorAction SilentlyContinue
      foreach ($val in @($props.ExecutablePath, $props.WindowedExecutablePath)) {
        if ($val) { $homes += (Split-Path -Parent $val) }
      }
    }
  }
  $fixed = @(
    (Join-Path $env:USERPROFILE 'scoop\apps\python\current'),
    (Join-Path $env:LOCALAPPDATA 'miniconda3'),
    (Join-Path $env:LOCALAPPDATA 'anaconda3'),
    (Join-Path $env:USERPROFILE 'miniconda3'),
    (Join-Path $env:USERPROFILE 'anaconda3'))
  $globs = @(
    (Join-Path $env:LOCALAPPDATA 'Programs\Python\Python3*'),
    (Join-Path $env:ProgramFiles 'Python3*'),
    (Join-Path $env:APPDATA 'uv\python\*'),
    'C:\Python3*')
  $uv = Get-Command uv.exe -ErrorAction SilentlyContinue | Select-Object -First 1
  if ($uv) {
    try {
      $uvdir = & $uv.Source python dir 2>$null | Select-Object -Last 1
      if ($uvdir) { $globs += (Join-Path $uvdir.Trim() '*') }
    } catch {}
  }
  $homes += @($fixed | Where-Object { Test-Path -LiteralPath $_ -PathType Container })
  $homes += @(Get-ChildItem -Path $globs -Directory -ErrorAction SilentlyContinue | ForEach-Object FullName)
  $homes | Where-Object { $_ } | Select-Object -Unique
}

function Resolve-Python([string]$hint, [switch]$Windowed) {
  $name = if ($Windowed) { 'pythonw.exe' } else { 'python.exe' }
  $dirs = @()
  if ($hint) {
    if (-not (Test-Path -LiteralPath $hint)) { throw "not found: $hint" }
    $full = (Resolve-Path -LiteralPath $hint).Path
    if (Test-Path -LiteralPath $full -PathType Container) { $dirs += $full }
    else { $dirs += (Split-Path -Parent $full) }
  } else {
    $dirs = @(Get-PythonHomes)
  }
  foreach ($d in $dirs) {
    $p = Join-Path $d $name
    if ($Windowed) {
      if (Test-Pythonw $p) { return (Resolve-Path -LiteralPath $p).Path }
    } elseif ((Test-Path -LiteralPath $p -PathType Leaf) -and (Get-PythonHome $p)) {
      return (Resolve-Path -LiteralPath $p).Path
    }
  }
  if ($hint) { throw "no usable $name next to $hint" }
  return $null
}

$hiddenVbs = Join-Path (Split-Path -Parent $shim) 'shim-hidden.vbs'
$action = $null
$launcher = $null
$resolved = Resolve-Python $Pythonw -Windowed
if ($resolved) {
  $action = New-ScheduledTaskAction -Execute $resolved -Argument "`"$shim`"" -WorkingDirectory (Split-Path -Parent $shim)
  $launcher = $resolved
  if (Test-Path -LiteralPath $hiddenVbs) { Remove-Item -LiteralPath $hiddenVbs -Force }
}
if (-not $action) {
  $python = Resolve-Python $Pythonw
  if (-not $python) { throw "Python not found on PATH, py launcher, registry or common install dirs; pass -Pythonw <path to python.exe or pythonw.exe>" }
  $vbs = @"
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "$(Split-Path -Parent $shim)"
sh.Run """$python"" ""$shim""", 0, False
"@
  Set-Content -LiteralPath $hiddenVbs -Value $vbs -Encoding ascii
  $wscript = Join-Path $env:SystemRoot 'System32\wscript.exe'
  $action = New-ScheduledTaskAction -Execute $wscript -Argument "//B //Nologo `"$hiddenVbs`"" -WorkingDirectory (Split-Path -Parent $shim)
  $launcher = "wscript.exe $hiddenVbs -> $python"
}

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
"registered $Task at logon -> $launcher"
Start-Sleep -Seconds 3
Get-ScheduledTask -TaskName $Task | Select-Object TaskName, State | Format-Table -AutoSize
try {
  $cfg = Get-Content -Raw (Join-Path (Split-Path -Parent $PSScriptRoot) 'config.json') | ConvertFrom-Json
  $listen = if ($cfg.listen.host) { $cfg.listen.host } else { '127.0.0.1' }
  Invoke-RestMethod -Uri "http://${listen}:$($cfg.listen.port)/v1/models" -TimeoutSec 5 | ConvertTo-Json -Depth 5
} catch {
  "endpoint not answering yet: $($_.Exception.Message)"
}

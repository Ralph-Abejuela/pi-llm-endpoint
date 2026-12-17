# Simulates a fresh boot: kills the endpoint and its backend, starts only the
# scheduled task, then checks that the endpoint answers and loads the model on
# the first request.

param(
  [string]$Task = "llm-endpoint",
  [string]$Base = "",
  [string]$Config = "config.json"
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$cfg = Get-Content -Raw (Join-Path $root $Config) | ConvertFrom-Json
if (-not $Base) { $Base = "http://$($cfg.listen.host):$($cfg.listen.port)" }

Get-ScheduledTask -TaskName $Task | Stop-ScheduledTask -ErrorAction SilentlyContinue
Get-Process llama-server -ErrorAction SilentlyContinue | Stop-Process -Force
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
  Where-Object { $_.CommandLine -like '*shim.py*' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 2
"before: shim procs={0} backend procs={1}" -f `
  @(Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" | Where-Object { $_.CommandLine -like '*shim.py*' }).Count,
  @(Get-Process llama-server -ErrorAction SilentlyContinue).Count

Start-ScheduledTask -TaskName $Task
$deadline = (Get-Date).AddSeconds(30)
$up = $false
while ((Get-Date) -lt $deadline) {
  try { $status = Invoke-RestMethod -Uri "$Base/status" -TimeoutSec 3; $up = $true; break } catch { Start-Sleep -Milliseconds 400 }
}
if (-not $up) { throw "endpoint did not answer after the task started" }
"after task start: task={0} backend_running={1} shim procs={2}" -f `
  (Get-ScheduledTask -TaskName $Task).State, $status.backend_running,
  @(Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" | Where-Object { $_.CommandLine -like '*shim.py*' }).Count

$body = @{
  model = $cfg.backend.alias
  messages = @(@{ role = 'user'; content = 'Reply with the single word: ready' })
  max_tokens = 16
  stream = $false
} | ConvertTo-Json -Depth 6
$timer = [System.Diagnostics.Stopwatch]::StartNew()
$reply = Invoke-RestMethod -Uri "$Base/v1/chat/completions" -Method Post -ContentType 'application/json' -Body $body -TimeoutSec 600
$timer.Stop()
"first call after boot: {0:N2}s, text={1}, backend procs={2}" -f `
  $timer.Elapsed.TotalSeconds, (($reply.choices[0].message.content -replace '\s+', ' ')), @(Get-Process llama-server -ErrorAction SilentlyContinue).Count
$status = Invoke-RestMethod -Uri "$Base/status" -TimeoutSec 10
"status: backend_running={0} starts={1} parallel_slots={2} context={3}" -f `
  $status.backend_running, $status.starts, $status.parallel_slots, $status.context

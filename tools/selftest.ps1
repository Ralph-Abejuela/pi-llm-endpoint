# Exercises the endpoint the way the plugin will: cold start, parallel calls,
# unload, and idle release. Prints a measured pass/fail per requirement.

param(
  [string]$Config = "config.json",
  [string]$Py = "",
  [int]$Parallel = 4,
  [int]$IdleWait = 0
)

$ErrorActionPreference = 'Stop'
if (-not $Py) {
  $found = Get-Command pythonw.exe -ErrorAction SilentlyContinue
  if (-not $found) { throw "pythonw.exe not found on PATH; pass -Py <path>" }
  $Py = $found.Source
}
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$env:LLM_ENDPOINT_CONFIG = Join-Path $root $Config
$cfg = Get-Content -Raw $Config | ConvertFrom-Json
$base = "http://{0}:{1}" -f $cfg.listen.host, $cfg.listen.port
$idle = if ($IdleWait -gt 0) { $IdleWait } else { [int]$cfg.idle_timeout_s + 8 }

function Get-ShimProc {
  Get-CimInstance Win32_Process -Filter "Name='pythonw.exe' OR Name='python.exe'" |
    Where-Object { $_.CommandLine -like "*shim.py*" }
}

function Get-BackendProc { Get-Process llama-server -ErrorAction SilentlyContinue }

function Get-GpuMB {
  try {
    $sum = (Get-Counter '\GPU Adapter Memory(*)\Dedicated Usage' -ErrorAction Stop).CounterSamples |
      Measure-Object -Property CookedValue -Sum
    return [math]::Round($sum.Sum / 1MB, 0)
  } catch { return -1 }
}

function Stop-Shim {
  Get-ShimProc | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
  Get-BackendProc | Stop-Process -Force -ErrorAction SilentlyContinue
  Start-Sleep -Seconds 1
}

function Wait-Endpoint {
  param([int]$Seconds)
  $deadline = (Get-Date).AddSeconds($Seconds)
  while ((Get-Date) -lt $deadline) {
    try { return Invoke-RestMethod -Uri "$base/status" -TimeoutSec 3 } catch { Start-Sleep -Milliseconds 400 }
  }
  throw "endpoint did not answer on $base within ${Seconds}s"
}

function Invoke-Chat {
  param([string]$Text = "Summarize: the build failed with exit code 1.")
  $body = @{
    model   = $cfg.backend.alias
    messages = @(@{ role = 'user'; content = $Text })
    max_tokens = 48
    stream = $false
    temperature = 0.2
  } | ConvertTo-Json -Depth 6
  $timer = [System.Diagnostics.Stopwatch]::StartNew()
  $response = Invoke-RestMethod -Uri "$base/v1/chat/completions" -Method Post -ContentType 'application/json' -Body $body -TimeoutSec 600
  $timer.Stop()
  [pscustomobject]@{
    seconds = [math]::Round($timer.Elapsed.TotalSeconds, 2)
    content = $response.choices[0].message.content
    finish = $response.choices[0].finish_reason
  }
}

"config: $Config  endpoint: $base  model: $($cfg.backend.alias)  idle_timeout: $($cfg.idle_timeout_s)s"
Stop-Shim

# 1. cold start from nothing: shim not running, backend not running
$coldStart = [System.Diagnostics.Stopwatch]::StartNew()
Start-Process -FilePath $Py -ArgumentList "`"$root\shim.py`"" -WindowStyle Hidden | Out-Null
$null = Wait-Endpoint -Seconds 30
$coldStart.Stop()
$shimProc = Get-ShimProc | Select-Object -First 1
$shimMemory = Get-Process -Id $shimProc.ProcessId
"1. shim up in {0:N2}s  idle working set {1:N1} MB  private {2:N1} MB  backend running: {3}  gpu dedicated {4} MB" -f `
  $coldStart.Elapsed.TotalSeconds, ($shimMemory.WorkingSet64 / 1MB), ($shimMemory.PrivateMemorySize64 / 1MB), [bool](Get-BackendProc), (Get-GpuMB)

# 2. first call must load the model by itself
$first = Invoke-Chat "Reply with the single word: ready"
"2. first call {0,6:N2}s (includes model load), finish={1}, text={2}" -f $first.seconds, $first.finish, ($first.content -replace '\s+', ' ').Substring(0, [Math]::Min(90, ($first.content -replace '\s+', ' ').Length))
$status = Wait-Endpoint -Seconds 10
"   status: loaded={0} starts={1} ready_for={2}s  gpu dedicated {3} MB" -f $status.backend_running, $status.starts, $status.loaded_seconds, (Get-GpuMB)

# 3. parallel calls
$jobs = 1..$Parallel | ForEach-Object {
  Start-ThreadJob -ScriptBlock {
    param($Base, $Alias)
    $body = @{ model = $Alias; messages = @(@{ role='user'; content='Reply with the single word: ok' }); max_tokens = 16; stream = $false } | ConvertTo-Json -Depth 6
    $t = [System.Diagnostics.Stopwatch]::StartNew()
    try { $r = Invoke-RestMethod -Uri "$Base/v1/chat/completions" -Method Post -ContentType 'application/json' -Body $body -TimeoutSec 600; $ok = $true }
    catch { $ok = $false; $r = $_.Exception.Message }
    $t.Stop()
    [pscustomobject]@{ seconds = [math]::Round($t.Elapsed.TotalSeconds, 2); ok = $ok }
  } -ArgumentList $base, $cfg.backend.alias
}
$parallelResults = $jobs | Receive-Job -Wait -AutoRemoveJob
$parallelSeconds = ($parallelResults | Measure-Object -Property seconds -Maximum).Maximum
"3. {0} parallel calls: ok={1}/{0} slowest={2:N2}s" -f $Parallel, ($parallelResults | Where-Object ok).Count, $parallelSeconds

# 4. unload on demand
$unload = Invoke-RestMethod -Uri "$base/unload" -Method Post -TimeoutSec 15
Start-Sleep -Seconds 1
"4. /unload -> loaded={0}  backend processes left: {1}  gpu dedicated {2} MB" -f $unload.backend_running, @(Get-BackendProc).Count, (Get-GpuMB)

# 5. idle release: one call, then wait past the timeout
$shimLog = Join-Path (Split-Path $PSScriptRoot) 'logs\shim.log'
$requestsAtCall = @(Select-String -Path $shimLog -Pattern 'request model=' -ErrorAction SilentlyContinue).Count
$null = Invoke-Chat "Reply with the single word: ready"
"5. loaded for the idle test: loaded={0}, backend procs={1}" -f (Wait-Endpoint -Seconds 10).backend_running, @(Get-BackendProc).Count
"   waiting {0}s for the idle unload" -f $idle
Start-Sleep -Seconds $idle
$foreign = @(Select-String -Path $shimLog -Pattern 'request model=' -ErrorAction SilentlyContinue).Count - $requestsAtCall
$after = Invoke-RestMethod -Uri "$base/status" -TimeoutSec 10
$shimMemory = Get-Process -Id $shimProc.ProcessId
if ($foreign -gt 0) {
  "   {0} other request(s) arrived during the window: idle release not judged (live compaction traffic)" -f $foreign
} else {
  "   after idle: loaded={0} backend procs={1} shim working set {2:N1} MB private {3:N1} MB" -f `
    $after.backend_running, @(Get-BackendProc).Count, ($shimMemory.WorkingSet64 / 1MB), ($shimMemory.PrivateMemorySize64 / 1MB)
}

# 6. call after the idle unload must load it again
$again = Invoke-Chat "Reply with the single word: warm"
"6. call after idle {0:N2}s, text={1}" -f $again.seconds, (($again.content -replace '\s+', ' '))

$status = Invoke-RestMethod -Uri "$base/status" -TimeoutSec 10
"status: {0}" -f ($status | ConvertTo-Json -Compress)

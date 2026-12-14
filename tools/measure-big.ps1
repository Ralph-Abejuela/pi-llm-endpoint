# Loads the endpoint the way the plugin does and times the largest compaction
# prompt in the plugin's set, reporting GPU memory before and while loaded.

param(
  [string]$Config = "config.json",
  [string]$Case = "prompts\leaf-big.json",
  [int]$MaxTokens = 1024,
  [string]$Json = "logs\final.jsonl",
  [int]$Show = 700
)

$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$env:LLM_ENDPOINT_CONFIG = Join-Path $root $Config
$cfg = Get-Content -Raw $Config | ConvertFrom-Json
$base = "http://{0}:{1}" -f $cfg.listen.host, $cfg.listen.port
$py = (Get-Command python.exe -ErrorAction Stop).Source
$pyw = (Get-Command pythonw.exe -ErrorAction Stop).Source

function Get-GpuMB {
  try {
    $samples = (Get-Counter '\GPU Adapter Memory(*)\Dedicated Usage' -ErrorAction Stop).CounterSamples
    $sum = ($samples | Measure-Object -Property CookedValue -Sum).Sum
    return [math]::Round($sum / 1MB, 0)
  } catch {
    return -1
  }
}

Get-Process llama-server -ErrorAction SilentlyContinue | Stop-Process -Force
Get-CimInstance Win32_Process -Filter "Name='pythonw.exe'" |
  Where-Object { $_.CommandLine -like '*shim.py*' } |
  ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 2

Start-Process -FilePath $pyw -ArgumentList "`"$root\shim.py`"" -WindowStyle Hidden | Out-Null
$deadline = (Get-Date).AddSeconds(30)
while ((Get-Date) -lt $deadline) {
  try { $status = Invoke-RestMethod -Uri "$base/status" -TimeoutSec 3; break } catch { Start-Sleep -Milliseconds 400 }
}
"idle: backend_running={0}, gpu {1} MB" -f $status.backend_running, (Get-GpuMB)

& $py tools\bench.py --url "$base/v1/chat/completions" --model $cfg.backend.alias --case $Case --max-tokens $MaxTokens --show $Show --json $Json 2>&1

"loaded: gpu {0} MB" -f (Get-GpuMB)
$status = Invoke-RestMethod -Uri "$base/status" -TimeoutSec 10
"status: {0}" -f ($status | ConvertTo-Json -Compress)
"--- backend log tail ---"
Get-Content logs\llama-server.log -Tail 3

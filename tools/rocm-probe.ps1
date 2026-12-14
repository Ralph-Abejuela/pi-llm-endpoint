# Measures the ROCm llama.cpp backend (LM Studio 2.21.0 + vendor runtime v5) on
# the same compaction prompts, so its prefill can be compared with Vulkan.

param(
  [string]$Case = "prompts\prefill-8k.json",
  [int]$MaxTokens = 8,
  [string[]]$Combos = @('fa-on', 'fa-off'),
  [string]$Tag = 'rocm8k',
  [switch]$ParallelTest
)

$ErrorActionPreference = 'Stop'
$Combos = @($Combos | ForEach-Object { $_ -split ',' } | Where-Object { $_ })
$here = Split-Path -Parent $PSScriptRoot
Set-Location $here
$backend = "$env:USERPROFILE\.lmstudio\extensions\backends\llama.cpp-win-x86_64-amd-rocm-avx2-2.21.0"
$vendor = "$env:USERPROFILE\.lmstudio\extensions\backends\vendor\win-llama-rocm-vendor-v5\bin"
$exe = Join-Path $backend "llama-server.exe"
$py = (Get-Command python.exe -ErrorAction Stop).Source
$model = "$env:USERPROFILE\Documents\models\Qwen3.5-4B-Q4_K_M.gguf"
$alias = "qwen3.5-4b"
$env:PATH = "$vendor;$backend;$env:PATH"

function Wait-Health {
  param([int]$Seconds)
  $deadline = (Get-Date).AddSeconds($Seconds)
  while ((Get-Date) -lt $deadline) {
    try { $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8081/health' -TimeoutSec 3; if ($health.status -eq 'ok') { return $true } } catch { }
    Start-Sleep -Milliseconds 500
  }
  return $false
}

Get-Process llama-server -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Seconds 2

foreach ($combo in $Combos) {
  $fa = if ($combo -like 'fa-off*') { 'off' } else { 'on' }
  $kv = if ($combo -like '*f16*') { 'f16' } else { 'f16' }
  $ub = if ($combo -match 'ub(\d+)') { $Matches[1] } else { '2048' }
  $np = if ($combo -match 'np(\d+)') { $Matches[1] } else { '4' }
  $log = "logs\$Tag-$combo.log"
  $args = @('-m', $model, '--alias', $alias, '--host', '127.0.0.1', '--port', '8081', '-ngl', '99',
    '-c', '65536', '-np', $np, '-kvu', '-fa', $fa, '-ctk', $kv, '-ctv', $kv, '-ub', $ub, '-t', '8',
    '--jinja', '--no-webui')
  $started = Get-Date
  Start-Process -FilePath $exe -WindowStyle Hidden -RedirectStandardOutput $log -RedirectStandardError "$log.err" -ArgumentList $args | Out-Null
  if (-not (Wait-Health -Seconds 300)) {
    "FAIL $combo"
    Get-Process llama-server -ErrorAction SilentlyContinue | Stop-Process -Force
    continue
  }
  $load = [math]::Round(((Get-Date) - $started).TotalSeconds, 1)
  & $py tools\bench.py --url http://127.0.0.1:8081/v1/chat/completions --model $alias --case $Case --max-tokens $MaxTokens --show 0 --json "logs\$Tag.jsonl" --chat-kwargs '{"enable_thinking": false}' 2>&1 | Out-Null
  $record = Get-Content "logs\$Tag.jsonl" -Tail 1 | ConvertFrom-Json
  $timing = Select-String -Path "$log.err" -Pattern 'prompt processing, n_tokens' -ErrorAction SilentlyContinue |
    ForEach-Object { $_.Line.Trim() } | Select-Object -Last 1
  "== $combo ($Case): load ${load}s, request $($record.total_s)s, bytes=$($record.bytes), finish=$($record.finish)"
  "   $timing"
  if ($ParallelTest) {
    & $py tools\bench.py --url http://127.0.0.1:8081/v1/chat/completions --model $alias --case $Case --max-tokens $MaxTokens --repeat 4 --concurrency 4 --show 0 --json "logs\$Tag.jsonl" 2>&1 | Select-String -Pattern '^case=' | ForEach-Object { "   parallel4: " + $_.Line }
  }
  Get-Process llama-server -ErrorAction SilentlyContinue | Stop-Process -Force
  Start-Sleep -Seconds 2
}
"DONE"

# Measures prompt-processing throughput for one fixed 8K-token compaction
# prompt across llama-server flag combinations, so the fastest safe set wins
# without re-running the slow 37K case for every trial.

param(
  [string]$Case = "prompts\prefill-8k.json",
  [int]$MaxTokens = 8,
  [string]$Json = "logs\prefill.jsonl"
)

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $PSScriptRoot
Set-Location $here
$exe = "$env:USERPROFILE\AppData\Local\Microsoft\WinGet\Packages\ggml.llamacpp_Microsoft.Winget.Source_8wekyb3d8bbwe\llama-server.exe"
$py = (Get-Command python.exe -ErrorAction Stop).Source
$model = "$env:USERPROFILE\Documents\models\Qwen3.5-4B-Q4_K_M.gguf"
$alias = "qwen3.5-4b"

$combos = @(
  @{ name = 'fa-off_f16_ub2048';        flags = @('-fa','off','-ctk','f16','-ctv','f16','-np','4','-kvu','-ub','2048') },
  @{ name = 'fa-off_f16_ub4096';        flags = @('-fa','off','-ctk','f16','-ctv','f16','-np','4','-kvu','-ub','4096','-b','8192') },
  @{ name = 'fa-off_q8_ub2048';         flags = @('-fa','off','-ctk','q8_0','-ctv','q8_0','-np','4','-kvu','-ub','2048') },
  @{ name = 'fa-off_f16_ub2048_tb16';   flags = @('-fa','off','-ctk','f16','-ctv','f16','-np','4','-kvu','-ub','2048','-tb','16') },
  @{ name = 'fa-off_f16_np2_ub2048';    flags = @('-fa','off','-ctk','f16','-ctv','f16','-np','2','-kvu','-ub','2048') }
)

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
"combos: $($combos.Count), case: $Case, max_tokens: $MaxTokens"
foreach ($combo in $combos) {
  $log = "logs\pf-$($combo.name).log"
  $args = @('-m', $model, '--alias', $alias, '--host', '127.0.0.1', '--port', '8081', '-ngl', '99', '-c', '65536', '-t', '8', '--jinja', '--no-webui') + $combo.flags
  $started = Get-Date
  $proc = Start-Process -FilePath $exe -PassThru -WindowStyle Hidden -RedirectStandardOutput $log -RedirectStandardError "$log.err" -ArgumentList $args
  if (-not (Wait-Health -Seconds 300)) {
    "FAIL $($combo.name): backend not healthy"
    Get-Process llama-server -ErrorAction SilentlyContinue | Stop-Process -Force
    continue
  }
  $load = [math]::Round(((Get-Date) - $started).TotalSeconds, 1)
  $out = & $py tools\bench.py --url http://127.0.0.1:8081/v1/chat/completions --model $alias --case $Case --max-tokens $MaxTokens --show 0 --json $Json --chat-kwargs '{"enable_thinking": false}' 2>&1
  $line = ($out | Where-Object { $_ -match '^case=' }) -join ''
  $record = Get-Content $Json -Tail 1 | ConvertFrom-Json
  $total = $record.total_s
  $timing = Select-String -Path "$log.err" -Pattern 'prompt processing, n_tokens =' -ErrorAction SilentlyContinue |
    ForEach-Object { $_.Line.Trim() } | Select-Object -Last 1
  $kv = (Select-String -Path $log, "$log.err" -Pattern 'KV buffer size|KV cache size|model buffer size|compute buffer size' -ErrorAction SilentlyContinue |
    ForEach-Object { $_.Line.Trim() }) -join ' | '
  "== {0}: load {1}s, request {2}s" -f $combo.name, $load, $total
  "   prefill: $timing"
  "   $kv"
  Get-Process llama-server -ErrorAction SilentlyContinue | Stop-Process -Force
  Start-Sleep -Seconds 2
}
"PREFILL PROBE FINISHED"

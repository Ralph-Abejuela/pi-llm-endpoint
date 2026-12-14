# Runs every candidate model through the plugin's real compaction prompts and
# records latency, output size and the raw line in logs/compare.jsonl.

param(
  [string]$Models = "$env:USERPROFILE\Documents\models",
  [string[]]$Only = @(),
  [string[]]$Cases = @("leaf-small", "merge", "leaf-toolcall", "leaf-big"),
  [int]$Context = 40960,
  [int]$MaxTokens = 1024,
  [string]$ChatKwargs = '{"enable_thinking": false}',
  [string]$Json = "logs\compare.jsonl",
  [string]$Name = "compare"
)

$ErrorActionPreference = 'Stop'
$Only = @($Only | ForEach-Object { $_ -split ',' } | Where-Object { $_ })
$Cases = @($Cases | ForEach-Object { $_ -split ',' } | Where-Object { $_ })
$here = Split-Path -Parent $PSScriptRoot
Set-Location $here
$exe = "$env:USERPROFILE\AppData\Local\Microsoft\WinGet\Packages\ggml.llamacpp_Microsoft.Winget.Source_8wekyb3d8bbwe\llama-server.exe"
$py = (Get-Command python.exe -ErrorAction Stop).Source
if (-not (Test-Path $Json)) { New-Item -ItemType File -Path $Json -Force | Out-Null }

$candidates = @(
  @{ alias = 'qwen2.5-0.5b';        file = 'qwen2.5-0.5b-instruct-q4_k_m.gguf'; kv = 'f16' },
  @{ alias = 'minicpm5-2b';         file = 'MiniCPM5-2B-Q4_K_M.gguf';             kv = 'q8_0' },
  @{ alias = 'qwen3.5-4b';          file = 'Qwen3.5-4B-Q4_K_M.gguf';              kv = 'q8_0' },
  @{ alias = 'nanbeige4.3-3b';      file = 'Nanbeige4.3-3B-Q4_K_M.gguf';        kv = 'q8_0' },
  @{ alias = 'spark-x2.6-4b';       file = 'Spark-X2.6-4B-Q4_K_M.gguf';         kv = 'q8_0' },
  @{ alias = 'ornith-1.5-9b';       file = 'Ornith-1.5-9B-Q4_K_M.gguf';         kv = 'q8_0' }
)
if ($Only.Count -gt 0) { $candidates = $candidates | Where-Object { $Only -contains $_.alias } }

function Wait-Health {
  param([int]$Seconds)
  $deadline = (Get-Date).AddSeconds($Seconds)
  while ((Get-Date) -lt $deadline) {
    try {
      $health = Invoke-RestMethod -Uri 'http://127.0.0.1:8081/health' -TimeoutSec 3
      if ($health.status -eq 'ok') { return $true }
    } catch { }
    Start-Sleep -Milliseconds 600
  }
  return $false
}

Get-Process llama-server -ErrorAction SilentlyContinue | Stop-Process -Force
Start-Sleep -Seconds 2

foreach ($candidate in $candidates) {
  $model = Join-Path $Models $candidate.file
  if (-not (Test-Path $model)) { "SKIP $($candidate.alias): $model missing"; continue }
  $log = "logs\$Name-$($candidate.alias).log"
  $started = Get-Date
  $proc = Start-Process -FilePath $exe -PassThru -WindowStyle Hidden -RedirectStandardOutput $log -RedirectStandardError "$log.err" -ArgumentList @(
    '-m', $model, '--alias', $candidate.alias, '--host', '127.0.0.1', '--port', '8081',
    '-ngl', '99', '-c', "$Context", '-np', '1', '-fa', 'on',
    '-ctk', $candidate.kv, '-ctv', $candidate.kv, '-t', '8', '--jinja', '--no-webui'
  )
  if (-not (Wait-Health -Seconds 240)) {
    "FAIL $($candidate.alias): backend not healthy"
    Get-Process llama-server -ErrorAction SilentlyContinue | Stop-Process -Force
    continue
  }
  $loadSeconds = [math]::Round(((Get-Date) - $started).TotalSeconds, 1)
  $sizes = Select-String -Path $log, "$log.err" -Pattern 'model buffer size|KV buffer size|KV cache size|n_ctx_slot|n_ctx_train|n_ctx_seq' -ErrorAction SilentlyContinue |
    ForEach-Object { $_.Line.Trim() } | Select-Object -Unique
  "== $($candidate.alias): loaded in ${loadSeconds}s, context $Context, kv $($candidate.kv)"
  $sizes | ForEach-Object { "   $_" }

  foreach ($name in $Cases) {
    $case = "prompts\$name.json"
    $kwargs = @()
    if ($ChatKwargs) { $kwargs = @('--chat-kwargs', $ChatKwargs) }
    $out = & $py tools/bench.py --url http://127.0.0.1:8081/v1/chat/completions --model $candidate.alias `
      --case $case --max-tokens $MaxTokens --show 0 --json $Json @kwargs 2>&1
    $summary = ($out | Where-Object { $_ -match '^case=' }) -join ''
    "   $name -> $summary"
  }
  Get-Process llama-server -ErrorAction SilentlyContinue | Stop-Process -Force
  Start-Sleep -Seconds 2
  "$($candidate.alias) done"
}
"COMPARE FINISHED"

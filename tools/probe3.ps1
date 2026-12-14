param(
  [Parameter(Mandatory = $true)][string]$Exe,
  [string[]]$PathPrepend = @(),
  [Parameter(Mandatory = $true)][string]$Model,
  [Parameter(Mandatory = $true)][string]$Alias,
  [string]$Tag = 'probe',
  [int]$Port = 8095,
  [string]$Profile = 'rocm',
  [string[]]$Cases = @('leaf-small', 'merge', 'leaf-toolcall', 'leaf-big'),
  [int]$MaxTokens = 1024,
  [int]$Context = 40960,
  [int]$Parallel = 4,
  [switch]$NoTemperature,
  [string]$ChatKwargs = '',
  [string]$ExtraArgs = '',
  [string]$Json = 'logs\three.jsonl'
)
$ErrorActionPreference = 'Stop'
$Cases = @($Cases | ForEach-Object { $_ -split '[,\s]+' } | Where-Object { $_ })
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$py = (Get-Command python.exe -ErrorAction Stop).Source
New-Item -ItemType Directory -Force -Path (Join-Path $root 'logs') | Out-Null

$srv = @('-m', $Model, '-a', $Alias, '--host', '127.0.0.1', '--port', "$Port",
  '-c', "$Context", '-np', "$Parallel", '-kvu', '-ub', '2048', '-b', '8192',
  '-ngl', '99', '-t', '8', '--jinja', '--no-webui')
if ($Profile -eq 'rocm') { $srv += @('-fa', 'on', '-ctk', 'f16', '-ctv', 'f16') }
elseif ($Profile -eq 'vulkan') { $srv += @('-fa', 'off', '-ctk', 'f16', '-ctv', 'f16') }
elseif ($Profile -eq 'vulkanfa') { $srv += @('-fa', 'on', '-ctk', 'f16', '-ctv', 'f16') }
if ($ExtraArgs) { $srv += @($ExtraArgs -split '\s+' | Where-Object { $_ }) }

if ($PathPrepend.Count) {
  $old = $env:PATH
  $env:PATH = (($PathPrepend | ForEach-Object { $_ }) -join ';') + ';' + $env:PATH
}

$log = Join-Path $root "logs\$Tag.log"
Remove-Item $log, "$log.err" -ErrorAction SilentlyContinue
$sw = [System.Diagnostics.Stopwatch]::StartNew()
$proc = Start-Process -FilePath $Exe -ArgumentList $srv -WindowStyle Hidden -PassThru `
  -RedirectStandardOutput $log -RedirectStandardError "$log.err"

$ready = $false
while ($sw.Elapsed.TotalSeconds -lt 300) {
  Start-Sleep -Seconds 2
  if ($proc.HasExited) { break }
  try { $h = Invoke-RestMethod "http://127.0.0.1:$Port/health" -TimeoutSec 3; if ($h.status -eq 'ok') { $ready = $true; break } } catch {}
}
$load = [math]::Round($sw.Elapsed.TotalSeconds, 1)
if (-not $ready) {
  "== $Tag : backend did not become ready in $load s"
  Get-Content "$log.err" -ErrorAction SilentlyContinue | Select-Object -Last 12
  if (-not $proc.HasExited) { Stop-Process -Id $proc.Id -Force }
  if ($PathPrepend.Count) { $env:PATH = $old }
  exit 1
}
"== $Tag : loaded in $load s"

foreach ($c in $Cases) {
  $case = Join-Path $root "prompts\$c.json"
  $bargs = @('tools\bench.py', '--url', "http://127.0.0.1:$Port/v1/chat/completions", '--model', $Alias,
    '--case', $case, '--max-tokens', "$MaxTokens", '--show', '0', '--json', $Json)
  if ($NoTemperature) { $bargs += '--no-temperature' }
  if ($ChatKwargs) { $bargs += @('--chat-kwargs', $ChatKwargs) }
  $out = & $py @bargs 2>&1
  $line = ($out | Where-Object { $_ -match '^#0 ' }) -join ' '
  $txt = ($out | Where-Object { $_ -notmatch '^#0 |^case=|^$' }) -join ' '
  "$c -> $line"
  if ($line -notmatch 'bytes=') { "   " + ($out -join ' ') }
}
if (Test-Path $Json) { & $py 'tools\score.py' --json $Json --model $Alias --show 260 2>&1 | ForEach-Object { $_ } }

Stop-Process -Id $proc.Id -Force -ErrorAction SilentlyContinue
if ($PathPrepend.Count) { $env:PATH = $old }
"== $Tag DONE"

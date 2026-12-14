<#
Downloads one GGUF file from Hugging Face with N parallel range connections.

  ./download-gguf.ps1 -Repo Qwen/Qwen3-8B-GGUF -File Qwen3-8B-Q4_K_M.gguf -Dest C:/Users/<you>/Documents/models

Parts are written to <dest>.parts/ and merged once all of them arrive, so a
killed run can be resumed by rerunning the same command. A finished file is
skipped unless -Force is passed.
#>
[CmdletBinding()]
param(
  [Parameter(Mandatory)][string]$Repo,
  [Parameter(Mandatory)][string]$File,
  [Parameter(Mandatory)][string]$Dest,
  [int]$Connections = 6,
  [switch]$Force
)

$ErrorActionPreference = 'Stop'
$target = Join-Path $Dest $File
$partsDir = "$target.parts"
$url = "https://huggingface.co/$Repo/resolve/main/$File"

New-Item -ItemType Directory -Force -Path $Dest | Out-Null

$head = Invoke-WebRequest -Uri $url -Method Head -MaximumRedirection 5 -TimeoutSec 60
$total = [long]$head.Headers['Content-Length'][0]
if ($total -le 0) { throw "no Content-Length from $url" }
"target : $target"
"size   : {0:N2} GB ({1} bytes)" -f ($total / 1GB), $total

if ((Test-Path $target) -and -not $Force) {
  $have = (Get-Item $target).Length
  if ($have -eq $total) { "already complete, nothing to do"; return }
  "exists but is $have bytes, redownloading with -Force-like behaviour"
  Remove-Item $target -Force
}

New-Item -ItemType Directory -Force -Path $partsDir | Out-Null
$chunk = [math]::Ceiling($total / $Connections)
$ranges = for ($i = 0; $i -lt $Connections; $i++) {
  $start = [long]($i * $chunk)
  $end = [math]::Min([long]($start + $chunk - 1), $total - 1)
  if ($start -le $end) { [pscustomobject]@{ Index = $i; Start = $start; End = $end } }
}

$before = $ranges | ForEach-Object {
  $p = Join-Path $partsDir ("part{0:D2}" -f $_.Index)
  [pscustomobject]@{ Index = $_.Index; Start = $_.Start; End = $_.End; Path = $p; Have = if (Test-Path $p) { (Get-Item $p).Length } else { 0 } }
}

$jobs = foreach ($p in $before) {
  $want = $p.End - $p.Start + 1
  if ($p.Have -eq $want) { continue }
  Start-ThreadJob -ArgumentList $url, $p.Start, $p.End, $p.Path, $p.Have -ScriptBlock {
    param($u, $s, $e, $o, $have)
    # curl's -C - resumes into the part file, so a retried part keeps what it got.
    $from = $s + $have
    $args = @('-s', '-L', '--retry', '6', '--retry-delay', '3', '--connect-timeout', '30',
              '-r', "$from-$e", '-o', $o, '--append', $u)
    & curl.exe @args
    if ($LASTEXITCODE -ne 0) { throw "curl failed for $o with exit $LASTEXITCODE" }
  }
}
if ($jobs) {
  $sw = [Diagnostics.Stopwatch]::StartNew()
  $jobs | Wait-Job | Out-Null
  $jobs | Receive-Job
  $failed = $jobs | Where-Object State -ne 'Completed'
  $jobs | Remove-Job -Force
  $sw.Stop()
  if ($failed) { throw "$($failed.Count) part(s) failed; rerun to resume" }
  $got = ($before | ForEach-Object { (Get-Item $_.Path).Length } | Measure-Object -Sum).Sum
  "{0:N2} GB in {1:N0} s -> {2:N2} MB/s" -f ($got / 1GB), $sw.Elapsed.TotalSeconds, ($got / 1MB / [math]::Max($sw.Elapsed.TotalSeconds, 1))
}

foreach ($p in $before) {
  $len = (Get-Item $p.Path).Length
  $want = $p.End - $p.Start + 1
  if ($len -ne $want) { throw ("part {0} is {1} bytes, wanted {2}" -f $p.Index, $len, $want) }
}

$out = [IO.File]::Create($target)
try {
  foreach ($p in $before) {
    $in = [IO.File]::OpenRead($p.Path)
    try { $in.CopyTo($out) } finally { $in.Dispose() }
  }
} finally { $out.Dispose() }

Remove-Item -Recurse -Force $partsDir
$final = (Get-Item $target).Length
if ($final -ne $total) { throw "merged size $final != $total" }
"done   : {0:N2} GB" -f ($final / 1GB)

param(
  [Parameter(Mandatory = $true)][string]$Repo,
  [Parameter(Mandatory = $true)][string]$File,
  [Parameter(Mandatory = $true)][string]$Dest
)
$ErrorActionPreference = 'Stop'
$url = "https://huggingface.co/$Repo/resolve/main/$File"
$target = Join-Path $Dest $File
New-Item -ItemType Directory -Force -Path $Dest | Out-Null

$want = $null
for ($i = 0; $i -lt 5 -and -not $want; $i++) {
  try {
    $head = curl.exe -sIL --max-time 40 $url 2>$null
    $want = [int64](($head | Select-String -Pattern '^content-length:\s*(\d+)' | Select-Object -Last 1).Matches.Groups[1].Value)
  } catch { Start-Sleep -Seconds 2 }
}
if (-not $want) { throw "no content-length for $url" }
"target : $target"
"size   : {0:N2} GB ({1} bytes)" -f ($want / 1GB), $want

for ($try = 1; $try -le 12; $try++) {
  $have = if (Test-Path $target) { (Get-Item $target).Length } else { 0 }
  if ($have -eq $want) { break }
  "attempt $try : have {0:N2} GB of {1:N2} GB" -f ($have / 1GB), ($want / 1GB)
  curl.exe -L -C - --retry 5 --retry-all-errors --retry-delay 3 --connect-timeout 30 --max-time 1800 `
    -o $target $url 2>&1 | Select-Object -Last 2
  Start-Sleep -Seconds 2
}
$final = (Get-Item $target).Length
if ($final -ne $want) { throw "incomplete: $final of $want bytes" }
"done   : {0:N2} GB" -f ($final / 1GB)

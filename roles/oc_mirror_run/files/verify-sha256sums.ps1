<#
.SYNOPSIS
  Verify every workspace's SHA256SUMS on a Windows copy of the oc-mirror tree.

.DESCRIPTION
  Ships in oc-mirror\tools\. Run it after copying to an external drive (and
  again after the drive comes back from scrubbing, if you like), before the
  drive goes to the disconnected side:

    powershell -ExecutionPolicy Bypass -File E:\oc-mirror\tools\verify-sha256sums.ps1

  Checks every directory next to tools\ that has a SHA256SUMS file
  (oc-mirror sets and bootstrap). Lists files that are missing or differ.
  Also flags a workspace with a STATUS other than OK / OK-UNREHEARSED.
  Windows PowerShell 5.1 or later; nothing to install.

  Exit: 0 all match - 1 mismatch or missing - 2 no SHA256SUMS found.

.PARAMETER Root
  The oc-mirror directory. Default: the parent of this script's folder.
#>
param([string]$Root = (Split-Path -Parent $PSScriptRoot))

$ErrorActionPreference = 'Stop'
$bad = 0; $checked = 0; $sets = 0

$dirs = Get-ChildItem -LiteralPath $Root -Directory | Sort-Object Name
foreach ($d in $dirs) {
  $sums = Join-Path $d.FullName 'SHA256SUMS'
  if (-not (Test-Path -LiteralPath $sums)) { continue }
  $sets++
  $status = ''
  $sf = Join-Path $d.FullName 'STATUS'
  if (Test-Path -LiteralPath $sf) { $status = (Get-Content -LiteralPath $sf -TotalCount 1).Trim() }
  if ($status -and $status -ne 'OK' -and $status -ne 'OK-UNREHEARSED') {
    Write-Host ("{0,-20} STATUS {1} - do not ship" -f $d.Name, $status) -ForegroundColor Red
    $bad++
  }
  foreach ($line in Get-Content -LiteralPath $sums) {
    if ($line -notmatch '^([0-9a-fA-F]{64}) [ *](.+)$') { continue }
    $want = $Matches[1].ToLower()
    $rel = $Matches[2] -replace '^\./', ''
    $file = Join-Path $d.FullName ($rel -replace '/', '\')
    $checked++
    if (-not (Test-Path -LiteralPath $file)) {
      Write-Host ("{0,-20} MISSING  {1}" -f $d.Name, $rel) -ForegroundColor Red
      $bad++; continue
    }
    $size = (Get-Item -LiteralPath $file).Length
    Write-Host ("{0,-20} hashing  {1} ({2:N1} GiB)..." -f $d.Name, $rel, ($size / 1GB)) -NoNewline
    $got = (Get-FileHash -LiteralPath $file -Algorithm SHA256).Hash.ToLower()
    if ($got -eq $want) {
      Write-Host ' OK' -ForegroundColor Green
    } else {
      Write-Host ' MISMATCH' -ForegroundColor Red
      $bad++
    }
  }
}

if ($sets -eq 0) {
  Write-Host "No SHA256SUMS under $Root - wrong folder? Use -Root E:\oc-mirror" -ForegroundColor Yellow
  exit 2
}
Write-Host ''
if ($bad -eq 0) {
  Write-Host "$checked file(s) in $sets set(s): all match." -ForegroundColor Green
  exit 0
}
Write-Host "$bad problem(s) in $checked file(s). Copy the listed files again (sync resumes), then re-run." -ForegroundColor Red
exit 1

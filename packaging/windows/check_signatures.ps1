# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
# Fails unless every file given is validly signed by Flaming Ape LLC AND timestamped (release.yml, initech, Oct 16).
# The signing certificates last 3 days and renew automatically: a signature without a timestamp would stop being
# valid when its certificate expires, so a missing timestamp fails the build like a missing signature.
param([Parameter(Mandatory = $true, ValueFromRemainingArguments = $true)][string[]]$Paths)
$ErrorActionPreference = "Stop"
$bad = 0
$signtool = Get-ChildItem "${env:ProgramFiles(x86)}\Windows Kits\10\bin\*\x64\signtool.exe" -ErrorAction SilentlyContinue |
    Sort-Object FullName | Select-Object -Last 1
foreach ($p in $Paths) {
    foreach ($f in Get-Item $p) {
        $s = Get-AuthenticodeSignature -FilePath $f.FullName
        $signer = if ($s.SignerCertificate) { $s.SignerCertificate.Subject } else { "(none)" }
        $stamp = if ($s.TimeStamperCertificate) { $s.TimeStamperCertificate.Subject } else { "(none)" }
        $ok = $s.Status -eq "Valid" -and $signer -match "(^|, )(CN|O)=`"?Flaming Ape LLC" -and $s.TimeStamperCertificate
        Write-Host ("{0}  {1}  status={2}  signer={3}  timestamp={4}" -f ($(if ($ok) { "PASS" } else { "FAIL" })),
            $f.Name, $s.Status, $signer, $stamp)
        if (-not $ok) { $bad++ }
        if ($signtool) {       # Windows' own check of the same file, timestamp included (/all: every signature)
            & $signtool.FullName verify /pa /all /q $f.FullName
            if ($LASTEXITCODE -ne 0) { Write-Host "FAIL  $($f.Name): signtool verify"; $bad++ }
        }
    }
}
if (-not $signtool) { Write-Host "note: signtool not found, checked with Get-AuthenticodeSignature only" }
if ($bad) { Write-Host "$bad signature check(s) failed"; exit 1 }

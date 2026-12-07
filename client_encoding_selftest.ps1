# client_encoding_selftest.ps1
# Prove which codepoints the desktop tool ACTUALLY RECEIVES from a client.
#
# This settles "Chinese shows up as ??": the server can only type what it got.
#   A) raw-string  body  -> PS 5.1 encodes with $OutputEncoding (us-ascii) => "??"
#   B) UTF8.GetBytes body -> server receives real "ni hao"
#
# SAFETY (hard gate)
#   * Uses /type with dry_run=true so NO keystrokes are injected.
#   * dry_run is only honoured by NEWER builds. Against an OLD build it is
#     ignored and the request WOULD type into the focused window. To make this
#     impossible, the script reads /health first and REFUSES to send /type
#     unless the build advertises dry_run_supported === true (strict boolean).
#     There is no override.
#   * ANY failure before that point -- token unreadable, 401, timeout, network
#     error, malformed /health -- makes the script exit non-zero WITHOUT sending
#     /type. The token is never printed.
#
# This file is pure ASCII on purpose: PowerShell 5.1 reads .ps1 with the system
# code page (GBK here), so literal Chinese in the file would corrupt. The test
# string is built from codepoints instead.
#
# USAGE (one command; safe even against an old build):
#   powershell -ExecutionPolicy Bypass -File client_encoding_selftest.ps1
# Against another host/port:
#   ... -Base http://127.0.0.1:8766
param(
    [string]$Base = 'http://127.0.0.1:8765',
    [string]$Token = '',
    [string]$ConfigPath = (Join-Path $PSScriptRoot 'config.json')
)
$ErrorActionPreference = 'Stop'
$Base = $Base.TrimEnd('/')

# default text = Chinese "ni hao" (U+4F60 U+597D), built from codepoints
$Text = [string]([char]0x4F60) + [string]([char]0x597D)

# --- token: read from config.json, never print it, never proceed on failure ---
if (-not $Token) {
    try {
        $cfg = Get-Content $ConfigPath -Raw -ErrorAction Stop | ConvertFrom-Json -ErrorAction Stop
        $Token = $cfg.token
    } catch {
        Write-Output 'REFUSING: could not read token from config.json.'
        Write-Output ('  reason: ' + $_.Exception.Message)
        exit 1
    }
}
if (-not $Token -or $Token -isnot [string]) {
    Write-Output 'REFUSING: config.json has no usable token.'
    exit 1
}
$hdr = @{ 'X-Token' = $Token }

# --- reachability + capability gate (401/timeout/error => refuse, never type) ---
try {
    $h = Invoke-RestMethod -Uri "$Base/health" -Headers $hdr -Method Get -TimeoutSec 10 -ErrorAction Stop
} catch {
    Write-Output ("REFUSING: /health failed at {0} -- not sending /type." -f $Base)
    Write-Output ('  reason: ' + $_.Exception.Message)
    exit 1
}
Write-Output ("service up: {0} pid={1} elevated={2}" -f $Base, $h.pid, $h.elevated)

# strict capability check: field must exist AND be a real boolean true.
# A string "true" or a proxy-injected truthy value does NOT count.
$cap = $null
if ($h.PSObject.Properties.Name -contains 'dry_run_supported') { $cap = $h.dry_run_supported }
if (-not ($cap -is [bool] -and $cap -eq $true)) {
    Write-Output 'REFUSING to send /type: build does not advertise dry_run_supported === true.'
    Write-Output 'An old build ignores dry_run and WOULD type into the focused window.'
    Write-Output 'Restart the service with the new build (start-elevated.bat), then re-run.'
    exit 2
}

$json = '{"text":"' + $Text + '","dry_run":true}'

# A) WRONG: raw string body, PS 5.1 encodes with $OutputEncoding (us-ascii)
try {
    $rA = Invoke-RestMethod -Uri "$Base/type" -Method Post -Headers $hdr `
        -ContentType 'application/json' -Body $json -TimeoutSec 10 -ErrorAction Stop
    Write-Output ("A raw-string : codepoints=[" + ($rA.codepoints -join ',') + "] warn=" + [bool]$rA.encoding_warning)
} catch { Write-Output ('A raw-string : FAILED ' + $_.Exception.Message) }

# B) RIGHT: explicit UTF-8 bytes + charset
try {
    $bytes = [System.Text.Encoding]::UTF8.GetBytes($json)
    $rB = Invoke-RestMethod -Uri "$Base/type" -Method Post -Headers $hdr `
        -ContentType 'application/json; charset=utf-8' -Body $bytes -TimeoutSec 10 -ErrorAction Stop
    Write-Output ("B utf8-bytes : codepoints=[" + ($rB.codepoints -join ',') + "] warn=" + [bool]$rB.encoding_warning)
} catch { Write-Output ('B utf8-bytes : FAILED ' + $_.Exception.Message) }

# verdict: server must receive U+4F60 U+597D for method B
if ($rB -and $rB.codepoints.Count -eq 2 -and
    $rB.codepoints[0] -eq 0x4F60 -and $rB.codepoints[1] -eq 0x597D) {
    Write-Output 'VERDICT: B is correct (server received the real Chinese).'
    Write-Output '         Fix the client: use UTF8.GetBytes + "application/json; charset=utf-8".'
} else {
    Write-Output 'VERDICT: B is NOT correct either -> keep investigating the client.'
}

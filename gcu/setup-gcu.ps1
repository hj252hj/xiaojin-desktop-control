# Install Gemini-computeruse (GCU) and wire it up for xiaojin-desktop-control.
#
# What this does:
#   1. Downloads the official GCU Windows release ZIP from GitHub (MIT, by Sakura-0311)
#      into %USERPROFILE%\gemini-cu\pkg\
#   2. Runs GCU's own install.ps1 (creates its .venv with uv + Playwright)
#   3. Writes .state\config.toml: full tool profile + scope_only approvals
#      (window grants and app launch pre-approved; destructive actions stay denied)
#   4. Copies gcu\serve.cmd next to the GCU package and registers an
#      interactive AtLogOn scheduled task "GeminiCU" that starts the server
#   5. Starts the server once and verifies 127.0.0.1:8001 is listening
#
# The desktop-control bridge (gcu_bridge.py) finds the GCU token automatically
# under %USERPROFILE%\gemini-cu\**\.state\token.dpapi, or set gcu_state_dir
# in config.json / the XIAOJIN_GCU_STATE_DIR environment variable.

$ErrorActionPreference = "Stop"
$repo = "Sakura-0311/Gemini-computeruse"
$base = Join-Path $env:USERPROFILE "gemini-cu"
$pkgRoot = Join-Path $base "pkg"
New-Item -ItemType Directory -Force $pkgRoot | Out-Null

# 1) Resolve latest release asset (Windows x64 zip, prefer zh-CN build)
$rel = Invoke-RestMethod "https://api.github.com/repos/$repo/releases/latest" -Headers @{ "User-Agent" = "xiaojin-setup" }
$asset = $rel.assets | Where-Object { $_.name -match "win64" -and $_.name -match "\.zip$" } |
  Sort-Object { $_.name -notmatch "zh-CN" } | Select-Object -First 1
if (-not $asset) { throw "No Windows x64 ZIP asset in latest GCU release" }
$zip = Join-Path $base $asset.name
"Downloading $($asset.name) ..."
& curl.exe -L -o $zip $asset.browser_download_url
if ($LASTEXITCODE -ne 0) { throw "Download failed" }

# Verify against SHA256SUMS asset when present
$sums = $rel.assets | Where-Object { $_.name -match "SHA256" } | Select-Object -First 1
if ($sums) {
  $sumsFile = Join-Path $base "SHA256SUMS.txt"
  & curl.exe -L -o $sumsFile $sums.browser_download_url
  $line = Get-Content $sumsFile | Where-Object { $_ -match [regex]::Escape($asset.name) } | Select-Object -First 1
  if ($line) {
    $expected = ($line -split "\s+")[0].ToLower()
    $actual = (Get-FileHash $zip -Algorithm SHA256).Hash.ToLower()
    if ($actual -ne $expected) { throw "SHA256 mismatch: expected $expected got $actual" }
    "SHA256 verified."
  }
}

Expand-Archive -Path $zip -DestinationPath $pkgRoot -Force
$pkg = Get-ChildItem $pkgRoot -Directory | Sort-Object LastWriteTime -Descending | Select-Object -First 1
"Package dir: $($pkg.FullName)"

# 2) GCU's own installer (uv sync + Playwright)
Push-Location $pkg.FullName
& powershell -NoProfile -ExecutionPolicy Bypass -File (Join-Path $pkg.FullName "install.ps1")
Pop-Location
if (-not (Test-Path (Join-Path $pkg.FullName ".venv\Scripts\python.exe"))) { throw "GCU install did not produce .venv" }

# 3) Bridge-friendly config: full tool profile, scope-only approvals.
#    NOTE: GCU's factory default is interactive approval (8s popup, auto-reject).
#    scope_only pre-approves window grants + app launch so unattended agents can
#    work; destructive_delete / sensitive scopes remain denied.
$stateDir = Join-Path $pkg.FullName ".state"
New-Item -ItemType Directory -Force $stateDir | Out-Null
@"
tool_profile = "gemini_v1_full"
approval_mode = "scope_only"

[approval_scopes]
window_grants = true
app_launch = true
"@ | Out-File (Join-Path $stateDir "config.toml") -Encoding utf8

# 4) serve.cmd + AtLogOn interactive task
$serveSrc = Join-Path $PSScriptRoot "serve.cmd"
$serveDst = Join-Path $pkg.FullName "serve.cmd"
Copy-Item $serveSrc $serveDst -Force
schtasks /create /tn GeminiCU /tr "$serveDst" /sc onlogon /it /f | Out-Null
"Task GeminiCU registered."

# 5) Start now and verify
schtasks /run /tn GeminiCU | Out-Null
Start-Sleep -Seconds 6
$line = netstat -ano | Select-String ":8001\s+.*LISTENING" | Select-Object -First 1
if ($line) { "GCU listening on 127.0.0.1:8001" } else { throw "GCU not listening; check $($pkg.FullName)\serve.log" }
"Done. xiaojin-desktop-control will find the token under $stateDir"

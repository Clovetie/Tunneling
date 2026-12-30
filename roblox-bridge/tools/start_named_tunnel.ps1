# Start the Arena bridge behind your own Cloudflare named tunnel.
# Windows PowerShell 5.1+ (no modules, no admin rights needed).
#
# WHY THIS SCRIPT AND NOT `cloudflared tunnel run`
#   The bridge supervises the connector itself: it starts cloudflared, hands it the
#   token through the environment (never the command line), keeps the connector alive,
#   and only advertises the public URL after https://<hostname>/api/health answers for
#   exactly this bridge version. Running cloudflared by hand gets you a connected
#   connector and a bridge that knows nothing about it.
#
# BEFORE RUNNING
#   1. Cloudflare dashboard -> Networks -> Tunnels -> your tunnel -> Public Hostname:
#      subdomain + a domain that is in THIS Cloudflare account, service type HTTP,
#      URL 127.0.0.1:8077 (or whatever -Port you use).
#   2. Copy the connector token (that tunnel -> Configure -> Install connector).
#   3. Either paste it on the $Token line below, or leave the placeholder and the
#      script asks for it (input hidden).
#
# USAGE
#   .\tools\start_named_tunnel.ps1
#   .\tools\start_named_tunnel.ps1 -Hostname mcp.mygame.dev -Port 8077
#   .\tools\start_named_tunnel.ps1 -DryRun          # print the plan, start nothing
#   .\tools\start_named_tunnel.ps1 -Protocol http2  # when UDP/7844 is blocked
#
# The token only lives in this PowerShell session ($env:TUNNEL_TOKEN); closing the
# window clears it. Nothing is written to disk by this script.

[CmdletBinding()]
param(
    # Replace this placeholder with your Cloudflare connector token.
    # It is base64 of JSON: {"a":"<account id>","t":"<tunnel id>","s":"<secret>"}
    # so it is one long string with no spaces. Nothing here ships a real one.
    [string]$Token = 'PASTE_YOUR_CLOUDFLARE_TUNNEL_TOKEN_HERE',

    # The hostname you routed in Public Hostname. Scheme and trailing slash are stripped.
    [string]$Hostname = 'mcp.arena.com',

    [int]$Port = 8077,
    [ValidateSet('auto', 'http2', 'quic')][string]$Protocol = 'auto',
    [switch]$ReadOnly,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try {
    [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
} catch {
    # Older consoles: the defaults still work, the banner just loses its glyphs.
}
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'

$Placeholder = 'PASTE_YOUR_CLOUDFLARE_TUNNEL_TOKEN_HERE'
$Bridge = Split-Path -Parent $PSScriptRoot      # this script lives in roblox-bridge\tools
$Setup = Join-Path $Bridge 'setup.py'

function Stop-WithHint([string]$Message, [string[]]$Hints = @()) {
    Write-Host ''
    Write-Host "  $Message" -ForegroundColor Red
    foreach ($hint in $Hints) { Write-Host "  $hint" -ForegroundColor DarkGray }
    Write-Host ''
    exit 1
}

function Read-Hidden([string]$Prompt) {
    $secure = Read-Host -AsSecureString $Prompt
    $bstr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
    try {
        return [Runtime.InteropServices.Marshal]::PtrToStringBSTR($bstr)
    } finally {
        [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($bstr)
    }
}

function Test-TunnelToken([string]$Value) {
    # A connector token is base64 JSON: {"a":"<account id>","t":"<tunnel id>","s":"<secret>"}.
    # Checking the shape catches the two failures that look like "Cloudflare is broken":
    # a half-copied token and the tunnel UUID pasted instead of the token.
    if ([string]::IsNullOrWhiteSpace($Value)) { return $false }
    $padded = ($Value -replace '\s', '') -replace '^["'']+|["'']+$', ''
    while ($padded.Length % 4 -ne 0) { $padded += '=' }
    try { $raw = [Convert]::FromBase64String($padded) } catch { return $false }
    try { $object = [System.Text.Encoding]::UTF8.GetString($raw) | ConvertFrom-Json } catch { return $false }
    foreach ($field in @('a', 't', 's')) {
        $property = $object.PSObject.Properties[$field]
        if (-not $property -or [string]::IsNullOrWhiteSpace([string]$property.Value)) { return $false }
    }
    return $true
}

function Get-TunnelId([string]$Value) {
    $padded = ($Value -replace '\s', '') -replace '^["'']+|["'']+$', ''
    while ($padded.Length % 4 -ne 0) { $padded += '=' }
    try {
        $object = [System.Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($padded)) | ConvertFrom-Json
        return [string]$object.t
    } catch {
        return ''
    }
}

function Get-BridgeHealth([int]$Target) {
    try {
        $health = Invoke-RestMethod -Uri "http://127.0.0.1:$Target/api/health" -TimeoutSec 2 -ErrorAction Stop
    } catch {
        return $null
    }
    if ($health -and $health.ok -eq $true -and $health.version) { return $health }
    return $null
}

# ---------------------------------------------------------------- prerequisites
if (-not (Test-Path $Setup)) {
    Stop-WithHint "Cannot find setup.py at $Setup." @('Run this script from a full checkout of the repository.')
}

$PythonExe = $null
$PythonArgs = @()
$pyLauncher = Get-Command py -ErrorAction SilentlyContinue
if ($pyLauncher) {
    $PythonExe = $pyLauncher.Source
    $PythonArgs = @('-3')
} else {
    $python = Get-Command python -ErrorAction SilentlyContinue
    if ($python) { $PythonExe = $python.Source }
}
if (-not $PythonExe) {
    Stop-WithHint 'Python 3 was not found on PATH.' @('Install it from https://www.python.org/downloads/windows/ (tick "Add python.exe to PATH"), then reopen this window.')
}

$cloudflared = Get-Command cloudflared -ErrorAction SilentlyContinue
if (-not $cloudflared) {
    Write-Host '  ! cloudflared is not on PATH: the bridge will start but the tunnel cannot.' -ForegroundColor Yellow
    Write-Host '    winget install --id Cloudflare.cloudflared --accept-source-agreements --accept-package-agreements' -ForegroundColor DarkGray
    Write-Host '    (then reopen this window so PATH is picked up)' -ForegroundColor DarkGray
}

# ---------------------------------------------------------------- token
if ($Token -eq $Placeholder) {
    if ($env:TUNNEL_TOKEN -and (Test-TunnelToken $env:TUNNEL_TOKEN)) {
        $Token = $env:TUNNEL_TOKEN
        Write-Host '  Using the token already in $env:TUNNEL_TOKEN.' -ForegroundColor DarkGray
    } else {
        Write-Host ''
        Write-Host '  This script still holds the placeholder token.' -ForegroundColor Yellow
        Write-Host '  Either edit the $Token line at the top of this file, or paste it now.' -ForegroundColor DarkGray
        $Token = Read-Hidden 'Cloudflare connector token'
        $Token = "$Token".Trim()
        if (-not (Test-TunnelToken $Token)) {
            Stop-WithHint 'That does not look like a Cloudflare connector token.' @(
                'It is one long base64 string that decodes to {"a":...,"t":...,"s":...}.',
                'The tunnel UUID on its own is not the token: copy the value from Install connector.')
        }
    }
} elseif (-not (Test-TunnelToken $Token)) {
    Stop-WithHint 'The token in this script does not look like a Cloudflare connector token.' @(
        'Take the value from Zero Trust -> Networks -> Tunnels -> your tunnel -> Configure',
        '-> Install connector. If it is truncated, paste it again with Read-Host -AsSecureString.')
}

# ---------------------------------------------------------------- hostname
$Hostname = "$Hostname".Trim().ToLowerInvariant()
$Hostname = $Hostname -replace '^https?://', ''
$Hostname = $Hostname -replace '/.*$', ''
$Hostname = $Hostname -replace ':\d+$', ''
if ([string]::IsNullOrWhiteSpace($Hostname)) {
    $Hostname = (Read-Host 'Public hostname you routed in Cloudflare (e.g. mcp.mygame.dev)').Trim()
}
if ($Hostname -match '(^|\.)example\.(com|org)$' -or $Hostname -match '(^|\.)yourdomain\.com$') {
    Stop-WithHint "'$Hostname' is a documentation placeholder, so it can never pass the health check." @(
        'Use the hostname from your own Public Hostname row:',
        'Cloudflare dashboard -> Networks -> Tunnels -> your tunnel -> Public Hostname.',
        'Subdomain + a domain in the same Cloudflare account, service HTTP, 127.0.0.1:' + $Port)
}
if ($Hostname -notmatch '\.') {
    Stop-WithHint "'$Hostname' is not a hostname." @('A hostname needs at least one dot, e.g. mcp.mygame.dev')
}

if (Get-Command Resolve-DnsName -ErrorAction SilentlyContinue) {
    $dns = $null
    try { $dns = Resolve-DnsName -Name $Hostname -Type A -ErrorAction Stop } catch { $dns = $null }
    if (-not $dns) {
        Write-Host "  ! $Hostname does not resolve yet. Either the Public Hostname row is missing or" -ForegroundColor Yellow
        Write-Host '    DNS is still propagating; the bridge will keep the URL hidden until it answers.' -ForegroundColor DarkGray
    }
}

# ---------------------------------------------------------------- port
$running = Get-BridgeHealth $Port
if ($running) {
    Stop-WithHint "Port $Port is already served by a bridge (v$($running.version))." @(
        'Close that window (Ctrl+C) and run this again, or start on another port:',
        '  .\tools\start_named_tunnel.ps1 -Port ' + ($Port + 1),
        'A second bridge on the same port races the first one for every request.')
}

# ---------------------------------------------------------------- plan
$tunnelId = Get-TunnelId $Token
Write-Host ''
Write-Host '  Arena bridge behind a Cloudflare named tunnel' -ForegroundColor Cyan
if ($tunnelId) {
    Write-Host ('    tunnel     {0}...' -f $tunnelId.Substring(0, [Math]::Min(8, $tunnelId.Length)))
}
Write-Host ('    hostname   https://{0}' -f $Hostname)
Write-Host ('    local      http://127.0.0.1:{0}' -f $Port)
Write-Host  '    token      passed via TUNNEL_TOKEN, not argv'
Write-Host ('    verify     Invoke-RestMethod https://{0}/api/health' -f $Hostname)
Write-Host  '               .\ab.ps1 ops    (peer, queue and tunnel state)'
Write-Host ''
Write-Host '  Expect "Tunnel is live" in a few seconds. If it says the URL is withheld,' -ForegroundColor DarkGray
Write-Host '  the public hostname does not answer: check the Public Hostname row above.' -ForegroundColor DarkGray
Write-Host '  The token stays in this window as TUNNEL_TOKEN; close it (or Remove-Item' -ForegroundColor DarkGray
Write-Host '  Env:TUNNEL_TOKEN) when you are done.' -ForegroundColor DarkGray
Write-Host ''

$Token = ($Token -replace '\s', '') -replace '^["'']+|["'']+$', ''
$env:TUNNEL_TOKEN = $Token
$serverArgs = @($Setup, '--port', "$Port", '--tunnel', '--tunnel-flavor', 'cloudflared',
                '--tunnel-protocol', $Protocol, '--tunnel-name', $Hostname)
if ($ReadOnly) { $serverArgs += '--read-only' }
if ($DryRun) { $serverArgs += '--dry-run' }

$code = 0
Push-Location $Bridge
try {
    & $PythonExe @PythonArgs @serverArgs
    $code = $LASTEXITCODE
} finally {
    Pop-Location
}

if ($code -ne 0) {
    Write-Host ''
    Write-Host "  Bridge exited with code $code." -ForegroundColor Yellow
    Write-Host '  Exit 2 above a "port ... is already served" line means another bridge is running.' -ForegroundColor DarkGray
    Write-Host '  Exit 2 above a "placeholder" line means the hostname is not one you own.' -ForegroundColor DarkGray
}
exit $code

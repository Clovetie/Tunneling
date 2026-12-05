# Fetch the official x64 Luau 0.748 Windows tools and verify the release archive.
# Run from PowerShell: .\tools\install_luau_windows.ps1
$ErrorActionPreference = 'Stop'
$Version = '0.748'
$Url = "https://github.com/luau-lang/luau/releases/download/$Version/luau-windows.zip"
$ExpectedSha256 = '072b06454fb0fa5c355a6aaae361a01c4d35d120a37d0fe4fd1a880a9ffebeab'
$Tools = $PSScriptRoot
$Temp = Join-Path ([System.IO.Path]::GetTempPath()) ("arena-luau-" + [guid]::NewGuid().ToString('N'))
$Zip = Join-Path $Temp 'luau-windows.zip'
$Extract = Join-Path $Temp 'extract'
New-Item -ItemType Directory -Path $Temp, $Extract -Force | Out-Null
try {
    Write-Host "Downloading official Luau $Version Windows x64 release..."
    Invoke-WebRequest -Uri $Url -OutFile $Zip -UseBasicParsing
    $ActualSha256 = (Get-FileHash -Path $Zip -Algorithm SHA256).Hash.ToLowerInvariant()
    if ($ActualSha256 -ne $ExpectedSha256) {
        throw "Luau archive SHA-256 mismatch. Expected $ExpectedSha256; got $ActualSha256"
    }
    Expand-Archive -Path $Zip -DestinationPath $Extract -Force
    foreach ($Name in @('luau-compile.exe', 'luau-analyze.exe')) {
        $Source = Get-ChildItem -Path $Extract -Filter $Name -Recurse | Select-Object -First 1
        if (-not $Source) { throw "Official archive did not contain $Name" }
        Copy-Item -Path $Source.FullName -Destination (Join-Path $Tools $Name) -Force
    }
    & (Join-Path $Tools 'luau-compile.exe') --help 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "luau-compile.exe failed to execute (exit $LASTEXITCODE)" }
    & (Join-Path $Tools 'luau-analyze.exe') --help 2>&1 | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "luau-analyze.exe failed to execute (exit $LASTEXITCODE)" }
    $CompileSha = (Get-FileHash -Path (Join-Path $Tools 'luau-compile.exe') -Algorithm SHA256).Hash.ToLowerInvariant()
    $AnalyzeSha = (Get-FileHash -Path (Join-Path $Tools 'luau-analyze.exe') -Algorithm SHA256).Hash.ToLowerInvariant()
    @(
        "version=$Version"
        "archive_sha256=$ExpectedSha256"
        "luau-compile.exe=$CompileSha"
        "luau-analyze.exe=$AnalyzeSha"
    ) | Set-Content -Path (Join-Path $Tools 'luau-version.txt') -Encoding ASCII
    Write-Host 'Installed and checksum-verified luau-compile.exe + luau-analyze.exe.' -ForegroundColor Green
    Write-Host 'The bridge will discover these tools automatically on the next MCP request.'
}
finally {
    Remove-Item -Path $Temp -Recurse -Force -ErrorAction SilentlyContinue
}

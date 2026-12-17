#requires -Version 5.1
<#
.SYNOPSIS
Build the managed ESP32-S3 firmware and optionally flash it over USB.
.EXAMPLE
.\flash-esp32.ps1
.EXAMPLE
.\flash-esp32.ps1 -BuildOnly
.EXAMPLE
.\flash-esp32.ps1 -CheckOnly
.NOTES
Requires ESP Rust, Visual Studio C++ Build Tools, base Python, ldproxy and espflash.
Wi-Fi can be provisioned on the board; optional first-boot credentials are embedded.
No tools are installed automatically. No flash operation runs without confirmation.
#>
[CmdletBinding()]
param(
    [switch] $BuildOnly,
    [switch] $CheckOnly,
    [switch] $ProvisionWifi,
    [switch] $WithoutMqtt,
    [string] $WifiSsid,
    [Security.SecureString] $WifiPassword,
    [string] $ServerUrl,
    [string] $DeviceName = 'My ESP32-S3',
    [string] $Version = '1.0.0',
    [string] $Port,
    [string] $TargetDir,
    [string] $ToolsDir,
    [string] $PythonPath,
    [string] $EnvFile = (Join-Path $PSScriptRoot '.env')
)

$ErrorActionPreference = 'Stop'
$projectDir = Join-Path $PSScriptRoot 'examples\esp32-rust-ota-client'
$savedEnvironment = @{}
Get-ChildItem Env: | ForEach-Object { $savedEnvironment[$_.Name] = $_.Value }
$locationPushed = $false

function Invoke-Tool {
    param([string] $Executable, [string[]] $Arguments)
    & $Executable @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "$Executable failed with exit code $LASTEXITCODE. Stopping; no further flashing will be attempted."
    }
}

try {
    if ($env:OS -ne 'Windows_NT') { throw 'This helper is for Windows PowerShell.' }
    . (Join-Path $PSScriptRoot 'scripts\env-file.ps1')
    Import-FirmwareEnvironment -Path $EnvFile -Root $PSScriptRoot -WithoutMqtt:$WithoutMqtt
    if (-not $WifiSsid) { $WifiSsid = $env:WIFI_SSID }
    if ($ProvisionWifi) { $WifiSsid = ''; $WifiPassword = $null; $env:WIFI_PASS = '' }
    if (-not $ServerUrl) { $ServerUrl = $env:OTA_SERVER_URL }
    if (-not $ServerUrl) { $ServerUrl = $env:OTA_PUBLIC_BASE_URL }
    if (-not $PSBoundParameters.ContainsKey('DeviceName') -and $env:DEVICE_NAME) { $DeviceName = $env:DEVICE_NAME }
    if (-not $PSBoundParameters.ContainsKey('Version') -and $env:FIRMWARE_VERSION) { $Version = $env:FIRMWARE_VERSION }
    if (-not $TargetDir) { $TargetDir = $env:OTA_CARGO_TARGET_DIR }
    if (-not $ToolsDir) { $ToolsDir = $env:OTA_ESP_IDF_TOOLS_DIR }
    if (-not $PythonPath) { $PythonPath = $env:OTA_PYTHON_PATH }
    Push-Location -LiteralPath $projectDir
    $locationPushed = $true

    # Reuse this PC's existing cache where available; never move/delete a cache.
    $cacheDrive = if (Test-Path -LiteralPath 'F:\') { 'F:\' } else { [IO.Path]::GetPathRoot($projectDir) }
    if (-not $TargetDir) { $TargetDir = Join-Path $cacheDrive 'csv-esp' }
    if (-not $ToolsDir) { $ToolsDir = Join-Path $cacheDrive 'csv-idf' }
    foreach ($path in @($TargetDir, $ToolsDir)) {
        if ($path -notmatch '^[A-Za-z]:[\\/]' -or $path -match '\s') {
            throw 'TargetDir and ToolsDir must be absolute local paths without spaces, e.g. F:\csv-esp.'
        }
    }
    $TargetDir = [IO.Path]::GetFullPath($TargetDir).TrimEnd('\')
    $ToolsDir = [IO.Path]::GetFullPath($ToolsDir).TrimEnd('\')
    if (Test-Path -LiteralPath $TargetDir) { $TargetDir = (Resolve-Path -LiteralPath $TargetDir).Path }
    if ($TargetDir.Length -gt 14) { throw 'TargetDir is too long for the ESP-IDF Windows build. Use a short path such as F:\csv-esp.' }
    if ($TargetDir.Length -lt 4 -or $ToolsDir.Length -lt 4 -or $TargetDir -eq $ToolsDir) {
        throw 'Use distinct dedicated cache folders, not a drive root.'
    }

    $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
    if (-not (Test-Path -LiteralPath $vswhere)) { throw 'Install Visual Studio 2022 Build Tools with the C++ workload and Windows SDK first.' }
    $vsPath = & $vswhere -latest -products '*' -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath
    if ($LASTEXITCODE -ne 0 -or -not $vsPath) { throw 'No complete Visual Studio C++ toolchain found.' }
    $env:PATH = (Split-Path $vswhere) + ';' + $env:PATH
    Invoke-WithSingleLineEnvironment {
        & (Join-Path $vsPath 'Common7\Tools\Launch-VsDevShell.ps1') -Arch amd64 -HostArch amd64 -SkipAutomaticLocation
    }

    $espExport = Join-Path $env:USERPROFILE 'export-esp.ps1'
    if (-not (Test-Path -LiteralPath $espExport)) { throw 'ESP Rust environment missing. Install it with espup first (export-esp.ps1 is required).' }
    . $espExport
    $env:PATH = (Join-Path $env:USERPROFILE '.cargo\bin') + ';' + $env:PATH
    if (-not $PythonPath) {
        if (Test-Path -LiteralPath 'D:\Python\python.exe') { $PythonPath = 'D:\Python\python.exe' }
        else { $PythonPath = (Get-Command python.exe -ErrorAction Stop).Source }
    }
    $PythonPath = (Resolve-Path -LiteralPath $PythonPath).Path
    if ($PythonPath -match 'WindowsApps') { throw 'Specify -PythonPath pointing to a real base Python installation, not the Windows Store shortcut.' }
    Invoke-Tool $PythonPath @('-c', 'import sys; sys.exit(sys.prefix != sys.base_prefix)')
    $env:PATH = (Split-Path $PythonPath) + ';' + $env:PATH
    Remove-Item Env:VIRTUAL_ENV -ErrorAction SilentlyContinue
    $env:CARGO_TARGET_DIR = $TargetDir
    $env:CARGO_WORKSPACE_DIR = $projectDir
    $env:ESP_IDF_TOOLS_INSTALL_DIR = "custom:$ToolsDir"
    foreach ($tool in @('cargo', 'rustc', 'ldproxy', 'espflash', 'link.exe', 'git')) {
        Get-Command $tool -ErrorAction Stop | Out-Null
    }
    Invoke-Tool cargo @('+esp', '--version')
    Invoke-Tool rustc @('+esp', '--version')
    Invoke-Tool espflash @('--version')
    Invoke-Tool $PythonPath @('--version')
    Write-Host "Build folder: $TargetDir"
    Write-Host "ESP-IDF cache: $ToolsDir"
    if ($CheckOnly) {
        Write-Host 'Prerequisite checks passed. No build or device operation was performed.'
        return
    }

    Write-Host 'This example requires an ESP32-S3 with at least 4 MiB flash.'
    Write-Host 'Saved board Wi-Fi takes priority. Otherwise use the setup hotspot or optional first-boot credentials.'
    if ([Text.Encoding]::UTF8.GetByteCount([string] $WifiSsid) -gt 32 -or ([string] $WifiSsid).Contains([char]0)) {
        throw 'Wi-Fi name must fit 32 UTF-8 bytes and cannot contain null characters.'
    }
    if (-not $ServerUrl) { $ServerUrl = Read-Host 'OTA server LAN or public HTTPS URL' }
    $server = $null
    if (-not [Uri]::TryCreate($ServerUrl, [UriKind]::Absolute, [ref] $server) -or
        $server.Scheme -notin @('http', 'https') -or $server.IsLoopback -or
        $server.Host -in @('0.0.0.0', '[::]', '::') -or $server.UserInfo -or
        $server.Query -or $server.Fragment -or $server.AbsolutePath -ne '/') {
        throw 'Use the PC LAN base URL, with no credentials, path, query, or fragment; not localhost or 0.0.0.0.'
    }
    if ($WifiPassword) {
        $passwordPointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($WifiPassword)
        try { $env:WIFI_PASS = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($passwordPointer) }
        finally { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($passwordPointer) }
    }
    if (-not $WifiSsid) { $env:WIFI_PASS = '' }
    $wifiPasswordBytes = [Text.Encoding]::UTF8.GetByteCount([string] $env:WIFI_PASS)
    if ($WifiSsid -and $wifiPasswordBytes -ne 0 -and
        (($wifiPasswordBytes -lt 8 -or $wifiPasswordBytes -gt 63) -and $env:WIFI_PASS -notmatch '^[0-9A-Fa-f]{64}$')) {
        throw 'Wi-Fi password must be 8-63 UTF-8 bytes, 64 hex digits, or empty for an open network.'
    }
    if (([string] $env:WIFI_PASS).Contains([char]0)) { throw 'Wi-Fi password cannot contain null characters.' }
    $env:WIFI_SSID = [string] $WifiSsid
    $env:OTA_SERVER_URL = $ServerUrl.TrimEnd('/')
    $protectedOta = ($server.Host -like '*.ts.net') -or
        ($env:GATEWAY_PUBLIC_URL -and $env:GATEWAY_PUBLIC_URL.TrimEnd('/') -eq $env:OTA_SERVER_URL)
    if ($protectedOta -and (-not $env:DEVICE_ID -or -not $env:DEVICE_OTA_TOKEN)) {
        throw 'Set DEVICE_ID and DEVICE_OTA_TOKEN in the selected .env before building firmware for this OTA gateway.'
    }
    if ($env:DEVICE_OTA_TOKEN -and $env:DEVICE_OTA_TOKEN -cnotmatch '^[A-Za-z0-9_-]{32,256}\z') {
        throw 'DEVICE_OTA_TOKEN in the selected .env has an invalid format.'
    }
    $env:DEVICE_NAME = $DeviceName
    $env:FIRMWARE_VERSION = $Version
    if ($env:DEVICE_MQTT_URL) {
        Assert-DeviceMqttUrl $env:DEVICE_MQTT_URL
        if (-not $env:DEVICE_ID -or -not $env:DEVICE_MQTT_USERNAME) {
            throw 'DEVICE_ID and DEVICE_MQTT_USERNAME are required when MQTT is enabled.'
        }
        Write-Host 'MQTT configuration loaded for firmware. Credentials will not be printed.'
    } else { Write-Host 'MQTT is not configured: this image will use USB-only logs.' }
    if ($WifiSsid) { Write-Host "Optional first-boot Wi-Fi: $WifiSsid (saved settings on the board take priority)" }
    else { Write-Host 'Wi-Fi: saved board settings or setup hotspot. Read the setup password on USB serial.' }
    Write-Host "Firmware OTA URL: $($env:OTA_SERVER_URL)"

    Write-Host 'Building firmware. Compiler errors will remain visible.'
    Invoke-Tool cargo @('+esp', 'build', '--release', '--target', 'xtensa-esp32s3-espidf', '--locked')
    $releaseDir = Join-Path $TargetDir 'xtensa-esp32s3-espidf\release'
    $elf = Join-Path $releaseDir 'esp32-rust-ota-client'
    $bootloader = Join-Path $releaseDir 'bootloader.bin'
    $partitionTable = Join-Path $projectDir 'partitions.csv'
    foreach ($file in @($elf, $bootloader, $partitionTable)) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "Required output missing: $file" }
    }
    $image = Join-Path $releaseDir 'firmware-ota.bin'
    Invoke-Tool espflash @('save-image', '-S', '--chip', 'esp32s3', '--format', 'esp-idf', '--flash-size', '4mb',
        '--partition-table', $partitionTable, '--target-app-partition', 'ota_0', $elf, $image)
    $imageSize = (Get-Item -LiteralPath $image).Length
    if ($imageSize -le 0 -or $imageSize -gt 0x1e0000) { throw 'Application image does not fit the example OTA slot.' }
    Write-Host "OTA application image: $image ($imageSize bytes)"
    Write-Host ('SHA-256: ' + (Get-FileHash -LiteralPath $image -Algorithm SHA256).Hash)
    if ($BuildOnly) { Write-Host 'Build complete. Nothing was flashed.'; return }

    Invoke-Tool espflash @('-S', 'list-ports')
    if (-not $Port) { $Port = Read-Host 'ESP32 serial port (for example COM5)' }
    if ($Port -notmatch '^COM[1-9][0-9]*$') { throw 'Specify a Windows COM port, such as COM5.' }
    Write-Host "WARNING: Flashing $Port replaces its bootloader, partition table and application."
    Write-Host 'OTA boot selection will be reset so the board starts the newly flashed ota_0 image.'
    Write-Host 'Back up important firmware/data first. Close other serial monitors.'
    Write-Host 'Confirm this is your ESP32-S3, with at least 4 MiB flash, and that this partition layout is appropriate.'
    $confirmation = Read-Host "Type FLASH $Port to proceed, or press Enter to cancel"
    if ($confirmation -cne "FLASH $Port") { Write-Host 'Cancelled. Firmware was built, but nothing was flashed.'; return }
    # A previous OTA deployment may still select ota_1. Writing ota_0 alone does
    # not change that selection, so the board would keep running the old image.
    Invoke-Tool espflash @('flash', '-S', '--chip', 'esp32s3', '--port', $Port, '--monitor',
        '--bootloader', $bootloader, '--partition-table', $partitionTable,
        '--target-app-partition', 'ota_0', '--erase-parts', 'otadata', $elf)
}
finally {
    # No credentials or developer-shell environment are left in the caller's shell.
    foreach ($entry in @(Get-ChildItem Env:)) {
        if (-not $savedEnvironment.ContainsKey($entry.Name)) {
            [Environment]::SetEnvironmentVariable($entry.Name, $null, 'Process')
        }
    }
    foreach ($key in $savedEnvironment.Keys) {
        [Environment]::SetEnvironmentVariable($key, $savedEnvironment[$key], 'Process')
    }
    if ($locationPushed) { Pop-Location }
}

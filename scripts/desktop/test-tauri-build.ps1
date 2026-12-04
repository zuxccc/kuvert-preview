# Compile-free regression against the installed pinned CLI, not a protocol double.
param([string]$CargoExecutable = 'cargo')
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. "$PSScriptRoot/tauri-build.ps1"

$lockFile = Join-Path $PSScriptRoot '../../desktop/Cargo.lock'
$lockBefore = (Get-FileHash $lockFile -Algorithm SHA256).Hash
$arguments = @(Get-DesktopTauriBuildArguments)
Test-DesktopTauriBuildArguments $arguments -CargoExecutable $CargoExecutable

function ExpectRejected([scriptblock]$Action, [string]$Expected) {
    $rejected = $false
    try { & $Action } catch {
        if ($_.Exception.Message -notlike "*$Expected*") { throw }
        $rejected = $true
    }
    if (-not $rejected) { throw 'Invalid build arguments were accepted' }
}

# Catches the original regression before CLI installation/compilation is needed.
ExpectRejected { Assert-DesktopTauriBuildArguments @('tauri','build','--locked','--bundles','nsis') } 'Expected tauri build'
ExpectRejected { Assert-DesktopTauriBuildArguments @('tauri','build','--locked','--','--locked') } '--locked must be forwarded'
ExpectRejected { Assert-DesktopTauriBuildArguments @('tauri','build','--bundles','nsis','--','--release') } '--locked must be forwarded'

# Actual parser checks: unknown Tauri and Cargo options must fail without building.
$badTauri = @($arguments[0..5]) + @('--invalid-desktop-ci-flag') + @($arguments[6..7])
ExpectRejected { Test-DesktopTauriBuildArguments $badTauri -CargoExecutable $CargoExecutable 2>&1 | Out-Null } 'Tauri build argument preflight failed'
$badCargo = $arguments + @('--invalid-desktop-ci-flag')
ExpectRejected { Test-DesktopTauriBuildArguments $badCargo -CargoExecutable $CargoExecutable 2>&1 | Out-Null } 'Cargo build argument preflight failed'
if ((Get-FileHash $lockFile -Algorithm SHA256).Hash -ne $lockBefore) { throw 'Compile-free argument tests modified Cargo.lock' }
Test-DesktopTauriBuildArguments @(Get-DesktopTauriBuildArguments -NoBundle) -CargoExecutable $CargoExecutable
$bundleArguments = @(Get-DesktopBundleArguments)
if ($bundleArguments -notcontains '--no-binary-patching') { throw 'Strict native identity requires no binary patching' }
& $CargoExecutable @bundleArguments --help | Out-Null
if ($LASTEXITCODE -ne 0) { throw 'Standalone NSIS bundle arguments rejected' }
Write-Host 'Desktop build argument regression: 8 PASS (real Tauri 2.12.6/Cargo; no compilation)'

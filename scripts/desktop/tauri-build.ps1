# Shared command construction and compile-free validation; no install or runtime work here.
function Get-DesktopTauriBuildArguments {
    param([switch]$NoBundle)
    if ($NoBundle) {
        return @('tauri', 'build', '--target', 'x86_64-pc-windows-msvc', '--no-bundle', '--', '--locked')
    }
    @('tauri', 'build', '--target', 'x86_64-pc-windows-msvc', '--bundles', 'nsis', '--', '--locked')
}

function Assert-DesktopTauriBuildArguments([string[]]$Arguments) {
    $separator = [array]::IndexOf($Arguments, '--')
    if ($Arguments.Count -lt 4 -or $Arguments[0] -ne 'tauri' -or $Arguments[1] -ne 'build' -or $separator -lt 2 -or $separator -eq ($Arguments.Count - 1)) {
        throw 'Expected tauri build options followed by -- and locked Cargo arguments'
    }
    $tauriArguments = @($Arguments[0..($separator - 1)])
    $cargoArguments = @($Arguments[($separator + 1)..($Arguments.Count - 1)])
    if ($tauriArguments -contains '--locked' -or $cargoArguments -notcontains '--locked') {
        throw '--locked must be forwarded to Cargo after the -- separator'
    }
}

function Test-DesktopTauriBuildArguments([string[]]$Arguments, [string]$CargoExecutable = 'cargo') {
    Assert-DesktopTauriBuildArguments $Arguments
    $version = & $CargoExecutable tauri --version
    if ($LASTEXITCODE -ne 0 -or ($version -join "`n").Trim() -ne 'tauri-cli 2.12.6') {
        throw 'Tauri CLI 2.12.6 is required for the validated build command'
    }
    $separator = [array]::IndexOf($Arguments, '--')
    # Help stays before --, so Tauri parses its options and exits without config/build hooks.
    $helpArguments = @($Arguments[0..($separator - 1)]) + @('--help') + @($Arguments[$separator..($Arguments.Count - 1)])
    & $CargoExecutable @helpArguments | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Tauri build argument preflight failed' }
    # Check the forwarded Cargo options too, without compiling or resolving dependencies.
    $cargoHelpArguments = @('build') + @($Arguments[($separator + 1)..($Arguments.Count - 1)]) + @('--help')
    & $CargoExecutable @cargoHelpArguments | Out-Null
    if ($LASTEXITCODE -ne 0) { throw 'Cargo build argument preflight failed' }
    Write-Host 'Tauri 2.12.6 and Cargo build argument preflight: PASS (no compilation)'
}

function Get-DesktopBundleArguments {
    param([switch]$LegacyPatchingDiagnostic)
    $arguments = @('tauri', 'bundle', '--target', 'x86_64-pc-windows-msvc', '--bundles', 'nsis')
    if (-not $LegacyPatchingDiagnostic) { $arguments += '--no-binary-patching' }
    $arguments
}

function Install-DesktopTauriCliWindows([string]$ToolDirectory) {
    if ($env:OS -ne 'Windows_NT') { throw 'Windows CLI distribution required' }
    # Pin derived from the official Tauri 2.12.6 Windows x64 release asset over verified TLS.
    $expected = '39636fa68bc00f13dd610fb57688f292e93742978cc35395f2f1be7c540b88a1'
    New-Item -ItemType Directory -Force $ToolDirectory | Out-Null
    $archive = Join-Path $ToolDirectory 'cargo-tauri-2.12.6-windows.zip'
    if (-not (Test-Path $archive)) {
        Invoke-WebRequest -Uri 'https://github.com/tauri-apps/tauri/releases/download/tauri-cli-v2.12.6/cargo-tauri-x86_64-pc-windows-msvc.zip' -OutFile $archive -TimeoutSec 120
    }
    if ((Get-FileHash $archive -Algorithm SHA256).Hash.ToLowerInvariant() -ne $expected) { throw 'Tauri CLI archive SHA256 mismatch' }
    Expand-Archive -Path $archive -DestinationPath $ToolDirectory -Force
    $binary = Join-Path $ToolDirectory 'cargo-tauri.exe'
    if (-not (Test-Path $binary -PathType Leaf)) { throw 'Pinned Tauri CLI binary missing' }
    $env:PATH = "$ToolDirectory$([IO.Path]::PathSeparator)$env:PATH"
    $version = & $binary --version
    if ($LASTEXITCODE -ne 0 -or ($version -join "`n").Trim() -ne 'tauri-cli 2.12.6') { throw 'Pinned Tauri CLI version mismatch' }
}

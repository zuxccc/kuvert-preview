# One build entrypoint for local Windows hosts and GitHub-hosted Windows CI.
# No mail operations, user data imports, release upload, signing secrets or deployment.
param(
    [string]$PythonExecutable = 'python', [switch]$CiAcceptance,
    [ValidateSet('All','CompilePortable','Package')][string]$Phase = 'All',
    [switch]$LegacyPatchingDiagnostic
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ($env:OS -ne 'Windows_NT') { throw 'Windows x64 build host required' }
if ($CiAcceptance -and ($env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_OS -ne 'Windows')) {
    throw 'Installer acceptance is restricted to disposable GitHub Windows runners'
}
if ($LegacyPatchingDiagnostic -and (-not $CiAcceptance -or $Phase -ne 'Package')) { throw 'Legacy patching is restricted to isolated packaging-only diagnostics' }
. "$PSScriptRoot/tauri-build.ps1"
. "$PSScriptRoot/freeze.ps1"
$tauriBuildArguments = @(Get-DesktopTauriBuildArguments -NoBundle)
# Validate forwarding before the expensive CLI install, frontend build or freeze.
Assert-DesktopTauriBuildArguments $tauriBuildArguments
$root = Resolve-Path (Join-Path $PSScriptRoot '../..')
Push-Location $root
try {
    function Checked([scriptblock]$Action) { & $Action; if ($LASTEXITCODE -ne 0) { throw "Build step failed ($LASTEXITCODE)" } }
    Checked { & $PythonExecutable -c "import sys,struct; assert sys.version_info[:2]==(3,12) and struct.calcsize('P')==8, 'Python3.12 x64 required'" }
    if (-not (Test-Path '.venv-desktop/Scripts/python.exe')) { Checked { & $PythonExecutable -m venv .venv-desktop } }
    $python = Join-Path $root '.venv-desktop/Scripts/python.exe'
    $reports = Join-Path $root 'desktop/target/ci-reports'
    New-Item -ItemType Directory -Force $reports | Out-Null
    Checked { & $python -m pip install --require-hashes --requirement desktop/requirements-windows.lock }
    if ($Phase -ne 'Package') {
        Checked { npm ci --prefix frontend }
        Checked { npm test --prefix frontend }
        Checked { npm run build --prefix frontend }
        Invoke-DesktopFreeze -Python $python -Entry scripts/desktop/entry.py -Name mail-core -Dist desktop/target/frozen -Work desktop/target/pyinstaller
        New-Item -ItemType Directory -Force desktop/binaries | Out-Null
        Copy-Item desktop/target/frozen/mail-core/mail-core.exe desktop/binaries/mail-core.exe -Force
        if (Test-Path desktop/binaries/_internal) { Remove-Item desktop/binaries/_internal -Recurse -Force }
        Copy-Item desktop/target/frozen/mail-core/_internal desktop/binaries/_internal -Recurse -Force
        Copy-Item desktop/binaries/mail-core.exe desktop/binaries/mail-core-x86_64-pc-windows-msvc.exe -Force
        Checked { & $python scripts/desktop/smoke.py desktop/binaries/mail-core.exe --report (Join-Path $reports 'sidecar.json') }
    }
    $native = Join-Path $root 'desktop/target/x86_64-pc-windows-msvc/release/email-messenger-desktop.exe'
    $compiledNative = Join-Path $root 'desktop/target/compiled-native/email-messenger-desktop.exe'
    Install-DesktopTauriCliWindows (Join-Path $root 'desktop/target/tools/tauri-cli-2.12.6')
    Push-Location desktop
    try {
        Checked { rustup toolchain install 1.100.0 --profile minimal }
        Checked { rustup target add x86_64-pc-windows-msvc --toolchain 1.100.0 }
        Test-DesktopTauriBuildArguments $tauriBuildArguments
        $lockBefore = (Get-FileHash Cargo.lock -Algorithm SHA256).Hash
        $bundleArguments = @(Get-DesktopBundleArguments -LegacyPatchingDiagnostic:$LegacyPatchingDiagnostic)
        Checked { cargo @bundleArguments --help | Out-Null }
        if ($Phase -ne 'Package') { Checked { cargo @tauriBuildArguments } }
        if ((Get-FileHash Cargo.lock -Algorithm SHA256).Hash -ne $lockBefore) { throw 'Cargo.lock changed during locked compilation' }
        function NativeStamp([string]$Binary) {
            @{sha256=(Get-FileHash $Binary -Algorithm SHA256).Hash.ToLowerInvariant(); size_bytes=(Get-Item $Binary).Length}
        }
        $nativeStages = [ordered]@{after_compile=(NativeStamp $native)}
        New-Item -ItemType Directory -Force (Split-Path $compiledNative) | Out-Null
        Copy-Item $native $compiledNative -Force
        $nativeStages['immediately_before_bundle'] = NativeStamp $native
        $nativeStages | ConvertTo-Json -Depth 4 | Set-Content (Join-Path $reports 'native-build.json') -Encoding utf8
        if ($Phase -ne 'Package') {
            $portable = Join-Path $root 'desktop/target/ci-artifacts/portable'
            $verified = Join-Path $root 'desktop/target/portable-verified'
            if (Test-Path $portable) { Remove-Item $portable -Recurse -Force }
            if (Test-Path $verified) { Remove-Item $verified -Recurse -Force }
            Checked { & $python "$PSScriptRoot/portable.py" create --artifact $portable --destination $verified --frozen "$root/desktop/target/frozen/mail-core" --native $native --commit (& git rev-parse HEAD) --report (Join-Path $reports 'portable.json') }
            Checked { & $python "$PSScriptRoot/smoke.py" (Join-Path $verified 'EmailMessenger-Windows-Portable-TEST/mail-core.exe') --report (Join-Path $reports 'portable-sidecar.json') }
            $portableReport = Get-Content (Join-Path $reports 'portable.json') -Raw | ConvertFrom-Json
            $portableReport.status = 'PASS'
            $portableReport | ConvertTo-Json -Depth 8 | Set-Content (Join-Path $reports 'portable.json') -Encoding utf8
        }
        if ($Phase -eq 'CompilePortable') { return }
        # Capture the actual source during makensis preprocessing, while any Tauri patch exists.
        $env:EM_DESKTOP_PYTHON = $python
        $env:EM_DESKTOP_CAPTURE_SCRIPT = Join-Path $PSScriptRoot 'capture_native.py'
        $env:EM_DESKTOP_COMPILED_NATIVE = $compiledNative
        $env:EM_DESKTOP_NSIS_NATIVE = Join-Path $root 'desktop/target/nsis-native-input/email-messenger-desktop.exe'
        $env:EM_DESKTOP_NATIVE_ROOT = Split-Path $native
        $env:EM_DESKTOP_NATIVE_REPORT = Join-Path $reports 'nsis-native-input.json'
        $overlay = Join-Path $root 'desktop/target/packaging-config.json'
        @{bundle=@{windows=@{nsis=@{installerHooks=(Join-Path $PSScriptRoot 'nsis-input.nsh')}}}} | ConvertTo-Json -Depth 8 | Set-Content $overlay -Encoding utf8
        $bundleArguments += @('--config', $overlay)
        Checked { cargo @bundleArguments }
        $nativeStages['after_bundle'] = NativeStamp $native
        $nativeStages | ConvertTo-Json -Depth 4 | Set-Content (Join-Path $reports 'native-build.json') -Encoding utf8
        if ((Get-FileHash Cargo.lock -Algorithm SHA256).Hash -ne $lockBefore) {
            throw 'Cargo.lock changed during locked desktop build'
        }
    } finally { Pop-Location }
    $installers = @(Get-ChildItem desktop/target/x86_64-pc-windows-msvc/release/bundle/nsis/*.exe -ErrorAction Stop)
    if ($installers.Count -ne 1) { throw 'Expected exactly one Windows NSIS installer' }
    $installer = $installers[0].FullName
    if (-not (Test-Path $native -PathType Leaf)) { throw 'Native application binary missing' }
    $sevenZip = (Get-Command 7z.exe -ErrorAction SilentlyContinue)
    if ($null -eq $sevenZip) {
        $sevenZipPath = Join-Path $env:ProgramFiles '7-Zip/7z.exe'
        if (-not (Test-Path $sevenZipPath -PathType Leaf)) { throw '7-Zip is required to inspect NSIS contents' }
    } else { $sevenZipPath = $sevenZip.Source }
    $nsisScript = Join-Path (Split-Path $native) 'nsis/x64/installer.nsi'
    $bundleReport = Join-Path $reports 'bundle.json'
    & $python scripts/desktop/verify_bundle.py --frozen desktop/binaries --frozen-original desktop/target/frozen/mail-core --native $native --compiled-native $compiledNative --native-input $env:EM_DESKTOP_NSIS_NATIVE --installer $installer --seven-zip $sevenZipPath --nsis-script $nsisScript --report $bundleReport
    $inspectionExit = $LASTEXITCODE
    # Exit 3 permits ONLY isolated installation to resolve a sole archive-native mismatch.
    # It never permits staging/upload or a normal local build to bypass verification.
    if ($inspectionExit -ne 0 -and -not ($inspectionExit -eq 3 -and $CiAcceptance)) { throw 'NSIS archive inspection failed' }
    if ($CiAcceptance) {
        & "$PSScriptRoot/accept-windows.ps1" -Installer $installer -NativeBinary $native -PythonExecutable $python -BundleReport $bundleReport -CompiledNative $compiledNative -NsisScript $nsisScript -SevenZip $sevenZipPath -Report (Join-Path $reports 'installer.json')
    }
    if ((Get-Content $bundleReport -Raw | ConvertFrom-Json).status -ne 'PASS') { throw 'Payload verification incomplete' }
    # Staging is deliberately last: a failed smoke/inspection cannot upload an installer.
    $stage = Join-Path $root 'desktop/target/ci-artifacts/installer'
    if (Test-Path $stage) { Remove-Item $stage -Recurse -Force }
    New-Item -ItemType Directory -Force $stage | Out-Null
    Copy-Item $installer $stage
    $hash = (Get-FileHash $installer -Algorithm SHA256).Hash.ToLowerInvariant()
    "$hash  $($installers[0].Name)" | Set-Content (Join-Path $stage 'SHA256SUMS.txt') -Encoding utf8
    $binaryCommit = (& git rev-parse HEAD)
    if ($env:EM_DESKTOP_BINARY_SOURCE_COMMIT) {
        if ($env:EM_DESKTOP_BINARY_SOURCE_COMMIT -notmatch '^[0-9a-f]{40}$') { throw 'Invalid binary provenance' }
        $binaryCommit = $env:EM_DESKTOP_BINARY_SOURCE_COMMIT
    }
    $info = [ordered]@{binary_source_commit=$binaryCommit; schema=1; target='x86_64-pc-windows-msvc'; python=(& $python -c 'import platform; print(platform.python_version())'); node='prebuilt frontend'; rust='1.100.0'; tauri_cli='2.12.6'; commit=(& git rev-parse HEAD); windows_ci_installer_acceptance=[bool]$CiAcceptance}
    $info | ConvertTo-Json | Set-Content (Join-Path $stage 'build-info.json') -Encoding utf8
    Write-Host "Windows x64 NSIS build and configured gates completed. SHA256: $hash"
} finally { Pop-Location }

# Executes installers ONLY on a fresh GitHub-hosted Windows runner. Never for human dev data.
param(
    [Parameter(Mandatory)][string]$Installer,
    [Parameter(Mandatory)][string]$NativeBinary,
    [Parameter(Mandatory)][string]$PythonExecutable,
    [Parameter(Mandatory)][string]$BundleReport,
    [Parameter(Mandatory)][string]$CompiledNative,
    [Parameter(Mandatory)][string]$NsisScript,
    [Parameter(Mandatory)][string]$SevenZip,
    [Parameter(Mandatory)][string]$Report
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ($env:OS -ne 'Windows_NT' -or $env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted') {
    throw 'Disposable GitHub-hosted Windows runner required; no local installer acceptance performed'
}
$checks = [System.Collections.Generic.List[object]]::new()
$phase = 'fresh_ci_directory'
$installDir = Join-Path $env:RUNNER_TEMP ("EmailMessenger-Install-" + [guid]::NewGuid().ToString('N'))
$dataRoot = Join-Path $env:LOCALAPPDATA 'org.emailmessenger.desktop'
$database = Join-Path $dataRoot 'mail/mail.sqlite3'
$createdData = $false
$uninstalled = $false
function Pass([string]$Name) { $checks.Add(@{check=$Name; status='PASS'}) }
function RunInstaller([string]$Executable, [string]$Arguments) {
    $process = Start-Process -FilePath $Executable -ArgumentList $Arguments -PassThru
    if (-not $process.WaitForExit(300000)) {
        $process.Kill()
        $process.WaitForExit()
        throw 'Owned installer timed out'
    }
    if ($process.ExitCode -ne 0) { throw 'Installer returned failure' }
}
function AssertNoSidecar([string]$Binary) {
    $owned = @(Get-CimInstance Win32_Process -Filter "Name='mail-core.exe'" | Where-Object { $_.ExecutablePath -eq $Binary })
    if ($owned.Count -ne 0) { throw 'Build-owned sidecar is still running' }
}
try {
    if (Test-Path $dataRoot) { throw 'Existing application data found; refusing to access or replace it' }
    New-Item -ItemType Directory -Path (Split-Path $database) -Force | Out-Null
    $createdData = $true
    & $PythonExecutable -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('CREATE TABLE ci_retention(value TEXT)'); c.execute('INSERT INTO ci_retention VALUES (?)',('synthetic-only',)); c.commit(); c.close()" $database
    if ($LASTEXITCODE -ne 0) { throw 'Synthetic SQLite setup failed' }
    $original = (Get-FileHash $database -Algorithm SHA256).Hash
    Pass $phase

    $phase = 'silent_install_x64_payload'
    # /D is last and deliberately unquoted per NSIS command-line syntax.
    RunInstaller $Installer "/S /D=$installDir"
    # Verify every installed application file before running the installed sidecar.
    & $PythonExecutable "$PSScriptRoot/verify_bundle.py" --installed $installDir --frozen "$PSScriptRoot/../../desktop/binaries" --native $NativeBinary --compiled-native $CompiledNative --installer $Installer --seven-zip $SevenZip --nsis-script $NsisScript --report $BundleReport
    if ($LASTEXITCODE -ne 0) { throw 'Installed payload verification failed' }
    $nativeHash = (Get-FileHash $NativeBinary -Algorithm SHA256).Hash
    $installedNative = @(Get-ChildItem $installDir -Filter '*.exe' | Where-Object { (Get-FileHash $_.FullName -Algorithm SHA256).Hash -eq $nativeHash })
    if ($installedNative.Count -ne 1) { throw 'Installed native binary differs from build' }
    $sidecar = Join-Path $installDir 'mail-core.exe'
    foreach ($file in @($sidecar, (Join-Path $installDir '_internal/python312.dll'), (Join-Path $installDir '_internal/certifi/cacert.pem'))) {
        if (-not (Test-Path $file -PathType Leaf)) { throw 'Installed runtime component missing' }
    }
    if ((Get-FileHash $database -Algorithm SHA256).Hash -ne $original) { throw 'Installation changed pre-existing synthetic data' }
    Pass $phase

    $phase = 'installed_sidecar_without_python_node_path'
    & $PythonExecutable "$PSScriptRoot/smoke.py" $sidecar --report (Join-Path (Split-Path $Report) 'installed-sidecar.json')
    if ($LASTEXITCODE -ne 0) { throw 'Installed sidecar smoke failed' }
    AssertNoSidecar $sidecar
    Pass $phase

    $phase = 'reinstall_retains_existing_sqlite'
    RunInstaller $Installer "/S /D=$installDir"
    & $PythonExecutable "$PSScriptRoot/verify_bundle.py" --installed $installDir --frozen "$PSScriptRoot/../../desktop/binaries" --native $NativeBinary --compiled-native $CompiledNative --installer $Installer --seven-zip $SevenZip --nsis-script $NsisScript --report $BundleReport
    if ($LASTEXITCODE -ne 0) { throw 'Reinstalled payload verification failed' }
    if ((Get-FileHash $database -Algorithm SHA256).Hash -ne $original) { throw 'Reinstallation changed synthetic data' }
    if ((Get-FileHash $installedNative[0].FullName -Algorithm SHA256).Hash -ne $nativeHash) { throw 'Reinstalled binary mismatch' }
    Pass $phase

    $phase = 'uninstall_retains_existing_sqlite'
    $uninstallers = @(Get-ChildItem $installDir -Filter '*uninstall*.exe')
    if ($uninstallers.Count -ne 1) { throw 'Expected one NSIS uninstaller' }
    RunInstaller $uninstallers[0].FullName "/S _?=$installDir"
    $uninstalled = $true
    if ((Get-FileHash $database -Algorithm SHA256).Hash -ne $original) { throw 'Uninstall removed or changed synthetic data' }
    AssertNoSidecar $sidecar
    AssertNoSidecar (Join-Path (Resolve-Path "$PSScriptRoot/../../desktop/binaries") 'mail-core.exe')
    Pass $phase
} catch {
    $checks.Add(@{check=$phase; status='FAIL'})
    throw
} finally {
    # Only this job's new data and temporary install are eligible for cleanup.
    if (-not $uninstalled -and (Test-Path $installDir)) {
        $cleanup = @(Get-ChildItem $installDir -Filter '*uninstall*.exe')
        if ($cleanup.Count -eq 1) { try { RunInstaller $cleanup[0].FullName "/S _?=$installDir" } catch { Write-Warning 'CI installer cleanup incomplete' } }
    }
    if (Test-Path $installDir) { Remove-Item $installDir -Recurse -Force }
    if ($createdData -and (Test-Path $dataRoot)) { Remove-Item $dataRoot -Recurse -Force }
    New-Item -ItemType Directory -Force (Split-Path $Report) | Out-Null
    @{schema=1; checks=@($checks.ToArray()); native_gui_tested=$false; credential_manager_tested=$false; mail_network_used=$false} | ConvertTo-Json -Depth 5 | Set-Content $Report -Encoding utf8
}
Write-Host 'Windows installer install/reinstall/uninstall synthetic-data acceptance: PASS'

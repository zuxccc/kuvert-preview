# Packaging-only on a disposable runner. Never execute scripts downloaded in an artifact.
param(
    [Parameter(Mandatory)][ValidatePattern('^[0-9]+$')][string]$SourceRunId,
    [Parameter(Mandatory)][ValidatePattern('^[0-9a-f]{40}$')][string]$SourceCommit,
    [string]$PythonExecutable = 'python', [switch]$LegacyPatchingDiagnostic
)
$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
if ($env:OS -ne 'Windows_NT' -or $env:GITHUB_ACTIONS -ne 'true' -or $env:RUNNER_ENVIRONMENT -ne 'github-hosted') { throw 'Disposable GitHub-hosted Windows runner required' }
$root = Resolve-Path (Join-Path $PSScriptRoot '../..')
Push-Location $root
try {
    function Checked([scriptblock]$Action) { & $Action; if ($LASTEXITCODE -ne 0) { throw "Packaging step failed ($LASTEXITCODE)" } }
    $metadataText = & gh api "repos/$env:GITHUB_REPOSITORY/actions/runs/$SourceRunId"
    if ($LASTEXITCODE -ne 0) { throw 'Cannot authenticate source run' }
    $metadata = $metadataText | ConvertFrom-Json
    if ($metadata.head_repository.full_name -ne $env:GITHUB_REPOSITORY -or $metadata.head_sha -ne $SourceCommit -or $metadata.head_branch -ne 'main' -or $metadata.path -ne '.github/workflows/desktop-windows.yml' -or $metadata.status -ne 'completed' -or $metadata.event -notin @('push','workflow_dispatch')) { throw 'Source run provenance rejected' }
    $inputDir = Join-Path $root 'desktop/target/repackage-input'
    $verified = Join-Path $root 'desktop/target/repackage-verified'
    if ((Test-Path $inputDir) -or (Test-Path $verified)) { throw 'Fresh packaging workspace required' }
    Checked { gh run download $SourceRunId --repo $env:GITHUB_REPOSITORY --name 'EmailMessenger-Windows-Portable-TEST' --dir $inputDir }
    # Authentication token is not needed by the downloaded sidecar or build tools.
    Remove-Item Env:GH_TOKEN -ErrorAction SilentlyContinue
    Checked { & $PythonExecutable -m venv .venv-desktop }
    $python = Join-Path $root '.venv-desktop/Scripts/python.exe'
    Checked { & $python -m pip install --require-hashes --requirement desktop/requirements-windows.lock }
    Checked { & $python "$PSScriptRoot/portable.py" verify --artifact $inputDir --destination $verified --commit $SourceCommit --report desktop/target/ci-reports/repackage-source.json }
    $env:EM_DESKTOP_BINARY_SOURCE_COMMIT = $SourceCommit
    $payload = Join-Path $verified 'EmailMessenger-Windows-Portable-TEST'
    Checked { & $python "$PSScriptRoot/smoke.py" (Join-Path $payload 'mail-core.exe') --report desktop/target/ci-reports/repackage-sidecar.json }
    $release = Join-Path $root 'desktop/target/x86_64-pc-windows-msvc/release'
    $frozen = Join-Path $root 'desktop/target/frozen/mail-core'
    New-Item -ItemType Directory -Force $release, $frozen, desktop/binaries | Out-Null
    Copy-Item (Join-Path $payload 'email-messenger-desktop.exe') $release
    Copy-Item (Join-Path $payload 'mail-core.exe') $frozen
    Copy-Item (Join-Path $payload '_internal') $frozen -Recurse
    Copy-Item (Join-Path $frozen 'mail-core.exe') desktop/binaries/mail-core.exe
    Copy-Item (Join-Path $frozen 'mail-core.exe') desktop/binaries/mail-core-x86_64-pc-windows-msvc.exe
    Copy-Item (Join-Path $frozen '_internal') desktop/binaries/ -Recurse
    & "$PSScriptRoot/build-windows.ps1" -PythonExecutable $PythonExecutable -Phase Package -CiAcceptance -LegacyPatchingDiagnostic:$LegacyPatchingDiagnostic
} finally { Pop-Location }

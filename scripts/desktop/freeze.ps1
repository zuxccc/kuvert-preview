# Shared production/test onedir freezer. Test extension is explicit.
function Invoke-DesktopFreeze {
    param([string]$Python, [string]$Entry, [string]$Name, [string]$Dist, [string]$Work, [switch]$StorageSpike)
    $arguments = @('-m','PyInstaller','--clean','--noconfirm','--distpath',$Dist,'--workpath',$Work,
        "$PSScriptRoot/windows-freeze.spec",'--',(Resolve-Path -LiteralPath $Entry).Path,$Name)
    if ($StorageSpike) { $arguments += '--storage-spike' }
    $savedConfig = $env:PYINSTALLER_CONFIG_DIR
    try {
        $env:PYINSTALLER_CONFIG_DIR = Join-Path $Work 'config'
        & $Python @arguments
        if ($LASTEXITCODE -ne 0) { throw 'Desktop onedir freeze failed' }
    } finally { $env:PYINSTALLER_CONFIG_DIR = $savedConfig }
    & $Python -c "import sys; from pathlib import Path; from scripts.desktop.verify_bundle import inventory; inventory(Path(sys.argv[1]))" (Join-Path $Dist $Name)
    if ($LASTEXITCODE -ne 0) { throw 'Desktop frozen payload verification failed' }
}

"""Windows-only PyInstaller spec shared by Desktop and synthetic storage probes."""
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

sys.path.insert(0, str(Path(SPECPATH).parent.parent))
from scripts.desktop.windows_freeze_policy import configure_analysis, prepare_analysis

entry, name, *options = sys.argv[1:]
prepare_analysis()
datas = collect_data_files("certifi")
binaries = []
hidden = collect_submodules("keyring.backends") + collect_submodules("win32ctypes.pywin32")
if "--storage-spike" in options:
    crypto_datas, binaries, crypto_hidden = collect_all("sqlcipher3")
    datas += crypto_datas
    hidden += crypto_hidden

a = Analysis([entry], pathex=[str(Path(SPECPATH).parent.parent)], binaries=binaries,
             datas=datas, hiddenimports=hidden, excludes=["pytest", "tkinter"])
configure_analysis(a)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name=name, console=True, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name=name, upx=False)

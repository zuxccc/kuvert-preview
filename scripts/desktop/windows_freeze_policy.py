"""Windows 10+ freezer policy: OS-provided contracts and owned native sources."""

import importlib.metadata
import os
from pathlib import Path
import sys

from scripts.desktop.verify_bundle import is_windows_os_runtime

NATIVE_SUFFIXES = {".dll", ".pyd", ".exe"}


def prepare_analysis():
    # PyInstaller falls back to PATH for unresolved PE imports.
    system = Path(os.environ["SystemRoot"])
    os.environ["PATH"] = os.pathsep.join(map(str, (system / "System32", system)))


def configure_analysis(analysis):
    distributions = list(importlib.metadata.distributions())
    owners = {
        dist.locate_file(file).resolve(): dist
        for dist in distributions
        for file in dist.files or ()
    }
    python = Path(sys.base_prefix).resolve()
    python_native_dirs = {python, python / "DLLs"}

    def included_native(row):
        destination, source, kind = row
        path = Path(source).resolve()
        name = Path(destination).name
        if is_windows_os_runtime(name) or is_windows_os_runtime(path.name):
            return False
        if path.suffix.lower() not in NATIVE_SUFFIXES and kind not in {"BINARY", "EXTENSION"}:
            return True
        if any(part.casefold() == "windows performance toolkit" for part in path.parts):
            raise ValueError(f"unapproved_WPT_native_source:{name}")
        system = Path(os.environ["SystemRoot"]).resolve()
        if path.is_relative_to(system):
            raise ValueError(f"unapproved_windows_native_source:{name}")
        if path.parent not in python_native_dirs and path not in owners:
            raise ValueError(f"unknown_native_source:{name}")
        return True

    analysis.binaries = [row for row in analysis.binaries if included_native(row)]
    analysis.datas = [row for row in analysis.datas if included_native(row)]
    pyinstaller = importlib.metadata.distribution("pyinstaller")
    shipped = {pyinstaller.metadata["Name"]: pyinstaller}
    for _, source, _ in [*analysis.pure, *analysis.binaries, *analysis.datas, *analysis.scripts]:
        dist = owners.get(Path(source).resolve())
        if dist is not None:
            shipped[dist.metadata["Name"]] = dist

    license_file = python / "LICENSE.txt"
    if not license_file.is_file():
        raise ValueError("cpython_distribution_license_missing")
    analysis.datas.append(("licenses/CPython/LICENSE.txt", str(license_file), "DATA"))
    for dist in sorted(shipped.values(), key=lambda item: item.metadata["Name"].casefold()):
        name = dist.metadata["Name"]
        notices = []
        for file in dist.files or ():
            path = dist.locate_file(file)
            metadata_notice = "licenses" in file.parts and any(
                part.endswith(".dist-info") for part in file.parts
            )
            named_notice = any(word in path.name.casefold() for word in ("license", "copying", "notice"))
            if path.is_file() and (metadata_notice or named_notice):
                relative = file.as_posix()
                if ".." in file.parts:
                    raise ValueError(f"unsafe_distribution_notice_path:{name}")
                notices.append((f"licenses/{name}/{relative}", str(path), "DATA"))
        if not notices:
            raise ValueError(f"distribution_notice_missing:{name}")
        analysis.datas.extend(notices)

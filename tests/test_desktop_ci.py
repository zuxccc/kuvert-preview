"""CI packaging guard tests; synthetic files, no Windows installer execution."""

import importlib.util
from pathlib import Path
import struct

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("desktop_bundle", ROOT / "scripts/desktop/verify_bundle.py")
bundle = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bundle)


def nsis_fixture(tmp_path):
    toolset = tmp_path / "NSIS"
    sources = {
        "$PLUGINSDIR/StartMenu.dll": toolset / "Plugins/x86-unicode/StartMenu.dll",
        "$PLUGINSDIR/System.dll": toolset / "Plugins/x86-unicode/System.dll",
        "$PLUGINSDIR/nsDialogs.dll": toolset / "Plugins/x86-unicode/nsDialogs.dll",
        "$PLUGINSDIR/nsis_tauri_utils.dll": toolset / "Plugins/x86-unicode/additional/nsis_tauri_utils.dll",
        "$PLUGINSDIR/modern-wizard.bmp": toolset / "Contrib/Graphics/Wizard/win.bmp",
        "$TEMP/MicrosoftEdgeWebview2Setup.exe": tmp_path / "MicrosoftEdgeWebview2Setup.exe",
    }
    for name, source in sources.items():
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(("synthetic-" + name).encode())
    script = tmp_path / "installer.nsi"
    script.write_text(
        f'!define ADDITIONALPLUGINSPATH "{toolset / "Plugins/x86-unicode/additional"}"\n'
        f'!define WEBVIEW2BOOTSTRAPPERPATH "{sources["$TEMP/MicrosoftEdgeWebview2Setup.exe"]}"\n'
        "!include MUI2.nsh\n!insertmacro MUI_PAGE_STARTMENU Application $AppStartMenuFolder\n"
        "System::Call\nnsDialogs::Create\nnsis_tauri_utils::SemverCompare\n"
        'File "/oname=$TEMP\\MicrosoftEdgeWebview2Setup.exe" "${WEBVIEW2BOOTSTRAPPERPATH}"\n'
        'WriteUninstaller "$INSTDIR\\uninstall.exe"\n',
        encoding="utf-8",
    )
    return script, sources


def test_pe_machine_inspection_distinguishes_x64_payload_and_nsis_stub(tmp_path):
    for machine in [0x8664, 0x14C]:
        path = tmp_path / f"{machine}.exe"
        wire = bytearray(256)
        wire[:2] = b"MZ"
        struct.pack_into("<I", wire, 0x3C, 128)
        wire[128:132] = b"PE\0\0"
        struct.pack_into("<H", wire, 132, machine)
        path.write_bytes(wire)
        assert bundle.machine(path) == machine
    path.write_bytes(b"not a PE")
    with pytest.raises(ValueError, match="signature"):
        bundle.machine(path)


@pytest.mark.parametrize(
    "name",
    [
        "mail.sqlite3",
        "backup.db",
        "private.key",
        "bootstrap.json",
        "config.json",
        ".env",
        ".env.local",
        "mail.eml",
        "server.pem",
    ],
)
def test_package_inventory_rejects_private_files(tmp_path, name):
    (tmp_path / name).write_text("synthetic")
    with pytest.raises(ValueError):
        bundle.inventory(tmp_path)


def test_package_inventory_allows_only_known_public_ca_and_hashes_content(tmp_path):
    ca = tmp_path / "certifi/cacert.pem"
    ca.parent.mkdir()
    ca.write_text("synthetic-public-ca")
    result = bundle.inventory(tmp_path)
    assert result == {"certifi/cacert.pem": bundle.digest(ca)}
    ca.write_text("different-public-ca")
    assert bundle.inventory(tmp_path) != result


@pytest.mark.parametrize("name", ["Api-MS-Win-Core-Test.dll", "ext-ms-win-test.dll", "ucrtbase.dll"])
def test_package_inventory_rejects_windows_os_runtime(tmp_path, name):
    payload = tmp_path / "_internal"
    payload.mkdir()
    (payload / name).write_bytes(b"synthetic")
    with pytest.raises(ValueError, match="os_runtime_in_bundle"):
        bundle.inventory(tmp_path)


def test_package_inventory_rejects_links_and_empty_payload(tmp_path):
    with pytest.raises(ValueError, match="empty"):
        bundle.inventory(tmp_path)
    target = tmp_path / "runtime.dll"
    target.write_bytes(b"synthetic")
    (tmp_path / "link.dll").symlink_to(target)
    with pytest.raises(ValueError, match="symlink"):
        bundle.inventory(tmp_path)


@pytest.mark.parametrize(
    "mode",
    [
        "complete",
        "missing",
        "wrong_path",
        "private_file",
        "hash_mismatch",
        "empty",
        "staging_complete",
        "staging_missing",
        "native_hash_requires_install",
        "native_hash_without_snapshot",
        "native_and_dependency",
        "unclassified",
    ],
)
def test_nsis_payload_verification_requires_correct_dependencies(monkeypatch, tmp_path, mode):
    import shutil
    import sys
    import types

    nsis_script, infrastructure_sources = nsis_fixture(tmp_path)
    frozen = tmp_path / "frozen"
    internal = frozen / "_internal"
    (internal / "certifi").mkdir(parents=True)
    (internal / "python312.dll").write_bytes(b"synthetic-python-runtime")
    (internal / "certifi/cacert.pem").write_bytes(b"synthetic-public-ca")

    def pe(path, marker):
        wire = bytearray(256)
        wire[:2] = b"MZ"
        struct.pack_into("<I", wire, 0x3C, 128)
        wire[128:132] = b"PE\0\0"
        struct.pack_into("<H", wire, 132, 0x8664)
        path.write_bytes(wire + marker)

    pe(frozen / "mail-core.exe", b"sidecar")
    native, installer = tmp_path / "native.exe", tmp_path / "setup.exe"
    pe(native, b"native")
    pe(installer, b"installer")
    reader = types.ModuleType("PyInstaller.archive.readers")

    class Archive:
        def __init__(self, *args):
            pass

        def open_embedded_archive(self, *args):
            return types.SimpleNamespace(
                toc={
                    key: None
                    for key in ["backend.desktop", "backend.send_service", "keyring.backends.Windows"]
                }
            )

    reader.CArchiveReader = Archive
    monkeypatch.setitem(sys.modules, "PyInstaller.archive.readers", reader)

    def extract(args, **kwargs):
        if args[1] == "l":
            return types.SimpleNamespace(
                returncode=0,
                stdout=b"7-Zip 26.06 (x64)\n----------\nPath = _internal/python312.dll\nSize = 24\n\n",
            )
        directory = Path(args[3][2:])
        shutil.copytree(internal, directory / "_internal")
        shutil.copyfile(frozen / "mail-core.exe", directory / "mail-core.exe")
        shutil.copyfile(native, directory / "native.exe")
        for name, source in infrastructure_sources.items():
            target = directory / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        pe(directory / "uninstall.exe", b"uninstaller")
        if mode == "missing":
            (directory / "_internal/python312.dll").unlink()
        elif mode == "wrong_path":
            (directory / "_internal/python312.dll").rename(directory / "wrong.dll")
        elif mode == "private_file":
            (directory / "mail.sqlite3").write_bytes(b"must reject")
        elif mode == "hash_mismatch":
            (directory / "_internal/python312.dll").write_bytes(b"different-runtime")
        elif mode.startswith("native_"):
            with (directory / "native.exe").open("ab") as stream:
                stream.write(b"changed-native")
            if mode == "native_and_dependency":
                (directory / "_internal/python312.dll").write_bytes(b"changed-runtime")
        elif mode == "unclassified":
            (directory / "extra.dll").write_bytes(b"arbitrary")
        elif mode == "empty":
            shutil.rmtree(directory)
            directory.mkdir()
        return types.SimpleNamespace(returncode=0)

    monkeypatch.setattr(bundle.subprocess, "run", extract)
    options = {"nsis_script": nsis_script}
    if mode.startswith("staging_"):
        original = tmp_path / "original"
        shutil.copytree(frozen, original)
        options["frozen_original"] = original
        if mode == "staging_missing":
            (internal / "python312.dll").unlink()
    if mode.startswith("native_") and mode != "native_hash_without_snapshot":
        snapshot = tmp_path / "compiled.exe"
        shutil.copyfile(native, snapshot)
        options["compiled_native"] = snapshot
    if mode == "native_hash_requires_install":
        report = bundle.verify(frozen, native, installer, "synthetic-7z", **options)
        assert report["status"] == "INSTALL_VERIFICATION_REQUIRED"
        assert report["archive_payload_status"] == "NATIVE_HASH_MISMATCH"
        assert report["archive_native_comparison"]["different_bytes"] > 0
        assert len(report["installer_infrastructure"]["files"]) == 7
        # Real CLI state machine: archive mismatch exits 3, never prints a false PASS.
        import json
        import runpy

        entry = str(ROOT / "scripts/desktop/verify_bundle.py")
        destination = tmp_path / "bundle.json"
        argv = [
            entry,
            "--frozen",
            str(frozen),
            "--native",
            str(native),
            "--installer",
            str(installer),
            "--seven-zip",
            "synthetic-7z",
            "--nsis-script",
            str(nsis_script),
            "--compiled-native",
            str(snapshot),
            "--report",
            str(destination),
        ]
        monkeypatch.setattr(sys, "argv", argv)
        with pytest.raises(SystemExit) as exit_code:
            runpy.run_path(entry, run_name="__main__")
        assert exit_code.value.code == 3
        assert json.loads(destination.read_text())["status"] == "INSTALL_VERIFICATION_REQUIRED"
        installed = tmp_path / "installed"
        shutil.copytree(internal, installed / "_internal")
        shutil.copyfile(native, installed / native.name)
        shutil.copyfile(frozen / "mail-core.exe", installed / "mail-core.exe")
        pe(installed / "uninstall.exe", b"generated-uninstaller")
        monkeypatch.setattr(sys, "argv", argv + ["--installed", str(installed)])
        runpy.run_path(entry, run_name="__main__")
        confirmed = json.loads(destination.read_text())
        assert confirmed["status"] == "PASS" and confirmed["archive_payload_status"] == "NATIVE_HASH_MISMATCH"
        assert confirmed["installed_native_comparison"]["different_bytes"] == 0
    elif mode in {"complete", "staging_complete"}:
        assert bundle.verify(frozen, native, installer, "synthetic-7z", **options)["status"] == "PASS"
    else:
        with pytest.raises(bundle.BundleVerificationError) as caught:
            bundle.verify(frozen, native, installer, "synthetic-7z", **options)
        report = caught.value.report
        assert report["status"] == "FAIL" and report["expected_files"]
        if mode in {"native_hash_without_snapshot", "native_and_dependency"}:
            assert report["reason"] == "installer_payload_mismatch"
        elif mode == "unclassified":
            assert report["reason"] == "unclassified_installer_files"
        elif mode == "staging_missing":
            assert report["reason"] == "pyinstaller_staging_mismatch"
            assert report["staging_comparison"]["missing_files"] == ["_internal/python312.dll"]
        elif mode == "missing":
            assert report["missing_files"] == ["_internal/python312.dll"]
            assert report["actual_files"] and report["seven_zip"]["version"] == "26.06"
        elif mode == "wrong_path":
            assert report["missing_files"] == ["_internal/python312.dll"]
            assert report["path_normalization_mismatches"][0]["kind"] == "same_hash_at_other_path"
            assert "wrong.dll" in report["unexpected_files"]
        elif mode == "hash_mismatch":
            assert not report["missing_files"] and len(report["hash_mismatches"]) == 1
            assert report["hash_mismatches"][0]["expected_path"] == "_internal/python312.dll"
        elif mode == "empty":
            assert len(report["missing_files"]) == 4 and report["actual_files"] == []
        elif mode == "private_file":
            assert report["reason"] == "private_data_file_in_bundle"
            assert b"must reject" not in str(report).encode()


@pytest.mark.parametrize("relative", ["notcertifi/cacert.pem", "certifi/cacert.pem"])
def test_public_ca_exception_does_not_admit_private_key_or_similar_directory(tmp_path, relative):
    path = tmp_path / relative
    path.parent.mkdir()
    # Invalid synthetic marker, not an exported key; keep global secret scanning strict.
    label = "PRIVATE KEY"
    path.write_text(f"-----BEGIN {label}-----\nsynthetic\n-----END {label}-----")
    with pytest.raises(ValueError):
        bundle.inventory(tmp_path)


@pytest.mark.parametrize(
    "actual_path", [r"_internal\python312.dll", "_INTERNAL/PYTHON312.DLL", "_internal/cafe\u0301.dll"]
)
def test_path_aliases_are_diagnosed_without_waiving_path_or_hash_checks(actual_path):
    expected_path = "_internal/café.dll" if "cafe" in actual_path else "_internal/python312.dll"
    result = bundle.compare_payload({expected_path: "expected"}, {actual_path: "different"})
    assert result["missing_files"] == [expected_path]
    assert result["path_normalization_mismatches"][0]["hash_equal"] is False
    assert result["path_normalization_mismatches"][0]["kind"] == "separator_case_or_unicode_alias"


def test_missing_identical_content_alias_still_fails_path_completeness():
    result = bundle.compare_payload(
        {"_internal/a.dll": "same", "_internal/b.dll": "same"}, {"_internal/a.dll": "same"}
    )
    assert result["missing_files"] == ["_internal/b.dll"]
    assert result["path_normalization_mismatches"][0]["kind"] == "same_hash_at_other_path"


def test_nsis_virtual_root_and_unicode_paths_preserve_strict_hashes():
    path = "_internal/Почта/runtime.dll"
    result = bundle.compare_payload(
        {path: "good"}, {"$INSTDIR/" + path: "good", "$PLUGINSDIR/System.dll": "helper"}
    )
    assert result["missing_files"] == result["hash_mismatches"] == result["ambiguous_paths"] == []
    assert result["unexpected_files"] == ["$PLUGINSDIR/System.dll"]
    ambiguous = bundle.compare_payload({path: "good"}, {"$INSTDIR/" + path: "good", path: "good"})
    assert ambiguous["ambiguous_paths"]


def test_archive_listing_reports_metadata_not_absolute_archive_header():
    text = "7-Zip 26.06\nPath = C:\\private-checkout\\setup.exe\n----------\nPath = _internal\\python312.dll\nSize = 123\nCRC = ABCD1234\n\nPath = C:\\private-checkout\\mail.sqlite3\nSize = 456\n\n"
    records = bundle.archive_listing(text)
    assert len(records) == 2 and records[0]["size_bytes"] == 123
    assert records[1]["path"] == "<unsafe-or-private-path-redacted>"
    assert "private-checkout" not in str(records)


def test_generated_nsis_metadata_omits_source_directories(tmp_path):
    path = tmp_path / "installer.nsi"
    path.write_text(
        'SetOutPath $INSTDIR\nFile /a "/oname=_internal\\python312.dll" "C:\\private-checkout\\python312.dll"\n',
        encoding="utf-8-sig",
    )
    result = bundle.generated_nsis_metadata(path)
    assert result["available"] and len(result["file_directives"]) == 1
    assert result["file_directives"][0]["source_basename"] == "python312.dll"
    assert "private-checkout" not in str(result)


def test_cli_failure_writes_structured_report_without_input_contents(tmp_path):
    import json
    import subprocess
    import sys

    frozen = tmp_path / "frozen"
    frozen.mkdir()
    marker = b"synthetic-sensitive-input-do-not-log"
    for path in [frozen / "mail-core.exe", tmp_path / "native.exe", tmp_path / "setup.exe"]:
        path.write_bytes(marker)
    report = tmp_path / "bundle.json"
    result = subprocess.run(
        [
            sys.executable,
            str(ROOT / "scripts/desktop/verify_bundle.py"),
            "--frozen",
            str(frozen),
            "--native",
            str(tmp_path / "native.exe"),
            "--installer",
            str(tmp_path / "setup.exe"),
            "--seven-zip",
            "unused",
            "--report",
            str(report),
        ],
        capture_output=True,
        timeout=15,
    )
    data = json.loads(report.read_text())
    assert result.returncode != 0 and data["status"] == "FAIL"
    assert data["reason"] == "pe_dos_signature_missing"
    for key in [
        "expected_files",
        "actual_files",
        "missing_files",
        "unexpected_files",
        "hash_mismatches",
        "path_normalization_mismatches",
    ]:
        assert key in data
    assert marker not in result.stdout + result.stderr + report.read_bytes()


def test_infrastructure_requires_exact_path_script_evidence_and_source_hash(tmp_path):
    import shutil

    script, sources = nsis_fixture(tmp_path)
    root = tmp_path / "extracted"
    for name, source in sources.items():
        destination = root / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, destination)
    classified = bundle.classify_infrastructure(sorted(sources), root, script)
    assert len(classified["files"]) == 6 and not classified["unclassified_files"]
    (root / "$PLUGINSDIR/System.dll").write_bytes(b"changed-plugin")
    result = bundle.classify_infrastructure(
        ["$PLUGINSDIR/System.dll", "$PLUGINSDIR/arbitrary.dll", "nested/$PLUGINSDIR/StartMenu.dll"],
        root,
        script,
    )
    assert len(result["unclassified_files"]) == 3 and not result["files"]
    script.write_text("unrelated script", encoding="utf-8")
    assert bundle.classify_infrastructure(["$PLUGINSDIR/StartMenu.dll"], root, script)["unclassified_files"]


def test_binary_delta_reports_offsets_and_counts_without_bytes(tmp_path):
    left, right = tmp_path / "left.exe", tmp_path / "right.exe"
    left.write_bytes(b"\0" * 140000)
    data = bytearray(left.read_bytes())
    data[10:12] = b"ab"
    data[65535:65537] = b"cd"
    right.write_bytes(data)
    result = bundle.binary_comparison(left, right)
    assert result["different_bytes"] == 4
    assert result["expected_size_bytes"] == result["actual_size_bytes"] == 140000
    assert [(r["offset"], r["end_exclusive"]) for r in result["changed_ranges"]] == [(10, 12), (65535, 65537)]
    assert not result["ranges_truncated"]
    right.write_bytes(bytes([1, 0]) * 70000)
    result = bundle.binary_comparison(left, right)
    assert (
        result["different_bytes"] == 70000
        and len(result["changed_ranges"]) == 64
        and result["ranges_truncated"]
    )


@pytest.mark.parametrize(
    "failure",
    [
        None,
        "native",
        "dependency",
        "missing",
        "extra",
        "nested",
        "snapshot",
        "rejected_archive",
        "changed_installer",
    ],
)
def test_installed_payload_requires_exact_build_bytes_even_after_archive_native_mismatch(tmp_path, failure):
    import shutil

    script, _ = nsis_fixture(tmp_path)
    native, compiled, installer = (
        tmp_path / "native.exe",
        tmp_path / "compiled.exe",
        tmp_path / "installer.exe",
    )
    native.write_bytes(b"synthetic-native")
    shutil.copyfile(native, compiled)
    installer.write_bytes(b"synthetic-installer")
    installed = tmp_path / "installed"
    (installed / "_internal").mkdir(parents=True)
    shutil.copyfile(native, installed / native.name)
    dependency = installed / "_internal/runtime.dll"
    dependency.write_bytes(b"synthetic-runtime")
    report = {
        "status": "INSTALL_VERIFICATION_REQUIRED",
        "archive_payload_status": "NATIVE_HASH_MISMATCH",
        "native_sha256": bundle.digest(native),
        "installer_sha256": bundle.digest(installer),
        "expected_files": [
            {"path": native.name, "sha256": bundle.digest(native)},
            {"path": "_internal/runtime.dll", "sha256": bundle.digest(dependency)},
        ],
    }
    if failure == "native":
        (installed / native.name).write_bytes(b"changed-native")
    elif failure == "dependency":
        dependency.write_bytes(b"changed-runtime")
    elif failure == "missing":
        dependency.unlink()
    elif failure == "extra":
        (installed / "extra.dll").write_bytes(b"arbitrary")
    elif failure == "nested":
        (installed / "nested/_internal").mkdir(parents=True)
        dependency.rename(installed / "nested/_internal/runtime.dll")
    elif failure == "snapshot":
        compiled.write_bytes(b"changed-snapshot")
    elif failure == "rejected_archive":
        report["status"] = "FAIL"
    elif failure == "changed_installer":
        installer.write_bytes(b"changed-installer")
    if failure:
        with pytest.raises(ValueError):
            bundle.verify_installed(report, installed, native, compiled, script, installer)
    else:
        result = bundle.verify_installed(report, installed, native, compiled, script, installer)
        assert result["status"] == "PASS" and result["installed_payload_status"] == "PASS"
        assert (
            result["native_integrity_conclusion"]
            == "archive_extraction_differs_but_installed_bytes_equal_compiled_build"
        )


def test_pe_diagnostics_distinguish_resource_changes_and_checksum(tmp_path):
    original, changed = tmp_path / "original.exe", tmp_path / "changed.exe"
    wire = bytearray(2048)
    wire[:2] = b"MZ"
    struct.pack_into("<I", wire, 60, 128)
    wire[128:132] = b"PE\0\0"
    struct.pack_into("<H", wire, 134, 1)
    struct.pack_into("<H", wire, 148, 240)
    struct.pack_into("<H", wire, 152, 0x20B)
    wire[392:400] = b".rsrc\0\0\0"
    struct.pack_into("<II", wire, 408, 1024, 1024)
    original.write_bytes(wire)
    struct.pack_into("<I", wire, 216, 123)
    wire[1500] = 1
    changed.write_bytes(wire)
    result = bundle.binary_comparison(original, changed)
    assert result["expected_pe"]["checksum"] == 0 and result["actual_pe"]["checksum"] == 123
    assert result["changed_ranges"][0]["regions"] == ["headers"]
    assert result["changed_ranges"][-1]["regions"] == [".rsrc"]


@pytest.mark.parametrize(
    "failure", [None, "changed_bitmap", "missing_source", "wrong_path", "missing_include"]
)
def test_nsis_wizard_output_is_renamed_win_bitmap_not_same_named_toolchain_file(tmp_path, failure):
    import shutil

    script, sources = nsis_fixture(tmp_path)
    output_name = "$PLUGINSDIR/modern-wizard.bmp"
    source = sources[output_name]
    assert source.name == "win.bmp"
    # A same-named decoy must never be accepted as the source of the renamed resource.
    source.with_name("modern-wizard.bmp").write_bytes(source.read_bytes())
    root = tmp_path / "extracted"
    destination = root / output_name
    destination.parent.mkdir(parents=True)
    shutil.copyfile(source, destination)
    if failure == "changed_bitmap":
        destination.write_bytes(b"different-bitmap")
    elif failure == "missing_source":
        source.unlink()
    elif failure == "wrong_path":
        output_name = "$PLUGINSDIR/arbitrary.bmp"
    elif failure == "missing_include":
        script.write_text(script.read_text().replace("!include MUI2.nsh", ""))
    result = bundle.classify_infrastructure([output_name], root, script)
    if failure:
        assert result["unclassified_files"] == [output_name] and not result["files"]
    else:
        assert not result["unclassified_files"]
        assert result["files"][0]["sha256"] == bundle.digest(source)

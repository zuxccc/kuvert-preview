"""Inspect build-owned files and extracted NSIS payload. No installer execution here."""

import argparse
import hashlib
import json
from pathlib import Path, PureWindowsPath
import re
import struct
import subprocess
import tempfile
import unicodedata

FORBIDDEN_SUFFIXES = {".sqlite", ".sqlite3", ".db", ".key", ".pfx", ".p12", ".eml", ".mbox"}
FORBIDDEN_NAMES = {
    "bootstrap.json",
    "realm-private.json",
    "config.json",
    ".env",
    "credentials.json",
    "vault.key",
}


def digest(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def machine(path):
    with Path(path).open("rb") as stream:
        if stream.read(2) != b"MZ":
            raise ValueError("pe_dos_signature_missing")
        stream.seek(0x3C)
        offset = struct.unpack("<I", stream.read(4))[0]
        stream.seek(offset)
        if stream.read(4) != b"PE\0\0":
            raise ValueError("pe_signature_missing")
        return struct.unpack("<H", stream.read(2))[0]


def is_windows_os_runtime(name):
    name = name.casefold()
    return name == "ucrtbase.dll" or (
        name.endswith(".dll") and name.startswith(("api-ms-win-", "ext-ms-win-"))
    )


def inventory(root, *, allow_empty=False):
    files = {}
    for path in sorted(Path(root).rglob("*")):
        if path.is_symlink():
            raise ValueError("symlink_in_bundle")
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        name = path.name.lower()
        if is_windows_os_runtime(name):
            raise ValueError("os_runtime_in_bundle")
        if path.suffix.lower() in FORBIDDEN_SUFFIXES or name in FORBIDDEN_NAMES or name.startswith(".env."):
            raise ValueError("private_data_file_in_bundle")
        if name.endswith(".pem"):
            if relative.lower().split("/")[-2:] != ["certifi", "cacert.pem"]:
                raise ValueError("unexpected_certificate_in_bundle")
            if b"PRIVATE KEY-----" in path.read_bytes():
                raise ValueError("private_key_in_public_ca_file")
        files[relative] = digest(path)
    if not files and not allow_empty:
        raise ValueError("empty_bundle")
    return files


class BundleVerificationError(ValueError):
    def __init__(self, reason, report):
        super().__init__(reason)
        self.report = report


def comparison_key(path):
    """Diagnostic only: never turn a lossy Windows/Unicode alias into a passing hash check."""
    return unicodedata.normalize("NFC", path.replace("\\", "/")).casefold()


def compare_payload(expected, actual):
    missing, mismatches, normalization, ambiguous = [], [], [], []
    consumed = set()
    for path, expected_hash in sorted(expected.items()):
        candidates = [key for key in actual if key == path or key.endswith("/" + path)]
        if not candidates:
            missing.append(path)
            for key, actual_hash in sorted(actual.items()):
                normalized = comparison_key(key)
                if normalized == comparison_key(path) or normalized.endswith("/" + comparison_key(path)):
                    normalization.append(
                        {
                            "expected_path": path,
                            "actual_path": key,
                            "kind": "separator_case_or_unicode_alias",
                            "hash_equal": actual_hash == expected_hash,
                        }
                    )
                elif actual_hash == expected_hash:
                    normalization.append(
                        {
                            "expected_path": path,
                            "actual_path": key,
                            "kind": "same_hash_at_other_path",
                            "hash_equal": True,
                        }
                    )
        elif len(candidates) != 1:
            ambiguous.append({"expected_path": path, "actual_paths": sorted(candidates)})
        else:
            key = candidates[0]
            consumed.add(key)
            if actual[key] != expected_hash:
                mismatches.append(
                    {
                        "expected_path": path,
                        "actual_path": key,
                        "expected_sha256": expected_hash,
                        "actual_sha256": actual[key],
                    }
                )
    return {
        "missing_files": missing,
        "unexpected_files": sorted(set(actual) - consumed),
        "hash_mismatches": mismatches,
        "path_normalization_mismatches": normalization,
        "ambiguous_paths": ambiguous,
    }


def file_records(files, root, prefix="", role="dependency"):
    return [
        {"path": prefix + path, "sha256": sha, "size_bytes": (root / path).stat().st_size, "role": role}
        for path, sha in sorted(files.items())
    ]


def archive_listing(text):
    """Only file-table metadata after the archive header; no absolute checkout paths/content."""
    entries, current = [], {}
    body = text.split("----------", 1)[-1] if "----------" in text else ""
    for line in body.splitlines() + [""]:
        if " = " in line:
            name, value = line.split(" = ", 1)
            if name in {"Path", "Size", "CRC", "Folder"}:
                current[name] = value
        elif not line.strip() and current:
            path = current.get("Path", "")
            if path:
                normalized = path.replace("\\", "/")
                unsafe = (
                    PureWindowsPath(path).drive or normalized.startswith("/") or ".." in normalized.split("/")
                )
                private = (
                    PureWindowsPath(path).suffix.lower() in FORBIDDEN_SUFFIXES
                    or PureWindowsPath(path).name.lower() in FORBIDDEN_NAMES
                )
                entries.append(
                    {
                        "path": "<unsafe-or-private-path-redacted>" if unsafe or private else path,
                        "size_bytes": int(current["Size"]) if current.get("Size", "").isdigit() else None,
                        "crc32": current.get("CRC"),
                        "folder": current.get("Folder") == "+",
                    }
                )
            current = {}
    return entries


def inspect_frozen_modules(executable):
    from PyInstaller.archive.readers import CArchiveReader

    modules = CArchiveReader(str(executable)).open_embedded_archive("PYZ.pyz").toc
    if not {"backend.desktop", "backend.send_service", "keyring.backends.Windows"} <= modules.keys():
        raise ValueError("required_frozen_modules_missing")
    if any(re.match(r"(?:tests(?:\.|$)|test_|scripts\.devtools|scripts\.desktop\.synthetic(?:_|$))", name) for name in modules):
        raise ValueError("test_or_development_modules_in_frozen_runtime")


def pe_metadata(path):
    """Offsets/PE fields only; never emit executable contents or embedded strings."""
    try:
        with Path(path).open("rb") as stream:
            header = stream.read(64)
            offset = struct.unpack_from("<I", header, 60)[0]
            if offset > 1024 * 1024:
                raise ValueError("pe_header_bound")
            stream.seek(offset)
            header = stream.read(24)
            if header[:4] != b"PE\0\0":
                raise ValueError("pe_signature")
            sections, timestamp, optional_size = (
                struct.unpack_from("<H", header, 6)[0],
                struct.unpack_from("<I", header, 8)[0],
                struct.unpack_from("<H", header, 20)[0],
            )
            if sections > 96 or optional_size > 4096:
                raise ValueError("pe_header_bound")
            optional = stream.read(optional_size)
            magic = struct.unpack_from("<H", optional)[0]
            if magic not in {0x10B, 0x20B}:
                raise ValueError("pe_optional_header_magic")
            directories = 112 if magic == 0x20B else 96
            checksum = struct.unpack_from("<I", optional, 64)[0]
            security = struct.unpack_from("<II", optional, directories + 32)
            regions = [
                {"name": "headers", "offset": 0, "size_bytes": offset + 24 + optional_size + 40 * sections}
            ]
            for index in range(sections):
                section = stream.read(40)
                size, start = struct.unpack_from("<II", section, 16)
                name = section[:8].rstrip(b"\0").decode("ascii", errors="replace")
                regions.append({"name": name, "offset": start, "size_bytes": size})
            return {
                "coff_timestamp": timestamp,
                "checksum": checksum,
                "certificate_table": {"offset": security[0], "size_bytes": security[1]},
                "regions": regions,
            }
    except (OSError, ValueError, struct.error):
        return {"unavailable": True}


def binary_comparison(expected, actual, *, hex_context=False):
    """Bounded-memory byte delta; ranges are capped, counts/hashes cover the entire file."""
    expected, actual = Path(expected), Path(actual)
    ranges, count, position, last = [], 0, 0, None
    with expected.open("rb") as left, actual.open("rb") as right:
        while True:
            a, b = left.read(65536), right.read(65536)
            if not a and not b:
                break
            if a != b:
                for index in range(max(len(a), len(b))):
                    if index >= len(a) or index >= len(b) or a[index] != b[index]:
                        offset = position + index
                        count += 1
                        if (
                            last is not None
                            and offset == last + 1
                            and ranges
                            and ranges[-1]["end_exclusive"] == offset
                        ):
                            ranges[-1]["end_exclusive"] = offset + 1
                        elif len(ranges) < 64:
                            ranges.append({"offset": offset, "end_exclusive": offset + 1})
                        last = offset
            position += max(len(a), len(b))
    metadata = pe_metadata(expected)
    for item in ranges:
        item["regions"] = [
            region["name"]
            for region in metadata.get("regions", [])
            if item["offset"] < region["offset"] + region["size_bytes"]
            and item["end_exclusive"] > region["offset"]
        ]
    if hex_context:
        with expected.open("rb") as left, actual.open("rb") as right:
            for item in ranges[:8]:
                start = max(0, item["offset"] - 16)
                length = min(item["end_exclusive"] - start + 16, 64)
                left.seek(start)
                right.seek(start)
                item["context_offset"] = start
                item["before_hex"] = left.read(length).hex()
                item["after_hex"] = right.read(length).hex()
    return {
        "expected_sha256": digest(expected),
        "actual_sha256": digest(actual),
        "expected_size_bytes": expected.stat().st_size,
        "actual_size_bytes": actual.stat().st_size,
        "different_bytes": count,
        "changed_ranges": ranges,
        "ranges_truncated": sum(r["end_exclusive"] - r["offset"] for r in ranges) < count,
        "expected_pe": metadata,
        "actual_pe": pe_metadata(actual),
    }


def classify_infrastructure(paths, root, nsis_script):
    """Closed, source-backed rules for pinned Tauri/NSIS; arbitrary extras fail."""
    text = Path(nsis_script).read_text(encoding="utf-8-sig") if nsis_script else ""
    defines = dict(re.findall(r'^!define (\w+) "([^"\r\n]*)"', text, re.M))
    additional = Path(defines.get("ADDITIONALPLUGINSPATH", ""))
    toolset = additional.parent.parent.parent
    rules = {
        "$PLUGINSDIR/StartMenu.dll": (toolset / "Plugins/x86-unicode/StartMenu.dll", "MUI_PAGE_STARTMENU"),
        "$PLUGINSDIR/System.dll": (toolset / "Plugins/x86-unicode/System.dll", "System::"),
        "$PLUGINSDIR/nsDialogs.dll": (toolset / "Plugins/x86-unicode/nsDialogs.dll", "nsDialogs::"),
        "$PLUGINSDIR/nsis_tauri_utils.dll": (additional / "nsis_tauri_utils.dll", "nsis_tauri_utils::"),
        # NSIS 3.13 MUI2 Pages/Welcome.nsh renames the default win.bmp at extraction.
        "$PLUGINSDIR/modern-wizard.bmp": (
            toolset / "Contrib/Graphics/Wizard/win.bmp",
            "!include MUI2.nsh",
        ),
        "$TEMP/MicrosoftEdgeWebview2Setup.exe": (
            Path(defines.get("WEBVIEW2BOOTSTRAPPERPATH", "")),
            'File "/oname=$TEMP\\MicrosoftEdgeWebview2Setup.exe"',
        ),
    }
    classified, rejected = [], []
    for path in paths:
        actual = root / path
        if path == "uninstall.exe" and 'WriteUninstaller "$INSTDIR\\uninstall.exe"' in text:
            if machine(actual) in {0x14C, 0x8664}:
                classified.append(
                    {"path": path, "evidence": "generated_WriteUninstaller", "sha256": digest(actual)}
                )
                continue
        rule = rules.get(path)
        if rule and rule[1] in text and rule[0].is_file() and digest(rule[0]) == digest(actual):
            classified.append(
                {
                    "path": path,
                    "evidence": "generated_script_and_tool_source_sha256",
                    "sha256": digest(actual),
                }
            )
        else:
            rejected.append(path)
    return {"files": classified, "unclassified_files": rejected}


def verify_installed(report, installed, native, compiled_native, nsis_script, installer):
    """Actual NSIS installation must match every build-owned byte, without transformations."""
    installed, native = Path(installed), Path(native)
    if report["status"] not in {"PASS", "INSTALL_VERIFICATION_REQUIRED"}:
        raise ValueError("archive_gate_not_satisfied")
    if digest(installer) != report["installer_sha256"] or digest(native) != report["native_sha256"]:
        raise ValueError("build_input_changed")
    actual = inventory(installed)
    expected = {item["path"]: item["sha256"] for item in report["expected_files"]}
    comparison = compare_payload(expected, actual)
    # Installed application layout is exact: no arbitrary nested alias to an expected path.
    comparison["missing_files"] = sorted(set(comparison["missing_files"]) | (set(expected) - set(actual)))
    infrastructure = classify_infrastructure(comparison["unexpected_files"], installed, nsis_script)
    comparison["non_application_files"] = comparison["unexpected_files"]
    comparison["unexpected_files"] = infrastructure["unclassified_files"]
    report["installed_payload"] = {
        "comparison": comparison,
        "infrastructure": infrastructure,
        "files": file_records(actual, installed, role="installed"),
    }
    if (installed / native.name).is_file():
        report["installed_native_comparison"] = binary_comparison(
            native, installed / native.name, hex_context=True
        )
    if compiled_native is None:
        raise ValueError("compiled_native_snapshot_required")
    report["compiled_to_postbundle"] = binary_comparison(compiled_native, native, hex_context=True)
    if (
        any(comparison[k] for k in ["missing_files", "hash_mismatches", "ambiguous_paths"])
        or infrastructure["unclassified_files"]
    ):
        raise ValueError("installed_payload_mismatch")
    if report["compiled_to_postbundle"]["different_bytes"]:
        raise ValueError("native_changed_during_bundling")
    if report.get("nsis_file_input_comparison", {}).get("different_bytes", 0):
        raise ValueError("nsis_input_differs_from_compiled")
    report["native_integrity_conclusion"] = (
        "archive_extraction_differs_but_installed_bytes_equal_compiled_build"
        if report.get("archive_payload_status") == "NATIVE_HASH_MISMATCH"
        else "archive_and_installed_bytes_equal_compiled_build"
    )
    report["status"] = "PASS"
    report["installed_payload_status"] = "PASS"
    report["payload_hash_comparison"] = "PASS_INSTALLED_BYTES"
    report["reason"] = None
    return report


def generated_nsis_metadata(path):
    if path is None or not Path(path).is_file():
        return {"available": False}
    text = Path(path).read_text(encoding="utf-8-sig")
    # Record destinations and source basenames, never absolute CI checkout/user directories.
    directives = []
    for line in text.splitlines():
        destination = re.search(r'"/oname=([^"\r\n]+)"', line)
        if line.strip().lower().startswith("file ") and destination:
            sources = re.findall(r'"([^"\r\n]+)"', line)
            directives.append(
                {"destination": destination[1], "source_basename": PureWindowsPath(sources[-1]).name}
            )
    return {"available": True, "sha256": digest(path), "file_directives": directives}


def verify(
    frozen,
    native,
    installer,
    seven_zip,
    *,
    nsis_script=None,
    frozen_original=None,
    compiled_native=None,
    native_input=None,
):
    report = {
        "schema": 1,
        "status": "FAIL",
        "reason": "bundle_inspection_failed",
        "expected_files": [],
        "actual_files": [],
        "missing_files": [],
        "unexpected_files": [],
        "hash_mismatches": [],
        "path_normalization_mismatches": [],
        "ambiguous_paths": [],
        "native_gui_tested": False,
        "provider_mail_tested": False,
    }
    try:
        return _verify(
            frozen,
            native,
            installer,
            seven_zip,
            report,
            nsis_script,
            frozen_original,
            compiled_native,
            native_input,
        )
    except Exception as error:
        # Exception text can contain paths or arbitrary tool output. Use codes only.
        safe_codes = {
            "pe_dos_signature_missing",
            "pe_signature_missing",
            "native_and_sidecar_must_be_amd64",
            "invalid_nsis_architecture",
            "symlink_in_bundle",
            "private_data_file_in_bundle",
            "unexpected_certificate_in_bundle",
            "private_key_in_public_ca_file",
            "empty_bundle",
            "python_runtime_missing",
            "public_ca_bundle_missing",
            "required_frozen_modules_missing",
            "test_or_development_modules_in_frozen_runtime",
            "webview2_bootstrap_policy_changed",
            "nsis_extraction_failed",
            "pyinstaller_staging_mismatch",
            "installer_payload_mismatch",
            "webview2_bootstrapper_missing",
            "unclassified_installer_files",
            "native_changed_during_bundling",
        }
        report["reason"] = (
            str(error)
            if type(error) is ValueError and str(error) in safe_codes
            else "bundle_inspection_failed"
        )
        report["error_type"] = type(error).__name__
        raise BundleVerificationError(report["reason"], report) from error


def _verify(
    frozen, native, installer, seven_zip, report, nsis_script, frozen_original, compiled_native, native_input
):
    frozen, native, installer = map(Path, (frozen, native, installer))
    report["nsis_script"] = generated_nsis_metadata(nsis_script)
    if compiled_native is not None:
        report["compiled_to_postbundle"] = binary_comparison(compiled_native, native, hex_context=True)
        if report["compiled_to_postbundle"]["different_bytes"]:
            raise ValueError("native_changed_during_bundling")
    if native_input is not None:
        report["nsis_file_input_comparison"] = binary_comparison(
            compiled_native or native, native_input, hex_context=True
        )
    report["native_sha256"] = digest(native)
    report["sidecar_sha256"] = digest(frozen / "mail-core.exe")
    report["installer_sha256"] = digest(installer)
    if machine(frozen / "mail-core.exe") != 0x8664 or machine(native) != 0x8664:
        raise ValueError("native_and_sidecar_must_be_amd64")
    # NSIS itself commonly uses an x86 bootstrapper; its embedded payload is x64.
    if machine(installer) not in {0x14C, 0x8664}:
        raise ValueError("invalid_nsis_architecture")
    expected_internal = inventory(frozen / "_internal")
    expected = {"_internal/" + path: sha for path, sha in expected_internal.items()}
    expected[native.name] = report["native_sha256"]
    expected["mail-core.exe"] = report["sidecar_sha256"]
    report["expected_files"] = file_records(expected_internal, frozen / "_internal", "_internal/")
    report["expected_files"] += [
        {
            "path": native.name,
            "sha256": report["native_sha256"],
            "size_bytes": native.stat().st_size,
            "role": "native",
        },
        {
            "path": "mail-core.exe",
            "sha256": report["sidecar_sha256"],
            "size_bytes": (frozen / "mail-core.exe").stat().st_size,
            "role": "sidecar",
        },
    ]
    if frozen_original is not None:
        original = Path(frozen_original)
        original_files = inventory(original)
        staged_files = inventory(frozen)
        report["pyinstaller_original_files"] = file_records(
            original_files, original, role="pyinstaller_source"
        )
        report["staging_comparison"] = compare_payload(original_files, staged_files)
        if any(
            report["staging_comparison"][key]
            for key in ["missing_files", "hash_mismatches", "ambiguous_paths"]
        ):
            raise ValueError("pyinstaller_staging_mismatch")
    report["external_bin_variants"] = []
    for role, source in [
        ("target_suffixed", frozen / "mail-core-x86_64-pc-windows-msvc.exe"),
        ("release_copy", native.parent / "mail-core.exe"),
    ]:
        if source.is_file():
            report["external_bin_variants"].append(
                {"role": role, "sha256": digest(source), "size_bytes": source.stat().st_size}
            )
    if "python312.dll" not in {Path(p).name.lower() for p in expected_internal}:
        raise ValueError("python_runtime_missing")
    if not any(p.lower().endswith("certifi/cacert.pem") for p in expected_internal):
        raise ValueError("public_ca_bundle_missing")
    inspect_frozen_modules(frozen / "mail-core.exe")
    config = json.loads(
        (Path(__file__).resolve().parents[2] / "desktop/tauri.conf.json").read_text(encoding="utf-8")
    )
    if config["bundle"]["windows"]["webviewInstallMode"] != {"type": "embedBootstrapper", "silent": False}:
        raise ValueError("webview2_bootstrap_policy_changed")
    report["resource_configuration"] = {
        "externalBin": config["bundle"].get("externalBin"),
        "resources": config["bundle"].get("resources"),
    }
    with tempfile.TemporaryDirectory(prefix="email-messenger-nsis-inspect-") as directory:
        listing = subprocess.run(
            [str(seven_zip), "l", "-slt", "-sccUTF-8", str(installer.resolve())],
            capture_output=True,
            timeout=120,
        )
        listing_text = listing.stdout.decode("utf-8", errors="replace")
        version = re.search(r"7-Zip(?:\s+\([^)]*\))?\s+(\d+(?:\.\d+)+)", listing_text)
        report["seven_zip"] = {
            "version": version[1] if version else "unknown",
            "listing_exit_code": listing.returncode,
            "archive_files": archive_listing(listing_text),
        }
        result = subprocess.run(
            [str(seven_zip), "x", "-y", "-o" + directory, str(installer.resolve())],
            capture_output=True,
            timeout=120,
        )
        report["seven_zip"]["extraction_exit_code"] = result.returncode
        if result.returncode != 0:
            raise ValueError("nsis_extraction_failed")
        extracted = inventory(Path(directory), allow_empty=True)
        report["actual_files"] = file_records(extracted, Path(directory), role="installer_entry")
        report.update(compare_payload(expected, extracted))
        report["non_application_files"] = report["unexpected_files"]
        report["installer_infrastructure"] = classify_infrastructure(
            report["non_application_files"], Path(directory), nsis_script
        )
        report["unexpected_files"] = report["installer_infrastructure"]["unclassified_files"]
        infrastructure_paths = {item["path"] for item in report["installer_infrastructure"]["files"]}
        for item in report["actual_files"]:
            item["role"] = (
                "installer_infrastructure" if item["path"] in infrastructure_paths else "application_payload"
            )
        native_matches = [key for key in extracted if key == native.name]
        if len(native_matches) == 1:
            report["archive_native_comparison"] = binary_comparison(
                native, Path(directory) / native.name, hex_context=True
            )
        if report["installer_infrastructure"]["unclassified_files"]:
            raise ValueError("unclassified_installer_files")
        native_only_mismatch = (
            not report["missing_files"]
            and not report["ambiguous_paths"]
            and len(report["hash_mismatches"]) == 1
            and report["hash_mismatches"][0]["expected_path"] == native.name
            and compiled_native is not None
        )
        if (
            report["missing_files"] or report["hash_mismatches"] or report["ambiguous_paths"]
        ) and not native_only_mismatch:
            raise ValueError("installer_payload_mismatch")
        if not any("webview" in Path(p).name.lower() and p.lower().endswith(".exe") for p in extracted):
            raise ValueError("webview2_bootstrapper_missing")
    report.update(
        {
            "schema": 1,
            "status": "INSTALL_VERIFICATION_REQUIRED" if native_only_mismatch else "PASS",
            "archive_payload_status": "NATIVE_HASH_MISMATCH" if native_only_mismatch else "PASS",
            "payload_architecture": "x64",
            "native_sha256": digest(native),
            "sidecar_sha256": digest(frozen / "mail-core.exe"),
            "installer_sha256": digest(installer),
            "frozen_dependency_count": len(expected_internal),
            "private_file_inventory": "PASS",
            "payload_hash_comparison": "REQUIRES_INSTALLED_SHA256" if native_only_mismatch else "PASS",
            "webview2": "embedded_bootstrapper_not_offline_runtime",
            "native_gui_tested": False,
            "provider_mail_tested": False,
            "reason": None,
        }
    )
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ["frozen", "native", "installer", "seven-zip", "report"]:
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--nsis-script")
    parser.add_argument("--frozen-original")
    parser.add_argument("--compiled-native")
    parser.add_argument("--installed")
    parser.add_argument("--native-input")
    args = parser.parse_args()
    report = {"schema": 1, "status": "FAIL", "reason": "bundle_inspection_failed"}
    try:
        if args.installed:
            report = json.loads(Path(args.report).read_text(encoding="utf-8-sig"))
            report = verify_installed(
                report, args.installed, args.native, args.compiled_native, args.nsis_script, args.installer
            )
        else:
            report = verify(
                args.frozen,
                args.native,
                args.installer,
                args.seven_zip,
                nsis_script=args.nsis_script,
                frozen_original=args.frozen_original,
                compiled_native=args.compiled_native,
                native_input=args.native_input,
            )
    except BundleVerificationError as error:
        report = error.report
        raise
    except Exception:
        report["status"] = "FAIL"
        report["reason"] = "installed_verification_failed"
        raise
    finally:
        destination = Path(args.report)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(report, indent=2, ensure_ascii=True) + "\n", encoding="utf-8")
        summary = {
            key: report[key]
            for key in [
                "status",
                "reason",
                "missing_files",
                "unexpected_files",
                "hash_mismatches",
                "path_normalization_mismatches",
                "ambiguous_paths",
                "staging_comparison",
            ]
            if key in report
        }
        summary["expected_file_count"] = len(report.get("expected_files", []))
        summary["actual_file_count"] = len(report.get("actual_files", []))
        print(json.dumps(summary, ensure_ascii=True), flush=True)
    if report["status"] == "INSTALL_VERIFICATION_REQUIRED":
        raise SystemExit(3)
    print("NSIS payload/x64/runtime/private-file inventory: PASS")

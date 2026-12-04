"""Build/verify a TEST-only ZIP from build-owned files; no installer or mail operations."""

import argparse
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import stat
import sys
import zipfile

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.desktop import verify_bundle as bundle  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
NAME = "EmailMessenger-Windows-Portable-TEST"
MAX_FILE = 128 * 1024 * 1024
MAX_TOTAL = 512 * 1024 * 1024


def safe_path(name):
    path = PurePosixPath(name)
    if (
        not name
        or path.is_absolute()
        or "\\" in name
        or ":" in name
        or any(p in {"", ".", ".."} or p.endswith((".", " ")) for p in name.split("/"))
        or any(re.fullmatch(r"CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9]", p.split(".")[0], re.I) for p in path.parts)
    ):
        raise ValueError("unsafe_portable_path")
    return path


def runtime_checks(root):
    files = bundle.inventory(root)
    if (
        "mail-core.exe" not in files
        or "_internal/python312.dll" not in files
        or "_internal/certifi/cacert.pem" not in files
    ):
        raise ValueError("portable_runtime_missing")
    for name in files:
        if Path(name).suffix.lower() in {".exe", ".dll", ".pyd"} and bundle.machine(root / name) != 0x8664:
            raise ValueError("portable_runtime_not_amd64")
    bundle.inspect_frozen_modules(root / "mail-core.exe")
    return files


def verify(artifact, destination, commit=None):
    artifact, destination = Path(artifact), Path(destination)
    manifest = json.loads((artifact / "payload-manifest.json").read_text(encoding="utf-8"))
    if (
        manifest.get("schema") != 1
        or manifest.get("kind") != NAME
        or not re.fullmatch("[0-9a-f]{40}", manifest.get("commit", ""))
    ):
        raise ValueError("invalid_portable_manifest")
    if commit is not None and manifest["commit"] != commit:
        raise ValueError("portable_commit_mismatch")
    archive = artifact / (NAME + ".zip")
    if archive.stat().st_size > MAX_TOTAL:
        raise ValueError("portable_archive_bound")
    if bundle.digest(archive) != manifest["zip_sha256"]:
        raise ValueError("portable_zip_hash_mismatch")
    records = manifest["files"]
    if not records or len(records) > 5000:
        raise ValueError("portable_inventory_bound")
    expected, folded, total = {}, set(), 0
    for record in records:
        path = str(safe_path(record["path"]))
        if path.casefold() in folded or not re.fullmatch("[0-9a-f]{64}", record["sha256"]):
            raise ValueError("portable_duplicate_or_invalid_hash")
        size = record["size_bytes"]
        if not isinstance(size, int) or not 0 <= size <= MAX_FILE:
            raise ValueError("portable_file_bound")
        total += size
        expected[NAME + "/" + path] = record
        folded.add(path.casefold())
    if not {NAME + "/email-messenger-desktop.exe", NAME + "/mail-core.exe"} <= expected.keys():
        raise ValueError("portable_entrypoints_missing")
    if total > MAX_TOTAL:
        raise ValueError("portable_total_bound")
    if destination.exists():
        raise ValueError("portable_destination_must_be_new")
    with zipfile.ZipFile(archive) as source:
        entries = source.infolist()
        if len(entries) != len(expected) or {i.filename for i in entries} != set(expected):
            raise ValueError("portable_zip_inventory_mismatch")
        for entry in entries:
            safe_path(entry.filename)
            if (
                stat.S_ISLNK(entry.external_attr >> 16)
                or entry.file_size != expected[entry.filename]["size_bytes"]
            ):
                raise ValueError("portable_entry_invalid")
        destination.mkdir(parents=True)
        for entry in entries:
            target = destination / entry.filename
            target.parent.mkdir(parents=True, exist_ok=True)
            sha, size = hashlib.sha256(), 0
            with source.open(entry) as incoming, target.open("xb") as outgoing:
                while chunk := incoming.read(65536):
                    size += len(chunk)
                    if size > expected[entry.filename]["size_bytes"]:
                        raise ValueError("portable_decompression_bound")
                    sha.update(chunk)
                    outgoing.write(chunk)
            if sha.hexdigest() != expected[entry.filename]["sha256"]:
                raise ValueError("portable_file_hash_mismatch")
    payload = destination / NAME
    files = runtime_checks(payload)
    if files != {record["path"]: record["sha256"] for record in records}:
        raise ValueError("portable_extracted_inventory_mismatch")
    return manifest


def create(frozen, native, output, destination, commit):
    frozen, native, output = Path(frozen), Path(native), Path(output)
    original = runtime_checks(frozen)
    if any(path != "mail-core.exe" and not path.startswith("_internal/") for path in original):
        raise ValueError("unexpected_frozen_root_file")
    if (
        native.is_symlink()
        or native.name != "email-messenger-desktop.exe"
        or bundle.machine(native) != 0x8664
    ):
        raise ValueError("portable_native_invalid")
    if not re.fullmatch("[0-9a-f]{40}", commit):
        raise ValueError("portable_commit_invalid")
    paths = {name: frozen / name for name in original} | {native.name: native}
    records = [
        {"path": name, "sha256": bundle.digest(path), "size_bytes": path.stat().st_size}
        for name, path in sorted(paths.items())
    ]
    if (
        any(record["size_bytes"] > MAX_FILE for record in records)
        or sum(record["size_bytes"] for record in records) > MAX_TOTAL
    ):
        raise ValueError("portable_source_size_bound")
    output.mkdir(parents=True, exist_ok=True)
    archive = output / (NAME + ".zip")
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as zip_file:
        for name, path in sorted(paths.items()):
            safe_path(name)
            zip_file.write(path, NAME + "/" + name)
    manifest = {
        "schema": 1,
        "kind": NAME,
        "commit": commit,
        "files": records,
        "zip_sha256": bundle.digest(archive),
        "tauri_config_sha256": bundle.digest(ROOT / "desktop/tauri.conf.json"),
        "cargo_lock_sha256": bundle.digest(ROOT / "desktop/Cargo.lock"),
        "native_gui_tested": False,
        "credential_manager_tested": False,
        "webview2": "system_Evergreen_runtime_required",
        "production_release": False,
    }
    (output / "payload-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    (output / "SHA256SUMS.txt").write_text(f"{manifest['zip_sha256']}  {archive.name}\n", encoding="utf-8")
    (output / "README-TEST.txt").write_text(
        "Email Messenger — Windows x64 Portable TEST. Not a production release.\n"
        "Extract the inner ZIP completely, then open email-messenger-desktop.exe.\n"
        "Requires Microsoft WebView2 Evergreen Runtime: https://developer.microsoft.com/microsoft-edge/webview2/\n"
        "No separate Python, Node.js or Email Messenger VPS is required.\n"
        "Data: %LOCALAPPDATA%\\org.emailmessenger.desktop\\mail; optional saved credentials: Windows Credential Manager.\n"
        "Do not delete existing data. Use Quit and check that app/sidecar processes stop.\n"
        "GUI and OS credential storage require owner acceptance. Use only your own test mailbox.\n"
        "Send one real email only after explicit user authorization; never blindly retry an unknown send.\n"
        f"QA: https://github.com/zuxccc/kuvert-preview/blob/{commit}/DESKTOP_SETUP.md\n",
        encoding="utf-8",
    )
    return verify(output, destination, commit)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["create", "verify"])
    parser.add_argument("--artifact", required=True)
    parser.add_argument("--destination", required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--frozen")
    parser.add_argument("--native")
    parser.add_argument("--report", required=True)
    args = parser.parse_args()
    report = {"status": "FAIL", "mail_network_used": False, "native_gui_tested": False}
    try:
        if args.command == "create":
            result = create(args.frozen, args.native, args.artifact, args.destination, args.commit)
        else:
            result = verify(args.artifact, args.destination, args.commit)
            if result["tauri_config_sha256"] != bundle.digest(ROOT / "desktop/tauri.conf.json") or result[
                "cargo_lock_sha256"
            ] != bundle.digest(ROOT / "desktop/Cargo.lock"):
                raise ValueError("portable_build_configuration_mismatch")
        report.update(
            status="PAYLOAD_VERIFIED_AWAITING_SMOKE",
            file_count=len(result["files"]),
            source_commit=result["commit"],
            zip_sha256=result["zip_sha256"],
        )
    finally:
        Path(args.report).parent.mkdir(parents=True, exist_ok=True)
        Path(args.report).write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

"""Packaging-only synthetic PE/ZIP fixtures. No Windows GUI, real IdP or mail network."""

import json
from pathlib import Path
import struct
import zipfile

import pytest

from scripts.desktop import portable
from scripts.desktop.capture_native import capture


def pe(path, marker=b"synthetic-native", architecture=0x8664):
    path.parent.mkdir(parents=True, exist_ok=True)
    wire = bytearray(256)
    wire[:2] = b"MZ"
    struct.pack_into("<I", wire, 60, 128)
    wire[128:132] = b"PE\0\0"
    struct.pack_into("<H", wire, 132, architecture)
    path.write_bytes(wire + marker)


@pytest.fixture
def source(tmp_path, monkeypatch):
    frozen = tmp_path / "frozen"
    pe(frozen / "mail-core.exe")
    pe(frozen / "_internal/python312.dll")
    ca = frozen / "_internal/certifi/cacert.pem"
    ca.parent.mkdir(parents=True)
    ca.write_text("synthetic-public-ca")
    text = frozen / "_internal/Почта/runtime.dat"
    text.parent.mkdir()
    text.write_bytes(b"synthetic-unicode-file")
    native = tmp_path / "email-messenger-desktop.exe"
    pe(native)
    # PYZ parsing itself is covered by existing frozen module tests and actual Windows freeze.
    monkeypatch.setattr(portable.bundle, "inspect_frozen_modules", lambda executable: None)
    return frozen, native


def test_portable_zip_uses_original_bytes_and_unicode_paths(source, tmp_path):
    frozen, native = source
    manifest = portable.create(
        frozen, native, tmp_path / "artifact", tmp_path / "Пользователь/проверка", "a" * 40
    )
    assert not manifest["production_release"] and not manifest["native_gui_tested"]
    assert {r["path"] for r in manifest["files"]} == set(portable.bundle.inventory(frozen)) | {native.name}
    extracted = tmp_path / "Пользователь/проверка" / portable.NAME
    assert portable.bundle.digest(extracted / native.name) == portable.bundle.digest(native)
    assert portable.bundle.digest(extracted / "mail-core.exe") == portable.bundle.digest(
        frozen / "mail-core.exe"
    )
    assert (extracted / "_internal/Почта/runtime.dat").read_bytes() == b"synthetic-unicode-file"


@pytest.mark.parametrize(
    "failure",
    ["zip_hash", "file_hash", "extra", "missing", "symlink", "case_alias", "bound", "commit", "entrypoint"],
)
def test_portable_rejects_tampering_and_incomplete_or_unsafe_payload(source, tmp_path, failure):
    frozen, native = source
    artifact = tmp_path / "artifact"
    portable.create(frozen, native, artifact, tmp_path / "first-verify", "a" * 40)
    archive = artifact / (portable.NAME + ".zip")
    manifest_file = artifact / "payload-manifest.json"
    manifest = json.loads(manifest_file.read_text())
    if failure == "zip_hash":
        with archive.open("ab") as stream:
            stream.write(b"changed-archive")
    elif failure in {"file_hash", "extra", "missing", "symlink", "entrypoint"}:
        with zipfile.ZipFile(archive) as reader:
            files = [(entry, reader.read(entry)) for entry in reader.infolist()]
        with zipfile.ZipFile(archive, "w") as writer:
            for entry, content in files:
                if entry.filename.endswith(native.name):
                    if failure in {"missing", "entrypoint"}:
                        continue
                    if failure == "file_hash":
                        content = content[:-1] + bytes([content[-1] ^ 1])
                    if failure == "symlink":
                        entry.external_attr = 0o120777 << 16
                writer.writestr(entry, content)
            if failure == "extra":
                writer.writestr(portable.NAME + "/untracked.dll", b"arbitrary")
        manifest["zip_sha256"] = portable.bundle.digest(archive)
        if failure == "entrypoint":
            manifest["files"] = [r for r in manifest["files"] if r["path"] != native.name]
    elif failure == "case_alias":
        record = dict(manifest["files"][0])
        record["path"] = record["path"].upper()
        manifest["files"].append(record)
    elif failure == "bound":
        manifest["files"][0]["size_bytes"] = portable.MAX_FILE + 1
    manifest_file.write_text(json.dumps(manifest))
    with pytest.raises(ValueError):
        portable.verify(artifact, tmp_path / "untrusted", "b" * 40 if failure == "commit" else "a" * 40)


@pytest.mark.parametrize(
    "name",
    ["../secret", "/absolute", "a\\b", "C:/file", "a:stream", "CON.txt", "dir/NUL", "file.", "file ", "a//b"],
)
def test_portable_paths_reject_windows_aliases_and_traversal(name):
    with pytest.raises(ValueError):
        portable.safe_path(name)


@pytest.mark.parametrize("private", ["mail.sqlite3", "vault.key", "config.json", ".env"])
def test_portable_rejects_private_source_files(source, tmp_path, private):
    frozen, native = source
    (frozen / "_internal" / private).write_text("synthetic-private-data")
    with pytest.raises(ValueError):
        portable.create(frozen, native, tmp_path / "artifact", tmp_path / "verified", "a" * 40)


def test_portable_rejects_non_x64_native_and_existing_destination(source, tmp_path):
    frozen, native = source
    pe(native, architecture=0x14C)
    with pytest.raises(ValueError, match="native_invalid"):
        portable.create(frozen, native, tmp_path / "artifact", tmp_path / "verified", "a" * 40)
    pe(native)
    portable.create(frozen, native, tmp_path / "artifact", tmp_path / "verified", "a" * 40)
    with pytest.raises(ValueError, match="must_be_new"):
        portable.verify(tmp_path / "artifact", tmp_path / "verified", "a" * 40)


@pytest.mark.parametrize("patch", ["none", "tauri", "arbitrary"])
def test_nsis_input_capture_identifies_exact_marker_patch_without_waiving_hash_checks(tmp_path, patch):
    compiled = tmp_path / "compiled.exe"
    marker = b"__TAURI_BUNDLE_TYPE_VAR_UNK"
    pe(compiled, marker + b"tail")
    source = tmp_path / "release/email-messenger-desktop.exe"
    data = compiled.read_bytes()
    if patch == "tauri":
        data = data.replace(marker, marker[:-3] + b"NSS", 1)
    elif patch == "arbitrary":
        data = data[:-3] + b"bad"
    source.parent.mkdir()
    source.write_bytes(data)
    result = capture(source, compiled, tmp_path / "snapshot.exe", source.parent)
    comparison = result["comparison"]
    assert comparison["different_bytes"] == (0 if patch == "none" else 3)
    assert ("identified_transformation" in comparison) == (patch == "tauri")
    if patch != "none":
        assert comparison["expected_sha256"] != comparison["actual_sha256"]
        assert comparison["changed_ranges"][0]["before_hex"] != comparison["changed_ranges"][0]["after_hex"]
    if patch == "tauri":
        assert comparison["identified_transformation"]["before_ascii"] == "UNK"
        assert comparison["identified_transformation"]["after_ascii"] == "NSS"


def test_nsis_input_capture_refuses_foreign_file(tmp_path):
    compiled = tmp_path / "compiled.exe"
    pe(compiled)
    with pytest.raises(ValueError, match="build_boundary"):
        capture(compiled, compiled, tmp_path / "snapshot.exe", tmp_path / "release")


def test_portable_upload_is_before_nsis_and_installer_upload_stays_success_only():
    text = (Path(__file__).resolve().parents[1] / ".github/workflows/desktop-windows.yml").read_text()
    assert (
        text.index("name: EmailMessenger-Windows-Portable-TEST")
        < text.index("-Phase Package")
        < text.index("name: Upload verified installer")
    )
    assert "continue-on-error" not in text
    assert "name: Desktop Windows x64" in text

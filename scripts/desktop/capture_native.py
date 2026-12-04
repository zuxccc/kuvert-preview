"""Compile-time NSIS input snapshot; not included in the installed application."""

import argparse
import json
import mmap
from pathlib import Path
import shutil
import sys

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from scripts.desktop.verify_bundle import binary_comparison, machine  # noqa: E402


def capture(source, compiled, snapshot, allowed_root):
    source, compiled, snapshot = Path(source).resolve(), Path(compiled), Path(snapshot)
    if (
        not source.is_relative_to(Path(allowed_root).resolve())
        or source.name != "email-messenger-desktop.exe"
        or machine(source) != 0x8664
    ):
        raise ValueError("nsis_main_source_outside_build_boundary")
    snapshot.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, snapshot)
    comparison = binary_comparison(compiled, snapshot, hex_context=True)
    marker = b"__TAURI_BUNDLE_TYPE_VAR_UNK"
    with compiled.open("rb") as original, snapshot.open("rb") as bundled:
        with mmap.mmap(original.fileno(), 0, access=mmap.ACCESS_READ) as data:
            offset = data.find(marker)
        if offset >= 0:
            start = max(0, offset - 16)
            original.seek(start)
            bundled.seek(start)
            comparison["bundle_type_marker"] = {
                "offset": offset,
                "context_offset": start,
                "before_hex": original.read(len(marker) + 32).hex(),
                "after_hex": bundled.read(len(marker) + 32).hex(),
            }
            bundled.seek(offset)
            actual = bundled.read(len(marker))
            suffix_offset = offset + len(marker) - 3
            if (
                actual == marker[:-3] + b"NSS"
                and comparison["different_bytes"] == 3
                and comparison["expected_size_bytes"] == comparison["actual_size_bytes"]
            ):
                comparison["identified_transformation"] = {
                    "mechanism": "tauri_2_12_6_bundle_type_marker",
                    "marker_offset": offset,
                    "changed_offset": suffix_offset,
                    "before_ascii": "UNK",
                    "after_ascii": "NSS",
                }
    return {
        "schema": 1,
        "source_relative_path": source.relative_to(Path(allowed_root).resolve()).as_posix(),
        "directive": 'File "${MAINBINARYSRCPATH}"',
        "comparison": comparison,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ["source", "compiled", "snapshot", "allowed-root", "report"]:
        parser.add_argument("--" + name, required=True)
    args = parser.parse_args()
    result = capture(args.source, args.compiled, args.snapshot, args.allowed_root)
    Path(args.report).parent.mkdir(parents=True, exist_ok=True)
    Path(args.report).write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")

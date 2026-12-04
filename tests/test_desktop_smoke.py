"""Smoke harness lifecycle regression; real socket-free source sidecars, synthetic SQLite."""

import importlib.util
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import types

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("desktop_smoke", ROOT / "scripts/desktop/smoke.py")
smoke = importlib.util.module_from_spec(spec)
spec.loader.exec_module(smoke)


@pytest.fixture
def source_sidecars(monkeypatch):
    original_popen = subprocess.Popen
    original_connect = sqlite3.connect
    original_rmtree = smoke.shutil.rmtree
    children, connections, removals = [], [], []

    def popen(command, **kwargs):
        child = original_popen(
            [sys.executable, "-m", "scripts.desktop.synthetic_smoke_entry"], cwd=ROOT, **kwargs
        )
        children.append(child)
        return child

    class Connection(sqlite3.Connection):
        closed_explicitly = False

        def close(self):
            super().close()
            self.closed_explicitly = True

    def connect(*args, **kwargs):
        db = original_connect(*args, factory=Connection, **kwargs)
        connections.append(db)  # retain references: garbage collection cannot hide a leaked handle
        return db

    def remove(path, *args, **kwargs):
        if Path(path).name.startswith("email-messenger-desktop-"):
            assert all(child.poll() is not None for child in children), "cleanup preceded process shutdown"
            assert all(db.closed_explicitly for db in connections), "cleanup preceded SQLite.close"
            removals.append(Path(path))
        return original_rmtree(path, *args, **kwargs)

    monkeypatch.setattr(smoke.subprocess, "Popen", popen)
    monkeypatch.setattr(smoke.sqlite3, "connect", connect)
    monkeypatch.setattr(smoke.shutil, "rmtree", remove)
    yield types.SimpleNamespace(
        children=children,
        connections=connections,
        removals=removals,
        remove=remove,
        original_rmtree=original_rmtree,
    )
    # Even a regression must not leak test processes or connections in pytest.
    for child in children:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=10)
    for db in connections:
        db.close()


def test_smoke_explicitly_closes_sqlite_and_processes_before_cleanup(source_sidecars, tmp_path):
    report = tmp_path / "report.json"
    smoke.main("synthetic-source-wrapper", report)
    value = json.loads(report.read_text())
    assert value["status"] == "PASS" and value["temporary_directory_removed"]
    assert len(source_sidecars.connections) == 2
    for db in source_sidecars.connections:
        with pytest.raises(sqlite3.ProgrammingError, match="closed"):
            db.execute("SELECT 1")
    assert len(source_sidecars.removals) == 1 and not source_sidecars.removals[0].exists()
    assert [p["returncode"] for p in value["processes"]] == [1, 0, 1, 0]
    assert all(not p["reader_alive"] and not p["forced_termination"] for p in value["processes"])
    passed = {check["check"] for check in value["checks"] if check["status"] == "PASS"}
    assert {
        "concurrent_workspace_owner_rejected",
        "sqlite_handles_released",
        "temporary_directory_cleanup",
    } <= passed


class InjectedFailure(Exception):
    pass


def inject_primary_failure(monkeypatch):
    original = smoke.Sidecar.request

    def request(self, path, **kwargs):
        if path == "/session":
            raise InjectedFailure("synthetic-original-failure")
        return original(self, path, **kwargs)

    monkeypatch.setattr(smoke.Sidecar, "request", request)


def test_assertion_failure_stops_live_sidecar_before_removing_sqlite(source_sidecars, monkeypatch, tmp_path):
    inject_primary_failure(monkeypatch)
    report = tmp_path / "failed.json"
    with pytest.raises(InjectedFailure, match="synthetic-original-failure"):
        smoke.main("synthetic-source-wrapper", report)
    value = json.loads(report.read_text())
    assert value["status"] == "FAIL" and value["temporary_directory_removed"]
    assert value["failures"][0]["phase"] == "private_handshake_empty_runtime_path"
    assert len(source_sidecars.removals) == 1 and len(source_sidecars.children) == 2
    assert all(child.poll() is not None for child in source_sidecars.children)
    assert all(not p["reader_alive"] for p in value["processes"])


def test_cleanup_error_does_not_hide_original_failure(source_sidecars, monkeypatch, tmp_path):
    inject_primary_failure(monkeypatch)
    retained = []

    def denied(path):
        # Model Windows' denial after independently verifying shutdown order.
        assert all(child.poll() is not None for child in source_sidecars.children)
        retained.append(Path(path))
        error = PermissionError(13, "synthetic-sharing-violation")
        error.winerror = 32
        raise error

    monkeypatch.setattr(smoke.shutil, "rmtree", denied)
    report = tmp_path / "double-failure.json"
    try:
        with pytest.raises(ExceptionGroup) as caught:
            smoke.main("synthetic-source-wrapper", report)
        assert isinstance(caught.value.exceptions[0], InjectedFailure)
        assert isinstance(caught.value.exceptions[1], PermissionError)
        value = json.loads(report.read_text())
        assert value["status"] == "FAIL" and not value["temporary_directory_removed"]
        assert [f["phase"] for f in value["failures"]] == [
            "private_handshake_empty_runtime_path",
            "temporary_directory_cleanup",
        ]
        assert value["failures"][1]["winerror"] == 32
        assert retained[0].exists()
    finally:
        for directory in retained:
            source_sidecars.original_rmtree(directory)


def test_forced_shutdown_releases_pipes_but_never_passes():
    class Process:
        pid = 12345
        returncode = None
        stdin = io.StringIO()
        stdout = io.StringIO()

        def wait(self, timeout):
            if timeout == 25:
                raise subprocess.TimeoutExpired("synthetic-sidecar", timeout)
            return self.returncode

        def poll(self):
            return self.returncode

        def kill(self):
            self.returncode = -9

    child = smoke.Sidecar.__new__(smoke.Sidecar)
    child.process = Process()
    child.forced_termination = False
    child.reader = types.SimpleNamespace(join=lambda timeout: None, is_alive=lambda: False)
    with pytest.raises(ExceptionGroup) as caught:
        child.close()
    assert isinstance(caught.value.exceptions[0], subprocess.TimeoutExpired)
    assert child.forced_termination and child.process.poll() == -9
    assert child.process.stdin.closed and child.process.stdout.closed

"""Frozen executable acceptance over inherited pipes; standard library, no mail/network."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import queue
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading


class Sidecar:
    def __init__(self, binary):
        self.generation = None
        self.forced_termination = False
        self.process = subprocess.Popen(
            [str(Path(binary).resolve())],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            env={**os.environ, "PATH": "", "PYTHONPATH": "", "PYTHONHOME": ""},
        )
        self.lines = queue.Queue()

        def read():
            try:
                for line in self.process.stdout:
                    self.lines.put(line)
            finally:
                self.lines.put(None)

        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()

    def receive(self):
        raw = self.lines.get(timeout=20)
        if raw is None:
            raise RuntimeError("sidecar_response_missing")
        return json.loads(raw)

    def write(self, value):
        self.process.stdin.write(json.dumps(value) + "\n")
        self.process.stdin.flush()

    def admit(self, root, *, valid=True):
        nonce = secrets.token_hex(32) if valid else "invalid"
        self.write({"data_dir": str(root), "nonce": nonce})
        reply = self.receive()
        if valid:
            assert reply.get("ready") is True and reply.get("nonce") == nonce
            assert reply.get("protocol") == 1
            self.write({"id": 1, "path": "/identity/status"})
            status = self.receive()
            assert status["status"] == 200 and status["body"]["mode"] == "local"
            assert status["body"]["workspace_ready"] is True
            self.generation = status["body"]["workspace_generation"]
            assert type(self.generation) is int
        else:
            assert reply.get("ready") is False
        return reply

    def request(self, path, **kwargs):
        frame = {"id": 1, "path": path, **kwargs}
        if self.generation is not None:
            frame.setdefault("workspace_generation", self.generation)
        self.write(frame)
        return self.receive()

    def close(self, expected=0):
        errors = []
        try:
            if self.process.stdin and not self.process.stdin.closed:
                self.process.stdin.close()  # EOF requests graceful shutdown before wait
        except BaseException as error:
            errors.append(error)
        try:
            code = self.process.wait(timeout=25)
            if expected is not None and code != expected:
                raise RuntimeError(f"sidecar_unexpected_exit_{code}")
        except BaseException as error:
            errors.append(error)
        finally:
            if self.process.poll() is None:
                self.forced_termination = True
                try:
                    self.process.kill()
                    self.process.wait(timeout=10)
                except BaseException as error:
                    errors.append(error)
            self.reader.join(timeout=2)
            if self.reader.is_alive():
                errors.append(RuntimeError("sidecar_stdout_reader_not_stopped"))
            elif not self.process.stdout.closed:
                self.process.stdout.close()
        # A timeout/forced kill remains a failure, even if it released the file.
        if errors:
            raise BaseExceptionGroup("Sidecar shutdown failed", errors)

    def diagnostics(self):
        return {
            "pid": self.process.pid,
            "returncode": self.process.poll(),
            "reader_alive": self.reader.is_alive(),
            "forced_termination": self.forced_termination,
        }


def main(binary, report=None):
    results = []
    phase = "startup"
    children = []
    errors = []
    failures = []
    directory = None
    removed = False

    def start():
        child = Sidecar(binary)
        children.append(child)
        return child

    def passed(name):
        results.append({"check": name, "status": "PASS"})

    def failed(name, error):
        error.add_note("Smoke phase: " + name)
        errors.append(error)
        failures.append(
            {
                "phase": name,
                "exception": type(error).__name__,
                "errno": getattr(error, "errno", None),
                "winerror": getattr(error, "winerror", None),
            }
        )
        results.append({"check": name, "status": "FAIL"})

    try:
        directory = Path(tempfile.mkdtemp(prefix="email-messenger-desktop-"))
        root = directory / "Пользователь" / "mail"
        phase = "bootstrap_without_valid_admission"
        invalid = start()
        invalid.admit(root, valid=False)
        invalid.close(expected=1)
        assert not root.exists()
        passed(phase)

        phase = "private_handshake_empty_runtime_path"
        first = start()
        first.admit(root)
        session = first.request("/session")
        assert session["status"] == 200 and session["body"]["local_sent_consent"]
        assert not {"token", "access_token", "refresh_token", "password"} & session["body"].keys()
        passed(phase)

        phase = "foreign_routes_and_headers_rejected"
        for path in ["/auth/login", "/../session", "https://foreign.invalid", "/accounts/%2e%2e"]:
            assert first.request(path)["status"] == 403
        assert first.request("/accounts", headers={"Authorization": "forged"})["status"] == 400
        assert first.request("/accounts", method="CONNECT")["status"] == 403
        assert first.request("/accounts")["body"]["accounts"] == []
        passed(phase)

        phase = "concurrent_workspace_owner_rejected"
        second = start()
        second.write({"data_dir": str(root), "nonce": secrets.token_hex(32)})
        assert second.receive().get("ready") is False
        second.close(expected=1)
        assert first.request("/health")["status"] == 200
        passed(phase)

        phase = "eof_releases_process_and_lock"
        first.close()
        assert first.process.poll() == 0
        passed(phase)

        phase = "unicode_workspace_restart_preserves_sqlite"
        database = root / "mail.sqlite3"
        # Connection.__exit__ commits/rolls back; it does NOT close the handle.
        with closing(sqlite3.connect(database)) as db:
            with db:
                db.execute("CREATE TABLE ci_retention (value TEXT NOT NULL)")
                db.execute("INSERT INTO ci_retention VALUES ('synthetic-retained')")
        restarted = start()
        restarted.admit(root)
        assert restarted.request("/accounts")["body"]["accounts"] == []
        restarted.close()
        with closing(sqlite3.connect(database)) as db:
            assert db.execute("SELECT value FROM ci_retention").fetchone()[0] == "synthetic-retained"
        passed(phase)

        phase = "all_owned_processes_terminated"
        assert all(child.process.poll() is not None for child in children)
        passed(phase)
        phase = "sqlite_handles_released"
        # On Windows rename/delete fails while another connection holds this file.
        released = database.with_name("mail.closed.sqlite3")
        database.rename(released)
        released.rename(database)
        passed(phase)
    except BaseException as error:
        failed(phase, error)
    finally:
        # Shutdown is INSIDE the lifetime of the directory, including assertion failures.
        # Continue through all children if one close fails; preserve every failure.
        for child in children:
            try:
                child.close(expected=None)
            except BaseException as error:
                failed("final_shutdown", error)
        terminated = all(
            child.process.poll() is not None and not child.reader.is_alive() for child in children
        )
        if directory is not None:
            if not terminated:
                failed(
                    "temporary_directory_cleanup",
                    RuntimeError("owned_processes_not_stopped_directory_retained"),
                )
            else:
                try:
                    # No ignore_errors or retry: handles must be closed deterministically.
                    shutil.rmtree(directory)
                    removed = True
                    passed("temporary_directory_cleanup")
                except BaseException as error:
                    failed("temporary_directory_cleanup", error)
        if report:
            try:
                destination = Path(report)
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text(
                    json.dumps(
                        {
                            "schema": 1,
                            "platform": os.name,
                            "status": "FAIL" if errors else "PASS",
                            "mail_network_used": False,
                            "checks": results,
                            "failures": failures,
                            "processes": [child.diagnostics() for child in children],
                            "temporary_directory_name": directory.name if directory else None,
                            "temporary_directory_removed": removed,
                        },
                        indent=2,
                    )
                    + "\n",
                    encoding="utf-8",
                )
            except BaseException as error:
                failed("report_write", error)
    if errors:
        for failure in failures:
            print("Frozen sidecar FAIL: " + json.dumps(failure), file=sys.stderr)
        if len(errors) == 1:
            raise errors[0]
        raise BaseExceptionGroup("Frozen sidecar failure(s); primary error precedes cleanup errors", errors)
    print(f"Frozen sidecar: {len(results)} PASS (private IPC; no mail operations)")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("binary")
    parser.add_argument("--report")
    parser.add_argument("--disposable-guest", action="store_true",
                        help="Attest this process runs under a disposable account with an empty vault")
    args = parser.parse_args()
    hosted = os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    if not hosted and not args.disposable_guest:
        parser.error("Use a disposable guest or the synthetic smoke entrypoint. The standard sidecar opens the OS vault.")
    main(args.binary, args.report)

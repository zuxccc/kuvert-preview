"""Local operator action against identity-only control DB; no public admin endpoint."""

import argparse
import json
from pathlib import Path
import sys
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--user-id", required=True)
    args = parser.parse_args()
    user_id = str(UUID(args.user_id))
    value = json.loads(args.config.read_text())
    path = Path(value["control_dir"]) / "identity.sqlite3"
    if not path.is_file():
        raise SystemExit("Identity store does not exist; no action taken")
    from backend.auth.control import ControlStore

    store = ControlStore(path, Path(value["key_file"]).read_bytes())
    try:
        store.revoke_user(user_id)
    finally:
        store.close()
    print("Local profile session revocation completed; provider sessions are separate")


if __name__ == "__main__":
    main()

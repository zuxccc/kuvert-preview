"""Check relative Markdown file/image links. No network, no runtime/profile access."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
from urllib.parse import unquote, urlsplit

LINK = re.compile(r"\[[^\]\n]*\]\(([^\s)]+)(?:\s+[^)]*)?\)")


def check(paths: list[Path]) -> dict:
    checked, broken, external = 0, [], 0
    for path in paths:
        fenced = False
        for number, line in enumerate(path.read_text().splitlines(), 1):
            if line.lstrip().startswith(("```", "~~~")):
                fenced = not fenced
                continue
            if fenced:
                continue
            for match in LINK.finditer(line):
                url = urlsplit(match.group(1).strip("<>"))
                if url.scheme or url.netloc:
                    external += 1
                    continue
                if not url.path:
                    continue
                checked += 1
                target = path.parent / unquote(url.path)
                if not target.exists():
                    broken.append({"path": str(path), "line": number, "target": url.path})
    return {"checked_local_links": checked, "external_links_not_fetched": external, "broken": broken}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args()
    result = check(args.paths)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    raise SystemExit(bool(result["broken"]))


if __name__ == "__main__":
    main()

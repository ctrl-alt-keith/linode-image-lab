"""Emit address-free health from a private WAN2 journal, without provider I/O."""

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path

from .wan2_preview import read_document, utc


def journal_health(path: Path, now: datetime) -> str:
    try:
        record = read_document(path)
        committed = record["checkpoint"]["owned"]
        pending = record["pending"]
        if pending is not None:
            intended = pending["next_ownership_after_verified_enforcement"]["owned"]
            if any(slot is not None and now >= utc(slot["expires_at"]) for slot in (committed, intended)):
                return "held_expired"
            return "held"
        if committed is not None and now >= utc(committed["expires_at"]):
            return "expired_unwithdrawn"
        return "current"
    except (OSError, ValueError, TypeError, KeyError, RecursionError):
        return "unavailable"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("journal", type=Path)
    status = journal_health(parser.parse_args().journal, datetime.now(timezone.utc))
    print(json.dumps({"event": "wan2_journal_health", "status": status}))
    return 0 if status == "current" else 1


if __name__ == "__main__":
    raise SystemExit(main())

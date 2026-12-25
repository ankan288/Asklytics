"""Run with a private backup directory outside your source tree."""
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import argparse
import os
import sqlite3
import tempfile
import time


def snapshot(source, dest):
    source = Path(source).resolve(strict=True)
    dest = Path(dest)
    dest.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    final = dest / f"{source.name}-{stamp}.sqlite3"
    fd, temp = tempfile.mkstemp(dir=dest)
    os.close(fd)
    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as live:
            with closing(sqlite3.connect(temp)) as copy:
                live.backup(copy, pages=256)
                if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise RuntimeError("Backup failed integrity check")
        os.replace(temp, final)
        return final
    finally:
        Path(temp).unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("destination")
    parser.add_argument("sources", nargs="+")
    parser.add_argument("--daily", action="store_true")
    args = parser.parse_args()
    while True:
        for db in args.sources:
            print(snapshot(db, args.destination), flush=True)
        if not args.daily:
            break
        time.sleep(86400)

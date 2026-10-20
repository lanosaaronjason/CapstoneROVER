"""
tools/clean_placeholder_battery.py — remove fake battery readings
=================================================================
Before rover_config.BATTERY_MONITORED existed, the rover sent a fixed
100.0 "Battery" reading ten times a second even though no battery sensor
is wired up. Those rows are not real data. Nothing on screen uses them any
more (the dashboard only shows a battery level reported in the last few
minutes), but they still fill SensorData.

Only rows matching ALL of these are touched:
    SensorType = 'Battery'  AND  Value = '100.0'  AND  Timestamp <= CUTOFF

Usage
-----
    python tools/clean_placeholder_battery.py            # dry run: count only
    python tools/clean_placeholder_battery.py --apply    # back up, then delete

--apply first saves a full copy to database/ironscout.db.bak-<time>.
"""

from __future__ import annotations

import argparse
import datetime
import sqlite3
from pathlib import Path

DB = Path(__file__).resolve().parent.parent / "database" / "ironscout.db"

# Last placeholder reading in the database (19 Jul 2026). Anything later is
# left alone, so a real sensor that happens to read 100.0 is never removed.
CUTOFF = "2026-07-19 08:29:07"
WHERE = "SensorType='Battery' AND Value='100.0' AND Timestamp <= ?"


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[1])
    p.add_argument("--apply", action="store_true",
                   help="Actually delete (after a backup). Without it, only counts.")
    args = p.parse_args()

    if not DB.is_file():
        raise SystemExit(f"Database not found: {DB}")
    conn = sqlite3.connect(DB)
    total = conn.execute("SELECT count(*) FROM SensorData").fetchone()[0]
    match = conn.execute(f"SELECT count(*) FROM SensorData WHERE {WHERE}", (CUTOFF,)).fetchone()[0]
    print(f"Database : {DB}")
    print(f"Matching : {match} placeholder battery rows (of {total} sensor rows)")

    if not args.apply:
        print("Dry run — nothing changed. Add --apply to back up and delete.")
        conn.close()
        return 0
    if match == 0:
        print("Nothing to delete.")
        conn.close()
        return 0

    # sqlite's backup API rather than a file copy, so changes still in the
    # WAL file are included.
    backup = DB.with_name(f"{DB.name}.bak-{datetime.datetime.now():%Y%m%d_%H%M%S}")
    dst = sqlite3.connect(backup)
    conn.backup(dst)
    dst.close()
    print(f"Backup   : {backup}")

    deleted = conn.execute(f"DELETE FROM SensorData WHERE {WHERE}", (CUTOFF,)).rowcount
    conn.commit()
    left = conn.execute("SELECT count(*) FROM SensorData").fetchone()[0]
    conn.close()
    print(f"Deleted  : {deleted} rows. Sensor rows now: {left}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

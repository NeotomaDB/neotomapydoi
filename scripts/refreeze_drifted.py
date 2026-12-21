"""Clear `doi.frozen` rows whose snapshot no longer matches current data.

`doi.frozen` is write-once: `freeze_data()` is guarded by `is_frozen()` and an
`ON CONFLICT DO NOTHING`, and it warns that a frozen dataset "must be overridden
manually". This is that manual override, narrowed to the datasets that actually
need it. Deleting a row does not lose anything that cannot be regenerated --
`doi.doifreeze()` rebuilds the snapshot from live tables, and `mint_doi()`
re-freezes automatically the next time the dataset is processed.

Two guards, because this writes to production:

* Only datasets with **no DOI** are ever touched. A minted dataset's snapshot is
  the archival record of what its DOI describes and must not move.
* Only datasets whose stored snapshot genuinely differs from a freshly generated
  one, capped by `--max-delete`, so a selection bug cannot clear the table.

Run it to inspect, then re-run with `--execute` to apply:

    python scripts/refreeze_drifted.py --database 41
    python scripts/refreeze_drifted.py --database 41 --execute

Pair with `scripts/check_freeze_drift.py`, which reports drift in detail and
never writes.
"""

import argparse
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

import psycopg2.extras  # noqa: E402

from neotomadoi import neo_connect  # noqa: E402

# Both sides hashed as `jsonb` so key ordering and whitespace cannot look like
# drift: `doifreeze` returns `json`, while `frozen.download` is stored `jsonb`.
_DRIFT_QUERY = """
    SELECT f.datasetid
    FROM doi.frozen AS f
    JOIN doi.doifreeze(%(ids)s) AS df ON df.datasetid = f.datasetid
    WHERE f.datasetid = ANY(%(ids)s)
      AND md5(f.download::text) <> md5(df.record::jsonb::text)
    ORDER BY f.datasetid;
"""

# Re-states `dsdoi.doi IS NULL` rather than trusting the caller's list, so the
# guard holds even if a DOI was minted between selection and execution.
_DELETE = """
    DELETE FROM doi.frozen AS f
    USING ndb.datasets AS ds
    LEFT JOIN ndb.datasetdoi AS dsdoi ON dsdoi.datasetid = ds.datasetid
    WHERE f.datasetid = ds.datasetid
      AND f.datasetid = ANY(%(ids)s)
      AND dsdoi.doi IS NULL;
"""


def candidates(con, databaseid: int | None) -> list[int]:
    """Frozen, unminted datasets -- the only rows eligible to be cleared."""
    query = """
        SELECT DISTINCT f.datasetid
        FROM doi.frozen AS f
        LEFT JOIN ndb.datasetdoi AS dsdoi ON dsdoi.datasetid = f.datasetid
        WHERE dsdoi.doi IS NULL
    """
    params: dict = {}
    if databaseid is not None:
        query += """
          AND EXISTS (SELECT 1 FROM ndb.datasetdatabases AS dd
                      WHERE dd.datasetid = f.datasetid
                        AND dd.databaseid = %(databaseid)s)
        """
        params["databaseid"] = databaseid
    query += " ORDER BY 1;"
    with con.cursor() as cur:
        cur.execute(query, params)
        return [row[0] for row in cur.fetchall()]


def drifted(con, ids: list[int], chunk: int) -> list[int]:
    found: list[int] = []
    for start in range(0, len(ids), chunk):
        batch = ids[start : start + chunk]
        with con.cursor() as cur:
            cur.execute(_DRIFT_QUERY, {"ids": batch})
            found.extend(row[0] for row in cur.fetchall())
        print(f"  scanned {min(start + chunk, len(ids))}/{len(ids)}",
              file=sys.stderr, flush=True)
    return found


def parse_args():
    parser = argparse.ArgumentParser(
        prog="refreeze_drifted",
        description="Clear drifted doi.frozen rows so they re-freeze at mint time.",
    )
    parser.add_argument("--database", type=int, default=None,
                        help="Restrict to one constituent database id (e.g. 41).")
    parser.add_argument("--chunk", type=int, default=25,
                        help="Datasets per doifreeze() call. Default 25.")
    parser.add_argument("--max-delete", type=int, default=50,
                        help="Refuse to delete more than this many rows. Default 50.")
    parser.add_argument("--execute", action="store_true",
                        help="Actually delete. Without it the script only reports.")
    return parser.parse_args()


def main(args):
    con = neo_connect(tank=False)

    ids = candidates(con, args.database)
    scope = f"database {args.database}" if args.database else "all databases"
    print(f"Frozen but unminted in {scope}: {len(ids)}")
    if not ids:
        return 0

    print("Comparing stored snapshots against current data...")
    targets = drifted(con, ids, args.chunk)

    print("-" * 60)
    print(f"Drifted (would be cleared): {len(targets)}")
    print(f"Unchanged (left alone):     {len(ids) - len(targets)}")
    if not targets:
        print("Nothing to do.")
        return 0

    print(f"\nDataset ids:\n  {targets}")
    print("\nStatement:")
    print(_DELETE.strip().replace("%(ids)s", f"ARRAY{targets}"))

    if len(targets) > args.max_delete:
        print(f"\nREFUSING: {len(targets)} exceeds --max-delete={args.max_delete}. "
              "Re-check the selection before raising the cap.")
        return 1

    if not args.execute:
        print("\nReport only - nothing deleted. Re-run with --execute to apply.")
        return 0

    with con.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute(_DELETE, {"ids": targets})
        deleted = cur.rowcount
        if deleted != len(targets):
            con.rollback()
            print(f"\nROLLED BACK: deleted {deleted} rows, expected {len(targets)}.")
            return 1
        con.commit()
    print(f"\nDeleted {deleted} rows from doi.frozen.")

    with con.cursor() as cur:
        cur.execute("SELECT count(*) FROM doi.frozen WHERE datasetid = ANY(%(ids)s);",
                    {"ids": targets})
        left = cur.fetchone()[0]
    print(f"Remaining frozen rows for those datasets: {left} (expected 0)")
    print("They will re-freeze against current data the next time they are minted.")
    return 0


if __name__ == "__main__":
    sys.exit(main(parse_args()))

"""Report how far the stored `doi.frozen` snapshots have drifted from current data.

A dataset is frozen once: `freeze_data()` is guarded by `is_frozen()` and an
`ON CONFLICT DO NOTHING`, so whatever `doi.frozen.download` holds is what the
dataset's DOI will describe forever. A DOI minted today against a snapshot taken
months ago therefore describes the data as it stood then, not as it stands now.

This script measures that gap. It is strictly read-only: `doi.doifreeze()` is a
plain set-returning `SELECT`, and nothing here writes, mints, or calls DataCite.

    python scripts/check_freeze_drift.py --database 41

Snapshots are large (~0.5 MB of jsonb each), so the comparison is done in the
database with md5 over the normalised JSON rather than by pulling every snapshot
across the wire. `doifreeze` returns `json` while `frozen.download` is stored as
`jsonb`, so the fresh record is cast to `jsonb` to put both sides through the
same key-ordering and whitespace normalisation before hashing.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import psycopg2.extras  # noqa: E402
from deepdiff import DeepDiff  # noqa: E402

from neotomadoi import neo_connect  # noqa: E402

# Both sides are hashed as `jsonb` so that key order and whitespace cannot
# masquerade as drift. Done server-side: pulling 824 x ~0.5 MB snapshots to
# compare them in Python would move ~450 MB for a boolean answer per dataset.
_HASH_QUERY = """
    SELECT f.datasetid,
           f.recdatecreated::date       AS frozen_on,
           md5(f.download::text)        AS stored_hash,
           md5(df.record::jsonb::text)  AS current_hash,
           pg_column_size(f.download)   AS stored_bytes
    FROM doi.frozen AS f
    JOIN doi.doifreeze(%(ids)s) AS df ON df.datasetid = f.datasetid
    WHERE f.datasetid = ANY(%(ids)s)
    ORDER BY f.datasetid;
"""

_SNAPSHOT_QUERY = """
    SELECT f.download AS stored, df.record AS current
    FROM doi.frozen AS f
    JOIN doi.doifreeze(ARRAY[%(datasetid)s]) AS df ON df.datasetid = f.datasetid
    WHERE f.datasetid = %(datasetid)s;
"""


def frozen_datasets(con, databaseid: int | None) -> list[int]:
    """Dataset ids that already carry a `doi.frozen` snapshot.

    Restricted to datasets that are still unminted, since a dataset that already
    has a DOI is past the point where re-freezing would change anything.
    """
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


def compare(con, ids: list[int], chunk: int) -> list[dict]:
    """Hash each dataset's stored snapshot against a freshly generated one."""
    results = []
    for start in range(0, len(ids), chunk):
        batch = ids[start : start + chunk]
        with con.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
            cur.execute(_HASH_QUERY, {"ids": batch})
            results.extend(dict(row) for row in cur.fetchall())
        print(
            f"  compared {min(start + chunk, len(ids))}/{len(ids)}",
            file=sys.stderr,
            flush=True,
        )
    return results


def summarise_diff(con, datasetid: int, max_changes: int) -> list[str]:
    """A compact description of what changed for one drifted dataset."""
    with con.cursor(cursor_factory=psycopg2.extras.DictCursor) as cur:
        cur.execute(_SNAPSHOT_QUERY, {"datasetid": datasetid})
        row = cur.fetchone()
    if row is None:
        return ["snapshot disappeared between passes"]

    diff = DeepDiff(row["stored"], row["current"], ignore_order=True)
    lines = []
    for kind, changes in diff.items():
        paths = list(changes)[:max_changes]
        shown = ", ".join(str(p) for p in paths)
        extra = len(changes) - len(paths)
        lines.append(f"{kind} ({len(changes)}): {shown}{f' ... +{extra} more' if extra else ''}")
    return lines or ["no structural difference (hash mismatch was formatting only)"]


def parse_args():
    parser = argparse.ArgumentParser(
        prog="check_freeze_drift",
        description="Compare stored doi.frozen snapshots against current data. Read-only.",
    )
    parser.add_argument(
        "--database",
        type=int,
        default=None,
        help="Restrict to one constituent database id (e.g. 41). Default: all.",
    )
    parser.add_argument(
        "--chunk",
        type=int,
        default=50,
        help="Datasets per doifreeze() call. Default 50.",
    )
    parser.add_argument(
        "--detail",
        type=int,
        default=5,
        help="How many drifted datasets to describe in detail. Default 5.",
    )
    parser.add_argument(
        "--max-changes",
        type=int,
        default=5,
        help="Changed paths to list per diff category. Default 5.",
    )
    return parser.parse_args()


def main(args):
    con = neo_connect(tank=False)

    ids = frozen_datasets(con, args.database)
    scope = f"database {args.database}" if args.database else "all databases"
    print(f"Frozen but unminted datasets in {scope}: {len(ids)}")
    if not ids:
        return 0

    print("Regenerating snapshots and comparing (read-only)...")
    rows = compare(con, ids, args.chunk)

    drifted = [r for r in rows if r["stored_hash"] != r["current_hash"]]
    identical = len(rows) - len(drifted)
    missing = len(ids) - len(rows)

    print("-" * 60)
    print(f"Identical: {identical}")
    print(f"Drifted:   {len(drifted)}")
    if missing:
        print(f"No current record returned by doifreeze(): {missing}")

    by_date: dict = {}
    for r in rows:
        stats = by_date.setdefault(r["frozen_on"], [0, 0])
        stats[0] += 1
        if r["stored_hash"] != r["current_hash"]:
            stats[1] += 1
    print("\nBy freeze date (total / drifted):")
    for date in sorted(by_date):
        total, drift = by_date[date]
        print(f"  {date}: {total} / {drift}")

    if drifted:
        print(f"\nDetail for up to {args.detail} drifted datasets:")
        for r in drifted[: args.detail]:
            print(f"\n  dataset {r['datasetid']} (frozen {r['frozen_on']}):")
            for line in summarise_diff(con, r["datasetid"], args.max_changes):
                print(f"    {line}")

    return 0


if __name__ == "__main__":
    sys.exit(main(parse_args()))

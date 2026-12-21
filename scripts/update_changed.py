"""Find datasets that changed since their last freeze, and update their DOIs.

Dev only: always `neotomatank` and the DataCite sandbox. Report-only unless
`--execute` is given.

    uv run python scripts/update_changed.py                      # resubmitted since last freeze
    uv run python scripts/update_changed.py --signal modified    # also edited without resubmission
    uv run python scripts/update_changed.py --datasets 16,1001 --execute

Needs `doi.doihistory` (src/neotomadoi/sql/doihistory.sql) for `--execute`.

A candidate is only a hint. Whether it changed is decided by comparing content.
"""

import argparse
import json
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from dotenv import dotenv_values  # noqa: E402

import neotomadoi  # noqa: E402
from neotomadoi.freeze_diff import snapshot_changes  # noqa: E402

_LATEST_FREEZE = """
    SELECT datasetid, MAX(recdatecreated) AS frozen_at FROM doi.frozen GROUP BY datasetid
"""
_HAS_DOI = "EXISTS (SELECT 1 FROM ndb.datasetdoi AS d WHERE d.datasetid = f.datasetid)"

_RESUBMITTED = f"""
    SELECT DISTINCT f.datasetid
    FROM ({_LATEST_FREEZE}) AS f
    JOIN ndb.datasetsubmissions AS s ON s.datasetid = f.datasetid
    WHERE s.submissiondate > f.frozen_at::date AND {_HAS_DOI};
"""

_MODIFIED = f"""
    SELECT f.datasetid
    FROM ({_LATEST_FREEZE}) AS f
    JOIN ndb.datasets AS ds ON ds.datasetid = f.datasetid
    WHERE {_HAS_DOI} AND (
        ds.recdatemodified > f.frozen_at
        OR EXISTS (SELECT 1 FROM ndb.samples AS x
                   WHERE x.datasetid = ds.datasetid AND x.recdatemodified > f.frozen_at)
        OR EXISTS (SELECT 1 FROM ndb.samples AS x
                   JOIN ndb.data AS v ON v.sampleid = x.sampleid
                   WHERE x.datasetid = ds.datasetid AND v.recdatemodified > f.frozen_at)
        OR EXISTS (SELECT 1 FROM ndb.datasetpis AS x
                   WHERE x.datasetid = ds.datasetid AND x.recdatemodified > f.frozen_at)
        OR EXISTS (SELECT 1 FROM ndb.datasetpublications AS x
                   JOIN ndb.publications AS p ON p.publicationid = x.publicationid
                   WHERE x.datasetid = ds.datasetid
                     AND GREATEST(x.recdatemodified, p.recdatemodified) > f.frozen_at)
        OR EXISTS (SELECT 1 FROM ndb.chronologies AS x
                   WHERE x.collectionunitid = ds.collectionunitid
                     AND x.recdatemodified > f.frozen_at));
"""

_SNAPSHOTS = """
    SELECT f.download, df.record::jsonb
    FROM doi.frozen AS f
    LEFT JOIN doi.doifreeze(ARRAY[%(id)s]) AS df ON df.datasetid = f.datasetid
    WHERE f.datasetid = %(id)s
    ORDER BY f.recdatecreated DESC
    LIMIT 1;
"""


def parse_args():
    parser = argparse.ArgumentParser(prog="update_changed", description=__doc__.split("\n")[0])
    parser.add_argument("--datasets", type=lambda x: [int(i) for i in x.split(",")],
                        help="Check these dataset ids instead of searching.")
    parser.add_argument("--signal", choices=["resubmitted", "modified"], default="resubmitted",
                        help="`modified` adds edits seen only in recdatemodified.")
    parser.add_argument("--limit", type=int, default=25,
                        help="Most candidates to examine. Default 25; 0 for all.")
    parser.add_argument("--execute", action="store_true",
                        help="Send updates to the DataCite sandbox. Default is report only.")
    return parser.parse_args()


def connect():
    """Connect to the tank, refusing any other database."""
    con = neotomadoi.neo_connect(tank=True)
    with con.cursor() as cur:
        cur.execute("SELECT current_database();")
        name = cur.fetchone()[0]
    con.rollback()
    if name != "neotomatank":
        raise SystemExit(f"Refusing to run: DBAUTH_TEST points at '{name}', not 'neotomatank'.")
    return con


def candidates(con, signal):
    with con.cursor() as cur:
        cur.execute(_RESUBMITTED)
        found = {row[0] for row in cur.fetchall()}
        if signal == "modified":
            cur.execute(_MODIFIED)
            found |= {row[0] for row in cur.fetchall()}
    return sorted(found)


def check(con, datasetid, credentials, execute):
    """Return (outcome, detail) for one dataset."""
    with con.cursor() as cur:
        cur.execute("SELECT split_part(doi, '/', 1) FROM ndb.datasetdoi WHERE datasetid = %s",
                    (datasetid,))
        prefixes = Counter(row[0] for row in cur.fetchall())
    sandbox = credentials.mode(neotomadoi.dataciteTestMode.test)["handle"]
    if any(n > 1 for n in prefixes.values()):
        return "skipped", f"has {max(prefixes.values())} DOIs under one prefix"

    if not prefixes[sandbox]:
        # Nothing to send to, but the freeze comparison is still informative.
        with con.cursor() as cur:
            cur.execute(_SNAPSHOTS, {"id": datasetid})
            row = cur.fetchone()
        if row is None or row[1] is None:
            return "skipped", "no freeze, or doifreeze() returns nothing"
        found = snapshot_changes(*row)
        kind = "data" if found["data"] else "metadata" if found["metadata"] else None
        if not kind:
            return "unchanged", "no sandbox DOI"
        return "changed", f"{kind}; no sandbox DOI. {(found['data'] or found['metadata'])[0][:150]}"

    doi = neotomadoi.neotomaDOI(datasetid=datasetid, defaults=str(REPO_ROOT / "neotomadoi.yaml"))
    doi.set_user(credentials)  # sandbox and tank are the defaults
    doi.update()
    if execute:
        result = doi.update_doi()
        return result["action"], result["message"]
    doi.get_meta()
    found = doi.changes(con)
    if not (found["data"] or found["metadata"]):
        return "unchanged", doi.identifiers["identifier"]
    kind = "data" if found["data"] else "metadata"
    return "changed", f"{kind}: {(found['data'] + found['metadata'])[0][:150]}"


def main(args):
    env = dotenv_values(REPO_ROOT / ".env")
    credentials = neotomadoi.credentials(json.loads(env["DCITE"]))
    con = connect()

    ids = args.datasets or candidates(con, args.signal)
    print(f"Database: neotomatank | DataCite: Sandbox | {'UPDATE' if args.execute else 'report only'}")
    print(f"Candidates: {len(ids)}")
    if args.limit and not args.datasets and len(ids) > args.limit:
        ids = ids[: args.limit]
        print(f"Examining the first {args.limit} (--limit 0 for all)")

    totals = Counter()
    for datasetid in ids:
        try:
            outcome, detail = check(con, datasetid, credentials, args.execute)
        except Exception as e:
            outcome, detail = "failed", f"{type(e).__name__}: {e}"
        con.rollback()  # end the read transaction
        totals[outcome] += 1
        print(f"  {datasetid}: {outcome} - {detail}")

    print(", ".join(f"{n} {k}" for k, n in sorted(totals.items())) or "Nothing to check.")
    return 1 if totals["failed"] else 0


if __name__ == "__main__":
    sys.exit(main(parse_args()))

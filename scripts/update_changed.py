"""Find datasets that changed since their last freeze, and update their DOIs.

Uses `neotomatank` and the DataCite sandbox unless `--production` is given.
Report-only unless `--execute` is given. A search only picks up a dataset once
its latest submission is `--quiet-days` old, so repeated edits make one version.
A listed dataset is checked straight away.

    uv run python scripts/update_changed.py                      # resubmitted since last freeze
    uv run python scripts/update_changed.py --signal modified    # also edited without resubmission
    uv run python scripts/update_changed.py --datasets 16,1001 --execute

In production, `--execute` also needs the datasets to be listed:

    uv run python scripts/update_changed.py --production --limit 0 --out bump.txt
    uv run python scripts/update_changed.py --production --datasets-file bump.txt --execute

The scheduled run is `--production --execute --auto --limit 0`.

Needs `doi.doihistory` (src/neotomadoi/sql/doihistory.sql) for `--execute`.

If a send fails, check the version at DataCite before retrying: an update that
DataCite accepted but never confirmed has no history row, and would be bumped again.

A candidate is only a hint. Whether it changed is decided by comparing content.
"""

import argparse
import json
import os
import re
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

from dotenv import dotenv_values  # noqa: E402

import neotomadoi  # noqa: E402
from neotomadoi.freeze_diff import next_version, snapshot_changes  # noqa: E402

# Consecutive failures that suggest DataCite or the database is down.
_MAX_FAILURES = 5

_LATEST_FREEZE = """
    SELECT datasetid, MAX(recdatecreated) AS frozen_at FROM doi.frozen GROUP BY datasetid
"""
_HAS_DOI = "EXISTS (SELECT 1 FROM ndb.datasetdoi AS d WHERE d.datasetid = f.datasetid)"

# Only the latest submission counts, both for "changed" and for the wait.
_RESUBMITTED = f"""
    SELECT f.datasetid
    FROM ({_LATEST_FREEZE}) AS f
    JOIN ndb.datasetsubmissions AS s ON s.datasetid = f.datasetid
    WHERE {_HAS_DOI}
    GROUP BY f.datasetid, f.frozen_at
    HAVING MAX(s.submissiondate)::date > f.frozen_at::date
       AND MAX(s.submissiondate)::date <= CURRENT_DATE - %(quiet_days)s;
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

# Any number will do, so long as every sender uses the same one.
_SEND_LOCK = 7420240101

_SNAPSHOTS = """
    SELECT f.download, df.record::jsonb
    FROM doi.frozen AS f
    LEFT JOIN doi.doifreeze(ARRAY[%(id)s]) AS df ON df.datasetid = f.datasetid
    WHERE f.datasetid = %(id)s
    ORDER BY f.recdatecreated DESC
    LIMIT 1;
"""


def parse_ids(text):
    return [int(i) for i in re.split(r"[\s,]+", text.strip()) if i]


def parse_args(argv=None):
    parser = argparse.ArgumentParser(prog="update_changed", description=__doc__.split("\n")[0])
    listed = parser.add_mutually_exclusive_group()
    listed.add_argument("--datasets", type=parse_ids,
                        help="Check these dataset ids instead of searching.")
    listed.add_argument("--datasets-file", type=Path,
                        help="Check the dataset ids in this file instead of searching.")
    parser.add_argument("--signal", choices=["resubmitted", "modified"], default="resubmitted",
                        help="`modified` adds edits seen only in recdatemodified.")
    parser.add_argument("--limit", type=int, default=25,
                        help="Most candidates to examine. Default 25; 0 for all.")
    parser.add_argument("--production", action="store_true",
                        help="Use the production database and DataCite.")
    parser.add_argument("--execute", action="store_true",
                        help="Send updates to DataCite. Default is report only.")
    parser.add_argument("--quiet-days", type=int, default=7,
                        help="Days since the latest submission before a search picks it up. Default 7.")
    parser.add_argument("--auto", action="store_true",
                        help="Unattended run: send what the search finds, without a list.")
    parser.add_argument("--out", type=Path,
                        help="Report only: write the ids that changed to this file.")
    args = parser.parse_args(argv)
    if args.datasets == []:
        parser.error("--datasets lists no datasets")
    listed_ids = args.datasets or args.datasets_file
    if args.auto and (listed_ids or args.signal != "resubmitted" or args.quiet_days < 1):
        parser.error("--auto takes no list, only the resubmitted signal, and a wait of 1+ days")
    if args.production and args.execute and not (listed_ids or args.auto):
        parser.error("--production --execute needs --datasets, --datasets-file or --auto")
    if args.out and args.execute:
        parser.error("--out is for reports; drop --execute")
    if args.datasets_file:
        args.datasets = parse_ids(args.datasets_file.read_text())
        if not args.datasets:
            parser.error(f"{args.datasets_file} lists no datasets")
    return args


def connect(production=False):
    """Connect read-only, refusing any database but the one asked for.

    `update_doi()` opens its own connection to write.
    """
    expected, secret = ("neotoma", "DBAUTH") if production else ("neotomatank", "DBAUTH_TEST")
    con = neotomadoi.neo_connect(tank=not production)
    with con.cursor() as cur:
        cur.execute("SELECT current_database();")
        name = cur.fetchone()[0]
    con.rollback()
    if name != expected:
        raise SystemExit(f"Refusing to run: {secret} points at '{name}', not '{expected}'.")
    con.set_session(readonly=True)
    return con


def lock_sending(con):
    """Allow one sender at a time: two could give a dataset two new versions."""
    with con.cursor() as cur:
        cur.execute("SELECT pg_try_advisory_lock(%s);", (_SEND_LOCK,))
        held = cur.fetchone()[0]
    con.rollback()  # a session lock outlives the transaction
    if not held:
        raise SystemExit("Another update run is sending. Try again when it has finished.")


def candidates(con, signal, quiet_days=7):
    with con.cursor() as cur:
        cur.execute(_RESUBMITTED, {"quiet_days": quiet_days})
        found = {row[0] for row in cur.fetchall()}
        if signal == "modified":
            cur.execute(_MODIFIED)
            found |= {row[0] for row in cur.fetchall()}
    return sorted(found)


def check(con, datasetid, credentials, execute, production=False):
    """Return (outcome, detail) for one dataset."""
    with con.cursor() as cur:
        cur.execute("SELECT split_part(doi, '/', 1) FROM ndb.datasetdoi WHERE datasetid = %s",
                    (datasetid,))
        prefixes = Counter(row[0] for row in cur.fetchall())
    mode = neotomadoi.dataciteTestMode.prod if production else neotomadoi.dataciteTestMode.test
    handle = credentials.mode(mode)["handle"]
    # The tank is a copy of production, so in dev a duplicate under either prefix counts.
    counted = [prefixes[handle]] if production else list(prefixes.values())
    if any(n > 1 for n in counted):
        return "skipped", f"has {max(counted)} DOIs under one prefix"

    if production and not prefixes[handle]:
        return "skipped", "no production DOI"

    if not prefixes[handle]:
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
    if production:
        doi.databaseProd_mode()
        doi.dataciteProd_mode()
    doi.update()
    if execute:
        result = doi.update_doi()
        return result["action"], result["message"]
    doi.get_meta()
    conflict = doi.version_conflict(con)
    if conflict:
        return "skipped", conflict
    found = doi.changes(con)
    if not (found["data"] or found["metadata"]):
        return "unchanged", doi.identifiers["identifier"]
    kind = "data" if found["data"] else "metadata"
    old = doi.meta.get("version")
    version = f"v{old} -> v{next_version(old, bool(found['data']))}"
    return "changed", f"{version}, {kind}: {(found['data'] + found['metadata'])[0][:150]}"


def main(args):
    # The container has no `.env`; its secrets arrive as environment variables.
    env = {**dotenv_values(REPO_ROOT / ".env"), **os.environ}
    credentials = neotomadoi.credentials(json.loads(env["DCITE"]))
    con = connect(args.production)
    if args.execute:
        lock_sending(con)

    ids = args.datasets or candidates(con, args.signal, args.quiet_days)
    target = ("Database: neotoma | DataCite: PRODUCTION" if args.production
              else "Database: neotomatank | DataCite: Sandbox")
    print(f"{target} | {'UPDATE' if args.execute else 'report only'}")
    print(f"Candidates: {len(ids)}")
    if args.limit and not args.datasets and len(ids) > args.limit:
        ids = ids[: args.limit]
        print(f"Examining the first {args.limit} (--limit 0 for all)")

    totals = Counter()
    changed, failed, in_a_row = [], [], 0
    for position, datasetid in enumerate(ids, 1):
        try:
            outcome, detail = check(con, datasetid, credentials, args.execute, args.production)
        except Exception as e:
            outcome, detail = "failed", f"{type(e).__name__}: {e}"
        con.rollback()  # end the read transaction
        totals[outcome] += 1
        print(f"  [{position}/{len(ids)}] {datasetid}: {outcome} - {detail}", flush=True)
        if outcome == "changed":
            changed.append(datasetid)
        if args.out:  # rewritten each time, so an interrupted report keeps its list
            args.out.write_text("".join(f"{i}\n" for i in changed))
        if outcome == "failed":
            failed.append(datasetid)
            in_a_row += 1
            if in_a_row == _MAX_FAILURES:
                print(f"Stopping after {_MAX_FAILURES} failures in a row; "
                      f"{len(ids) - position} datasets not tried.")
                break
        else:
            in_a_row = 0

    print(", ".join(f"{n} {k}" for k, n in sorted(totals.items())) or "Nothing to check.")
    if changed:  # a cloud run cannot hand back a file, so list them here
        print(f"Changed: {','.join(map(str, changed))}")
    if failed:
        print(f"Failed: {','.join(map(str, failed))}")
    if args.out:
        print(f"Wrote {len(changed)} ids to {args.out}")
    return 1 if totals["failed"] else 0


if __name__ == "__main__":
    sys.exit(main(parse_args()))

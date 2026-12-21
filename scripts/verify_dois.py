"""Reconcile Neotoma's minted DOIs against what DataCite actually holds.

Two independent things can go wrong, and they need checking in both directions.

**A DOI in the database that DataCite does not have, or has only as a draft.**
`mint_doi()` sets `payload["attributes"]["event"] = "publish"` only when the
dataset was submitted more than two days ago; without it DataCite keeps the DOI
as a *draft*, which does not resolve. The row in `ndb.datasetdoi` is written with
`published = True` regardless, so the database cannot tell you which is which.

**A DOI at DataCite that the database does not know about.** `mint_doi()` wraps
its whole POST block in `except Exception: raise ValueError("Could not mint the
dataset.")` (`neotomaDOI.py:610`). That block runs *after* the DOI has been
created, so a failure in `get_meta()`, `_save_doi_to_database()` or
`get_activity()` is reported as a minting failure even though DataCite already
issued the DOI. A real example from the backfill: dataset 70369 was logged as
errored because the activities endpoint returned a transient 503, long after its
DOI existed. Datasets like that are minted but may be missing their database row,
and re-minting one would issue a second DOI for the same dataset.

The reconciliation is done by listing every DOI under Neotoma's prefix -- a
handful of paged requests -- rather than fetching each DOI individually, which
would be thousands of requests and invite the rate limiting that degraded the
backfill's OpenAlex lookups.

    python scripts/verify_dois.py
    python scripts/verify_dois.py --since 2026-09-15 --out backfill/verify.json

Read-only: it queries the public DataCite API and reads the database. It never
writes to either.
"""

import argparse
import json
import sys
import time
from datetime import datetime, timedelta
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "src"))

import requests  # noqa: E402

from neotomadoi import neo_connect  # noqa: E402

DATACITE_API = "https://api.datacite.org/dois"
DATASET_URL = "https://data.neotomadb.org/datasets/"

# DataCite's `state` values. Only `findable` DOIs resolve for a reader; a
# `draft` has been created but never published and 404s at doi.org.
RESOLVING_STATE = "findable"


def database_dois(con, since: str | None, databaseid: int | None) -> dict:
    """Every DOI the database believes it has minted, keyed by DOI string."""
    query = """
        SELECT dd.datasetid, dd.doi, dd.published, dd.recdatecreated
        FROM ndb.datasetdoi AS dd
        WHERE dd.doi IS NOT NULL
    """
    params: dict = {}
    if since:
        query += " AND dd.recdatecreated >= %(since)s"
        params["since"] = since
    if databaseid is not None:
        query += """
          AND EXISTS (SELECT 1 FROM ndb.datasetdatabases AS db
                      WHERE db.datasetid = dd.datasetid
                        AND db.databaseid = %(databaseid)s)
        """
        params["databaseid"] = databaseid
    query += " ORDER BY dd.datasetid;"

    with con.cursor() as cur:
        cur.execute(query, params)
        return {
            row[1].lower(): {
                "datasetid": row[0],
                "doi": row[1],
                "published": row[2],
                "minted": row[3].isoformat() if row[3] else None,
            }
            for row in cur.fetchall()
        }


def dois_on_record(con, dois: list[str]) -> set[str]:
    """Which of these DOI strings appear anywhere in `ndb.datasetdoi`."""
    with con.cursor() as cur:
        cur.execute(
            "SELECT lower(doi) FROM ndb.datasetdoi WHERE lower(doi) = ANY(%(dois)s);",
            {"dois": [d.lower() for d in dois]},
        )
        return {row[0] for row in cur.fetchall()}


def prefixes(con) -> list[str]:
    with con.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT split_part(doi, '/', 1)
            FROM ndb.datasetdoi WHERE doi IS NOT NULL;
        """)
        return [row[0] for row in cur.fetchall()]


def fetch_datacite(prefix: str, delay: float, page_size: int,
                   since: str | None = None) -> dict:
    """Every DOI DataCite holds under one prefix, keyed by DOI string.

    Pages with DataCite's cursor pagination. Backs off and retries on 429 rather
    than dropping records, since a partial listing would show healthy DOIs as
    missing.

    `since` narrows the listing with DataCite's `created` filter. Neotoma's
    prefix holds tens of thousands of DOIs accumulated over years, so verifying a
    recent batch against the whole prefix would page through all of them for no
    benefit. The caller widens `since` by a day before passing it here, because
    DataCite's `created` timestamp and the database's `recdatecreated` are not in
    the same timezone and a DOI minted near midnight could otherwise fall outside
    the window and be reported as missing.
    """
    found: dict = {}
    query = f"{DATACITE_API}?prefix={prefix}&page[size]={page_size}&page[cursor]=1"
    if since:
        query += f"&query=created:[{since} TO *]"
    url = query
    page = 0
    while url:
        for attempt in range(6):
            response = requests.get(url, headers={"Accept": "application/vnd.api+json"},
                                    timeout=60)
            if response.status_code == 429:
                wait = min(60, 2 ** attempt)
                print(f"  rate limited; waiting {wait}s", file=sys.stderr, flush=True)
                time.sleep(wait)
                continue
            break
        if response.status_code != 200:
            raise RuntimeError(
                f"DataCite listing failed ({response.status_code}): {response.text[:200]}"
            )

        payload = response.json()
        for record in payload.get("data", []):
            attributes = record.get("attributes", {})
            found[record["id"].lower()] = {
                "state": attributes.get("state"),
                "url": attributes.get("url"),
                "title": (attributes.get("titles") or [{}])[0].get("title"),
                "created": attributes.get("created"),
            }

        page += 1
        print(f"  {prefix}: {len(found)} DOIs listed (page {page})",
              file=sys.stderr, flush=True)
        url = payload.get("links", {}).get("next")
        if url:
            time.sleep(delay)
    return found


def expected_url(datasetid: int) -> str:
    return f"{DATASET_URL}{datasetid}"


def same_target(url: str | None, datasetid: int) -> bool:
    """Does this DOI point at the right dataset page?

    Compared scheme-insensitively: DOIs minted years ago carry
    `http://data.neotomadb.org/...` while `mint_doi()` now writes `https://`.
    Both land on the same page, so treating the scheme as a mismatch would flag
    thousands of perfectly good historical DOIs.
    """
    if not url:
        return False
    return _strip_scheme(url).rstrip("/") == _strip_scheme(expected_url(datasetid))


def _strip_scheme(url: str) -> str:
    return url.split("://", 1)[-1]


def is_dataset_url(url: str | None) -> bool:
    return bool(url) and _strip_scheme(url).startswith(_strip_scheme(DATASET_URL))


def fetch_one(doi: str) -> dict | None:
    """Fetch a single DOI, or None if DataCite really does not have it.

    The bulk listing is not a reliable negative: cursor pagination over a
    filtered query can omit records that exist, and DataCite's search index lags
    behind DOI creation by a little. Every DOI the listing appears to be missing
    is therefore confirmed with a direct lookup before being reported, which
    turns a noisy scan into a trustworthy answer at the cost of a handful of
    extra requests.
    """
    for attempt in range(5):
        response = requests.get(
            f"{DATACITE_API}/{doi}",
            headers={"Accept": "application/vnd.api+json"},
            timeout=30,
        )
        if response.status_code == 429:
            time.sleep(min(30, 2 ** attempt))
            continue
        if response.status_code == 404:
            return None
        if response.status_code == 200:
            attributes = response.json()["data"]["attributes"]
            return {
                "state": attributes.get("state"),
                "url": attributes.get("url"),
                "title": (attributes.get("titles") or [{}])[0].get("title"),
                "created": attributes.get("created"),
            }
        time.sleep(1)
    return None


def reconcile(in_database: dict, at_datacite: dict, con=None,
              confirm_delay: float = 0.3) -> dict:
    """Compare the two sides and bucket every disagreement."""
    missing, not_resolving, wrong_url, healthy = [], [], [], []

    suspect = [doi for doi in in_database if doi not in at_datacite]
    if suspect:
        print(f"Confirming {len(suspect)} DOIs the listing did not return...")
        for doi in suspect:
            remote = fetch_one(doi)
            if remote is not None:
                at_datacite[doi] = remote
            time.sleep(confirm_delay)

    for doi, row in in_database.items():
        remote = at_datacite.get(doi)
        if remote is None:
            missing.append(row)
            continue
        entry = {**row, **remote}
        if remote.get("state") != RESOLVING_STATE:
            not_resolving.append(entry)
        elif not same_target(remote.get("url"), row["datasetid"]):
            wrong_url.append(entry)
        else:
            healthy.append(entry)

    # DOIs DataCite holds that point at a Neotoma dataset the database has no
    # row for: the post-POST failure path described in the module docstring.
    #
    # `in_database` is narrowed by --since/--database, so absence from it does
    # not mean absence from the database -- a DOI minted by an ordinary
    # scheduled run just outside the window would otherwise be reported as an
    # orphan. Candidates are therefore checked against `ndb.datasetdoi` itself.
    known = set(in_database)
    candidates = [
        (doi, remote)
        for doi, remote in at_datacite.items()
        if doi not in known and is_dataset_url(remote.get("url"))
    ]

    orphans = []
    if candidates and con is not None:
        recorded = dois_on_record(con, [doi for doi, _ in candidates])
        orphans = [
            {"doi": doi, **remote}
            for doi, remote in candidates
            if doi not in recorded
        ]
    elif candidates:
        orphans = [{"doi": doi, **remote} for doi, remote in candidates]

    return {
        "healthy": healthy,
        "missing_at_datacite": missing,
        "not_resolving": not_resolving,
        "wrong_url": wrong_url,
        "orphans_at_datacite": orphans,
    }


def parse_args():
    parser = argparse.ArgumentParser(
        prog="verify_dois",
        description="Reconcile ndb.datasetdoi against DataCite. Read-only.",
    )
    parser.add_argument("--since", default=None,
                        help="Only check DOIs recorded on or after this date (YYYY-MM-DD).")
    parser.add_argument("--database", type=int, default=None,
                        help="Restrict to one constituent database id (e.g. 41).")
    parser.add_argument("--delay", type=float, default=1.0,
                        help="Seconds between DataCite pages. Default 1.")
    parser.add_argument("--page-size", type=int, default=1000,
                        help="DOIs per DataCite page. Default 1000.")
    parser.add_argument("--out", type=Path, default=None,
                        help="Write the full reconciliation to this JSON file.")
    parser.add_argument("--show", type=int, default=10,
                        help="How many problem records to print per category. Default 10.")
    return parser.parse_args()


def main(args):
    con = neo_connect(tank=False)

    in_database = database_dois(con, args.since, args.database)
    scope = []
    if args.since:
        scope.append(f"since {args.since}")
    if args.database is not None:
        scope.append(f"database {args.database}")
    print(f"DOIs in ndb.datasetdoi{' (' + ', '.join(scope) + ')' if scope else ''}: "
          f"{len(in_database)}")
    if not in_database:
        return 0

    # Widen the DataCite window by a day either side of the database filter:
    # its `created` timestamp and `recdatecreated` are not the same clock, and a
    # DOI minted near the boundary must not look missing.
    datacite_since = None
    if args.since:
        datacite_since = (
            datetime.fromisoformat(args.since) - timedelta(days=1)
        ).strftime("%Y-%m-%d")

    at_datacite: dict = {}
    for prefix in prefixes(con):
        window = f" created since {datacite_since}" if datacite_since else ""
        print(f"Listing DataCite prefix {prefix}{window}...")
        at_datacite.update(
            fetch_datacite(prefix, args.delay, args.page_size, datacite_since)
        )
    print(f"DOIs at DataCite: {len(at_datacite)}")

    result = reconcile(in_database, at_datacite, con)

    print("-" * 60)
    print(f"Resolving correctly:        {len(result['healthy'])}")
    print(f"Missing at DataCite:        {len(result['missing_at_datacite'])}")
    print(f"Not resolving (draft etc):  {len(result['not_resolving'])}")
    print(f"Wrong target URL:           {len(result['wrong_url'])}")
    print(f"Orphaned at DataCite:       {len(result['orphans_at_datacite'])}")

    if result["not_resolving"]:
        states = Counter(r.get("state") for r in result["not_resolving"])
        print(f"\nNon-resolving states: {dict(states)}")

    for label in ("missing_at_datacite", "not_resolving", "wrong_url", "orphans_at_datacite"):
        rows = result[label]
        if not rows:
            continue
        print(f"\n{label} (showing up to {args.show} of {len(rows)}):")
        for row in rows[: args.show]:
            print(f"  {row.get('datasetid', '?')}  {row.get('doi')}  "
                  f"state={row.get('state')}  url={row.get('url')}")

    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(result, indent=2, default=str))
        print(f"\nFull reconciliation written to {args.out}")

    problems = sum(len(result[k]) for k in
                   ("missing_at_datacite", "not_resolving", "wrong_url", "orphans_at_datacite"))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(parse_args()))
